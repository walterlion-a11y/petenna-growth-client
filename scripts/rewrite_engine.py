#!/usr/bin/env python3
"""Benchmark source article downloader + anti-AI human rewrite engine for 4 distinct platforms.

Pure Python 3 stdlib.
STRICT SAFETY INVARIANTS:
- DRAFT_ONLY = True (never auto-publishes; only downloads public sources, rewrites, and saves drafts).
- SSRF-guarded via benchmark_fetcher.is_safe_public_http_url.
- Outputs 100% compatible 4-platform bundle structure (xiaohongshu/douyin/channels/wechat)
  for push_to_draft_box.py --keep-open.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from benchmark_fetcher import (  # noqa: E402
    is_safe_public_http_url,
    parse_public_article_html,
)
from card_renderer import (  # noqa: E402
    CARD_HEIGHT,
    CARD_WIDTH,
    WECHAT_COVER_HEIGHT,
    WECHAT_COVER_WIDTH,
    WECHAT_DIAGRAM_HEIGHT,
    WECHAT_DIAGRAM_WIDTH,
    markdown_to_wechat_html,
    render_card_html,
    render_html_batch_to_png,
    render_html_to_png,
    render_overseas_cover_html,
    render_wechat_cover_html,
    render_wechat_diagram_html,
    strip_cjk_for_english_visual,
)
from generate_daily_drafts import call_deepseek, scan_compliance  # noqa: E402
from image_generator import (  # noqa: E402
    discover_local_assets,
    generate_topic_visual,
    image_file_to_data_uri,
)


DRAFT_ONLY = True

ORIGINAL_INPUT_MODES: tuple[str, ...] = ("idea", "outline", "draft")
ORIGINAL_STYLE_PRESETS: tuple[str, ...] = ("sharp_opinion", "tutorial", "story", "deep_insight")

_ORIGINAL_STYLE_DESCRIPTIONS: dict[str, str] = {
    "sharp_opinion": "犀利观点：开门见山亮出反常识立场，金句利落、逻辑紧凑、敢说真话",
    "tutorial": "干货教程：步骤清晰、可执行清单、直接给出实操方法和避坑点",
    "story": "真实故事：从具体场景和个人经历切入，细节有画面感、情绪自然收尾",
    "deep_insight": "深度观察：抽丝剥茧讲透底层逻辑与行业趋势，克制理性、有信息增量",
}

_ORIGINAL_MODE_INSTRUCTIONS: dict[str, str] = {
    "idea": "输入模式为「一句话灵感」：围绕用户的一句话灵感展开有血有肉的真实场景、具体例子与清晰观点。",
    "outline": "输入模式为「要点/经历大纲」：严格保留用户提供的核心论点、真实立场与关键论据作为骨架，绝不胡编虚假数据或歪曲核心观点；严禁逐字照搬或简单拼接对话原话，必须彻底重构叙事节奏、钩子、金句与各平台爆款结构。",
    "draft": "输入模式为「已有初稿改编」：只保留用户的核心论点、真实立场与关键论据作为骨架，绝不胡编虚假数据或歪曲核心观点；严禁逐字照搬或简单拼接对话原话，必须彻底重构叙事节奏、钩子、金句与各平台爆款结构。",
}

AI_CLICHE_PATTERNS: tuple[str, ...] = (
    r"随着[^，。！？\n]{0,12}快速发展",
    r"总而言之",
    r"综上所述",
    r"值得注意的是",
    r"不仅如此",
    r"毋庸置疑",
    r"显而易见",
    r"赋能",
    r"抓手",
    r"闭环",
    r"矩阵",
    r"破局",
    r"生态位",
    r"颠覆性",
    r"一方面[^。！？\n]{1,30}另一方面",
    r"让我们拭目以待",
    r"在当今这个[^，。！？\n]{0,12}时代",
    r"不可否认的是",
    r"归根结底",
    r"正如我们所见",
    r"重磅推出",
    r"全方位",
    r"史诗级",
    r"开启[^，。！？\n]{0,8}新纪元",
)

_COMPILED_CLICHES = tuple(re.compile(pat, re.IGNORECASE) for pat in AI_CLICHE_PATTERNS)
_MECH_PARALLEL_RE = re.compile(
    r"(?:^|\n)\s*首先[，,:：].*?\n\s*其次[，,:：].*?\n\s*(?:最后|此外)[，,:：]",
    re.DOTALL,
)

AI_CLICHE_BLACKLIST_DISPLAY = (
    "随着…快速发展、总而言之、综上所述、值得注意的是、不仅如此、毋庸置疑、显而易见、"
    "赋能、抓手、闭环、矩阵、破局、生态位、颠覆性、一方面…另一方面、让我们拭目以待、"
    "在当今这个…时代、不可否认的是、归根结底、正如我们所见、重磅推出、全方位、史诗级"
)


def score_ai_flavor(text: str) -> dict[str, Any]:
    """Scan text for Chinese AI-flavored clichés and mechanical parallelism (0 = clean)."""
    raw = text or ""
    hits: list[str] = []
    seen: set[str] = set()
    for pat in _COMPILED_CLICHES:
        for m in pat.finditer(raw):
            token = m.group(0).strip()
            if token and token not in seen:
                seen.add(token)
                hits.append(token)
    if _MECH_PARALLEL_RE.search(raw):
        label = "机械排比(首先/其次/最后)"
        if label not in seen:
            seen.add(label)
            hits.append(label)

    score = min(100, len(hits) * 18)
    return {
        "score": score,
        "hits": hits,
        "is_clean": len(hits) == 0,
    }


def download_benchmark_source(
    url: str,
    *,
    fallback_title: str = "",
    timeout_s: int = 10,
    max_chars: int = 3500,
) -> dict[str, Any]:
    """Download public benchmark article text (SSRF-guarded); degrade gracefully if too short."""
    cleaned_url = (url or "").strip()
    if not is_safe_public_http_url(cleaned_url):
        raise ValueError("仅允许公开的 http/https 链接，已拦截本机或内网地址")

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    raw_bytes = b""
    fetch_ok = False
    for attempt in range(2):
        try:
            req = urllib.request.Request(cleaned_url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                raw_bytes = resp.read(3 * 1024 * 1024)
            fetch_ok = True
            break
        except (urllib.error.URLError, OSError, ValueError):
            if attempt == 0:
                time.sleep(0.4)

    if not fetch_ok or not raw_bytes:
        return {
            "url": cleaned_url,
            "title": fallback_title,
            "body": fallback_title,
            "downloaded": False,
        }

    html_text = raw_bytes.decode("utf-8", errors="replace")
    parsed = parse_public_article_html(html_text, fallback_url=cleaned_url, max_chars=max_chars)
    body = (parsed.get("excerpt") or "").strip()
    title = (parsed.get("title") or "").strip() or fallback_title
    if len(body) < 60:
        return {
            "url": cleaned_url,
            "title": fallback_title or title,
            "body": fallback_title or title,
            "downloaded": False,
        }
    return {
        "url": cleaned_url,
        "title": title,
        "body": body,
        "downloaded": True,
    }


DEFAULT_BENCHMARK_REDACT_NAMES: tuple[str, ...] = (
    "量子位",
    "机器之心",
    "新智元",
    "数字生命卡兹克",
    "QbitAI",
    "Synced",
)

AI_CLICHE_PHRASES: tuple[str, ...] = (
    "不可否认的是",
    "总而言之",
    "值得注意的是",
    "毫无疑问",
    "重塑行业格局",
    "赋能千行百业",
    "综上所述",
    "毋庸置疑",
    "不言而喻",
    "由此可见",
    "在当今这个时代",
    "随着科技的飞速发展",
    "让我们拭目以待",
)


def detect_and_clean_ai_cliches(text: str) -> tuple[str, list[str]]:
    """Detect and naturally strip high-frequency AI-cliche filler phrases while preserving line breaks."""
    raw = str(text or "")
    if not raw.strip():
        return "", []
    hits: list[str] = []
    cleaned = raw
    for phrase in sorted(AI_CLICHE_PHRASES, key=len, reverse=True):
        if phrase in cleaned:
            hits.append(phrase)
            cleaned = re.sub(rf"{re.escape(phrase)}[，,：:、\s]*", "", cleaned)

    lines_out: list[str] = []
    for ln in cleaned.splitlines():
        if not ln.strip():
            lines_out.append("")
            continue
        s = re.sub(r"[ \t]{2,}", " ", ln)
        s = re.sub(r"^[ \t]*[，,、；;]+[ \t]*", "", s)
        s = re.sub(r"([。！？!?])[，,、]+", r"\1", s)
        lines_out.append(s.strip())
    result = "\n".join(lines_out).strip() if "\n" in raw else (lines_out[0] if lines_out else "")
    return result, hits


def _extract_match_tokens(text: str) -> set[str]:
    clean = redact_benchmark_mentions(text or "")
    tokens: set[str] = set()
    for word in re.findall(r"[A-Za-z][A-Za-z0-9.+_-]{1,20}", clean):
        tokens.add(word.lower())
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", clean):
        for size in (2, 3):
            for i in range(0, max(0, len(chunk) - size + 1)):
                tokens.add(chunk[i : i + size])
    return tokens


_TECH_COMPOUND_PATTERNS: tuple[tuple[re.Pattern[str], Any], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])GPT[\s-]?(\d+(?:\.\d+)?[A-Za-z]?)(?![A-Za-z0-9])", re.IGNORECASE), lambda m: f"GPT{m.group(1)}"),
    (re.compile(r"(?<![A-Za-z0-9])Qwen[\s-]?(\d+(?:\.\d+)?)(?![A-Za-z0-9])", re.IGNORECASE), lambda m: f"Qwen{m.group(1)}"),
    (re.compile(r"(?<![A-Za-z0-9])Llama[\s-]?(\d+(?:\.\d+)?)(?![A-Za-z0-9])", re.IGNORECASE), lambda m: f"Llama{m.group(1)}"),
    (re.compile(r"(?<![A-Za-z0-9])Mac\s+mini(?![A-Za-z0-9])", re.IGNORECASE), lambda _m: "MacMini"),
    (re.compile(r"(?<![A-Za-z0-9])Mac\s+Studio(?![A-Za-z0-9])", re.IGNORECASE), lambda _m: "MacStudio"),
    (re.compile(r"(?<![A-Za-z0-9])Vibe\s+Coding(?![A-Za-z0-9])", re.IGNORECASE), lambda _m: "VibeCoding"),
    (re.compile(r"(?<![A-Za-z0-9])Claude\s+Code(?![A-Za-z0-9])", re.IGNORECASE), lambda _m: "ClaudeCode"),
    (re.compile(r"(?<![A-Za-z0-9])Apple\s+Intelligence(?![A-Za-z0-9])", re.IGNORECASE), lambda _m: "苹果AI"),
)

_TECH_ENTITY_LEXICON: tuple[str, ...] = (
    "OpenAI",
    "Anthropic",
    "Claude",
    "DeepSeek",
    "Gemini",
    "SpaceX",
    "NVIDIA",
    "OpenClaw",
    "iPhone",
    "Sora",
    "Cursor",
    "英伟达",
    "苹果AI",
    "AI芯片",
    "AI智能体",
    "具身智能",
    "人形机器人",
    "自动驾驶",
    "端侧大模型",
    "大模型",
    "人工智能",
    "神经网络",
    "机器人",
    "阿里",
    "千问",
    "谷歌",
    "字节",
    "腾讯",
    "华为",
    "马斯克",
    "库克",
    "算力",
    "芯片",
    "开源",
    "苹果",
)

_ASCII_TAG_STOPWORDS = frozenset(
    {"the", "and", "for", "with", "from", "this", "that", "new", "how", "why", "mac", "mini", "vibe", "coding"}
)


def _is_valid_short_tag_core(core: str, extra_redact_names: list[str] | None = None) -> bool:
    c = (core or "").strip()
    if len(c) < 2 or len(c) > 10:
        return False
    # Pure CJK tags capped at 6 chars so they stay crisp and never become sentence fragments
    if re.fullmatch(r"[\u4e00-\u9fff]+", c) and len(c) > 6:
        return False
    if redact_benchmark_mentions(c, extra_names=extra_redact_names) != c:
        return False
    return True


def extract_short_hashtags_from_text(
    title: str,
    body: str = "",
    *,
    extra_redact_names: list[str] | None = None,
    limit: int = 3,
) -> list[str]:
    """Extract 2~10 char concise tech/AI #hashtags from title+body with zero benchmark-account leaks."""
    max_n = max(0, int(limit))
    if max_n == 0:
        return []

    clean_title = redact_benchmark_mentions(title or "", extra_names=extra_redact_names)
    clean_body = redact_benchmark_mentions(body or "", extra_names=extra_redact_names)
    combined = f"{clean_title}\n{clean_body}".strip()
    if not combined:
        return []

    hits: list[tuple[int, int, str]] = []

    # 1. Compound / versioned tech terms (highest priority)
    for pat, fmt in _TECH_COMPOUND_PATTERNS:
        for m in pat.finditer(combined):
            core = fmt(m)
            if _is_valid_short_tag_core(core, extra_redact_names):
                hits.append((0, m.start(), core))

    # 2. Built-in high-frequency tech/AI entities
    for entity in _TECH_ENTITY_LEXICON:
        flags = re.IGNORECASE if entity.isascii() else 0
        pat = re.compile(rf"(?<![A-Za-z0-9]){re.escape(entity)}(?![A-Za-z0-9])", flags) if entity.isascii() else re.compile(re.escape(entity))
        m = pat.search(combined)
        if m and _is_valid_short_tag_core(entity, extra_redact_names):
            hits.append((1, m.start(), entity))

    # 3. Other clean ASCII product/brand words (e.g. Qwen, Grok, Tesla)
    for m in re.finditer(r"(?<![A-Za-z0-9])[A-Z][A-Za-z0-9]{2,9}(?![A-Za-z0-9])", combined):
        tok = m.group(0)
        if tok.lower() not in _ASCII_TAG_STOPWORDS and _is_valid_short_tag_core(tok, extra_redact_names):
            hits.append((2, m.start(), tok))

    hits.sort(key=lambda item: (item[1] >= len(clean_title), item[0], item[1]))
    result: list[str] = []
    seen: set[str] = set()
    for _, _, core in hits:
        key = core.lower()
        if key not in seen:
            seen.add(key)
            result.append(f"#{core}")
            if len(result) >= max_n:
                return result

    # 4. Fallback: concise 2~6 char Chinese topic phrases from title first, then body
    split_pat = re.compile(r"[，。！？；：、,\.!?;:\s（）()【】\[\]「」《》\"'“”\-—–|｜/的了在是和被把将对为与让用从到吗呢啊吧个们这那都也就]+")
    for source_chunk in (clean_title, clean_body):
        for seg in split_pat.split(source_chunk):
            cjk = "".join(re.findall(r"[\u4e00-\u9fff]+", seg))
            if len(cjk) < 2:
                continue
            cand = cjk[:6] if len(cjk) > 6 else cjk
            if _is_valid_short_tag_core(cand, extra_redact_names):
                key = cand.lower()
                if key not in seen:
                    seen.add(key)
                    result.append(f"#{cand}")
                    if len(result) >= max_n:
                        return result

    return result


def match_trending_hashtags(
    title: str,
    body: str = "",
    hot_trends: list[str] | None = None,
    *,
    limit: int = 2,
    extra_redact_names: list[str] | None = None,
) -> list[str]:
    """Match up to `limit` concise #hashtags from overlapping hot_trends, falling back to title/body extraction."""
    max_n = max(0, int(limit))
    if max_n == 0:
        return []

    result: list[str] = []
    seen: set[str] = set()

    if hot_trends:
        article_tokens = _extract_match_tokens(f"{title or ''} {body or ''}")
        if article_tokens:
            scored_trends: list[tuple[int, str]] = []
            for raw_trend in hot_trends:
                clean_trend = redact_benchmark_mentions(str(raw_trend or ""), extra_names=extra_redact_names)
                if not clean_trend:
                    continue
                overlap = len(article_tokens & _extract_match_tokens(clean_trend))
                if overlap > 0:
                    scored_trends.append((overlap, clean_trend))
            scored_trends.sort(key=lambda item: item[0], reverse=True)
            for _, clean_trend in scored_trends:
                for tag in extract_short_hashtags_from_text(
                    clean_trend,
                    "",
                    extra_redact_names=extra_redact_names,
                    limit=max_n,
                ):
                    key = tag.lower()
                    if key not in seen:
                        seen.add(key)
                        result.append(tag)
                        if len(result) >= max_n:
                            return result

    for tag in extract_short_hashtags_from_text(
        title or "",
        body or "",
        extra_redact_names=extra_redact_names,
        limit=max_n,
    ):
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            result.append(tag)
            if len(result) >= max_n:
                break
    return result


def redact_benchmark_mentions(
    text: str,
    extra_names: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Strip benchmark/source account names and media suffixes across all 4 platforms."""
    raw = str(text or "")
    if not raw.strip():
        return ""

    names_list: list[str] = []
    seen: set[str] = set()
    for item in (*DEFAULT_BENCHMARK_REDACT_NAMES, *(extra_names or ())):
        val = str(item or "").strip()
        if len(val) >= 2 and val.lower() not in seen:
            seen.add(val.lower())
            names_list.append(val)
    names_list.sort(key=len, reverse=True)

    def _clean_line(line: str) -> str:
        out = line
        for name in names_list:
            esc = re.escape(name)
            flags = re.IGNORECASE
            out = re.sub(
                rf"[（(【\[]\s*(?:来源|转载自|转自|源自|Via|via|by)?\s*[：:·]?\s*{esc}\s*[）)】\]]",
                "",
                out,
                flags=flags,
            )
            out = re.sub(rf"[「“\"]\s*{esc}\s*[」”\"]", "", out, flags=flags)
            out = re.sub(rf"据\s*{esc}\s*(?:最新)?(?:报道|消息|称|获悉|披露|透露)", "", out, flags=flags)
            out = re.sub(rf"{esc}\s*(?:最新)?(?:独家)?(?:报道|消息|讯|发布|整理|出品)", "", out, flags=flags)
            out = re.sub(rf"(?:来源|转自|作者|公众号)\s*[：:]\s*{esc}", "", out, flags=flags)
            out = re.sub(rf"[ \t]*[-—–|｜·/][ \t]*{esc}(?=[ \t]|$|[，。！？,!?])", "", out, flags=flags)
            out = re.sub(rf"@?{esc}", "", out, flags=flags)

        out = re.sub(r"[ \t]{2,}", " ", out)
        out = re.sub(r"[ \t]*[-—–|｜·:：][ \t]*$", "", out)
        out = re.sub(r"^[ \t]*[，,、\-—–|｜·:：]+[ \t]*", "", out)
        out = re.sub(r"[ \t]+([，。！？；：、,!?])", r"\1", out)
        return out.strip()

    if "\n" not in raw:
        return _clean_line(raw)
    cleaned_lines = [_clean_line(ln) if ln.strip() else "" for ln in raw.splitlines()]
    return "\n".join(cleaned_lines).strip()


def _redact_platform_payload(obj: Any, extra_names: list[str] | None = None) -> Any:
    """Recursively redact benchmark account mentions from all text fields in a platform payload."""
    if isinstance(obj, str):
        return redact_benchmark_mentions(obj, extra_names=extra_names)
    if isinstance(obj, list):
        out_list = []
        for item in obj:
            cleaned = _redact_platform_payload(item, extra_names=extra_names)
            if isinstance(item, str) and not cleaned:
                continue
            out_list.append(cleaned)
        return out_list
    if isinstance(obj, dict):
        return {k: _redact_platform_payload(v, extra_names=extra_names) for k, v in obj.items()}
    return obj


def _merge_redact_names(
    source_account: str = "",
    extra_redact_names: list[str] | None = None,
    *,
    project_name: str = "",
) -> list[str]:
    """Build deduplicated dynamic benchmark-account redaction list (len >= 2, never matching project_name)."""
    own_name = (project_name or "").strip()
    own_low = own_name.lower()
    raw_list: list[str] = []
    if (source_account or "").strip():
        raw_list.append(str(source_account).strip())
    for item in extra_redact_names or []:
        s = str(item or "").strip()
        if s:
            raw_list.append(s)
    out: list[str] = []
    seen: set[str] = set()
    for s in raw_list:
        if len(s) < 2:
            continue
        if own_name and (s == own_name or (s.isascii() and own_name.isascii() and s.lower() == own_low)):
            continue
        key = s.lower()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


REWRITE_ANGLE_ARCHETYPES: tuple[tuple[str, str], ...] = (
    (
        "pitfall_review",
        "踩坑复盘体：先点破大家最容易盲目跟风的 1 个误区，再结合真实一线场景给出能直接落地的避坑判断与取舍标准",
    ),
    (
        "contrarian_take",
        "反常识观察体：不顺着新闻通稿吹捧，而是先泼一盆冷静的水指出被忽略的硬伤或代价，再给出清醒的长期判断",
    ),
    (
        "hands_on_checklist",
        "一线实操判断体：跳过泛泛背景科普，直接围绕普通创作者/从业者当下最关心的「值不值得用、什么人别碰、怎么起步」拆透",
    ),
    (
        "qa_dialogue",
        "同行聊天 Q&A 体：把核心信息拆成 2-3 个大家最想问的尖锐问题自问自答，像和懂行朋友喝咖啡聊透，彻底去掉新闻通稿腔",
    ),
)


def select_rewrite_angle_archetype(source_title: str) -> tuple[str, str]:
    """Deterministically rotate editorial archetype per topic so consecutive posts never share one fixed template."""
    digest = hashlib.sha256(str(source_title or "").strip().encode("utf-8")).digest()
    idx = int.from_bytes(digest[:4], "big") % len(REWRITE_ANGLE_ARCHETYPES)
    return REWRITE_ANGLE_ARCHETYPES[idx]


def build_rewrite_prompts(
    source_title: str,
    source_body: str,
    source_account: str = "",
    project_name: str = "",
    product_brief: dict[str, Any] | None = None,
    style_profile: str = "observer",
    extra_redact_names: list[str] | None = None,
) -> tuple[str, str]:
    """Build 20/80 borrow-topic-not-copy anti-AI original-angle prompts tailored to 4 distinct platforms."""
    brief = product_brief or {}
    positioning = str(brief.get("positioning") or "").strip()
    intro_text = str(brief.get("intro") or "").strip()[:500]
    raw_kws = brief.get("keywords") or []
    domain_kws = [str(w).strip() for w in raw_kws if str(w).strip()][:8] if isinstance(raw_kws, list) else []
    extra_forbidden = "、".join(
        str(w).strip() for w in (brief.get("extra_forbidden_words") or []) if str(w).strip()
    )
    style_desc = (
        "一线真实观察者：说人话、有具体细节和独立判断、长短句错落、干货为主、绝不硬插广告"
        if style_profile == "observer"
        else str(style_profile)
    )
    redact_extra = _merge_redact_names(source_account, extra_redact_names, project_name=project_name)
    clean_input_title = redact_benchmark_mentions(source_title or "", extra_names=redact_extra or None)
    clean_input_body = redact_benchmark_mentions(source_body or source_title or "", extra_names=redact_extra or None)
    angle_key, angle_instruction = select_rewrite_angle_archetype(clean_input_title)
    dynamic_ban_note = (
        f"尤其严禁出现以下本项目对标账号名：{'、'.join(redact_extra)}。"
        if redact_extra
        else ""
    )

    system_prompt = (
        "你是一名拥有独立判断的中文一线实践者与多平台主编。\n"
        "【核心创作法则：借题发挥 · 20% 话题引子 + 80% 一手独立观点（严禁洗稿复述）】\n"
        "- 绝不要按参考素材的段落顺序做同义词改写或复述新闻通稿！严禁保留原文案例排序，严禁出现「据报道」「业内人士指出」「本文认为」「近日」等外来新闻搬运腔。\n"
        "- 只借参考素材里的「核心事件/行业痛点」作为开篇引子（占全篇 ≤20%），其余 80% 必须完全站在独立一线实践者视角，输出你的反常识判断、落地取舍、踩坑对比与读者能立刻带走的增量建议，确保跨平台语义高度原创。\n"
        f"- 本篇指定体裁轮换（{angle_key}，打破千篇一律模板）：{angle_instruction}\n"
        "- 严控 AI 味，严禁生硬强扯或硬植入任何产品名/品牌广告，4 个平台必须做到开头钩子、体裁节奏、长度与表达完全异构（绝不在平台间照搬同一段落）。\n\n"
        f"写作人设：{style_desc}\n"
        f"AI 味禁用词黑名单（严禁出现以下任何词或句式）：{AI_CLICHE_BLACKLIST_DISPLAY}\n"
        "严禁使用「首先/其次/最后」机械排比，严禁使用「一、二、三」公文八股小标题。\n"
        f"【严禁泄露对标账号红线】严禁在任何平台（小红书/抖音/微信视频号/微信公众号）的标题、正文、口播脚本、摘要、标签或封面卡片中出现任何对标账号/采集来源名称（如量子位、机器之心、新智元、数字生命卡兹克、QbitAI、Synced 等），必须彻底以独立原创视角改写。{dynamic_ban_note}\n\n"
        "严格输出合法 JSON（不要 Markdown 代码块包裹），必须包含 5 个顶层字段：\n"
        '1. "xiaohongshu"（300-500字第一人称社区图文笔记）：\n'
        '   {"title": "≤20字真实痛点或反常识钩子", '
        '"body": "用第一人称社区口吻写你对这个话题的真实看法与实操取舍（不要写成新闻简讯）；可自然点缀少量克制 Emoji（如可选 🔥/📌/💡/👇 等，全文 2-5 个，绝不机械套用固定顺序）；每段1-2句并空行，重点判断用「」突出，像真人朋友聊天分享，结尾留1个具体互动提问", '
        '"tags": ["4-6个精准搜索标签"], '
        '"cards": [{"type": "cover"|"point", "diagram_type": "flow|compare|matrix(内页可选)", "title": "卡片标题", "subtitle": "副标题", "points": ["要点1", "要点2"]}] (3页)}\n'
        '2. "douyin"（150-260字短节奏口播文案）：\n'
        '   {"title": "≤25字强冲突或悬念标题", '
        '"body": "每行≤15字短句分段，关键句前点缀1-2个高辨识度符号（⚡/👉/❓），前3秒直接抛反常识观点 + 实战拆解 + 评论区争议引导", '
        '"tags": ["3-5个标签"], "cards": [...] (3页)}\n'
        '3. "channels"（微信视频号 200-350字口播脚本）：\n'
        '   {"title": "≤25字适合转发的标题", '
        '"spoken_script": "带自然聊天停顿与口语连接词，适合30-60秒真人或配音口播", '
        '"caption": "80-150字配文 + 温和引导转发给朋友", '
        '"tags": ["3-5个微信搜一搜话题"], "cards": [...] (3页分镜卡)}\n'
        '4. "wechat"（微信公众号 1200-1800字深度原创长文）：\n'
        '   {"title": "≤32字克制有信息量", "digest": "≤54字摘要", '
        '"markdown": "具体真实场景或争议切面开篇（≤20%引出话题）+ 3-4个有独立态度的自然 ## 小标题（禁止一/二/三八股）'
        ' + 合理使用 **关键数据或核心观点加粗**、> 金句引用块 和 1处实操对比清单，让正文有节奏有层次不堆砌大段纯文字，'
        '后80%拆透底层逻辑与普通人怎么用/避坑 + 克制有温度的收尾，禁止硬广和油腻总结"}\n'
        '5. "visual_brief": {"badge_text": "2-6字自然短签", '
        '"image_prompt": "用中文或英文电影海报级摄影描述，100% 紧扣本文核心人物/事件/情绪（如深夜工作室、人物特写、冷暖光影、浅景深、画面顶部留深色干净负空间便于排标题、零文字、零水印），绝不生成抽象黑板或无关元素", '
        '"keywords": ["关键词1", "关键词2", "关键词3"]}\n\n'
        "合规红线：\n"
        "- 全文严禁出现引流词（微信/vx/V信/手机号/加我/加微/二维码）与广告法极限词（第一/全网最低/100%有效/绝对有效/国家级）。\n"
        f"- 补充禁用词：{extra_forbidden or '无'}。"
    )

    promote_product = bool(brief.get("promote_product", False))
    context_parts: list[str] = []
    if promote_product:
        context_parts.append(
            f"可选软关联背景：{project_name or '内容专栏'}（{positioning or '仅在高度契合时轻描淡写提及'}）"
        )
    else:
        context_parts.append("专栏定位：独立 AI/科技观察专栏（纯内容干货，严禁生硬强扯或硬植入任何产品名/品牌广告）")
    if intro_text:
        context_parts.append(
            f"作者长期深耕的一线实践视角（仅用于提供独立专业思考维度，绝不硬插品牌广告）：{intro_text}"
        )
    if domain_kws:
        context_parts.append(f"作者熟悉的核心关注领域：{'、'.join(domain_kws)}")
    context_line = "\n".join(context_parts)
    user_prompt = (
        f"参考话题引子（只借话题，禁止按原文复述洗稿）：{clean_input_title}\n"
        f"{context_line}\n\n"
        f"背景参考信息（仅提炼事实起点，后 80% 请用你自己的独立判断与实操经验展开）：\n{clean_input_body[:3200]}"
    )
    return system_prompt, user_prompt


def _build_dry_run_rewrite_payload(
    source_title: str,
    source_body: str,
    source_account: str,
    project_name: str,
) -> dict[str, Any]:
    redact_extra = [source_account] if (source_account or "").strip() else None
    clean_title = redact_benchmark_mentions(source_title or "", extra_names=redact_extra) or "端侧工具实测观察"
    short_title = clean_title[:16] if len(clean_title) > 16 else clean_title
    snippet = redact_benchmark_mentions(source_body or clean_title, extra_names=redact_extra)[:120]
    proj_hint = project_name or "日常工具笔记"

    xhs_body = (
        f"刚看完关于《{short_title}》的一手讨论，顺手把我自己踩过的坑一起理出来了。\n\n"
        f"很多人看到新工具发布就急着跟风装一堆，结果三天后全躺在桌面吃灰。\n\n"
        f"其实把这篇信息剥掉外壳，真正有用的就三件事：\n"
        f"1. 先看它能不能替你省掉每天最烦的重复动作，省不下 15 分钟的直接跳过。\n"
        f"2. 别追求一步到位，先拿一个具体场景跑顺，比堆十个半吊子功能管用得多。\n"
        f"3. 保留人工最后把关的习惯，节奏稳了，输出才不会走样。\n\n"
        f"我自己按这个思路收拢了日常流程，晚上九点以后明显轻松不少。\n\n"
        f"你最近试过最顺手、或者最想吐槽的一个效率工具是什么？评论区聊聊，互相避个坑。"
    )

    dy_body = (
        f"别急着跟风装新工具！\n"
        f"看完《{short_title}》我愣住了。\n"
        f"大家都在晒参数。\n"
        f"却没人告诉你真实痛点。\n"
        f"装了十个软件，\n"
        f"每天还是在熬夜返工。\n"
        f"真正省时间的做法，\n"
        f"其实是反过来做减法。\n"
        f"只留一个顺手的流程，\n"
        f"每天省出半小时。\n"
        f"你觉得工具越多越好吗？\n"
        f"评论区说说你的真实体验。"
    )

    ch_script = (
        f"前两天看《{short_title}》的讨论，我其实挺有感触的。停一下，先问你一个特别现实的问题："
        f"你电脑里是不是也存了一堆号称能翻倍提效的工具，但真正每天打开的，可能连两个都不到？\n"
        f"我自己前阵子也是这样，看到新鲜东西就想试，结果光折腾配置就把晚上的时间耗光了。"
        f"后来我换了个办法：不管外面怎么热闹，只挑一个每天绕不开的小环节，把它改顺手就行。"
        f"比如写内容，先把资料整理和初稿留给自己把关，重复排版交给固定模板，整个人马上松快很多。"
        f"如果你身边也有总在焦虑学不完新工具的朋友，这条可以顺手转给他看看。"
    )

    ch_caption = (
        f"看完《{short_title}》的一点真实体会：与其不停追新，不如先把手头每天重复的 20 分钟省出来。"
        f"如果你也在找不内耗的日常节奏，欢迎转发给同样爱折腾效率的朋友一起聊聊。"
    )

    wx_markdown = (
        f"# {clean_title}：热闹之外，普通人真正能带走什么\n\n"
        f"前天晚上刷到关于《{clean_title}》的讨论，评论区照例分成两派：一派兴奋地觉得马上就能彻底解放双手，另一派冷眼旁观，说折腾半天还不如老老实实手动干活。\n\n"
        f"把原文核心线索（{snippet}）放回普通人的日常工作流里重新看一遍，其实两种极端都容易走偏。真正决定一件新工具能不能留下来的，从来不是发布会上的演示截图，而是周一晚上九点你已经很累的时候，还愿不愿意点开它。\n\n"
        f"## 为什么大多数「看起来很强」的新功能，三天后都会吃灰\n\n"
        f"过去半年我陆续测过二十多套内容与效率方案，留下来的不到三套。复盘那些被卸载的软件，它们往往有一个共同毛病：启动成本太高。每次打开都要重新填参数、切窗口、校对格式，表面上省了打字时间，实际上把注意力切得稀碎。\n\n"
        f"人是有惰性的。只要一个流程需要超过三步额外配置，哪怕它理论上能省二十分钟，大多数人在连续加班两天后也会退回最原始的做法。这不是执行力差，而是工具设计没有顺着人的习惯走。\n\n"
        f"## 把复杂能力拆小，普通人上手只需要盯住三个动作\n\n"
        f"围绕这篇原文提到的方向，如果放到日常个人创作或小团队协作里，我更建议从三个极小的切口开始试：\n\n"
        f"- **先固定输入源**：挑 3 到 5 个真正有信息密度的长期关注对象，别每天在信息流里漫无目的刷两小时。\n"
        f"- **把初稿和排版拆开**：思考观点必须靠自己，但卡片尺寸、版式留白和基础查错完全可以交给固定模板。\n"
        f"- **守住人工最后确认**：任何自动化流程都应该停在草稿箱，由人通读一遍、把僵硬的句子改成自己的口吻再发出。\n\n"
        f"> 好工具不是替你思考，而是把那些反复消耗耐心的杂活接过去，让你把力气花在真正有辨识度的表达上。\n\n"
        f"## 照着抄之前，先避开这三个常见坑\n\n"
        f"在实际跑通「{proj_hint}」的日常草稿流时，有三个坑几乎每个新手都会踩一次：一个是把同一段文字原封不动复制到四个平台，结果小红书嫌太长、公众号嫌太浅、视频号念起来拗口；另一个是过度迷信长篇大论，忘了读者在手机屏幕上只有三秒耐心；还有就是忽略了基础合规检查，辛苦写完却因为一两个敏感词限流。\n\n"
        f"把这三件事提前设成固定检查项，哪怕每天只花二十分钟，一周下来攒出的内容质量也会肉眼可见地稳很多。\n\n"
        f"## 写在后面的几句实在话\n\n"
        f"新消息每天都有，工具每隔几周就会换一轮名字。与其被节奏推着走，不如趁今天晚上挑一个你最烦的重复步骤，试着把它简化一半。跑顺了，再谈下一步。\n\n"
        f"如果你对《{short_title}》也有自己的实测体验，或者正在纠结某个具体环节怎么落地，欢迎在留言区聊聊。\n"
    )

    return {
        "xiaohongshu": {
            "title": f"看完{short_title[:12]}我悟了",
            "body": xhs_body,
            "tags": ["效率习惯", "工具实测", "内容创作", "日常复盘", "避坑指南"],
            "cards": [
                {
                    "type": "cover",
                    "title": f"看完{short_title[:12]}：少折腾更省心",
                    "subtitle": "剥掉热闹外壳，留下能直接用的 3 个动作",
                    "points": ["省下每天重复动作", "单一场景先跑通", "人工把关更稳妥"],
                },
                {
                    "type": "point",
                    "diagram_type": "compare",
                    "title": "盲目追新 vs 极简落地对比",
                    "subtitle": "为什么少即是多",
                    "points": [
                        "装一堆软件天天吃灰 vs 只留 1 套顺手流程",
                        "熬夜手动改格式 vs 模板出草稿人工微调",
                    ],
                },
                {
                    "type": "point",
                    "diagram_type": "flow",
                    "title": "今晚就能试的 3 步流程",
                    "subtitle": "20 分钟跑顺日常节奏",
                    "points": [
                        "固定 3 个高质量信息源，减少刷屏焦虑",
                        "拆开观点思考与机械排版，交给模板处理",
                        "草稿箱人工通读一遍，改顺口再发布",
                    ],
                },
            ],
        },
        "douyin": {
            "title": f"别盲目跟风！{short_title[:14]}真相",
            "body": dy_body,
            "tags": ["效率工具", "打工人日常", "真实测评", "避坑"],
            "cards": [
                {
                    "type": "cover",
                    "title": "工具越多越焦虑？",
                    "subtitle": f"聊聊《{short_title[:10]}》背后的真实体验",
                    "points": ["停止无效囤软件", "做减法更省时间"],
                },
                {
                    "type": "point",
                    "diagram_type": "compare",
                    "title": "踩坑前后对比",
                    "subtitle": "省出半小时的秘密",
                    "points": [
                        "追新装十个工具 vs 专注一个高频场景",
                        "机械复制四平台 vs 按平台习惯改写",
                    ],
                },
                {
                    "type": "point",
                    "diagram_type": "matrix",
                    "title": "留住好节奏的 4 个习惯",
                    "subtitle": "低门槛坚持下去",
                    "points": [
                        "每天只盯一个核心问题",
                        "重复排版交给定型模板",
                        "发前用大白话念一遍",
                        "留出时间给真实生活",
                    ],
                },
            ],
        },
        "channels": {
            "title": f"聊聊《{short_title[:12]}》：普通人怎么用不内耗",
            "spoken_script": ch_script,
            "caption": ch_caption,
            "tags": ["效率日常", "工具体验", "职场减压", "内容创作"],
            "cards": [
                {
                    "type": "cover",
                    "title": "不内耗的工具节奏",
                    "subtitle": "30秒听懂普通人的真实用法",
                    "points": ["聊痛点", "给方法", "留温度"],
                },
                {
                    "type": "point",
                    "diagram_type": "flow",
                    "title": "分镜流程：从焦虑到顺手",
                    "subtitle": "自然口播节奏拆解",
                    "points": [
                        "镜头1：桌面暖灯，抛出囤工具吃灰的共鸣问题",
                        "镜头2：展示单一场景跑通后的轻松状态",
                        "镜头3：合上电脑，引导转发给身边朋友",
                    ],
                },
                {
                    "type": "point",
                    "diagram_type": "matrix",
                    "title": "口播画面要点",
                    "subtitle": "说人话、有停顿、不端着",
                    "points": [
                        "开头 3 秒用生活化反问拉近距离",
                        "用自己踩过的坑替代空洞说教",
                        "结尾温和邀请转发给需要的朋友",
                        "全程保持自然呼吸感与停顿",
                    ],
                },
            ],
        },
        "wechat": {
            "title": f"{clean_title[:20]}：热闹之外能带走什么",
            "digest": f"拆解《{short_title}》背后普通人能直接落地的 3 个省心动作与避坑提醒。",
            "markdown": wx_markdown,
        },
        "visual_brief": {
            "badge_text": "深度拆解",
            "image_prompt": (
                f"Editorial film still photography inspired by {clean_title}, "
                "warm desk lamp glow against twilight blue window light, minimal tidy desk, "
                "shallow depth of field, clean upper negative space for headline, zero text"
            ),
            "keywords": ["深度拆解", "效率习惯", "真实体验"],
        },
    }


def _extract_concise_overseas_subtitle(body: str, *, lang: str = "en") -> str:
    """Extract a crisp 1-sentence hook from an overseas post body for cover subtitles (zero hashtags/CJK in EN)."""
    raw = re.sub(r"#\S+", "", str(body or "")).strip()
    lines = [ln.strip(" -•*·") for ln in raw.splitlines() if ln.strip(" -•*·")]
    candidate = lines[0] if lines else ""
    if lang != "zh":
        candidate = strip_cjk_for_english_visual(candidate, fallback="")
    if len(candidate) > 130:
        candidate = candidate[:127].rsplit(" ", 1)[0].rstrip(" ,;:-—") + "..."
    return candidate


def _render_overseas_covers_for_bundle(
    bundle_dir: Path,
    overseas_posts: dict[str, dict[str, Any]],
    *,
    portrait_visual_uri: str | None = None,
    landscape_visual_uri: str | None = None,
    brand_name: str = "",
    lang: str = "en",
    render_png: bool = True,
) -> dict[str, dict[str, Any]]:
    """Render dedicated pure-English (zero Chinese when lang='en') covers for overseas platforms in one batch."""
    if not overseas_posts:
        return {}
    jobs: list[dict[str, Any]] = []
    meta_map: dict[str, dict[str, Any]] = {}
    for plat, post_obj in overseas_posts.items():
        pdir = bundle_dir / plat
        pdir.mkdir(parents=True, exist_ok=True)
        vis_uri = portrait_visual_uri if plat in ("instagram", "tiktok") else landscape_visual_uri
        if not vis_uri:
            vis_uri = landscape_visual_uri or portrait_visual_uri
        sub_text = _extract_concise_overseas_subtitle(str(post_obj.get("body") or ""), lang=lang)
        cov_html, cov_w, cov_h = render_overseas_cover_html(
            str(post_obj.get("title") or ""),
            sub_text,
            platform=plat,
            brand_name=brand_name,
            visual_uri=vis_uri,
            tags=post_obj.get("tags") or [],
            lang=lang,
        )
        cov_html_path = pdir / "cover.html"
        cov_png_path = pdir / "cover.png"
        cov_html_path.write_text(cov_html, encoding="utf-8")
        meta_map[plat] = {
            "cover_html": str(cov_html_path),
            "cover_png": None,
            "cover_png_rendered": False,
        }
        jobs.append(
            {
                "html_path": cov_html_path,
                "png_path": cov_png_path,
                "width": cov_w,
                "height": cov_h,
                "_plat": plat,
            }
        )

    batch_res = render_html_batch_to_png(jobs, render_png=render_png)
    for job, res in zip(jobs, batch_res):
        plat = str(job["_plat"])
        meta_map[plat]["cover_png"] = res.get("png_path")
        meta_map[plat]["cover_png_rendered"] = bool(res.get("png_rendered"))
        p_path = bundle_dir / plat / "post.json"
        if p_path.is_file():
            try:
                cur_obj = json.loads(p_path.read_text(encoding="utf-8"))
                cur_obj["cover_html"] = meta_map[plat]["cover_html"]
                if meta_map[plat]["cover_png"]:
                    cur_obj["cover_png"] = meta_map[plat]["cover_png"]
                cur_obj["cover_png_rendered"] = meta_map[plat]["cover_png_rendered"]
                p_path.write_text(json.dumps(cur_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except (OSError, ValueError):
                pass
    return meta_map


def _render_cards_for_platform(
    cards: list[dict[str, Any]],
    cards_dir: Path,
    *,
    brand_name: str,
    theme: str,
    render_png: bool,
    visual_uri: str | None,
    logo_uri: str | None,
    badge_text: str | None,
    pending_png_jobs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    cards_dir.mkdir(parents=True, exist_ok=True)
    out: list[dict[str, Any]] = []
    local_jobs: list[dict[str, Any]] = []
    total = len(cards)
    for idx, card in enumerate(cards, start=1):
        ctype = card.get("type") or ("cover" if idx == 1 else "point")
        dtype = card.get("diagram_type")
        html_str = render_card_html(
            card_type=ctype,
            title=str(card.get("title", "")),
            subtitle=str(card.get("subtitle", "")),
            points=card.get("points") or [],
            brand_name=brand_name,
            page_index=idx,
            total_pages=total,
            theme=theme,
            visual_uri=visual_uri if idx == 1 else None,
            logo_uri=logo_uri,
            badge_text=badge_text,
            diagram_type=dtype,
        )
        html_path = cards_dir / f"card_{idx:02d}.html"
        png_path = cards_dir / f"card_{idx:02d}.png"
        html_path.write_text(html_str, encoding="utf-8")
        entry: dict[str, Any] = {
            "index": idx,
            "type": ctype,
            "diagram_type": dtype or "auto",
            "html": str(html_path),
            "png_rendered": False,
            "png": None,
            "png_reason": "disabled_by_flag" if not render_png else "pending",
        }
        out.append(entry)
        job = {
            "html_path": html_path,
            "png_path": png_path,
            "width": CARD_WIDTH,
            "height": CARD_HEIGHT,
            "_target": entry,
        }
        if pending_png_jobs is not None:
            pending_png_jobs.append(job)
        else:
            local_jobs.append(job)

    if pending_png_jobs is None and local_jobs:
        batch_res = render_html_batch_to_png(local_jobs, render_png=render_png)
        for job, png_res in zip(local_jobs, batch_res):
            tgt = job["_target"]
            tgt["png_rendered"] = bool(png_res.get("png_rendered"))
            tgt["png"] = png_res.get("png_path")
            tgt["png_reason"] = str(png_res.get("reason") or "")
    return out


def rewrite_article_to_four_platforms(
    *,
    source_title: str,
    source_url: str = "",
    source_account: str = "",
    out_dir: Path | str = Path("drafts"),
    project_name: str = "",
    product_brief: dict[str, Any] | None = None,
    source_body: str = "",
    dry_run: bool = False,
    no_png: bool = False,
    assets_dir: Path | str | None = None,
    style_profile: str = "observer",
    hot_trends: list[str] | None = None,
    extra_redact_names: list[str] | None = None,
    extra_domestic_platforms: list[str] | None = None,
    global_platforms: list[str] | None = None,
    x_lang: str = "en",
    progress_cb: Callable[[str, int], None] | None = None,
) -> dict[str, Any]:
    """Download benchmark source, rewrite with anti-AI human voice, and emit 4-platform draft bundle."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    def _report(stage: str, pct: int) -> None:
        if progress_cb is not None:
            try:
                progress_cb(stage, int(pct))
            except Exception:
                pass

    _report("正在准备素材与项目背景...", 8)

    brief = product_brief or {}
    clean_title = (source_title or "").strip() or "对标文章改写"
    clean_url = (source_url or "").strip()
    today_str = dt.date.today().isoformat()
    slug_hash = hashlib.sha256(f"{clean_url}|{clean_title}".encode("utf-8")).hexdigest()[:8]
    bundle_dir = Path(out_dir) / today_str / f"rewrite-{slug_hash}"

    source_dir = bundle_dir / "source"
    xhs_dir = bundle_dir / "xiaohongshu"
    dy_dir = bundle_dir / "douyin"
    ch_dir = bundle_dir / "channels"
    wx_dir = bundle_dir / "wechat"
    visuals_dir = bundle_dir / "visuals"
    for d in (source_dir, xhs_dir, dy_dir, ch_dir, wx_dir, visuals_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 1. Download source article when needed & archive locally
    effective_title = clean_title
    effective_body = (source_body or "").strip()
    source_downloaded = False
    if not effective_body and not dry_run and clean_url and is_safe_public_http_url(clean_url):
        dl = download_benchmark_source(clean_url, fallback_title=clean_title)
        effective_title = str(dl.get("title") or clean_title)
        effective_body = str(dl.get("body") or clean_title)
        source_downloaded = bool(dl.get("downloaded"))
    elif not effective_body:
        effective_body = clean_title

    source_archive_path = source_dir / "article.json"
    source_archive_path.write_text(
        json.dumps(
            {
                "title": effective_title,
                "url": clean_url,
                "account": source_account,
                "source_account": source_account,
                "body": effective_body,
                "downloaded": source_downloaded,
                "saved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # 2. Rewrite via dry-run mock or DeepSeek
    _report("正在用 AI 撰写国内核心平台差异化文案...", 18)
    redact_extra = _merge_redact_names(source_account, extra_redact_names, project_name=project_name)
    if dry_run:
        payload = _build_dry_run_rewrite_payload(
            effective_title, effective_body, source_account, project_name
        )
    else:
        sys_prompt, usr_prompt = build_rewrite_prompts(
            source_title=effective_title,
            source_body=effective_body,
            source_account=source_account,
            project_name=project_name,
            product_brief=brief,
            style_profile=style_profile,
            extra_redact_names=redact_extra or None,
        )
        payload = call_deepseek(sys_prompt, usr_prompt)

    # 2.5 Mandatory global benchmark-account redaction across all 4 platforms before rendering/writing
    clean_effective_title = redact_benchmark_mentions(effective_title, extra_names=redact_extra or None) or "前沿科技观察"
    xhs_data = _redact_platform_payload(payload.get("xiaohongshu") or {}, extra_names=redact_extra or None)
    dy_data = _redact_platform_payload(payload.get("douyin") or {}, extra_names=redact_extra or None)
    ch_data = _redact_platform_payload(payload.get("channels") or {}, extra_names=redact_extra or None)
    wx_data = _redact_platform_payload(payload.get("wechat") or {}, extra_names=redact_extra or None)
    wx_md = str(wx_data.get("markdown") or wx_data.get("markdown_body") or "")
    wx_title = str(wx_data.get("title") or clean_effective_title)
    wx_digest = str(wx_data.get("digest") or "")

    # 2.6 Clean high-frequency AI-cliche phrases across all 4 platforms
    for p_dict, fields in (
        (xhs_data, ("title", "body")),
        (dy_data, ("title", "body")),
        (ch_data, ("title", "spoken_script", "caption")),
    ):
        for f_name in fields:
            if isinstance(p_dict.get(f_name), str) and p_dict[f_name].strip():
                p_dict[f_name], _ = detect_and_clean_ai_cliches(p_dict[f_name])
    wx_title, _ = detect_and_clean_ai_cliches(wx_title)
    wx_digest, _ = detect_and_clean_ai_cliches(wx_digest)
    wx_md, _ = detect_and_clean_ai_cliches(wx_md)

    suggested_trending_hashtags = match_trending_hashtags(
        wx_title,
        wx_md,
        hot_trends=hot_trends,
        extra_redact_names=redact_extra or None,
        limit=2,
    )

    # 3. AI-flavor self-check across all 4 platforms
    platform_texts = {
        "xiaohongshu": f"{xhs_data.get('title', '')}\n{xhs_data.get('body', '')}",
        "douyin": f"{dy_data.get('title', '')}\n{dy_data.get('body', '')}",
        "channels": f"{ch_data.get('title', '')}\n{ch_data.get('spoken_script', '')}\n{ch_data.get('caption', '')}",
        "wechat": f"{wx_title}\n{wx_digest}\n{wx_md}",
    }
    ai_flavor_report: dict[str, dict[str, Any]] = {}
    for plat, text_blob in platform_texts.items():
        rep = score_ai_flavor(text_blob)
        if len(rep["hits"]) >= 2:
            rep["rewrite_hint"] = (
                f"检测到 {len(rep['hits'])} 处 AI 腔表达（{'、'.join(rep['hits'][:4])}），建议人工润色替换成更自然的口语"
            )
        ai_flavor_report[plat] = rep

    # Compliance scan
    warnings = scan_compliance(
        {
            "xiaohongshu": xhs_data,
            "douyin": dy_data,
            "channels": ch_data,
            "wechat": {"title": wx_title, "digest": wx_digest, "markdown_body": wx_md},
        },
        extra_forbidden=brief.get("extra_forbidden_words"),
        avoid_cliches=(brief.get("persona") or {}).get("avoid_cliches"),
    )

    # 4. Visual assets & 4-platform rendering
    render_png = not no_png
    if bool(brief.get("promote_product", False)):
        brand_name = project_name or str(brief.get("name") or "AI前沿观察")
    else:
        brand_name = str(brief.get("observer_name") or "AI前沿观察").strip() or "AI前沿观察"
    resolved_theme = str(brief.get("theme") or "cinematic_poster")
    resolved_assets = Path(assets_dir) if assets_dir else (Path(brief["assets_dir"]) if brief.get("assets_dir") else None)
    local_assets = discover_local_assets(resolved_assets)
    logo_uri = image_file_to_data_uri(local_assets["logo"]) if local_assets["logo"] else None

    visual_brief = _redact_platform_payload(payload.get("visual_brief") or {}, extra_names=redact_extra)
    badge_text = str(visual_brief.get("badge_text") or brief.get("badge_text") or "").strip() or None
    image_prompt = str(
        visual_brief.get("image_prompt")
        or f"Editorial film still photography matching {clean_effective_title}, clean top negative space, zero text"
    ).strip()

    requested_globals = list(
        dict.fromkeys(
            str(p).strip().lower()
            for p in (global_platforms or [])
            if str(p).strip().lower() in ("x", "facebook", "linkedin", "threads", "instagram", "tiktok")
        )
    )
    resolved_x_lang = _normalize_x_lang(x_lang)
    extra_names_opt_pre = redact_extra or None
    clean_src_title_pre = redact_benchmark_mentions(wx_title or clean_effective_title, extra_names=extra_names_opt_pre).strip()
    clean_src_body_pre = redact_benchmark_mentions(wx_md or effective_body, extra_names=extra_names_opt_pre).strip()

    def _fetch_global_llm() -> dict[str, Any]:
        if not requested_globals or dry_run:
            return {}
        api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        gw_tok = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
        has_live_llm = (bool(api_key) and not api_key.startswith("REPLACE_WITH")) or (
            bool(gw_tok) and not gw_tok.startswith("REPLACE_WITH")
        )
        if not has_live_llm:
            return {}
        try:
            lang_rule = (
                "使用自然地道中文输出，严禁 AI 套话与任何第三方媒体/对标账号名称。"
                if resolved_x_lang == "zh"
                else "Use idiomatic, native-sounding English (NO translationese, NO AI cliches, NO mention of source accounts or media brands)."
            )
            g_sys = (
                "You are an overseas social growth editor adapting a clean tech/creator article into global social posts.\n"
                f"- Language requirement: {lang_rule}\n"
                f"- Target platforms: {', '.join(requested_globals)}\n"
                "- x: {title, body (<=280 chars punchy tweet with 1-2 clean #Hashtags), thread (2-3 short follow-ups), tags (1-2 clean tags)}\n"
                "- facebook: {title, body (150-350 words engaging 2-4 paragraph community post with discussion question + 2-3 clean #Hashtags), tags (2-3 clean tags)}\n"
                "- linkedin: {title, body (150-260 words B2B professional insight with bold opening + 3-4 bullet takeaways + discussion question + 3-5 #Hashtags), tags (3-5 clean tags)}\n"
                "- threads: {title, body (<=450 chars casual conversational take + 1-2 #Hashtags), tags (1-2 clean tags)}\n"
                "- instagram: {title, body (visual-first hook + short spaced lines + CTA + 5-8 #Hashtags), tags (5-8 clean tags)}\n"
                "- tiktok: {title, body (<=220 chars punchy short-video caption + 3-5 trending #Hashtags), tags (3-5 clean tags)}\n"
                "Return valid JSON only."
            )
            g_usr = f"Article Title: {clean_src_title_pre}\n\nArticle Content:\n{clean_src_body_pre[:2600]}\n"
            raw_g = call_deepseek(g_sys, g_usr, timeout=90)
            return raw_g if isinstance(raw_g, dict) else {}
        except Exception:
            return {}

    _report(
        "正在并行生成配图视觉与海外英文文案..." if requested_globals else "正在生成高清主题配图...",
        45,
    )
    visual_dry = dry_run or no_png
    global_llm_payload: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3 if requested_globals else 2) as pre_pool:
        f_portrait = pre_pool.submit(
            generate_topic_visual,
            image_prompt,
            visuals_dir / "hero_portrait.png",
            aspect="portrait",
            dry_run=visual_dry,
            fallback_image_path=local_assets["portrait"],
        )
        f_landscape = pre_pool.submit(
            generate_topic_visual,
            image_prompt,
            visuals_dir / "hero_landscape.png",
            aspect="landscape",
            dry_run=visual_dry,
            fallback_image_path=local_assets["landscape"],
        )
        f_global = pre_pool.submit(_fetch_global_llm) if requested_globals else None
        portrait_visual = f_portrait.result()
        landscape_visual = f_landscape.result()

        _report("正在批量渲染图文卡片与封面 PNG...", 72)
        bundle_png_jobs: list[dict[str, Any]] = []
        xhs_cards = _render_cards_for_platform(
            xhs_data.get("cards") or [],
            xhs_dir / "cards",
            brand_name=brand_name,
            theme=resolved_theme,
            render_png=render_png,
            visual_uri=portrait_visual["data_uri"],
            logo_uri=logo_uri,
            badge_text=badge_text,
            pending_png_jobs=bundle_png_jobs,
        )
        dy_cards = _render_cards_for_platform(
            dy_data.get("cards") or [],
            dy_dir / "cards",
            brand_name=brand_name,
            theme=resolved_theme,
            render_png=render_png,
            visual_uri=portrait_visual["data_uri"],
            logo_uri=logo_uri,
            badge_text=badge_text,
            pending_png_jobs=bundle_png_jobs,
        )
        ch_cards = _render_cards_for_platform(
            ch_data.get("cards") or [],
            ch_dir / "cards",
            brand_name=brand_name,
            theme=resolved_theme,
            render_png=render_png,
            visual_uri=portrait_visual["data_uri"],
            logo_uri=logo_uri,
            badge_text=badge_text,
            pending_png_jobs=bundle_png_jobs,
        )

        wx_html = markdown_to_wechat_html(wx_md, title=wx_title, brand_name=brand_name, strip_h1=True)
        (wx_dir / "article.md").write_text(wx_md, encoding="utf-8")
        (wx_dir / "article.html").write_text(wx_html, encoding="utf-8")

        wx_cover_html_path = wx_dir / "cover.html"
        wx_cover_png_path = wx_dir / "cover.png"
        wx_cover_html_path.write_text(
            render_wechat_cover_html(
                title=wx_title,
                subtitle=wx_digest,
                brand_name=brand_name,
                theme=resolved_theme,
                visual_uri=landscape_visual["data_uri"],
                logo_uri=logo_uri,
                badge_text=badge_text,
            ),
            encoding="utf-8",
        )
        wx_cover_job: dict[str, Any] = {
            "html_path": wx_cover_html_path,
            "png_path": wx_cover_png_path,
            "width": WECHAT_COVER_WIDTH,
            "height": WECHAT_COVER_HEIGHT,
            "_kind": "wx_cover",
        }
        bundle_png_jobs.append(wx_cover_job)

        wx_diagram_points = [
            line.strip()[3:].strip()
            for line in wx_md.splitlines()
            if line.strip().startswith("## ")
        ][:4]
        wx_diagram_html_path = wx_dir / "diagram.html"
        wx_diagram_png_path = wx_dir / "diagram.png"
        wx_diagram_html_path.write_text(
            render_wechat_diagram_html(
                title=wx_title,
                points=wx_diagram_points,
                subtitle=wx_digest,
                brand_name=brand_name,
                theme=resolved_theme,
            ),
            encoding="utf-8",
        )
        wx_diagram_job: dict[str, Any] = {
            "html_path": wx_diagram_html_path,
            "png_path": wx_diagram_png_path,
            "width": WECHAT_DIAGRAM_WIDTH,
            "height": WECHAT_DIAGRAM_HEIGHT,
            "_kind": "wx_diagram",
        }
        bundle_png_jobs.append(wx_diagram_job)

        batch_png_results = render_html_batch_to_png(bundle_png_jobs, render_png=render_png)
        if f_global is not None:
            _report("正在汇总海外多平台英文文案...", 86)
            global_llm_payload = f_global.result()
    wx_cover_res: dict[str, Any] = {"png_rendered": False, "png_path": None, "reason": "disabled_by_flag"}
    wx_diagram_res: dict[str, Any] = {"png_rendered": False, "png_path": None, "reason": "disabled_by_flag"}
    for job, png_res in zip(bundle_png_jobs, batch_png_results):
        if "_target" in job:
            tgt = job["_target"]
            tgt["png_rendered"] = bool(png_res.get("png_rendered"))
            tgt["png"] = png_res.get("png_path")
            tgt["png_reason"] = str(png_res.get("reason") or "")
        elif job.get("_kind") == "wx_cover":
            wx_cover_res = png_res
        elif job.get("_kind") == "wx_diagram":
            wx_diagram_res = png_res

    (xhs_dir / "post.json").write_text(
        json.dumps(
            {
                **xhs_data,
                "rendered_cards": xhs_cards,
                "ai_flavor": ai_flavor_report["xiaohongshu"],
                "compliance_warnings": [w for w in warnings if w["platform"] == "xiaohongshu"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (dy_dir / "post.json").write_text(
        json.dumps(
            {
                **dy_data,
                "rendered_cards": dy_cards,
                "ai_flavor": ai_flavor_report["douyin"],
                "compliance_warnings": [w for w in warnings if w["platform"] == "douyin"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (ch_dir / "post.json").write_text(
        json.dumps(
            {
                **ch_data,
                "rendered_cards": ch_cards,
                "ai_flavor": ai_flavor_report["channels"],
                "compliance_warnings": [w for w in warnings if w["platform"] == "channels"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    (wx_dir / "meta.json").write_text(
        json.dumps(
            {
                "title": wx_title,
                "digest": wx_digest,
                "source_url": clean_url,
                "source_account": source_account,
                "date": today_str,
                "cover_html": str(wx_cover_html_path),
                "cover_png": wx_cover_res["png_path"],
                "cover_png_rendered": bool(wx_cover_res["png_rendered"]),
                "diagram_html": str(wx_diagram_html_path),
                "diagram_png": wx_diagram_res["png_path"],
                "diagram_png_rendered": bool(wx_diagram_res["png_rendered"]),
                "ai_flavor": ai_flavor_report["wechat"],
                "compliance_warnings": [w for w in warnings if w["platform"] == "wechat"],
                "suggested_trending_hashtags": suggested_trending_hashtags,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    if suggested_trending_hashtags:
        (bundle_dir / "meta.json").write_text(
            json.dumps(
                {
                    "title": wx_title,
                    "date": today_str,
                    "suggested_trending_hashtags": suggested_trending_hashtags,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    platforms_out: dict[str, dict[str, Any]] = {
        "xiaohongshu": {
            "title": str(xhs_data.get("title") or effective_title),
            "post_json": str(xhs_dir / "post.json"),
            "cards": xhs_cards,
        },
        "douyin": {
            "title": str(dy_data.get("title") or effective_title),
            "post_json": str(dy_dir / "post.json"),
            "cards": dy_cards,
        },
        "channels": {
            "title": str(ch_data.get("title") or effective_title),
            "post_json": str(ch_dir / "post.json"),
            "cards": ch_cards,
        },
        "wechat": {
            "title": wx_title,
            "meta_json": str(wx_dir / "meta.json"),
            "article_md": str(wx_dir / "article.md"),
            "article_html": str(wx_dir / "article.html"),
            "cover_html": str(wx_cover_html_path),
            "cover_png": wx_cover_res["png_path"],
            "diagram_html": str(wx_diagram_html_path),
            "diagram_png": wx_diagram_res["png_path"],
        },
    }

    requested_extra_domestic = list(
        dict.fromkeys(
            str(p).strip().lower()
            for p in (extra_domestic_platforms or [])
            if str(p).strip().lower() in ("zhihu", "bilibili", "toutiao")
        )
    )
    if requested_extra_domestic:
        extra_names_opt = redact_extra or None
        wx_cover_str = str(wx_cover_res.get("png_path") or "")
        for eplat in requested_extra_domestic:
            if eplat in ("zhihu", "toutiao"):
                base_body = wx_md or clean_effective_title
                e_post = _build_fallback_extra_domestic_post(
                    eplat,
                    wx_title or clean_effective_title,
                    base_body,
                    suggested_hashtags=suggested_trending_hashtags,
                    extra_redact_names=extra_names_opt,
                    source_type="benchmark_today",
                    cover_png=wx_cover_str,
                )
            else:
                dy_title = str(dy_data.get("title") or wx_title or clean_effective_title)
                dy_body = str(dy_data.get("body") or wx_digest or clean_effective_title)
                dy_spoken = str(dy_data.get("spoken_script") or ch_data.get("spoken_script") or dy_body)
                e_post = _build_fallback_extra_domestic_post(
                    "bilibili",
                    dy_title,
                    dy_body,
                    spoken_script=dy_spoken,
                    suggested_hashtags=suggested_trending_hashtags,
                    extra_redact_names=extra_names_opt,
                    source_type="benchmark_today",
                    cover_png=wx_cover_str,
                )
            e_rep = score_ai_flavor(
                f"{e_post['title']}\n{e_post['body']}\n{e_post.get('spoken_script', '')}"
            )
            ai_flavor_report[eplat] = e_rep
            e_post["ai_flavor"] = e_rep
            e_post["compliance_warnings"] = scan_compliance(
                {eplat: {"title": e_post["title"], "body": e_post["body"]}}
            )
            e_dir = bundle_dir / eplat
            e_dir.mkdir(parents=True, exist_ok=True)
            e_post_path = e_dir / "post.json"
            e_post_path.write_text(json.dumps(e_post, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            platforms_out[eplat] = {
                "title": e_post["title"],
                "post_json": str(e_post_path),
                **({"cover_png": e_post["cover_png"]} if e_post.get("cover_png") else {}),
            }

    _report("正在整理全部平台草稿与合规自检...", 90)
    if requested_globals:
        extra_names_opt = extra_names_opt_pre
        clean_src_title = clean_src_title_pre
        clean_src_body = clean_src_body_pre

        def _clean_global_field(val: str) -> str:
            red = redact_benchmark_mentions(str(val or ""), extra_names=extra_names_opt).strip()
            cleaned, _ = detect_and_clean_ai_cliches(red)
            return redact_benchmark_mentions(cleaned, extra_names=extra_names_opt).strip()

        if "x" in requested_globals:
            x_fb = _build_fallback_x_post(
                clean_src_title,
                clean_src_body,
                x_lang=resolved_x_lang,
                suggested_hashtags=suggested_trending_hashtags,
                source_type="benchmark_today",
            )
            x_raw = global_llm_payload.get("x") if isinstance(global_llm_payload.get("x"), dict) else {}
            x_title = _clean_global_field(str(x_raw.get("title") or x_fb["title"])) or x_fb["title"]
            x_body = _clean_global_field(str(x_raw.get("body") or x_fb["body"])) or x_fb["body"]
            raw_thread = x_raw.get("thread") if isinstance(x_raw.get("thread"), list) else x_fb["thread"]
            x_thread = [
                cleaned_item
                for item in raw_thread
                if (cleaned_item := _clean_global_field(str(item or "")))
            ][:3] or [
                _clean_global_field(str(item)) for item in x_fb["thread"] if _clean_global_field(str(item))
            ]
            raw_xtags = x_raw.get("tags") if isinstance(x_raw.get("tags"), list) else x_fb["tags"]
            x_tags = [
                cleaned_tag
                for t in raw_xtags
                if (cleaned_tag := _clean_global_field(str(t)).lstrip("#").strip())
            ][:2] or [t.lstrip("#") for t in x_fb["tags"]]
            x_suggested = [f"#{t}" for t in x_tags] if resolved_x_lang == "en" else list(suggested_trending_hashtags)
            x_rep = score_ai_flavor(f"{x_title}\n{x_body}\n" + "\n".join(x_thread))
            ai_flavor_report["x"] = x_rep
            x_dir = bundle_dir / "x"
            x_dir.mkdir(parents=True, exist_ok=True)
            x_post_path = x_dir / "post.json"
            x_post_obj = {
                "platform": "x",
                "lang": resolved_x_lang,
                "source_type": "benchmark_today",
                "title": x_title,
                "body": x_body,
                "thread": x_thread,
                "tags": x_tags,
                "suggested_trending_hashtags": x_suggested,
                "ai_flavor": x_rep,
                "compliance_warnings": scan_compliance({"x": {"title": x_title, "body": x_body}}),
            }
            x_post_path.write_text(json.dumps(x_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            platforms_out["x"] = {
                "title": x_title,
                "lang": resolved_x_lang,
                "post_json": str(x_post_path),
            }

        if "facebook" in requested_globals:
            fb_fb = _build_fallback_facebook_post(
                clean_src_title,
                clean_src_body,
                x_lang=resolved_x_lang,
                suggested_hashtags=suggested_trending_hashtags,
                source_type="benchmark_today",
            )
            fb_raw = global_llm_payload.get("facebook") if isinstance(global_llm_payload.get("facebook"), dict) else {}
            fb_title = _clean_global_field(str(fb_raw.get("title") or fb_fb["title"])) or fb_fb["title"]
            fb_body = _clean_global_field(str(fb_raw.get("body") or fb_fb["body"])) or fb_fb["body"]
            raw_ftags = fb_raw.get("tags") if isinstance(fb_raw.get("tags"), list) else fb_fb["tags"]
            fb_tags = [
                cleaned_tag
                for t in raw_ftags
                if (cleaned_tag := _clean_global_field(str(t)).lstrip("#").strip())
            ][:3] or [t.lstrip("#") for t in fb_fb["tags"]]
            fb_suggested = [f"#{t}" for t in fb_tags] if resolved_x_lang == "en" else list(suggested_trending_hashtags)
            fb_rep = score_ai_flavor(f"{fb_title}\n{fb_body}")
            ai_flavor_report["facebook"] = fb_rep
            fb_dir = bundle_dir / "facebook"
            fb_dir.mkdir(parents=True, exist_ok=True)
            fb_post_path = fb_dir / "post.json"
            fb_post_obj = {
                "platform": "facebook",
                "lang": resolved_x_lang,
                "source_type": "benchmark_today",
                "title": fb_title,
                "body": fb_body,
                "tags": fb_tags,
                "suggested_trending_hashtags": fb_suggested,
                "ai_flavor": fb_rep,
                "compliance_warnings": scan_compliance({"facebook": {"title": fb_title, "body": fb_body}}),
            }
            fb_post_path.write_text(json.dumps(fb_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            platforms_out["facebook"] = {
                "title": fb_title,
                "lang": resolved_x_lang,
                "post_json": str(fb_post_path),
            }

        for gplat in ("linkedin", "threads", "instagram", "tiktok"):
            if gplat not in requested_globals:
                continue
            g_fb = _build_fallback_overseas_post(
                gplat,
                clean_src_title,
                clean_src_body,
                x_lang=resolved_x_lang,
                suggested_hashtags=suggested_trending_hashtags,
                extra_redact_names=extra_names_opt,
                source_type="benchmark_today",
            )
            g_raw = global_llm_payload.get(gplat) if isinstance(global_llm_payload.get(gplat), dict) else {}
            g_title = _clean_global_field(str(g_raw.get("title") or g_fb["title"])) or g_fb["title"]
            g_body = _clean_global_field(str(g_raw.get("body") or g_fb["body"])) or g_fb["body"]
            max_tags = 8 if gplat == "instagram" else (5 if gplat in ("linkedin", "tiktok") else 2)
            raw_gtags = g_raw.get("tags") if isinstance(g_raw.get("tags"), list) else g_fb["tags"]
            g_tags = [
                cleaned_tag
                for t in raw_gtags
                if (cleaned_tag := _clean_global_field(str(t)).lstrip("#").strip())
            ][:max_tags] or [t.lstrip("#") for t in g_fb["tags"]]
            g_suggested = [f"#{t}" for t in g_tags] if resolved_x_lang == "en" else list(suggested_trending_hashtags)
            g_rep = score_ai_flavor(f"{g_title}\n{g_body}")
            ai_flavor_report[gplat] = g_rep
            g_dir = bundle_dir / gplat
            g_dir.mkdir(parents=True, exist_ok=True)
            g_post_path = g_dir / "post.json"
            g_post_obj = {
                "platform": gplat,
                "lang": resolved_x_lang,
                "source_type": "benchmark_today",
                "title": g_title,
                "body": g_body,
                "tags": g_tags,
                "suggested_trending_hashtags": g_suggested,
                "ai_flavor": g_rep,
                "compliance_warnings": scan_compliance({gplat: {"title": g_title, "body": g_body}}),
            }
            g_post_path.write_text(json.dumps(g_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            platforms_out[gplat] = {
                "title": g_title,
                "lang": resolved_x_lang,
                "post_json": str(g_post_path),
            }

        overseas_post_objs: dict[str, dict[str, Any]] = {}
        for gplat in requested_globals:
            gp = bundle_dir / gplat / "post.json"
            if gp.is_file():
                try:
                    overseas_post_objs[gplat] = json.loads(gp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
        if overseas_post_objs:
            ov_covers = _render_overseas_covers_for_bundle(
                bundle_dir,
                overseas_post_objs,
                portrait_visual_uri=portrait_visual.get("data_uri"),
                landscape_visual_uri=landscape_visual.get("data_uri"),
                brand_name=brand_name,
                lang=resolved_x_lang,
                render_png=render_png,
            )
            for gplat, cmeta in ov_covers.items():
                if gplat in platforms_out:
                    platforms_out[gplat]["cover_html"] = cmeta["cover_html"]
                    if cmeta.get("cover_png"):
                        platforms_out[gplat]["cover_png"] = cmeta["cover_png"]

    return {
        "bundle_dir": str(bundle_dir),
        "source_archive": str(source_archive_path),
        "source_downloaded": source_downloaded,
        "ai_flavor_report": ai_flavor_report,
        "suggested_trending_hashtags": suggested_trending_hashtags,
        "platforms": platforms_out,
    }


def is_verbatim_original_copy(user_input: str, generated_text: str) -> bool:
    """Return True if generated_text is empty or copies >60% of user_input's effective sentences (>=12 chars) verbatim."""
    gen_compact = re.sub(r"\s+", "", str(generated_text or ""))
    if not gen_compact:
        return True

    raw = str(user_input or "")
    cleaned_lines: list[str] = []
    for line in raw.splitlines():
        ln = line.strip()
        if not ln:
            continue
        # Strip structural wrapper labels such as 【创作者核心观点与素材】 / 【讨论梳理结论】
        ln = re.sub(r"^【[^】]{1,24}】\s*[:：]?\s*", "", ln)
        # Strip leading markdown bullets or numbered list markers
        ln = re.sub(r"^(?:[-*•·]+|\d+[.、)）])\s*", "", ln).strip()
        if ln:
            cleaned_lines.append(ln)

    effective_sentences: list[str] = []
    for ln in cleaned_lines:
        for seg in re.split(r"[。！？!?；;]+", ln):
            compact_seg = re.sub(r"\s+", "", seg).strip()
            if len(compact_seg) >= 12:
                effective_sentences.append(compact_seg)

    if len(effective_sentences) < 2:
        return False

    matched = sum(1 for seg in effective_sentences if seg in gen_compact)
    return (matched / len(effective_sentences)) > 0.6


def _normalize_x_lang(raw: str | None) -> str:
    val = str(raw or "en").strip().lower()
    return "zh" if val in ("zh", "cn", "zh-cn", "chinese") else "en"


def _extract_english_x_tags(title: str, body: str) -> list[str]:
    """Extract 1~2 clean ASCII English hashtags for X posts (zero benchmark leaks)."""
    raw_tokens = re.findall(r"[A-Za-z][A-Za-z0-9]{1,22}", f"{title} {body}")
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "your", "have", "will",
        "into", "about", "what", "when", "where", "why", "how", "more", "most",
        "just", "real", "here", "today", "build", "make", "work", "teams", "team",
    }
    tags: list[str] = []
    for tok in raw_tokens:
        clean = redact_benchmark_mentions(tok).strip()
        if not clean or clean.lower() in stop:
            continue
        if clean.lower() not in {t.lower() for t in tags}:
            tags.append(clean)
        if len(tags) >= 2:
            break
    if not tags:
        tags = ["AIWorkflow", "BuildInPublic"]
    elif len(tags) == 1:
        tags.append("BuildInPublic" if tags[0].lower() != "buildinpublic" else "AIWorkflow")
    return tags[:2]


def _build_fallback_x_post(
    clean_title: str,
    clean_input: str,
    *,
    x_lang: str = "en",
    suggested_hashtags: list[str] | None = None,
    source_type: str = "original",
) -> dict[str, Any]:
    """Build deterministic English (default) or Chinese X / Twitter post + 3-part thread."""
    lang = _normalize_x_lang(x_lang)
    safe_title = redact_benchmark_mentions(clean_title).strip() or "Field Notes"
    safe_input = redact_benchmark_mentions(clean_input).strip() or safe_title
    clean_lines = [ln.strip() for ln in safe_input.splitlines() if ln.strip()]
    summary = clean_lines[0][:120] if clean_lines else safe_title

    if lang == "zh":
        raw_cores = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in (suggested_hashtags or [])
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:2] or ["效率工具", "出海实战"]
        tag_str = " ".join(f"#{t}" for t in raw_cores)
        body = f"{safe_title[:60]}\n\n{summary[:150]}\n\n{tag_str}".strip()
        if len(body) > 280:
            body = f"{safe_title[:50]}\n\n{summary[:170]}\n\n{tag_str}"[:280].strip()
        thread = [
            f"1/ {safe_title[:80]}：先说结论，真正拉开差距的不是工具数量，而是每天能否稳定跑完闭环。",
            f"2/ 实战观察：{summary[:140]}",
            f"3/ 如果你也在折腾类似流程，最卡壳的是哪一步？欢迎在评论区交流。 {tag_str}",
        ]
        return {
            "title": safe_title[:80],
            "body": body,
            "thread": thread,
            "tags": raw_cores,
            "lang": "zh",
        }

    # English default (overseas-ready idiomatic tweet <= 280 chars)
    en_tags = _extract_english_x_tags(safe_title, safe_input)
    tag_str = " ".join(f"#{t}" for t in en_tags)
    ascii_title_words = re.findall(r"[A-Za-z0-9][A-Za-z0-9._+-]*", safe_title)
    ascii_topic = " ".join(ascii_title_words[:8]).strip()
    en_title = (
        f"Real field notes on {ascii_topic}" if ascii_topic else "Why most workflows stall before shipping"
    )
    if source_type == "user_upload":
        lead = (
            f"Fresh hands-on capture from {ascii_topic}: shipping beats over-polishing every single time."
            if ascii_topic
            else "Fresh hands-on capture from today's build: real proof beats polished slides every single time."
        )
    else:
        lead = (
            f"Unpopular take on {ascii_topic}: 90% of teams over-engineer the stack and skip the daily feedback loop."
            if ascii_topic
            else "Unpopular take: 90% of teams over-engineer the stack and skip the daily feedback loop."
        )
    takeaway = "Keep the loop tight, test in public, and measure what actually ships."
    body = f"{lead}\n\n{takeaway} {tag_str}".strip()
    if len(body) > 280:
        body = f"{lead[:190]}\n\n{tag_str}"[:280].strip()
    thread = [
        f"1/ {lead}",
        "2/ What actually moves the needle: strip out extra steps, ship small iterations, and review real signals every evening.",
        f"3/ What part of your workflow breaks first when you scale? Reply below. {tag_str}",
    ]
    return {
        "title": en_title[:80],
        "body": body,
        "thread": thread,
        "tags": en_tags,
        "lang": "en",
    }


def _build_fallback_facebook_post(
    clean_title: str,
    clean_input: str,
    *,
    x_lang: str = "en",
    suggested_hashtags: list[str] | None = None,
    source_type: str = "original",
) -> dict[str, Any]:
    """Build deterministic English (default) or Chinese Facebook Page community post."""
    lang = _normalize_x_lang(x_lang)
    safe_title = redact_benchmark_mentions(clean_title).strip() or "Community Field Notes"
    safe_input = redact_benchmark_mentions(clean_input).strip() or safe_title
    clean_lines = [ln.strip() for ln in safe_input.splitlines() if ln.strip()]
    summary = clean_lines[0][:160] if clean_lines else safe_title

    if lang == "zh":
        raw_cores = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in (suggested_hashtags or [])
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:3] or ["出海实战", "效率工作流", "真实复盘"]
        tag_str = " ".join(f"#{t}" for t in raw_cores)
        body = (
            f"今天想和主页的朋友认真聊一个最近感触特别深的话题：{safe_title}。\n\n"
            f"很多时候大家都在追最新工具，但真正跑完几周实测后就会发现：{summary}。\n\n"
            "比起一口气搭一套看起来很炫的复杂流程，每天花 15 分钟把一个最小闭环跑稳、把真实反馈记录下来，反而最能拉出长期复利。\n\n"
            f"你最近在自己的工作或项目里，最想先简化掉哪一步？欢迎在评论区聊聊你的真实做法！\n\n{tag_str}"
        )
        return {
            "title": safe_title[:80],
            "body": body,
            "tags": raw_cores,
            "lang": "zh",
        }

    # English default: 2~4 engaging paragraphs (~160-220 words) + community question + 2~3 English #Hashtags
    en_tags = _extract_english_x_tags(safe_title, safe_input)
    if len(en_tags) < 3:
        for extra in ("CreatorEconomy", "Productivity", "StartupLife"):
            if extra.lower() not in {t.lower() for t in en_tags}:
                en_tags.append(extra)
            if len(en_tags) >= 3:
                break
    en_tags = en_tags[:3]
    tag_str = " ".join(f"#{t}" for t in en_tags)
    ascii_title_words = re.findall(r"[A-Za-z0-9][A-Za-z0-9._+-]*", safe_title)
    ascii_topic = " ".join(ascii_title_words[:8]).strip()
    en_title = (
        f"What we learned testing {ascii_topic} in real daily work"
        if ascii_topic
        else "Why simple daily loops beat complicated tool stacks"
    )
    intro = (
        f"We spent the past few weeks putting {ascii_topic} through real day-to-day work instead of glossy demos, and the biggest surprise had nothing to do with fancy features."
        if ascii_topic
        else "We spent the past few weeks testing our daily workflow in real projects instead of glossy demos, and the biggest surprise had nothing to do with fancy features."
    )
    middle = (
        "Most creators and small teams stall for the exact same reason: they wire up five different tools before proving a single repeatable habit. "
        "When we stripped the process back to one clear daily capture, a quick draft check, and honest notes on what actually resonated with readers, consistency jumped overnight."
        if source_type != "user_upload"
        else "Here is a quick behind-the-scenes look from our latest hands-on capture. Sharing raw progress in the open consistently sparks better conversations than waiting weeks for a spotless launch."
    )
    closing = (
        "Tools should give you more calm focus, not another dashboard to babysit. "
        "Start with one small loop you can finish in fifteen minutes, keep what works, and cut everything that feels heavy."
    )
    cta = "What is one step in your weekly workflow you wish you could simplify right now? Drop it in the comments — I read and reply to every note."
    body = f"{intro}\n\n{middle}\n\n{closing}\n\n{cta}\n\n{tag_str}"
    return {
        "title": en_title[:80],
        "body": body,
        "tags": en_tags,
        "lang": "en",
    }


def _build_fallback_overseas_post(
    platform: str,
    clean_title: str,
    clean_input: str,
    *,
    x_lang: str = "en",
    suggested_hashtags: list[str] | None = None,
    extra_redact_names: list[str] | None = None,
    source_type: str = "original",
) -> dict[str, Any]:
    """Build deterministic English (default) or Chinese post for linkedin / threads / instagram / tiktok."""
    plat = (platform or "").strip().lower()
    lang = _normalize_x_lang(x_lang)

    def _scrub(text: str) -> str:
        red = redact_benchmark_mentions(str(text or ""), extra_names=extra_redact_names).strip()
        cleaned, _ = detect_and_clean_ai_cliches(red)
        return redact_benchmark_mentions(cleaned, extra_names=extra_redact_names).strip()

    safe_title = _scrub(clean_title) or "Field Notes"
    safe_input = _scrub(clean_input) or safe_title
    clean_lines = [ln.strip() for ln in safe_input.splitlines() if ln.strip()]
    summary = clean_lines[0][:150] if clean_lines else safe_title

    en_base_tags = _extract_english_x_tags(safe_title, safe_input)
    ascii_words = re.findall(r"[A-Za-z0-9][A-Za-z0-9._+-]*", safe_title)
    ascii_topic = " ".join(ascii_words[:8]).strip()

    def _pad_en_tags(extras: tuple[str, ...], target: int) -> list[str]:
        out = [t for t in en_base_tags if _scrub(t)]
        for ex in extras:
            if ex.lower() not in {t.lower() for t in out}:
                out.append(ex)
            if len(out) >= target:
                break
        return out[:target]

    zh_base_tags = [
        _scrub(str(t)).lstrip("#").strip()
        for t in (suggested_hashtags or [])
        if _scrub(str(t)).lstrip("#").strip()
    ] or ["效率工作流", "实战复盘", "出海增长"]

    if plat == "linkedin":
        if lang == "zh":
            tags = (zh_base_tags + ["职场洞察", "团队效率", "产品实战"])[:4]
            tag_str = " ".join(f"#{t}" for t in tags)
            body = (
                f"大多数团队在推进「{safe_title[:50]}」时，真正拖慢进度的往往不是工具不够多，而是执行链路太重。\n\n"
                f"结合近期一线实测，总结 3 条可直接落地的判断：\n"
                f"- 核心观察：{summary[:100]}\n"
                "- 先跑通每天 15 分钟的最小验证循环，再决定要不要加新工具\n"
                "- 用真实读者反馈替代内部脑补，每周复盘一次保留高回报动作\n\n"
                f"你们团队最近在流程提效上踩过哪个印象最深的坑？欢迎在评论区交流。\n\n{tag_str}"
            )
            return {"title": safe_title[:80], "body": body, "tags": tags, "lang": "zh"}
        tags = _pad_en_tags(("Leadership", "Productivity", "AIWorkflow", "FutureOfWork", "GrowthStrategy"), 4)
        tag_str = " ".join(f"#{t}" for t in tags)
        topic_label = ascii_topic or "modern creator and team workflows"
        en_title = f"Why most teams stall on {topic_label} (and what actually works)"
        body = (
            f"Most teams do not fail at {topic_label} because they lack tools — they fail because their feedback loop is too heavy to run every week.\n\n"
            "After testing this hands-on across real projects, four practical lessons stood out:\n"
            "- Strip every workflow down to a 15-minute daily habit before adding automation.\n"
            "- Measure shipped output and real reader replies instead of vanity dashboards.\n"
            "- Reuse one strong core insight across channels in native format instead of copy-pasting.\n"
            "- Keep a human editorial check on every final post so your voice stays sharp and credible.\n\n"
            "Consistency compounds faster than complexity. Start small, review weekly, and cut anything that adds friction.\n\n"
            f"What is one workflow step your team simplified this quarter that immediately paid off? Share below.\n\n{tag_str}"
        )
        return {"title": en_title[:80], "body": body, "tags": tags, "lang": "en"}

    if plat == "threads":
        if lang == "zh":
            tags = zh_base_tags[:2]
            tag_str = " ".join(f"#{t}" for t in tags)
            body = f"说句大实话：{safe_title[:50]}。{summary[:140]} 与其堆 10 个炫酷工具，不如把每天 1 个顺手动作坚持 30 天。你怎么看？ {tag_str}"[:450].strip()
            return {"title": safe_title[:80], "body": body, "tags": tags, "lang": "zh"}
        tags = _pad_en_tags(("BuildInPublic", "CreatorLife"), 2)
        tag_str = " ".join(f"#{t}" for t in tags)
        topic_label = ascii_topic or "building daily workflows"
        body = (
            f"Honest take on {topic_label}: we spent way too long over-engineering the stack when a simple 15-minute daily loop beat everything else.\n\n"
            f"Ship one honest take a day, listen to replies, and cut the rest. Anyone else simplifying their setup right now? {tag_str}"
        )[:450].strip()
        return {"title": f"Honest take on {topic_label}"[:80], "body": body, "tags": tags, "lang": "en"}

    if plat == "instagram":
        if lang == "zh":
            tags = (zh_base_tags + ["视觉日记", "工作台实拍", "创作者日常", "效率提升", "好物分享"])[:6]
            tag_str = " ".join(f"#{t}" for t in tags)
            body = (
                f"✨ {safe_title[:45]}\n\n"
                f"{summary[:120]}\n\n"
                "少一点复杂摆拍，多一点真实记录。\n"
                "把最管用的细节留给每天都在行动的人。\n\n"
                f"👇 收藏这条备用，评论区告诉我你最喜欢哪一帧！\n\n{tag_str}"
            )
            return {"title": safe_title[:80], "body": body, "tags": tags, "lang": "zh"}
        tags = _pad_en_tags(
            ("BuildInPublic", "CreatorEconomy", "ProductivityTips", "TechWorkflow", "BehindTheScenes", "DailySetup"),
            6,
        )
        tag_str = " ".join(f"#{t}" for t in tags)
        topic_label = ascii_topic or "daily creator workflow"
        en_title = f"Behind the scenes: {topic_label}"
        body = (
            f"Real progress beats polished decks every single time.\n\n"
            f"A quick look at how we keep {topic_label} light, fast, and repeatable.\n"
            "No bloated dashboards. Just clean execution and real results.\n\n"
            f"Save this for your next sprint and tell me in the comments: what are you building this week?\n\n{tag_str}"
        )
        return {"title": en_title[:80], "body": body, "tags": tags, "lang": "en"}

    # tiktok
    if lang == "zh":
        tags = (zh_base_tags + ["效率神器", "干货分享"])[:4]
        tag_str = " ".join(f"#{t}" for t in tags)
        body = f"{safe_title[:45]}！{summary[:80]} 评论区聊聊你怎么看 {tag_str}"[:220].strip()
        return {"title": safe_title[:80], "body": body, "tags": tags, "lang": "zh"}
    tags = _pad_en_tags(("ProductivityHacks", "TechTok", "BuildInPublic", "WorkflowTips"), 4)
    tag_str = " ".join(f"#{t}" for t in tags)
    topic_label = ascii_topic or "this daily workflow"
    en_title = f"Stop overcomplicating {topic_label}"
    body = f"Stop overcomplicating {topic_label}. Here is the 15-min loop that actually ships every day. {tag_str}"[:220].strip()
    return {"title": en_title[:80], "body": body, "tags": tags, "lang": "en"}


def _build_fallback_extra_domestic_post(
    platform: str,
    clean_title: str,
    clean_body: str,
    *,
    spoken_script: str = "",
    suggested_hashtags: list[str] | None = None,
    extra_redact_names: list[str] | None = None,
    source_type: str = "original",
    cover_png: str = "",
) -> dict[str, Any]:
    """Build clean zero-extra-cost Chinese post payload for zhihu / bilibili / toutiao."""
    plat = (platform or "").strip().lower()

    def _scrub(text: str) -> str:
        red = redact_benchmark_mentions(str(text or ""), extra_names=extra_redact_names).strip()
        cleaned, _ = detect_and_clean_ai_cliches(red)
        return redact_benchmark_mentions(cleaned, extra_names=extra_redact_names).strip()

    safe_title = _scrub(clean_title) or "一线实战复盘"
    safe_body = _scrub(clean_body) or safe_title
    safe_spoken = _scrub(spoken_script)
    raw_cores = [
        _scrub(str(t)).lstrip("#").strip()
        for t in (suggested_hashtags or [])
        if _scrub(str(t)).lstrip("#").strip()
    ][:4] or ["效率工具", "实战复盘", "科技观察"]
    clean_tags = raw_cores[:3]
    suggested = [f"#{t}" for t in clean_tags]

    if plat == "zhihu":
        body = (
            safe_body
            if len(safe_body) >= 120
            else (
                f"{safe_body}\n\n"
                "## 一线实测后的核心结论\n\n"
                "把问题拆解到每天可执行的最小动作后，真正拉开差距的往往不是堆砌概念，而是持续记录真实反馈。\n\n"
                "欢迎在评论区补充你的实战经验。"
            )
        )
        return {
            "platform": "zhihu",
            "source_type": source_type,
            "title": safe_title[:50],
            "body": body,
            "tags": clean_tags,
            "suggested_trending_hashtags": suggested,
            **({"cover_png": cover_png} if cover_png else {}),
        }

    if plat == "bilibili":
        intro = safe_body[:220]
        spoken = safe_spoken or f"大家好，今天用 60 秒聊清楚「{safe_title[:36]}」：{intro[:120]}"
        return {
            "platform": "bilibili",
            "source_type": source_type,
            "title": safe_title[:80],
            "body": f"{intro}\n\n觉得有启发欢迎一键三连，在评论区聊聊你的真实体验！",
            "spoken_script": spoken,
            "tags": clean_tags,
            "suggested_trending_hashtags": suggested,
            **({"cover_png": cover_png} if cover_png else {}),
        }

    # toutiao
    tt_body = (
        safe_body
        if len(safe_body) >= 100
        else (
            f"{safe_body}\n\n"
            "很多朋友在实践时最容易踩的坑，是一开始把方案想得太重。"
            "先把最核心的一步跑顺，再逐步迭代，效果往往更扎实。\n\n"
            "你怎么看这件事？欢迎在评论区聊聊。"
        )
    )
    return {
        "platform": "toutiao",
        "source_type": source_type,
        "title": safe_title[:30],
        "body": tt_body,
        "tags": clean_tags,
        "suggested_trending_hashtags": suggested,
        **({"cover_png": cover_png} if cover_png else {}),
    }


def build_original_creation_prompts(
    topic_title: str,
    user_input: str,
    *,
    input_mode: str = "idea",
    style: str = "sharp_opinion",
    project_brief: dict[str, Any] | None = None,
    target_platforms: list[str] | None = None,
    strict_rewrite_retry: bool = False,
    x_lang: str = "en",
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for original multi-platform viral copywriting bound to project persona."""
    mode = input_mode if input_mode in ORIGINAL_INPUT_MODES else "idea"
    preset = style if style in ORIGINAL_STYLE_PRESETS else "sharp_opinion"
    brief = project_brief if isinstance(project_brief, dict) else {}
    positioning = str(brief.get("positioning") or brief.get("brand_positioning") or "独立科技与效率实践者").strip()
    audience = str(brief.get("target_audience") or "关注 AI、效率工具与真实落地的职场人与创作者").strip()
    persona = str(brief.get("persona") or "说人话、重实测、拒绝空话的一线实践者").strip()
    plats = [p for p in (target_platforms or ["xiaohongshu", "douyin", "channels", "wechat"]) if p]

    clean_title = redact_benchmark_mentions(str(topic_title or "")).strip()
    clean_input = redact_benchmark_mentions(str(user_input or "")).strip()
    resolved_x_lang = _normalize_x_lang(x_lang)
    include_x = "x" in plats
    include_fb = "facebook" in plats
    include_li = "linkedin" in plats
    include_th = "threads" in plats
    include_ig = "instagram" in plats
    include_tk = "tiktok" in plats
    x_rule_block = ""
    x_schema_line = ""
    extra_keys: list[str] = []
    if include_x:
        extra_keys.append("x")
        if resolved_x_lang == "zh":
            x_rule_block += (
                "E. X / Twitter（x，中文推文 + 3 段式 Thread）：\n"
                "   1. body 简洁有力（≤ 280 字），直接抛反常识观点或实测结论，末尾附 1~2 个干净 #Hashtag；\n"
                "   2. thread 为 2~3 条简短递进展开推文，无 AI 套话、零对标泄露。\n"
            )
        else:
            x_rule_block += (
                "E. X / Twitter（x，地道英文出海爆款推文 + 3 段式 Thread）：\n"
                "   1. 必须使用地道母语级英文（严禁翻译腔与 AI 套话），body ≤ 280 字符优先，短句有冲击力，末尾仅附 1~2 个干净英文 #Hashtag；\n"
                "   2. thread 提供 2~3 条可选英文展开推文，保留用户真实核心观点，零对标账号泄露。\n"
            )
        x_schema_line += "   - x: {title, body, thread, tags}\n"
    if include_fb:
        extra_keys.append("facebook")
        if resolved_x_lang == "zh":
            x_rule_block += (
                "F. Facebook 主页（facebook，中文社区互动长帖）：\n"
                "   1. body 为 2~4 段自然故事/观点长帖，开篇钩子 + 清晰分段 + 结尾开放式评论互动问题 + 2~3 个干净 #Hashtag；\n"
                "   2. 无 AI 套话、零对标泄露。\n"
            )
        else:
            x_rule_block += (
                "F. Facebook 主页（facebook，地道英文海外社区长帖）：\n"
                "   1. 必须使用地道母语级英文（150~350 英文词，2~4 个清晰自然段落），含故事/观点开篇钩子、真实洞见、评论区互动提问与 2~3 个干净英文 #Hashtag；\n"
                "   2. 严禁翻译腔与 AI 套话，零对标账号泄露。\n"
            )
        x_schema_line += "   - facebook: {title, body, tags}\n"
    if include_li:
        extra_keys.append("linkedin")
        x_rule_block += (
            "G. LinkedIn（linkedin，B2B 专业洞察长帖）：强观点开篇 + 3~4 条要点清单 + 讨论引导问题 + 3~5 个 #Hashtag（"
            + ("中文" if resolved_x_lang == "zh" else "地道英文 150~260 词")
            + "）。\n"
        )
        x_schema_line += "   - linkedin: {title, body, tags}\n"
    if include_th:
        extra_keys.append("threads")
        x_rule_block += (
            "H. Threads（threads，轻松对话式短帖）：口语化观点 + 1~2 个 #Hashtag（"
            + ("中文 ≤ 450 字" if resolved_x_lang == "zh" else "地道英文 ≤ 450 字符")
            + "）。\n"
        )
        x_schema_line += "   - threads: {title, body, tags}\n"
    if include_ig:
        extra_keys.append("instagram")
        x_rule_block += (
            "I. Instagram（instagram，视觉优先图文/Reels 贴文）：吸睛首句 + 分段短句 + 互动号召 + 5~8 个 #Hashtag（"
            + ("中文" if resolved_x_lang == "zh" else "地道英文")
            + "）。\n"
        )
        x_schema_line += "   - instagram: {title, body, tags}\n"
    if include_tk:
        extra_keys.append("tiktok")
        x_rule_block += (
            "J. TikTok（tiktok，短视频爆款标题与描述）：精炼钩子文案 + 3~5 个热门 #Hashtag（"
            + ("中文 ≤ 220 字" if resolved_x_lang == "zh" else "地道英文 ≤ 220 字符")
            + "）。\n"
        )
        x_schema_line += "   - tiktok: {title, body, tags}\n"
    json_keys = ", ".join(["xiaohongshu", "douyin", "channels", "wechat", *extra_keys, "visual_brief"])

    system_prompt = (
        "你是一位资深自媒体爆款内容总监，正在为以下个人账号项目将用户的论点与论据彻底重构为多平台差异化爆款软文：\n"
        f"- 项目定位：{positioning}\n"
        f"- 目标受众：{audience}\n"
        f"- 账号人设：{persona}\n"
        f"- 创作风格：{_ORIGINAL_STYLE_DESCRIPTIONS[preset]}\n"
        f"- 输入约束：{_ORIGINAL_MODE_INSTRUCTIONS[mode]}\n\n"
        "多平台爆款软文结构硬规范（各平台内容严禁雷同/共用正文，严禁逐字照搬用户对话原话）：\n"
        "A. 微信公众号（wechat.article_markdown，1200~1800 字深度爆款长文）：\n"
        "   1. 强钩子开篇：用反常识结论或真实职场/生活痛点场景拉住读者，前 3 句不准平铺直叙；\n"
        "   2. 3~4 个递进式 `##` 二级小标题，每节包含「核心论点 + 具体场景/推演/对比 + 1 句可划线转发的 `> 金句`」；\n"
        "   3. 结尾给出可落地判断/预判 + 1 句引发评论区讨论的开放式提问；\n"
        "   4. 严禁在正文重复输出 `# 标题`（标题放 wechat.title），严禁照搬用户聊天原句。\n"
        "B. 小红书（xiaohongshu，300~550 字高收藏爆款图文笔记）：\n"
        "   1. title ≤ 20 字，带情绪张力或反差感；\n"
        "   2. body 采用「1 句戳心痛点/反常识开头 + 3~4 组短段落清单（每段 ≤ 3 行，克制使用 🔥/📌/💡/👇 等 Emoji 锚点）+ 1 句收藏金句 + 评论区互动提问」，口语化、有呼吸感。\n"
        "C. 抖音（douyin，45~60 秒高完播短视频）：\n"
        "   1. spoken_script 160~260 字纯口语短句：前 3 秒反常识强钩子 → 中段 2 个递进反转/干货点 → 结尾 1 句强互动收口，禁止书面长难句；\n"
        "   2. body ≤ 80 字精炼导语（与 spoken_script 区分）。\n"
        "D. 微信视频号（channels，45~60 秒稳重观点口播）：\n"
        "   1. spoken_script 180~280 字：前 3 秒价值判断钩子 → 清晰逻辑推演 → 适合转发朋友圈的克制深度收尾；\n"
        "   2. body ≤ 100 字克制摘要。\n"
        f"{x_rule_block}\n"
        "严格红线：\n"
        "1. 严禁逐字照搬或简单拼接用户聊天原话，必须彻底重构表达、叙事节奏与平台结构；同时保留用户的核心论点与真实立场，绝不胡编虚假数据。\n"
        "2. 全面去除 AI 腔（严禁使用「随着……快速发展」「值得注意的是」「综上所述」「赋能」「抓手」「生态闭环」等套话）。\n"
        "3. 严禁出现任何对标账号名称或第三方媒体署名（如机器之心、量子位、新智元、36氪等）。\n"
        f"4. 仅输出合法 JSON 对象，包含键：{json_keys}。\n"
        "   - xiaohongshu: {title, body, tags}\n"
        "   - douyin: {title, body, spoken_script, tags}\n"
        "   - channels: {title, body, spoken_script, tags}\n"
        "   - wechat: {title, digest, article_markdown}\n"
        f"{x_schema_line}"
        "   - visual_brief: {hero_prompt, badge_text, theme}\n"
    )
    user_prompt = (
        f"目标平台：{', '.join(plats)}\n"
        f"输入模式：{mode}\n"
        f"主题/标题（选填）：{clean_title or '（请根据下方核心内容提炼吸睛且克制的标题）'}\n"
        f"用户原创核心论点与素材（仅作骨架，严禁逐字照搬）：\n{clean_input}\n"
    )
    if strict_rewrite_retry:
        user_prompt += (
            "\n【强制重构警告】上一版输出过于接近原对话原句！本次必须彻底打碎原有句式与段落顺序，"
            "仅保留用户的核心论点与立场作为骨架，严格按微信公众号/小红书/抖音/微信视频号各自的爆款软文结构彻底重写，"
            "绝不复用原对话句子！\n"
        )
    return system_prompt, user_prompt


def _build_fallback_original_payload(
    title: str,
    user_input: str,
    style: str,
    tags: list[str],
) -> dict[str, Any]:
    """Deterministic zero-network fallback payload preserving user's original points."""
    clean_lines = [ln.strip() for ln in (user_input or "").splitlines() if ln.strip()]
    summary = clean_lines[0][:90] if clean_lines else title
    body_text = "\n\n".join(clean_lines) if clean_lines else title
    raw_tag_cores = [t.lstrip("#").strip() for t in tags if t.lstrip("#").strip()] or ["效率工具", "实战复盘"]
    spoken = f"今天聊一个真实体会：{title}。{summary}。最核心的一点其实很简单：{clean_lines[-1][:100] if clean_lines else title}。"
    wx_sections = "\n\n".join(
        f"## 要点 {idx + 1}\n\n{ln}" for idx, ln in enumerate(clean_lines[:5])
    ) or f"## 核心观点\n\n{body_text}"
    wx_md = f"{summary}\n\n{wx_sections}\n\n## 写在最后\n\n把想法落到日常小动作里，比空谈更有价值。"
    return {
        "xiaohongshu": {
            "title": title[:20],
            "body": f"{body_text}\n\n你平时遇到类似场景会怎么处理？欢迎在评论区聊聊。",
            "tags": raw_tag_cores[:4],
        },
        "douyin": {
            "title": title[:28],
            "body": f"{summary} #{' #'.join(raw_tag_cores[:3])}",
            "spoken_script": spoken,
            "tags": raw_tag_cores[:3],
        },
        "channels": {
            "title": title[:28],
            "body": f"{summary}，分享给正在实践的朋友。",
            "spoken_script": spoken,
            "tags": raw_tag_cores[:3],
        },
        "wechat": {
            "title": title[:48],
            "digest": summary[:110],
            "article_markdown": wx_md,
        },
        "visual_brief": {
            "hero_prompt": f"clean editorial tech illustration for {title}",
            "badge_text": "原创观点" if style == "sharp_opinion" else "原创实录",
            "theme": "obsidian_blue",
        },
    }


def generate_original_to_platforms(
    topic_title: str,
    user_input: str,
    *,
    output_dir: Path | str,
    project_brief: dict[str, Any] | None = None,
    input_mode: str = "idea",
    style: str = "sharp_opinion",
    platforms: list[str] | None = None,
    dry_run: bool = False,
    render_png: bool = False,
    hot_trends: list[str] | None = None,
    x_lang: str = "en",
) -> dict[str, Any]:
    """Generate original multi-platform text drafts (text-only by default, render_png=False)."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    mode = input_mode if input_mode in ORIGINAL_INPUT_MODES else "idea"
    preset = style if style in ORIGINAL_STYLE_PRESETS else "sharp_opinion"
    resolved_x_lang = _normalize_x_lang(x_lang)
    default_plats = ("xiaohongshu", "douyin", "channels", "wechat")
    valid_plats = (
        "xiaohongshu",
        "douyin",
        "channels",
        "wechat",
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
    target_platforms = [p for p in (platforms or list(default_plats)) if p in valid_plats]
    if not target_platforms:
        target_platforms = list(default_plats)

    clean_input = redact_benchmark_mentions(str(user_input or "")).strip()
    clean_title = redact_benchmark_mentions(str(topic_title or "")).strip()
    if not clean_title:
        first_line = next((ln.strip() for ln in clean_input.splitlines() if ln.strip()), "原创思考笔记")
        clean_title = first_line[:32]

    suggested_hashtags = match_trending_hashtags(
        clean_title,
        clean_input,
        hot_trends=hot_trends,
        limit=3,
    )

    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    gw_token = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
    has_live_key = (
        (bool(api_key) and not api_key.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
        or (bool(gw_token) and not gw_token.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
    )
    payload: dict[str, Any] | None = None
    ai_rewritten = False
    used_fallback = False
    if not dry_run and has_live_key:
        try:
            sys_prompt, usr_prompt = build_original_creation_prompts(
                clean_title,
                clean_input,
                input_mode=mode,
                style=preset,
                project_brief=project_brief,
                target_platforms=target_platforms,
                x_lang=resolved_x_lang,
            )
            raw_payload = call_deepseek(sys_prompt, usr_prompt, timeout=120)
            if isinstance(raw_payload, dict):
                payload = raw_payload
                ai_rewritten = True
                wx_check = str((payload.get("wechat") or {}).get("article_markdown") or "") if isinstance(payload.get("wechat"), dict) else ""
                xhs_check = str((payload.get("xiaohongshu") or {}).get("body") or "") if isinstance(payload.get("xiaohongshu"), dict) else ""
                if is_verbatim_original_copy(clean_input, wx_check) or is_verbatim_original_copy(clean_input, xhs_check):
                    retry_sys, retry_usr = build_original_creation_prompts(
                        clean_title,
                        clean_input,
                        input_mode=mode,
                        style=preset,
                        project_brief=project_brief,
                        target_platforms=target_platforms,
                        strict_rewrite_retry=True,
                        x_lang=resolved_x_lang,
                    )
                    retry_payload = call_deepseek(retry_sys, retry_usr, timeout=120)
                    if isinstance(retry_payload, dict):
                        payload = retry_payload
        except Exception:
            payload = None
            ai_rewritten = False

    if payload is None:
        payload = _build_fallback_original_payload(clean_title, clean_input, preset, suggested_hashtags)
        ai_rewritten = False
        used_fallback = True

    bundle_dir = Path(output_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    today_str = dt.date.today().isoformat()
    brief = project_brief if isinstance(project_brief, dict) else {}
    brand_name = str(brief.get("brand_name") or brief.get("name") or "原创专栏").strip()

    ai_flavor_report: dict[str, dict[str, Any]] = {}
    platforms_out: dict[str, dict[str, Any]] = {}
    all_warnings = scan_compliance(payload)

    def _clean_field(raw_text: str) -> tuple[str, list[str]]:
        redacted = redact_benchmark_mentions(str(raw_text or "")).strip()
        cleaned, hits = detect_and_clean_ai_cliches(redacted)
        return cleaned, hits

    for plat in ("xiaohongshu", "douyin", "channels"):
        p_raw = payload.get(plat) if isinstance(payload.get(plat), dict) else {}
        p_title, hits_t = _clean_field(str(p_raw.get("title") or clean_title))
        p_body, hits_b = _clean_field(str(p_raw.get("body") or clean_input))
        p_spoken, hits_s = _clean_field(str(p_raw.get("spoken_script") or ""))
        raw_tags = p_raw.get("tags") if isinstance(p_raw.get("tags"), list) else []
        clean_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_tags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ] or [t.lstrip("#") for t in suggested_hashtags]

        all_hits = hits_t + hits_b + hits_s
        ai_flavor_report[plat] = {"is_clean": len(all_hits) == 0, "cliches_removed": all_hits}

        p_dir = bundle_dir / plat
        p_dir.mkdir(parents=True, exist_ok=True)
        post_obj: dict[str, Any] = {
            "platform": plat,
            "source_type": "original",
            "input_mode": mode,
            "style": preset,
            "title": p_title or clean_title,
            "body": p_body or clean_input,
            "tags": clean_tags,
            "suggested_trending_hashtags": suggested_hashtags,
            "ai_flavor": ai_flavor_report[plat],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == plat],
        }
        if plat in ("douyin", "channels"):
            post_obj["spoken_script"] = p_spoken or p_body or clean_input
        post_path = p_dir / "post.json"
        post_path.write_text(json.dumps(post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out[plat] = {"title": post_obj["title"], "post_json": str(post_path)}

    wx_raw = payload.get("wechat") if isinstance(payload.get("wechat"), dict) else {}
    wx_title, hits_wt = _clean_field(str(wx_raw.get("title") or clean_title))
    wx_digest, hits_wd = _clean_field(str(wx_raw.get("digest") or clean_input[:110]))
    wx_md, hits_wm = _clean_field(str(wx_raw.get("article_markdown") or clean_input))
    wx_hits = hits_wt + hits_wd + hits_wm
    ai_flavor_report["wechat"] = {"is_clean": len(wx_hits) == 0, "cliches_removed": wx_hits}

    wx_dir = bundle_dir / "wechat"
    wx_dir.mkdir(parents=True, exist_ok=True)
    wx_html = markdown_to_wechat_html(wx_md or clean_input, title=wx_title or clean_title, brand_name=brand_name, strip_h1=True)
    (wx_dir / "article.md").write_text(wx_md or clean_input, encoding="utf-8")
    (wx_dir / "article.html").write_text(wx_html, encoding="utf-8")
    (wx_dir / "meta.json").write_text(
        json.dumps(
            {
                "title": wx_title or clean_title,
                "digest": wx_digest or clean_title,
                "source_type": "original",
                "input_mode": mode,
                "style": preset,
                "date": today_str,
                "ai_flavor": ai_flavor_report["wechat"],
                "compliance_warnings": [w for w in all_warnings if w.get("platform") == "wechat"],
                "suggested_trending_hashtags": suggested_hashtags,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    platforms_out["wechat"] = {
        "title": wx_title or clean_title,
        "meta_json": str(wx_dir / "meta.json"),
        "article_md": str(wx_dir / "article.md"),
        "article_html": str(wx_dir / "article.html"),
    }

    for eplat in ("zhihu", "bilibili", "toutiao"):
        if eplat not in target_platforms:
            continue
        e_raw = payload.get(eplat) if isinstance(payload.get(eplat), dict) else {}
        if eplat in ("zhihu", "toutiao"):
            fb_e = _build_fallback_extra_domestic_post(
                eplat,
                wx_title or clean_title,
                wx_md or clean_input,
                suggested_hashtags=suggested_hashtags,
                source_type="original",
            )
        else:
            dy_p = payload.get("douyin") if isinstance(payload.get("douyin"), dict) else {}
            fb_e = _build_fallback_extra_domestic_post(
                "bilibili",
                str(dy_p.get("title") or clean_title),
                str(dy_p.get("body") or clean_input),
                spoken_script=str(dy_p.get("spoken_script") or ""),
                suggested_hashtags=suggested_hashtags,
                source_type="original",
            )
        e_title, h_et = _clean_field(str(e_raw.get("title") or fb_e["title"]))
        e_body, h_eb = _clean_field(str(e_raw.get("body") or fb_e["body"]))
        e_spoken, h_es = _clean_field(str(e_raw.get("spoken_script") or fb_e.get("spoken_script") or ""))
        raw_etags = e_raw.get("tags") if isinstance(e_raw.get("tags"), list) else fb_e["tags"]
        e_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_etags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:4] or list(fb_e["tags"])
        e_hits = h_et + h_eb + h_es
        ai_flavor_report[eplat] = {"is_clean": len(e_hits) == 0, "cliches_removed": e_hits}
        e_dir = bundle_dir / eplat
        e_dir.mkdir(parents=True, exist_ok=True)
        e_post_obj: dict[str, Any] = {
            "platform": eplat,
            "source_type": "original",
            "input_mode": mode,
            "style": preset,
            "title": e_title or fb_e["title"],
            "body": e_body or fb_e["body"],
            "tags": e_tags,
            "suggested_trending_hashtags": suggested_hashtags,
            "ai_flavor": ai_flavor_report[eplat],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == eplat],
        }
        if eplat == "bilibili":
            e_post_obj["spoken_script"] = e_spoken or fb_e.get("spoken_script") or e_post_obj["body"]
        e_post_path = e_dir / "post.json"
        e_post_path.write_text(json.dumps(e_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out[eplat] = {"title": e_post_obj["title"], "post_json": str(e_post_path)}

    if "x" in target_platforms:
        x_fb = _build_fallback_x_post(
            clean_title,
            clean_input,
            x_lang=resolved_x_lang,
            suggested_hashtags=suggested_hashtags,
            source_type="original",
        )
        x_raw = payload.get("x") if isinstance(payload.get("x"), dict) else {}
        x_title, h_xt = _clean_field(str(x_raw.get("title") or x_fb["title"]))
        x_body, h_xb = _clean_field(str(x_raw.get("body") or x_fb["body"]))
        raw_thread = x_raw.get("thread") if isinstance(x_raw.get("thread"), list) else x_fb["thread"]
        x_thread: list[str] = []
        thread_hits: list[str] = []
        for item in raw_thread:
            c_item, h_item = _clean_field(str(item or ""))
            thread_hits.extend(h_item)
            if c_item:
                x_thread.append(c_item)
        if not x_thread:
            x_thread = list(x_fb["thread"])
        raw_xtags = x_raw.get("tags") if isinstance(x_raw.get("tags"), list) else x_fb["tags"]
        x_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_xtags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:2] or list(x_fb["tags"])
        x_suggested = [f"#{t}" for t in x_tags] if resolved_x_lang == "en" else list(suggested_hashtags)
        x_hits = h_xt + h_xb + thread_hits
        ai_flavor_report["x"] = {"is_clean": len(x_hits) == 0, "cliches_removed": x_hits}

        x_dir = bundle_dir / "x"
        x_dir.mkdir(parents=True, exist_ok=True)
        x_post_path = x_dir / "post.json"
        x_post_obj = {
            "platform": "x",
            "lang": resolved_x_lang,
            "source_type": "original",
            "input_mode": mode,
            "style": preset,
            "title": x_title or x_fb["title"],
            "body": x_body or x_fb["body"],
            "thread": x_thread[:3],
            "tags": x_tags,
            "suggested_trending_hashtags": x_suggested,
            "ai_flavor": ai_flavor_report["x"],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == "x"],
        }
        x_post_path.write_text(json.dumps(x_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out["x"] = {
            "title": x_post_obj["title"],
            "lang": resolved_x_lang,
            "post_json": str(x_post_path),
        }

    if "facebook" in target_platforms:
        fb_fb = _build_fallback_facebook_post(
            clean_title,
            clean_input,
            x_lang=resolved_x_lang,
            suggested_hashtags=suggested_hashtags,
            source_type="original",
        )
        fb_raw = payload.get("facebook") if isinstance(payload.get("facebook"), dict) else {}
        fb_title, h_ft = _clean_field(str(fb_raw.get("title") or fb_fb["title"]))
        fb_body, h_fb = _clean_field(str(fb_raw.get("body") or fb_fb["body"]))
        raw_ftags = fb_raw.get("tags") if isinstance(fb_raw.get("tags"), list) else fb_fb["tags"]
        fb_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_ftags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:3] or list(fb_fb["tags"])
        fb_suggested = [f"#{t}" for t in fb_tags] if resolved_x_lang == "en" else list(suggested_hashtags)
        fb_hits = h_ft + h_fb
        ai_flavor_report["facebook"] = {"is_clean": len(fb_hits) == 0, "cliches_removed": fb_hits}

        fb_dir = bundle_dir / "facebook"
        fb_dir.mkdir(parents=True, exist_ok=True)
        fb_post_path = fb_dir / "post.json"
        fb_post_obj = {
            "platform": "facebook",
            "lang": resolved_x_lang,
            "source_type": "original",
            "input_mode": mode,
            "style": preset,
            "title": fb_title or fb_fb["title"],
            "body": fb_body or fb_fb["body"],
            "tags": fb_tags,
            "suggested_trending_hashtags": fb_suggested,
            "ai_flavor": ai_flavor_report["facebook"],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == "facebook"],
        }
        fb_post_path.write_text(json.dumps(fb_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out["facebook"] = {
            "title": fb_post_obj["title"],
            "lang": resolved_x_lang,
            "post_json": str(fb_post_path),
        }

    for gplat in ("linkedin", "threads", "instagram", "tiktok"):
        if gplat not in target_platforms:
            continue
        g_fb = _build_fallback_overseas_post(
            gplat,
            clean_title,
            clean_input,
            x_lang=resolved_x_lang,
            suggested_hashtags=suggested_hashtags,
            source_type="original",
        )
        g_raw = payload.get(gplat) if isinstance(payload.get(gplat), dict) else {}
        g_title, h_gt = _clean_field(str(g_raw.get("title") or g_fb["title"]))
        g_body, h_gb = _clean_field(str(g_raw.get("body") or g_fb["body"]))
        max_tags = 8 if gplat == "instagram" else (5 if gplat in ("linkedin", "tiktok") else 2)
        raw_gtags = g_raw.get("tags") if isinstance(g_raw.get("tags"), list) else g_fb["tags"]
        g_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_gtags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:max_tags] or list(g_fb["tags"])
        g_suggested = [f"#{t}" for t in g_tags] if resolved_x_lang == "en" else list(suggested_hashtags)
        g_hits = h_gt + h_gb
        ai_flavor_report[gplat] = {"is_clean": len(g_hits) == 0, "cliches_removed": g_hits}

        g_dir = bundle_dir / gplat
        g_dir.mkdir(parents=True, exist_ok=True)
        g_post_path = g_dir / "post.json"
        g_post_obj = {
            "platform": gplat,
            "lang": resolved_x_lang,
            "source_type": "original",
            "input_mode": mode,
            "style": preset,
            "title": g_title or g_fb["title"],
            "body": g_body or g_fb["body"],
            "tags": g_tags,
            "suggested_trending_hashtags": g_suggested,
            "ai_flavor": ai_flavor_report[gplat],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == gplat],
        }
        g_post_path.write_text(json.dumps(g_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out[gplat] = {
            "title": g_post_obj["title"],
            "lang": resolved_x_lang,
            "post_json": str(g_post_path),
        }

    orig_overseas_posts: dict[str, dict[str, Any]] = {}
    for gplat in ("x", "facebook", "linkedin", "threads", "instagram", "tiktok"):
        if gplat in target_platforms:
            gp = bundle_dir / gplat / "post.json"
            if gp.is_file():
                try:
                    orig_overseas_posts[gplat] = json.loads(gp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
    if orig_overseas_posts:
        ov_brand = str((project_brief or {}).get("name") or "").strip()
        ov_covers = _render_overseas_covers_for_bundle(
            bundle_dir,
            orig_overseas_posts,
            brand_name=ov_brand,
            lang=resolved_x_lang,
            render_png=bool(render_png),
        )
        for gplat, cmeta in ov_covers.items():
            if gplat in platforms_out:
                platforms_out[gplat]["cover_html"] = cmeta["cover_html"]
                if cmeta.get("cover_png"):
                    platforms_out[gplat]["cover_png"] = cmeta["cover_png"]

    visual_brief = payload.get("visual_brief") if isinstance(payload.get("visual_brief"), dict) else {}
    (bundle_dir / "meta.json").write_text(
        json.dumps(
            {
                "source_type": "original",
                "input_mode": mode,
                "style": preset,
                "title": wx_title or clean_title,
                "date": today_str,
                "target_platforms": target_platforms,
                "suggested_trending_hashtags": suggested_hashtags,
                "visual_brief": visual_brief,
                "render_png": bool(render_png),
                "ai_rewritten": ai_rewritten,
                "used_fallback": used_fallback,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    return {
        "ok": True,
        "draft_only": DRAFT_ONLY,
        "source_type": "original",
        "bundle_dir": str(bundle_dir),
        "input_mode": mode,
        "style": preset,
        "title": wx_title or clean_title,
        "suggested_trending_hashtags": suggested_hashtags,
        "ai_rewritten": ai_rewritten,
        "used_fallback": used_fallback,
        "ai_flavor_report": ai_flavor_report,
        "platforms": platforms_out,
    }


def _save_image_as_png_or_copy(src: Path, dest: Path) -> None:
    """Convert uploaded image to PNG when Pillow can decode it; otherwise copy bytes verbatim (zero hard deps)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(src) as img:
            converted = img.convert("RGBA" if "A" in img.getbands() else "RGB")
            converted.save(dest, format="PNG")
            return
    except Exception:
        pass
    import shutil

    shutil.copyfile(src, dest)


def _try_create_channels_video_variant(src_mp4: Path, dst_mp4: Path) -> bool:
    """Create an independent-MD5 video variant for WeChat Channels (best-effort, never raises)."""
    try:
        import video_maker  # noqa: E402

        fn = getattr(video_maker, "create_channels_video_variant", None)
        if callable(fn):
            fn(src_mp4, dst_mp4)
            return dst_mp4.is_file() and dst_mp4.stat().st_size > 0
    except Exception:
        pass
    try:
        import shutil
        import subprocess

        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return False
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_mp4),
                "-c",
                "copy",
                "-map_metadata",
                "-1",
                str(dst_mp4),
            ],
            capture_output=True,
            timeout=60,
            check=False,
        )
        return proc.returncode == 0 and dst_mp4.is_file() and dst_mp4.stat().st_size > 0
    except Exception:
        return False


def generate_caption_bundle_for_user_media(
    *,
    media_type: str,
    saved_media_files: list[Path | str],
    output_dir: Path | str,
    user_note: str = "",
    topic_title: str = "",
    project_brief: dict[str, Any] | None = None,
    platforms: list[str] | None = None,
    dry_run: bool = False,
    hot_trends: list[str] | None = None,
    x_lang: str = "en",
    video_en_mode: str = "dub_and_sub",
) -> dict[str, Any]:
    """Generate AI platform titles/captions/hashtags for user-uploaded images or video and materialize ready assets."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    mtype = (media_type or "").strip().lower()
    if mtype not in ("image", "video"):
        raise ValueError(f"Unsupported media_type: {media_type!r} (expected 'image' or 'video')")

    media_paths = [Path(p) for p in (saved_media_files or []) if str(p).strip()]
    if not media_paths:
        raise ValueError("saved_media_files must contain at least one file")
    for mp in media_paths:
        if not mp.is_file():
            raise FileNotFoundError(f"Uploaded media file not found: {mp}")

    resolved_x_lang = _normalize_x_lang(x_lang)
    raw_en_mode = str(video_en_mode or "dub_and_sub").strip().lower()
    resolved_video_en_mode = (
        raw_en_mode if raw_en_mode in ("dub_and_sub", "sub_only", "keep_original") else "dub_and_sub"
    )
    valid_plats = (
        "xiaohongshu",
        "douyin",
        "channels",
        "wechat",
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
    default_plats = ["xiaohongshu", "wechat"] if mtype == "image" else ["douyin", "channels"]
    target_platforms = [p for p in (platforms or default_plats) if p in valid_plats]
    if not target_platforms:
        target_platforms = list(default_plats)
    target_platforms = list(dict.fromkeys(target_platforms))

    brief = project_brief if isinstance(project_brief, dict) else {}
    positioning = str(brief.get("positioning") or brief.get("brand_positioning") or "独立科技与效率实践者").strip()
    audience = str(brief.get("target_audience") or "关注 AI、效率工具与真实落地的职场人与创作者").strip()
    persona = str(brief.get("persona") or "说人话、重实测、拒绝空话的一线实践者").strip()
    brand_name = str(brief.get("brand_name") or brief.get("name") or "原创专栏").strip()

    clean_note = redact_benchmark_mentions(str(user_note or "")).strip()
    clean_title = redact_benchmark_mentions(str(topic_title or "")).strip()
    first_stem = redact_benchmark_mentions(media_paths[0].stem).strip() or ("实拍图集" if mtype == "image" else "实拍短视频")
    if not clean_title:
        if clean_note:
            first_line = next((ln.strip() for ln in clean_note.splitlines() if ln.strip()), "")
            clean_title = first_line[:28] or first_stem[:28]
        else:
            clean_title = first_stem[:28]

    suggested_hashtags = match_trending_hashtags(
        clean_title,
        clean_note or first_stem,
        hot_trends=hot_trends,
        limit=3,
    )
    raw_tag_cores = [t.lstrip("#").strip() for t in suggested_hashtags if t.lstrip("#").strip()] or [
        "实拍记录",
        "日常分享",
    ]

    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    gw_token = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
    has_live_key = (
        (bool(api_key) and not api_key.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
        or (bool(gw_token) and not gw_token.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
    )
    payload: dict[str, Any] | None = None
    ai_rewritten = False
    used_fallback = False

    if not dry_run and has_live_key:
        try:
            sys_prompt = (
                "你是资深自媒体爆款编辑，用户已亲自提供实拍图片或短视频，请你按项目人设为勾选平台配好差异化爆款标题、短内容介绍与 2~3 个干净热词：\n"
                f"- 项目定位：{positioning}\n"
                f"- 目标受众：{audience}\n"
                f"- 账号人设：{persona}\n"
                "平台要求：\n"
                "1. xiaohongshu: title ≤ 20 字，body 120~280 字（克制使用 📌/💡/👇 Emoji 锚点 + 短句 + 评论区互动提问），tags 2~3 个短词；\n"
                "2. douyin: title ≤ 28 字，body ≤ 80 字精炼导语，spoken_script 一句话口播导语，tags 2~3 个短词；\n"
                "3. channels: title ≤ 28 字，body ≤ 100 字克制摘要（适合转发朋友圈），spoken_script 一句话稳重导语，tags 2~3 个短词；\n"
                "4. wechat: title ≤ 48 字，digest ≤ 100 字，article_markdown 260~500 字图文导读（不含 `# 标题`）。\n"
                + (
                    (
                        "5. x: 地道中文推文 body ≤ 280 字 + 2~3 条 thread + 1~2 个干净 tags。\n"
                        if resolved_x_lang == "zh"
                        else "5. x: 地道母语级英文推文 body ≤ 280 字符 + 2~3 条英文 thread + 1~2 个干净英文 tags（严禁翻译腔）。\n"
                    )
                    if "x" in target_platforms
                    else ""
                )
                + (
                    (
                        "6. facebook: 中文社区长帖（2~4 段自然分段 + 评论互动结尾 + 2~3 个 tags）。\n"
                        if resolved_x_lang == "zh"
                        else "6. facebook: 地道英文主页社区长帖（150~350 英文词，2~4 自然段落 + 评论互动提问 + 2~3 个英文 tags）。\n"
                    )
                    if "facebook" in target_platforms
                    else ""
                )
                + "严禁 AI 套话，严禁提及任何对标账号名称，仅输出合法 JSON：{\"xiaohongshu\":{...},\"douyin\":{...},\"channels\":{...},\"wechat\":{...}"
                + (",\"x\":{...}" if "x" in target_platforms else "")
                + (",\"facebook\":{...}" if "facebook" in target_platforms else "")
                + "}。"
            )
            usr_prompt = (
                f"素材类型：{'图片（共 ' + str(len(media_paths)) + ' 张）' if mtype == 'image' else '短视频（1 个）'}\n"
                f"目标平台：{', '.join(target_platforms)}\n"
                f"文件名参考：{', '.join(p.name for p in media_paths[:5])}\n"
                f"自定义标题（选填）：{clean_title}\n"
                f"用户一句话背景说明（选填）：{clean_note or '（未填写，请结合项目定位与素材类型自然配文）'}\n"
                f"推荐热词参考：{' '.join(suggested_hashtags)}\n"
            )
            raw_payload = call_deepseek(sys_prompt, usr_prompt, timeout=90)
            if isinstance(raw_payload, dict):
                payload = raw_payload
                ai_rewritten = True
        except Exception:
            payload = None
            ai_rewritten = False

    if payload is None:
        used_fallback = True
        note_text = clean_note or f"围绕「{clean_title}」整理了一组一线实拍记录，把最直观的细节直接分享给你。"
        payload = {
            "xiaohongshu": {
                "title": clean_title[:20],
                "body": (
                    f"💡 {note_text}\n\n"
                    f"📌 这组实拍整理了最核心的 {len(media_paths)} 个现场画面，建议先收藏慢慢看。\n"
                    "👇 你平时遇到这类场景最在意哪个细节？评论区聊聊！"
                ),
                "tags": raw_tag_cores[:3],
            },
            "douyin": {
                "title": clean_title[:28],
                "body": f"{note_text[:68]}",
                "spoken_script": f"{clean_title}，{note_text[:80]}",
                "tags": raw_tag_cores[:3],
            },
            "channels": {
                "title": clean_title[:28],
                "body": f"{note_text[:90]}，分享给同在关注这一方向的朋友。",
                "spoken_script": f"{clean_title}，{note_text[:90]}",
                "tags": raw_tag_cores[:3],
            },
            "wechat": {
                "title": clean_title[:48],
                "digest": note_text[:100],
                "article_markdown": (
                    f"{note_text}\n\n"
                    "## 现场实拍与核心观察\n\n"
                    "这次直接用自有实拍素材记录真实过程，少一点修饰，多一点可直接对照的细节。\n\n"
                    "> 真实记录本身，就是最有说服力的内容。\n\n"
                    "欢迎在留言区聊聊你的真实体验。"
                ),
            },
        }

    bundle_dir = Path(output_dir)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    today_str = dt.date.today().isoformat()

    def _clean_field(raw_text: str) -> tuple[str, list[str]]:
        redacted = redact_benchmark_mentions(str(raw_text or "")).strip()
        cleaned, hits = detect_and_clean_ai_cliches(redacted)
        return cleaned, hits

    all_warnings = scan_compliance(payload)
    ai_flavor_report: dict[str, dict[str, Any]] = {}
    platforms_out: dict[str, dict[str, Any]] = {}
    materialized_files: list[str] = []

    if mtype == "image":
        raw_cover_root = bundle_dir / "cover_raw.png"
        _save_image_as_png_or_copy(media_paths[0], raw_cover_root)
        materialized_files.append(str(raw_cover_root))

        cards_dir = bundle_dir / "xiaohongshu" / "cards"
        cards_dir.mkdir(parents=True, exist_ok=True)
        saved_cards: list[str] = []
        for idx, src_path in enumerate(media_paths[:9], start=1):
            dest_card = cards_dir / f"card_{idx:02d}.png"
            _save_image_as_png_or_copy(src_path, dest_card)
            saved_cards.append(str(dest_card))
            materialized_files.append(str(dest_card))

        # Xiaohongshu post.json
        xhs_raw = payload.get("xiaohongshu") if isinstance(payload.get("xiaohongshu"), dict) else {}
        xhs_title, h_xt = _clean_field(str(xhs_raw.get("title") or clean_title))
        xhs_body, h_xb = _clean_field(str(xhs_raw.get("body") or clean_note or clean_title))
        raw_xtags = xhs_raw.get("tags") if isinstance(xhs_raw.get("tags"), list) else []
        xhs_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_xtags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:3] or raw_tag_cores[:3]
        ai_flavor_report["xiaohongshu"] = {"is_clean": len(h_xt + h_xb) == 0, "cliches_removed": h_xt + h_xb}
        xhs_post_path = bundle_dir / "xiaohongshu" / "post.json"
        xhs_post_path.write_text(
            json.dumps(
                {
                    "platform": "xiaohongshu",
                    "source_type": "user_upload",
                    "upload_media_type": "image",
                    "title": xhs_title or clean_title,
                    "body": xhs_body or clean_title,
                    "tags": xhs_tags,
                    "suggested_trending_hashtags": suggested_hashtags,
                    "cards": saved_cards,
                    "ai_flavor": ai_flavor_report["xiaohongshu"],
                    "compliance_warnings": [w for w in all_warnings if w.get("platform") == "xiaohongshu"],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        platforms_out["xiaohongshu"] = {"title": xhs_title or clean_title, "post_json": str(xhs_post_path)}

        # WeChat cover.png + article.md + article.html + meta.json
        wx_dir = bundle_dir / "wechat"
        wx_dir.mkdir(parents=True, exist_ok=True)
        wx_cover = wx_dir / "cover.png"
        _save_image_as_png_or_copy(Path(saved_cards[0]), wx_cover)
        materialized_files.append(str(wx_cover))

        wx_raw = payload.get("wechat") if isinstance(payload.get("wechat"), dict) else {}
        wx_title, h_wt = _clean_field(str(wx_raw.get("title") or clean_title))
        wx_digest, h_wd = _clean_field(str(wx_raw.get("digest") or clean_note[:100] or clean_title))
        wx_md, h_wm = _clean_field(str(wx_raw.get("article_markdown") or clean_note or clean_title))
        ai_flavor_report["wechat"] = {"is_clean": len(h_wt + h_wd + h_wm) == 0, "cliches_removed": h_wt + h_wd + h_wm}
        wx_html = markdown_to_wechat_html(
            wx_md or clean_title,
            title=wx_title or clean_title,
            brand_name=brand_name,
            strip_h1=True,
        )
        (wx_dir / "article.md").write_text(wx_md or clean_title, encoding="utf-8")
        (wx_dir / "article.html").write_text(wx_html, encoding="utf-8")
        (wx_dir / "meta.json").write_text(
            json.dumps(
                {
                    "title": wx_title or clean_title,
                    "digest": wx_digest or clean_title,
                    "source_type": "user_upload",
                    "upload_media_type": "image",
                    "date": today_str,
                    "ai_flavor": ai_flavor_report["wechat"],
                    "compliance_warnings": [w for w in all_warnings if w.get("platform") == "wechat"],
                    "suggested_trending_hashtags": suggested_hashtags,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        platforms_out["wechat"] = {
            "title": wx_title or clean_title,
            "meta_json": str(wx_dir / "meta.json"),
            "article_md": str(wx_dir / "article.md"),
            "article_html": str(wx_dir / "article.html"),
            "cover_png": str(wx_cover),
        }
    else:
        import shutil

        video_dir = bundle_dir / "video"
        video_dir.mkdir(parents=True, exist_ok=True)
        base_mp4 = video_dir / "short_video.mp4"
        shutil.copyfile(media_paths[0], base_mp4)
        materialized_files.append(str(base_mp4))

        if not dry_run and "channels" in target_platforms:
            chan_mp4 = video_dir / "short_video_channels.mp4"
            if _try_create_channels_video_variant(base_mp4, chan_mp4):
                materialized_files.append(str(chan_mp4))

        for plat in ("douyin", "channels"):
            p_raw = payload.get(plat) if isinstance(payload.get(plat), dict) else {}
            p_title, h_pt = _clean_field(str(p_raw.get("title") or clean_title))
            p_body, h_pb = _clean_field(str(p_raw.get("body") or clean_note or clean_title))
            p_spoken, h_ps = _clean_field(str(p_raw.get("spoken_script") or p_body or clean_title))
            raw_ptags = p_raw.get("tags") if isinstance(p_raw.get("tags"), list) else []
            p_tags = [
                redact_benchmark_mentions(str(t)).lstrip("#").strip()
                for t in raw_ptags
                if redact_benchmark_mentions(str(t)).lstrip("#").strip()
            ][:3] or raw_tag_cores[:3]
            ai_flavor_report[plat] = {"is_clean": len(h_pt + h_pb + h_ps) == 0, "cliches_removed": h_pt + h_pb + h_ps}
            p_dir = bundle_dir / plat
            p_dir.mkdir(parents=True, exist_ok=True)
            post_path = p_dir / "post.json"
            post_path.write_text(
                json.dumps(
                    {
                        "platform": plat,
                        "source_type": "user_upload",
                        "upload_media_type": "video",
                        "title": p_title or clean_title,
                        "body": p_body or clean_title,
                        "spoken_script": p_spoken or p_body or clean_title,
                        "tags": p_tags,
                        "suggested_trending_hashtags": suggested_hashtags,
                        "ai_flavor": ai_flavor_report[plat],
                        "compliance_warnings": [w for w in all_warnings if w.get("platform") == plat],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            platforms_out[plat] = {"title": p_title or clean_title, "post_json": str(post_path)}

    for eplat in ("zhihu", "bilibili", "toutiao"):
        if eplat not in target_platforms:
            continue
        e_dir = bundle_dir / eplat
        e_dir.mkdir(parents=True, exist_ok=True)
        e_cover_str = ""
        if mtype == "image" and media_paths and eplat in ("zhihu", "toutiao"):
            e_cover = e_dir / "cover.png"
            _save_image_as_png_or_copy(media_paths[0], e_cover)
            materialized_files.append(str(e_cover))
            e_cover_str = str(e_cover)
        e_fb = _build_fallback_extra_domestic_post(
            eplat,
            clean_title,
            clean_note or clean_title,
            suggested_hashtags=suggested_hashtags,
            source_type="user_upload",
            cover_png=e_cover_str,
        )
        e_raw = payload.get(eplat) if isinstance(payload.get(eplat), dict) else {}
        e_title, h_et = _clean_field(str(e_raw.get("title") or e_fb["title"]))
        e_body, h_eb = _clean_field(str(e_raw.get("body") or e_fb["body"]))
        e_spoken, h_es = _clean_field(str(e_raw.get("spoken_script") or e_fb.get("spoken_script") or ""))
        raw_etags = e_raw.get("tags") if isinstance(e_raw.get("tags"), list) else e_fb["tags"]
        e_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_etags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:4] or list(e_fb["tags"])
        e_hits = h_et + h_eb + h_es
        ai_flavor_report[eplat] = {"is_clean": len(e_hits) == 0, "cliches_removed": e_hits}
        e_post_obj: dict[str, Any] = {
            "platform": eplat,
            "source_type": "user_upload",
            "upload_media_type": mtype,
            "title": e_title or e_fb["title"],
            "body": e_body or e_fb["body"],
            "tags": e_tags,
            "suggested_trending_hashtags": suggested_hashtags,
            "ai_flavor": ai_flavor_report[eplat],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == eplat],
        }
        if e_cover_str:
            e_post_obj["cover_png"] = e_cover_str
        if eplat == "bilibili":
            e_post_obj["spoken_script"] = e_spoken or e_fb.get("spoken_script") or e_post_obj["body"]
        e_post_path = e_dir / "post.json"
        e_post_path.write_text(json.dumps(e_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out[eplat] = {
            "title": e_post_obj["title"],
            "post_json": str(e_post_path),
            **({"cover_png": e_cover_str} if e_cover_str else {}),
        }

    if "x" in target_platforms:
        x_fb = _build_fallback_x_post(
            clean_title,
            clean_note or clean_title,
            x_lang=resolved_x_lang,
            suggested_hashtags=suggested_hashtags,
            source_type="user_upload",
        )
        x_raw = payload.get("x") if isinstance(payload.get("x"), dict) else {}
        x_title, h_xt = _clean_field(str(x_raw.get("title") or x_fb["title"]))
        x_body, h_xb = _clean_field(str(x_raw.get("body") or x_fb["body"]))
        raw_thread = x_raw.get("thread") if isinstance(x_raw.get("thread"), list) else x_fb["thread"]
        x_thread: list[str] = []
        thread_hits: list[str] = []
        for item in raw_thread:
            c_item, h_item = _clean_field(str(item or ""))
            thread_hits.extend(h_item)
            if c_item:
                x_thread.append(c_item)
        if not x_thread:
            x_thread = list(x_fb["thread"])
        raw_xtags = x_raw.get("tags") if isinstance(x_raw.get("tags"), list) else x_fb["tags"]
        x_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_xtags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:2] or list(x_fb["tags"])
        x_suggested = [f"#{t}" for t in x_tags] if resolved_x_lang == "en" else list(suggested_hashtags)
        x_hits = h_xt + h_xb + thread_hits
        ai_flavor_report["x"] = {"is_clean": len(x_hits) == 0, "cliches_removed": x_hits}

        x_dir = bundle_dir / "x"
        x_dir.mkdir(parents=True, exist_ok=True)
        x_cover_path_str = ""
        if mtype == "image" and media_paths:
            x_cover = x_dir / "cover.png"
            _save_image_as_png_or_copy(media_paths[0], x_cover)
            materialized_files.append(str(x_cover))
            x_cover_path_str = str(x_cover)
            if resolved_x_lang == "en":
                x_cover_en = x_dir / "cover_en.png"
                _save_image_as_png_or_copy(media_paths[0], x_cover_en)
                materialized_files.append(str(x_cover_en))
                x_cover_path_str = str(x_cover_en)

        x_post_path = x_dir / "post.json"
        x_post_obj = {
            "platform": "x",
            "lang": resolved_x_lang,
            "source_type": "user_upload",
            "upload_media_type": mtype,
            **(
                {"video_en_mode": resolved_video_en_mode}
                if mtype == "video" and resolved_x_lang == "en"
                else {}
            ),
            "title": x_title or x_fb["title"],
            "body": x_body or x_fb["body"],
            "thread": x_thread[:3],
            "tags": x_tags,
            "suggested_trending_hashtags": x_suggested,
            "ai_flavor": ai_flavor_report["x"],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == "x"],
        }
        x_post_path.write_text(json.dumps(x_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out["x"] = {
            "title": x_post_obj["title"],
            "lang": resolved_x_lang,
            "post_json": str(x_post_path),
            **({"cover_png": x_cover_path_str} if x_cover_path_str else {}),
        }

    if "facebook" in target_platforms:
        fb_fb = _build_fallback_facebook_post(
            clean_title,
            clean_note or clean_title,
            x_lang=resolved_x_lang,
            suggested_hashtags=suggested_hashtags,
            source_type="user_upload",
        )
        fb_raw = payload.get("facebook") if isinstance(payload.get("facebook"), dict) else {}
        fb_title, h_ft = _clean_field(str(fb_raw.get("title") or fb_fb["title"]))
        fb_body, h_fb = _clean_field(str(fb_raw.get("body") or fb_fb["body"]))
        raw_ftags = fb_raw.get("tags") if isinstance(fb_raw.get("tags"), list) else fb_fb["tags"]
        fb_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_ftags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:3] or list(fb_fb["tags"])
        fb_suggested = [f"#{t}" for t in fb_tags] if resolved_x_lang == "en" else list(suggested_hashtags)
        fb_hits = h_ft + h_fb
        ai_flavor_report["facebook"] = {"is_clean": len(fb_hits) == 0, "cliches_removed": fb_hits}

        fb_dir = bundle_dir / "facebook"
        fb_dir.mkdir(parents=True, exist_ok=True)
        fb_cover_path_str = ""
        if mtype == "image" and media_paths:
            fb_cover = fb_dir / "cover.png"
            _save_image_as_png_or_copy(media_paths[0], fb_cover)
            materialized_files.append(str(fb_cover))
            fb_cover_path_str = str(fb_cover)
            if resolved_x_lang == "en":
                fb_cover_en = fb_dir / "cover_en.png"
                _save_image_as_png_or_copy(media_paths[0], fb_cover_en)
                materialized_files.append(str(fb_cover_en))
                fb_cover_path_str = str(fb_cover_en)

        fb_post_path = fb_dir / "post.json"
        fb_post_obj = {
            "platform": "facebook",
            "lang": resolved_x_lang,
            "source_type": "user_upload",
            "upload_media_type": mtype,
            **(
                {"video_en_mode": resolved_video_en_mode}
                if mtype == "video" and resolved_x_lang == "en"
                else {}
            ),
            "title": fb_title or fb_fb["title"],
            "body": fb_body or fb_fb["body"],
            "tags": fb_tags,
            "suggested_trending_hashtags": fb_suggested,
            "ai_flavor": ai_flavor_report["facebook"],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == "facebook"],
        }
        fb_post_path.write_text(json.dumps(fb_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out["facebook"] = {
            "title": fb_post_obj["title"],
            "lang": resolved_x_lang,
            "post_json": str(fb_post_path),
            **({"cover_png": fb_cover_path_str} if fb_cover_path_str else {}),
        }

    for gplat in ("linkedin", "threads", "instagram", "tiktok"):
        if gplat not in target_platforms:
            continue
        g_fb = _build_fallback_overseas_post(
            gplat,
            clean_title,
            clean_note or clean_title,
            x_lang=resolved_x_lang,
            suggested_hashtags=suggested_hashtags,
            source_type="user_upload",
        )
        g_raw = payload.get(gplat) if isinstance(payload.get(gplat), dict) else {}
        g_title, h_gt = _clean_field(str(g_raw.get("title") or g_fb["title"]))
        g_body, h_gb = _clean_field(str(g_raw.get("body") or g_fb["body"]))
        max_tags = 8 if gplat == "instagram" else (5 if gplat in ("linkedin", "tiktok") else 2)
        raw_gtags = g_raw.get("tags") if isinstance(g_raw.get("tags"), list) else g_fb["tags"]
        g_tags = [
            redact_benchmark_mentions(str(t)).lstrip("#").strip()
            for t in raw_gtags
            if redact_benchmark_mentions(str(t)).lstrip("#").strip()
        ][:max_tags] or list(g_fb["tags"])
        g_suggested = [f"#{t}" for t in g_tags] if resolved_x_lang == "en" else list(suggested_hashtags)
        g_hits = h_gt + h_gb
        ai_flavor_report[gplat] = {"is_clean": len(g_hits) == 0, "cliches_removed": g_hits}

        g_dir = bundle_dir / gplat
        g_dir.mkdir(parents=True, exist_ok=True)
        g_cover_str = ""
        if mtype == "image" and media_paths:
            g_cover = g_dir / "cover.png"
            _save_image_as_png_or_copy(media_paths[0], g_cover)
            materialized_files.append(str(g_cover))
            g_cover_str = str(g_cover)
            if resolved_x_lang == "en":
                g_cover_en = g_dir / "cover_en.png"
                _save_image_as_png_or_copy(media_paths[0], g_cover_en)
                materialized_files.append(str(g_cover_en))
                g_cover_str = str(g_cover_en)

        g_post_path = g_dir / "post.json"
        g_post_obj = {
            "platform": gplat,
            "lang": resolved_x_lang,
            "source_type": "user_upload",
            "upload_media_type": mtype,
            **(
                {"video_en_mode": resolved_video_en_mode}
                if mtype == "video" and resolved_x_lang == "en"
                else {}
            ),
            "title": g_title or g_fb["title"],
            "body": g_body or g_fb["body"],
            "tags": g_tags,
            "suggested_trending_hashtags": g_suggested,
            "ai_flavor": ai_flavor_report[gplat],
            "compliance_warnings": [w for w in all_warnings if w.get("platform") == gplat],
        }
        g_post_path.write_text(json.dumps(g_post_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        platforms_out[gplat] = {
            "title": g_post_obj["title"],
            "lang": resolved_x_lang,
            "post_json": str(g_post_path),
            **({"cover_png": g_cover_str} if g_cover_str else {}),
        }

    (bundle_dir / "meta.json").write_text(
        json.dumps(
            {
                "source_type": "user_upload",
                "upload_media_type": mtype,
                "title": clean_title,
                "date": today_str,
                "target_platforms": target_platforms,
                "x_lang": resolved_x_lang,
                "video_en_mode": resolved_video_en_mode,
                "suggested_trending_hashtags": suggested_hashtags,
                "uploaded_files": [p.name for p in media_paths],
                "materialized_files": materialized_files,
                "ai_rewritten": ai_rewritten,
                "used_fallback": used_fallback,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    return {
        "ok": True,
        "draft_only": DRAFT_ONLY,
        "source_type": "user_upload",
        "media_type": mtype,
        "x_lang": resolved_x_lang,
        "video_en_mode": resolved_video_en_mode,
        "bundle_dir": str(bundle_dir),
        "title": clean_title,
        "suggested_trending_hashtags": suggested_hashtags,
        "ai_rewritten": ai_rewritten,
        "used_fallback": used_fallback,
        "uploaded_files": [p.name for p in media_paths],
        "platforms": platforms_out,
    }


def build_original_interview_prompts(
    messages: list[dict[str, str]],
    *,
    project_brief: dict[str, Any] | None = None,
    target_platforms: list[str] | None = None,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for WeChat-style AI editor interview before 4-platform original generation."""
    brief = project_brief if isinstance(project_brief, dict) else {}
    positioning = str(brief.get("positioning") or brief.get("brand_positioning") or "独立科技与效率实践者").strip()
    audience = str(brief.get("target_audience") or "关注 AI、效率工具与真实落地的职场人与创作者").strip()
    persona = str(brief.get("persona") or "说人话、重实测、亲切克制的一线实践者").strip()
    plats = [p for p in (target_platforms or ["xiaohongshu", "douyin", "channels", "wechat"]) if p]

    system_prompt = (
        "你是当前自媒体项目的「微信风 AI 主编」，正通过微信聊天方式帮创作者把零散想法梳理成 4 平台差异化原创内容。\n"
        f"- 项目定位：{positioning}\n"
        f"- 目标受众：{audience}\n"
        f"- 账号人设：{persona}\n"
        f"- 目标平台：{', '.join(plats)}（公众号重深度逻辑、小红书重干货清单与视觉、抖音/视频号重前 3 秒钩子与口播）\n\n"
        "聊天规范（必须严格遵守）：\n"
        "1. 每轮回复像微信聊天一样亲切简短（控制在 150 字以内），每次只追问 1~2 个最关键的问题，绝不长篇大论。\n"
        "2. 主动和用户确认配图/短视频方案：默认推荐「优先自动生成配图与短视频」，同时说明用户也可自行提供素材。\n"
        "3. 严禁出现任何对标账号名称或第三方媒体署名。\n"
        "4. 仅输出合法 JSON 对象，字段必须包含：\n"
        '   {"reply": "微信风回复", "ready_to_generate": false, "media_plan": "优先自动生成配图与短视频", '
        '"summary_title": "提炼后的标题", "summary_outline": "一句话或要点大纲"}\n'
    )

    lines: list[str] = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user").strip().lower()
        content = redact_benchmark_mentions(str(item.get("content") or "")).strip()
        if not content:
            continue
        prefix = "用户" if role == "user" else "AI主编"
        lines.append(f"{prefix}：{content}")
    user_prompt = "以下是目前的微信讨论记录，请给出下一轮简短回复 JSON：\n" + "\n".join(lines)
    return system_prompt, user_prompt


def synthesize_conversation_to_original_input(messages: list[dict[str, str]]) -> str:
    """Synthesize multi-turn chat messages into clean structured text with zero benchmark-account leaks."""
    user_points: list[str] = []
    ai_notes: list[str] = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user").strip().lower()
        text = redact_benchmark_mentions(str(item.get("content") or "")).strip()
        if not text:
            continue
        if role == "user":
            user_points.append(text)
        else:
            ai_notes.append(text)

    sections: list[str] = []
    if user_points:
        sections.append("【创作者核心观点与素材】\n" + "\n".join(f"- {pt}" for pt in user_points))
    if ai_notes:
        sections.append("【讨论梳理结论】\n" + ai_notes[-1])
    combined = "\n\n".join(sections).strip()
    return redact_benchmark_mentions(combined)


def _fallback_interview_turn(messages: list[dict[str, str]]) -> dict[str, Any]:
    """Deterministic 3-turn progressive WeChat-style interview fallback (zero network)."""
    user_msgs = [
        redact_benchmark_mentions(str(m.get("content") or "")).strip()
        for m in (messages or [])
        if isinstance(m, dict) and str(m.get("role") or "user").strip().lower() == "user" and str(m.get("content") or "").strip()
    ]
    turn_idx = len(user_msgs)
    first_idea = user_msgs[0][:36] if user_msgs else "原创主题分享"
    media_plan = "优先自动生成配图与短视频（也可由你补充自有素材）"

    if turn_idx <= 1:
        return {
            "reply": f"收到！关于「{first_idea}」这个方向很有看头 👍 为了写得更像你自己的真实体验，能补充 1 个具体例子或你最想吐槽的痛点吗？",
            "ready_to_generate": False,
            "media_plan": media_plan,
            "summary_title": first_idea,
            "summary_outline": first_idea,
        }
    if turn_idx == 2:
        return {
            "reply": "这个案例很扎实！接下来确认两件小事：1）你更偏「犀利观点」还是「干货教程」？2）配图和短视频默认帮你【优先自动生成】，有想自己提供的图直接告诉我即可~",
            "ready_to_generate": False,
            "media_plan": media_plan,
            "summary_title": first_idea,
            "summary_outline": "；".join(user_msgs[:2]),
        }
    outline = "；".join(user_msgs)
    return {
        "reply": f"思路已经非常清楚啦 ✅ 我已按「{first_idea}」整理好核心论据，配图/视频将按「优先自动生成」准备。点下方绿色按钮就能一键生成 4 平台差异化原创草稿！",
        "ready_to_generate": True,
        "media_plan": media_plan,
        "summary_title": first_idea,
        "summary_outline": outline[:260],
    }


def run_original_interview_turn(
    messages: list[dict[str, str]],
    *,
    project_brief: dict[str, Any] | None = None,
    target_platforms: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run one WeChat-style AI editor interview turn (uses DeepSeek when live key is present, else clean 3-turn fallback)."""
    fallback = _fallback_interview_turn(messages)
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    gw_token = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
    has_live_key = (
        (bool(api_key) and not api_key.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
        or (bool(gw_token) and not gw_token.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
    )

    result = fallback
    if not dry_run and has_live_key:
        try:
            sys_p, usr_p = build_original_interview_prompts(
                messages,
                project_brief=project_brief,
                target_platforms=target_platforms,
            )
            raw = call_deepseek(sys_p, usr_p)
            if isinstance(raw, dict) and str(raw.get("reply") or "").strip():
                result = {
                    "reply": redact_benchmark_mentions(str(raw.get("reply") or "")).strip(),
                    "ready_to_generate": bool(raw.get("ready_to_generate", False)),
                    "media_plan": redact_benchmark_mentions(
                        str(raw.get("media_plan") or fallback["media_plan"])
                    ).strip(),
                    "summary_title": redact_benchmark_mentions(
                        str(raw.get("summary_title") or fallback["summary_title"])
                    ).strip(),
                    "summary_outline": redact_benchmark_mentions(
                        str(raw.get("summary_outline") or fallback["summary_outline"])
                    ).strip(),
                }
        except Exception:
            result = fallback

    return {
        "ok": True,
        "draft_only": DRAFT_ONLY,
        **result,
    }


def distill_user_strategy_profile(
    chat_sessions: list[dict[str, Any]],
    *,
    existing_profile: dict[str, Any] | None = None,
    project_brief: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Distill persistent user operation strategy profile from historical chat sessions (zero benchmark leaks)."""
    brief = project_brief if isinstance(project_brief, dict) else {}
    existing_prefs = (
        existing_profile.get("preferences")
        if isinstance(existing_profile, dict) and isinstance(existing_profile.get("preferences"), dict)
        else {}
    )

    user_utterances: list[str] = []
    for sess in chat_sessions or []:
        if not isinstance(sess, dict):
            continue
        for msg in sess.get("messages") or []:
            if not isinstance(msg, dict):
                continue
            if str(msg.get("role") or "").strip().lower() == "user":
                cleaned = redact_benchmark_mentions(str(msg.get("content") or "")).strip()
                if cleaned:
                    user_utterances.append(cleaned)

    combined_user = "\n".join(user_utterances)
    extracted_tags = [
        t.lstrip("#")
        for t in extract_short_hashtags_from_text(combined_user[:400], combined_user[400:], limit=6)
    ]
    prev_topics = [
        redact_benchmark_mentions(str(x)).strip()
        for x in (existing_prefs.get("core_topics") or [])
        if str(x).strip()
    ]
    core_topics: list[str] = []
    for item in extracted_tags + prev_topics:
        if item and item not in core_topics:
            core_topics.append(item)
        if len(core_topics) >= 6:
            break
    if not core_topics and user_utterances:
        core_topics = [user_utterances[0][:16]]

    tone_style = str(
        existing_prefs.get("tone_style")
        or brief.get("persona")
        or ("干货实测、步骤清晰、拒绝空话" if "教程" in combined_user or "实测" in combined_user else "观点鲜明、说人话、重真实体验")
    ).strip()
    audience_focus = str(
        existing_prefs.get("audience_focus")
        or brief.get("target_audience")
        or "关注效率提升、真实落地与避坑经验的创作者与职场人"
    ).strip()
    media_preference = str(
        existing_prefs.get("media_preference") or "优先自动生成配图与短视频（支持用户随时补充自有素材）"
    ).strip()
    taboos = [
        redact_benchmark_mentions(str(t)).strip()
        for t in (existing_prefs.get("taboos") or ["拒绝 AI 套话与空洞宏大叙事", "严禁提及任何对标账号或第三方媒体名"])
        if str(t).strip()
    ]

    fallback_prefs: dict[str, Any] = {
        "core_topics": core_topics,
        "tone_style": redact_benchmark_mentions(tone_style),
        "audience_focus": redact_benchmark_mentions(audience_focus),
        "media_preference": redact_benchmark_mentions(media_preference),
        "taboos": taboos,
    }
    topics_str = "、".join(fallback_prefs["core_topics"]) if fallback_prefs["core_topics"] else "待继续聊天沉淀"
    fallback_md = (
        f"- **核心选题方向**：{topics_str}\n"
        f"- **表达口吻**：{fallback_prefs['tone_style']}\n"
        f"- **受众痛点**：{fallback_prefs['audience_focus']}\n"
        f"- **视觉与素材偏好**：{fallback_prefs['media_preference']}\n"
        f"- **内容禁区**：{'；'.join(fallback_prefs['taboos'])}"
    )

    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    gw_token = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
    has_live_key = (
        (bool(api_key) and not api_key.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
        or (bool(gw_token) and not gw_token.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
    )
    if not dry_run and has_live_key and user_utterances:
        try:
            sys_p = (
                "你是私人 AI 运营主编。请根据创作者的历史微信讨论记录，提炼其长期运营思路档案。"
                "严禁出现任何对标账号或第三方媒体名称。仅返回合法 JSON："
                '{"preferences": {"core_topics": [...], "tone_style": "...", "audience_focus": "...", '
                '"media_preference": "...", "taboos": [...]}, "summary_markdown": "..."}'
            )
            usr_p = f"历史讨论记录（共 {len(user_utterances)} 条用户发言）：\n" + "\n".join(
                f"- {u[:220]}" for u in user_utterances[-20:]
            )
            raw = call_deepseek(sys_p, usr_p)
            if isinstance(raw, dict) and isinstance(raw.get("preferences"), dict):
                p = raw["preferences"]
                clean_prefs = {
                    "core_topics": [
                        redact_benchmark_mentions(str(x)).strip()
                        for x in (p.get("core_topics") or fallback_prefs["core_topics"])
                        if redact_benchmark_mentions(str(x)).strip()
                    ][:6],
                    "tone_style": redact_benchmark_mentions(str(p.get("tone_style") or fallback_prefs["tone_style"])).strip(),
                    "audience_focus": redact_benchmark_mentions(str(p.get("audience_focus") or fallback_prefs["audience_focus"])).strip(),
                    "media_preference": redact_benchmark_mentions(str(p.get("media_preference") or fallback_prefs["media_preference"])).strip(),
                    "taboos": [
                        redact_benchmark_mentions(str(x)).strip()
                        for x in (p.get("taboos") or fallback_prefs["taboos"])
                        if redact_benchmark_mentions(str(x)).strip()
                    ][:5],
                }
                clean_md = redact_benchmark_mentions(str(raw.get("summary_markdown") or fallback_md)).strip()
                return {"preferences": clean_prefs, "summary_markdown": clean_md}
        except Exception:
            pass

    return {
        "preferences": fallback_prefs,
        "summary_markdown": redact_benchmark_mentions(fallback_md),
    }


def propose_autonomous_daily_original(
    strategy_profile: dict[str, Any],
    *,
    project_brief: dict[str, Any] | None = None,
    recent_titles: list[str] | None = None,
    today_str: str = "",
    dry_run: bool = False,
) -> dict[str, str]:
    """Propose one autonomous daily original topic aligned with user's strategy profile, avoiding recent_titles."""
    prefs = (
        strategy_profile.get("preferences")
        if isinstance(strategy_profile, dict) and isinstance(strategy_profile.get("preferences"), dict)
        else {}
    )
    summary_md = redact_benchmark_mentions(str(strategy_profile.get("summary_markdown") or "")).strip()
    core_topics = [
        redact_benchmark_mentions(str(x)).strip()
        for x in (prefs.get("core_topics") or [])
        if redact_benchmark_mentions(str(x)).strip()
    ]
    tone_style = redact_benchmark_mentions(str(prefs.get("tone_style") or "观点鲜明、重实测")).strip()
    audience_focus = redact_benchmark_mentions(str(prefs.get("audience_focus") or "关注真实落地的创作者与职场人")).strip()
    recent_clean = [str(t or "").strip() for t in (recent_titles or []) if str(t or "").strip()]
    recent_lower = {t.lower() for t in recent_clean}
    day_label = today_str or dt.date.today().isoformat()

    # Deterministic fallback candidates rotated against recent_titles to avoid duplicate topics
    base_topic = core_topics[0] if core_topics else "日常效率工作流"
    second_topic = core_topics[1] if len(core_topics) > 1 else "本地自动化实践"
    candidates = [
        f"围绕「{base_topic}」拆解 3 个最容易踩坑的实战细节（{day_label}）",
        f"为什么大多数人用不好「{second_topic}」？一份可直接抄作业的清单",
        f"从真实复盘出发：把「{base_topic}」落到每天 10 分钟的具体做法",
    ]
    chosen_title = next(
        (c for c in candidates if c.lower() not in recent_lower and not any(c[:10].lower() in r.lower() for r in recent_clean)),
        candidates[0],
    )
    fallback_proposal = {
        "topic_title": redact_benchmark_mentions(chosen_title),
        "user_input": redact_benchmark_mentions(
            f"今日自主选题：{chosen_title}\n"
            f"核心方向：{', '.join(core_topics) if core_topics else base_topic}\n"
            f"目标受众：{audience_focus}\n"
            f"表达口吻：{tone_style}\n"
            f"运营思路摘要：{summary_md[:240]}"
        ),
        "style": "tutorial" if "教程" in tone_style else "sharp_opinion",
    }

    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    gw_token = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
    has_live_key = (
        (bool(api_key) and not api_key.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
        or (bool(gw_token) and not gw_token.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_")))
    )
    if not dry_run and has_live_key:
        try:
            sys_p = (
                "你是私人 AI 运营主编。今天创作者暂无新任务且对标无新稿，请根据创作者的运营思路档案自主构思 1 个高质量原创选题，"
                "必须避开历史已写标题，严禁提及任何对标账号名称。仅返回 JSON："
                '{"topic_title": "...", "user_input": "...", "style": "sharp_opinion"}'
            )
            usr_p = (
                f"日期：{day_label}\n"
                f"运营思路档案：\n{summary_md}\n"
                f"近期已写标题（必须避开撞题）：{', '.join(recent_clean[:12]) or '无'}\n"
            )
            raw = call_deepseek(sys_p, usr_p)
            if isinstance(raw, dict) and str(raw.get("topic_title") or "").strip():
                style_val = str(raw.get("style") or "sharp_opinion").strip().lower()
                if style_val not in ORIGINAL_STYLE_PRESETS:
                    style_val = "sharp_opinion"
                return {
                    "topic_title": redact_benchmark_mentions(str(raw["topic_title"])).strip(),
                    "user_input": redact_benchmark_mentions(
                        str(raw.get("user_input") or fallback_proposal["user_input"])
                    ).strip(),
                    "style": style_val,
                }
        except Exception:
            pass

    return fallback_proposal
