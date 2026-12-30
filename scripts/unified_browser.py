#!/usr/bin/env python3
"""Unified single-browser multi-tab persistent launcher (1 Edge window + 4 platform tabs via CDP).

Pure Python 3 stdlib.
STRICT SAFETY INVARIANTS:
- DRAFT_ONLY = True (never auto-publishes).
- Remote debugging port is STRICTLY bound to 127.0.0.1 (never 0.0.0.0).
- Profile directory is isolated under gitignored data/browser_profiles/<safe_project_id>/unified_browser.
- Detached process: browser stays open permanently on desktop; automation only disconnects CDP.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable


DRAFT_ONLY = True
DEFAULT_CDP_PORT = 9222
CDP_PORT_MIN = 9223
CDP_PORT_MAX = 9299
ACCOUNT_CDP_PORT_MIN = 9300
ACCOUNT_CDP_PORT_MAX = 9499
DEFAULT_CDP_URL = f"http://127.0.0.1:{DEFAULT_CDP_PORT}"

PLATFORM_TAB_URLS: dict[str, str] = {
    "xiaohongshu": "https://creator.xiaohongshu.com/publish/publish",
    "douyin": "https://creator.douyin.com/creator-micro/content/upload?default-tab=3",
    "channels": "https://channels.weixin.qq.com/platform/post/create",
    "wechat": "https://mp.weixin.qq.com/",
}

EXTRA_DOMESTIC_TAB_URLS: dict[str, str] = {
    "zhihu": "https://zhuanlan.zhihu.com/write",
    "bilibili": "https://member.bilibili.com/platform/upload/video/frame",
    "toutiao": "https://mp.toutiao.com/profile_v4/graphic/publish",
}

GLOBAL_PLATFORM_TAB_URLS: dict[str, str] = {
    "x": "https://x.com/compose/post",
    "facebook": "https://www.facebook.com/",
    "linkedin": "https://www.linkedin.com/feed/",
    "threads": "https://www.threads.net/",
    "instagram": "https://www.instagram.com/",
    "tiktok": "https://www.tiktok.com/tiktokstudio/upload",
}

ISOLATED_DEFAULT_PLATFORMS: frozenset[str] = frozenset(
    (*EXTRA_DOMESTIC_TAB_URLS.keys(), *GLOBAL_PLATFORM_TAB_URLS.keys())
)

ALL_PLATFORM_TAB_URLS: dict[str, str] = {
    **PLATFORM_TAB_URLS,
    **EXTRA_DOMESTIC_TAB_URLS,
    **GLOBAL_PLATFORM_TAB_URLS,
}

PLATFORM_DOMAIN_HINTS: dict[str, str] = {
    "xiaohongshu": "xiaohongshu.com",
    "douyin": "douyin.com",
    "channels": "channels.weixin.qq.com",
    "wechat": "mp.weixin.qq.com",
    "zhihu": "zhihu.com",
    "bilibili": "bilibili.com",
    "toutiao": "mp.toutiao.com",
    "x": "x.com",
    "facebook": "facebook.com",
    "linkedin": "linkedin.com",
    "threads": "threads.net",
    "instagram": "instagram.com",
    "tiktok": "tiktok.com",
}

PLATFORM_EXTRA_DOMAIN_HINTS: dict[str, tuple[str, ...]] = {
    "zhihu": ("zhuanlan.zhihu.com", "zhihu.com"),
    "bilibili": ("member.bilibili.com", "passport.bilibili.com", "bilibili.com"),
    "toutiao": ("mp.toutiao.com", "sso.toutiao.com"),
    "x": ("x.com", "twitter.com"),
    "facebook": ("facebook.com", "business.facebook.com", "fb.com"),
    "linkedin": ("linkedin.com",),
    "threads": ("threads.net", "threads.com"),
    "instagram": ("instagram.com",),
    "tiktok": ("tiktok.com",),
}

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _validate_safe_project_id(project_id: str) -> str:
    cleaned = (project_id or "").strip()
    if (
        not cleaned
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_SEGMENT_RE.fullmatch(cleaned)
    ):
        raise ValueError(f"Invalid project_id for unified browser profile: {project_id!r}")
    return cleaned


def resolve_project_cdp_port(project_id: str) -> int:
    """Deterministically map a safe project_id to a loopback CDP port (petenna -> 9222, others -> 9223..9299)."""
    safe_pid = _validate_safe_project_id(project_id)
    if safe_pid == "petenna":
        return DEFAULT_CDP_PORT
    digest = hashlib.sha256(safe_pid.encode("utf-8")).digest()
    span = CDP_PORT_MAX - CDP_PORT_MIN + 1
    offset = int.from_bytes(digest[:4], "big") % span
    return CDP_PORT_MIN + offset


def resolve_project_cdp_url(project_id: str) -> str:
    """Return loopback-only CDP URL for a project_id (strictly 127.0.0.1)."""
    return f"http://127.0.0.1:{resolve_project_cdp_port(project_id)}"


def _validate_safe_account_id(account_id: str) -> str:
    cleaned = (account_id or "").strip().lower()
    if not cleaned or cleaned == "default":
        return "default"
    if (
        ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not _SAFE_SEGMENT_RE.fullmatch(cleaned)
    ):
        raise ValueError(f"Invalid account_id for matrix browser isolation: {account_id!r}")
    return cleaned


def resolve_account_cdp_port(
    project_id: str,
    platform: str,
    account_id: str = "default",
) -> int:
    """Resolve deterministic loopback CDP port.

    - Domestic 'default' accounts share the project port (9222..9299).
    - Global platforms (e.g. 'x', even 'default') and non-default matrix accounts
      ALWAYS allocate an isolated loopback port in 9300..9499.
    """
    safe_pid = _validate_safe_project_id(project_id)
    safe_aid = _validate_safe_account_id(account_id)
    safe_plat = (platform or "").strip().lower()
    if safe_plat and safe_plat not in ALL_PLATFORM_TAB_URLS:
        raise ValueError(f"Unsupported platform for matrix account port: {platform!r}")
    if safe_aid == "default" and safe_plat not in ISOLATED_DEFAULT_PLATFORMS:
        return resolve_project_cdp_port(safe_pid)
    if safe_plat not in ALL_PLATFORM_TAB_URLS:
        raise ValueError(f"Unsupported platform for matrix account port: {platform!r}")
    digest = hashlib.sha256(f"{safe_pid}:{safe_plat}:{safe_aid}".encode("utf-8")).digest()
    span = ACCOUNT_CDP_PORT_MAX - ACCOUNT_CDP_PORT_MIN + 1
    return ACCOUNT_CDP_PORT_MIN + (int.from_bytes(digest[:4], "big") % span)


def resolve_account_cdp_url(
    project_id: str,
    platform: str,
    account_id: str = "default",
) -> str:
    """Return loopback-only CDP URL (127.0.0.1) for a specific matrix account."""
    return f"http://127.0.0.1:{resolve_account_cdp_port(project_id, platform, account_id)}"


def get_account_profile_dir(
    project_id: str,
    platform: str,
    account_id: str = "default",
    *,
    profile_root: Path | str = Path("data/browser_profiles"),
) -> Path:
    """Return isolated persistent profile directory for an account.

    - Domestic 'default' accounts preserve the legacy unified_browser directory.
    - Global platforms (e.g. 'x', even 'default') and non-default matrix accounts
      ALWAYS use an isolated directory <pid>__<platform>__<account_id>.
    """
    safe_pid = _validate_safe_project_id(project_id)
    safe_aid = _validate_safe_account_id(account_id)
    safe_plat = (platform or "").strip().lower()
    if safe_plat and safe_plat not in ALL_PLATFORM_TAB_URLS:
        raise ValueError(f"Unsupported platform for matrix account profile: {platform!r}")
    if safe_aid == "default" and safe_plat not in ISOLATED_DEFAULT_PLATFORMS:
        return get_unified_profile_dir(safe_pid, profile_root=profile_root)
    if safe_plat not in ALL_PLATFORM_TAB_URLS:
        raise ValueError(f"Unsupported platform for matrix account profile: {platform!r}")
    base = Path(profile_root).resolve()
    target = (base / f"{safe_pid}__{safe_plat}__{safe_aid}").resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path traversal blocked for matrix account: {account_id!r}") from exc
    return target


def get_unified_profile_dir(
    project_id: str,
    profile_root: Path | str = Path("data/browser_profiles"),
) -> Path:
    """Return safe persistent profile path data/browser_profiles/<project_id>/unified_browser."""
    safe_pid = _validate_safe_project_id(project_id)
    base = Path(profile_root).resolve()
    target = (base / safe_pid / "unified_browser").resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"Path traversal blocked for project_id: {project_id!r}") from exc
    return target


def find_msedge_executable() -> str | None:
    """Locate Windows msedge.exe (or PATH msedge), falling back to chrome.exe."""
    if os.name == "nt":
        edge_candidates = (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        )
        for cand in edge_candidates:
            if Path(cand).is_file():
                return cand
    elif sys.platform == "darwin":
        mac_candidates = (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        )
        for cand in mac_candidates:
            if Path(cand).is_file():
                return cand

    for name in ("msedge", "msedge.exe", "chrome", "google-chrome", "chromium"):
        found = shutil.which(name)
        if found:
            return found
    return None


def build_unified_browser_cmd(
    exe_path: str,
    profile_dir: Path,
    *,
    port: int = DEFAULT_CDP_PORT,
    urls: list[str] | None = None,
) -> list[str]:
    """Build detached loopback-only Edge/Chrome command with 4 platform tabs."""
    safe_port = int(port)
    if safe_port <= 0 or safe_port > 65535:
        raise ValueError(f"Invalid CDP port: {port}")
    tab_urls = list(urls) if urls else list(PLATFORM_TAB_URLS.values())
    return [
        str(exe_path),
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={safe_port}",
        f"--user-data-dir={str(Path(profile_dir).resolve())}",
        "--no-first-run",
        "--no-default-browser-check",
        "--new-window",
        *tab_urls,
    ]


def match_platform_page(pages: list[Any], platform: str) -> Any | None:
    """Find an existing open tab matching PLATFORM_DOMAIN_HINTS[platform] (or extra domain hints)."""
    plat = (platform or "").strip().lower()
    hints = PLATFORM_EXTRA_DOMAIN_HINTS.get(plat)
    if not hints:
        hint = PLATFORM_DOMAIN_HINTS.get(plat, "")
        hints = (hint,) if hint else ()
    if not hints:
        return None
    for page in pages or []:
        url = ""
        try:
            url = str(getattr(page, "url", "") or "").lower()
        except Exception:
            url = ""
        if any(h in url for h in hints):
            return page
    return None


def parse_cdp_port(cdp_url: str = DEFAULT_CDP_URL) -> int:
    try:
        parsed = urllib.parse.urlparse((cdp_url or DEFAULT_CDP_URL).strip())
        if parsed.port:
            return int(parsed.port)
    except ValueError:
        pass
    return DEFAULT_CDP_PORT


def is_cdp_ready(cdp_url: str = DEFAULT_CDP_URL, timeout_s: float = 1.5) -> bool:
    """Return True if the unified loopback CDP endpoint responds on /json/version."""
    base = (cdp_url or DEFAULT_CDP_URL).rstrip("/")
    try:
        req = urllib.request.Request(f"{base}/json/version", method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return isinstance(data, dict) and bool(data.get("webSocketDebuggerUrl") or data.get("Browser"))
    except (urllib.error.URLError, OSError, ValueError):
        return False


_LIVE_PROBE_DOMAINS: tuple[tuple[str, str], ...] = (
    ("xiaohongshu", "creator.xiaohongshu.com"),
    ("douyin", "creator.douyin.com"),
    ("channels", "channels.weixin.qq.com"),
    ("wechat", "mp.weixin.qq.com"),
)


def classify_platform_tab_login_state(
    platform: str,
    url: str,
    title: str = "",
) -> dict[str, Any]:
    """Classify a single platform tab's real-time login state from its live URL and page title."""
    plat = (platform or "").strip().lower()
    raw_url = str(url or "").strip()
    low_url = raw_url.lower()
    raw_title = str(title or "").strip()
    parsed = urllib.parse.urlparse(low_url)
    path_low = parsed.path or ""
    title_looks_login = any(kw in raw_title for kw in ("登录", "扫码"))

    is_online = False
    if plat == "wechat":
        is_online = (
            "mp.weixin.qq.com" in low_url
            and "token=" in low_url
            and "/login" not in path_low
            and not title_looks_login
        )
    elif plat == "xiaohongshu":
        is_online = (
            "creator.xiaohongshu.com" in low_url
            and "/login" not in path_low
            and "login" not in path_low
            and not title_looks_login
        )
    elif plat == "douyin":
        is_online = (
            "creator.douyin.com" in low_url
            and "/login" not in path_low
            and "passport" not in low_url
            and not title_looks_login
        )
    elif plat == "channels":
        is_online = (
            "channels.weixin.qq.com" in low_url
            and "/platform" in path_low
            and "/login" not in path_low
            and "login.html" not in low_url
            and not title_looks_login
        )
    elif plat == "x":
        title_low = raw_title.lower()
        x_title_looks_login = any(
            kw in title_low
            for kw in ("sign in to x", "log in to x", "log in", "sign in", "happening now", "登录")
        )
        is_x_host = ("x.com" in low_url or "twitter.com" in low_url)
        is_x_login_path = any(
            seg in path_low
            for seg in ("/i/flow/login", "/i/flow/signup", "/login", "/signup", "/account/access")
        )
        is_x_logged_in_path = any(
            seg in path_low
            for seg in (
                "/home",
                "/compose/post",
                "/compose/tweet",
                "/notifications",
                "/messages",
                "/explore",
                "/settings",
            )
        )
        is_online = is_x_host and not is_x_login_path and not x_title_looks_login and is_x_logged_in_path
    elif plat == "facebook":
        title_low = raw_title.lower()
        fb_title_looks_login = any(
            kw in title_low
            for kw in (
                "log in to facebook",
                "log into facebook",
                "log in or sign up",
                "create new account",
                "登录 facebook",
                "登录或注册",
                "注册 facebook",
            )
        )
        is_fb_host = ("facebook.com" in low_url or "fb.com" in low_url)
        is_fb_login_path = any(
            seg in path_low
            for seg in ("/login", "/reg", "/recover", "/checkpoint")
        )
        is_online = is_fb_host and not is_fb_login_path and not fb_title_looks_login
    elif plat == "zhihu":
        zh_title_looks_login = any(
            kw in raw_title for kw in ("登录", "注册", "密码登录", "短信登录")
        )
        is_zh_login_path = any(seg in path_low for seg in ("/signin", "/signup", "/login"))
        is_online = (
            ("zhihu.com" in low_url)
            and not is_zh_login_path
            and not zh_title_looks_login
            and ("zhuanlan.zhihu.com" in low_url or "/write" in path_low or "/creator" in path_low)
        )
    elif plat == "bilibili":
        is_online = (
            "member.bilibili.com" in low_url
            and "passport.bilibili.com" not in low_url
            and "/login" not in path_low
            and not title_looks_login
        )
    elif plat == "toutiao":
        tt_title_looks_login = any(kw in raw_title for kw in ("登录", "扫码", "验证码"))
        is_online = (
            "mp.toutiao.com" in low_url
            and "sso.toutiao.com" not in low_url
            and "/auth" not in path_low
            and "/login" not in path_low
            and "/profile_v4" in path_low
            and not tt_title_looks_login
        )
    elif plat == "linkedin":
        title_low = raw_title.lower()
        li_title_looks_login = any(
            kw in title_low for kw in ("sign in", "log in", "join linkedin", "join now", "登录")
        )
        is_li_login_path = any(
            seg in path_low for seg in ("/login", "/uas/login", "/signup", "/checkpoint")
        )
        is_online = (
            "linkedin.com" in low_url
            and not is_li_login_path
            and not li_title_looks_login
            and ("/feed" in path_low or "/in/" in path_low or "/company/" in path_low or "/mynetwork" in path_low)
        )
    elif plat == "threads":
        title_low = raw_title.lower()
        th_title_looks_login = any(
            kw in title_low for kw in ("log in", "sign in", "登录")
        )
        is_th_login_path = any(seg in path_low for seg in ("/login", "/accounts/login"))
        is_online = (
            ("threads.net" in low_url or "threads.com" in low_url)
            and not is_th_login_path
            and not th_title_looks_login
        )
    elif plat == "instagram":
        title_low = raw_title.lower()
        ig_title_looks_login = any(
            kw in title_low for kw in ("log in", "login", "sign up", "登录")
        )
        is_ig_login_path = any(
            seg in path_low for seg in ("/accounts/login", "/accounts/emailsignup", "/login")
        )
        is_online = (
            "instagram.com" in low_url
            and not is_ig_login_path
            and not ig_title_looks_login
        )
    elif plat == "tiktok":
        title_low = raw_title.lower()
        tk_title_looks_login = any(
            kw in title_low for kw in ("log in to tiktok", "log in", "sign up", "登录")
        )
        is_tk_login_path = any(seg in path_low for seg in ("/login", "/signup"))
        is_online = (
            "tiktok.com" in low_url
            and not is_tk_login_path
            and not tk_title_looks_login
            and ("/tiktokstudio" in path_low or "/creator" in path_low or "/upload" in path_low)
        )

    return {
        "platform": plat,
        "state": "online" if is_online else "expired",
        "logged_in": bool(is_online),
        "label": "在线已登录" if is_online else "登录已失效",
        "tab_url": raw_url,
        "tab_title": raw_title,
    }


_DOUYIN_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "打开「抖音app」",
    "打开抖音app",
    "登录即代表同意",
    "验证码登录",
)

_GENERAL_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "微信扫码登录",
    "请使用微信扫码",
    "登录即代表同意",
)

_X_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "sign in to x",
    "happening now",
    "log in to x",
    "join today",
    "sign up with google",
    "create account",
    "登录 x",
)

_FACEBOOK_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "log in to facebook",
    "log into facebook",
    "create new account",
    "forgotten password",
    "forgot password",
    "登录 facebook",
    "新建帐户",
    "创建新账户",
    "忘记密码",
)

_ZHIHU_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "登录/注册",
    "密码登录",
    "短信登录",
    "免密码登录",
    "扫码登录",
    "登录知乎",
)

_BILIBILI_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "扫码登录",
    "密码登录",
    "短信登录",
    "登录哔哩哔哩",
    "请先登录",
)

_TOUTIAO_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "验证码登录",
    "扫码登录",
    "密码登录",
    "登录头条号",
    "手机号登录",
)

_LINKEDIN_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "sign in to linkedin",
    "sign in",
    "join now",
    "new to linkedin",
    "welcome to your professional community",
    "登录领英",
)

_THREADS_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "log in with instagram",
    "continue with instagram",
    "log in to threads",
    "log in",
    "使用 instagram 登录",
)

_INSTAGRAM_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "log in with facebook",
    "forgot password?",
    "don't have an account?",
    "log in to instagram",
    "sign up to see photos",
    "登录 instagram",
)

_TIKTOK_STRONG_LOGIN_MARKERS: tuple[str, ...] = (
    "log in to tiktok",
    "use qr code",
    "continue with google",
    "use phone / email / username",
    "登录 tiktok",
)

_WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def text_indicates_login_wall(platform: str, body_text: str) -> bool:
    """Return True if a tab's visible body text renders an in-place login wall."""
    plat = (platform or "").strip().lower()
    raw = str(body_text or "").strip()
    if not raw:
        return False
    low = raw.lower()

    if plat == "x":
        return any(marker in low for marker in _X_STRONG_LOGIN_MARKERS)

    if plat == "facebook":
        return any(marker in low for marker in _FACEBOOK_STRONG_LOGIN_MARKERS)

    if plat == "linkedin":
        return any(marker in low for marker in _LINKEDIN_STRONG_LOGIN_MARKERS)

    if plat == "threads":
        return any(marker in low for marker in _THREADS_STRONG_LOGIN_MARKERS)

    if plat == "instagram":
        return any(marker in low for marker in _INSTAGRAM_STRONG_LOGIN_MARKERS)

    if plat == "tiktok":
        return any(marker in low for marker in _TIKTOK_STRONG_LOGIN_MARKERS)

    if plat == "zhihu":
        return any(marker in low for marker in _ZHIHU_STRONG_LOGIN_MARKERS)

    if plat == "bilibili":
        return any(marker in low for marker in _BILIBILI_STRONG_LOGIN_MARKERS)

    if plat == "toutiao":
        return any(marker in low for marker in _TOUTIAO_STRONG_LOGIN_MARKERS)

    if plat == "douyin":
        if any(marker in low for marker in _DOUYIN_STRONG_LOGIN_MARKERS):
            return True
        if "扫码登录" in raw and any(
            hint in raw for hint in ("如何扫码", "密码登录", "我是创作者", "登录")
        ):
            return True
        return False

    if any(marker in low for marker in _GENERAL_STRONG_LOGIN_MARKERS):
        return True
    if "扫码登录" in raw and "短信登录" in raw:
        return True
    return False


def _ws_recv_exact(sock: socket.socket, buf: bytearray, n: int) -> bytes:
    while len(buf) < n:
        chunk = sock.recv(4096)
        if not chunk:
            raise EOFError("WebSocket closed prematurely")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def _ws_read_frame(sock: socket.socket, buf: bytearray) -> tuple[int, bytes]:
    hdr = _ws_recv_exact(sock, buf, 2)
    opcode = hdr[0] & 0x0F
    masked = bool(hdr[1] & 0x80)
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", _ws_recv_exact(sock, buf, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _ws_recv_exact(sock, buf, 8))[0]
    if length > 2 * 1024 * 1024:
        raise ValueError("WebSocket frame too large")
    mask_key = _ws_recv_exact(sock, buf, 4) if masked else b""
    payload = _ws_recv_exact(sock, buf, length)
    if masked:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _ws_build_client_text_frame(text: str) -> bytes:
    payload = text.encode("utf-8")
    mask_key = os.urandom(4)
    length = len(payload)
    header = bytearray([0x81])
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked_payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked_payload


def _read_tab_body_text_via_cdp_ws(ws_url: str, timeout_s: float = 1.0) -> str:
    """Read first 800 chars of document.body.innerText via loopback-only RFC6455 CDP WebSocket."""
    raw = str(ws_url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme.lower() != "ws" or host not in ("127.0.0.1", "localhost", "::1"):
        return ""
    port = parsed.port
    if not port or port <= 0 or port > 65535:
        return ""

    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout_s)
        sock.settimeout(timeout_s)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                return ""
            buf.extend(chunk)
            if len(buf) > 65536:
                return ""

        sep_idx = buf.index(b"\r\n\r\n")
        header_text = bytes(buf[:sep_idx]).decode("iso-8859-1", errors="replace")
        del buf[: sep_idx + 4]
        status_line = header_text.splitlines()[0] if header_text else ""
        if "101" not in status_line:
            return ""
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_MAGIC_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept not in header_text:
            return ""

        eval_cmd = json.dumps(
            {
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": "(document.body && document.body.innerText || '').slice(0, 800)",
                    "returnByValue": True,
                },
            },
            ensure_ascii=False,
        )
        sock.sendall(_ws_build_client_text_frame(eval_cmd))

        for _ in range(12):
            opcode, payload = _ws_read_frame(sock, buf)
            if opcode == 0x8:  # close
                break
            if opcode != 0x1:  # ignore non-text frames
                continue
            try:
                msg = json.loads(payload.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == 1:
                val = (msg.get("result") or {}).get("result", {}).get("value")
                return str(val) if isinstance(val, str) else ""
        return ""
    except Exception:
        return ""
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def probe_unified_browser_login_states(
    cdp_url: str | None = None,
    timeout_s: float = 2.0,
    *,
    project_id: str | None = None,
    dom_text_reader: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Probe loopback Edge CDP /json/list (<50ms) and return real-time login states for all 4 platforms."""
    if cdp_url:
        raw_url = cdp_url
    elif project_id:
        raw_url = resolve_project_cdp_url(project_id)
    else:
        raw_url = DEFAULT_CDP_URL
    base = raw_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme.lower() not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"CDP URL must be loopback-only (127.0.0.1/localhost): {raw_url!r}")
    cdp_port = parse_cdp_port(base)

    checked_at = dt.datetime.now(dt.timezone.utc).isoformat()
    try:
        if getattr(urllib.request.urlopen, "__module__", "") == "urllib.request":
            connect_host = "127.0.0.1" if host == "localhost" else host
            try:
                sock = socket.create_connection((connect_host, cdp_port), timeout=min(0.2, max(0.05, timeout_s)))
                sock.close()
            except OSError:
                raise urllib.error.URLError("CDP loopback port closed")
        req = urllib.request.Request(f"{base}/json/list", method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            tabs = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(tabs, list):
            raise ValueError("Invalid CDP /json/list response")
    except (urllib.error.URLError, OSError, ValueError):
        closed_platforms = {
            plat: {
                "platform": plat,
                "state": "browser_closed",
                "logged_in": False,
                "label": "浏览器未启动",
                "tab_url": "",
                "tab_title": "",
            }
            for plat, _ in _LIVE_PROBE_DOMAINS
        }
        return {
            "browser_running": False,
            "cdp_port": cdp_port,
            "cdp_url": base,
            "platforms": closed_platforms,
            "expired_platforms": [],
            "online_count": 0,
            "checked_at": checked_at,
        }

    page_tabs = [t for t in tabs if isinstance(t, dict) and t.get("type") == "page"]
    reader = dom_text_reader or _read_tab_body_text_via_cdp_ws
    platforms: dict[str, dict[str, Any]] = {}
    for plat, domain in _LIVE_PROBE_DOMAINS:
        matched_infos: list[dict[str, Any]] = []
        for tab in page_tabs:
            tab_url = str(tab.get("url") or "")
            tab_title = str(tab.get("title") or "")
            if domain in tab_url.lower():
                info = classify_platform_tab_login_state(plat, tab_url, tab_title)
                ws_url = str(tab.get("webSocketDebuggerUrl") or "").strip()
                if info["state"] == "online" and ws_url:
                    try:
                        body_text = str(reader(ws_url) or "")
                    except Exception:
                        body_text = ""
                    if text_indicates_login_wall(plat, body_text):
                        info = {
                            **info,
                            "state": "expired",
                            "logged_in": False,
                            "label": "登录已失效",
                        }
                matched_infos.append(info)
        if matched_infos:
            online_match = next((m for m in matched_infos if m["state"] == "online"), None)
            platforms[plat] = online_match or matched_infos[0]
        else:
            platforms[plat] = {
                "platform": plat,
                "state": "tab_missing",
                "logged_in": False,
                "label": "未打开标签",
                "tab_url": "",
                "tab_title": "",
            }

    expired_platforms = [p for p, info in platforms.items() if info["state"] == "expired"]
    online_count = sum(1 for info in platforms.values() if info["state"] == "online")
    return {
        "browser_running": True,
        "cdp_port": cdp_port,
        "cdp_url": base,
        "platforms": platforms,
        "expired_platforms": expired_platforms,
        "online_count": online_count,
        "checked_at": checked_at,
    }


def probe_account_login_state(
    cdp_url: str,
    platform: str,
    timeout_s: float = 1.5,
    *,
    dom_text_reader: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Probe a single loopback CDP endpoint for a specific platform (supports domestic + global 'x')."""
    plat = (platform or "").strip().lower()
    if plat not in ALL_PLATFORM_TAB_URLS:
        raise ValueError(f"Unsupported platform for login probe: {platform!r}")
    base = str(cdp_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme.lower() not in ("http", "https") or host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(f"CDP URL must be loopback-only (127.0.0.1/localhost): {cdp_url!r}")
    cdp_port = parse_cdp_port(base)
    checked_at = dt.datetime.now(dt.timezone.utc).isoformat()

    try:
        if getattr(urllib.request.urlopen, "__module__", "") == "urllib.request":
            connect_host = "127.0.0.1" if host == "localhost" else host
            try:
                sock = socket.create_connection((connect_host, cdp_port), timeout=min(0.2, max(0.05, timeout_s)))
                sock.close()
            except OSError:
                raise urllib.error.URLError("CDP loopback port closed")
        req = urllib.request.Request(f"{base}/json/list", method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            tabs = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(tabs, list):
            raise ValueError("Invalid CDP /json/list response")
    except (urllib.error.URLError, OSError, ValueError):
        return {
            "browser_running": False,
            "cdp_port": cdp_port,
            "cdp_url": base,
            "platform": plat,
            "state": "browser_closed",
            "logged_in": False,
            "label": "浏览器未启动",
            "tab_url": "",
            "tab_title": "",
            "checked_at": checked_at,
        }

    domain_hints = PLATFORM_EXTRA_DOMAIN_HINTS.get(plat) or (PLATFORM_DOMAIN_HINTS[plat],)
    page_tabs = [t for t in tabs if isinstance(t, dict) and t.get("type") == "page"]
    reader = dom_text_reader or _read_tab_body_text_via_cdp_ws
    matched_infos: list[dict[str, Any]] = []
    for tab in page_tabs:
        tab_url = str(tab.get("url") or "")
        tab_title = str(tab.get("title") or "")
        low_url = tab_url.lower()
        if any(h in low_url for h in domain_hints):
            info = classify_platform_tab_login_state(plat, tab_url, tab_title)
            ws_url = str(tab.get("webSocketDebuggerUrl") or "").strip()
            if info["state"] == "online" and ws_url:
                try:
                    body_text = str(reader(ws_url) or "")
                except Exception:
                    body_text = ""
                if text_indicates_login_wall(plat, body_text):
                    info = {
                        **info,
                        "state": "expired",
                        "logged_in": False,
                        "label": "登录已失效",
                    }
            matched_infos.append(info)

    if matched_infos:
        chosen = next((m for m in matched_infos if m["state"] == "online"), matched_infos[0])
    else:
        chosen = {
            "platform": plat,
            "state": "tab_missing",
            "logged_in": False,
            "label": "未打开标签",
            "tab_url": "",
            "tab_title": "",
        }
    return {
        "browser_running": True,
        "cdp_port": cdp_port,
        "cdp_url": base,
        "checked_at": checked_at,
        **chosen,
    }


def _spawn_detached_browser(cmd: list[str]) -> int:
    """Spawn Edge/Chrome detached from parent process & Windows Job Object so server restarts never close it."""
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        try:
            proc = subprocess.Popen(
                cmd,
                creationflags=detached | new_group | breakaway,
                **popen_kwargs,
            )
            return int(proc.pid)
        except OSError:
            proc = subprocess.Popen(
                cmd,
                creationflags=detached | new_group,
                **popen_kwargs,
            )
            return int(proc.pid)
    popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)
    return int(proc.pid)


def ensure_unified_browser(
    project_id: str,
    *,
    profile_root: Path | str = Path("data/browser_profiles"),
    port: int | None = None,
    wait_s: float = 10.0,
    urls: list[str] | None = None,
) -> dict[str, Any]:
    """Ensure the persistent 1-window 4-tab Edge browser is running on 127.0.0.1:<port>."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    resolved_port = resolve_project_cdp_port(project_id) if port is None else int(port)
    cdp_url = f"http://127.0.0.1:{resolved_port}"
    profile_dir = get_unified_profile_dir(project_id, profile_root=profile_root)
    profile_dir.mkdir(parents=True, exist_ok=True)
    tab_urls = list(urls) if urls else list(PLATFORM_TAB_URLS.values())

    if is_cdp_ready(cdp_url):
        return {
            "ok": True,
            "already_running": True,
            "project_id": project_id,
            "cdp_port": resolved_port,
            "cdp_url": cdp_url,
            "profile_dir": str(profile_dir),
            "tabs": tab_urls,
        }

    exe = find_msedge_executable()
    if not exe:
        return {
            "ok": False,
            "already_running": False,
            "project_id": project_id,
            "cdp_port": resolved_port,
            "cdp_url": cdp_url,
            "profile_dir": str(profile_dir),
            "tabs": tab_urls,
            "error": "未找到本机 Microsoft Edge 或 Chrome 可执行文件",
        }

    cmd = build_unified_browser_cmd(exe, profile_dir, port=resolved_port, urls=tab_urls)
    proc_pid = _spawn_detached_browser(cmd)

    deadline = time.monotonic() + max(1.0, float(wait_s))
    ready = False
    while time.monotonic() < deadline:
        if is_cdp_ready(cdp_url, timeout_s=1.0):
            ready = True
            break
        time.sleep(0.4)

    return {
        "ok": ready,
        "already_running": False,
        "project_id": project_id,
        "pid": proc_pid,
        "cdp_port": resolved_port,
        "cdp_url": cdp_url,
        "profile_dir": str(profile_dir),
        "tabs": tab_urls,
        "error": "" if ready else f"已拉起浏览器但 {cdp_url} 在 {wait_s}s 内未就绪，请检查端口占用",
    }


launch_or_reuse_unified_browser = ensure_unified_browser


def ensure_account_browser(
    project_id: str,
    platform: str,
    account_id: str = "default",
    *,
    profile_root: Path | str = Path("data/browser_profiles"),
    wait_s: float = 10.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ensure isolated loopback Edge/Chrome for a specific matrix account (non-default opens 1 platform tab)."""
    if not DRAFT_ONLY:
        raise RuntimeError("DRAFT_ONLY safety invariant violated")

    safe_pid = _validate_safe_project_id(project_id)
    safe_aid = _validate_safe_account_id(account_id)
    safe_plat = (platform or "").strip().lower()
    if safe_plat not in ALL_PLATFORM_TAB_URLS:
        raise ValueError(f"Unsupported platform: {platform!r}")

    resolved_port = resolve_account_cdp_port(safe_pid, safe_plat, safe_aid)
    cdp_url = f"http://127.0.0.1:{resolved_port}"
    profile_dir = get_account_profile_dir(safe_pid, safe_plat, safe_aid, profile_root=profile_root)
    is_shared_default = (safe_aid == "default" and safe_plat not in ISOLATED_DEFAULT_PLATFORMS)
    tab_urls = list(PLATFORM_TAB_URLS.values()) if is_shared_default else [ALL_PLATFORM_TAB_URLS[safe_plat]]

    if dry_run:
        return {
            "ok": True,
            "draft_only": DRAFT_ONLY,
            "dry_run": True,
            "already_running": False,
            "project_id": safe_pid,
            "platform": safe_plat,
            "account_id": safe_aid,
            "cdp_port": resolved_port,
            "cdp_url": cdp_url,
            "profile_dir": str(profile_dir),
            "tabs": tab_urls,
        }

    if is_shared_default:
        res = ensure_unified_browser(safe_pid, profile_root=profile_root, wait_s=wait_s)
        return {**res, "platform": safe_plat, "account_id": "default"}

    profile_dir.mkdir(parents=True, exist_ok=True)
    if is_cdp_ready(cdp_url):
        return {
            "ok": True,
            "draft_only": DRAFT_ONLY,
            "already_running": True,
            "project_id": safe_pid,
            "platform": safe_plat,
            "account_id": safe_aid,
            "cdp_port": resolved_port,
            "cdp_url": cdp_url,
            "profile_dir": str(profile_dir),
            "tabs": tab_urls,
        }

    exe = find_msedge_executable()
    if not exe:
        return {
            "ok": False,
            "draft_only": DRAFT_ONLY,
            "already_running": False,
            "project_id": safe_pid,
            "platform": safe_plat,
            "account_id": safe_aid,
            "cdp_port": resolved_port,
            "cdp_url": cdp_url,
            "profile_dir": str(profile_dir),
            "tabs": tab_urls,
            "error": "未找到本机 Microsoft Edge 或 Chrome 可执行文件",
        }

    cmd = build_unified_browser_cmd(exe, profile_dir, port=resolved_port, urls=tab_urls)
    proc_pid = _spawn_detached_browser(cmd)
    deadline = time.monotonic() + max(1.0, float(wait_s))
    ready = False
    while time.monotonic() < deadline:
        if is_cdp_ready(cdp_url, timeout_s=1.0):
            ready = True
            break
        time.sleep(0.4)

    return {
        "ok": ready,
        "draft_only": DRAFT_ONLY,
        "already_running": False,
        "project_id": safe_pid,
        "platform": safe_plat,
        "account_id": safe_aid,
        "pid": proc_pid,
        "cdp_port": resolved_port,
        "cdp_url": cdp_url,
        "profile_dir": str(profile_dir),
        "tabs": tab_urls,
        "error": "" if ready else f"已拉起矩阵账号浏览器但 {cdp_url} 在 {wait_s}s 内未就绪，请检查端口占用",
    }
