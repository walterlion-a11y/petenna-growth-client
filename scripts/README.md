# 每日三平台软文与 3:4 卡片生成脚本（SG-06）

本目录提供纯 Python 3 标准库实现的内容草稿引擎（零第三方 `pip` 强依赖），严格遵循**草稿优先、人工确认发送**原则，不执行任何自动发布或自动群发。

## 1. 准备选题库 & 离线干跑测试（零网络请求）

```bash
cp content/topics.example.json content/topics.json
python scripts/generate_daily_drafts.py --dry-run --no-png
```

产物将写入 `drafts/YYYY-MM-DD/<topic_id>/`（含小红书/抖音/视频号 `post.json` 与 3:4 卡片、公众号 `article.md/html/cover/diagram/meta.json` 及 `summary.md`）。

## 2. 真实调用 DeepSeek 与离线单元测试

配置 `DEEPSEEK_API_KEY`（可选 `DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL`、`WECOM_WEBHOOK_URL`）后运行：

```bash
python scripts/generate_daily_drafts.py --topics content/topics.json --notify-wecom
python -m unittest discover -s tests -v
```

> 若未安装 Edge/Chrome，脚本会自动优雅降级保留 HTML 卡片而不中断流程。

## 5. 本机草稿箱一键推送（SG-07，只存草稿、绝不发布）

在用户本机宽带 IP 运行，将草稿自动填入 **小红书 / 抖音 / 公众号** 后台并仅存草稿（绝不点击发布/群发），登录态持久化保存在 `data/browser_profiles/<platform>`（已由 `.gitignore` 忽略）。

```powershell
# 1) 一次性安装 Playwright（复用本机 Edge/Chrome）
py -3 -m pip install playwright

# 2) 首次扫码登录并保存持久化 Profile
py -3 scripts/push_to_draft_box.py --login --platforms xiaohongshu
py -3 scripts/push_to_draft_box.py --login --platforms douyin
py -3 scripts/push_to_draft_box.py --login --platforms wechat

# 3) 离线干跑校验 / 真实推送草稿箱（加 --keep-open 保持三平台窗口同时打开）
py -3 scripts/push_to_draft_box.py --draft-dir drafts/2026-12-23/<topic_id> --platforms all --dry-run
py -3 scripts/push_to_draft_box.py --draft-dir drafts/2026-12-23/<topic_id> --platforms all --keep-open --notify-wecom

# 4) Windows 一键串联（生成今日草稿 + 推送草稿箱，支持 -KeepOpen）
powershell -ExecutionPolicy Bypass -File scripts\run_daily_pipeline.ps1 -DryRun
powershell -ExecutionPolicy Bypass -File scripts\run_daily_pipeline.ps1 -Platforms all -KeepOpen -NotifyWecom
```

## 6. 每周自动选题引擎（SG-14，3:3:2:2 配比）

```bash
# 离线干跑生成 7 天选题库与 weekly_plan.md（零网络请求）
python scripts/generate_weekly_topics.py --dry-run --out drafts/weekly_topics.json

# 真实拉取公开热榜 + DeepSeek 生成下周选题并串联每日草稿
python scripts/generate_weekly_topics.py --sources content/topic_sources.example.json --out drafts/weekly_topics.json --notify-wecom
python scripts/generate_daily_drafts.py --topics drafts/weekly_topics.json --dry-run --no-png
```

## 7. 每日自动洗稿存草稿箱 + Windows 定时任务（SG-28，只存草稿）

```powershell
py -3 scripts/run_daily_rewrite_and_draft.py --project petenna --max-articles 3 --dry-run --no-png
powershell -ExecutionPolicy Bypass -File scripts\setup_daily_schedule.ps1 -Action install -Time 08:30
powershell -ExecutionPolicy Bypass -File scripts\setup_daily_schedule.ps1 -Action run-now   # 立即试跑（支持 status / remove）
```
