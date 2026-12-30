#!/usr/bin/env python3
"""Daily 3-platform (Xiaohongshu / Douyin / WeChat OA) draft generator + 3:4 card renderer.

Pure Python 3 stdlib CLI. Draft-only by design: never publishes or sends public posts/DMs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# Allow running both as `python scripts/generate_daily_drafts.py` and as a module
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from card_renderer import (  # noqa: E402
    WECHAT_COVER_HEIGHT,
    WECHAT_COVER_WIDTH,
    WECHAT_DIAGRAM_HEIGHT,
    WECHAT_DIAGRAM_WIDTH,
    markdown_to_wechat_html,
    render_card_html,
    render_html_to_png,
    render_wechat_cover_html,
    render_wechat_diagram_html,
)
from image_generator import (  # noqa: E402
    discover_local_assets,
    generate_topic_visual,
    image_file_to_data_uri,
)


TRAFFIC_FORBIDDEN_RE = re.compile(
    r"(微信|vx|v信|威信|手机号|加我|加微|二维码)", re.IGNORECASE
)
AD_LAW_FORBIDDEN_RE = re.compile(
    r"(第一|全网最低|100%有效|绝对有效|国家级)", re.IGNORECASE
)


def select_topic(topics_data: dict[str, Any], topic_id: str | None = None, today: dt.date | None = None) -> dict[str, Any]:
    topics = topics_data.get("topics") or []
    if not topics:
        raise ValueError("topics list is empty")
    if topic_id:
        for item in topics:
            if item.get("id") == topic_id:
                return item
        raise ValueError(f"topic_id not found: {topic_id}")
    ref_date = today or dt.date.today()
    return topics[ref_date.toordinal() % len(topics)]


def build_deepseek_prompts(brand: dict[str, Any], topic: dict[str, Any]) -> tuple[str, str]:
    selling_points = "\n".join(f"- {p}" for p in brand.get("selling_points", []))
    extra_words = "、".join(brand.get("extra_forbidden_words", []))
    persona = brand.get("persona") or {}
    persona_identity = str(persona.get("identity") or "真实使用并乐于分享体验的创作者").strip()
    persona_tone = str(persona.get("tone") or "真诚口语、有画面感、像朋友安利，拒绝推销官腔").strip()
    avoid_cliches = "、".join(str(c).strip() for c in (persona.get("avoid_cliches") or []) if str(c).strip())

    system_prompt = (
        "你是资深多平台中文内容策划与合规编辑。请根据给定的人设、产品定位与今日选题，"
        "一次性输出严格合法的 JSON 对象（不要输出 Markdown 代码块或任何多余解释），"
        "包含 xiaohongshu、douyin、wechat 三个真正拉开风格差异的高互动版本。\n\n"
        "写作人设与去广告腔要求：\n"
        f"- 账号人设：{persona_identity}\n"
        f"- 表达语气：{persona_tone}\n"
        f"- 禁用官腔/硬广套话：{avoid_cliches or '重磅推出、颠覆行业、全方位赋能、史诗级'}\n\n"
        "三平台差异化爆款结构要求：\n"
        '1. "xiaohongshu": {"title": "不超过20个汉字的吸睛标题", '
        '"body": "强共鸣痛点开头 + 2-3个具体生活/使用画面 + 温和评论互动钩子，严禁冰冷参数堆砌与硬广腔", '
        '"tags": ["4-6个精准搜索标签"], '
        '"cards": [{"type": "cover"|"point", "diagram_type": "flow|compare|matrix (仅point内页可选，按语义选择步骤流程/对比矩阵/要点拆解，不强加科技或AI装饰)", "title": "卡片大标题", "subtitle": "副标题", "points": ["要点1", "要点2"]}] (3-4页)}\n'
        '2. "douyin": {"title": "短视频/图文标题", "hook": "前3秒黄金反差或强共鸣钩子", '
        '"body": "短句分行呼吸感（每行尽量不超过18字），口语节奏鲜明", '
        '"cta_comment": "高回复率评论互动引导话术", "tags": ["标签1", "标签2", "标签3"], "cards": [...] (3-4页，point内页可带 diagram_type: flow|compare|matrix)}\n'
        '3. "wechat": {"title": "公众号长文标题", "digest": "50字以内摘要", '
        '"markdown_body": "有温度的场景故事引入 + 3个清晰 ## 小标题拆解体验细节 + 至少1处 > 金句引用块 + 温暖自然收尾"}\n'
        '4. "channels": {"title": "不超过25字的强转发欲视频号标题", '
        '"spoken_script": "30-45秒温暖生活化口播与分镜脚本（含镜头提示）", '
        '"caption": "视频号动态配文 + 引导点赞/转发/评论互动话术", '
        '"tags": ["3-5个微信搜一搜话题"], '
        '"cards": [{"type": "cover"|"point", "diagram_type": "flow|compare|matrix (仅point内页可选)", "title": "分镜卡标题", "subtitle": "副标题", "points": ["画面/要点1", "画面/要点2"]}] (3-4页)}\n'
        '5. "visual_brief": {"badge_text": "2-6字贴合标题的自然短签(如 免费体验 / 效率清单)", '
        '"image_prompt": "必须严格吻合今日标题内容的英文电影海报级构图提示词：冷暖光影对比、景深虚化、顶部大片干净留白供叠加海报标题、画面零文字、绝不强加无关科技/赛博/AI元素", '
        '"keywords": ["主题关键词1", "主题关键词2", "主题关键词3"]}\n\n'
        "严格合规与广告法约束：\n"
        "- 全文严禁出现引流违禁词：微信、vx、V信、威信、手机号、加我、加微、二维码。\n"
        "- 全文严禁出现广告法极限词：第一、全网最低、100%有效、绝对有效、国家级。\n"
        f"- 品牌补充禁用词：{extra_words or '无'}。"
    )

    user_prompt = (
        f"品牌/产品：{brand.get('name', '')}\n"
        f"核心定位：{brand.get('positioning', '')}\n"
        f"目标用户：{brand.get('target_audience', '')}\n"
        f"创作人设：{persona_identity}（{persona_tone}）\n"
        f"核心卖点：\n{selling_points}\n\n"
        f"今日选题 ID：{topic.get('id', '')}\n"
        f"选题标题：{topic.get('title', '')}\n"
        f"切入角度：{topic.get('angle', '')}\n"
        f"互动引导方向：{topic.get('cta_hint', '')}"
    )
    return system_prompt, user_prompt


def build_dry_run_payload(brand: dict[str, Any], topic: dict[str, Any]) -> dict[str, Any]:
    brand_name = brand.get("name", "效率助手")
    topic_title = topic.get("title", "日常工作流拆解")
    angle = topic.get("angle", "减少重复劳动并保留人工把关")
    cta = topic.get("cta_hint", "欢迎在评论区交流你的使用经验")
    points = brand.get("selling_points") or [
        "沉淀可复用模板，减少每天重复排版耗时",
        "采用半自动人工确认机制，兼顾效率与安全",
        "清晰拆分三平台表达，避免生硬搬运",
    ]

    xhs_title = topic_title[:18] if len(topic_title) > 20 else topic_title
    return {
        "xiaohongshu": {
            "title": xhs_title,
            "body": (
                f"最近把下班后的内容准备流程重新理了一遍，核心就一个思路：{angle}。\n\n"
                f"用 {brand_name} 跑了一周后，最大感受是不再对着空白文档发呆：\n"
                f"1. {points[0]}\n"
                f"2. {points[1] if len(points) > 1 else points[0]}\n"
                f"3. 所有草稿都会先落到本地目录，人工看一遍顺眼了再决定要不要发。\n\n"
                f"{cta}"
            ),
            "tags": ["效率工具", "内容创作", "自媒体运营", "工作流复盘"],
            "cards": [
                {
                    "type": "cover",
                    "title": xhs_title,
                    "subtitle": "把重复工作交给模板，把判断力留给自己",
                    "points": points[:3],
                },
                {
                    "type": "point",
                    "title": "步骤一：固定选题与角度",
                    "subtitle": "每天不再从零想今天写什么",
                    "points": [
                        f"今日切入点：{angle}",
                        "提前准备 3-5 条真实场景选题循环复用",
                        "每条选题明确目标读者与互动问题",
                    ],
                },
                {
                    "type": "point",
                    "title": "步骤二：草稿先审核再发布",
                    "subtitle": "稳步推进比机械日更更重要",
                    "points": [
                        "自动生成差异化正文与 3:4 清爽图文卡片",
                        "本地合规词自检，提前标出敏感表述",
                        "人工确认语气自然后再手动发出",
                    ],
                },
            ],
        },
        "douyin": {
            "title": f"别再手动熬夜排版了：{xhs_title}",
            "hook": "你是不是每次想更新，光排版找图就耗掉一小时？今天拆解一套 20 分钟出草稿的轻量做法。",
            "body": (
                f"很多创作者断更，不是没东西写，而是重复步骤太消耗精力。\n"
                f"我现在用 {brand_name} 的思路分三步：\n"
                f"步骤一，选题提前写进清单；\n"
                f"步骤二，按平台习惯自动拆出短句与 3:4 卡片；\n"
                f"步骤三，只生成草稿不乱发，人工看一眼确认再发，既省时间又踏实。"
            ),
            "cta_comment": cta,
            "tags": ["效率提升", "创作日常", "图文模板"],
            "cards": [
                {
                    "type": "cover",
                    "title": "20分钟搞定三平台草稿",
                    "subtitle": "轻量半自动工作流拆解",
                    "points": ["选题轮询不卡壳", "自动生成 3:4 卡片", "人工审核后再发出"],
                },
                {
                    "type": "point",
                    "title": "为什么坚持草稿优先？",
                    "subtitle": "先稳住内容质量，再谈效率",
                    "points": [
                        "避免 AI 幻觉直接发出去翻车",
                        "保留个人真实语气与互动温度",
                        "自动完成敏感词与极限词预检",
                    ],
                },
                {
                    "type": "point",
                    "title": "今晚就能抄走的 3 个动作",
                    "subtitle": "低门槛跑通个人内容流",
                    "points": [
                        "建一个 3 条以上的选题库 JSON",
                        "用模板批量渲染 1080×1440 图文卡",
                        "收到提醒后花 3 分钟人工润色发出",
                    ],
                },
            ],
        },
        "wechat": {
            "title": topic_title,
            "digest": f"拆解如何围绕「{angle[:24]}」搭建轻量半自动多平台内容草稿流。",
            "markdown_body": (
                f"# {topic_title}\n\n"
                f"> 很多时候阻碍我们持续输出的，不是缺乏想法，而是每次都要重复一遍琐碎的排版与格式调整。\n\n"
                f"## 一、为什么需要三平台差异化草稿\n\n"
                f"围绕 **{angle}** 这一核心场景，不同平台读者的阅读节奏并不相同：\n\n"
                f"- **小红书**：偏好 20 字内清晰标题、真诚分享口吻与 3:4 清爽卡片。\n"
                f"- **抖音图文**：前 3 秒钩子要直接，正文短句有节奏，结尾留明确互动话题。\n"
                f"- **公众号长文**：适合把背景、方法论与实操步骤讲透，方便读者收藏回看。\n\n"
                f"## 二、半自动草稿流的 3 个关键环节\n\n"
                f"1. **结构化选题库**：把品牌卖点与选题角度固定下来，按日轮询。\n"
                f"2. **代码化 3:4 卡片出图**：用统一排版规范自动产出清晰卡片，零设计门槛。\n"
                f"3. **合规自检 + 人工确认**：系统只负责准备草稿与风险提示，最终发送由人把关。\n\n"
                f"---\n\n"
                f"## 写在最后\n\n"
                f"工具的价值在于帮我们省下重复体力，让精力回到真正打动读者的表达本身。{cta}\n"
            ),
        },
        "channels": {
            "title": topic_title[:24] if len(topic_title) > 25 else topic_title,
            "spoken_script": (
                f"[镜头1·开场3秒] 晚上九点工位台灯下，对着空白屏幕发呆。"
                f"口播：下班后想顺手做点记录，最劝退的往往不是没灵感，而是每次都要重复排版。\n"
                f"[镜头2·体验展示] 展示 {brand_name} 一键生成多平台草稿与海报封面。"
                f"口播：我现在把重复流程交给模板，围绕「{angle[:22]}」直接产出四套差异化草稿。\n"
                f"[镜头3·温暖收尾] 人工微调两句后满意合上电脑。"
                f"口播：省下来的半小时留给自己和生活，这才是工具该有的温度。"
            ),
            "caption": (
                f"分享一个让我下班轻松很多的桌面小习惯：{angle}。"
                f"如果你也在找不内耗的内容节奏，不妨点个赞或转发给身边爱折腾的朋友，{cta}"
            ),
            "tags": ["桌面好物", "打工人日常", "效率习惯", "治愈系办公"],
            "cards": [
                {
                    "type": "cover",
                    "title": topic_title[:20],
                    "subtitle": "30秒看懂温暖不内耗的日常节奏",
                    "points": ["真实办公场景", "轻量省心模板", "保留人工温度"],
                },
                {
                    "type": "point",
                    "title": "分镜 01：下班后的真实痛点",
                    "subtitle": "精力有限时，先降低启动门槛",
                    "points": [
                        "镜头：台灯暖光 + 干净桌面特写",
                        f"切入点：{angle[:26]}",
                    ],
                },
                {
                    "type": "point",
                    "title": "分镜 02：省出半小时给生活",
                    "subtitle": "模板做繁琐，人工做表达",
                    "points": [
                        "自动整理正文与 3:4 电影海报首图",
                        "人工看一遍确认后再发出更踏实",
                    ],
                },
            ],
        },
        "visual_brief": {
            "badge_text": str(brand.get("badge_text") or "每日精选"),
            "image_prompt": (
                f"Cinematic movie poster photography strictly matching the story: {topic_title}, "
                "warm amber desk lamp glow contrasting with deep twilight blue ambient light, "
                "shallow depth of field, generous clean negative space in the upper third for poster title, "
                "zero text, no watermarks, no UI overlays, photorealistic editorial film still"
            ),
            "keywords": ["效率习惯", "极简工作流", "日常复盘"],
        },
    }


def _is_real_secret_value(val: str) -> bool:
    s = str(val or "").strip()
    return bool(s) and not s.startswith(("REPLACE_WITH", "REPLACE_", "CHANGE_"))


def resolve_llm_credentials() -> tuple[str, str, str]:
    """Resolve (api_key, base_url, model): explicit DEEPSEEK_API_KEY wins; else fallback to SG_GATEWAY_URL + SG_GATEWAY_TOKEN."""
    model = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat"
    explicit_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if _is_real_secret_value(explicit_key):
        base_url = (
            os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").strip().rstrip("/")
            or "https://api.deepseek.com/v1"
        )
        return explicit_key, base_url, model

    gw_token = os.environ.get("SG_GATEWAY_TOKEN", "").strip()
    gw_url = os.environ.get("SG_GATEWAY_URL", "").strip()
    if _is_real_secret_value(gw_token) and gw_url.lower().startswith(("http://", "https://")):
        base = gw_url.rstrip("/")
        base_url = base if base.lower().endswith("/v1") else f"{base}/v1"
        return gw_token, base_url, model

    return "", "", ""


def call_deepseek(system_prompt: str, user_prompt: str, timeout: int = 60) -> dict[str, Any]:
    api_key, base_url, model = resolve_llm_credentials()
    if not api_key:
        raise RuntimeError(
            "DEEPSEEK_API_KEY (or SG_GATEWAY_URL + SG_GATEWAY_TOKEN) is missing or still a placeholder"
        )

    endpoint = f"{base_url.rstrip('/')}/chat/completions"

    body = json.dumps(
        {
            "model": model,
            "temperature": 0.6,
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
        raw = resp.read().decode("utf-8")
    parsed = json.loads(raw)
    content = parsed["choices"][0]["message"]["content"]
    return json.loads(content)


def _iter_strings(obj: Any, prefix: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, str):
        found.append((prefix, obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            sub = f"{prefix}.{k}" if prefix else str(k)
            found.extend(_iter_strings(v, sub))
    elif isinstance(obj, list):
        for idx, v in enumerate(obj):
            sub = f"{prefix}[{idx}]"
            found.extend(_iter_strings(v, sub))
    return found


def scan_compliance(
    payload: dict[str, Any],
    extra_forbidden: list[str] | None = None,
    avoid_cliches: list[str] | None = None,
) -> list[dict[str, str]]:
    """Scan all 3 platforms for traffic-diversion words, ad-law superlatives, brand forbidden words, and cliches."""
    warnings: list[dict[str, str]] = []
    extra_list = [w.strip() for w in (extra_forbidden or []) if str(w).strip()]
    extra_re = (
        re.compile("(" + "|".join(re.escape(w) for w in extra_list) + ")", re.IGNORECASE)
        if extra_list
        else None
    )
    cliche_list = [w.strip() for w in (avoid_cliches or []) if str(w).strip()]
    cliche_re = (
        re.compile("(" + "|".join(re.escape(w) for w in cliche_list) + ")", re.IGNORECASE)
        if cliche_list
        else None
    )

    for platform in ("xiaohongshu", "douyin", "wechat", "channels"):
        section = payload.get(platform)
        if not section:
            continue
        for field_path, text in _iter_strings(section):
            for category, pattern in (
                ("引流违禁词", TRAFFIC_FORBIDDEN_RE),
                ("广告法高危极限词", AD_LAW_FORBIDDEN_RE),
                ("品牌自定义禁用词", extra_re),
                ("官腔/硬广词提醒", cliche_re),
            ):
                if pattern is None:
                    continue
                for match in pattern.finditer(text):
                    start = max(0, match.start() - 10)
                    end = min(len(text), match.end() + 10)
                    warnings.append(
                        {
                            "platform": platform,
                            "field": field_path,
                            "category": category,
                            "matched": match.group(0),
                            "snippet": text[start:end].replace("\n", " "),
                        }
                    )
    return warnings


def send_wecom_notification(markdown_content: str, timeout: int = 10) -> bool:
    webhook = os.environ.get("WECOM_WEBHOOK_URL", "").strip()
    if not webhook or webhook.startswith("REPLACE_WITH"):
        return False
    body = json.dumps(
        {"msgtype": "markdown", "markdown": {"content": markdown_content}},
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


def _render_platform_cards(
    cards: list[dict[str, Any]],
    cards_dir: Path,
    *,
    brand_name: str,
    theme: str,
    render_png: bool,
    visual_uri: str | None = None,
    logo_uri: str | None = None,
    badge_text: str | None = None,
) -> list[dict[str, Any]]:
    cards_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    total = len(cards)
    for idx, card in enumerate(cards, start=1):
        card_type = card.get("type") or ("cover" if idx == 1 else "point")
        diagram_type = card.get("diagram_type")
        html_str = render_card_html(
            card_type=card_type,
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
            diagram_type=diagram_type,
        )
        html_path = cards_dir / f"card_{idx:02d}.html"
        png_path = cards_dir / f"card_{idx:02d}.png"
        html_path.write_text(html_str, encoding="utf-8")
        png_res = render_html_to_png(html_path, png_path, render_png=render_png)
        results.append(
            {
                "index": idx,
                "type": card_type,
                "diagram_type": diagram_type or "auto",
                "html": str(html_path),
                "png_rendered": png_res["png_rendered"],
                "png": png_res["png_path"],
                "png_reason": png_res["reason"],
            }
        )
    return results


def run_pipeline(
    *,
    topics_path: Path,
    topic_id: str | None = None,
    out_dir: Path = Path("drafts"),
    dry_run: bool = False,
    no_png: bool = False,
    notify_wecom: bool = False,
    theme: str | None = None,
    assets_dir: Path | None = None,
    logo_path: Path | None = None,
    today: dt.date | None = None,
) -> dict[str, Any]:
    topics_data = json.loads(topics_path.read_text(encoding="utf-8"))
    brand = topics_data.get("brand") or {}
    topic = select_topic(topics_data, topic_id=topic_id, today=today)
    run_date = (today or dt.date.today()).isoformat()

    if dry_run:
        payload = build_dry_run_payload(brand, topic)
    else:
        sys_prompt, usr_prompt = build_deepseek_prompts(brand, topic)
        payload = call_deepseek(sys_prompt, usr_prompt)

    warnings = scan_compliance(
        payload,
        extra_forbidden=brand.get("extra_forbidden_words"),
        avoid_cliches=(brand.get("persona") or {}).get("avoid_cliches"),
    )

    bundle_dir = out_dir / run_date / str(topic["id"])
    xhs_dir = bundle_dir / "xiaohongshu"
    dy_dir = bundle_dir / "douyin"
    wx_dir = bundle_dir / "wechat"
    ch_dir = bundle_dir / "channels"
    for d in (xhs_dir, dy_dir, wx_dir, ch_dir):
        d.mkdir(parents=True, exist_ok=True)

    render_png = not no_png
    brand_name = str(brand.get("name", ""))
    resolved_theme = theme or str(brand.get("theme") or "cinematic_poster")

    resolved_assets_dir = (
        assets_dir
        if assets_dir is not None
        else (Path(str(brand["assets_dir"])) if brand.get("assets_dir") else None)
    )
    local_assets = discover_local_assets(resolved_assets_dir)
    effective_logo_path = logo_path or local_assets["logo"]
    logo_uri = image_file_to_data_uri(effective_logo_path) if effective_logo_path else None
    fallback_portrait = local_assets["portrait"]
    fallback_landscape = local_assets["landscape"]

    # Topic-driven visual generation: copy & visual_brief first, then synthesize visuals
    visual_brief = payload.get("visual_brief") or {}
    badge_text = (
        str(visual_brief.get("badge_text") or brand.get("badge_text") or "").strip() or None
    )
    image_prompt = str(
        visual_brief.get("image_prompt")
        or f"Cinematic movie poster photography matching {topic.get('title', '')}, warm and cool lighting contrast, clean top negative space for title, zero text"
    ).strip()

    visuals_dir = bundle_dir / "visuals"
    visuals_dir.mkdir(parents=True, exist_ok=True)
    portrait_visual = generate_topic_visual(
        image_prompt,
        visuals_dir / "hero_portrait.png",
        aspect="portrait",
        dry_run=dry_run,
        fallback_image_path=fallback_portrait,
    )
    landscape_visual = generate_topic_visual(
        image_prompt,
        visuals_dir / "hero_landscape.png",
        aspect="landscape",
        dry_run=dry_run,
        fallback_image_path=fallback_landscape,
    )

    xhs_data = payload["xiaohongshu"]
    xhs_cards = _render_platform_cards(
        xhs_data.get("cards") or [],
        xhs_dir / "cards",
        brand_name=brand_name,
        theme=resolved_theme,
        render_png=render_png,
        visual_uri=portrait_visual["data_uri"],
        logo_uri=logo_uri,
        badge_text=badge_text,
    )
    (xhs_dir / "post.json").write_text(
        json.dumps(
            {**xhs_data, "rendered_cards": xhs_cards, "compliance_warnings": [w for w in warnings if w["platform"] == "xiaohongshu"]},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    dy_data = payload["douyin"]
    dy_cards = _render_platform_cards(
        dy_data.get("cards") or [],
        dy_dir / "cards",
        brand_name=brand_name,
        theme=resolved_theme,
        render_png=render_png,
        visual_uri=portrait_visual["data_uri"],
        logo_uri=logo_uri,
        badge_text=badge_text,
    )
    (dy_dir / "post.json").write_text(
        json.dumps(
            {**dy_data, "rendered_cards": dy_cards, "compliance_warnings": [w for w in warnings if w["platform"] == "douyin"]},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    wx_data = payload["wechat"]
    wx_md = str(wx_data.get("markdown_body", ""))
    wx_title = str(wx_data.get("title", ""))
    wx_digest = str(wx_data.get("digest", ""))
    wx_html = markdown_to_wechat_html(wx_md, title=wx_title, brand_name=brand_name)
    (wx_dir / "article.md").write_text(wx_md, encoding="utf-8")
    (wx_dir / "article.html").write_text(wx_html, encoding="utf-8")

    wx_cover_html_path = wx_dir / "cover.html"
    wx_cover_png_path = wx_dir / "cover.png"
    wx_cover_html = render_wechat_cover_html(
        title=wx_title,
        subtitle=wx_digest,
        brand_name=brand_name,
        theme=resolved_theme,
        visual_uri=landscape_visual["data_uri"],
        logo_uri=logo_uri,
        badge_text=badge_text,
    )
    wx_cover_html_path.write_text(wx_cover_html, encoding="utf-8")
    wx_cover_res = render_html_to_png(
        wx_cover_html_path,
        wx_cover_png_path,
        width=WECHAT_COVER_WIDTH,
        height=WECHAT_COVER_HEIGHT,
        render_png=render_png,
    )

    # Extract 3-4 concise points for horizontal WeChat editorial summary diagram
    wx_diagram_points: list[str] = []
    for line in wx_md.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            heading = re.sub(r"\*\*(.+?)\*\*", r"\1", stripped[3:].strip())
            if heading:
                wx_diagram_points.append(heading)
        elif len(wx_diagram_points) < 4 and re.match(r"^(?:[-*]|\d+\.)\s+", stripped):
            bullet = re.sub(r"^(?:[-*]|\d+\.)\s+", "", stripped)
            bullet = re.sub(r"\*\*(.+?)\*\*", r"\1", bullet).strip()
            if bullet:
                wx_diagram_points.append(bullet[:48])
        if len(wx_diagram_points) >= 4:
            break
    if len(wx_diagram_points) < 3:
        for card in (xhs_data.get("cards") or [])[1:]:
            t = str(card.get("title") or "").strip()
            if t and t not in wx_diagram_points:
                wx_diagram_points.append(t)
    wx_diagram_html_path = wx_dir / "diagram.html"
    wx_diagram_png_path = wx_dir / "diagram.png"
    wx_diagram_html = render_wechat_diagram_html(
        title=wx_title,
        points=wx_diagram_points[:4],
        subtitle=wx_digest,
        brand_name=brand_name,
        theme=resolved_theme,
    )
    wx_diagram_html_path.write_text(wx_diagram_html, encoding="utf-8")
    wx_diagram_res = render_html_to_png(
        wx_diagram_html_path,
        wx_diagram_png_path,
        width=WECHAT_DIAGRAM_WIDTH,
        height=WECHAT_DIAGRAM_HEIGHT,
        render_png=render_png,
    )

    (wx_dir / "meta.json").write_text(
        json.dumps(
            {
                "title": wx_title,
                "digest": wx_digest,
                "topic_id": topic["id"],
                "date": run_date,
                "cover_html": str(wx_cover_html_path),
                "cover_png": wx_cover_res["png_path"],
                "cover_png_rendered": bool(wx_cover_res["png_rendered"]),
                "diagram_html": str(wx_diagram_html_path),
                "diagram_png": wx_diagram_res["png_path"],
                "diagram_png_rendered": bool(wx_diagram_res["png_rendered"]),
                "compliance_warnings": [w for w in warnings if w["platform"] == "wechat"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    ch_data = payload.get("channels") or {
        "title": wx_title[:25],
        "spoken_script": "",
        "caption": wx_digest,
        "tags": xhs_data.get("tags") or [],
        "cards": xhs_data.get("cards") or [],
    }
    ch_cards = _render_platform_cards(
        ch_data.get("cards") or [],
        ch_dir / "cards",
        brand_name=brand_name,
        theme=resolved_theme,
        render_png=render_png,
        visual_uri=portrait_visual["data_uri"],
        logo_uri=logo_uri,
        badge_text=badge_text,
    )
    (ch_dir / "post.json").write_text(
        json.dumps(
            {
                **ch_data,
                "rendered_cards": ch_cards,
                "compliance_warnings": [w for w in warnings if w["platform"] == "channels"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    warnings_md = (
        "\n".join(
            f"- ⚠️ `[{w['platform']}]` **{w['category']}** 命中 `{w['matched']}`（字段 `{w['field']}`，上下文：`{w['snippet']}`）"
            for w in warnings
        )
        if warnings
        else "- ✅ 未检出引流违禁词、广告法极限词或品牌自定义禁用词。"
    )

    summary_md = (
        f"# 每日三平台草稿汇总（{run_date} / {topic['id']}）\n\n"
        f"> 模式：`{'DRY-RUN 离线模拟' if dry_run else 'DeepSeek 实时生成'}` | "
        f"状态：**仅生成本地草稿，严禁自动发布，请人工确认后手动发出**\n\n"
        f"## 四平台标题概览\n"
        f"- **小红书**：{xhs_data.get('title', '')}\n"
        f"- **抖音**：{dy_data.get('title', '')}\n"
        f"- **公众号**：{wx_data.get('title', '')}\n"
        f"- **视频号**：{ch_data.get('title', '')}\n\n"
        f"## 合规与广告法自检结果（共 {len(warnings)} 条提醒）\n"
        f"{warnings_md}\n\n"
        f"## 产出文件路径\n"
        f"- 小红书：`xiaohongshu/post.json` + `xiaohongshu/cards/`（{len(xhs_cards)} 页 3:4 卡片）\n"
        f"- 抖音：`douyin/post.json` + `douyin/cards/`（{len(dy_cards)} 页 3:4 卡片）\n"
        f"- 公众号：`wechat/article.md`、`wechat/article.html`、`wechat/cover.html`、`wechat/cover.png`、`wechat/meta.json`\n"
        f"- 视频号：`channels/post.json` + `channels/cards/`（{len(ch_cards)} 页 3:4 分镜卡）\n"
        f"- 主题主视觉：`visuals/`（`{portrait_visual['source']}` / `{landscape_visual['source']}`）\n\n"
        f"## 人工确认发送核对清单\n"
        f"- [ ] 已核对事实准确性，无 AI 幻觉与夸大承诺\n"
        f"- [ ] 已处理上方所有合规/广告法高亮提醒\n"
        f"- [ ] 已预览 3:4 卡片视觉排版与公众号粘贴样式\n"
        f"- [ ] 人工登录各平台草稿箱并点击确认发送\n"
    )
    (bundle_dir / "summary.md").write_text(summary_md, encoding="utf-8")

    wecom_sent = False
    if notify_wecom and not dry_run:
        wecom_msg = (
            f"### 📝 今日三平台草稿已就绪（{run_date}）\n"
            f"> **选题**：{topic['id']}\n"
            f"> **小红书**：{xhs_data.get('title', '')}\n"
            f"> **抖音**：{dy_data.get('title', '')}\n"
            f"> **公众号**：{wx_data.get('title', '')}\n"
            f"> **合规提醒数**：{len(warnings)}\n"
            f"> **目录**：`{bundle_dir}`\n\n"
            f"⚠️ 请人工审核草稿与合规提醒后再手动确认发送。"
        )
        wecom_sent = send_wecom_notification(wecom_msg)

    return {
        "bundle_dir": str(bundle_dir),
        "topic_id": topic["id"],
        "date": run_date,
        "compliance_warnings": warnings,
        "wecom_sent": wecom_sent,
        "xhs_cards": xhs_cards,
        "dy_cards": dy_cards,
        "channels_cards": ch_cards,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate daily 3-platform drafts (Xiaohongshu/Douyin/WeChat) and 3:4 visual cards."
    )
    parser.add_argument("--topics", default="content/topics.example.json", help="Path to topics JSON file")
    parser.add_argument("--topic-id", default=None, help="Optional topic id (defaults to daily rotation)")
    parser.add_argument("--out-dir", default="drafts", help="Output directory for generated draft bundles")
    parser.add_argument("--dry-run", action="store_true", help="Offline dry-run using built-in mock payload")
    parser.add_argument("--no-png", action="store_true", help="Skip headless browser PNG screenshot rendering")
    parser.add_argument("--notify-wecom", action="store_true", help="Send WeCom markdown notice when ready (ignored in --dry-run)")
    parser.add_argument(
        "--theme",
        default=None,
        choices=("cinematic_poster", "warm_cream", "soft_rose"),
        help="Optional visual theme (default: cinematic_poster)",
    )
    parser.add_argument(
        "--assets-dir",
        default=None,
        help="Optional local image directory for fallback hero images and logo.*",
    )
    parser.add_argument("--logo", default=None, help="Optional local brand logo image path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    result = run_pipeline(
        topics_path=Path(args.topics),
        topic_id=args.topic_id,
        out_dir=Path(args.out_dir),
        dry_run=args.dry_run,
        no_png=args.no_png,
        notify_wecom=args.notify_wecom,
        theme=args.theme,
        assets_dir=Path(args.assets_dir) if args.assets_dir else None,
        logo_path=Path(args.logo) if args.logo else None,
    )
    print(
        f"[SG-06] Generated draft bundle: {result['bundle_dir']} "
        f"(warnings={len(result['compliance_warnings'])}, wecom_sent={result['wecom_sent']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
