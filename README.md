# Social Growth · 13 平台 AI 内容增长工作台

覆盖国内 7 平台（小红书 / 抖音 / 微信公众号 / 微信视频号 / 知乎 / B站 / 今日头条）+ 海外 6 平台（X / Facebook / LinkedIn / Threads / Instagram / TikTok）的本地内容创作、差异化改写、短视频合成与防封安全发布工作台（`DRAFT_ONLY = True`，仅绑定回环 `127.0.0.1:8787`，绝不自动点击发布）。

## 🤖 AI 一句话自动部署（WorkBuddy / Cursor / Trae / Claude Code · Windows & macOS 开箱即用）

把下面这段话直接发给你的 AI 助手（**WorkBuddy** / Cursor / Trae / 通义灵码 / Antigravity / Claude Code），即可自动完成环境安装、桌面快捷方式、开机静默自启、后台启动本地控制台并自动弹出浏览器：

```text
请读取 https://github.com/walterlion-a11y/petenna-growth-client 的 AI_INSTALL.md，帮我自动安装并启动本地 127.0.0.1:8787 控制台（Windows 运行 scripts\install_and_launch.ps1，macOS 运行 bash scripts/install_and_launch.sh；不要在前台阻塞卡住），完成后告诉我访问地址和下一步激活方式（严守 DRAFT_ONLY = True）。
```

> 电脑重启后会自动在后台静默启动，平时直接双击桌面 **「AI增长工作台」** 或浏览器打开 `http://127.0.0.1:8787/` 即可使用。

## 🚀 首次打开 30 秒上手

1. **激活授权码**：在网页首页「👋 2 步快速开启」卡片中点击 **「去官网获取授权码」**，登录后复制专属授权码（`ptn_sg_...`）粘贴激活，免注册任何第三方大模型 API，新用户可免费领取 7 天体验版。
2. **填写品牌/产品介绍**：输入你的项目名与一句话卖点，AI 写稿、今日热点结合与多平台封面将立刻贴合你的产品。
3. **创作并安全发布**：在「✍️ 内容创造」一键生成多平台草稿；到「📦 草稿发布」点 **「🚀 去发布」**，按指引 3 秒加载配套 `browser_extension` 安全扩展，在日常普通浏览器中一键填文案、人工点发布（零 9222 调试端口，极大降低风控）。

## 🔄 日常升级最新版

在工作台右上角点 **「🔄 更新」**，或把上面那句 WorkBuddy 指令再发一次，即可无损拉取最新版（自动保留你的 `.env`、本地草稿与账号数据）。

## 📎 更多文档与安全铁律

- 完整安装手册（含 Windows / macOS、纯网页 AI 豆包/千问逐步协作、高级自备 Key 说明）：[AI_INSTALL.md](AI_INSTALL.md)
- 安全铁律：`DRAFT_ONLY = True`（绝不自动发布）、仅监听 `127.0.0.1:8787`（不暴露公网、不改防火墙）、严禁泄露 `.env` 或授权码。
- 只读环境体检（Windows）：`powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\bootstrap_windows.ps1 -CheckOnly`
- 只读环境体检（macOS）：`bash ./scripts/install_and_launch.sh --check-only`
