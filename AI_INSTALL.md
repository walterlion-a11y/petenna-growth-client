# AI 一句话自动部署手册（Windows & macOS 全自动开箱指南）

> 本文档面向 **WorkBuddy / Cursor / Trae / 通义灵码 / Antigravity / Claude Code** 等任意 AI 助手执行。
> **核心原则**：优先走下方 **「⚡ 极速一键通道」**（1 条脚本完成装机 + 桌面快捷方式 + 开机静默自启 + 后台启动 `127.0.0.1:8787` + 自动开浏览器），**严禁**在 AI 前台终端阻塞运行 `web_console.py` 导致超时卡死！

---

## ⚡ 极速一键通道（AI 助手默认首选，30 秒 ~ 2 分钟全自动完成）

### Windows（PowerShell 5.1，不使用 `&&` / `||`）

```powershell
if (Test-Path .\petenna-growth-client\.git) { Set-Location .\petenna-growth-client; git pull --ff-only } else { git clone https://github.com/walterlion-a11y/petenna-growth-client.git; Set-Location .\petenna-growth-client }
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_and_launch.ps1
```

### macOS（zsh / bash）

```bash
if [ -d ./petenna-growth-client/.git ]; then cd ./petenna-growth-client && git pull --ff-only; else git clone https://github.com/walterlion-a11y/petenna-growth-client.git && cd ./petenna-growth-client; fi
bash ./scripts/install_and_launch.sh
```

- **一键脚本已自动完成**：检测/安装 Python 3.11+ 与 FFmpeg（Windows 自动热刷新 `PATH`）、国内 pip 镜像兜底安装 `playwright` / `edge-tts` / `yt-dlp` / `Pillow`、初始化 `.env`（预填官方统一网关）与 `config/enabled`、创建桌面快捷方式（Windows `AI增长工作台.lnk` / macOS `AI增长工作台.command`）、注册开机静默自启（Windows Startup / macOS LaunchAgent）、**后台无黑窗拉起 `http://127.0.0.1:8787/` 并自动打开浏览器**。
- **完成判据**：终端输出 `[READY] Social Growth Console is live at: http://127.0.0.1:8787/` 且退出码为 `0`。
- **执行完立刻回复用户**：告诉用户浏览器已打开 `http://127.0.0.1:8787/`，在网页顶部的「👋 2 步快速开启」卡片粘贴官网授权码并填写品牌介绍即可开始创作，**不需要**用户手动编辑 `.env`！

---

## 分步排查与手动说明（仅在一键脚本报错或纯网页 AI 逐步引导时使用）

### 第 1 步：拉取仓库并进入目录

```powershell
git clone https://github.com/walterlion-a11y/petenna-growth-client.git
Set-Location .\petenna-growth-client
```

- **完成判据**：`Test-Path .\scripts\web_console.py` 返回 `True`。

### 第 2 步：一键装机与环境体检

- **Windows**：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\bootstrap_windows.ps1
  ```
  只读体检：`powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\bootstrap_windows.ps1 -CheckOnly`
- **macOS**：`bash ./scripts/install_and_launch.sh --check-only`
- **完成判据**：Python 3.11+、FFmpeg、Chrome/Edge、`playwright`/`edge-tts`/`yt-dlp`/`Pillow` 均就绪，且仓库根目录存在 `.env` 与 `config/enabled`。

### 第 3 步：零注册统一授权激活（推荐，无需用户自己注册任何第三方 API）

若根目录尚未生成 `.env`，可先从模板初始化：

```powershell
if (-not (Test-Path .\.env)) { Copy-Item .\.env.example .\.env }
if (-not (Test-Path .\config\enabled)) { Copy-Item .\config\enabled.example .\config\enabled }
```

#### 方式 A（默认推荐）：在网页端粘贴统一授权码（免碰 `.env`）

**无需用户自己注册任何第三方大模型平台**！直接启动第 4 步打开 `http://127.0.0.1:8787/`，在首页「👋 2 步快速开启」卡片或左侧 **「👤 我的账号」→「统一授权激活」** 点击 **「去官网获取授权码」**，复制 `ptn_sg_...` 粘贴激活即可立即使用 13 平台写稿、AI 配图、短视频合成与英文语音转写（新用户可免费领取 7 天体验版）。

| 环境变量 | 用途 | 默认值 / 说明 |
| --- | --- | --- |
| `SG_GATEWAY_URL` | 官方统一网关地址（自动预填） | `https://www.petenna.com/sg-api` |
| `SG_GATEWAY_TOKEN` | 官网个人中心领取的专属授权码 | `REPLACE_WITH_GATEWAY_TOKEN`（推荐在网页端粘贴） |
| `WECOM_WEBHOOK_URL` | 可选：企业微信群机器人日报与评论提醒 | `REPLACE_WITH_WECOM_WEBHOOK` |

#### 方式 B（进阶自备 Key，可选）

仅当用户不使用统一网关、希望直连自有账号时，在 `.env` 中按需填写（显式独立 Key 优先级高于统一网关）：
- `DEEPSEEK_API_KEY`（写稿与原创讨论，填入 `REPLACE_WITH_DEEPSEEK_KEY` 处）
- `IMAGE_GEN_API_KEY`（可选，AI 生图；不填自动使用 0 元本地排版封面卡）
- `VIDEO_GEN_API_KEY`（可选，进阶配音与动态片头；不填自动使用免费 `edge-tts`）

- **完成判据**：网页端状态显示已激活（或 `.env` 已配置且未被 `git status` 追踪）。

### 第 4 步：后台启动本地控制台（`127.0.0.1:8787`）

- **Windows（后台启动 + 自动开浏览器，不阻塞终端）**：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install_and_launch.ps1 -SkipBootstrap
  ```
- **macOS（后台启动 + 自动开浏览器）**：
  ```bash
  bash ./scripts/install_and_launch.sh --skip-bootstrap
  ```
- **完成判据**：`http://127.0.0.1:8787/` 正常打开，支持今日工作台、草稿发布、内容创造（5 大模式）、评论助手、平台管理、消息通知、我的账号。

### 第 5 步：安装 Chrome / Edge 安全发布辅助插件（极简 2 步安全发布，零风控推荐）

相比老旧的 9222 调试浏览器，现在默认推荐在**用户日常普通浏览器**中 3 秒加载配套扩展 `browser_extension`（无需提前安装，生成第一篇草稿后按页面提示加载即可）：
1. 在 Chrome / Edge 地址栏打开 `chrome://extensions` 或 `edge://extensions`；
2. 开启右上角 **「开发人员模式」**；
3. 点击 **「加载已解压的扩展程序」**，选择本仓库内的 `browser_extension` 文件夹；
4. 在工作台「📦 草稿发布」点 **「🚀 去发布（安全直达）」**，日常浏览器自动打开对应平台创作页并浮出可拖动接力卡，一键填入文案、上传素材后由用户亲手点击发布。

- **完成判据**：扩展列表出现「Social Growth 安全发布助手」，点击「🚀 去发布」可正常弹出悬浮接力卡。

### 第 6 步：可选开启每日定时抓稿与草稿箱同步

如需每天在随机时间窗口内自动抓取对标/热点并生成草稿（默认跳过小红书，严守人工发布）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup_daily_schedule.ps1 -Action install
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup_daily_schedule.ps1 -Action status
```

也可直接在网页端 **「⚙️ 平台管理」→「⏰ 定时任务与随机时间范围」** 图形化开关。

- **完成判据**：`-Action status` 输出任务状态为 `Ready`。

---

## 安全铁律（AI 必须严格遵守）

1. **`DRAFT_ONLY = True`**：本系统只做内容生成与辅助填稿，**严禁**任何脚本自动点击平台「发布 / 发表 / 群发」按钮。
2. **仅绑定 `127.0.0.1`**：Web 控制台（`127.0.0.1:8787`）严禁绑定 `0.0.0.0` 或修改系统防火墙暴露公网。
3. **严禁泄露密钥**：严禁将 `.env`、授权码 `ptn_sg_...`、Cookie、API Key 或 Webhook URL 提交到 Git 或在终端明文回显。

---

## 纯网页聊天 AI 适配说明（如豆包 / 千问网页版）

如果用户使用的是无法直接执行本机命令的纯网页聊天 AI（如豆包 / 千问网页版）：
- 请 AI 优先把上方「⚡ 极速一键通道」的 2 行命令直接发给用户复制到终端运行；
- 若用户需要分步排错，则按第 1~6 步每次只发一条命令，核对输出后再发下一步。
