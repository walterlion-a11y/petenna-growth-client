#!/usr/bin/env python3
"""9:16 vertical short-video (.mp4) synthesis engine for Douyin & WeChat Channels.

Pure Python 3 stdlib + lazy-imported `edge_tts` / `image_generator` + system `ffmpeg`.
Supports multi-scene background transitions (xfade + zoompan) and kinetic ASS subtitles.
STRICT SAFETY INVARIANT:
- DRAFT_ONLY = True: generates local video/short_video.mp4 only; NEVER auto-publishes.
"""

from __future__ import annotations

import argparse
import array
import asyncio
import base64
import html as html_lib
import ipaddress
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from generate_daily_drafts import call_deepseek, resolve_llm_credentials  # noqa: E402

DRAFT_ONLY = True
DEFAULT_VOICE = "zh-CN-YunxiNeural"
COHOST_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_EN_VOICE = "en-US-AndrewMultilingualNeural"
COHOST_EN_VOICE = "en-US-AriaNeural"
VALID_VIDEO_EN_MODES = ("dub_and_sub", "sub_only", "keep_original")
_MINIMAL_MP4_HEADER_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41"
DEFAULT_VOICE_RATE = "+12%"
DEFAULT_SCENE_COUNT = 12
BGM_MIX_VOLUME = 0.13
DEFAULT_VLM_MODEL = "qwen3-vl-plus"
VLM_MIN_PASS_SCORE = 6
DEFAULT_BAILIAN_TTS_MODEL = "cosyvoice-v2"
DEFAULT_BAILIAN_TTS_VOICE = "longshu_v2"
VIDEO_MODES = ("story_broll", "opening_i2v", "steady_12", "full_happywan")
DEFAULT_VIDEO_MODE = "opening_i2v"
TITLE_CARD_STYLES = ("auto", "apple_glass", "frameless_cinema", "magazine_highlight", "editorial_cinema")
DEFAULT_TITLE_CARD_STYLE = "auto"
PLATFORM_DEFAULT_TITLE_STYLES: dict[str, str] = {
    "channels": "apple_glass",
    "wechat": "apple_glass",
    "douyin": "frameless_cinema",
    "tiktok": "frameless_cinema",
    "x": "frameless_cinema",
    "facebook": "frameless_cinema",
    "xiaohongshu": "magazine_highlight",
    "bilibili": "magazine_highlight",
    "instagram": "magazine_highlight",
    "threads": "magazine_highlight",
    "linkedin": "editorial_cinema",
    "zhihu": "editorial_cinema",
    "toutiao": "editorial_cinema",
}
DEFAULT_SEEDANCE_API_URL = "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks"
VIDEO_WIDTH = 1080
VIDEO_HEIGHT = 1920
VIDEO_FPS = 30
OPENING_TITLE_DURATION_S = 2.8
MAX_REFERENCE_IMAGE_BYTES = 6 * 1024 * 1024
SCENE_MOTIONS = ("zoom_in", "zoom_out", "pan_right", "pan_left")
SCENE_TRANSITIONS = ("fade", "slideleft", "smoothup", "wipeleft", "smoothright", "fadeblack")
_KEYPOINT_TRIGGER_WORDS = (
    "第一",
    "第二",
    "第三",
    "核心",
    "原因",
    "成本",
    "对比",
    "问题来了",
    "关键",
    "真相",
    "结论",
)
_DIALOGUE_COHOST_TRIGGERS = ("？", "?", "为什么", "但是", "但", "等等", "问题来了", "真的吗", "凭什么")
SUBTITLE_FORCE_STYLE = (
    "FontName=Microsoft YaHei,FontSize=20,"
    "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,MarginV=120"
)
ASS_HIGHLIGHT_OPEN = r"{\c&H0048D1FF&\fs68\b1}"
ASS_HIGHLIGHT_CLOSE = r"{\r}"
ASS_POP_IN_TAG = r"{\an2\fscx116\fscy116\t(0,120,\fscx100\fscy100)}"

_KEYWORD_PATTERN = re.compile(
    r"(?:"
    r"「[^」]{1,14}」|“[^”]{1,14}”|『[^』]{1,14}』|"
    r"\d+(?:\.\d+)?\s*(?:%|％|月底|月|日|天|年|倍|亿|万|千|步|秒|分钟|小时|元|美元|款|个|大)|"
    r"[A-Za-z][A-Za-z0-9.+-]{1,15}|"
    r"阿里|千问|苹果|百度|腾讯|字节|华为|微软|谷歌|免费|合规|成本|隐私|预算|开源|爆款|重磅|颠覆|实测|效率|核心|关键|真相|痛点|变现"
    r")"
)

_SCENE_CAMERA_FRAMINGS = (
    "电影感近景特写镜头，突出人物神情与关键实景道具细节",
    "写实中景纪实镜头，展现真实办公或生活场景中的人物与环境互动",
    "极具张力的侧面或俯拍构图，聚焦具体设备操作与现场氛围对比",
    "电影感广角远景收尾镜头，展现开阔真实城市或现代空间的光影层次",
)

_SCENE_STYLE_SUFFIX_CN = (
    "9:16竖屏电影摄影、冷暖光影、浅景深、画面干净无任何文字和水印（NO text, NO watermark）"
)


def split_script_to_caption_lines(spoken_script: str, max_chars: int = 16) -> list[str]:
    """Split Chinese/mixed spoken script into short 9:16 vertical caption lines (each <= max_chars)."""
    limit = max(int(max_chars), 4)
    text = (spoken_script or "").strip()
    if not text:
        return []
    raw_segments = re.split(r"[。！？!?；;，,、\r\n]+", text)
    lines: list[str] = []
    for seg in raw_segments:
        cleaned = re.sub(r"\s+", " ", seg).strip()
        if not cleaned:
            continue
        while len(cleaned) > limit:
            cut = limit
            space_idx = cleaned.rfind(" ", limit // 2, limit + 1)
            if space_idx > 0:
                cut = space_idx
            piece = cleaned[:cut].strip()
            if piece:
                lines.append(piece)
            cleaned = cleaned[cut:].strip()
        if cleaned:
            lines.append(cleaned)
    return lines


def _format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    minutes = rem // 60_000
    rem %= 60_000
    secs = rem // 1000
    millis = rem % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _format_ass_timestamp(seconds: float) -> str:
    cs_total = max(0, int(round(seconds * 100)))
    hours = cs_total // 360_000
    rem = cs_total % 360_000
    minutes = rem // 6_000
    rem %= 6_000
    secs = rem // 100
    cs = rem % 100
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _char_speech_weight(text: str) -> float:
    """Estimate speech duration weight: Chinese chars = 1.0, ASCII letters/digits = 0.5."""
    weight = 0.0
    for ch in text or "":
        if ch.isspace():
            continue
        if "\u4e00" <= ch <= "\u9fff":
            weight += 1.0
        elif ch.isascii() and ch.isalnum():
            weight += 0.5
        else:
            weight += 0.35
    return max(weight, 1.0)


def _distribute_line_timings(lines: list[str], total_duration_s: float) -> list[tuple[float, float, str]]:
    clean_lines = [line.strip() for line in (lines or []) if line and line.strip()]
    if not clean_lines:
        return []
    total = max(float(total_duration_s), 0.5)
    weights = [_char_speech_weight(line) for line in clean_lines]
    total_weight = sum(weights)

    timings: list[tuple[float, float, str]] = []
    cursor = 0.0
    for idx, (line, weight) in enumerate(zip(clean_lines, weights), start=1):
        if idx == len(clean_lines):
            end = total
        else:
            dur = total * (weight / total_weight)
            end = min(total, cursor + max(dur, 0.05))
        if end <= cursor:
            end = cursor + 0.05
        timings.append((round(cursor, 3), round(end, 3), line))
        cursor = end
    return timings


def compute_exact_line_and_scene_timings(
    lines: list[str],
    scenes: list[dict[str, Any]],
    total_duration_s: float,
    sentence_timings: list[dict[str, Any]] | None = None,
) -> tuple[list[tuple[float, float, str]], list[float]]:
    """Compute exact per-line timestamps and variable per-scene durations from SentenceBoundary or weighted speech."""
    clean_lines = [line.strip() for line in (lines or []) if line and line.strip()]
    total = max(float(total_duration_s), 0.5)
    if not clean_lines:
        n_sc = max(1, len(scenes or []))
        return [], [round(total / n_sc, 3)] * n_sc

    line_timings: list[tuple[float, float, str]] = []
    valid_bounds = [
        b
        for b in (sentence_timings or [])
        if isinstance(b, dict) and "start_s" in b and "end_s" in b
    ]

    if valid_bounds and len(valid_bounds) == len(clean_lines):
        prev_end = 0.0
        for idx, (line, b) in enumerate(zip(clean_lines, valid_bounds)):
            st = max(prev_end, float(b["start_s"]))
            en = max(st + 0.05, float(b["end_s"]))
            if idx == len(clean_lines) - 1:
                en = max(en, total)
            line_timings.append((round(st, 3), round(en, 3), line))
            prev_end = en
        total = max(total, prev_end)
    elif valid_bounds:
        span_start = max(0.0, float(valid_bounds[0]["start_s"]))
        span_end = max(total, float(valid_bounds[-1]["end_s"]))
        span_dur = max(span_end - span_start, 0.5)
        weights = [_char_speech_weight(line) for line in clean_lines]
        total_w = sum(weights)
        cursor = span_start
        for idx, (line, w) in enumerate(zip(clean_lines, weights), start=1):
            en = span_end if idx == len(clean_lines) else min(span_end, cursor + max(span_dur * (w / total_w), 0.05))
            if en <= cursor:
                en = cursor + 0.05
            line_timings.append((round(cursor, 3), round(en, 3), line))
            cursor = en
        total = max(total, span_end)
    else:
        line_timings = _distribute_line_timings(clean_lines, total)

    if not scenes:
        return line_timings, [round(total, 3)]

    n_scenes = len(scenes)
    raw_durs: list[float] = []
    line_cursor = 0
    scene_start = 0.0
    for s_idx, seg in enumerate(scenes):
        seg_lines = seg.get("lines") or []
        k = max(1, len(seg_lines))
        end_idx = min(len(line_timings), line_cursor + k)
        if s_idx == n_scenes - 1:
            scene_end = total
        elif end_idx > line_cursor:
            scene_end = line_timings[end_idx - 1][1]
        else:
            remaining_scenes = max(1, n_scenes - s_idx)
            scene_end = scene_start + max(0.5, (total - scene_start) / remaining_scenes)
        raw_durs.append(max(0.2, scene_end - scene_start))
        scene_start = scene_end
        line_cursor = end_idx

    # Enforce minimum 1.5s per scene when total duration allows it, keeping sum == total
    min_dur = 1.5 if total >= 1.5 * n_scenes else (total / n_scenes) * 0.5
    adjusted = [max(min_dur, d) for d in raw_durs]
    adj_sum = sum(adjusted)
    if adj_sum > 0:
        excess = adj_sum - total
        if abs(excess) > 1e-4:
            if excess > 0:
                slack = [max(0.0, d - min_dur) for d in adjusted]
                slack_sum = sum(slack)
                if slack_sum > 1e-4:
                    adjusted = [d - excess * (s / slack_sum) for d, s in zip(adjusted, slack)]
                else:
                    scale = total / adj_sum
                    adjusted = [d * scale for d in adjusted]
            else:
                scale = total / adj_sum
                adjusted = [d * scale for d in adjusted]

    scene_durations = [round(d, 3) for d in adjusted]
    if scene_durations:
        diff = round(total - sum(scene_durations), 3)
        scene_durations[-1] = round(max(0.2, scene_durations[-1] + diff), 3)

    t_cursor = 0.0
    for seg, dur in zip(scenes, scene_durations):
        seg["start_s"] = round(t_cursor, 3)
        seg["end_s"] = round(t_cursor + dur, 3)
        seg["duration_s"] = dur
        t_cursor += dur

    return line_timings, scene_durations


def build_srt_from_lines(
    lines: list[str],
    total_duration_s: float,
    *,
    line_timings: list[tuple[float, float, str]] | None = None,
) -> str:
    """Distribute timestamps proportionally by character weight (or exact line_timings) and format standard .srt text."""
    timings = line_timings if line_timings else _distribute_line_timings(lines, total_duration_s)
    if not timings:
        return ""
    blocks = [
        f"{idx}\n{_format_srt_timestamp(start)} --> {_format_srt_timestamp(end)}\n{line}"
        for idx, (start, end, line) in enumerate(timings, start=1)
    ]
    return "\n\n".join(blocks) + "\n"


def build_dialogue_turns(
    lines: list[str],
    *,
    host_voice: str = DEFAULT_VOICE,
    cohost_voice: str = COHOST_VOICE,
) -> list[dict[str, str]]:
    """Assign host/co-host voices for optional two-voice dialogue mode (questions/twists -> cohost_voice)."""
    turns: list[dict[str, str]] = []
    for raw in lines or []:
        text = (raw or "").strip()
        if not text:
            continue
        is_cohost = any(tok in text for tok in _DIALOGUE_COHOST_TRIGGERS)
        turns.append(
            {
                "text": text,
                "voice": cohost_voice if is_cohost else host_voice,
                "role": "cohost" if is_cohost else "host",
            }
        )
    return turns


def _build_scene_image_prompt(seg_text: str, *, title: str, index: int) -> str:
    framing = _SCENE_CAMERA_FRAMINGS[(index - 1) % len(_SCENE_CAMERA_FRAMINGS)]
    snippet = re.sub(r"\s+", " ", (seg_text or title or "科技趋势实景").strip())[:48]
    topic_ctx = f"围绕主题「{title.strip()[:24]}」，" if title and title.strip() else ""
    return (
        f"第{index}镜实景画面：{topic_ctx}紧扣口播内容「{snippet}」对应的真实生活或商业现场，"
        f"采用{framing}，严禁抽象科幻光球或神经网络线条，{_SCENE_STYLE_SUFFIX_CN}。"
    )


def build_scene_director_prompts(
    title: str,
    scenes: list[dict[str, Any]],
) -> tuple[str, str]:
    """Build System and User prompts for DeepSeek as a short-video cinematic scene director."""
    system_prompt = (
        "你是一位顶级短视频电影分镜导演与摄影指导，专门为火山引擎 Seedream 5.5 编写中文实景画面提示词。\n"
        "请根据给定的短视频标题和各段口播原话，为每一段设计 100% 紧扣该段内容的具体电影摄影级实景画面，并严格输出 JSON：\n"
        '{"scenes": [{"index": 1, "public_figure": "Tim Cook", "image_prompt": "..."}]}\n'
        "【强制规则】\n"
        "1. 每镜 image_prompt 必须使用自然流畅的中文电影摄影级实景描述，100% 具象还原该段口播正在讲的真实人物、物品、场景、动作与情绪；\n"
        "2. 各个镜头的构图主体、景别与场景严禁雷同（绝不允许两镜都画悬浮手机或相似特写）；\n"
        "3. 严禁出现抽象科幻光球、神经网络线、赛博方块等脱离文案的廉价套图；\n"
        "4. 若该段口播提到真实公众人物（如库克、马斯克、黄仁勋、奥特曼、雷军、马云等），必须在 public_figure 填入其最精准的英文或中文实名"
        "（国际人物优先英文如 \"Tim Cook\"、\"Elon Musk\"、\"Jensen Huang\"、\"Sam Altman\"，中国人物填中文名如 \"雷军\"、\"马云\"），"
        "并在 image_prompt 中明确写出“参考所提供人物真实肖像，保持面部特征一致”；若该段没有真实公众人物，public_figure 填 \"\"；\n"
        "5. 每镜末尾必须附带：9:16竖屏电影摄影、冷暖光影、浅景深、画面干净无任何文字和水印。"
    )
    scene_lines = []
    for seg in scenes or []:
        idx = int(seg.get("index") or (len(scene_lines) + 1))
        seg_text = str(seg.get("text") or "").strip()
        scene_lines.append(f"- 第 {idx} 镜口播原话：{seg_text}")
    user_prompt = (
        f"【短视频标题】{title.strip()}\n"
        f"【共 {len(scene_lines)} 个分镜段落】\n"
        + "\n".join(scene_lines)
        + "\n\n请严格按 JSON 格式返回全部镜头的 public_figure 与中文实景 image_prompt，确保每镜画面与当前口播原话一一对应且彼此构图严禁雷同。"
    )
    return system_prompt, user_prompt


def enrich_scenes_with_deepseek(
    title: str,
    scenes: list[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Use DeepSeek scene director to tailor distinct Chinese Seedream prompts & public_figure per scene."""
    enriched = [dict(seg) for seg in (scenes or [])]
    for seg in enriched:
        seg.setdefault("public_figure", "")
    if not enriched:
        return enriched

    api_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    has_real_key = bool(api_key) and not api_key.startswith(("REPLACE_", "CHANGE_"))
    if dry_run or not has_real_key:
        return enriched

    sys_prompt, usr_prompt = build_scene_director_prompts(title, enriched)
    try:
        resp = call_deepseek(sys_prompt, usr_prompt)
    except Exception:
        return enriched

    raw_scenes = resp.get("scenes") if isinstance(resp, dict) else None
    if not isinstance(raw_scenes, list):
        return enriched

    by_index: dict[int, tuple[str, str]] = {}
    for pos, item in enumerate(raw_scenes, start=1):
        if not isinstance(item, dict):
            continue
        prompt_text = str(item.get("image_prompt") or "").strip()
        person_name = str(item.get("public_figure") or "").strip()
        if not prompt_text and not person_name:
            continue
        try:
            idx = int(item.get("index") or pos)
        except (TypeError, ValueError):
            idx = pos
        if prompt_text and "无任何文字和水印" not in prompt_text:
            prompt_text = f"{prompt_text.rstrip('。')}，{_SCENE_STYLE_SUFFIX_CN}。"
        by_index[idx] = (prompt_text, person_name)

    for seg in enriched:
        idx = int(seg.get("index") or 0)
        if idx in by_index:
            prompt_text, person_name = by_index[idx]
            if prompt_text:
                seg["image_prompt"] = prompt_text
            seg["public_figure"] = person_name
    return enriched


def _is_safe_public_https_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        pass
    return True


def _detect_image_subtype(content_type: str, url: str) -> str:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct.startswith("image/"):
        sub = ct.split("/", 1)[1].strip()
        if sub == "jpg":
            return "jpeg"
        if sub in ("jpeg", "png", "webp", "gif"):
            return sub
    path_lower = urllib.parse.urlparse(url).path.lower()
    if path_lower.endswith(".png"):
        return "png"
    if path_lower.endswith(".webp"):
        return "webp"
    return "jpeg"


def search_public_figure_reference_image(
    person_name: str,
    *,
    cache_dir: Path | None = None,
    timeout: int = 12,
) -> dict[str, Any] | None:
    """Search English & Chinese Wikipedia MediaWiki API for a real public figure portrait Data URI."""
    query = (person_name or "").strip()
    if not query:
        return None

    headers = {"User-Agent": "SocialGrowthBot/1.0 (https://github.com/walterlion-a11y/social-growth)"}
    endpoints = (
        "https://en.wikipedia.org/w/api.php",
        "https://zh.wikipedia.org/w/api.php",
    )
    encoded_q = urllib.parse.quote(query)

    for api_base in endpoints:
        api_url = (
            f"{api_base}?action=query&format=json&generator=search"
            f"&gsrsearch={encoded_q}&gsrlimit=1&prop=pageimages"
            f"&piprop=thumbnail|original&pithumbsize=1024"
        )
        try:
            req = urllib.request.Request(api_url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            pages = (data.get("query") or {}).get("pages") or {}
            if not isinstance(pages, dict) or not pages:
                continue

            img_url = ""
            for page_obj in pages.values():
                if not isinstance(page_obj, dict):
                    continue
                thumb = page_obj.get("thumbnail") or {}
                orig = page_obj.get("original") or {}
                cand = str(thumb.get("source") or orig.get("source") or "").strip()
                if cand:
                    img_url = cand
                    break

            if not img_url or not _is_safe_public_https_url(img_url):
                continue

            img_req = urllib.request.Request(img_url, headers=headers, method="GET")
            with urllib.request.urlopen(img_req, timeout=timeout) as img_resp:
                raw_bytes = img_resp.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                if not raw_bytes or len(raw_bytes) > MAX_REFERENCE_IMAGE_BYTES:
                    continue
                ct = ""
                if hasattr(img_resp, "headers") and img_resp.headers is not None:
                    ct = str(img_resp.headers.get("Content-Type") or "")
                subtype = _detect_image_subtype(ct, img_url)

            b64 = base64.b64encode(raw_bytes).decode("ascii")
            data_uri = f"data:image/{subtype};base64,{b64}"
            local_path_str: str | None = None
            if cache_dir is not None:
                cache_dir.mkdir(parents=True, exist_ok=True)
                safe_stem = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff_-]+", "_", query).strip("_") or "figure"
                ext = "jpg" if subtype == "jpeg" else subtype
                local_file = cache_dir / f"{safe_stem}.{ext}"
                local_file.write_bytes(raw_bytes)
                local_path_str = str(local_file.resolve())

            return {
                "person": query,
                "source_url": img_url,
                "data_uri": data_uri,
                "local_path": local_path_str,
            }
        except Exception:
            continue

    return None


def normalize_title_card_style(style: str | None) -> str:
    """Normalize opening title card style name into TITLE_CARD_STYLES (default: 'auto')."""
    raw = str(style or "").strip().lower()
    if raw in TITLE_CARD_STYLES:
        return raw
    aliases = {
        "1": "frameless_cinema",
        "plan1": "frameless_cinema",
        "frameless": "frameless_cinema",
        "2": "magazine_highlight",
        "plan2": "magazine_highlight",
        "magazine": "magazine_highlight",
        "3": "apple_glass",
        "plan3": "apple_glass",
        "glass": "apple_glass",
        "4": "editorial_cinema",
        "plan4": "editorial_cinema",
        "editorial": "editorial_cinema",
    }
    return aliases.get(raw, DEFAULT_TITLE_CARD_STYLE)


def resolve_opening_title_style(
    style: str | None = None,
    *,
    platform: str | None = None,
) -> str:
    """Resolve concrete opening title style ('apple_glass' | 'frameless_cinema' | 'magazine_highlight' | 'editorial_cinema')."""
    norm = normalize_title_card_style(style)
    if norm != "auto":
        return norm
    plat = str(platform or "").strip().lower()
    if plat in PLATFORM_DEFAULT_TITLE_STYLES:
        return PLATFORM_DEFAULT_TITLE_STYLES[plat]
    return "apple_glass"


def _split_opening_title_lines(title: str) -> tuple[str, str]:
    """Split a headline cleanly into 1 or 2 balanced visual lines without dangling commas."""
    text = re.sub(r"\s+", " ", (title or "").strip())
    if not text:
        return "", ""
    if "\n" in text:
        parts = [p.strip() for p in text.splitlines() if p.strip()]
        if len(parts) >= 2:
            return parts[0].rstrip("，,:：|｜—;；"), " ".join(parts[1:])

    # Try splitting on natural punctuation near the center
    punct_positions = [m.start() for m in re.finditer(r"[，,：:｜|—；;]", text)]
    if punct_positions:
        mid = len(text) / 2.0
        best_pos = min(punct_positions, key=lambda idx: abs(idx - mid))
        left = text[:best_pos].strip().rstrip("，,:：|｜—;；")
        right = text[best_pos + 1 :].strip().lstrip("，,:：|｜—;；")
        if left and right and len(left) >= 3 and len(right) >= 3:
            return left, right

    # Fallback split for long single-clause titles
    is_mostly_ascii = sum(1 for ch in text if ord(ch) < 128) > len(text) * 0.65
    if is_mostly_ascii:
        if len(text) <= 22:
            return text, ""
        words = text.split(" ")
        line1_words: list[str] = []
        acc = 0
        target = len(text) // 2
        for w in words:
            if line1_words and acc + len(w) > target + 4:
                break
            line1_words.append(w)
            acc += len(w) + 1
        rest = words[len(line1_words) :]
        return (" ".join(line1_words), " ".join(rest)) if rest else (text, "")

    if len(text) <= 10:
        return text, ""
    cut = (len(text) + 1) // 2
    # Avoid splitting an ASCII/digit run in half
    while cut < len(text) - 2 and text[cut - 1].isascii() and text[cut - 1].isalnum() and text[cut].isascii() and text[cut].isalnum():
        cut += 1
    return text[:cut].strip(), text[cut:].strip()


_TITLE_METRIC_RE = re.compile(
    r"(\d+(?:\.\d+)?\s*(?:倍|万|亿|%|％|天|小时|分钟|秒|个|款|招|步|大|x|X|k|K|M|B|\+)?)"
)


def _highlight_title_line_html(line: str, span_class: str = "hl") -> str:
    """Escape HTML and highlight the first punchy numeric/metric token in a headline line."""
    raw = (line or "").strip()
    if not raw:
        return ""
    m = _TITLE_METRIC_RE.search(raw)
    if not m:
        return html_lib.escape(raw)
    before = html_lib.escape(raw[: m.start()])
    hit = html_lib.escape(m.group(1))
    after = html_lib.escape(raw[m.end() :])
    return f'{before}<span class="{span_class}">{hit}</span>{after}'


def _calc_opening_line_sizes(line1: str, line2: str, *, base1: int, base2: int) -> tuple[int, int]:
    """Scale font sizes smoothly so 2-line headlines never clip or overflow on 1080x1920."""
    def _vis_units(s: str) -> float:
        return sum(0.56 if ord(ch) < 128 else 1.0 for ch in (s or ""))

    u1 = _vis_units(line1)
    u2 = _vis_units(line2)
    f1 = base1 if u1 <= 8.5 else (int(base1 * 0.88) if u1 <= 10.8 else (int(base1 * 0.76) if u1 <= 13.5 else int(base1 * 0.66)))
    f2 = base2 if u2 <= 9.5 else (int(base2 * 0.88) if u2 <= 12.0 else (int(base2 * 0.76) if u2 <= 15.0 else int(base2 * 0.66)))
    return max(46, f1), max(42, f2)


_VIDEO_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]+"
)


def _strip_cjk_for_en_video(text: str, fallback: str = "") -> str:
    """Strip stray CJK characters from visual overlays when rendering lang='en' overseas videos."""
    cleaned = _VIDEO_CJK_RE.sub(" ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -|:/·•—–,;")
    return cleaned if cleaned else str(fallback or "")


def render_opening_title_card_html(
    title: str,
    kicker: str = "",
    *,
    style: str = "apple_glass",
    platform: str | None = None,
    subtitle: str = "",
    lang: str = "zh",
) -> str:
    """Render 1080x1920 transparent-background HTML for the 2.8s opening title card (4 flagship styles, zero CDN)."""
    is_en = str(lang or "zh").strip().lower() == "en"
    raw_title = (title or "").strip()
    kicker_clean = (kicker or "").strip()
    sub_clean = (subtitle or "").strip()
    if is_en:
        raw_title = _strip_cjk_for_en_video(raw_title, fallback="Future, Now")
        kicker_clean = _strip_cjk_for_en_video(kicker_clean, fallback="")
        sub_clean = _strip_cjk_for_en_video(sub_clean, fallback="")
    safe_title = html_lib.escape(raw_title)
    resolved_style = resolve_opening_title_style(style, platform=platform)
    line1, line2 = _split_opening_title_lines(raw_title)
    html_lang = "en" if is_en else "zh-CN"
    font_stack = (
        "'Inter', 'Segoe UI', 'Helvetica Neue', Arial, sans-serif"
        if is_en
        else "'Noto Sans SC', 'Microsoft YaHei UI', 'Microsoft YaHei', 'PingFang SC', 'SimHei', sans-serif"
    )

    if resolved_style == "frameless_cinema":
        f1, f2 = _calc_opening_line_sizes(line1, line2, base1=90, base2=74)
        l1_html = _highlight_title_line_html(line1, "hl")
        l2_html = f'<div class="line2">{html_lib.escape(line2)}</div>' if line2 else ""
        kicker_html = (
            f'<div class="kicker-row"><span class="kicker-line"></span>'
            f'<div class="kicker">{html_lib.escape(kicker_clean)}</div>'
            f'<span class="kicker-line"></span></div>'
            if kicker_clean
            else ""
        )
        style_css = f"""
          .top-scrim {{
            position: absolute; top: 0; left: 0; right: 0; height: 660px;
            background: linear-gradient(180deg, rgba(6, 10, 18, 0.84) 0%, rgba(6, 10, 18, 0.54) 52%, rgba(6, 10, 18, 0) 100%);
          }}
          .title-card {{
            position: absolute; top: 8%; left: 50%; transform: translateX(-50%);
            width: 920px; text-align: center; padding: 14px 12px;
          }}
          .kicker-row {{ display: inline-flex; align-items: center; gap: 16px; margin-bottom: 24px; }}
          .kicker-line {{ width: 42px; height: 3px; background: #fbbf24; border-radius: 2px; }}
          .kicker {{ color: #fde68a; font-size: 30px; font-weight: 700; letter-spacing: 5px; }}
          .line1 {{
            font-size: {f1}px; font-weight: 900; line-height: 1.18; color: #ffffff; letter-spacing: 2px;
            text-shadow: 0 8px 28px rgba(0, 0, 0, 0.74), 0 2px 6px rgba(0, 0, 0, 0.92);
            word-break: break-word;
          }}
          .line1 .hl {{ color: #ffd43b; font-size: {min(104, int(f1 * 1.10))}px; letter-spacing: 0; }}
          .line2 {{
            margin-top: 14px; font-size: {f2}px; font-weight: 800; line-height: 1.2; color: #f8fafc; letter-spacing: 3px;
            text-shadow: 0 8px 24px rgba(0, 0, 0, 0.74), 0 2px 6px rgba(0, 0, 0, 0.92);
            word-break: break-word;
          }}
          .accent-bar {{
            width: 136px; height: 8px; margin: 26px auto 0; border-radius: 999px;
            background: linear-gradient(90deg, #fbbf24 0%, #f97316 100%);
            box-shadow: 0 4px 16px rgba(251, 191, 36, 0.45);
          }}
        """
        body_inner = (
            f'<div class="top-scrim"></div>'
            f'<div class="title-card" data-style="frameless_cinema" aria-label="{safe_title}">'
            f'{kicker_html}<div class="line1">{l1_html}</div>{l2_html}<div class="accent-bar"></div></div>'
        )
    elif resolved_style == "magazine_highlight":
        f1, f2 = _calc_opening_line_sizes(line1, line2, base1=80, base2=72)
        l1_html = _highlight_title_line_html(line1, "hl")
        l2_html = f'<div class="pill-yellow">{html_lib.escape(line2)}</div>' if line2 else ""
        kicker_html = f'<div class="kicker">● {html_lib.escape(kicker_clean)}</div>' if kicker_clean else ""
        style_css = f"""
          .top-scrim {{
            position: absolute; top: 0; left: 0; right: 0; height: 500px;
            background: linear-gradient(180deg, rgba(0, 0, 0, 0.46) 0%, rgba(0, 0, 0, 0) 100%);
          }}
          .title-card {{
            position: absolute; top: 8%; left: 50%; transform: translateX(-50%);
            width: 930px; display: flex; flex-direction: column; align-items: center; gap: 18px;
          }}
          .kicker {{
            display: inline-block; padding: 10px 26px; border-radius: 10px;
            background: #ef4444; color: #ffffff; font-size: 28px; font-weight: 800; letter-spacing: 3px;
            box-shadow: 0 10px 24px rgba(239, 68, 68, 0.42);
          }}
          .pill-white {{
            display: inline-block; max-width: 920px; padding: 18px 34px; border-radius: 18px;
            background: #ffffff; color: #0f172a; font-size: {f1}px; font-weight: 900; line-height: 1.14;
            letter-spacing: 1px; text-align: center; box-shadow: 0 16px 36px rgba(0, 0, 0, 0.36);
            word-break: break-word;
          }}
          .pill-white .hl {{ color: #dc2626; }}
          .pill-yellow {{
            display: inline-block; max-width: 920px; padding: 16px 34px; border-radius: 18px;
            background: #ffd43b; color: #0f172a; font-size: {f2}px; font-weight: 900; line-height: 1.14;
            letter-spacing: 2px; text-align: center; box-shadow: 0 16px 36px rgba(0, 0, 0, 0.36);
            word-break: break-word;
          }}
        """
        body_inner = (
            f'<div class="top-scrim"></div>'
            f'<div class="title-card" data-style="magazine_highlight" aria-label="{safe_title}">'
            f'{kicker_html}<div class="pill-white">{l1_html}</div>{l2_html}</div>'
        )
    elif resolved_style == "editorial_cinema":
        f1, f2 = _calc_opening_line_sizes(line1, line2, base1=82, base2=70)
        l1_html = _highlight_title_line_html(line1, "hl")
        l2_html = f'<div class="line2">{html_lib.escape(line2)}</div>' if line2 else ""
        kicker_html = f'<div class="kicker">{html_lib.escape(kicker_clean)}</div>' if kicker_clean else ""
        style_css = f"""
          .top-scrim {{
            position: absolute; top: 0; left: 0; right: 0; height: 640px;
            background: linear-gradient(180deg, rgba(10, 12, 16, 0.90) 0%, rgba(10, 12, 16, 0.70) 70%, rgba(10, 12, 16, 0) 100%);
          }}
          .title-card {{
            position: absolute; top: 8%; left: 50%; transform: translateX(-50%);
            width: 910px; text-align: center; padding: 10px 8px;
          }}
          .kicker {{
            font-size: 26px; font-weight: 700; letter-spacing: 7px; color: #e5c17b; margin-bottom: 20px;
          }}
          .rule-top {{
            width: 100%; height: 1.5px; margin-bottom: 28px;
            background: linear-gradient(90deg, rgba(229,193,123,0) 0%, rgba(229,193,123,0.78) 50%, rgba(229,193,123,0) 100%);
          }}
          .line1 {{
            font-size: {f1}px; font-weight: 800; line-height: 1.2; color: #ffffff; letter-spacing: 3px;
            word-break: break-word;
          }}
          .line1 .hl {{ color: #f3cc7a; font-weight: 900; }}
          .line2 {{
            margin-top: 12px; font-size: {f2}px; font-weight: 600; line-height: 1.22; color: #f1f5f9; letter-spacing: 4px;
            word-break: break-word;
          }}
          .rule-btm {{
            width: 240px; height: 2px; margin: 28px auto 0;
            background: linear-gradient(90deg, rgba(229,193,123,0) 0%, rgba(229,193,123,0.92) 50%, rgba(229,193,123,0) 100%);
          }}
        """
        body_inner = (
            f'<div class="top-scrim"></div>'
            f'<div class="title-card" data-style="editorial_cinema" aria-label="{safe_title}">'
            f'{kicker_html}<div class="rule-top"></div><div class="line1">{l1_html}</div>{l2_html}<div class="rule-btm"></div></div>'
        )
    else:
        # Default flagship: 'apple_glass' (方案 3 · 苹果毛玻璃极简卡)
        f1, f2 = _calc_opening_line_sizes(line1, line2, base1=78, base2=68)
        l1_html = _highlight_title_line_html(line1, "hl")
        l2_html = f'<div class="line2">{html_lib.escape(line2)}</div>' if line2 else ""
        kicker_html = f'<div class="kicker">{html_lib.escape(kicker_clean)}</div>' if kicker_clean else ""
        sub_html = f'<div class="sub">{html_lib.escape(sub_clean)}</div>' if sub_clean else ""
        style_css = f"""
          .title-card {{
            position: absolute; top: 8%; left: 50%; transform: translateX(-50%);
            width: 924px; padding: 38px 48px 40px 56px; border-radius: 32px;
            background: rgba(15, 23, 42, 0.72);
            border: 1.5px solid rgba(255, 255, 255, 0.24);
            box-shadow: 0 24px 56px rgba(0, 0, 0, 0.44), inset 0 1px 0 rgba(255, 255, 255, 0.16);
            overflow: hidden;
          }}
          .left-stripe {{
            position: absolute; left: 0; top: 30px; bottom: 30px; width: 10px;
            border-radius: 0 8px 8px 0;
            background: linear-gradient(180deg, #38bdf8 0%, #34d399 100%);
          }}
          .kicker {{
            display: inline-block; padding: 7px 20px; border-radius: 8px;
            background: rgba(56, 189, 248, 0.20); border: 1px solid rgba(56, 189, 248, 0.46);
            color: #7dd3fc; font-size: 26px; font-weight: 700; letter-spacing: 2px; margin-bottom: 20px;
          }}
          .line1 {{
            font-size: {f1}px; font-weight: 900; line-height: 1.18; color: #ffffff; letter-spacing: 1px;
            word-break: break-word;
          }}
          .line1 .hl {{ color: #38bdf8; }}
          .line2 {{
            margin-top: 10px; font-size: {f2}px; font-weight: 700; line-height: 1.22; color: #e2e8f0; letter-spacing: 1px;
            word-break: break-word;
          }}
          .sub {{
            margin-top: 22px; padding-top: 18px; border-top: 1px solid rgba(255, 255, 255, 0.15);
            color: #cbd5e1; font-size: 28px; font-weight: 500; letter-spacing: 1px;
          }}
        """
        body_inner = (
            f'<div class="title-card" data-style="apple_glass" aria-label="{safe_title}">'
            f'<div class="left-stripe"></div>{kicker_html}<div class="line1">{l1_html}</div>{l2_html}{sub_html}</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="{html_lang}">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=1920, initial-scale=1.0" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px;
    height: 1920px;
    background: transparent;
    overflow: hidden;
    font-family: {font_stack};
  }}
  .stage {{
    position: relative;
    width: 1080px;
    height: 1920px;
  }}
  {style_css}
</style>
</head>
<body>
  <div class="stage">
    {body_inner}
  </div>
</body>
</html>
"""


def render_opening_title_png(
    title: str,
    output_png: Path,
    *,
    kicker: str = "",
    style: str = "apple_glass",
    platform: str | None = None,
    subtitle: str = "",
    lang: str = "zh",
    dry_run: bool = False,
) -> Path | None:
    """Render transparent 1080x1920 opening title PNG via local Playwright; returns None on dry-run or failure."""
    if dry_run or not (title or "").strip():
        return None
    html_str = render_opening_title_card_html(
        title,
        kicker=kicker,
        style=style,
        platform=platform,
        subtitle=subtitle,
        lang=lang,
    )
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except Exception:
        return None

    try:
        output_png.parent.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = None
            for channel in ("msedge", "chrome", None):
                try:
                    if channel:
                        browser = p.chromium.launch(headless=True, channel=channel)
                    else:
                        browser = p.chromium.launch(headless=True)
                    break
                except Exception:
                    continue
            if browser is None:
                return None
            try:
                page = browser.new_page(viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT})
                page.set_content(html_str, wait_until="load")
                page.screenshot(path=str(output_png), omit_background=True)
            finally:
                browser.close()
        if output_png.is_file() and output_png.stat().st_size > 0:
            return output_png
    except Exception:
        return None
    return None


def select_keypoint_card_indices(scenes: list[dict[str, Any]]) -> set[int]:
    """Pick up to 2 non-adjacent 1-based scene indices (>= 6 scenes) for 0-cost black-gold keypoint cards."""
    if not scenes or len(scenes) < 6:
        return set()

    total = len(scenes)
    eligible: list[tuple[int, int, float]] = []
    ideal_targets = (total * 0.38, total * 0.72)

    for pos, seg in enumerate(scenes, start=1):
        idx = int(seg.get("index") or pos)
        if idx <= 1:
            continue
        if str(seg.get("public_figure") or "").strip():
            continue
        text = str(seg.get("text") or "")
        has_kw = any(kw in text for kw in _KEYPOINT_TRIGGER_WORDS)
        dist = min(abs(idx - t) for t in ideal_targets)
        eligible.append((0 if has_kw else 1, idx, dist))

    eligible.sort(key=lambda item: (item[0], item[2], item[1]))
    chosen: list[int] = []
    for _, idx, _ in eligible:
        if all(abs(idx - prev) > 1 for prev in chosen):
            chosen.append(idx)
            if len(chosen) >= 2:
                break
    return set(chosen)


def _classify_scene_card_type(seg_text: str) -> str | None:
    text = (seg_text or "").strip()
    if not text:
        return None
    if (
        re.search(r"不是.+?是", text)
        or any(k in text for k in ("还是", "对比", "PK", "pk", "便宜", "相比"))
    ):
        return "pk_compare"
    if any(k in text for k in ("第一", "第二", "第三", "原因", "门槛")):
        return "keypoint_card"
    if any(k in text for k in ("亲口", "测试版", "发布", "10月", "数据", "%", "％")):
        return "news_highlight"
    if any(k in text for k in ("问题来了", "评论区", "？", "?", "真香", "变天")):
        return "big_quote_flash"
    return None


def assign_scene_visual_types(scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assign up to 4 non-adjacent rich visual card types (pk/news/keypoint/quote) on >=6 scenes, rest ai_photo."""
    result = [dict(seg) for seg in (scenes or [])]
    for seg in result:
        seg["visual_type"] = "ai_photo"
    if len(result) < 6:
        return result

    max_cards = min(4, max(2, len(result) - 6))
    candidates: list[tuple[int, int, str]] = []
    for pos, seg in enumerate(result, start=1):
        idx = int(seg.get("index") or pos)
        if idx <= 1:
            continue
        if str(seg.get("public_figure") or "").strip():
            continue
        ctype = _classify_scene_card_type(str(seg.get("text") or ""))
        if ctype:
            candidates.append((0, idx, ctype))
        else:
            candidates.append((1, idx, "keypoint_card"))

    # Prefer semantic matches first, and favor diversity across the 4 card types
    chosen: list[tuple[int, str]] = []
    used_types: set[str] = set()
    # Pass 1: unique semantic card types
    for priority, idx, ctype in candidates:
        if priority != 0 or ctype in used_types:
            continue
        if all(abs(idx - c_idx) > 1 for c_idx, _ in chosen):
            chosen.append((idx, ctype))
            used_types.add(ctype)
            if len(chosen) >= max_cards:
                break
    # Pass 2: remaining semantic matches
    if len(chosen) < max_cards:
        for priority, idx, ctype in candidates:
            if priority != 0 or any(c_idx == idx for c_idx, _ in chosen):
                continue
            if all(abs(idx - c_idx) > 1 for c_idx, _ in chosen):
                chosen.append((idx, ctype))
                if len(chosen) >= max_cards:
                    break

    chosen_map = dict(chosen)
    for pos, seg in enumerate(result, start=1):
        idx = int(seg.get("index") or pos)
        if idx in chosen_map:
            seg["visual_type"] = chosen_map[idx]
    return result


def render_pk_compare_card_html(seg_text: str, *, index: int = 1) -> str:
    """Render 1080x1920 zero-CDN split-screen PK compare card (left gray X vs right gold check)."""
    cleaned = (seg_text or "").strip()
    m = re.search(r"不是([^，,。！？!?]+?)[，,]?\s*(?:而)?是([^。！？!?]+)", cleaned)
    if m:
        left_txt, right_txt = m.group(1).strip(), m.group(2).strip()
    else:
        parts = [p.strip() for p in re.split(r"(?:还是|对比|PK|pk|，|,)", cleaned) if p.strip()]
        if len(parts) >= 2:
            left_txt, right_txt = parts[0], parts[1]
        else:
            mid = max(1, len(cleaned) // 2)
            left_txt, right_txt = cleaned[:mid] or "旧方案", cleaned[mid:] or "新方案"
    safe_left = html_lib.escape(left_txt[:24])
    safe_right = html_lib.escape(right_txt[:24])
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=1920, initial-scale=1.0" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px; height: 1920px; overflow: hidden;
    background: #0a0c14; color: #fff;
    font-family: 'Microsoft YaHei', 'PingFang SC', 'SimHei', sans-serif;
  }}
  .pk-wrap {{
    position: relative; display: flex; width: 960px; height: 920px;
    margin: 260px auto 0 auto; border-radius: 36px; overflow: hidden;
    border: 2px solid rgba(255, 209, 72, 0.45);
    box-shadow: 0 32px 80px rgba(0,0,0,0.65);
  }}
  .side {{
    flex: 1; display: flex; flex-direction: column; justify-content: center;
    align-items: center; padding: 54px 36px; text-align: center;
  }}
  .left {{ background: linear-gradient(160deg, #271b22 0%, #15141b 100%); color: #b8a9b0; }}
  .right {{ background: linear-gradient(160deg, #2b2312 0%, #17130a 100%); color: #fff8e2; }}
  .mark {{ font-size: 92px; margin-bottom: 36px; font-weight: 900; }}
  .left .mark {{ color: #f87171; }}
  .right .mark {{ color: #ffd148; }}
  .label {{ font-size: 60px; font-weight: 900; line-height: 1.35; word-break: break-word; }}
  .vs {{
    position: absolute; top: 50%; left: 50%; transform: translate(-50%, -50%);
    width: 128px; height: 128px; border-radius: 50%;
    background: linear-gradient(135deg, #ffd148 0%, #f59e0b 100%);
    color: #121016; font-size: 52px; font-weight: 900;
    display: flex; align-items: center; justify-content: center;
    box-shadow: 0 0 36px rgba(255, 209, 72, 0.72);
    border: 6px solid #0a0c14;
  }}
</style>
</head>
<body>
  <div class="pk-wrap" data-scene="{index}">
    <div class="side left"><div class="mark">❌</div><div class="label">{safe_left}</div></div>
    <div class="side right"><div class="mark">✅</div><div class="label">{safe_right}</div></div>
    <div class="vs">VS</div>
  </div>
</body>
</html>
"""


def render_news_highlight_card_html(seg_text: str, *, title: str = "", index: int = 1) -> str:
    """Render 1080x1920 zero-CDN tilted Vox-style news card with neon-yellow highlighter accent (no template labels)."""
    title_clean = (title or "").strip()[:28]
    headline_html = f'<div class="headline">{html_lib.escape(title_clean)}</div>' if title_clean else ""
    safe_quote = html_lib.escape((seg_text or "").strip()[:80])
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=1920, initial-scale=1.0" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px; height: 1920px; overflow: hidden;
    background: radial-gradient(circle at 50% 25%, #1c2238 0%, #090b12 75%);
    font-family: 'Microsoft YaHei', 'PingFang SC', 'SimHei', sans-serif;
  }}
  .paper {{
    width: 880px; margin: 270px auto 0 auto; padding: 62px 58px 72px 58px;
    background: #fcfaf2; color: #161822; border-radius: 20px;
    transform: rotate(-2deg);
    box-shadow: 0 36px 90px rgba(0,0,0,0.72), 0 0 0 2px rgba(255,255,255,0.2);
  }}
  .headline {{ font-size: 46px; font-weight: 900; margin-bottom: 36px; color: #0f172a; line-height: 1.35; border-bottom: 4px solid #161822; padding-bottom: 24px; }}
  .body {{ font-size: 56px; font-weight: 800; line-height: 1.55; color: #111827; }}
  .hl {{
    background: linear-gradient(180deg, transparent 12%, #fde047 12%, #fde047 92%, transparent 92%);
    padding: 4px 10px; border-radius: 6px;
  }}
</style>
</head>
<body>
  <div class="paper" data-scene="{index}">
    {headline_html}
    <div class="body"><span class="hl">{safe_quote}</span></div>
  </div>
</body>
</html>
"""


def render_big_quote_card_html(seg_text: str, *, index: int = 1) -> str:
    """Render 1080x1920 zero-CDN full-impact big quote flash card with radial spotlight."""
    safe_text = html_lib.escape((seg_text or "").strip()[:56])
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=1920, initial-scale=1.0" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px; height: 1920px; overflow: hidden;
    background: radial-gradient(circle at 50% 38%, #3a1f16 0%, #140c18 52%, #07070c 100%);
    color: #fff7e0;
    font-family: 'STXingkai', '华文行楷', 'Microsoft YaHei', 'SimHei', sans-serif;
  }}
  .box {{
    width: 900px; margin: 340px auto 0 auto; text-align: center; padding: 48px 40px;
  }}
  .qmark {{
    font-size: 136px; line-height: 0.7; color: #ffd148; opacity: 0.9; margin-bottom: 28px;
  }}
  .quote {{
    font-size: 96px; font-weight: 900; line-height: 1.3;
    color: #fff8e7;
    text-shadow: 0 8px 28px rgba(0,0,0,0.75), 0 0 32px rgba(255, 209, 72, 0.42);
    word-break: break-word;
  }}
</style>
</head>
<body>
  <div class="box" data-scene="{index}">
    <div class="qmark">“</div>
    <div class="quote">{safe_text}</div>
  </div>
</body>
</html>
"""


def render_rich_visual_card_png(
    visual_type: str,
    seg_text: str,
    output_png: Path,
    *,
    title: str = "",
    index: int = 1,
    dry_run: bool = False,
) -> Path | None:
    """Render any of the 4 zero-cost visual card types to 1080x1920 PNG via local Playwright."""
    if dry_run or not (seg_text or "").strip():
        return None
    if visual_type == "pk_compare":
        html_str = render_pk_compare_card_html(seg_text, index=index)
    elif visual_type == "news_highlight":
        html_str = render_news_highlight_card_html(seg_text, title=title, index=index)
    elif visual_type == "big_quote_flash":
        html_str = render_big_quote_card_html(seg_text, index=index)
    else:
        html_str = render_keypoint_card_html(seg_text, badge="", index=index)

    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except Exception:
        return None

    try:
        output_png.parent.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = None
            for channel in ("msedge", "chrome", None):
                try:
                    browser = p.chromium.launch(headless=True, channel=channel) if channel else p.chromium.launch(headless=True)
                    break
                except Exception:
                    continue
            if browser is None:
                return None
            try:
                page = browser.new_page(viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT})
                page.set_content(html_str, wait_until="load")
                page.screenshot(path=str(output_png), omit_background=False)
            finally:
                browser.close()
        if output_png.is_file() and output_png.stat().st_size > 0:
            return output_png
    except Exception:
        return None
    return None


def render_keypoint_card_html(seg_text: str, *, badge: str = "", index: int = 1) -> str:
    """Render 1080x1920 zero-CDN high-contrast black-gold editorial keypoint card (no default template badge)."""
    badge_clean = (badge or "").strip()
    badge_html = f'<div class="badge">{html_lib.escape(badge_clean)}</div>' if badge_clean else ""
    raw_clauses = [c.strip() for c in re.split(r"[，,。！？!?；;、\r\n]+", (seg_text or "").strip()) if c.strip()]
    lead = html_lib.escape(raw_clauses[0]) if raw_clauses else html_lib.escape((seg_text or "").strip())
    sub_items = "".join(
        f'<div class="sub-item"><span class="dot"></span><span>{html_lib.escape(c)}</span></div>'
        for c in raw_clauses[1:4]
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=1920, initial-scale=1.0" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px;
    height: 1920px;
    overflow: hidden;
    background: radial-gradient(circle at 20% 18%, #1f1b33 0%, #0b0d17 58%, #05060b 100%);
    color: #f8f5ec;
    font-family: 'Microsoft YaHei', 'PingFang SC', 'SimHei', sans-serif;
  }}
  .grid-bg {{
    position: absolute;
    inset: 0;
    background-image:
      linear-gradient(rgba(245, 185, 66, 0.06) 1px, transparent 1px),
      linear-gradient(90deg, rgba(245, 185, 66, 0.06) 1px, transparent 1px);
    background-size: 72px 72px;
  }}
  .glow {{
    position: absolute;
    top: 140px;
    right: -120px;
    width: 560px;
    height: 560px;
    border-radius: 50%;
    background: radial-gradient(circle, rgba(245, 185, 66, 0.24) 0%, rgba(245, 185, 66, 0) 70%);
  }}
  .panel {{
    position: relative;
    z-index: 2;
    margin: 240px 76px 0 76px;
    padding: 64px 62px 70px 66px;
    border-radius: 34px;
    background: linear-gradient(155deg, rgba(20, 22, 36, 0.94) 0%, rgba(11, 13, 22, 0.96) 100%);
    border: 2px solid rgba(245, 185, 66, 0.52);
    border-left: 14px solid #f5b942;
    box-shadow: 0 32px 80px rgba(0, 0, 0, 0.65);
  }}
  .badge {{
    display: inline-block;
    padding: 12px 30px;
    margin-bottom: 42px;
    border-radius: 999px;
    background: linear-gradient(90deg, #ffd148 0%, #f59e0b 100%);
    color: #121016;
    font-size: 34px;
    font-weight: 900;
    letter-spacing: 3px;
  }}
  .lead {{
    font-size: 74px;
    font-weight: 900;
    line-height: 1.32;
    color: #fff7e0;
    text-shadow: 0 6px 24px rgba(0, 0, 0, 0.55);
    margin-bottom: 42px;
    word-break: break-word;
  }}
  .divider {{
    width: 140px;
    height: 6px;
    border-radius: 999px;
    background: linear-gradient(90deg, #ffd148 0%, rgba(245, 185, 66, 0.1) 100%);
    margin-bottom: 38px;
  }}
  .sub-item {{
    display: flex;
    align-items: flex-start;
    gap: 20px;
    font-size: 46px;
    font-weight: 700;
    line-height: 1.45;
    color: #e6d8b5;
    margin-bottom: 24px;
  }}
  .dot {{
    flex: 0 0 18px;
    width: 18px;
    height: 18px;
    margin-top: 22px;
    border-radius: 50%;
    background: #ffd148;
    box-shadow: 0 0 16px rgba(255, 209, 72, 0.7);
  }}
</style>
</head>
<body>
  <div class="grid-bg"></div>
  <div class="glow"></div>
  <div class="panel" data-scene="{index}">
    {badge_html}
    <div class="lead">{lead}</div>
    <div class="divider"></div>
    {sub_items}
  </div>
</body>
</html>
"""


def render_keypoint_card_png(
    seg_text: str,
    output_png: Path,
    *,
    badge: str = "",
    index: int = 1,
    dry_run: bool = False,
) -> Path | None:
    """Render 0-cost black-gold keypoint card PNG via local Playwright; returns None on dry-run or failure."""
    if dry_run or not (seg_text or "").strip():
        return None
    html_str = render_keypoint_card_html(seg_text, badge=badge, index=index)
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except Exception:
        return None

    try:
        output_png.parent.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = None
            for channel in ("msedge", "chrome", None):
                try:
                    if channel:
                        browser = p.chromium.launch(headless=True, channel=channel)
                    else:
                        browser = p.chromium.launch(headless=True)
                    break
                except Exception:
                    continue
            if browser is None:
                return None
            try:
                page = browser.new_page(viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT})
                page.set_content(html_str, wait_until="load")
                page.screenshot(path=str(output_png), omit_background=False)
            finally:
                browser.close()
        if output_png.is_file() and output_png.stat().st_size > 0:
            return output_png
    except Exception:
        return None
    return None


def synthesize_ambient_bgm_wav(
    output_wav: Path,
    duration_s: float,
    *,
    sample_rate: int = 22050,
    cut_events: list[tuple[float, str]] | None = None,
) -> Path:
    """Synthesize a soft, warm, royalty-free minimal tech ambient chord pad WAV (+ optional SFX cut events)."""
    sr = max(8000, int(sample_rate))
    total_dur = max(float(duration_s), 2.0) + 1.5
    total_frames = int(round(total_dur * sr))

    # Build a seamless 8-second 4-chord ambient loop (Am -> F -> C -> G, warm low/mid sine harmonics)
    chords = (
        (110.0, 164.81, 220.0, 261.63),
        (87.31, 130.81, 174.61, 220.0),
        (130.81, 196.0, 261.63, 329.63),
        (98.0, 146.83, 196.0, 246.94),
    )
    chord_sec = 2.0
    chord_frames = int(round(chord_sec * sr))
    loop_frames = chord_frames * len(chords)
    two_pi = 2.0 * math.pi

    loop_samples = array.array("h", [0]) * loop_frames
    fade_edge = max(1, int(0.18 * sr))
    for c_idx, freqs in enumerate(chords):
        base_offset = c_idx * chord_frames
        for i in range(chord_frames):
            t = i / sr
            env = 1.0
            if i < fade_edge:
                env = i / fade_edge
            elif i > chord_frames - fade_edge:
                env = (chord_frames - i) / fade_edge
            pulse = 0.78 + 0.22 * math.sin(two_pi * 0.5 * t)
            val = (
                0.42 * math.sin(two_pi * freqs[0] * t)
                + 0.28 * math.sin(two_pi * freqs[1] * t)
                + 0.18 * math.sin(two_pi * freqs[2] * t)
                + 0.12 * math.sin(two_pi * freqs[3] * t)
            )
            sample = int(max(-30145, min(30145, round(val * env * pulse * 13000.0))))
            loop_samples[base_offset + i] = sample

    out_samples = array.array("h")
    full_reps, rem = divmod(total_frames, loop_frames)
    for _ in range(full_reps):
        out_samples.extend(loop_samples)
    if rem:
        out_samples.extend(loop_samples[:rem])

    fade_in_n = min(int(1.0 * sr), len(out_samples) // 4)
    fade_out_n = min(int(1.5 * sr), len(out_samples) // 4)
    for i in range(fade_in_n):
        out_samples[i] = int(out_samples[i] * (i / max(1, fade_in_n)))
    n_total = len(out_samples)
    for i in range(fade_out_n):
        pos = n_total - 1 - i
        out_samples[pos] = int(out_samples[pos] * (i / max(1, fade_out_n)))

    # Mix optional precision cut SFX (hit / pop / whoosh) with strict [-0.92, 0.92] anti-clipping limiter
    if cut_events:
        max_amp = int(0.92 * 32767)
        for ev_t, sfx_kind in cut_events:
            start_idx = int(round(max(0.0, float(ev_t)) * sr))
            if start_idx >= n_total:
                continue
            kind = (sfx_kind or "whoosh").strip().lower()
            if kind == "hit":
                sfx_len = int(0.28 * sr)
            elif kind == "pop":
                sfx_len = int(0.14 * sr)
            else:
                sfx_len = int(0.24 * sr)
            end_idx = min(n_total, start_idx + sfx_len)
            for k in range(end_idx - start_idx):
                u = k / max(1, sfx_len)
                t = k / sr
                if kind == "hit":
                    freq = 140.0 * math.exp(-3.8 * u) + 42.0
                    env = math.exp(-5.5 * u) * min(1.0, u * 25.0)
                    sfx_val = 0.52 * env * math.sin(two_pi * freq * t)
                elif kind == "pop":
                    env = math.exp(-10.0 * u) * min(1.0, u * 40.0)
                    sfx_val = 0.40 * env * (0.65 * math.sin(two_pi * 880.0 * t) + 0.35 * math.sin(two_pi * 1320.0 * t))
                else:
                    env = math.sin(math.pi * u) ** 2
                    freq = 220.0 + 380.0 * math.sin(math.pi * u)
                    sfx_val = 0.26 * env * math.sin(two_pi * freq * t)
                mixed = out_samples[start_idx + k] + int(round(sfx_val * 32767.0))
                if mixed > max_amp:
                    mixed = max_amp
                elif mixed < -max_amp:
                    mixed = -max_amp
                out_samples[start_idx + k] = mixed

    output_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        if sys.byteorder != "little":
            out_samples.byteswap()
        wf.writeframes(out_samples.tobytes())
    return output_wav


def build_scene_segments(
    lines: list[str],
    *,
    title: str = "",
    target_scenes: int = 4,
) -> list[dict[str, Any]]:
    """Split caption lines into 2..target_scenes semantic scene segments with prompts and alternating motions."""
    clean_lines = [line.strip() for line in (lines or []) if line and line.strip()]
    if not clean_lines:
        clean_lines = [title.strip() or "AI 科技趋势深度解读"]

    desired = max(1, int(target_scenes))
    count = min(desired, len(clean_lines))
    if len(clean_lines) >= 2:
        count = max(2, count)

    base, rem = divmod(len(clean_lines), count)
    segments: list[dict[str, Any]] = []
    pos = 0
    for idx in range(count):
        size = base + (1 if idx < rem else 0)
        chunk = clean_lines[pos : pos + size]
        pos += size
        seg_text = "，".join(chunk)
        motion = SCENE_MOTIONS[idx % len(SCENE_MOTIONS)]
        segments.append(
            {
                "index": idx + 1,
                "text": seg_text,
                "lines": chunk,
                "image_prompt": _build_scene_image_prompt(seg_text, title=title, index=idx + 1),
                "motion": motion,
            }
        )
    return segments


def _escape_ass_text(text: str) -> str:
    return (
        (text or "")
        .replace("\\", r"\\")
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("\r\n", r"\N")
        .replace("\n", r"\N")
    )


def highlight_caption_keywords_ass(line: str) -> str:
    """Highlight high-impact numbers, quoted words, brand/tech terms, or core phrase with ASS gold bold tags."""
    safe = _escape_ass_text((line or "").strip())
    if not safe:
        return ""

    hits = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal hits
        if hits >= 2:
            return match.group(0)
        hits += 1
        return f"{ASS_HIGHLIGHT_OPEN}{match.group(0)}{ASS_HIGHLIGHT_CLOSE}"

    highlighted = _KEYWORD_PATTERN.sub(_repl, safe)
    if hits > 0:
        return highlighted

    # Fallback: lightly emphasize the core 2-4 character span in the middle of the line
    n = len(safe)
    if n <= 4:
        return f"{ASS_HIGHLIGHT_OPEN}{safe}{ASS_HIGHLIGHT_CLOSE}"
    span = min(4, max(2, n // 3))
    start = max(0, (n - span) // 2)
    end = start + span
    return f"{safe[:start]}{ASS_HIGHLIGHT_OPEN}{safe[start:end]}{ASS_HIGHLIGHT_CLOSE}{safe[end:]}"


def _format_banner_title(title: str, max_line_chars: int = 14) -> str:
    cleaned = _escape_ass_text((title or "").strip())
    if not cleaned:
        return ""
    if len(cleaned) <= max_line_chars:
        return cleaned
    return f"{cleaned[:max_line_chars]}\\N{cleaned[max_line_chars : max_line_chars * 2]}"


def wrap_ass_caption_line(line: str, *, max_cjk_units: float = 12.0) -> str:
    """Wrap a long CJK/ASCII caption line into 2 balanced ASS lines joined by \\N without splitting ASCII words."""
    cleaned = re.sub(r"\s+", " ", str(line or "")).strip()
    if not cleaned:
        return ""
    total_w = _visual_cjk_width(cleaned)
    limit = float(max_cjk_units)
    if total_w <= limit + 1e-9:
        return cleaned

    n = len(cleaned)
    prefix_w: list[float] = [0.0] * (n + 1)
    for i, ch in enumerate(cleaned):
        prefix_w[i + 1] = prefix_w[i] + (0.5 if ord(ch) < 128 else 1.0)
    half = total_w / 2.0

    def _is_mid_ascii_word(pos: int) -> bool:
        return (
            0 < pos < n
            and cleaned[pos - 1].isascii()
            and cleaned[pos - 1].isalnum()
            and cleaned[pos].isascii()
            and cleaned[pos].isalnum()
        )

    punct_chars = set("，。！？；：、,!?;:")
    punct_cands: list[int] = []
    space_cands: list[int] = []
    any_cands: list[int] = []
    for pos in range(1, n):
        if _is_mid_ascii_word(pos):
            continue
        lw = prefix_w[pos]
        rw = total_w - lw
        if cleaned[pos - 1] in punct_chars and lw >= total_w * 0.25 and rw >= total_w * 0.20:
            punct_cands.append(pos)
        elif cleaned[pos - 1] == " " or cleaned[pos] == " ":
            space_cands.append(pos)
        any_cands.append(pos)

    if punct_cands:
        split_at = min(punct_cands, key=lambda p: abs(prefix_w[p] - half))
    elif space_cands:
        split_at = min(space_cands, key=lambda p: abs(prefix_w[p] - half))
    elif any_cands:
        split_at = min(any_cands, key=lambda p: abs(prefix_w[p] - half))
    else:
        split_at = n // 2

    left = cleaned[:split_at].strip()
    right = cleaned[split_at:].strip()
    if not left or not right:
        return cleaned
    return f"{left}\\N{right}"


def build_kinetic_ass_from_lines(
    lines: list[str],
    total_duration_s: float,
    *,
    title: str = "",
    width: int = VIDEO_WIDTH,
    height: int = VIDEO_HEIGHT,
    opening_title_duration_s: float = OPENING_TITLE_DURATION_S,
    include_opening_title: bool = True,
    line_timings: list[tuple[float, float, str]] | None = None,
    margin_v: int = 300,
) -> str:
    """Build ASS subtitle file with 2.8s opening art Banner title, kinetic pop-in animation, and gold keyword highlights."""
    timings = line_timings if line_timings else _distribute_line_timings(lines, total_duration_s)
    total = max(float(total_duration_s), 0.5)
    mv = max(80, int(margin_v))
    header = "\n".join(
        [
            "[Script Info]",
            "Title: Social Growth Kinetic Short Video",
            "ScriptType: v4.00+",
            f"PlayResX: {int(width)}",
            f"PlayResY: {int(height)}",
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding",
            "Style: Banner,华文行楷,90,&H0048D1FF,&H00FFFFFF,&H660A0A12,&H660A0A12,"
            "-1,0,0,0,100,100,2,0,3,20,0,5,60,60,360,1",
            f"Style: Kinetic,Microsoft YaHei,60,&H00FFFFFF,&H0048D1FF,&H00000000,&H80000000,"
            f"-1,0,0,0,100,100,1,0,1,4,3,2,72,72,{mv},1",
            f"Style: KineticAccent,Microsoft YaHei,64,&H00FFFFFF,&H0048D1FF,&H00000000,&H80000000,"
            f"-1,0,0,0,100,100,1,0,1,5,3,2,72,72,{mv},1",
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )

    events: list[str] = []
    banner_text = _format_banner_title(title)
    if include_opening_title and banner_text:
        banner_end = min(float(opening_title_duration_s), total)
        banner_fx = r"{\fad(160,360)\fscx114\fscy114\t(0,160,\fscx100\fscy100)}"
        events.append(
            f"Dialogue: 1,0:00:00.00,{_format_ass_timestamp(banner_end)},Banner,,0,0,0,,{banner_fx}{banner_text}"
        )

    for idx, (start, end, line) in enumerate(timings, start=1):
        is_accent = idx == 1 or any(ch in line for ch in ("?", "？", "!", "！"))
        style_name = "KineticAccent" if is_accent else "Kinetic"
        wrapped = wrap_ass_caption_line(line)
        highlighted_parts = [highlight_caption_keywords_ass(part) for part in wrapped.split(r"\N")]
        styled_text = f"{ASS_POP_IN_TAG}{r'\N'.join(highlighted_parts)}"
        events.append(
            f"Dialogue: 0,{_format_ass_timestamp(start)},{_format_ass_timestamp(end)},{style_name},,0,0,0,,{styled_text}"
        )

    return header + "\n" + "\n".join(events) + "\n"


def escape_ffmpeg_subtitle_path(srt_path: Path | str) -> str:
    """Escape Windows drive colons and backslashes for ffmpeg subtitles=/ass= filter (e.g., D\\:/...)."""
    normalized = str(srt_path).replace("\\", "/")
    normalized = normalized.replace(":", "\\:")
    normalized = normalized.replace("'", "\\'")
    return normalized


def build_ffmpeg_video_cmd(
    image_path: Path,
    audio_path: Path,
    srt_path: Path,
    output_mp4: Path,
    *,
    duration_s: float,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Legacy single-image + SRT ffmpeg -y command (kept for SG-41 backward compatibility)."""
    frames = max(int(round(max(float(duration_s), 1.0) * VIDEO_FPS)), VIDEO_FPS)
    escaped_srt = escape_ffmpeg_subtitle_path(srt_path)
    vf = (
        f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},"
        f"zoompan=z='min(zoom+0.0004,1.12)':d={frames}:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={VIDEO_FPS},"
        f"subtitles='{escaped_srt}':force_style='{SUBTITLE_FORCE_STYLE}'"
    )
    return [
        ffmpeg_bin,
        "-y",
        "-loop",
        "1",
        "-i",
        str(image_path),
        "-i",
        str(audio_path),
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(VIDEO_FPS),
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        "-map_metadata",
        "-1",
        "-movflags",
        "+faststart",
        str(output_mp4),
    ]


def _zoompan_expr(motion: str, frames: int) -> str:
    d = max(int(frames), VIDEO_FPS)
    if motion == "zoom_out":
        return (
            f"zoompan=z='max(1.14-0.0005*on,1.0)':d={d}:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={VIDEO_FPS}"
        )
    if motion == "pan_right":
        return (
            f"zoompan=z='1.10':d={d}:"
            f"x='(iw-iw/zoom)*on/{d}':y='ih/2-(ih/zoom/2)':s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={VIDEO_FPS}"
        )
    if motion == "pan_left":
        return (
            f"zoompan=z='1.10':d={d}:"
            f"x='(iw-iw/zoom)*(1-on/{d})':y='ih/2-(ih/zoom/2)':s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={VIDEO_FPS}"
        )
    return (
        f"zoompan=z='min(zoom+0.0005,1.14)':d={d}:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={VIDEO_FPS}"
    )


def build_happywan_endpoints(
    api_url: str = "",
    workspace_id: str = "",
    region: str = "cn-beijing",
) -> tuple[str, str]:
    """Derive Aliyun Bailian HappyWan (submit_url, tasks_base_url) from api_url or workspace_id + region."""
    raw_url = (api_url or "").strip()
    if raw_url and not raw_url.startswith(("REPLACE_", "CHANGE_")):
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme and parsed.netloc:
            submit_url = raw_url.rstrip("/")
            tasks_base_url = f"{parsed.scheme}://{parsed.netloc}/api/v1/tasks"
            return submit_url, tasks_base_url
        return "", ""

    ws = (workspace_id or "").strip()
    if ws and not ws.startswith(("REPLACE_", "CHANGE_")):
        reg = (region or "cn-beijing").strip() or "cn-beijing"
        base = f"https://{ws}.{reg}.maas.aliyuncs.com"
        return (
            f"{base}/api/v1/services/aigc/video-generation/video-synthesis",
            f"{base}/api/v1/tasks",
        )
    return "", ""


def normalize_video_mode(mode: str | None, *, enable_i2v: bool = True) -> str:
    """Validate and normalize video_mode ('opening_i2v' | 'steady_12' | 'full_happywan')."""
    raw = (mode or "").strip().lower()
    if raw:
        if raw not in VIDEO_MODES:
            raise ValueError(f"Unsupported video_mode: {mode!r}. Expected one of {VIDEO_MODES}")
        return raw
    return "opening_i2v" if enable_i2v else "steady_12"


def estimate_video_cost_cny(
    video_mode: str,
    *,
    duration_s: float = 42.0,
    ai_photo_count: int = 8,
) -> float:
    """Estimate single-video synthesis cost in CNY for the selected video_mode."""
    mode = normalize_video_mode(video_mode)
    if mode == "story_broll":
        return 0.10
    if mode == "steady_12":
        return round(int(ai_photo_count) * 0.13 + 0.07, 2)
    if mode == "opening_i2v":
        return round(5 * 0.60 + int(ai_photo_count) * 0.13 + 0.07, 2)
    clamped_dur = min(45.0, max(5.0, float(duration_s)))
    return round(clamped_dur * 0.60 + 0.20, 2)


DEFAULT_BENCHMARK_REDACT_NAMES: tuple[str, ...] = (
    "量子位",
    "机器之心",
    "新智元",
    "数字生命卡兹克",
    "QbitAI",
    "Synced",
)


def strip_benchmark_account_mentions(
    text: str,
    extra_names: list[str] | tuple[str, ...] | None = None,
) -> str:
    """Strip benchmark/source account names and internal project names from titles, lines, and cards."""
    out = str(text or "")
    if not out.strip():
        return ""

    names_set: list[str] = []
    seen: set[str] = set()
    for raw in (*DEFAULT_BENCHMARK_REDACT_NAMES, *(extra_names or ())):
        val = str(raw or "").strip()
        if len(val) >= 2 and val.lower() not in seen:
            seen.add(val.lower())
            names_set.append(val)
    names_set.sort(key=len, reverse=True)

    for name in names_set:
        esc = re.escape(name)
        flags = re.IGNORECASE
        out = re.sub(
            rf"[（(【\[]\s*(?:来源|转载自|转自|源自|Via|via|by)?\s*[：:·]?\s*{esc}\s*[）)】\]]",
            "",
            out,
            flags=flags,
        )
        out = re.sub(rf"据\s*{esc}\s*(?:最新)?(?:报道|消息|称|获悉|披露|透露)", "", out, flags=flags)
        out = re.sub(rf"{esc}\s*(?:最新)?(?:独家)?(?:报道|消息|讯|发布|整理|出品)", "", out, flags=flags)
        out = re.sub(rf"(?:来源|转自|作者|公众号)\s*[：:]\s*{esc}", "", out, flags=flags)
        out = re.sub(rf"\s*[-—–|｜·/]\s*{esc}(?=\s|$|[，。！？,!?])", "", out, flags=flags)
        out = re.sub(rf"@?{esc}", "", out, flags=flags)

    out = re.sub(r"\s{2,}", " ", out)
    out = re.sub(r"\s*[-—–|｜·:：]\s*$", "", out)
    out = re.sub(r"^\s*[，,、\-—–|｜·:：]+\s*", "", out)
    out = re.sub(r"\s+([，。！？；：、,!?])", r"\1", out)
    return out.strip()


def _visual_cjk_width(text: str) -> float:
    width = 0.0
    for ch in str(text or ""):
        width += 0.5 if ord(ch) < 128 else 1.0
    return width


def trim_story_headline_by_visual_width(headline: str, *, max_cjk_units: float = 16.0) -> str:
    """Trim a mixed CJK/ASCII headline by visual CJK width (ASCII=0.5, CJK=1.0) without mid-word cuts."""
    cleaned = re.sub(r"\s+", " ", str(headline or "")).strip()
    cleaned = cleaned.rstrip("，。！？：:,!?;；-—–|｜· ")
    if not cleaned:
        return ""
    limit = float(max_cjk_units)
    if _visual_cjk_width(cleaned) <= limit + 1e-9:
        return cleaned

    acc = 0.0
    cut = 0
    for i, ch in enumerate(cleaned):
        w = 0.5 if ord(ch) < 128 else 1.0
        if acc + w > limit + 1e-9:
            break
        acc += w
        cut = i + 1

    if (
        0 < cut < len(cleaned)
        and cleaned[cut - 1].isascii()
        and cleaned[cut - 1].isalnum()
        and cleaned[cut].isascii()
        and cleaned[cut].isalnum()
    ):
        back = cut
        while back > 0 and cleaned[back - 1].isascii() and cleaned[back - 1].isalnum():
            back -= 1
        if back > 0:
            cut = back

    return cleaned[:cut].rstrip("，。！？：:,!?;；-—–|｜· ")


def _derive_short_headline(title: str, redact_names: list[str] | None = None) -> str:
    """Condense an article title into a punchy headline by visual CJK width without mid-word truncation."""
    cleaned = strip_benchmark_account_mentions(title or "", extra_names=redact_names)
    cleaned = re.sub(r"\s*[-—–|｜]\s*[^\-—–|｜]{1,16}$", "", cleaned).strip()
    cleaned = re.sub(r"[《》【】「」\"'“”]", "", cleaned).rstrip("，。！？,!?")
    if not cleaned:
        return "未来，已来"
    if _visual_cjk_width(cleaned) <= 10.0:
        return cleaned
    parts = [p.strip() for p in re.split(r"[，,：:！？!?]+", cleaned) if p.strip()]
    if parts and 3.5 <= _visual_cjk_width(parts[0]) <= 10.0:
        return parts[0]
    return trim_story_headline_by_visual_width(cleaned, max_cjk_units=10.0) or "未来，已来"


def build_story_script_prompts(title: str, script_text: str, *, lang: str = "zh") -> tuple[str, str]:
    """Build System/User prompts for DeepSeek viral high-retention 4-act 6~8 beat story & B-roll director."""
    clean_title = strip_benchmark_account_mentions(title or "")
    clean_script = strip_benchmark_account_mentions(script_text or "")
    if str(lang or "zh").strip().lower() == "en":
        system_prompt = (
            "You are a viral English short-video director (TikTok / Reels / YouTube Shorts / X Video). "
            "Turn the given topic into a punchy 4-act, 6-to-8-beat spoken script in 100% NATIVE ENGLISH "
            "(STRICTLY ZERO Chinese/CJK characters in short_headline, lines, tweet_text, or time_label).\n"
            "Return valid JSON only:\n"
            '{"short_headline": "AI Exec Sparks Outrage", "beats": [{"index": 1, "lines": ["..."], '
            '"visual_kind": "tweet_card", "video_query": "silicon valley tech office engineers", '
            '"public_figure": "", "tweet": {"author_name": "Tech News Flash", "handle": "@TechNewsFlash", '
            '"tweet_text": "...", "time_label": "Just now · X"}, "image_prompt": "..."}]}\n'
            "Rules:\n"
            "1. short_headline MUST be 3 to 7 punchy English words (<= 38 chars, ZERO Chinese).\n"
            "2. beats MUST have 6 to 8 fast beats (1-2 conversational English sentences per beat, <= 12 words/line).\n"
            "3. Include 2-3 visual_kind: 'tweet_card' beats (with English tweet_text and time_label 'Just now · X') and 'public_video' beats with accurate English video_query.\n"
            "4. NEVER mention third-party source accounts or internal brand names; end with a sharp 2-choice debate question."
        )
        user_prompt = (
            f"Topic Title: {clean_title}\n"
            f"Source Notes:\n{clean_script[:2400]}\n\n"
            "Output strict JSON in 100% natural English (ZERO Chinese characters anywhere)."
        )
        return system_prompt, user_prompt
    system_prompt = (
        "你是拥有多条 10万+ 爆款的视频号科技故事导演兼金牌口播编剧。请将给定科技资讯改写为 4 幕高留存、极度口语化的快节奏短视频分镜脚本：\n"
        "第 1 幕：黄金 3 秒冷开场强钩子（反常识 / 悬念 / 利益切身相关，禁止平铺直叙念新闻标题） → "
        "第 2 幕：制造信息差与悬念（Curiosity Gap，先抛冲突、刻意延迟揭晓答案） → "
        "第 3 幕：真实证据与关键人物 X/Twitter 推文/官方表态反转 → "
        "第 4 幕：情绪落地与二选一强站队评论结尾。\n"
        "严格输出 JSON：\n"
        '{"short_headline": "苹果AI，选了阿里", "beats": [{"index": 1, "lines": ["..."], '
        '"visual_kind": "tweet_card", "video_query": "Tim Cook Apple Keynote stage", '
        '"public_figure": "Tim Cook", "tweet": {"author_name": "Tim Cook", "handle": "@tim_cook", '
        '"tweet_text": "...", "time_label": "刚刚 · X"}, "image_prompt": "..."}]}\n'
        "【强制规则】\n"
        "1. short_headline 必须为 4~9 个字的完整有冲击力短标题（可含一个逗号，绝不截断半个词）；\n"
        "2. beats 数组必须包含 6 到 8 个高节奏故事镜头（每镜仅 1~2 句精炼短口播、约 3~5 秒，单句 <= 16 字），严禁使用“第一/第二/第三”机械提纲体；\n"
        "3. 极度口语化（反书面腔说人话）：严禁“合规是硬门槛”“审批路径最短”“底座”“赋能”等公文书面词，全部改写为面对面聊天的自然口语、反问句与短促转折（如“说白了”“你想想看”“结果呢？”）；\n"
        "4. 【严禁泄露对标账号红线】严禁在 short_headline、口播台词、推文卡或证据卡中提及任何采集来源媒体/对标账号名称（如量子位、机器之心、新智元、数字生命卡兹克、QbitAI、Synced 等）或内部项目名，绝不虚构第三方自媒体账号；\n"
        "5. 【优先 X/Twitter 风格卡片】全片 6~8 镜中安排 2~3 张 visual_kind: \"tweet_card\"（其中第 1 镜优先用当事大佬/官方机构的 X 推文风格爆点卡开场，如 Tim Cook @tim_cook、OpenAI @OpenAI、Alibaba Cloud @AlibabaCloud，提供 {\"author_name\", \"handle\", \"tweet_text\", \"time_label\"}；如需网页报道佐证也可使用 \"evidence_screenshot\"），其余镜头优先 \"public_video\"（给精准英文 video_query）与极少量 1080p 兜底图；末镜强制抛出二选一强站队评论问题拉高评论率；\n"
        "6. 每镜均提供 16:9 中文实景兜底 image_prompt。"
    )
    user_prompt = (
        f"【原始标题】{clean_title}\n"
        f"【原始素材/口播】\n{clean_script[:2400]}\n\n"
        "请严格按 JSON 输出完整的 4~9 字 short_headline 与 6~8 个快节奏故事 beats（第 1 镜黄金 3 秒冷开场强钩子，优先使用当事大佬/官方机构 X/Twitter 风格 tweet_card 开场，全片安排 2~3 张 tweet_card 并可按需辅以 evidence_screenshot，严禁提及任何对标账号名，前 2 镜制造信息差与悬念，全程口语说人话，每镜 1~2 句短口播约 3~5 秒，末镜二选一强站队互动提问）。"
    )
    return system_prompt, user_prompt


_STORY_FALLBACK_QUERIES = (
    "Tim Cook Apple Keynote stage technology",
    "AI data center server room cinematic",
    "smartphone user modern city night",
    "silicon valley tech office engineers",
    "futuristic artificial intelligence robotics lab",
    "global technology conference presentation",
    "modern workspace laptop coding screen",
    "city skyline sunrise futuristic technology",
)


def plan_story_beats_with_deepseek(
    title: str,
    lines: list[str],
    *,
    dry_run: bool = False,
    redact_names: list[str] | None = None,
    lang: str = "zh",
) -> dict[str, Any]:
    """Plan 4-act story beats + short_headline + B-roll video queries + tweet cards (with offline fallback)."""
    is_en = str(lang or "zh").strip().lower() == "en"
    clean_title = strip_benchmark_account_mentions(title or "", extra_names=redact_names)
    if is_en:
        clean_title = _strip_cjk_for_en_video(clean_title, fallback="Global Tech Shift")
    clean_lines = [
        strip_benchmark_account_mentions(line, extra_names=redact_names)
        for line in (lines or [])
        if line and line.strip()
    ]
    if is_en:
        clean_lines = [_strip_cjk_for_en_video(line) for line in clean_lines]
    clean_lines = [line for line in clean_lines if line]
    if not clean_lines:
        clean_lines = [clean_title or ("A major shift is unfolding in tech right now." if is_en else "科技行业迎来关键转折")]
    max_hl_units = 24.0 if is_en else 16.0
    fallback_headline = (
        trim_story_headline_by_visual_width(clean_title, max_cjk_units=max_hl_units) or "Future, Now"
        if is_en
        else _derive_short_headline(clean_title, redact_names=redact_names)
    )
    default_time_label = "Just now · X" if is_en else "刚刚 · X"
    line_joiner = " " if is_en else "，"

    api_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    gw_tok = (os.environ.get("SG_GATEWAY_TOKEN") or "").strip()
    has_real_key = (bool(api_key) and not api_key.startswith(("REPLACE_", "CHANGE_"))) or (
        bool(gw_tok) and not gw_tok.startswith(("REPLACE_", "CHANGE_"))
    )
    if not dry_run and has_real_key:
        try:
            sys_p, usr_p = build_story_script_prompts(
                clean_title,
                (" " if is_en else "。").join(clean_lines),
                lang="en" if is_en else "zh",
            )
            resp = call_deepseek(sys_p, usr_p)
            raw_beats = resp.get("beats") if isinstance(resp, dict) else None
            if isinstance(raw_beats, list) and len(raw_beats) >= 2:
                raw_hl = strip_benchmark_account_mentions(
                    str(resp.get("short_headline") or fallback_headline),
                    extra_names=redact_names,
                )
                if is_en:
                    raw_hl = _strip_cjk_for_en_video(raw_hl, fallback=fallback_headline)
                hl = trim_story_headline_by_visual_width(raw_hl, max_cjk_units=max_hl_units) or fallback_headline
                parsed_beats: list[dict[str, Any]] = []
                for pos, b in enumerate(raw_beats, start=1):
                    if not isinstance(b, dict):
                        continue
                    b_lines = [
                        strip_benchmark_account_mentions(str(x), extra_names=redact_names)
                        for x in (b.get("lines") or [])
                        if str(x).strip()
                    ]
                    if is_en:
                        b_lines = [_strip_cjk_for_en_video(x) for x in b_lines]
                    b_lines = [x for x in b_lines if x]
                    if not b_lines:
                        continue
                    vkind = str(b.get("visual_kind") or "public_video").strip().lower()
                    if vkind not in ("evidence_screenshot", "public_video", "tweet_card", "ai_photo"):
                        vkind = "public_video"
                    raw_tw = b.get("tweet") if isinstance(b.get("tweet"), dict) else None
                    clean_tw: dict[str, Any] | None = None
                    if raw_tw is not None:
                        tw_author = strip_benchmark_account_mentions(
                            str(raw_tw.get("author_name") or ""), extra_names=redact_names
                        ) or "Tech Official"
                        tw_handle = strip_benchmark_account_mentions(
                            str(raw_tw.get("handle") or ""), extra_names=redact_names
                        ) or "@tech_official"
                        tw_text = strip_benchmark_account_mentions(
                            str(raw_tw.get("tweet_text") or ""), extra_names=redact_names
                        ) or line_joiner.join(b_lines)
                        tw_time = strip_benchmark_account_mentions(
                            str(raw_tw.get("time_label") or default_time_label), extra_names=redact_names
                        ) or default_time_label
                        if is_en:
                            tw_author = _strip_cjk_for_en_video(tw_author, fallback="Tech Official")
                            tw_text = _strip_cjk_for_en_video(tw_text, fallback=line_joiner.join(b_lines))
                            tw_time = _strip_cjk_for_en_video(tw_time, fallback=default_time_label)
                        clean_tw = {
                            **raw_tw,
                            "author_name": tw_author,
                            "handle": tw_handle,
                            "tweet_text": tw_text,
                            "time_label": tw_time,
                        }
                    parsed_beats.append(
                        {
                            "index": pos,
                            "lines": b_lines,
                            "text": line_joiner.join(b_lines),
                            "visual_kind": vkind,
                            "video_query": str(b.get("video_query") or _STORY_FALLBACK_QUERIES[(pos - 1) % len(_STORY_FALLBACK_QUERIES)]).strip(),
                            "public_figure": strip_benchmark_account_mentions(
                                str(b.get("public_figure") or ""), extra_names=redact_names
                            ),
                            "tweet": clean_tw,
                            "image_prompt": strip_benchmark_account_mentions(
                                str(b.get("image_prompt") or _build_scene_image_prompt(line_joiner.join(b_lines), title=clean_title, index=pos)),
                                extra_names=redact_names,
                            ),
                        }
                    )
                if len(parsed_beats) >= 2:
                    return {"short_headline": hl, "beats": parsed_beats, "source": "deepseek"}
        except Exception:
            pass

    # Offline / fallback story beat planner (6..8 beats or len(clean_lines))
    target_n = min(8, max(2, len(clean_lines)))
    if len(clean_lines) >= 6:
        target_n = min(8, max(6, len(clean_lines)))
    base, rem = divmod(len(clean_lines), target_n)
    tweet_slots = {1, min(max(3, target_n // 2 + 1), target_n)} if target_n >= 4 else {1}

    beats: list[dict[str, Any]] = []
    pos = 0
    for idx in range(1, target_n + 1):
        size = base + (1 if (idx - 1) < rem else 0)
        chunk = clean_lines[pos : pos + size]
        pos += size
        seg_text = line_joiner.join(chunk)
        is_tweet = idx in tweet_slots
        tweet_obj = (
            {
                "author_name": "Tech News Flash" if idx == 1 else "Industry Observer",
                "handle": "@TechNewsFlash" if idx == 1 else "@IndustryObs",
                "tweet_text": seg_text,
                "time_label": default_time_label,
            }
            if is_tweet
            else None
        )
        beats.append(
            {
                "index": idx,
                "lines": chunk,
                "text": seg_text,
                "visual_kind": "tweet_card" if is_tweet else "public_video",
                "video_query": _STORY_FALLBACK_QUERIES[(idx - 1) % len(_STORY_FALLBACK_QUERIES)],
                "public_figure": "",
                "tweet": tweet_obj,
                "image_prompt": _build_scene_image_prompt(seg_text, title=clean_title, index=idx),
            }
        )
    return {"short_headline": fallback_headline, "beats": beats, "source": "fallback"}


def render_tweet_card_html(
    author_name: str,
    handle: str,
    tweet_text: str,
    *,
    avatar_data_uri: str | None = None,
    time_label: str = "刚刚 · X",
    verified: bool = True,
    redact_names: list[str] | None = None,
    lang: str = "zh",
) -> str:
    """Render 1080x608 (16:9) zero-CDN dark X/Twitter post card with inline SVG verified badge & icons."""
    is_en = str(lang or "zh").strip().lower() == "en"
    clean_author = strip_benchmark_account_mentions(author_name or "", extra_names=redact_names) or "Tech Insider"
    if is_en:
        clean_author = _strip_cjk_for_en_video(clean_author, fallback="Tech Insider")
    safe_author = html_lib.escape(clean_author)
    raw_handle = strip_benchmark_account_mentions(handle or "", extra_names=redact_names) or "@tech_insider"
    if not raw_handle.startswith("@"):
        raw_handle = "@" + raw_handle
    if raw_handle == "@":
        raw_handle = "@tech_insider"
    safe_handle = html_lib.escape(raw_handle)
    clean_text = strip_benchmark_account_mentions(tweet_text or "", extra_names=redact_names)
    if is_en:
        clean_text = _strip_cjk_for_en_video(clean_text, fallback="Breaking tech update")
    safe_text = html_lib.escape(clean_text)
    default_tl = "Just now · X" if is_en else "刚刚 · X"
    clean_time = strip_benchmark_account_mentions(time_label or default_tl, extra_names=redact_names) or default_tl
    if is_en:
        stripped_tl = _strip_cjk_for_en_video(clean_time, fallback=default_tl)
        clean_time = default_tl if (len(stripped_tl) <= 2 or _VIDEO_CJK_RE.search(clean_time)) else stripped_tl
    safe_time = html_lib.escape(clean_time)
    tw_html_lang = "en" if is_en else "zh-CN"
    tw_font = "'Inter', 'Segoe UI', 'Helvetica Neue', Arial, sans-serif" if is_en else "'Microsoft YaHei', 'PingFang SC', 'Segoe UI', sans-serif"
    initial = html_lib.escape(clean_author[:1].upper() or "X")

    if avatar_data_uri and avatar_data_uri.lower().startswith("data:image/"):
        avatar_html = f'<img class="avatar-img" src="{html_lib.escape(avatar_data_uri)}" alt="" />'
    else:
        avatar_html = f'<div class="avatar-fallback">{initial}</div>'

    verified_svg = (
        '<svg class="badge-svg" viewBox="0 0 24 24" width="32" height="32" aria-label="verified">'
        '<circle cx="12" cy="12" r="10" fill="#1D9BF0"/>'
        '<path d="M9.6 16.2L5.8 12.4l1.4-1.4 2.4 2.4 6.2-6.2 1.4 1.4z" fill="#FFFFFF"/>'
        "</svg>"
        if verified
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="{tw_html_lang}">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=608, initial-scale=1.0" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px; height: 608px; overflow: hidden;
    background: radial-gradient(circle at 20% 20%, #161b26 0%, #090b10 75%);
    color: #f7f9f9;
    font-family: {tw_font};
    display: flex; align-items: center; justify-content: center;
  }}
  .card {{
    width: 960px; padding: 44px 52px 36px 52px;
    border-radius: 28px; background: #0f1218;
    border: 1.5px solid rgba(255, 255, 255, 0.14);
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.65);
  }}
  .header {{ display: flex; align-items: center; gap: 20px; margin-bottom: 28px; }}
  .avatar-img {{ width: 84px; height: 84px; border-radius: 50%; object-fit: cover; border: 2px solid rgba(255,255,255,0.2); }}
  .avatar-fallback {{
    width: 84px; height: 84px; border-radius: 50%;
    background: linear-gradient(135deg, #1d9bf0 0%, #2563eb 100%);
    color: #fff; font-size: 40px; font-weight: 900;
    display: flex; align-items: center; justify-content: center;
  }}
  .meta {{ display: flex; flex-direction: column; gap: 4px; }}
  .name-row {{ display: flex; align-items: center; gap: 10px; font-size: 36px; font-weight: 900; color: #fff; }}
  .handle {{ font-size: 26px; color: #8b98a5; }}
  .body {{ font-size: 44px; font-weight: 700; line-height: 1.48; color: #f1f5f9; margin-bottom: 30px; word-break: break-word; }}
  .footer {{
    display: flex; justify-content: space-between; align-items: center;
    padding-top: 22px; border-top: 1px solid rgba(255, 255, 255, 0.12);
    color: #8b98a5; font-size: 24px;
  }}
  .icons {{ display: flex; gap: 36px; align-items: center; }}
</style>
</head>
<body>
  <div class="card">
    <div class="header">
      {avatar_html}
      <div class="meta">
        <div class="name-row"><span>{safe_author}</span>{verified_svg}</div>
        <div class="handle">{safe_handle}</div>
      </div>
    </div>
    <div class="body">{safe_text}</div>
    <div class="footer">
      <span>{safe_time}</span>
      <div class="icons">
        <svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="#8b98a5" stroke-width="2"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg>
        <svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="#8b98a5" stroke-width="2"><polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/></svg>
        <svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="#8b98a5" stroke-width="2"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>
      </div>
    </div>
  </div>
</body>
</html>
"""


def render_story_header_html(
    short_headline: str,
    *,
    style: str | None = None,
    platform: str | None = None,
    lang: str = "zh",
) -> str:
    """Render 1080x1920 transparent-background HTML for story_broll top headline (supports 4 styles, zero CDN)."""
    is_en = str(lang or "zh").strip().lower() == "en"
    fallback_hl = "Future, Now" if is_en else "未来，已来"
    raw_hl = _strip_cjk_for_en_video(short_headline, fallback=fallback_hl) if is_en else (short_headline or fallback_hl)
    clean_hl = trim_story_headline_by_visual_width(raw_hl, max_cjk_units=(24.0 if is_en else 16.0)) or fallback_hl
    if style is not None or platform is not None:
        return render_opening_title_card_html(clean_hl, style=style or "auto", platform=platform, lang=lang)
    vis_width = _visual_cjk_width(re.sub(r"[，,。！？!?\s]+", "", clean_hl))
    if vis_width <= 6.5:
        font_size = 108
    elif vis_width <= 9.5:
        font_size = 92
    else:
        font_size = 78
    safe_hl = html_lib.escape(clean_hl)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=1920, initial-scale=1.0" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px; height: 1920px; background: transparent; overflow: hidden;
    font-family: 'Microsoft YaHei', 'PingFang SC', 'SimHei', sans-serif;
  }}
  .headline {{
    position: absolute; top: 10%; left: 50%; transform: translateX(-50%);
    width: 920px; max-width: 920px; text-align: center;
    font-size: {font_size}px; font-weight: 900; line-height: 1.24; letter-spacing: 3px;
    word-break: keep-all; overflow-wrap: break-word; white-space: normal;
    color: #FFE11A;
    text-shadow: 0 8px 28px rgba(0, 0, 0, 0.85), 0 0 22px rgba(255, 225, 26, 0.28);
  }}
</style>
</head>
<body>
  <div class="headline">{safe_hl}</div>
</body>
</html>
"""


def _render_html_to_png_playwright(
    html_str: str,
    output_png: Path,
    *,
    width: int,
    height: int,
    omit_background: bool = False,
) -> Path | None:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        output_png.parent.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = None
            for channel in ("msedge", "chrome", None):
                try:
                    browser = p.chromium.launch(headless=True, channel=channel) if channel else p.chromium.launch(headless=True)
                    break
                except Exception:
                    continue
            if browser is None:
                return None
            try:
                page = browser.new_page(viewport={"width": width, "height": height})
                page.set_content(html_str, wait_until="load")
                page.screenshot(path=str(output_png), omit_background=omit_background)
            finally:
                browser.close()
        if output_png.is_file() and output_png.stat().st_size > 0:
            return output_png
    except Exception:
        return None
    return None


def render_tweet_card_png(
    author_name: str,
    handle: str,
    tweet_text: str,
    output_png: Path,
    *,
    avatar_data_uri: str | None = None,
    time_label: str = "刚刚 · X",
    verified: bool = True,
    redact_names: list[str] | None = None,
    lang: str = "zh",
    dry_run: bool = False,
) -> Path | None:
    """Render 1080x608 X tweet card PNG via local Playwright."""
    clean_text = strip_benchmark_account_mentions(tweet_text or "", extra_names=redact_names)
    if dry_run or not clean_text:
        return None
    html_str = render_tweet_card_html(
        author_name,
        handle,
        clean_text,
        avatar_data_uri=avatar_data_uri,
        time_label=time_label,
        verified=verified,
        redact_names=redact_names,
        lang=lang,
    )
    return _render_html_to_png_playwright(html_str, output_png, width=1080, height=608, omit_background=False)


def render_story_header_png(
    short_headline: str,
    output_png: Path,
    *,
    style: str | None = None,
    platform: str | None = None,
    lang: str = "zh",
    dry_run: bool = False,
) -> Path | None:
    """Render 1080x1920 transparent story header PNG via local Playwright."""
    if dry_run or not (short_headline or "").strip():
        return None
    html_str = render_story_header_html(short_headline, style=style, platform=platform, lang=lang)
    return _render_html_to_png_playwright(html_str, output_png, width=VIDEO_WIDTH, height=VIDEO_HEIGHT, omit_background=True)


def build_bailian_tts_request(
    text: str,
    *,
    model: str = DEFAULT_BAILIAN_TTS_MODEL,
    voice: str = DEFAULT_BAILIAN_TTS_VOICE,
    workspace_id: str = "",
    region: str = "cn-beijing",
    rate: float = 1.06,
) -> tuple[str, dict[str, Any]]:
    """Build Aliyun Bailian human-like TTS endpoint URL and payload (cosyvoice-v2 or qwen3-tts-flash)."""
    clean_model = (model or DEFAULT_BAILIAN_TTS_MODEL).strip() or DEFAULT_BAILIAN_TTS_MODEL
    clean_ws = (workspace_id or "").strip()
    clean_reg = (region or "cn-beijing").strip() or "cn-beijing"
    if not clean_ws or clean_ws.startswith(("REPLACE_", "CHANGE_")):
        return "", {}
    base = f"https://{clean_ws}.{clean_reg}.maas.aliyuncs.com"
    if clean_model.lower().startswith("qwen"):
        url = f"{base}/api/v1/services/aigc/multimodal-generation/generation"
        payload: dict[str, Any] = {
            "model": clean_model,
            "input": {
                "text": text,
                "voice": (voice or "").strip() or "Ethan",
            },
        }
        return url, payload

    url = f"{base}/api/v1/services/audio/tts/SpeechSynthesizer"
    payload = {
        "model": clean_model,
        "input": {
            "text": text,
            "voice": (voice or "").strip() or DEFAULT_BAILIAN_TTS_VOICE,
        },
        "parameters": {
            "format": "mp3",
            "sample_rate": 22050,
            "volume": 55,
            "rate": float(rate),
            "pitch": 1.0,
        },
    }
    return url, payload


def synthesize_bailian_tts_lines(
    lines: list[str],
    output_mp3: Path,
    *,
    dry_run: bool = False,
    timeout: int = 25,
) -> dict[str, Any]:
    """Synthesize line-by-line human-like voiceover via Aliyun Bailian TTS + ffprobe/ffmpeg concat."""
    clean_lines = [line.strip() for line in (lines or []) if line and line.strip()]
    if dry_run or not clean_lines:
        return {"ok": False, "skipped": True, "reason": "dry_run_or_empty_lines"}

    workspace_id = (os.environ.get("HAPPYWAN_WORKSPACE_ID") or "").strip()
    region = (os.environ.get("HAPPYWAN_REGION") or "cn-beijing").strip() or "cn-beijing"
    api_key = ""
    for cand in (
        (os.environ.get("VIDEO_GEN_API_KEY") or "").strip(),
        (os.environ.get("DASHSCOPE_API_KEY") or "").strip(),
    ):
        if cand and not cand.startswith(("REPLACE_", "CHANGE_")):
            api_key = cand
            break
    if not api_key or not workspace_id or workspace_id.startswith(("REPLACE_", "CHANGE_")):
        return {"ok": False, "skipped": True, "reason": "bailian_tts_not_configured"}

    model = (os.environ.get("TTS_MODEL") or DEFAULT_BAILIAN_TTS_MODEL).strip() or DEFAULT_BAILIAN_TTS_MODEL
    default_v = "Ethan" if model.lower().startswith("qwen") else DEFAULT_BAILIAN_TTS_VOICE
    voice = (os.environ.get("TTS_VOICE") or default_v).strip() or default_v

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return {"ok": False, "error": "ffmpeg not found for TTS concat"}

    parts_dir = output_mp3.parent / "_tts_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    part_files: list[Path] = []
    sentence_timings: list[dict[str, Any]] = []
    cursor_s = 0.0
    try:
        for idx, line in enumerate(clean_lines, start=1):
            tts_text = line if line[-1] in "。！？!?" else f"{line}。"
            url, payload = build_bailian_tts_request(
                tts_text,
                model=model,
                voice=voice,
                workspace_id=workspace_id,
                region=region,
            )
            if not url:
                return {"ok": False, "skipped": True, "reason": "invalid_bailian_tts_url"}

            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
                ct = ""
                if hasattr(resp, "headers") and resp.headers is not None:
                    ct = str(resp.headers.get("Content-Type") or "").lower()

            part_path = parts_dir / f"line_{idx:03d}.mp3"
            if "audio/" in ct or raw_bytes[:3] in (b"ID3", b"\xff\xfb", b"\xff\xf3") or raw_bytes[:4] == b"RIFF":
                if raw_bytes[:4] == b"RIFF":
                    part_path = parts_dir / f"line_{idx:03d}.wav"
                part_path.write_bytes(raw_bytes)
            else:
                data = json.loads(raw_bytes.decode("utf-8"))
                out_obj = data.get("output") if isinstance(data, dict) else {}
                audio_obj = out_obj.get("audio") if isinstance(out_obj, dict) else {}
                audio_url = str((audio_obj.get("url") if isinstance(audio_obj, dict) else "") or "").strip()
                audio_b64 = str((audio_obj.get("data") if isinstance(audio_obj, dict) else "") or "").strip()
                if audio_url:
                    if audio_url.lower().split("?", 1)[0].endswith(".wav"):
                        part_path = parts_dir / f"line_{idx:03d}.wav"
                    with urllib.request.urlopen(urllib.request.Request(audio_url, method="GET"), timeout=timeout) as a_resp:
                        part_path.write_bytes(a_resp.read())
                elif audio_b64:
                    part_path.write_bytes(base64.b64decode(audio_b64))
                else:
                    return {"ok": False, "error": f"Bailian TTS returned no audio for line {idx}"}

            if not part_path.is_file() or part_path.stat().st_size == 0:
                return {"ok": False, "error": f"Empty TTS audio for line {idx}"}

            dur_i = _probe_audio_duration(part_path, line)
            sentence_timings.append(
                {
                    "start_s": round(cursor_s, 3),
                    "end_s": round(cursor_s + dur_i, 3),
                    "text": line,
                }
            )
            cursor_s += dur_i
            part_files.append(part_path)

        # Concatenate all parts with uniform 24000Hz mono MP3 encoding to eliminate clicks/pops
        concat_inputs: list[str] = []
        filter_in = []
        for i, pf in enumerate(part_files):
            concat_inputs.extend(["-i", str(pf)])
            filter_in.append(f"[{i}:a]")
        fc = f"{''.join(filter_in)}concat=n={len(part_files)}:v=0:a=1[aout]"
        output_mp3.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            ffmpeg_bin,
            "-y",
            *concat_inputs,
            "-filter_complex",
            fc,
            "-map",
            "[aout]",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            str(output_mp3),
        ]
        subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90, check=True)
        total_s = _probe_audio_duration(output_mp3, "。".join(clean_lines))
        return {
            "ok": True,
            "provider": "bailian_tts",
            "model": model,
            "voice": voice,
            "duration_s": round(max(total_s, cursor_s), 3),
            "sentence_timings": sentence_timings,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _is_safe_public_http_or_https_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        pass
    return True


def render_real_evidence_card_html(
    headline: str,
    lead_quote: str,
    *,
    source_name: str = "",
    source_url: str = "",
    published_date: str = "",
    redact_names: list[str] | None = None,
) -> str:
    """Render 1080x608 (16:9) zero-CDN realistic news/browser evidence card with yellow highlighter."""
    host = ""
    if source_url:
        try:
            raw_host = (urllib.parse.urlparse(source_url).hostname or "").strip()
            if raw_host and strip_benchmark_account_mentions(raw_host, extra_names=redact_names) == raw_host:
                host = raw_host
        except Exception:
            host = ""
    clean_source = strip_benchmark_account_mentions(source_name or "", extra_names=redact_names)
    clean_headline = strip_benchmark_account_mentions(headline or "", extra_names=redact_names)
    clean_quote = strip_benchmark_account_mentions(lead_quote or clean_headline, extra_names=redact_names)
    addr_text = host or clean_source or "news.public-report"
    safe_addr = html_lib.escape(addr_text)
    safe_source = html_lib.escape((clean_source or host or "公开报道").strip())
    safe_date = html_lib.escape((published_date or "").strip())
    safe_headline = html_lib.escape(clean_headline[:60])
    safe_quote = html_lib.escape((clean_quote or clean_headline)[:110])
    date_html = f'<span class="pub-date">{safe_date}</span>' if safe_date else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=1080, height=608, initial-scale=1.0" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1080px; height: 608px; overflow: hidden;
    background: #e9ecf2; color: #111827;
    font-family: 'Microsoft YaHei', 'PingFang SC', 'Segoe UI', sans-serif;
  }}
  .browser {{
    width: 1020px; height: 556px; margin: 26px auto 0 auto;
    background: #ffffff; border-radius: 18px; overflow: hidden;
    border: 1.5px solid #cbd5e1;
    box-shadow: 0 20px 50px rgba(15, 23, 42, 0.22);
    display: flex; flex-direction: column;
  }}
  .chrome {{
    height: 54px; background: #f1f5f9; border-bottom: 1px solid #e2e8f0;
    display: flex; align-items: center; padding: 0 20px; gap: 14px;
  }}
  .dots {{ display: flex; gap: 8px; }}
  .dot {{ width: 13px; height: 13px; border-radius: 50%; background: #cbd5e1; }}
  .dot.r {{ background: #f87171; }} .dot.y {{ background: #fbbf24; }} .dot.g {{ background: #4ade80; }}
  .addr {{
    flex: 1; height: 34px; background: #ffffff; border: 1px solid #cbd5e1;
    border-radius: 999px; padding: 0 16px; display: flex; align-items: center; gap: 8px;
    font-size: 20px; color: #334155; font-weight: 600;
  }}
  .article {{ flex: 1; padding: 34px 48px 24px 48px; display: flex; flex-direction: column; justify-content: space-between; }}
  .meta {{
    display: flex; align-items: center; gap: 18px;
    font-size: 22px; font-weight: 700; color: #475569; margin-bottom: 16px;
  }}
  .pub-date {{ color: #64748b; font-weight: 600; }}
  .headline {{ font-size: 42px; font-weight: 900; line-height: 1.32; color: #0f172a; margin-bottom: 24px; }}
  .quote {{ font-size: 36px; font-weight: 700; line-height: 1.58; color: #1e293b; }}
  .hl {{
    background: linear-gradient(180deg, transparent 14%, #fde047 14%, #fde047 92%, transparent 92%);
    padding: 3px 8px; border-radius: 5px;
  }}
  .credit {{
    margin-top: 20px; padding-top: 14px; border-top: 1px solid #e2e8f0;
    font-size: 20px; color: #64748b; text-align: right;
  }}
</style>
</head>
<body>
  <div class="browser">
    <div class="chrome">
      <div class="dots"><span class="dot r"></span><span class="dot y"></span><span class="dot g"></span></div>
      <div class="addr">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="#16a34a" stroke-width="2.5"><rect x="5" y="11" width="14" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>
        <span>{safe_addr}</span>
      </div>
    </div>
    <div class="article">
      <div>
        <div class="meta"><span>{safe_source}</span>{date_html}</div>
        <div class="headline">{safe_headline}</div>
        <div class="quote"><span class="hl">{safe_quote}</span></div>
      </div>
      <div class="credit">资料来源：公开报道</div>
    </div>
  </div>
</body>
</html>
"""


def capture_real_evidence_screenshot(
    output_png: Path,
    *,
    source_url: str = "",
    headline: str = "",
    lead_quote: str = "",
    source_name: str = "",
    published_date: str = "",
    redact_names: list[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Capture a 1080x608 live webpage screenshot (SSRF-safe) or fallback to realistic evidence card PNG."""
    if dry_run:
        return {"ok": False, "skipped": True, "reason": "dry_run"}

    # 1. Try live webpage capture via Playwright if source_url is a valid public HTTP(S) URL (skip benchmark hosts)
    clean_url = (source_url or "").strip()
    host_clean = True
    if clean_url:
        try:
            raw_host = (urllib.parse.urlparse(clean_url).hostname or "").strip()
            if raw_host and strip_benchmark_account_mentions(raw_host, extra_names=redact_names) != raw_host:
                host_clean = False
        except Exception:
            host_clean = False
    if clean_url and host_clean and _is_safe_public_http_or_https_url(clean_url):
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

            output_png.parent.mkdir(parents=True, exist_ok=True)
            with sync_playwright() as p:
                browser = None
                for channel in ("msedge", "chrome", None):
                    try:
                        browser = p.chromium.launch(headless=True, channel=channel) if channel else p.chromium.launch(headless=True)
                        break
                    except Exception:
                        continue
                if browser is not None:
                    try:
                        page = browser.new_page(viewport={"width": 1080, "height": 608})
                        page.goto(clean_url, wait_until="domcontentloaded", timeout=15000)
                        page.wait_for_timeout(1200)
                        page.add_style_tag(
                            content=(
                                "[class*='modal'],[class*='popup'],[class*='dialog'],[class*='mask'],"
                                "[class*='login'],[class*='banner']{display:none!important;}"
                            )
                        )
                        page.screenshot(path=str(output_png))
                    finally:
                        browser.close()
            if output_png.is_file() and output_png.stat().st_size > 15 * 1024:
                return {"ok": True, "kind": "live_webpage", "path": str(output_png)}
        except Exception:
            pass

    # 2. Fallback to high-fidelity real evidence news card based on actual source metadata (zero benchmark leak)
    card_html = render_real_evidence_card_html(
        headline=headline,
        lead_quote=lead_quote,
        source_name=source_name,
        source_url=clean_url,
        published_date=published_date,
        redact_names=redact_names,
    )
    rendered = _render_html_to_png_playwright(card_html, output_png, width=1080, height=608, omit_background=False)
    if rendered is not None and rendered.is_file():
        return {"ok": True, "kind": "evidence_card", "path": str(rendered)}
    return {"ok": False, "error": "Failed to capture live webpage or render evidence card"}


def _load_bundle_source_metadata(bundle_dir: Path) -> dict[str, Any]:
    src_path = bundle_dir / "source" / "article.json"
    if not src_path.is_file():
        return {}
    try:
        obj = json.loads(src_path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            return {}
        source_account = str(obj.get("source_account") or obj.get("account") or "").strip()
        project_name = str(obj.get("project_name") or "").strip()
        redact_names = [x for x in (source_account, project_name) if x]
        body_text = str(obj.get("content") or obj.get("body") or obj.get("summary") or "").strip()
        first_para = ""
        for para in re.split(r"[\r\n]+", body_text):
            p = strip_benchmark_account_mentions(para.strip(), extra_names=redact_names)
            if len(p) >= 12:
                first_para = p[:110]
                break
        return {
            "url": str(obj.get("url") or obj.get("source_url") or "").strip(),
            "source_name": "",
            "redact_names": redact_names,
            "published_date": str(obj.get("published_date") or obj.get("date") or "").strip(),
            "title": strip_benchmark_account_mentions(str(obj.get("title") or "").strip(), extra_names=redact_names),
            "lead_quote": first_para,
        }
    except Exception:
        return {}


def build_ytdlp_search_cmd(
    query: str,
    *,
    yt_dlp_bin: list[str],
    has_node: bool = False,
) -> list[str]:
    """Build yt-dlp ytsearch1 command with optional --js-runtimes node and permissive 720p MP4 format selector."""
    cmd = list(yt_dlp_bin)
    if has_node:
        cmd.extend(["--js-runtimes", "node"])
    cmd.extend(
        [
            "-f",
            "bv[height<=720][ext=mp4]/b[height<=720]/bv[height<=720]/b",
            "-g",
            "--no-playlist",
            f"ytsearch1:{query}",
        ]
    )
    return cmd


def _cut_remote_video_16x9(
    stream_url: str,
    output_mp4: Path,
    *,
    clip_duration_s: float = 6.0,
    seek_s: float = 0.0,
    ffmpeg_bin: str = "ffmpeg",
) -> bool:
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "3",
    ]
    if seek_s > 0:
        cmd.extend(["-ss", f"{seek_s:.1f}"])
    cmd.extend(
        [
            "-i",
            stream_url,
            "-t",
            f"{max(2.0, float(clip_duration_s)):.2f}",
            "-an",
            "-vf",
            "scale=1080:608:force_original_aspect_ratio=increase,crop=1080:608,fps=30",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(output_mp4),
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45, check=False)
    return proc.returncode == 0 and output_mp4.is_file() and output_mp4.stat().st_size > 1024


def build_vlm_endpoint_url(
    workspace_id: str = "",
    region: str = "cn-beijing",
    explicit_url: str = "",
) -> str:
    """Derive Aliyun Bailian OpenAI-compatible VLM chat/completions endpoint URL."""
    raw_url = (explicit_url or "").strip()
    if raw_url and not raw_url.startswith(("REPLACE_", "CHANGE_")):
        return raw_url
    ws = (workspace_id or "").strip()
    if ws and not ws.startswith(("REPLACE_", "CHANGE_")):
        reg = (region or "cn-beijing").strip() or "cn-beijing"
        return f"https://{ws}.{reg}.maas.aliyuncs.com/compatible-mode/v1/chat/completions"
    return ""


def parse_vlm_score_response(content: str) -> tuple[int, str]:
    """Parse VLM JSON score (clamped 0..10) and reason from raw JSON or markdown code fence."""
    raw = (content or "").strip()
    if not raw:
        return 0, "parse_failed"
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL | re.IGNORECASE)
    candidate = fenced.group(1) if fenced else raw
    if not candidate.startswith("{"):
        brace = re.search(r"\{.*\}", candidate, flags=re.DOTALL)
        if brace:
            candidate = brace.group(0)
    try:
        obj = json.loads(candidate)
        if not isinstance(obj, dict) or "score" not in obj:
            return 0, "parse_failed"
        score_val = int(round(float(obj["score"])))
        clamped = max(0, min(10, score_val))
        reason = str(obj.get("reason") or "").strip()
        return clamped, reason
    except Exception:
        return 0, "parse_failed"


def score_frame_relevance_with_vlm(
    frame_png: Path,
    beat_text: str,
    *,
    dry_run: bool = False,
    timeout: int = 25,
) -> dict[str, Any]:
    """Score a candidate video frame (0-10) for clarity and relevance to beat_text via Aliyun qwen3-vl-plus."""
    if dry_run or not (beat_text or "").strip():
        return {"ok": False, "skipped": True, "score": 7, "reason": "vlm_skipped"}

    endpoint = build_vlm_endpoint_url(
        workspace_id=os.environ.get("HAPPYWAN_WORKSPACE_ID", ""),
        region=os.environ.get("HAPPYWAN_REGION", "cn-beijing"),
        explicit_url=os.environ.get("VLM_API_URL", ""),
    )
    api_key = ""
    for cand in (
        (os.environ.get("VIDEO_GEN_API_KEY") or "").strip(),
        (os.environ.get("DASHSCOPE_API_KEY") or "").strip(),
    ):
        if cand and not cand.startswith(("REPLACE_", "CHANGE_")):
            api_key = cand
            break
    if not endpoint or not api_key:
        return {"ok": False, "skipped": True, "score": 7, "reason": "vlm_skipped"}

    vlm_model = (os.environ.get("VLM_MODEL") or DEFAULT_VLM_MODEL).strip() or DEFAULT_VLM_MODEL
    try:
        if not frame_png.is_file() or frame_png.stat().st_size == 0:
            return {"ok": False, "skipped": True, "score": 7, "reason": "frame_missing"}
        frame_uri = _file_to_lowercase_image_data_uri(frame_png)
        prompt = (
            "你是严谨的短视频画面质检员。请根据当前口播文案，对这张候选视频截图打 1~10 分，严格返回 JSON："
            '{"score": 1-10, "reason": "简短中文理由"}。\n'
            "严厉扣分项（直接打 1~4 分）：黑屏/白屏、严重模糊或转场过渡帧、满屏杂乱丑字幕/水印、或画面与口播内容明显无关。\n"
            f"当前口播文案：{beat_text.strip()[:160]}"
        )
        payload = {
            "model": vlm_model,
            "temperature": 0.1,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": frame_uri}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "")
        score, reason = parse_vlm_score_response(content)
        return {"ok": True, "skipped": False, "score": score, "reason": reason, "model": vlm_model}
    except Exception as exc:
        return {"ok": False, "skipped": True, "score": 7, "reason": f"vlm_error: {exc}"}


def _extract_remote_thumbnail_frame(
    stream_url: str,
    frame_png: Path,
    *,
    seek_s: float,
    ffmpeg_bin: str = "ffmpeg",
) -> bool:
    frame_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-reconnect",
        "1",
        "-reconnect_streamed",
        "1",
        "-reconnect_delay_max",
        "3",
        "-ss",
        f"{max(0.0, float(seek_s)):.1f}",
        "-i",
        stream_url,
        "-vf",
        "scale=480:-1",
        "-frames:v",
        "1",
        str(frame_png),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, check=False)
    return proc.returncode == 0 and frame_png.is_file() and frame_png.stat().st_size > 256


def fetch_public_video_clip(
    query: str,
    output_mp4: Path,
    *,
    clip_duration_s: float = 6.0,
    beat_text: str = "",
    dry_run: bool = False,
    min_vlm_score: int = VLM_MIN_PASS_SCORE,
) -> dict[str, Any]:
    """3-tier public B-roll fetcher with optional 3-timestamp qwen3-vl-plus frame QC."""
    clean_q = (query or "").strip()
    if dry_run or not clean_q:
        return {"ok": False, "skipped": True, "reason": "dry_run_or_empty_query"}

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return {"ok": False, "error": "ffmpeg not found"}

    # Tier 1: Pexels Video API (free, royalty-free landscape clips)
    pexels_key = (os.environ.get("PEXELS_API_KEY") or "").strip()
    if pexels_key and not pexels_key.startswith(("REPLACE_", "CHANGE_")):
        try:
            url = (
                "https://api.pexels.com/videos/search?"
                + urllib.parse.urlencode({"query": clean_q, "orientation": "landscape", "per_page": 3})
            )
            req = urllib.request.Request(
                url,
                headers={"Authorization": pexels_key, "User-Agent": "SocialGrowthBot/1.0"},
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for vid in (data.get("videos") or []):
                vfiles = sorted(
                    [f for f in (vid.get("video_files") or []) if f.get("file_type") == "video/mp4" and f.get("link")],
                    key=lambda f: abs(int(f.get("height") or 720) - 720),
                )
                for vf in vfiles:
                    link = str(vf.get("link") or "").strip()
                    if _is_safe_public_https_url(link) and _cut_remote_video_16x9(
                        link, output_mp4, clip_duration_s=clip_duration_s, seek_s=0.0, ffmpeg_bin=ffmpeg_bin
                    ):
                        return {"ok": True, "source": "pexels", "video_mp4": str(output_mp4), "query": clean_q}
        except Exception:
            pass

    # Tier 2: yt-dlp public keynote / tech news clip + 3-timestamp VLM visual QC
    yt_dlp_bin = shutil.which("yt-dlp")
    yt_cmd_prefix = [yt_dlp_bin] if yt_dlp_bin else [sys.executable, "-m", "yt_dlp"]
    has_node = bool(shutil.which("node"))
    try:
        proc = subprocess.run(
            build_ytdlp_search_cmd(clean_q, yt_dlp_bin=yt_cmd_prefix, has_node=has_node),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            check=False,
        )
        stream_url = ""
        for line in (proc.stdout or "").splitlines():
            cand = line.strip()
            if cand.startswith(("http://", "https://")):
                stream_url = cand
                break
        if stream_url:
            best_ss = 12.0
            best_score: int | None = None
            best_reason = ""
            vlm_used = False

            vlm_ready = bool(
                (beat_text or "").strip()
                and build_vlm_endpoint_url(
                    workspace_id=os.environ.get("HAPPYWAN_WORKSPACE_ID", ""),
                    region=os.environ.get("HAPPYWAN_REGION", "cn-beijing"),
                    explicit_url=os.environ.get("VLM_API_URL", ""),
                )
                and any(
                    k and not k.startswith(("REPLACE_", "CHANGE_"))
                    for k in (
                        (os.environ.get("VIDEO_GEN_API_KEY") or "").strip(),
                        (os.environ.get("DASHSCOPE_API_KEY") or "").strip(),
                    )
                )
            )
            if vlm_ready:
                qc_dir = output_mp4.parent / "_vlm_qc"
                for cand_ss in (12, 32, 58):
                    thumb_png = qc_dir / f"{output_mp4.stem}_ss{cand_ss}.png"
                    if not _extract_remote_thumbnail_frame(stream_url, thumb_png, seek_s=cand_ss, ffmpeg_bin=ffmpeg_bin):
                        continue
                    qc_res = score_frame_relevance_with_vlm(thumb_png, beat_text, dry_run=False)
                    if qc_res.get("skipped"):
                        break
                    vlm_used = True
                    sc = int(qc_res.get("score") or 0)
                    rsn = str(qc_res.get("reason") or "")
                    if best_score is None or sc > best_score:
                        best_score = sc
                        best_ss = float(cand_ss)
                        best_reason = rsn
                    if sc >= 8:
                        break
                if vlm_used and best_score is not None and best_score < int(min_vlm_score):
                    return {
                        "ok": False,
                        "rejected_by_vlm": True,
                        "best_score": best_score,
                        "reason": best_reason,
                        "query": clean_q,
                    }

            if _cut_remote_video_16x9(
                stream_url, output_mp4, clip_duration_s=clip_duration_s, seek_s=best_ss, ffmpeg_bin=ffmpeg_bin
            ) or _cut_remote_video_16x9(
                stream_url, output_mp4, clip_duration_s=clip_duration_s, seek_s=0.0, ffmpeg_bin=ffmpeg_bin
            ):
                return {
                    "ok": True,
                    "source": "yt_dlp",
                    "video_mp4": str(output_mp4),
                    "query": clean_q,
                    "vlm_score": best_score,
                    "selected_ss": best_ss,
                }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    return {"ok": False, "error": f"No public video found for query: {clean_q}"}


def build_story_letterbox_ffmpeg_cmd(
    media_items: list[Path],
    audio_mp3: Path,
    subtitles_ass: Path,
    output_mp4: Path,
    *,
    duration_s: float,
    scene_durations: list[float] | None = None,
    fade_s: float = 0.30,
    header_png: Path | None = None,
    bgm_wav: Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build 3-band black-letterbox 1080x1920 cinema ffmpeg command (1080x608 center + top yellow header + bottom ASS)."""
    items = [Path(p) for p in (media_items or [])]
    if not items:
        raise ValueError("media_items must not be empty")

    total = max(float(duration_s), 1.0)
    escaped_ass = escape_ffmpeg_subtitle_path(subtitles_ass)
    n = len(items)
    cmd: list[str] = [ffmpeg_bin, "-y"]
    filter_parts: list[str] = []

    if n == 1:
        is_mp4 = items[0].suffix.lower() == ".mp4"
        if is_mp4:
            cmd.extend(["-i", str(items[0]), "-i", str(audio_mp3)])
            filter_parts.append(
                f"[0:v]tpad=stop_mode=clone:stop_duration=4,trim=duration={total:.3f},setpts=PTS-STARTPTS,"
                f"scale=1080:608:force_original_aspect_ratio=increase,crop=1080:608,setsar=1,fps={VIDEO_FPS},format=yuv420p[mid]"
            )
        else:
            cmd.extend(["-loop", "1", "-t", f"{total:.3f}", "-i", str(items[0]), "-i", str(audio_mp3)])
            filter_parts.append(
                f"[0:v]scale=1080:608:force_original_aspect_ratio=increase,crop=1080:608,setsar=1,fps={VIDEO_FPS},format=yuv420p[mid]"
            )
    else:
        use_var_durs = (
            scene_durations is not None
            and len(scene_durations) == n
            and all(float(d) > 0 for d in scene_durations)
        )
        in_durs: list[float] = []
        if use_var_durs:
            durs = [float(d) for d in scene_durations]  # type: ignore[union-attr]
            fade = max(0.1, min(float(fade_s), min(durs) * 0.45))
            for idx, (p, dur) in enumerate(zip(items, durs)):
                in_dur = dur + (fade if idx < n - 1 else 0.0)
                in_durs.append(in_dur)
                if p.suffix.lower() == ".mp4":
                    cmd.extend(["-i", str(p)])
                else:
                    cmd.extend(["-loop", "1", "-t", f"{in_dur:.3f}", "-i", str(p)])
        else:
            fade = max(0.1, min(float(fade_s), total / (n * 2.5)))
            seg_dur = (total + fade * (n - 1)) / n
            durs = [seg_dur - fade] * (n - 1) + [seg_dur]
            for p in items:
                in_durs.append(seg_dur)
                if p.suffix.lower() == ".mp4":
                    cmd.extend(["-i", str(p)])
                else:
                    cmd.extend(["-loop", "1", "-t", f"{seg_dur:.2f}", "-i", str(p)])
        cmd.extend(["-i", str(audio_mp3)])

        for idx, (p, in_dur) in enumerate(zip(items, in_durs)):
            if p.suffix.lower() == ".mp4":
                filter_parts.append(
                    f"[{idx}:v]tpad=stop_mode=clone:stop_duration=4,trim=duration={in_dur:.3f},setpts=PTS-STARTPTS,"
                    f"scale=1080:608:force_original_aspect_ratio=increase,crop=1080:608,setsar=1,fps={VIDEO_FPS},format=yuv420p[v{idx}]"
                )
            else:
                filter_parts.append(
                    f"[{idx}:v]scale=1080:608:force_original_aspect_ratio=increase,crop=1080:608,setsar=1,fps={VIDEO_FPS},format=yuv420p[v{idx}]"
                )

        prev_label = "v0"
        cum_offset = 0.0
        for idx in range(1, n):
            cum_offset += durs[idx - 1]
            offset = max(0.1, cum_offset)
            transition = SCENE_TRANSITIONS[(idx - 1) % len(SCENE_TRANSITIONS)]
            out_label = "mid" if idx == n - 1 else f"xf{idx}"
            filter_parts.append(
                f"[{prev_label}][v{idx}]xfade=transition={transition}:duration={fade:.2f}:offset={offset:.3f}[{out_label}]"
            )
            prev_label = out_label

    filter_parts.append("[mid]pad=1080:1920:0:600:black[padded]")

    next_input_idx = n + 1
    if header_png is not None:
        hdr_idx = next_input_idx
        next_input_idx += 1
        cmd.extend(["-loop", "1", "-i", str(header_png)])
        filter_parts.append(f"[padded]ass='{escaped_ass}'[vsub]")
        filter_parts.append(f"[vsub][{hdr_idx}:v]overlay=0:0[vout]")
    else:
        filter_parts.append(f"[padded]ass='{escaped_ass}'[vout]")

    audio_map = f"{n}:a"
    if bgm_wav is not None:
        bgm_idx = next_input_idx
        next_input_idx += 1
        cmd.extend(["-stream_loop", "-1", "-i", str(bgm_wav)])
        filter_parts.append(
            f"[{n}:a]asplit=2[va_main][va_sc];"
            f"[{bgm_idx}:a]volume=0.20[vb_raw];"
            f"[vb_raw][va_sc]sidechaincompress=threshold=0.03:ratio=6:attack=25:release=320[vb_duck];"
            f"[va_main][vb_duck]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        audio_map = "[aout]"

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[vout]",
            "-map",
            audio_map,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(VIDEO_FPS),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-map_metadata",
            "-1",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]
    )
    return cmd


def build_full_happywan_prompt(title: str, lines: list[str]) -> str:
    """Build cohesive Chinese cinematic shot-progression prompt for full-length HappyWan video."""
    clean_title = (title or "").strip()
    clean_lines = [line.strip() for line in (lines or []) if line and line.strip()]
    digest = "；".join(clean_lines[:8])[:220]
    return (
        f"电影级 9:16 竖屏连贯短视频大片，主题「{clean_title}」。"
        f"画面按剧情节奏自然推进与平滑转场，依次具象展现：{digest}。"
        "人物神态自然微动、真实电影感冷暖光影与浅景深、场景自然衔接流畅，"
        "画面干净无任何文字、字幕、Logo和水印。"
    )


def build_happywan_i2v_payload(
    model: str,
    motion_prompt: str,
    first_frame_data_uri: str,
    *,
    duration: int = 5,
    ratio: str = "9:16",
    resolution: str = "720P",
    audio: bool = False,
) -> dict[str, Any]:
    """Build Aliyun Bailian HappyWan I2V video-synthesis request payload (using first_frame)."""
    return {
        "model": (model or "").strip() or "happywan",
        "input": {
            "prompt": motion_prompt,
            "media": [
                {"type": "first_frame", "url": first_frame_data_uri},
            ],
        },
        "parameters": {
            "resolution": resolution,
            "duration": int(duration),
            "ratio": ratio,
            "audio": bool(audio),
        },
    }


def is_happywan_provider(
    model: str,
    api_url: str = "",
    workspace_id: str = "",
) -> bool:
    """Return True if env/config targets Aliyun Bailian HappyWan."""
    m_low = (model or "").strip().lower()
    u_low = (api_url or "").strip().lower()
    ws = (workspace_id or "").strip()
    has_ws = bool(ws) and not ws.startswith(("REPLACE_", "CHANGE_"))
    return (
        m_low.startswith("happywan")
        or "aliyuncs.com" in u_low
        or "dashscope" in u_low
        or has_ws
    )


def generate_happywan_i2v_clip(
    first_frame_png: Path,
    motion_prompt: str,
    output_mp4: Path,
    *,
    duration: int = 5,
    dry_run: bool = False,
    poll_interval_s: float = 4.0,
    max_wait_s: float = 300.0,
) -> dict[str, Any]:
    """Generate a dynamic I2V clip via Aliyun Bailian HappyWan async API, with safe fallback."""
    if dry_run:
        return {"ok": False, "skipped": True, "provider": "happywan", "reason": "dry_run"}

    raw_model = (os.environ.get("VIDEO_GEN_MODEL") or "").strip()
    model = raw_model if (raw_model and not raw_model.startswith(("REPLACE_", "CHANGE_"))) else "happywan"

    raw_vkey = (os.environ.get("VIDEO_GEN_API_KEY") or "").strip()
    raw_dkey = (os.environ.get("DASHSCOPE_API_KEY") or "").strip()
    api_key = ""
    for cand in (raw_vkey, raw_dkey):
        if cand and not cand.startswith(("REPLACE_", "CHANGE_")):
            api_key = cand
            break
    if not api_key:
        return {
            "ok": False,
            "skipped": True,
            "provider": "happywan",
            "reason": "VIDEO_GEN_API_KEY/DASHSCOPE_API_KEY not configured",
        }

    submit_url, tasks_base_url = build_happywan_endpoints(
        api_url=os.environ.get("VIDEO_GEN_API_URL", ""),
        workspace_id=os.environ.get("HAPPYWAN_WORKSPACE_ID", ""),
        region=os.environ.get("HAPPYWAN_REGION", "cn-beijing"),
    )
    if not submit_url or not tasks_base_url:
        return {
            "ok": False,
            "skipped": True,
            "provider": "happywan",
            "reason": "HAPPYWAN_WORKSPACE_ID/VIDEO_GEN_API_URL not configured",
        }

    submit_headers = {
        "Authorization": f"Bearer {api_key}",
        "X-DashScope-Async": "enable",
        "Content-Type": "application/json",
    }
    poll_headers = {
        "Authorization": f"Bearer {api_key}",
    }

    try:
        if not first_frame_png.is_file():
            return {"ok": False, "provider": "happywan", "error": f"First frame image not found: {first_frame_png}"}
        first_frame_uri = _file_to_lowercase_image_data_uri(first_frame_png)
        payload = build_happywan_i2v_payload(
            model=model,
            motion_prompt=motion_prompt,
            first_frame_data_uri=first_frame_uri,
            duration=duration,
        )
        create_req = urllib.request.Request(
            submit_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=submit_headers,
            method="POST",
        )
        with urllib.request.urlopen(create_req, timeout=30) as resp:
            create_data = json.loads(resp.read().decode("utf-8"))
        out_obj = create_data.get("output") if isinstance(create_data, dict) else None
        task_id = str(
            (out_obj.get("task_id") if isinstance(out_obj, dict) else "")
            or (create_data.get("task_id") if isinstance(create_data, dict) else "")
            or ""
        ).strip()
        if not task_id:
            return {"ok": False, "provider": "happywan", "error": f"HappyWan submit returned no task_id: {create_data}"}

        poll_url = f"{tasks_base_url}/{urllib.parse.quote(task_id)}"
        deadline = time.monotonic() + max(1.0, float(max_wait_s))
        video_url = ""
        while True:
            poll_req = urllib.request.Request(poll_url, headers=poll_headers, method="GET")
            with urllib.request.urlopen(poll_req, timeout=30) as poll_resp:
                poll_data = json.loads(poll_resp.read().decode("utf-8"))
            p_out = poll_data.get("output") if isinstance(poll_data, dict) else None
            status = str(
                (p_out.get("task_status") if isinstance(p_out, dict) else "")
                or (poll_data.get("status") if isinstance(poll_data, dict) else "")
                or ""
            ).strip().upper()
            if status == "SUCCEEDED":
                if isinstance(p_out, dict):
                    video_url = str(p_out.get("video_url") or "").strip()
                    if not video_url:
                        results_list = p_out.get("results") or []
                        if isinstance(results_list, list) and results_list and isinstance(results_list[0], dict):
                            video_url = str(results_list[0].get("url") or "").strip()
                if not video_url and isinstance(poll_data, dict):
                    video_url = str(poll_data.get("video_url") or "").strip()
                break
            if status in ("FAILED", "CANCELED", "CANCELLED", "EXPIRED"):
                err_msg = (p_out.get("message") if isinstance(p_out, dict) else "") or poll_data.get("message") or ""
                return {"ok": False, "provider": "happywan", "task_id": task_id, "error": f"HappyWan task {status}: {err_msg}"}
            if time.monotonic() >= deadline:
                return {"ok": False, "provider": "happywan", "task_id": task_id, "error": f"HappyWan task timed out after {max_wait_s}s"}
            if poll_interval_s > 0:
                time.sleep(min(float(poll_interval_s), max(0.0, deadline - time.monotonic())))

        if not video_url:
            return {"ok": False, "provider": "happywan", "task_id": task_id, "error": "HappyWan succeeded but returned no video_url"}

        dl_req = urllib.request.Request(video_url, method="GET")
        with urllib.request.urlopen(dl_req, timeout=60) as dl_resp:
            video_bytes = dl_resp.read()
        if not video_bytes:
            return {"ok": False, "provider": "happywan", "task_id": task_id, "error": "Downloaded HappyWan video is empty"}

        output_mp4.parent.mkdir(parents=True, exist_ok=True)
        output_mp4.write_bytes(video_bytes)
        return {
            "ok": True,
            "provider": "happywan",
            "task_id": task_id,
            "video_mp4": str(output_mp4),
            "model": model,
        }
    except Exception as exc:
        return {"ok": False, "provider": "happywan", "error": str(exc)}


def generate_opening_i2v_clip(
    first_frame_png: Path,
    motion_prompt: str,
    output_mp4: Path,
    *,
    duration: int = 5,
    dry_run: bool = False,
    poll_interval_s: float = 4.0,
    max_wait_s: float = 240.0,
) -> dict[str, Any]:
    """Dispatch opening I2V clip synthesis to Aliyun HappyWan or Volcengine Seedance."""
    model = (os.environ.get("VIDEO_GEN_MODEL") or "").strip()
    api_url = (os.environ.get("VIDEO_GEN_API_URL") or "").strip()
    workspace_id = (os.environ.get("HAPPYWAN_WORKSPACE_ID") or "").strip()
    if is_happywan_provider(model, api_url, workspace_id):
        return generate_happywan_i2v_clip(
            first_frame_png,
            motion_prompt,
            output_mp4,
            duration=duration,
            dry_run=dry_run,
            poll_interval_s=poll_interval_s,
            max_wait_s=max_wait_s,
        )
    return generate_seedance_i2v_clip(
        first_frame_png,
        motion_prompt,
        output_mp4,
        duration=duration,
        dry_run=dry_run,
        poll_interval_s=poll_interval_s,
        max_wait_s=max_wait_s,
    )


def build_seedance_i2v_payload(
    model: str,
    motion_prompt: str,
    first_frame_data_uri: str,
    *,
    duration: int = 5,
    ratio: str = "9:16",
    resolution: str = "720p",
) -> dict[str, Any]:
    """Build Volcengine Ark Seedance image-to-video task creation payload."""
    return {
        "model": model,
        "content": [
            {"type": "text", "text": motion_prompt},
            {"type": "image_url", "image_url": {"url": first_frame_data_uri}},
        ],
        "ratio": ratio,
        "resolution": resolution,
        "duration": int(duration),
    }


def _file_to_lowercase_image_data_uri(image_path: Path) -> str:
    raw = image_path.read_bytes()
    ext = image_path.suffix.lower().lstrip(".")
    subtype = "jpeg" if ext in ("jpg", "jpeg") else (ext if ext in ("png", "webp") else "png")
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:image/{subtype};base64,{b64}"


def generate_seedance_i2v_clip(
    first_frame_png: Path,
    motion_prompt: str,
    output_mp4: Path,
    *,
    duration: int = 5,
    dry_run: bool = False,
    poll_interval_s: float = 4.0,
    max_wait_s: float = 180.0,
) -> dict[str, Any]:
    """Generate a 5s dynamic I2V opening clip via Volcengine Ark Seedance async task API, with safe fallback."""
    if dry_run:
        return {"ok": False, "skipped": True, "reason": "dry_run"}

    model = (os.environ.get("VIDEO_GEN_MODEL") or "").strip()
    if not model or model.startswith(("REPLACE_", "CHANGE_")):
        return {"ok": False, "skipped": True, "reason": "VIDEO_GEN_MODEL not configured"}

    api_key = (
        os.environ.get("VIDEO_GEN_API_KEY")
        or os.environ.get("IMAGE_GEN_API_KEY")
        or ""
    ).strip()
    if not api_key or api_key.startswith(("REPLACE_", "CHANGE_")):
        return {"ok": False, "skipped": True, "reason": "VIDEO_GEN_API_KEY/IMAGE_GEN_API_KEY not configured"}

    api_url = (os.environ.get("VIDEO_GEN_API_URL") or DEFAULT_SEEDANCE_API_URL).strip().rstrip("/")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    try:
        if not first_frame_png.is_file():
            return {"ok": False, "error": f"First frame image not found: {first_frame_png}"}
        first_frame_uri = _file_to_lowercase_image_data_uri(first_frame_png)
        payload = build_seedance_i2v_payload(
            model=model,
            motion_prompt=motion_prompt,
            first_frame_data_uri=first_frame_uri,
            duration=duration,
        )
        create_req = urllib.request.Request(
            api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(create_req, timeout=30) as resp:
            create_data = json.loads(resp.read().decode("utf-8"))
        task_id = str(create_data.get("id") or "").strip()
        if not task_id:
            return {"ok": False, "error": f"Seedance create task returned no id: {create_data}"}

        poll_url = f"{api_url}/{urllib.parse.quote(task_id)}"
        deadline = time.monotonic() + max(1.0, float(max_wait_s))
        video_url = ""
        while True:
            poll_req = urllib.request.Request(poll_url, headers=headers, method="GET")
            with urllib.request.urlopen(poll_req, timeout=30) as poll_resp:
                poll_data = json.loads(poll_resp.read().decode("utf-8"))
            status = str(poll_data.get("status") or "").strip().lower()
            if status == "succeeded":
                content_obj = poll_data.get("content") or {}
                if isinstance(content_obj, dict):
                    video_url = str(content_obj.get("video_url") or "").strip()
                if not video_url:
                    video_url = str(poll_data.get("video_url") or "").strip()
                break
            if status in ("failed", "canceled", "cancelled", "expired"):
                return {"ok": False, "task_id": task_id, "error": f"Seedance task {status}: {poll_data.get('error') or ''}"}
            if time.monotonic() >= deadline:
                return {"ok": False, "task_id": task_id, "error": f"Seedance task timed out after {max_wait_s}s"}
            if poll_interval_s > 0:
                time.sleep(min(float(poll_interval_s), max(0.0, deadline - time.monotonic())))

        if not video_url:
            return {"ok": False, "task_id": task_id, "error": "Seedance succeeded but returned no video_url"}

        dl_req = urllib.request.Request(video_url, method="GET")
        with urllib.request.urlopen(dl_req, timeout=60) as dl_resp:
            video_bytes = dl_resp.read()
        if not video_bytes:
            return {"ok": False, "task_id": task_id, "error": "Downloaded Seedance video is empty"}

        output_mp4.parent.mkdir(parents=True, exist_ok=True)
        output_mp4.write_bytes(video_bytes)
        return {
            "ok": True,
            "task_id": task_id,
            "video_mp4": str(output_mp4),
            "model": model,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def build_full_video_overlay_ffmpeg_cmd(
    raw_video_mp4: Path,
    audio_mp3: Path,
    subtitles_ass: Path,
    output_mp4: Path,
    *,
    duration_s: float,
    title_card_png: Path | None = None,
    opening_title_duration_s: float = OPENING_TITLE_DURATION_S,
    bgm_wav: Path | None = None,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Overlay kinetic ASS, optional 2.8s art title PNG, single-voice audio & BGM onto a full HappyWan MP4."""
    total = max(float(duration_s), 1.0)
    escaped_ass = escape_ffmpeg_subtitle_path(subtitles_ass)
    title_dur = max(0.5, min(float(opening_title_duration_s), total))
    fade_out_dur = min(0.45, title_dur * 0.25)
    fade_out_st = max(0.0, title_dur - fade_out_dur)

    cmd: list[str] = [ffmpeg_bin, "-y", "-i", str(raw_video_mp4), "-i", str(audio_mp3)]
    filter_parts: list[str] = [
        f"[0:v]tpad=stop_mode=clone:stop_duration=5,trim=duration={total:.3f},setpts=PTS-STARTPTS,"
        f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
        f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},setsar=1,fps={VIDEO_FPS},format=yuv420p[vbase]"
    ]

    next_input_idx = 2
    if title_card_png is not None:
        title_idx = next_input_idx
        next_input_idx += 1
        cmd.extend(["-loop", "1", "-t", f"{title_dur:.2f}", "-i", str(title_card_png)])
        filter_parts.append(f"[vbase]ass='{escaped_ass}'[vsub]")
        filter_parts.append(
            f"[{title_idx}:v]format=rgba,"
            f"fade=t=in:st=0:d=0.22:alpha=1,"
            f"fade=t=out:st={fade_out_st:.2f}:d={fade_out_dur:.2f}:alpha=1[tcard]"
        )
        filter_parts.append(
            f"[vsub][tcard]overlay=0:0:enable='between(t,0,{title_dur:.2f})'[vout]"
        )
    else:
        filter_parts.append(f"[vbase]ass='{escaped_ass}'[vout]")

    audio_map = "1:a"
    if bgm_wav is not None:
        bgm_idx = next_input_idx
        next_input_idx += 1
        cmd.extend(["-stream_loop", "-1", "-i", str(bgm_wav)])
        filter_parts.append(
            f"[1:a]volume=1.0[va];[{bgm_idx}:a]volume={BGM_MIX_VOLUME:.2f}[vb];"
            f"[va][vb]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        audio_map = "[aout]"

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[vout]",
            "-map",
            audio_map,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(VIDEO_FPS),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-map_metadata",
            "-1",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]
    )
    return cmd


def build_multi_scene_ffmpeg_cmd(
    scene_images: list[Path],
    audio_path: Path,
    ass_path: Path,
    output_mp4: Path,
    *,
    duration_s: float,
    fade_s: float = 0.35,
    ffmpeg_bin: str = "ffmpeg",
    title_card_png: Path | None = None,
    opening_title_duration_s: float = OPENING_TITLE_DURATION_S,
    bgm_wav: Path | None = None,
    scene_durations: list[float] | None = None,
) -> list[str]:
    """Build Plan-B steady (zero-jitter, no zoompan) multi-scene varied xfade + optional .mp4 I2V + ASS + BGM cmd."""
    images = [Path(p) for p in (scene_images or [])]
    if not images:
        raise ValueError("scene_images must not be empty")

    total = max(float(duration_s), 1.0)
    escaped_ass = escape_ffmpeg_subtitle_path(ass_path)
    title_dur = max(0.5, min(float(opening_title_duration_s), total))
    fade_out_dur = min(0.45, title_dur * 0.25)
    fade_out_st = max(0.0, title_dur - fade_out_dur)

    if len(images) == 1 and title_card_png is None and bgm_wav is None:
        is_mp4 = images[0].suffix.lower() == ".mp4"
        if is_mp4:
            vf = (
                f"tpad=stop_mode=clone:stop_duration=4,trim=duration={total:.3f},setpts=PTS-STARTPTS,"
                f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},setsar=1,fps={VIDEO_FPS},"
                f"ass='{escaped_ass}'"
            )
            in_args = ["-i", str(images[0])]
        else:
            vf = (
                f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},setsar=1,fps={VIDEO_FPS},"
                f"ass='{escaped_ass}'"
            )
            in_args = ["-loop", "1", "-i", str(images[0])]
        return [
            ffmpeg_bin,
            "-y",
            *in_args,
            "-i",
            str(audio_path),
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(VIDEO_FPS),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-map_metadata",
            "-1",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]

    n = len(images)
    cmd: list[str] = [ffmpeg_bin, "-y"]
    filter_parts: list[str] = []

    if n == 1:
        is_mp4 = images[0].suffix.lower() == ".mp4"
        if is_mp4:
            cmd.extend(["-i", str(images[0]), "-i", str(audio_path)])
            filter_parts.append(
                f"[0:v]tpad=stop_mode=clone:stop_duration=4,trim=duration={total:.3f},setpts=PTS-STARTPTS,"
                f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},setsar=1,fps={VIDEO_FPS},format=yuv420p[vbase]"
            )
        else:
            cmd.extend(["-loop", "1", "-t", f"{total:.2f}", "-i", str(images[0]), "-i", str(audio_path)])
            filter_parts.append(
                f"[0:v]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},setsar=1,fps={VIDEO_FPS},format=yuv420p[vbase]"
            )
        prev_label = "vbase"
    else:
        use_var_durs = (
            scene_durations is not None
            and len(scene_durations) == n
            and all(float(d) > 0 for d in scene_durations)
        )
        in_durs: list[float] = []
        if use_var_durs:
            durs = [float(d) for d in scene_durations]  # type: ignore[union-attr]
            fade = max(0.1, min(float(fade_s), min(durs) * 0.45))
            for idx, (img, dur) in enumerate(zip(images, durs)):
                in_dur = dur + (fade if idx < n - 1 else 0.0)
                in_durs.append(in_dur)
                if img.suffix.lower() == ".mp4":
                    cmd.extend(["-i", str(img)])
                else:
                    cmd.extend(["-loop", "1", "-t", f"{in_dur:.3f}", "-i", str(img)])
        else:
            fade = max(0.1, min(float(fade_s), total / (n * 2.5)))
            seg_dur = (total + fade * (n - 1)) / n
            durs = [seg_dur - fade] * (n - 1) + [seg_dur]
            for img in images:
                in_durs.append(seg_dur)
                if img.suffix.lower() == ".mp4":
                    cmd.extend(["-i", str(img)])
                else:
                    cmd.extend(["-loop", "1", "-t", f"{seg_dur:.2f}", "-i", str(img)])
        cmd.extend(["-i", str(audio_path)])

        for idx, (img, in_dur) in enumerate(zip(images, in_durs)):
            if img.suffix.lower() == ".mp4":
                filter_parts.append(
                    f"[{idx}:v]tpad=stop_mode=clone:stop_duration=4,trim=duration={in_dur:.3f},setpts=PTS-STARTPTS,"
                    f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                    f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},setsar=1,fps={VIDEO_FPS},format=yuv420p[v{idx}]"
                )
            else:
                filter_parts.append(
                    f"[{idx}:v]scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=increase,"
                    f"crop={VIDEO_WIDTH}:{VIDEO_HEIGHT},setsar=1,fps={VIDEO_FPS},format=yuv420p[v{idx}]"
                )

        prev_label = "v0"
        cum_offset = 0.0
        for idx in range(1, n):
            cum_offset += durs[idx - 1]
            offset = max(0.1, cum_offset)
            transition = SCENE_TRANSITIONS[(idx - 1) % len(SCENE_TRANSITIONS)]
            out_label = f"xf{idx}"
            filter_parts.append(
                f"[{prev_label}][v{idx}]xfade=transition={transition}:duration={fade:.2f}:offset={offset:.3f}[{out_label}]"
            )
            prev_label = out_label

    next_input_idx = n + 1
    if title_card_png is not None:
        title_idx = next_input_idx
        next_input_idx += 1
        cmd.extend(["-loop", "1", "-t", f"{title_dur:.2f}", "-i", str(title_card_png)])
        filter_parts.append(f"[{prev_label}]ass='{escaped_ass}'[vsub]")
        filter_parts.append(
            f"[{title_idx}:v]format=rgba,"
            f"fade=t=in:st=0:d=0.22:alpha=1,"
            f"fade=t=out:st={fade_out_st:.2f}:d={fade_out_dur:.2f}:alpha=1[tcard]"
        )
        filter_parts.append(
            f"[vsub][tcard]overlay=0:0:enable='between(t,0,{title_dur:.2f})'[vout]"
        )
    else:
        filter_parts.append(f"[{prev_label}]ass='{escaped_ass}'[vout]")

    audio_map = f"{n}:a"
    if bgm_wav is not None:
        bgm_idx = next_input_idx
        next_input_idx += 1
        cmd.extend(["-stream_loop", "-1", "-i", str(bgm_wav)])
        filter_parts.append(
            f"[{n}:a]volume=1.0[va];[{bgm_idx}:a]volume={BGM_MIX_VOLUME:.2f}[vb];"
            f"[va][vb]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        audio_map = "[aout]"

    filter_complex = ";".join(filter_parts)

    cmd.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            audio_map,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(VIDEO_FPS),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-map_metadata",
            "-1",
            "-movflags",
            "+faststart",
            str(output_mp4),
        ]
    )
    return cmd


def build_channels_variant_ffmpeg_cmd(
    source_mp4: Path,
    target_mp4: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build subtle imperceptible visual-fingerprint variant for WeChat Channels (distinct MD5 & stripped metadata)."""
    return [
        ffmpeg_bin,
        "-y",
        "-i",
        str(source_mp4),
        "-vf",
        "eq=contrast=1.01:brightness=0.003",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "copy",
        "-map_metadata",
        "-1",
        "-movflags",
        "+faststart",
        str(target_mp4),
    ]


def create_channels_video_variant(
    source_mp4: Path,
    target_mp4: Path | None = None,
    *,
    dry_run: bool = False,
    ffmpeg_bin: str | None = None,
) -> Path | None:
    """Create video/short_video_channels.mp4 with distinct MD5/visual fingerprint for WeChat Channels."""
    if dry_run:
        return None
    src = Path(source_mp4)
    if not src.is_file() or src.stat().st_size == 0:
        return None
    dst = Path(target_mp4) if target_mp4 is not None else src.parent / "short_video_channels.mp4"
    ff = ffmpeg_bin or shutil.which("ffmpeg")
    if not ff:
        return None
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        cmd = build_channels_variant_ffmpeg_cmd(src, dst, ffmpeg_bin=ff)
        subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=True,
        )
        if dst.is_file() and dst.stat().st_size > 0:
            return dst
    except Exception:
        return None
    return None


def _estimate_duration_s(spoken_script: str) -> float:
    chars = len(re.sub(r"\s+", "", spoken_script or ""))
    return max(3.0, round(chars / 4.2, 2))


def _probe_audio_duration(audio_path: Path, fallback_text: str) -> float:
    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin and audio_path.is_file():
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(audio_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                val = float(proc.stdout.strip())
                if val > 0.2:
                    return round(val, 2)
        except Exception:
            pass
    return _estimate_duration_s(fallback_text)


def _load_bundle_script_and_image(bundle_dir: Path) -> tuple[str, str, Path]:
    post_obj: dict[str, Any] = {}
    for rel in ("channels/post.json", "douyin/post.json"):
        p = bundle_dir / rel
        if p.is_file():
            post_obj = json.loads(p.read_text(encoding="utf-8"))
            break
    if not post_obj:
        raise FileNotFoundError(
            f"草稿包缺少 channels/post.json 或 douyin/post.json: {bundle_dir}"
        )

    title = str(post_obj.get("title") or bundle_dir.name).strip()
    spoken_script = str(
        post_obj.get("spoken_script")
        or post_obj.get("body")
        or post_obj.get("caption")
        or title
    ).strip()

    image_candidates = (
        bundle_dir / "visuals" / "hero_portrait.png",
        bundle_dir / "xiaohongshu" / "cards" / "card_01.png",
        bundle_dir / "douyin" / "cards" / "card_01.png",
        bundle_dir / "channels" / "cards" / "card_01.png",
    )
    selected_image = image_candidates[0]
    for cand in image_candidates:
        if cand.is_file() and cand.stat().st_size > 0:
            selected_image = cand
            break
    return title, spoken_script, selected_image


async def _synthesize_edge_tts(
    text: str,
    voice: str,
    output_mp3: Path,
    *,
    rate: str = DEFAULT_VOICE_RATE,
) -> list[dict[str, Any]]:
    import edge_tts  # type: ignore[import-not-found]

    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    sentence_timings: list[dict[str, Any]] = []
    output_mp3.parent.mkdir(parents=True, exist_ok=True)
    with output_mp3.open("wb") as fh:
        async for chunk in communicate.stream():
            ctype = chunk.get("type")
            if ctype == "audio":
                fh.write(chunk["data"])
            elif ctype == "SentenceBoundary":
                offset_s = float(chunk.get("offset", 0)) / 1e7
                dur_s = float(chunk.get("duration", 0)) / 1e7
                sentence_timings.append(
                    {
                        "start_s": round(offset_s, 3),
                        "end_s": round(offset_s + dur_s, 3),
                        "text": str(chunk.get("text") or ""),
                    }
                )
    return sentence_timings


async def _synthesize_dialogue_edge_tts(
    turns: list[dict[str, str]],
    output_mp3: Path,
    *,
    rate: str = DEFAULT_VOICE_RATE,
) -> list[dict[str, Any]]:
    import edge_tts  # type: ignore[import-not-found]

    sentence_timings: list[dict[str, Any]] = []
    output_mp3.parent.mkdir(parents=True, exist_ok=True)
    cursor_s = 0.0
    with output_mp3.open("wb") as fh:
        for turn in turns:
            seg_text = turn["text"]
            if seg_text and seg_text[-1] not in "。！？!?":
                seg_text += "。"
            communicate = edge_tts.Communicate(text=seg_text, voice=turn["voice"], rate=rate)
            seg_end = 0.0
            async for chunk in communicate.stream():
                ctype = chunk.get("type")
                if ctype == "audio":
                    fh.write(chunk["data"])
                elif ctype == "SentenceBoundary":
                    off_s = float(chunk.get("offset", 0)) / 1e7
                    dur_s = float(chunk.get("duration", 0)) / 1e7
                    seg_end = max(seg_end, off_s + dur_s)
            turn_dur = seg_end if seg_end > 0.05 else _estimate_duration_s(turn["text"])
            sentence_timings.append(
                {
                    "start_s": round(cursor_s, 3),
                    "end_s": round(cursor_s + turn_dur, 3),
                    "text": turn["text"],
                }
            )
            cursor_s += turn_dur
    return sentence_timings


def _join_lines_for_sentence_boundaries(lines: list[str], *, lang: str = "zh") -> str:
    is_en = str(lang or "zh").strip().lower() == "en"
    parts: list[str] = []
    for line in lines:
        cleaned = (line or "").strip()
        if not cleaned:
            continue
        if is_en:
            if cleaned[-1] not in ".!?":
                cleaned += "."
        else:
            if cleaned[-1] not in "。！？!?":
                cleaned += "。"
        parts.append(cleaned)
    return (" " if is_en else "").join(parts)


def _wrap_english_caption_text(text: str, max_chars: int = 34) -> list[str]:
    """Wrap English subtitle text strictly on whitespace word boundaries (never cuts words mid-word)."""
    cleaned = re.sub(r"\s+", " ", str(text or "").strip())
    if not cleaned:
        return []
    limit = max(12, int(max_chars))
    words = cleaned.split(" ")
    lines: list[str] = []
    current = ""
    for word in words:
        if not word:
            continue
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= limit:
            current = f"{current} {word}"
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _split_english_script_lines(script: str, max_chars: int = 34) -> list[str]:
    """Split an English spoken script into word-wrapped subtitle lines (<= max_chars per line)."""
    raw = re.sub(r"\s+", " ", str(script or "").strip())
    if not raw:
        return []
    clauses = [c.strip() for c in re.split(r"(?<=[.!?])\s+|\n+", raw) if c.strip()]
    out: list[str] = []
    for clause in clauses:
        out.extend(_wrap_english_caption_text(clause, max_chars=max_chars))
    return out or _wrap_english_caption_text(raw, max_chars=max_chars)


def _is_mostly_english(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    ascii_letters = sum(1 for ch in s if ch.isascii() and ch.isalpha())
    cjk_chars = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    return ascii_letters >= 12 and ascii_letters > cjk_chars * 2


def _load_bundle_english_script(bundle_dir: Path) -> tuple[str, str]:
    """Try loading native English title/script from overseas post.json files if present."""
    for rel in (
        "tiktok/post.json",
        "x/post.json",
        "instagram/post.json",
        "facebook/post.json",
        "linkedin/post.json",
        "threads/post.json",
    ):
        p = bundle_dir / rel
        if not p.is_file():
            continue
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        lang = str(obj.get("lang") or "").strip().lower()
        t = str(obj.get("title") or "").strip()
        b = str(obj.get("spoken_script") or obj.get("body") or "").strip()
        if lang == "en" or _is_mostly_english(b) or _is_mostly_english(t):
            clean_b = re.sub(r"#\w+", "", b).strip()
            return t or clean_b[:60], clean_b or t
    return "", ""


def _resolve_asr_endpoint_and_token(
    gateway_url: str | None = None,
    token: str | None = None,
) -> tuple[str, str]:
    """Resolve OpenAI-compatible /v1/audio/transcriptions endpoint and bearer token."""
    def _valid(val: str) -> bool:
        s = (val or "").strip()
        return bool(s) and not s.startswith(("REPLACE_", "CHANGE_"))

    raw_url = (gateway_url or "").strip()
    raw_tok = (token or "").strip()
    if not raw_url and not raw_tok:
        asr_url = (os.environ.get("SG_ASR_API_URL") or "").strip()
        asr_key = (os.environ.get("SG_ASR_API_KEY") or "").strip()
        if asr_url and _valid(asr_key):
            raw_url, raw_tok = asr_url, asr_key
        else:
            raw_url = (os.environ.get("SG_GATEWAY_URL") or "").strip()
            raw_tok = (os.environ.get("SG_GATEWAY_TOKEN") or "").strip()
    elif raw_url and not raw_tok:
        raw_tok = (
            os.environ.get("SG_ASR_API_KEY")
            or os.environ.get("SG_GATEWAY_TOKEN")
            or ""
        ).strip()
    elif raw_tok and not raw_url:
        raw_url = (
            os.environ.get("SG_ASR_API_URL")
            or os.environ.get("SG_GATEWAY_URL")
            or ""
        ).strip()

    if not raw_url.lower().startswith(("http://", "https://")) or not _valid(raw_tok):
        return "", ""

    clean = raw_url.rstrip("/")
    if clean.lower().endswith("/audio/transcriptions"):
        endpoint = clean
    elif clean.lower().endswith("/v1"):
        endpoint = f"{clean}/audio/transcriptions"
    else:
        endpoint = f"{clean}/v1/audio/transcriptions"
    return endpoint, raw_tok


def _build_multipart_form_body(
    fields: dict[str, str],
    file_field: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "application/octet-stream",
) -> tuple[bytes, str]:
    boundary = f"----SocialGrowthASR{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    safe_name = re.sub(r'["\r\n]+', "_", Path(filename).name or "audio.wav")
    chunks.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _split_text_into_timed_segments(text: str, total_duration_s: float | None = None) -> list[dict[str, Any]]:
    cleaned = re.sub(r"\s+", " ", str(text or "").strip())
    if not cleaned:
        return []
    raw_parts = [p.strip() for p in re.split(r"[。！？!?；;\n]+", cleaned) if p.strip()]
    if not raw_parts:
        raw_parts = [cleaned]
    # Break long comma-separated ASR sentences (e.g. qwen3-asr-flash) into readable 2-4s subtitle clauses
    parts: list[str] = []
    for seg_txt in raw_parts:
        if len(seg_txt) <= 24:
            parts.append(seg_txt)
            continue
        clauses = [c.strip() for c in re.split(r"[，,、]+", seg_txt) if c.strip()]
        if len(clauses) <= 1:
            parts.append(seg_txt)
            continue
        buf = ""
        for cl in clauses:
            if not buf:
                buf = cl
            elif len(buf) + 1 + len(cl) <= 22:
                buf = f"{buf}，{cl}"
            else:
                parts.append(buf)
                buf = cl
        if buf:
            parts.append(buf)
    if not parts:
        parts = [cleaned]
    dur = float(total_duration_s) if (total_duration_s and float(total_duration_s) > 0.2) else _estimate_duration_s(cleaned)
    weights = [_char_speech_weight(p) for p in parts]
    total_w = sum(weights) or 1.0
    cursor = 0.0
    out: list[dict[str, Any]] = []
    for idx, (part, w) in enumerate(zip(parts, weights), start=1):
        end = dur if idx == len(parts) else min(dur, cursor + max(0.3, dur * (w / total_w)))
        if end <= cursor:
            end = cursor + 0.3
        out.append({"start": round(cursor, 3), "end": round(end, 3), "text": part})
        cursor = end
    return out


def transcribe_audio_via_gateway(
    audio_path: Path | str,
    *,
    gateway_url: str | None = None,
    token: str | None = None,
    language: str = "zh",
    timeout_s: float = 90.0,
    opener: Any | None = None,
) -> dict[str, Any]:
    """Transcribe audio via OpenAI-compatible POST /v1/audio/transcriptions (pure stdlib multipart)."""
    ap = Path(audio_path)
    if not ap.is_file():
        return {"ok": False, "error": f"Audio file not found: {ap}", "text": "", "segments": []}

    endpoint, bearer = _resolve_asr_endpoint_and_token(gateway_url=gateway_url, token=token)
    if not endpoint or not bearer:
        return {
            "ok": False,
            "error": "未配置统一网关或语音转写密钥（SG_GATEWAY_URL/SG_GATEWAY_TOKEN 或 SG_ASR_API_URL/SG_ASR_API_KEY）",
            "text": "",
            "segments": [],
        }

    model_name = (os.environ.get("SG_ASR_MODEL") or "whisper-1").strip() or "whisper-1"
    suffix = ap.suffix.lower()
    ctype = "audio/wav" if suffix == ".wav" else ("audio/mpeg" if suffix == ".mp3" else "application/octet-stream")
    try:
        audio_bytes = ap.read_bytes()
        body_bytes, content_type = _build_multipart_form_body(
            {
                "model": model_name,
                "response_format": "verbose_json",
                "language": str(language or "zh").strip() or "zh",
            },
            "file",
            ap.name,
            audio_bytes,
            content_type=ctype,
        )
        req = urllib.request.Request(
            endpoint,
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {bearer}",
                "Content-Type": content_type,
                "Accept": "application/json",
            },
            method="POST",
        )
        open_fn = opener if callable(opener) else urllib.request.urlopen
        try:
            resp_ctx = open_fn(req, timeout=timeout_s)
        except TypeError:
            resp_ctx = open_fn(req)
        with resp_ctx as resp:
            raw_text = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw_text) if raw_text.strip() else {}
        if not isinstance(data, dict):
            return {"ok": False, "error": "ASR returned non-JSON object", "text": "", "segments": []}

        full_text = str(data.get("text") or "").strip()
        raw_segs = data.get("segments")
        segments: list[dict[str, Any]] = []
        if isinstance(raw_segs, list):
            for seg in raw_segs:
                if not isinstance(seg, dict):
                    continue
                st_txt = str(seg.get("text") or "").strip()
                if not st_txt:
                    continue
                try:
                    start_f = max(0.0, float(seg.get("start", 0.0)))
                    end_f = max(start_f + 0.1, float(seg.get("end", start_f + 1.5)))
                except (TypeError, ValueError):
                    start_f, end_f = 0.0, 1.5
                segments.append({"start": round(start_f, 3), "end": round(end_f, 3), "text": st_txt})

        if not segments and full_text:
            raw_dur = data.get("duration")
            try:
                dur_f = float(raw_dur) if raw_dur is not None else None
            except (TypeError, ValueError):
                dur_f = None
            if dur_f is None and ap.is_file() and ap.stat().st_size > 1000 and shutil.which("ffprobe"):
                dur_f = _probe_audio_duration(ap, full_text)
            segments = _split_text_into_timed_segments(full_text, total_duration_s=dur_f)
        elif not full_text and segments:
            full_text = " ".join(s["text"] for s in segments)

        return {
            "ok": True,
            "endpoint": endpoint,
            "text": full_text,
            "segments": segments,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "text": "", "segments": []}


def translate_segments_to_english(
    segments: list[dict[str, Any]],
    *,
    fallback_note: str = "",
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Transcreate timed Chinese speech segments into natural spoken English via LLM (or deterministic dry-run)."""
    normalized: list[dict[str, Any]] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        raw_txt = strip_benchmark_account_mentions(str(seg.get("text") or "")).strip()
        if not raw_txt:
            continue
        try:
            st = max(0.0, float(seg.get("start", 0.0)))
            en = max(st + 0.2, float(seg.get("end", st + 2.5)))
        except (TypeError, ValueError):
            st, en = 0.0, 2.5
        normalized.append({"start": round(st, 3), "end": round(en, 3), "text": raw_txt})

    if not normalized and fallback_note.strip():
        clean_fb = strip_benchmark_account_mentions(fallback_note).strip()
        normalized = _split_text_into_timed_segments(clean_fb, total_duration_s=max(4.0, _estimate_duration_s(clean_fb)))

    if not normalized:
        return [
            {
                "start": 0.0,
                "end": 3.5,
                "text": "Here is a quick hands-on walkthrough of how this workflow works in real life.",
            }
        ]

    def _deterministic_en(segs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        templates = (
            "Here is a closer look at how this setup works in real daily use.",
            "Every small detail is tuned to save time and keep the workflow effortless.",
            "Notice how smoothly everything runs once the routine is dialed in.",
            "Try this setup yourself and let us know what stands out most in the comments.",
        )
        out: list[dict[str, Any]] = []
        for idx, s in enumerate(segs):
            txt = s["text"]
            if _is_mostly_english(txt):
                en_txt = txt
            else:
                en_txt = templates[idx % len(templates)]
            out.append(
                {
                    "start": s["start"],
                    "end": s["end"],
                    "text": en_txt,
                    "source_text": txt,
                }
            )
        return out

    resolved_key, _, _ = resolve_llm_credentials()
    gw_tok = (os.environ.get("SG_GATEWAY_TOKEN") or "").strip()
    has_key = bool(resolved_key) or (bool(gw_tok) and not gw_tok.startswith(("REPLACE_", "CHANGE_")))
    if dry_run or not has_key:
        return _deterministic_en(normalized)

    sys_prompt = (
        "You are a native American English short-video script transcreator. "
        "Translate each timed Chinese spoken line into concise, natural, punchy spoken English that matches the speaking duration. "
        "NEVER translate literally or awkwardly. NEVER mention any Chinese media/benchmark account names. "
        'Output strictly valid JSON: {"segments": [{"index": 1, "text": "Natural English line."}]}.'
    )
    numbered = "\n".join(
        f"{i}. [{s['start']:.2f}s-{s['end']:.2f}s] {s['text']}"
        for i, s in enumerate(normalized, start=1)
    )
    usr_prompt = f"Transcreate these {len(normalized)} video lines into natural spoken English:\n{numbered}"
    try:
        resp = call_deepseek(sys_prompt, usr_prompt, timeout=90)
        raw_list = resp.get("segments") if isinstance(resp, dict) else None
        if isinstance(raw_list, list) and raw_list:
            by_idx: dict[int, str] = {}
            for pos, item in enumerate(raw_list, start=1):
                if not isinstance(item, dict):
                    continue
                t = strip_benchmark_account_mentions(str(item.get("text") or "")).strip()
                if not t:
                    continue
                try:
                    idx_v = int(item.get("index") or pos)
                except (TypeError, ValueError):
                    idx_v = pos
                by_idx[idx_v] = t
            if by_idx:
                fallback_list = _deterministic_en(normalized)
                merged: list[dict[str, Any]] = []
                for idx, (orig, fb) in enumerate(zip(normalized, fallback_list), start=1):
                    merged.append(
                        {
                            "start": orig["start"],
                            "end": orig["end"],
                            "text": by_idx.get(idx) or fb["text"],
                            "source_text": orig["text"],
                        }
                    )
                return merged
    except Exception:
        pass
    return _deterministic_en(normalized)


def build_english_ass_subtitles(
    segments: list[dict[str, Any]],
    *,
    box_background: bool = True,
    width: int = VIDEO_WIDTH,
    height: int = VIDEO_HEIGHT,
    max_chars_per_line: int = 34,
    max_lines_per_cue: int = 0,
) -> str:
    """Build clean English ASS subtitles with word-boundary wrapping and optional semi-transparent black box overlay."""
    if box_background:
        # BorderStyle=3 draws an opaque/semi-transparent black box (&H80000000&) behind English captions
        # to cleanly mask any burned-in Chinese bottom subtitles without ghosting.
        style_line = (
            "Style: EnglishSub,Arial,46,&H00FFFFFF,&H0000FFFF,&H80000000,&H80000000,"
            "-1,0,0,0,100,100,0,0,3,14,0,2,56,56,180,1"
        )
    else:
        style_line = (
            "Style: EnglishSub,Arial,48,&H00FFFFFF,&H0000FFFF,&H00000000,&H64000000,"
            "-1,0,0,0,100,100,0,0,1,4,1,2,56,56,200,1"
        )

    header = "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {int(width)}",
            f"PlayResY: {int(height)}",
            "WrapStyle: 2",
            "ScaledBorderAndShadow: yes",
            "",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding",
            style_line,
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
    )

    events: list[str] = []
    for seg in segments or []:
        if not isinstance(seg, dict):
            continue
        raw_txt = str(seg.get("text") or "").strip()
        if not raw_txt:
            continue
        try:
            st = max(0.0, float(seg.get("start", 0.0)))
            en = max(st + 0.1, float(seg.get("end", st + 2.0)))
        except (TypeError, ValueError):
            st, en = 0.0, 2.0
        wrapped_lines = _wrap_english_caption_text(raw_txt, max_chars=max_chars_per_line)
        if max_lines_per_cue > 0 and len(wrapped_lines) > max_lines_per_cue:
            pages = [
                wrapped_lines[i : i + max_lines_per_cue]
                for i in range(0, len(wrapped_lines), max_lines_per_cue)
            ]
            span = max(0.2, en - st)
            weights = [max(1, sum(len(x) for x in pg)) for pg in pages]
            tot_w = float(sum(weights) or 1)
            cur = st
            for p_idx, (pg, w) in enumerate(zip(pages, weights), start=1):
                p_end = en if p_idx == len(pages) else min(en, cur + span * (w / tot_w))
                escaped_pg = r"\N".join(
                    ln.replace("\\", r"\\").replace("{", "(").replace("}", ")")
                    for ln in pg
                )
                if escaped_pg:
                    events.append(
                        f"Dialogue: 0,{_format_ass_timestamp(cur)},{_format_ass_timestamp(max(cur + 0.1, p_end))},EnglishSub,,0,0,0,,{escaped_pg}"
                    )
                cur = p_end
        else:
            escaped = r"\N".join(
                ln.replace("\\", r"\\").replace("{", "(").replace("}", ")")
                for ln in wrapped_lines
            )
            if escaped:
                events.append(
                    f"Dialogue: 0,{_format_ass_timestamp(st)},{_format_ass_timestamp(en)},EnglishSub,,0,0,0,,{escaped}"
                )
    return header + "\n" + "\n".join(events) + "\n"


def translate_user_video_to_english(
    source_mp4: Path | str,
    out_mp4: Path | str,
    *,
    mode: str = "dub_and_sub",
    title_hint: str = "",
    note_hint: str = "",
    dry_run: bool = False,
    transcribe_fn: Any | None = None,
) -> dict[str, Any]:
    """Translate a local Chinese user video into an English-ready short_video_en.mp4 (dub_and_sub | sub_only | keep_original)."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    resolved_mode = str(mode or "dub_and_sub").strip().lower()
    if resolved_mode not in VALID_VIDEO_EN_MODES:
        resolved_mode = "dub_and_sub"

    src = Path(source_mp4)
    dst = Path(out_mp4)
    if resolved_mode == "keep_original":
        return {
            "ok": True,
            "draft_only": DRAFT_ONLY,
            "skipped": True,
            "mode": "keep_original",
            "source_mp4": str(src),
            "video_mp4": None,
            "reason": "keep_original",
        }

    if not src.is_file():
        return {
            "ok": False,
            "draft_only": DRAFT_ONLY,
            "skipped": False,
            "mode": resolved_mode,
            "error": f"Source video not found: {src}",
            "video_mp4": None,
        }

    dst.parent.mkdir(parents=True, exist_ok=True)
    ass_path = dst.parent / "subtitles_en.ass"
    box_bg = resolved_mode == "sub_only"
    hint_text = " ".join(x.strip() for x in (title_hint, note_hint) if str(x or "").strip())

    if dry_run:
        raw_segments: list[dict[str, Any]] = []
        asr_info: dict[str, Any] = {"ok": False, "skipped": True}
        if callable(transcribe_fn):
            asr_info = transcribe_fn(src) or {}
            raw_segments = list(asr_info.get("segments") or [])
        en_segments = translate_segments_to_english(
            raw_segments,
            fallback_note=hint_text or src.stem,
            dry_run=True,
        )
        ass_content = build_english_ass_subtitles(en_segments, box_background=box_bg)
        ass_path.write_text(ass_content, encoding="utf-8")
        dst.write_bytes(_MINIMAL_MP4_HEADER_BYTES + f"sg_en_{resolved_mode}".encode("utf-8"))
        return {
            "ok": True,
            "draft_only": DRAFT_ONLY,
            "dry_run": True,
            "skipped": False,
            "status": "dry_run_ok",
            "mode": resolved_mode,
            "lang": "en",
            "voice": DEFAULT_EN_VOICE if resolved_mode == "dub_and_sub" else None,
            "box_background": box_bg,
            "asr_ok": bool(asr_info.get("ok")),
            "source_mp4": str(src),
            "video_mp4": str(dst),
            "subtitles_ass": str(ass_path),
            "segments": en_segments,
        }

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return {
            "ok": False,
            "draft_only": DRAFT_ONLY,
            "skipped": False,
            "status": "missing_dependency",
            "mode": resolved_mode,
            "error": "未检测到系统 ffmpeg，请确认已安装并加入 PATH",
        }

    asr_wav = dst.parent / "_asr_input.wav"
    raw_segments = []
    asr_ok = False
    try:
        ext_res = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "wav",
                str(asr_wav),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=90,
            check=False,
        )
        if ext_res.returncode == 0 and asr_wav.is_file() and asr_wav.stat().st_size > 100:
            asr_res = (
                transcribe_fn(asr_wav)
                if callable(transcribe_fn)
                else transcribe_audio_via_gateway(asr_wav, language="zh")
            )
            if isinstance(asr_res, dict) and asr_res.get("ok"):
                asr_ok = True
                raw_segments = list(asr_res.get("segments") or [])
    except Exception:
        raw_segments = []

    en_segments = translate_segments_to_english(
        raw_segments,
        fallback_note=hint_text or src.stem,
        dry_run=False,
    )
    ass_content = build_english_ass_subtitles(en_segments, box_background=box_bg, max_lines_per_cue=2)
    ass_path.write_text(ass_content, encoding="utf-8")

    ass_escaped = str(ass_path.resolve()).replace("\\", "/").replace(":", r"\:")
    unique_comment = f"sg_en_{resolved_mode}_{int(time.time() * 1000)}"

    if resolved_mode == "sub_only":
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(src),
            "-vf",
            f"ass='{ass_escaped}'",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-metadata",
            f"comment={unique_comment}",
            "-movflags",
            "+faststart",
            str(dst),
        ]
    else:
        try:
            import edge_tts as _edge_tts_check  # noqa: F401  # type: ignore[import-not-found]
        except ImportError:
            return {
                "ok": False,
                "draft_only": DRAFT_ONLY,
                "skipped": False,
                "status": "missing_dependency",
                "mode": resolved_mode,
                "error": "未安装 edge-tts，请先执行安装命令：py -3 -m pip install edge-tts",
            }
        en_mp3 = dst.parent / "voiceover_en.mp3"
        en_script_text = _join_lines_for_sentence_boundaries(
            [str(s.get("text") or "") for s in en_segments],
            lang="en",
        )
        asyncio.run(_synthesize_edge_tts(en_script_text, DEFAULT_EN_VOICE, en_mp3, rate="+6%"))
        cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(src),
            "-i",
            str(en_mp3),
            "-filter_complex",
            (
                f"[0:v]ass='{ass_escaped}'[vout];"
                "[0:a]volume=0.08[orig_bg];"
                "[1:a]volume=1.0[en_dub];"
                "[orig_bg][en_dub]amix=inputs=2:duration=longest:dropout_transition=2[aout]"
            ),
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-metadata",
            f"comment={unique_comment}",
            "-movflags",
            "+faststart",
            str(dst),
        ]

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    if proc.returncode != 0 and resolved_mode == "dub_and_sub":
        # Fallback when source video has no audio stream: map English dub directly
        en_mp3 = dst.parent / "voiceover_en.mp3"
        fallback_cmd = [
            ffmpeg_bin,
            "-y",
            "-i",
            str(src),
            "-i",
            str(en_mp3),
            "-vf",
            f"ass='{ass_escaped}'",
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-metadata",
            f"comment={unique_comment}",
            "-movflags",
            "+faststart",
            str(dst),
        ]
        proc = subprocess.run(
            fallback_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )

    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size <= 0:
        return {
            "ok": False,
            "draft_only": DRAFT_ONLY,
            "skipped": False,
            "status": "ffmpeg_failed",
            "mode": resolved_mode,
            "error": (proc.stderr or proc.stdout or "ffmpeg failed")[-400:],
        }

    return {
        "ok": True,
        "draft_only": DRAFT_ONLY,
        "dry_run": False,
        "skipped": False,
        "status": "video_generated",
        "mode": resolved_mode,
        "lang": "en",
        "voice": DEFAULT_EN_VOICE if resolved_mode == "dub_and_sub" else None,
        "box_background": box_bg,
        "asr_ok": asr_ok,
        "source_mp4": str(src),
        "video_mp4": str(dst),
        "subtitles_ass": str(ass_path),
        "segments": en_segments,
    }


def generate_short_video_for_bundle(
    draft_dir: Path | str,
    *,
    voice: str = DEFAULT_VOICE,
    rate: str = DEFAULT_VOICE_RATE,
    scene_count: int = DEFAULT_SCENE_COUNT,
    use_bgm: bool = True,
    no_bgm: bool | None = None,
    dialogue: bool = False,
    enable_i2v: bool = True,
    video_mode: str | None = None,
    title_style: str = DEFAULT_TITLE_CARD_STYLE,
    target_platform: str | None = None,
    lang: str = "zh",
    output_filename: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Synthesize 3-tier (opening_i2v / steady_12 / full_happywan) 9:16 vertical short video with kinetic ASS & BGM."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")
    if no_bgm is not None:
        use_bgm = not bool(no_bgm)
    resolved_mode = normalize_video_mode(video_mode, enable_i2v=enable_i2v)
    resolved_title_style = normalize_title_card_style(title_style)
    resolved_lang = "en" if str(lang or "zh").strip().lower() == "en" else "zh"
    main_platform_hint = target_platform or ("tiktok" if resolved_lang == "en" else "douyin")
    main_title_style = resolve_opening_title_style(resolved_title_style, platform=main_platform_hint)
    channels_title_style = resolve_opening_title_style(resolved_title_style, platform="channels")
    active_cohost_voice = COHOST_EN_VOICE if resolved_lang == "en" else COHOST_VOICE
    if resolved_lang == "en" and voice == DEFAULT_VOICE:
        voice = DEFAULT_EN_VOICE

    bundle_dir = Path(draft_dir).resolve()
    if not bundle_dir.is_dir():
        raise FileNotFoundError(f"草稿包目录不存在: {bundle_dir}")

    title, spoken_script, bg_image = _load_bundle_script_and_image(bundle_dir)
    if resolved_lang == "en":
        en_title, en_script = _load_bundle_english_script(bundle_dir)
        if en_script:
            title = en_title or title
            spoken_script = en_script
        else:
            zh_segs = _split_text_into_timed_segments(spoken_script)
            en_segs = translate_segments_to_english(zh_segs, fallback_note=title, dry_run=dry_run)
            spoken_script = " ".join(s["text"] for s in en_segs)
            if not _is_mostly_english(title) and en_segs:
                title = en_segs[0]["text"][:60]
        caption_lines = _split_english_script_lines(spoken_script, max_chars=34)
    else:
        caption_lines = split_script_to_caption_lines(spoken_script, max_chars=16)

    video_dir = bundle_dir / "video"
    scenes_dir = video_dir / "scenes"
    video_dir.mkdir(parents=True, exist_ok=True)
    suffix = "_en" if resolved_lang == "en" else ""
    audio_mp3 = video_dir / f"voiceover{suffix}.mp3"
    subtitles_srt = video_dir / f"subtitles{suffix}.srt"
    subtitles_ass = video_dir / f"subtitles{suffix}.ass"
    bgm_wav_path = video_dir / "bgm.wav"
    resolved_out_name = (
        str(output_filename).strip()
        if output_filename and str(output_filename).strip()
        else ("short_video_en.mp4" if resolved_lang == "en" else "short_video.mp4")
    )
    output_mp4 = video_dir / resolved_out_name
    meta_json = video_dir / (f"meta{suffix}.json")

    if resolved_mode == "story_broll":
        source_meta = _load_bundle_source_metadata(bundle_dir)
        redact_names = list(source_meta.get("redact_names") or [])
        clean_title = strip_benchmark_account_mentions(title, extra_names=redact_names) or title
        clean_caption_lines = [
            strip_benchmark_account_mentions(line, extra_names=redact_names)
            for line in caption_lines
        ]
        clean_caption_lines = [line for line in clean_caption_lines if line] or caption_lines
        story_plan = plan_story_beats_with_deepseek(
            clean_title,
            clean_caption_lines,
            dry_run=dry_run,
            redact_names=redact_names,
            lang=resolved_lang,
        )
        short_headline = strip_benchmark_account_mentions(
            str(story_plan.get("short_headline") or _derive_short_headline(clean_title, redact_names=redact_names)),
            extra_names=redact_names,
        ) or _derive_short_headline(clean_title, redact_names=redact_names)
        if resolved_lang == "en":
            short_headline = _strip_cjk_for_en_video(short_headline, fallback="Future, Now")
        beats = story_plan.get("beats") or []
        story_lines = [
            strip_benchmark_account_mentions(line, extra_names=redact_names)
            for b in beats
            for line in (b.get("lines") or [])
        ]
        story_lines = [line for line in story_lines if line] or clean_caption_lines
        tweet_card_count = sum(1 for b in beats if b.get("visual_kind") == "tweet_card")

        if dry_run:
            duration_s = _estimate_duration_s("。".join(story_lines))
            line_timings, beat_durations = compute_exact_line_and_scene_timings(
                story_lines, beats, duration_s, sentence_timings=None
            )
            subtitles_srt.write_text(
                build_srt_from_lines(story_lines, duration_s, line_timings=line_timings),
                encoding="utf-8",
            )
            subtitles_ass.write_text(
                build_english_ass_subtitles(
                    [{"start": s, "end": e, "text": txt} for s, e, txt in line_timings],
                    box_background=False,
                )
                if resolved_lang == "en"
                else build_kinetic_ass_from_lines(
                    story_lines,
                    duration_s,
                    title=short_headline,
                    include_opening_title=False,
                    line_timings=line_timings,
                    margin_v=480,
                ),
                encoding="utf-8",
            )
            planned_media = [
                scenes_dir / (f"beat_{b['index']:02d}.png" if b.get("visual_kind") == "tweet_card" else f"beat_{b['index']:02d}.mp4")
                for b in beats
            ]
            ffmpeg_cmd = build_story_letterbox_ffmpeg_cmd(
                planned_media,
                audio_mp3,
                subtitles_ass,
                output_mp4,
                duration_s=duration_s,
                scene_durations=beat_durations,
                header_png=video_dir / "story_header.png",
                bgm_wav=bgm_wav_path if use_bgm else None,
            )
            meta = {
                "ok": True,
                "draft_only": DRAFT_ONLY,
                "steady_mode": True,
                "video_mode": "story_broll",
                "lang": resolved_lang,
                "short_headline": short_headline,
                "estimated_cost_cny": 0.10,
                "full_happywan_applied": False,
                "dialogue_mode": dialogue,
                "i2v_applied": False,
                "public_video_count": sum(1 for b in beats if b.get("visual_kind") == "public_video"),
                "tweet_card_count": tweet_card_count,
                "vlm_rejected_count": 0,
                "status": "dry_run_ok",
                "title": title,
                "voice": voice,
                "voice_rate": rate,
                "scene_count": len(beats),
                "scene_durations": beat_durations,
                "scenes": beats,
                "duration_s": duration_s,
                "audio_mp3": str(audio_mp3),
                "bgm_wav": str(bgm_wav_path) if use_bgm else None,
                "subtitles_srt": str(subtitles_srt),
                "subtitles_ass": str(subtitles_ass),
                "video_mp4": str(output_mp4),
                "ffmpeg_cmd": ffmpeg_cmd,
            }
            meta_json.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return {**meta, "meta_json": str(meta_json)}

        # Live story_broll mode
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            return {
                "ok": False,
                "draft_only": DRAFT_ONLY,
                "status": "missing_dependency",
                "error": "未检测到系统 ffmpeg，请确认已安装并加入 PATH",
            }

        tts_provider = "edge_tts"
        tts_model_used = "edge-tts"
        tts_voice_used = voice
        tts_res = (
            synthesize_bailian_tts_lines(story_lines, audio_mp3, dry_run=False)
            if (not dialogue and resolved_lang != "en")
            else {"ok": False}
        )
        if tts_res.get("ok"):
            tts_provider = "bailian_tts"
            tts_model_used = str(tts_res.get("model") or DEFAULT_BAILIAN_TTS_MODEL)
            tts_voice_used = str(tts_res.get("voice") or DEFAULT_BAILIAN_TTS_VOICE)
            sentence_timings = list(tts_res.get("sentence_timings") or [])
            duration_s = float(tts_res.get("duration_s") or _probe_audio_duration(audio_mp3, "。".join(story_lines)))
        else:
            try:
                import edge_tts as _edge_tts_check  # noqa: F401  # type: ignore[import-not-found]
            except ImportError:
                return {
                    "ok": False,
                    "draft_only": DRAFT_ONLY,
                    "status": "missing_dependency",
                    "error": "未安装 edge-tts，请先执行安装命令：py -3 -m pip install edge-tts",
                }
            tts_text = _join_lines_for_sentence_boundaries(story_lines, lang=resolved_lang) or spoken_script
            sentence_timings = asyncio.run(_synthesize_edge_tts(tts_text, voice, audio_mp3, rate=rate))
            duration_s = _probe_audio_duration(audio_mp3, tts_text)

        line_timings, beat_durations = compute_exact_line_and_scene_timings(
            story_lines, beats, duration_s, sentence_timings=sentence_timings
        )
        header_png = render_story_header_png(
            short_headline,
            video_dir / f"story_header{suffix}.png",
            style=main_title_style,
            lang=resolved_lang,
            dry_run=False,
        )
        subtitles_srt.write_text(
            build_srt_from_lines(story_lines, duration_s, line_timings=line_timings),
            encoding="utf-8",
        )
        subtitles_ass.write_text(
            build_english_ass_subtitles(
                [{"start": s, "end": e, "text": txt} for s, e, txt in line_timings],
                box_background=False,
            )
            if resolved_lang == "en"
            else build_kinetic_ass_from_lines(
                story_lines,
                duration_s,
                title=short_headline,
                include_opening_title=(header_png is None),
                line_timings=line_timings,
                margin_v=480,
            ),
            encoding="utf-8",
        )

        scenes_dir.mkdir(parents=True, exist_ok=True)
        references_dir = video_dir / "references"
        try:
            from image_generator import generate_topic_visual  # noqa: E402
        except Exception:
            generate_topic_visual = None  # type: ignore[assignment]

        media_items: list[Path] = []
        public_video_count = 0
        actual_tweet_count = 0
        vlm_rejected_count = 0
        for b_pos, (beat, b_dur) in enumerate(zip(beats, beat_durations), start=1):
            idx = int(beat.get("index") or b_pos)
            vkind = str(beat.get("visual_kind") or "public_video")

            if vkind == "tweet_card":
                tw = beat.get("tweet") or {}
                avatar_uri: str | None = None
                pfig = str(beat.get("public_figure") or tw.get("author_name") or "").strip()
                if pfig and pfig not in ("Tech Insider", "Tech News Flash", "Industry Observer"):
                    ref_info = search_public_figure_reference_image(pfig, cache_dir=references_dir)
                    if ref_info:
                        avatar_uri = ref_info.get("data_uri")
                tw_png = render_tweet_card_png(
                    str(tw.get("author_name") or "Tech News Flash"),
                    str(tw.get("handle") or "@TechNewsFlash"),
                    str(tw.get("tweet_text") or beat.get("text") or ""),
                    scenes_dir / f"beat_{idx:02d}_tweet{suffix}.png",
                    avatar_data_uri=avatar_uri,
                    time_label=str(tw.get("time_label") or ("Just now · X" if resolved_lang == "en" else "刚刚 · X")),
                    redact_names=redact_names,
                    lang=resolved_lang,
                    dry_run=False,
                )
                if tw_png is not None and tw_png.is_file():
                    media_items.append(tw_png)
                    actual_tweet_count += 1
                    continue

            if b_pos == 1 or vkind == "evidence_screenshot":
                # Beat 1 without tweet_card: prefer clean X-style breaking card for high credibility & zero leak
                if b_pos == 1 and vkind != "evidence_screenshot":
                    beat1_text = (
                        str(beat.get("text") or clean_title)
                        if resolved_lang == "en"
                        else str(beat.get("text") or source_meta.get("title") or clean_title)
                    )
                    tw_png = render_tweet_card_png(
                        "Tech News Flash",
                        "@TechNewsFlash",
                        beat1_text,
                        scenes_dir / f"beat_{idx:02d}_tweet{suffix}.png",
                        time_label="Just now · X" if resolved_lang == "en" else str(source_meta.get("published_date") or "刚刚 · X"),
                        redact_names=redact_names,
                        lang=resolved_lang,
                        dry_run=False,
                    )
                    if tw_png is not None and tw_png.is_file():
                        media_items.append(tw_png)
                        actual_tweet_count += 1
                        continue
                ev_png = scenes_dir / f"beat_{idx:02d}_evidence{suffix}.png"
                ev_headline = clean_title if resolved_lang == "en" else str(source_meta.get("title") or clean_title)
                ev_quote = str(beat.get("text") or clean_title) if resolved_lang == "en" else str(source_meta.get("lead_quote") or beat.get("text") or clean_title)
                ev_res = capture_real_evidence_screenshot(
                    ev_png,
                    source_url="" if resolved_lang == "en" else str(source_meta.get("url") or ""),
                    headline=ev_headline,
                    lead_quote=ev_quote,
                    source_name="",
                    published_date=str(source_meta.get("published_date") or ""),
                    redact_names=redact_names,
                    dry_run=False,
                )
                if ev_res.get("ok") and ev_png.is_file():
                    media_items.append(ev_png)
                    continue

            clip_mp4 = scenes_dir / f"beat_{idx:02d}.mp4"
            clip_res = fetch_public_video_clip(
                str(beat.get("video_query") or ""),
                clip_mp4,
                clip_duration_s=max(4.0, b_dur + 1.2),
                beat_text=str(beat.get("text") or ""),
                dry_run=False,
            )
            if clip_res.get("rejected_by_vlm"):
                vlm_rejected_count += 1
            if clip_res.get("ok") and clip_mp4.is_file() and clip_mp4.stat().st_size > 0:
                media_items.append(clip_mp4)
                public_video_count += 1
                continue

            # Tier 3 fallback: 16:9 1920x1080 economy landscape visual or existing bg_image
            fb_png = scenes_dir / f"beat_{idx:02d}_fb.png"
            if generate_topic_visual is not None:
                try:
                    generate_topic_visual(
                        str(beat.get("image_prompt") or title),
                        fb_png,
                        aspect="video_landscape",
                        dry_run=False,
                        fallback_image_path=bg_image,
                    )
                except Exception:
                    pass
            media_items.append(fb_png if (fb_png.is_file() and fb_png.stat().st_size > 0) else bg_image)

        active_bgm: Path | None = None
        if use_bgm:
            cut_events: list[tuple[float, str]] = [(0.05, "hit")]
            for b in beats[1:]:
                cut_events.append((float(b.get("start_s") or 0.0), "pop" if b.get("visual_kind") == "tweet_card" else "whoosh"))
            active_bgm = synthesize_ambient_bgm_wav(bgm_wav_path, duration_s, cut_events=cut_events)

        ffmpeg_cmd = build_story_letterbox_ffmpeg_cmd(
            media_items,
            audio_mp3,
            subtitles_ass,
            output_mp4,
            duration_s=duration_s,
            scene_durations=beat_durations,
            header_png=header_png,
            bgm_wav=active_bgm,
            ffmpeg_bin=ffmpeg_bin,
        )
        subprocess.run(
            ffmpeg_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=True,
        )
        channels_variant_mp4: Path | None = None
        if resolved_lang != "en":
            if channels_title_style != main_title_style:
                chan_header_png = render_story_header_png(
                    short_headline,
                    video_dir / "story_header_channels.png",
                    style=channels_title_style,
                    dry_run=False,
                )
                if chan_header_png is not None:
                    chan_out = video_dir / "short_video_channels.mp4"
                    chan_cmd = build_story_letterbox_ffmpeg_cmd(
                        media_items,
                        audio_mp3,
                        subtitles_ass,
                        chan_out,
                        duration_s=duration_s,
                        scene_durations=beat_durations,
                        header_png=chan_header_png,
                        bgm_wav=active_bgm,
                        ffmpeg_bin=ffmpeg_bin,
                    )
                    try:
                        subprocess.run(
                            chan_cmd,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=300,
                            check=True,
                        )
                        if chan_out.is_file() and chan_out.stat().st_size > 0:
                            channels_variant_mp4 = chan_out
                    except Exception:
                        channels_variant_mp4 = None
            if channels_variant_mp4 is None:
                channels_variant_mp4 = create_channels_video_variant(
                    output_mp4,
                    video_dir / "short_video_channels.mp4",
                    dry_run=False,
                    ffmpeg_bin=ffmpeg_bin,
                )
        meta = {
            "ok": True,
            "draft_only": DRAFT_ONLY,
            "steady_mode": True,
            "video_mode": "story_broll",
            "title_style": resolved_title_style,
            "main_title_style": main_title_style,
            "channels_title_style": channels_title_style,
            "short_headline": short_headline,
            "estimated_cost_cny": 0.10,
            "full_happywan_applied": False,
            "dialogue_mode": dialogue,
            "i2v_applied": False,
            "public_video_count": public_video_count,
            "tweet_card_count": actual_tweet_count,
            "vlm_rejected_count": vlm_rejected_count,
            "tts_provider": tts_provider,
            "tts_model": tts_model_used,
            "tts_voice": tts_voice_used,
            "status": "video_generated",
            "title": title,
            "voice": voice,
            "voice_rate": rate,
            "scene_count": len(media_items),
            "scene_durations": beat_durations,
            "scenes": beats,
            "duration_s": duration_s,
            "audio_mp3": str(audio_mp3),
            "bgm_wav": str(active_bgm) if active_bgm else None,
            "subtitles_srt": str(subtitles_srt),
            "subtitles_ass": str(subtitles_ass),
            "video_mp4": str(output_mp4),
            "channels_video_mp4": str(channels_variant_mp4) if channels_variant_mp4 else None,
            "ffmpeg_cmd": ffmpeg_cmd,
        }
        meta_json.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {**meta, "meta_json": str(meta_json)}

    segments = build_scene_segments(caption_lines, title=title, target_scenes=scene_count)
    segments = enrich_scenes_with_deepseek(title, segments, dry_run=dry_run)
    segments = assign_scene_visual_types(segments)

    keypoint_card_count = sum(1 for seg in segments if seg["visual_type"] != "ai_photo")
    ai_photo_count = len(segments) - keypoint_card_count

    if dry_run:
        duration_s = _estimate_duration_s(spoken_script)
        line_timings, scene_durations = compute_exact_line_and_scene_timings(
            caption_lines, segments, duration_s, sentence_timings=None
        )
        subtitles_srt.write_text(
            build_srt_from_lines(caption_lines, duration_s, line_timings=line_timings),
            encoding="utf-8",
        )
        subtitles_ass.write_text(
            build_english_ass_subtitles(
                [{"start": s, "end": e, "text": txt} for s, e, txt in line_timings],
                box_background=False,
            )
            if resolved_lang == "en"
            else build_kinetic_ass_from_lines(caption_lines, duration_s, title=title, line_timings=line_timings),
            encoding="utf-8",
        )
        planned_images = [
            scenes_dir / f"scene_{seg['index']:02d}.png" for seg in segments
        ]
        if resolved_mode == "full_happywan":
            ffmpeg_cmd = build_full_video_overlay_ffmpeg_cmd(
                video_dir / "full_happywan_raw.mp4",
                audio_mp3,
                subtitles_ass,
                output_mp4,
                duration_s=duration_s,
                bgm_wav=bgm_wav_path if use_bgm else None,
            )
        else:
            ffmpeg_cmd = build_multi_scene_ffmpeg_cmd(
                planned_images,
                audio_mp3,
                subtitles_ass,
                output_mp4,
                duration_s=duration_s,
                bgm_wav=bgm_wav_path if use_bgm else None,
                scene_durations=scene_durations,
            )
        est_cost = estimate_video_cost_cny(resolved_mode, duration_s=duration_s, ai_photo_count=ai_photo_count)
        meta = {
            "ok": True,
            "draft_only": DRAFT_ONLY,
            "steady_mode": True,
            "video_mode": resolved_mode,
            "lang": resolved_lang,
            "estimated_cost_cny": est_cost,
            "full_happywan_applied": False,
            "dialogue_mode": dialogue,
            "i2v_applied": False,
            "i2v_info": {"ok": False, "skipped": True, "reason": "dry_run"},
            "status": "dry_run_ok",
            "title": title,
            "voice": voice,
            "voice_rate": rate,
            "background_image": str(bg_image),
            "scene_count": len(planned_images),
            "ai_photo_count": ai_photo_count,
            "keypoint_card_count": keypoint_card_count,
            "scene_durations": scene_durations,
            "scene_images": [str(p) for p in planned_images],
            "scenes": segments,
            "duration_s": duration_s,
            "caption_lines_count": len(caption_lines),
            "audio_mp3": str(audio_mp3),
            "bgm_wav": str(bgm_wav_path) if use_bgm else None,
            "subtitles_srt": str(subtitles_srt),
            "subtitles_ass": str(subtitles_ass),
            "video_mp4": str(output_mp4),
            "ffmpeg_cmd": ffmpeg_cmd,
        }
        meta_json.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {**meta, "meta_json": str(meta_json)}

    # Live synthesis mode: lazy-import edge_tts and invoke ffmpeg
    try:
        import edge_tts as _edge_tts_check  # noqa: F401  # type: ignore[import-not-found]
    except ImportError:
        return {
            "ok": False,
            "draft_only": DRAFT_ONLY,
            "status": "missing_dependency",
            "error": "未安装 edge-tts，请先执行安装命令：py -3 -m pip install edge-tts",
        }

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return {
            "ok": False,
            "draft_only": DRAFT_ONLY,
            "status": "missing_dependency",
            "error": "未检测到系统 ffmpeg，请确认已安装并加入 PATH",
        }

    if not bg_image.is_file():
        return {
            "ok": False,
            "draft_only": DRAFT_ONLY,
            "status": "missing_image",
            "error": f"未找到竖屏背景图（visuals/hero_portrait.png 或 card_01.png）: {bg_image}",
        }

    tts_provider = "edge_tts"
    tts_model_used = "edge-tts"
    tts_voice_used = voice
    if dialogue:
        turns = build_dialogue_turns(caption_lines, host_voice=voice, cohost_voice=active_cohost_voice)
        sentence_timings = asyncio.run(_synthesize_dialogue_edge_tts(turns, audio_mp3, rate=rate))
        duration_s = _probe_audio_duration(audio_mp3, spoken_script)
    else:
        tts_res = (
            synthesize_bailian_tts_lines(caption_lines, audio_mp3, dry_run=False)
            if resolved_lang != "en"
            else {"ok": False}
        )
        if tts_res.get("ok"):
            tts_provider = "bailian_tts"
            tts_model_used = str(tts_res.get("model") or DEFAULT_BAILIAN_TTS_MODEL)
            tts_voice_used = str(tts_res.get("voice") or DEFAULT_BAILIAN_TTS_VOICE)
            sentence_timings = list(tts_res.get("sentence_timings") or [])
            duration_s = float(tts_res.get("duration_s") or _probe_audio_duration(audio_mp3, spoken_script))
        else:
            tts_text = _join_lines_for_sentence_boundaries(caption_lines, lang=resolved_lang) or spoken_script
            sentence_timings = asyncio.run(_synthesize_edge_tts(tts_text, voice, audio_mp3, rate=rate))
            duration_s = _probe_audio_duration(audio_mp3, spoken_script)
    line_timings, scene_durations = compute_exact_line_and_scene_timings(
        caption_lines, segments, duration_s, sentence_timings=sentence_timings
    )
    title_card_png = render_opening_title_png(
        title,
        video_dir / f"title_card{suffix}.png",
        style=main_title_style,
        lang=resolved_lang,
        dry_run=False,
    )
    subtitles_srt.write_text(
        build_srt_from_lines(caption_lines, duration_s, line_timings=line_timings),
        encoding="utf-8",
    )
    subtitles_ass.write_text(
        build_english_ass_subtitles(
            [{"start": s, "end": e, "text": txt} for s, e, txt in line_timings],
            box_background=False,
        )
        if resolved_lang == "en"
        else build_kinetic_ass_from_lines(
            caption_lines,
            duration_s,
            title=title,
            include_opening_title=(title_card_png is None),
            line_timings=line_timings,
        ),
        encoding="utf-8",
    )

    active_bgm: Path | None = None
    if use_bgm:
        cut_events: list[tuple[float, str]] = [(0.05, "hit")]
        for seg in segments[1:]:
            ev_t = float(seg.get("start_s") or 0.0)
            ev_kind = "pop" if seg.get("visual_type") != "ai_photo" else "whoosh"
            cut_events.append((ev_t, ev_kind))
        active_bgm = synthesize_ambient_bgm_wav(bgm_wav_path, duration_s, cut_events=cut_events)

    # Generate visual assets according to 3-tier video_mode
    scenes_dir.mkdir(parents=True, exist_ok=True)
    references_dir = video_dir / "references"
    try:
        from image_generator import generate_topic_visual  # noqa: E402
    except Exception:
        generate_topic_visual = None  # type: ignore[assignment]

    def _render_single_scene(seg: dict[str, Any]) -> Path:
        scene_path = scenes_dir / f"scene_{seg['index']:02d}.png"
        generated_ok = False
        vtype = str(seg.get("visual_type") or "ai_photo")
        if vtype != "ai_photo":
            card_png = render_rich_visual_card_png(
                vtype,
                seg["text"],
                scene_path,
                title=title,
                index=int(seg["index"]),
                dry_run=False,
            )
            generated_ok = card_png is not None and card_png.is_file() and card_png.stat().st_size > 0

        if not generated_ok:
            ref_data_uri: str | None = None
            public_figure = str(seg.get("public_figure") or "").strip()
            if public_figure:
                ref_info = search_public_figure_reference_image(public_figure, cache_dir=references_dir)
                if ref_info:
                    ref_data_uri = ref_info.get("data_uri")
                    seg["reference_image_url"] = ref_info.get("source_url")
            if generate_topic_visual is not None:
                try:
                    generate_topic_visual(
                        seg["image_prompt"],
                        scene_path,
                        aspect="video_portrait",
                        dry_run=False,
                        fallback_image_path=bg_image,
                        reference_image_data_uri=ref_data_uri,
                    )
                except Exception:
                    pass
            generated_ok = scene_path.is_file() and scene_path.stat().st_size > 0
        return scene_path if generated_ok else bg_image

    scene_images: list[Path] = []
    i2v_applied = False
    full_happywan_applied = False
    i2v_info: dict[str, Any] = {"ok": False, "skipped": True, "reason": resolved_mode}
    ffmpeg_cmd: list[str] = []

    if resolved_mode == "full_happywan":
        first_frame = _render_single_scene(segments[0])
        scene_images.append(first_frame)
        full_dur = max(5, min(45, int(round(duration_s))))
        full_prompt = build_full_happywan_prompt(title, caption_lines)
        full_raw_mp4 = video_dir / "full_happywan_raw.mp4"
        i2v_info = generate_happywan_i2v_clip(
            first_frame,
            full_prompt,
            full_raw_mp4,
            duration=full_dur,
            dry_run=False,
            max_wait_s=600.0,
        )
        if i2v_info.get("ok") and full_raw_mp4.is_file() and full_raw_mp4.stat().st_size > 0:
            full_happywan_applied = True
            i2v_applied = True
            ffmpeg_cmd = build_full_video_overlay_ffmpeg_cmd(
                full_raw_mp4,
                audio_mp3,
                subtitles_ass,
                output_mp4,
                duration_s=duration_s,
                title_card_png=title_card_png,
                bgm_wav=active_bgm,
                ffmpeg_bin=ffmpeg_bin,
            )
        else:
            # Safe fallback to steady_12 if full HappyWan fails or is unconfigured
            for seg in segments[1:]:
                scene_images.append(_render_single_scene(seg))
            ffmpeg_cmd = build_multi_scene_ffmpeg_cmd(
                scene_images,
                audio_mp3,
                subtitles_ass,
                output_mp4,
                duration_s=duration_s,
                ffmpeg_bin=ffmpeg_bin,
                title_card_png=title_card_png,
                bgm_wav=active_bgm,
                scene_durations=scene_durations,
            )
    else:
        for seg in segments:
            scene_images.append(_render_single_scene(seg))
        if resolved_mode == "opening_i2v" and scene_images and scene_images[0].is_file() and scene_images[0].suffix.lower() != ".mp4":
            first_prompt = str(segments[0].get("image_prompt") or title).strip()
            motion_prompt = (
                f"{first_prompt}，镜头缓慢自然推进，人物神态自然微动、真实电影感呼吸与光影流动，无文字无水印"
            )
            i2v_mp4 = scenes_dir / "scene_01_motion.mp4"
            i2v_info = generate_opening_i2v_clip(
                scene_images[0],
                motion_prompt,
                i2v_mp4,
                duration=5,
                dry_run=False,
            )
            if i2v_info.get("ok") and i2v_mp4.is_file() and i2v_mp4.stat().st_size > 0:
                scene_images[0] = i2v_mp4
                i2v_applied = True

        ffmpeg_cmd = build_multi_scene_ffmpeg_cmd(
            scene_images,
            audio_mp3,
            subtitles_ass,
            output_mp4,
            duration_s=duration_s,
            ffmpeg_bin=ffmpeg_bin,
            title_card_png=title_card_png,
            bgm_wav=active_bgm,
            scene_durations=scene_durations,
        )

    subprocess.run(
        ffmpeg_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=True,
    )
    channels_variant_mp4: Path | None = None
    if resolved_lang != "en":
        if channels_title_style != main_title_style:
            chan_title_png = render_opening_title_png(
                title,
                video_dir / "title_card_channels.png",
                style=channels_title_style,
                dry_run=False,
            )
            if chan_title_png is not None:
                chan_out = video_dir / "short_video_channels.mp4"
                if full_happywan_applied and (scenes_dir / "full_happywan_raw.mp4").is_file():
                    chan_cmd = build_full_video_overlay_ffmpeg_cmd(
                        scenes_dir / "full_happywan_raw.mp4",
                        audio_mp3,
                        subtitles_ass,
                        chan_out,
                        duration_s=duration_s,
                        title_card_png=chan_title_png,
                        bgm_wav=active_bgm,
                        ffmpeg_bin=ffmpeg_bin,
                    )
                else:
                    chan_cmd = build_multi_scene_ffmpeg_cmd(
                        scene_images,
                        audio_mp3,
                        subtitles_ass,
                        chan_out,
                        duration_s=duration_s,
                        ffmpeg_bin=ffmpeg_bin,
                        title_card_png=chan_title_png,
                        bgm_wav=active_bgm,
                        scene_durations=scene_durations,
                    )
                try:
                    subprocess.run(
                        chan_cmd,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=300,
                        check=True,
                    )
                    if chan_out.is_file() and chan_out.stat().st_size > 0:
                        channels_variant_mp4 = chan_out
                except Exception:
                    channels_variant_mp4 = None
        if channels_variant_mp4 is None:
            channels_variant_mp4 = create_channels_video_variant(
                output_mp4,
                video_dir / "short_video_channels.mp4",
                dry_run=False,
                ffmpeg_bin=ffmpeg_bin,
            )

    est_cost = estimate_video_cost_cny(resolved_mode, duration_s=duration_s, ai_photo_count=ai_photo_count)
    meta = {
        "ok": True,
        "draft_only": DRAFT_ONLY,
        "steady_mode": True,
        "video_mode": resolved_mode,
        "title_style": resolved_title_style,
        "main_title_style": main_title_style,
        "channels_title_style": channels_title_style,
        "lang": resolved_lang,
        "estimated_cost_cny": est_cost,
        "full_happywan_applied": full_happywan_applied,
        "dialogue_mode": dialogue,
        "tts_provider": tts_provider,
        "tts_model": tts_model_used,
        "tts_voice": tts_voice_used,
        "i2v_applied": i2v_applied,
        "i2v_info": i2v_info,
        "status": "video_generated",
        "title": title,
        "voice": voice,
        "voice_rate": rate,
        "background_image": str(bg_image),
        "scene_count": len(scene_images),
        "ai_photo_count": ai_photo_count,
        "keypoint_card_count": keypoint_card_count,
        "scene_durations": scene_durations,
        "scene_images": [str(p) for p in scene_images],
        "scenes": segments,
        "duration_s": duration_s,
        "caption_lines_count": len(caption_lines),
        "audio_mp3": str(audio_mp3),
        "bgm_wav": str(active_bgm) if active_bgm else None,
        "subtitles_srt": str(subtitles_srt),
        "subtitles_ass": str(subtitles_ass),
        "video_mp4": str(output_mp4),
        "channels_video_mp4": str(channels_variant_mp4) if channels_variant_mp4 else None,
        "ffmpeg_cmd": ffmpeg_cmd,
    }
    meta_json.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {**meta, "meta_json": str(meta_json)}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Synthesize Plan-B steady multi-scene 9:16 vertical short video (.mp4) with kinetic ASS & BGM (DRAFT_ONLY)."
    )
    parser.add_argument("--draft-dir", required=True, help="Path to a generated draft bundle directory")
    parser.add_argument("--voice", default=DEFAULT_VOICE, help="edge-tts voice name (default: %(default)s)")
    parser.add_argument("--rate", default=DEFAULT_VOICE_RATE, help="edge-tts speech rate (default: %(default)s)")
    parser.add_argument("--scenes", type=int, default=DEFAULT_SCENE_COUNT, help="Number of visual scenes (default: %(default)s)")
    parser.add_argument("--no-bgm", action="store_true", help="Disable ambient background music mixing")
    parser.add_argument(
        "--title-style",
        default=DEFAULT_TITLE_CARD_STYLE,
        choices=list(TITLE_CARD_STYLES),
        help="Opening title card style (auto | apple_glass | frameless_cinema | magazine_highlight | editorial_cinema)",
    )
    parser.add_argument("--no-i2v", action="store_true", help="Disable opening I2V clip (maps to steady_12 mode)")
    parser.add_argument(
        "--video-mode",
        choices=VIDEO_MODES,
        default=None,
        help="3-tier video mode: opening_i2v | steady_12 | full_happywan",
    )
    parser.add_argument("--dialogue", action="store_true", help="Enable optional two-voice host/co-host dialogue mode")
    parser.add_argument("--lang", choices=("zh", "en"), default="zh", help="Video language: zh | en (default: zh)")
    parser.add_argument("--output-filename", default=None, help="Optional output filename inside video/ directory")
    parser.add_argument("--dry-run", action="store_true", help="Offline dry-run (generates SRT/ASS/meta & previews ffmpeg cmd)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    res = generate_short_video_for_bundle(
        args.draft_dir,
        voice=args.voice,
        rate=args.rate,
        scene_count=args.scenes,
        use_bgm=not args.no_bgm,
        dialogue=args.dialogue,
        enable_i2v=not args.no_i2v,
        video_mode=args.video_mode,
        title_style=args.title_style,
        lang=args.lang,
        output_filename=args.output_filename,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok", False) else 1


if __name__ == "__main__":
    raise SystemExit(main())
