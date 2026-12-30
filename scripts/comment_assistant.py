#!/usr/bin/env python3
"""Read-only 13-platform + multi-account bilingual comment radar + AI reply draft generator.

STRICT SAFETY INVARIANTS:
- DRAFT_ONLY = True
- REPLY_DRAFT_ONLY = True
- Read-only CDP inspection only: NEVER clicks send/reply/like/follow/DM submit buttons.
- Loopback-only CDP connection (127.0.0.1 / localhost / ::1), isolated per project/matrix account.
- Fast 0.2s loopback TCP pre-probe skips offline ports immediately without blocking.
- Zero benchmark-account leaks via dynamic redact_benchmark_mentions + project benchmark list.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from generate_daily_drafts import call_deepseek, resolve_llm_credentials  # noqa: E402
from project_store import ProjectStore  # noqa: E402
from rewrite_engine import redact_benchmark_mentions  # noqa: E402
from unified_browser import (  # noqa: E402
    match_platform_page,
    resolve_account_cdp_url,
    resolve_project_cdp_url,
)


DRAFT_ONLY = True
REPLY_DRAFT_ONLY = True

CORE_DOMESTIC_COMMENT_PLATFORMS: frozenset[str] = frozenset(
    {"xiaohongshu", "douyin", "channels", "wechat"}
)
EXTRA_DOMESTIC_COMMENT_PLATFORMS: frozenset[str] = frozenset(
    {"zhihu", "bilibili", "toutiao"}
)
DOMESTIC_COMMENT_PLATFORMS: frozenset[str] = (
    CORE_DOMESTIC_COMMENT_PLATFORMS | EXTRA_DOMESTIC_COMMENT_PLATFORMS
)
GLOBAL_COMMENT_PLATFORMS: frozenset[str] = frozenset(
    {"x", "facebook", "linkedin", "threads", "instagram", "tiktok"}
)

COMMENT_PAGE_URLS: dict[str, str] = {
    # Core domestic 4
    "xiaohongshu": "https://creator.xiaohongshu.com/comment/comment",
    "douyin": "https://creator.douyin.com/creator-micro/interactive/comment",
    "channels": "https://channels.weixin.qq.com/platform/comment",
    "wechat": "https://mp.weixin.qq.com/",
    # Extra domestic 3
    "zhihu": "https://www.zhihu.com/creator/manage/comment",
    "bilibili": "https://member.bilibili.com/platform/comment/all",
    "toutiao": "https://mp.toutiao.com/profile_v4/comment",
    # Overseas 6
    "x": "https://x.com/notifications/mentions",
    "facebook": "https://business.facebook.com/latest/inbox/all",
    "linkedin": "https://www.linkedin.com/notifications/",
    "threads": "https://www.threads.net/activity",
    "instagram": "https://www.instagram.com/direct/inbox/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/comment",
}

PLATFORM_LABELS: dict[str, str] = {
    "xiaohongshu": "小红书",
    "douyin": "抖音",
    "channels": "微信视频号",
    "wechat": "微信公众号",
    "zhihu": "知乎",
    "bilibili": "B站",
    "toutiao": "今日头条",
    "x": "X (海外)",
    "facebook": "Facebook (海外)",
    "linkedin": "LinkedIn (海外)",
    "threads": "Threads (海外)",
    "instagram": "Instagram (海外)",
    "tiktok": "TikTok (海外)",
}

_FALLBACK_COMMENT_SELECTORS: tuple[str, ...] = (
    ".comment-item",
    '[class*="comment-item"]',
    '[class*="comment_item"]',
    ".message-item",
    '[role="listitem"]',
)

PLATFORM_COMMENT_SELECTORS: dict[str, tuple[str, ...]] = {
    "xiaohongshu": (".comment-item", '[class*="comment-item"]', '[class*="comment_item"]', ".message-item"),
    "douyin": (".comment-item", '[class*="comment-item"]', '[class*="comment_item"]', '[class*="comment-content"]', ".message-item"),
    "channels": (".comment-item", '[class*="comment-item"]', '[class*="comment_item"]', ".message-item"),
    "wechat": (".comment-list__item", ".comment-item", '[class*="comment-item"]'),
    "zhihu": (".CommentContent", '[class*="CommentItem"]', '[class*="comment-item"]', ".comment-item"),
    "bilibili": (".comment-list-item", ".reply-content", '[class*="comment-item"]', ".comment-item"),
    "toutiao": (".comment-item", '[class*="comment-item"]', '[class*="comment-content"]', ".message-item"),
    "x": ('[data-testid="tweetText"]', 'article[data-testid="tweet"] [lang]', '[data-testid="cellInnerDiv"] [lang]'),
    "facebook": ('[role="row"] [dir="auto"]', '[data-testid*="message"]', '[role="listitem"] [dir="auto"]', ".message-item"),
    "linkedin": (".nt-card__text", ".comments-comment-item__main-content", '[class*="nt-card"]', ".comment-item"),
    "threads": ('[data-pressable-container="true"] [dir="auto"]', 'div[role="region"] [dir="auto"]', '[role="listitem"]'),
    "instagram": ('div[role="row"] [dir="auto"]', 'div[role="listitem"] span[dir="auto"]', '[role="listitem"]'),
    "tiktok": ('[data-e2e="comment-level-1"]', '[class*="CommentItem"]', '[class*="comment-item"]', ".comment-item"),
}

_COMMENT_URL_READY_HINTS: dict[str, tuple[str, ...]] = {
    "xiaohongshu": ("comment",),
    "douyin": ("comment",),
    "channels": ("comment",),
    "wechat": ("appmsgcomment",),
    "zhihu": ("comment",),
    "bilibili": ("comment",),
    "toutiao": ("comment",),
    "x": ("notifications", "mentions"),
    "facebook": ("inbox", "comment"),
    "linkedin": ("notifications", "comment"),
    "threads": ("activity",),
    "instagram": ("direct/inbox", "inbox"),
    "tiktok": ("comment",),
}

_HIGH_INTENT_KEYWORDS: tuple[str, ...] = (
    "怎么用",
    "求教程",
    "求链接",
    "哪里下载",
    "在哪下载",
    "多少钱",
    "怎么配置",
    "想要",
    "怎么买",
    "怎么获取",
    "求分享",
    "能发我",
    "教程",
    "链接",
    "开源地址",
    "部署",
    "怎么联系",
    "联系方式",
    "加微信",
    "怎么加",
    "私信",
    "合作",
    "怎么合作",
    "咨询",
)

_NEGATIVE_KEYWORDS: tuple[str, ...] = (
    "骗人",
    "没用",
    "垃圾",
    "广告",
    "抄袭",
    "假的",
    "智商税",
    "割韭菜",
    "吹牛",
    "太假",
)

_EN_HIGH_INTENT_KEYWORDS: tuple[str, ...] = (
    "how much",
    "price",
    "pricing",
    "link",
    "where to buy",
    "download",
    "how to use",
    "tutorial",
    "interested",
    "contact",
    "collab",
    "collaboration",
    "demo",
    "trial",
    "open source",
    "github",
    "waitlist",
    "dm",
)

_EN_NEGATIVE_KEYWORDS: tuple[str, ...] = (
    "scam",
    "fake",
    "spam",
    "useless",
    "trash",
    "garbage",
    "clickbait",
    "overpriced",
)


def _compile_en_keyword_patterns(keywords: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    patterns: list[re.Pattern[str]] = []
    for kw in keywords:
        escaped = re.escape(kw).replace(r"\ ", r"[\s-]+")
        patterns.append(re.compile(rf"\b{escaped}\b", re.IGNORECASE))
    return tuple(patterns)


_EN_HIGH_INTENT_PATTERNS: tuple[re.Pattern[str], ...] = _compile_en_keyword_patterns(_EN_HIGH_INTENT_KEYWORDS)
_EN_NEGATIVE_PATTERNS: tuple[re.Pattern[str], ...] = _compile_en_keyword_patterns(_EN_NEGATIVE_KEYWORDS)
_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
_EN_WORD_RE = re.compile(r"[A-Za-z]{2,}")


def _validate_loopback_cdp_url(cdp_url: str) -> str:
    base = (cdp_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme.lower() not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"CDP URL must be loopback-only (127.0.0.1/localhost): {cdp_url!r}")
    return base


def _is_loopback_port_open(cdp_url: str, timeout_s: float = 0.2) -> bool:
    """Fast loopback-only TCP probe to skip offline CDP ports without blocking."""
    validated = _validate_loopback_cdp_url(cdp_url)
    parsed = urllib.parse.urlparse(validated)
    host = (parsed.hostname or "127.0.0.1").strip()
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    timeout = max(0.05, float(timeout_s))
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _normalize_platform_filter(
    platforms: list[str] | tuple[str, ...] | set[str] | None,
) -> set[str] | None:
    if platforms is None:
        return None
    expanded: set[str] = set()
    for raw in platforms:
        key = str(raw or "").strip().lower()
        if not key:
            continue
        if key == "all":
            expanded.update(COMMENT_PAGE_URLS.keys())
        elif key == "domestic":
            expanded.update(DOMESTIC_COMMENT_PLATFORMS)
        elif key == "global":
            expanded.update(GLOBAL_COMMENT_PLATFORMS)
        elif key in COMMENT_PAGE_URLS:
            expanded.add(key)
    return expanded


def _collect_project_benchmark_redact_names(project: dict[str, Any] | None) -> list[str]:
    """Collect deduplicated benchmark account names/IDs for a project while excluding its own name."""
    if not isinstance(project, dict):
        return []
    own_name = str(project.get("name") or "").strip()
    own_low = own_name.lower()
    out: list[str] = []
    seen: set[str] = set()
    for acc in project.get("benchmark_accounts") or []:
        if not isinstance(acc, dict):
            continue
        for raw_n in (acc.get("name"), acc.get("id"), acc.get("account_name"), acc.get("account_id")):
            s = str(raw_n or "").strip()
            if len(s) < 2:
                continue
            if own_name and (s == own_name or (s.isascii() and own_name.isascii() and s.lower() == own_low)):
                continue
            low = s.lower()
            if low not in seen:
                seen.add(low)
                out.append(s)
    return out


def collect_project_comment_scan_targets(
    store: ProjectStore,
    project_id: str,
    *,
    primary_cdp_url: str | None = None,
    platforms: list[str] | tuple[str, ...] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Collect loopback CDP scan targets for all enabled platforms and matrix accounts of a project.

    - Core domestic 4 platforms (xiaohongshu/douyin/channels/wechat) with account_id == 'default'
      are grouped onto the project's primary CDP port (resolve_project_cdp_url or primary_cdp_url).
    - Extra domestic 3 platforms (zhihu/bilibili/toutiao), overseas 6 platforms (including 'default'),
      and any non-default matrix sub-account (account_id != 'default') map to their isolated
      9300..9499 loopback port via resolve_account_cdp_url(project_id, plat, account_id).
    """
    project = store.get_project(project_id)
    if not project:
        return []

    resolved_primary = _validate_loopback_cdp_url(primary_cdp_url or resolve_project_cdp_url(project_id))
    allowed_platforms = _normalize_platform_filter(platforms)

    disabled_platforms: set[str] = set()
    for entry in project.get("platforms") or []:
        if not isinstance(entry, dict):
            continue
        plat_key = str(entry.get("platform") or "").strip().lower()
        if plat_key and not bool(entry.get("enabled", True)):
            disabled_platforms.add(plat_key)

    accounts = store.list_platform_accounts(project_id)
    grouped: dict[str, dict[str, Any]] = {}
    ordered_urls: list[str] = []

    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        plat = str(acc.get("platform") or "").strip().lower()
        if plat not in COMMENT_PAGE_URLS:
            continue
        if plat in disabled_platforms:
            continue
        if allowed_platforms is not None and plat not in allowed_platforms:
            continue
        if not bool(acc.get("enabled", True)):
            continue

        aid = str(acc.get("account_id") or "default").strip().lower() or "default"
        display_name = str(acc.get("display_name") or ("默认主号" if aid == "default" else aid)).strip()
        is_primary_slot = plat in CORE_DOMESTIC_COMMENT_PLATFORMS and aid == "default"
        target_cdp_url = (
            resolved_primary
            if is_primary_slot
            else _validate_loopback_cdp_url(resolve_account_cdp_url(project_id, plat, aid))
        )

        bucket = grouped.get(target_cdp_url)
        if bucket is None:
            bucket = {
                "cdp_url": target_cdp_url,
                "is_primary": is_primary_slot,
                "platforms": [],
                "accounts": [],
            }
            grouped[target_cdp_url] = bucket
            ordered_urls.append(target_cdp_url)
        elif is_primary_slot:
            bucket["is_primary"] = True

        if plat not in bucket["platforms"]:
            bucket["platforms"].append(plat)
        bucket["accounts"].append(
            {
                "platform": plat,
                "account_id": aid,
                "display_name": display_name,
            }
        )

    # Ensure primary port bucket appears first when present
    ordered_urls.sort(key=lambda u: 0 if grouped[u]["is_primary"] else 1)
    return [grouped[u] for u in ordered_urls]


def build_wechat_comments_url(current_url: str) -> str:
    """Build WeChat Official Account latest-comments URL from an authenticated mp.weixin.qq.com URL."""
    raw = str(current_url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").strip().lower()
    if host != "mp.weixin.qq.com":
        return ""
    token_values = urllib.parse.parse_qs(parsed.query).get("token") or []
    token = str(token_values[0] if token_values else "").strip()
    if not token:
        return ""
    return (
        "https://mp.weixin.qq.com/misc/appmsgcomment"
        "?action=list_latest_comment&begin=0&count=10&sendtype=MASSSEND&scene=1"
        f"&token={urllib.parse.quote(token, safe='')}&lang=zh_CN"
    )


def parse_wechat_comment_entries(
    raw_entries: list[dict[str, Any]],
    *,
    fallback_title: str = "",
    extra_redact_names: list[str] | tuple[str, ...] | None = None,
) -> list[dict[str, str]]:
    """Normalize and redact WeChat `.comment-list__item` DOM entries (read-only)."""
    clean_fallback_title = redact_benchmark_mentions(
        " ".join(str(fallback_title or "").split()),
        extra_names=extra_redact_names,
    ).strip()
    normalized: list[dict[str, str]] = []
    for entry in raw_entries or []:
        if not isinstance(entry, dict):
            continue
        content = redact_benchmark_mentions(
            " ".join(str(entry.get("content") or "").split()),
            extra_names=extra_redact_names,
        ).strip()
        if not content:
            continue
        author = (
            redact_benchmark_mentions(
                " ".join(str(entry.get("author") or "").split()),
                extra_names=extra_redact_names,
            ).strip()
            or "读者"
        )
        post_title = (
            redact_benchmark_mentions(
                " ".join(str(entry.get("post_title") or "").split()),
                extra_names=extra_redact_names,
            ).strip()
            or clean_fallback_title
        )
        normalized.append(
            {
                "platform": "wechat",
                "author": author,
                "post_title": post_title,
                "content": content,
            }
        )
    return normalized


def is_english_comment(content: str) -> bool:
    """Return True when the comment text is predominantly English."""
    text = str(content or "").strip()
    if not text:
        return False
    cjk_count = len(_CJK_CHAR_RE.findall(text))
    ascii_letters = len(_ASCII_LETTER_RE.findall(text))
    en_words = _EN_WORD_RE.findall(text)
    if not en_words:
        return False
    if cjk_count == 0:
        return ascii_letters >= 3 or len(en_words) >= 2
    return len(en_words) >= 5 and ascii_letters >= cjk_count * 6


def classify_comment_intent(content: str) -> str:
    """Classify a user comment into 'high', 'negative', or 'normal' (bilingual ZH/EN)."""
    text = str(content or "").strip()
    if not text:
        return "normal"
    low = text.lower()
    if any(kw in low for kw in _NEGATIVE_KEYWORDS) or any(pat.search(text) for pat in _EN_NEGATIVE_PATTERNS):
        return "negative"
    if any(kw in low for kw in _HIGH_INTENT_KEYWORDS) or any(pat.search(text) for pat in _EN_HIGH_INTENT_PATTERNS):
        return "high"
    return "normal"


def _has_live_llm_credentials() -> bool:
    """Check whether either DEEPSEEK_API_KEY or unified SG_GATEWAY_TOKEN is active."""
    api_key, _, _ = resolve_llm_credentials()
    if api_key:
        return True
    gw_token = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
    return bool(gw_token) and not gw_token.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_"))


def _build_local_reply_drafts(
    content: str,
    intent: str,
    platform: str,
    *,
    use_english: bool = False,
) -> list[str]:
    """Generate 2 natural, non-salesy human reply drafts without external API calls."""
    if use_english:
        if intent == "high":
            return [
                "Thanks for asking! I pinned the full walkthrough and setup notes on my profile—happy to answer any specific step right here.",
                "Glad this caught your eye! Drop which part of the workflow you're trying to set up and I'll share the exact steps.",
            ]
        if intent == "negative":
            return [
                "Fair point—every workflow is different. This is just what worked cleanly in our own tests, happy to hear what didn't click for you.",
                "Totally get the skepticism! We only shared our hands-on notes here and it's definitely not one-size-fits-all. Always open to better ideas.",
            ]
        return [
            "Appreciate the support! Really glad this was helpful—more hands-on breakdowns coming soon.",
            "Totally agree! How are you handling this in your own workflow? Would love to hear your take.",
        ]

    if intent == "high":
        return [
            "谢谢关注！我把详细步骤和避坑点整理好了，你先看下置顶/主页合集，有卡住的地方直接评论问我～",
            "太巧了我也踩过同款坑！最核心的是先跑通本地环境再一步步配，需要具体哪一步的思路我直接回你。",
        ]
    if intent == "negative":
        return [
            "感谢指正！每个人的使用场景确实不一样，我们也是按自己实测过程如实记录的，欢迎聊聊你遇到的具体情况。",
            "理解你的顾虑～这篇只是分享我们实测下来顺手的做法，确实不是万能方案，有更好的思路欢迎评论区交流。",
        ]
    return [
        "谢谢支持！能帮到你或者带来一点启发就太开心啦，后面继续分享实测干货～",
        "哈哈哈同感！你平时遇到这类情况一般怎么处理？欢迎评论区一起聊聊。",
    ]


def generate_reply_drafts(
    content: str,
    *,
    platform: str,
    post_title: str = "",
    project_brief: dict[str, Any] | None = None,
    dry_run: bool = False,
    extra_redact_names: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Classify comment intent and draft 2 natural human replies (NEVER auto-posts)."""
    if not DRAFT_ONLY or not REPLY_DRAFT_ONLY:
        raise RuntimeError("REPLY_DRAFT_ONLY safety invariant violated")

    plat = str(platform or "").strip().lower()
    clean_content = redact_benchmark_mentions(str(content or ""), extra_names=extra_redact_names).strip()
    clean_title = redact_benchmark_mentions(str(post_title or ""), extra_names=extra_redact_names).strip()
    intent = classify_comment_intent(clean_content)
    use_english = plat in GLOBAL_COMMENT_PLATFORMS or is_english_comment(clean_content)
    fallback_drafts = _build_local_reply_drafts(clean_content, intent, plat, use_english=use_english)

    if not dry_run and _has_live_llm_credentials() and clean_content:
        try:
            brief = project_brief if isinstance(project_brief, dict) else {}
            if use_english:
                persona = str(brief.get("persona") or "a friendly, hands-on indie builder sharing practical takeaways").strip()
                sys_prompt = (
                    "You are a creator's comment reply drafting assistant (draft-only, NEVER auto-post).\n"
                    f"Creator persona: {persona}\n"
                    "Rules:\n"
                    "1. Reply in idiomatic, concise, conversational English like a real human peer. Never sound robotic, never hard-sell, and NEVER mention any competitor or benchmark account name.\n"
                    "2. Output 2 distinct English reply drafts: [short warm reply, helpful practical reply], 12-45 words each.\n"
                    '3. Return strictly valid JSON only: {"intent": "high|normal|negative", "reply_drafts": ["draft1", "draft2"]}'
                )
                usr_prompt = (
                    f"Platform: {PLATFORM_LABELS.get(plat, plat)}\n"
                    f"Original post title: {clean_title or 'N/A'}\n"
                    f"User comment: {clean_content}\n"
                )
            else:
                persona = str(brief.get("persona") or "真诚、口语化、有干货的一线实践者").strip()
                sys_prompt = (
                    "你是自媒体创作者的评论回复助手，只拟草稿不自动发送。\n"
                    f"账号人设：{persona}\n"
                    "要求：\n"
                    "1. 像真人朋友聊天一样口语化、高情商，绝不官腔、绝不硬推销、绝不提及任何对标账号名。\n"
                    "2. 输出 2 条不同风格的回复草稿：[短平快真人版, 暖心干货版]，每条 20~65 字。\n"
                    '3. 仅返回合法 JSON：{"intent": "high|normal|negative", "reply_drafts": ["草稿1", "草稿2"]}'
                )
                usr_prompt = (
                    f"平台：{PLATFORM_LABELS.get(plat, plat)}\n"
                    f"原帖标题：{clean_title or '未提供'}\n"
                    f"用户评论：{clean_content}\n"
                )
            raw = call_deepseek(sys_prompt, usr_prompt)
            if isinstance(raw, dict):
                raw_intent = str(raw.get("intent") or intent).strip().lower()
                if raw_intent in ("high", "normal", "negative"):
                    intent = raw_intent
                raw_drafts = raw.get("reply_drafts")
                if isinstance(raw_drafts, list):
                    cleaned = [
                        redact_benchmark_mentions(str(d), extra_names=extra_redact_names).strip()
                        for d in raw_drafts
                        if redact_benchmark_mentions(str(d), extra_names=extra_redact_names).strip()
                    ][:2]
                    if len(cleaned) >= 2:
                        return {"intent": intent, "reply_drafts": cleaned}
        except Exception:
            pass

    return {
        "intent": intent,
        "reply_drafts": [
            redact_benchmark_mentions(d, extra_names=extra_redact_names) for d in fallback_drafts
        ],
    }


def build_comments_wecom_markdown(project_name: str, comments: list[dict[str, Any]]) -> str:
    """Build WeCom Markdown alert highlighting high-intent comments and AI reply drafts across all 13 platforms."""
    total = len(comments)
    high_cnt = sum(1 for c in comments if c.get("intent") == "high")
    lines = [
        f"## 💬 评论助手新提醒 · {project_name}",
        f"> 本次新发现 **{total}** 条评论（其中 **🔥 高意向 {high_cnt} 条**）｜🛡️ 仅拟草稿，请人工复制回复，绝不自动发评",
        "",
    ]
    for idx, item in enumerate(comments[:8], start=1):
        raw_plat = str(item.get("platform") or "").strip().lower()
        plat = PLATFORM_LABELS.get(raw_plat, raw_plat)
        intent = str(item.get("intent") or "normal")
        badge = "🔥 高意向" if intent == "high" else ("⚠️ 质疑吐槽" if intent == "negative" else "💬 普通互动")
        author = str(item.get("author") or ("Reader" if raw_plat in GLOBAL_COMMENT_PLATFORMS else "匿名用户"))
        content = str(item.get("content") or "")
        drafts = item.get("reply_drafts") or []
        lines.append(f"### {idx}. [{plat}] {badge} · {author}")
        lines.append(f"- **原评论**：{content}")
        for d_idx, draft_text in enumerate(drafts[:2], start=1):
            lines.append(f"- **回复草稿 {d_idx}**：{draft_text}")
        lines.append("")
    lines.append("请前往 `http://127.0.0.1:8787/`「💬 评论助手」一键复制回复草稿并人工回复。")
    return "\n".join(lines).strip()


def send_comments_wecom_alert(markdown_text: str, *, timeout: int = 10) -> bool:
    """Send comment alert Markdown to WECOM_WEBHOOK_URL (returns False safely when unset)."""
    webhook = os.environ.get("WECOM_WEBHOOK_URL", "").strip()
    if not webhook or "REPLACE_WITH" in webhook or not webhook.startswith(("http://", "https://")):
        return False
    payload = json.dumps(
        {"msgtype": "markdown", "markdown": {"content": markdown_text}},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=payload,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        return int(body.get("errcode", -1)) == 0
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _scrape_live_comments_readonly(
    cdp_url: str | None = None,
    *,
    targets: list[dict[str, Any]] | None = None,
    extra_redact_names: list[str] | tuple[str, ...] | None = None,
    probe_timeout_s: float = 0.2,
    return_meta: bool = False,
) -> list[dict[str, str]] | dict[str, Any]:
    """Read-only CDP scan across open platform comment pages (NEVER clicks send/reply/like)."""
    effective_targets: list[dict[str, Any]] = []
    if targets is not None:
        for tgt in targets:
            if not isinstance(tgt, dict):
                continue
            url = _validate_loopback_cdp_url(str(tgt.get("cdp_url") or ""))
            plats = [
                str(p).strip().lower()
                for p in (tgt.get("platforms") or [])
                if str(p).strip().lower() in COMMENT_PAGE_URLS
            ]
            if plats:
                effective_targets.append({"cdp_url": url, "platforms": plats})
    elif cdp_url:
        effective_targets.append(
            {
                "cdp_url": _validate_loopback_cdp_url(cdp_url),
                "platforms": list(COMMENT_PAGE_URLS.keys()),
            }
        )

    collected: list[dict[str, str]] = []
    scanned_platforms: list[str] = []
    scanned_ports: list[str] = []
    skipped_offline_ports: list[str] = []

    if not effective_targets:
        if return_meta:
            return {
                "comments": collected,
                "scanned_platforms": scanned_platforms,
                "scanned_ports": scanned_ports,
                "skipped_offline_ports": skipped_offline_ports,
            }
        return collected

    # Fast parallel loopback TCP pre-probe to skip offline isolated ports immediately
    unique_urls = list(dict.fromkeys(t["cdp_url"] for t in effective_targets))
    probe_results: dict[str, bool] = {}
    if len(unique_urls) == 1:
        u = unique_urls[0]
        probe_results[u] = _is_loopback_port_open(u, timeout_s=probe_timeout_s)
    else:
        max_workers = min(12, len(unique_urls))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {
                pool.submit(_is_loopback_port_open, u, probe_timeout_s): u for u in unique_urls
            }
            for fut, u in fut_map.items():
                try:
                    probe_results[u] = bool(fut.result())
                except Exception:
                    probe_results[u] = False

    online_targets: list[dict[str, Any]] = []
    for tgt in effective_targets:
        u = tgt["cdp_url"]
        if probe_results.get(u, False):
            online_targets.append(tgt)
        elif u not in skipped_offline_ports:
            skipped_offline_ports.append(u)

    if not online_targets:
        if return_meta:
            return {
                "comments": collected,
                "scanned_platforms": scanned_platforms,
                "scanned_ports": scanned_ports,
                "skipped_offline_ports": skipped_offline_ports,
            }
        return collected

    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        if return_meta:
            return {
                "comments": collected,
                "scanned_platforms": scanned_platforms,
                "scanned_ports": scanned_ports,
                "skipped_offline_ports": skipped_offline_ports,
            }
        return collected

    try:
        with sync_playwright() as p:
            for tgt in online_targets:
                target_cdp_url = tgt["cdp_url"]
                try:
                    browser = p.chromium.connect_over_cdp(target_cdp_url)
                    context = browser.contexts[0] if browser.contexts else None
                except Exception:
                    if target_cdp_url not in skipped_offline_ports:
                        skipped_offline_ports.append(target_cdp_url)
                    continue
                if context is None:
                    continue
                if target_cdp_url not in scanned_ports:
                    scanned_ports.append(target_cdp_url)
                pages = list(context.pages)
                for plat in tgt["platforms"]:
                    comment_url = COMMENT_PAGE_URLS.get(plat)
                    if not comment_url:
                        continue
                    page = match_platform_page(pages, plat)
                    if page is None:
                        continue
                    if plat not in scanned_platforms:
                        scanned_platforms.append(plat)
                    try:
                        # Read-only extraction from existing comment text nodes without clicking any write/submit controls
                        if plat == "wechat":
                            target_url = build_wechat_comments_url(page.url or "")
                            if target_url and "appmsgcomment" not in (page.url or "").lower():
                                page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                                page.wait_for_timeout(1800)
                            wx_payload = page.evaluate(
                                """() => {
                                    const titleNode = document.querySelector('.article-list__item-current .article-list__item-title');
                                    const activeTitle = (titleNode ? titleNode.innerText : (document.title || '')).trim();
                                    const cards = Array.from(document.querySelectorAll('.comment-list__item')).slice(0, 20);
                                    const items = cards.map((card) => {
                                        const nickNode = card.querySelector('.comment-nickname');
                                        const textNode = card.querySelector('.comment-text');
                                        return {
                                            author: nickNode ? (nickNode.innerText || '').trim() : '',
                                            content: textNode ? (textNode.innerText || '').trim() : '',
                                            post_title: activeTitle,
                                        };
                                    });
                                    return { activeTitle, items };
                                }"""
                            )
                            if isinstance(wx_payload, dict):
                                wx_items = wx_payload.get("items")
                                wx_title = str(wx_payload.get("activeTitle") or "")
                                if isinstance(wx_items, list):
                                    collected.extend(
                                        parse_wechat_comment_entries(
                                            wx_items,
                                            fallback_title=wx_title,
                                            extra_redact_names=extra_redact_names,
                                        )
                                    )
                            continue

                        ready_hints = _COMMENT_URL_READY_HINTS.get(plat, ("comment",))
                        curr_low = (page.url or "").lower()
                        if not any(h in curr_low for h in ready_hints):
                            page.goto(comment_url, wait_until="domcontentloaded", timeout=15000)
                            page.wait_for_timeout(1200)

                        plat_sels = PLATFORM_COMMENT_SELECTORS.get(plat, ())
                        selectors = list(plat_sels) + [
                            s for s in _FALLBACK_COMMENT_SELECTORS if s not in plat_sels
                        ]
                        default_author = "Reader" if plat in GLOBAL_COMMENT_PLATFORMS else "读者"
                        raw_items = page.evaluate(
                            """([sels, fallbackAuthor]) => {
                                const out = [];
                                const seen = new Set();
                                for (const s of sels) {
                                    let nodes = [];
                                    try {
                                        nodes = Array.from(document.querySelectorAll(s));
                                    } catch (_e) {
                                        continue;
                                    }
                                    if (!nodes.length) continue;
                                    for (const n of nodes.slice(0, 16)) {
                                        const txt = (n.innerText || '').trim().replace(/\\s+/g, ' ');
                                        if (!txt || txt.length < 4 || txt.length > 400 || seen.has(txt)) continue;
                                        seen.add(txt);
                                        out.push({
                                            author: fallbackAuthor,
                                            post_title: (document.title || '').trim(),
                                            content: txt,
                                        });
                                        if (out.length >= 12) break;
                                    }
                                    if (out.length) break;
                                }
                                return out;
                            }""",
                            [selectors, default_author],
                        )
                        if isinstance(raw_items, list):
                            for item in raw_items:
                                if not isinstance(item, dict):
                                    continue
                                clean_txt = redact_benchmark_mentions(
                                    str(item.get("content") or ""),
                                    extra_names=extra_redact_names,
                                ).strip()
                                if not clean_txt:
                                    continue
                                clean_author = (
                                    redact_benchmark_mentions(
                                        str(item.get("author") or default_author),
                                        extra_names=extra_redact_names,
                                    ).strip()
                                    or default_author
                                )
                                clean_title = redact_benchmark_mentions(
                                    str(item.get("post_title") or ""),
                                    extra_names=extra_redact_names,
                                ).strip()
                                collected.append(
                                    {
                                        "platform": plat,
                                        "author": clean_author,
                                        "post_title": clean_title,
                                        "content": clean_txt,
                                    }
                                )
                    except Exception:
                        continue
    except Exception:
        pass

    if return_meta:
        return {
            "comments": collected,
            "scanned_platforms": scanned_platforms,
            "scanned_ports": scanned_ports,
            "skipped_offline_ports": skipped_offline_ports,
        }
    return collected


def _build_dry_run_sample_comments() -> list[dict[str, str]]:
    return [
        {
            "platform": "xiaohongshu",
            "author": "林小北",
            "post_title": "本地自动化提效实测",
            "content": "请问这个本地工作流怎么配置？求教程链接，非常想要！",
        },
        {
            "platform": "douyin",
            "author": "阿哲做产品",
            "post_title": "4平台差异化创作复盘",
            "content": "讲得很实在，已经收藏了，周末照着搭一套试试。",
        },
        {
            "platform": "channels",
            "author": "路人甲",
            "post_title": "省下80%视频制作成本",
            "content": "真的假的，别又是吹牛广告吧？实测真的能跑通吗？",
        },
    ]


def run_comment_scan(
    *,
    project_id: str = "petenna",
    db_path: Path | str = Path("data/social_growth.db"),
    cdp_url: str | None = None,
    dry_run: bool = False,
    notify_wecom: bool = False,
    platforms: list[str] | None = None,
) -> dict[str, Any]:
    """Scan up to 13 platforms + matrix accounts read-only, draft bilingual replies, deduplicate in SQLite, and optionally notify WeCom."""
    if not DRAFT_ONLY or not REPLY_DRAFT_ONLY:
        raise RuntimeError("REPLY_DRAFT_ONLY safety invariant violated")

    resolved_cdp_url = _validate_loopback_cdp_url(cdp_url or resolve_project_cdp_url(project_id))

    with ProjectStore(db_path) as store:
        project = store.get_project(project_id)
        if not project:
            return {
                "ok": False,
                "draft_only": DRAFT_ONLY,
                "reply_draft_only": REPLY_DRAFT_ONLY,
                "error": f"Project not found: {project_id}",
            }
        project_name = str(project.get("name") or project_id)
        project_brief = project.get("product_brief") if isinstance(project.get("product_brief"), dict) else None
        redact_names = _collect_project_benchmark_redact_names(project)
        scan_targets = collect_project_comment_scan_targets(
            store,
            project_id,
            primary_cdp_url=resolved_cdp_url,
            platforms=platforms,
        )

    scanned_platforms: list[str] = []
    scanned_ports: list[str] = []
    skipped_offline_ports: list[str] = []

    if dry_run:
        allowed_plats = _normalize_platform_filter(platforms)
        sample_comments = _build_dry_run_sample_comments()
        if allowed_plats is not None:
            raw_comments = [
                c for c in sample_comments if str(c.get("platform") or "").strip().lower() in allowed_plats
            ]
        else:
            raw_comments = sample_comments
        scanned_platforms = list(
            dict.fromkeys(
                str(c.get("platform") or "").strip().lower()
                for c in raw_comments
                if str(c.get("platform") or "").strip()
            )
        )
        scanned_ports = [resolved_cdp_url]
    else:
        scrape_res = _scrape_live_comments_readonly(
            targets=scan_targets,
            extra_redact_names=redact_names,
            return_meta=True,
        )
        if isinstance(scrape_res, dict):
            raw_comments = list(scrape_res.get("comments") or [])
            scanned_platforms = list(scrape_res.get("scanned_platforms") or [])
            scanned_ports = list(scrape_res.get("scanned_ports") or [])
            skipped_offline_ports = list(scrape_res.get("skipped_offline_ports") or [])
        else:
            raw_comments = list(scrape_res or [])
            scanned_platforms = list(
                dict.fromkeys(
                    str(c.get("platform") or "").strip().lower()
                    for c in raw_comments
                    if str(c.get("platform") or "").strip()
                )
            )
            scanned_ports = [resolved_cdp_url] if raw_comments else []

    new_comments: list[dict[str, Any]] = []
    skipped_duplicates = 0
    with ProjectStore(db_path) as store:
        for item in raw_comments:
            plat = str(item.get("platform") or "xiaohongshu").strip().lower()
            default_author = "Reader" if plat in GLOBAL_COMMENT_PLATFORMS else "读者"
            author = (
                redact_benchmark_mentions(
                    str(item.get("author") or default_author),
                    extra_names=redact_names,
                ).strip()
                or default_author
            )
            post_title = redact_benchmark_mentions(
                str(item.get("post_title") or ""),
                extra_names=redact_names,
            ).strip()
            content = redact_benchmark_mentions(
                str(item.get("content") or ""),
                extra_names=redact_names,
            ).strip()
            if not content:
                continue
            drafted = generate_reply_drafts(
                content,
                platform=plat,
                post_title=post_title,
                project_brief=project_brief,
                dry_run=dry_run,
                extra_redact_names=redact_names,
            )
            rec, is_new = store.upsert_comment_record(
                project_id,
                platform=plat,
                author=author,
                post_title=post_title,
                content=content,
                intent=drafted["intent"],
                reply_drafts=drafted["reply_drafts"],
            )
            if is_new:
                new_comments.append(rec)
            else:
                skipped_duplicates += 1
        all_pending = store.list_comment_records(project_id, status="pending", limit=100)

    wecom_markdown = build_comments_wecom_markdown(project_name, new_comments) if new_comments else ""
    wecom_sent = False
    if notify_wecom and not dry_run and new_comments:
        wecom_sent = send_comments_wecom_alert(wecom_markdown)

    return {
        "ok": True,
        "draft_only": DRAFT_ONLY,
        "reply_draft_only": REPLY_DRAFT_ONLY,
        "project_id": project_id,
        "cdp_url": resolved_cdp_url,
        "dry_run": dry_run,
        "scanned_count": len(raw_comments),
        "new_count": len(new_comments),
        "skipped_duplicate_count": skipped_duplicates,
        "pending_count": len(all_pending),
        "high_intent_count": sum(1 for c in all_pending if c.get("intent") == "high"),
        "scanned_platforms": scanned_platforms,
        "scanned_ports": scanned_ports,
        "skipped_offline_ports": skipped_offline_ports,
        "wecom_sent": wecom_sent,
        "wecom_markdown": wecom_markdown,
        "new_comments": new_comments,
        "comments": all_pending,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only 13-platform bilingual comment radar & WeCom reply draft notifier (REPLY_DRAFT_ONLY = True)."
    )
    parser.add_argument("--project", default="petenna", help="Target project_id (default: petenna)")
    parser.add_argument("--db", default="data/social_growth.db", help="SQLite DB path")
    parser.add_argument("--cdp-url", default=None, help="Loopback CDP URL (default: per-project isolated port)")
    parser.add_argument("--platforms", default=None, help="Optional comma-separated platforms or domestic/global")
    parser.add_argument("--dry-run", action="store_true", help="Offline sample comment scan (no browser, no WeCom)")
    parser.add_argument("--notify-wecom", action="store_true", help="Send WeCom Markdown alert for new comments")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    plats = (
        [p.strip().lower() for p in str(args.platforms).split(",") if p.strip()]
        if args.platforms
        else None
    )
    res = run_comment_scan(
        project_id=args.project,
        db_path=args.db,
        cdp_url=args.cdp_url,
        dry_run=args.dry_run,
        notify_wecom=args.notify_wecom,
        platforms=plats,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
