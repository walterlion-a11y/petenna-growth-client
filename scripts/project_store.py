"""SQLite-backed multi-project store, 6-state draft lifecycle, and permanent benchmark dedup.

Pure Python 3 stdlib (sqlite3 + hashlib + json).
All runtime DB files and browser profiles live under gitignored `data/`.
STRICT SAFETY INVARIANT: DRAFT_ONLY = True (tracks drafts only, never triggers auto-publish).
"""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any


DRAFT_ONLY = True

DRAFT_STATUSES = (
    "draft_generated",
    "needs_review",
    "pending_upload",
    "in_draft_box",
    "published",
    "skipped",
)

DOMESTIC_PLATFORMS = ("xiaohongshu", "douyin", "wechat", "channels")
EXTRA_DOMESTIC_PLATFORMS = ("zhihu", "bilibili", "toutiao")
GLOBAL_PLATFORMS = ("x", "facebook", "linkedin", "threads", "instagram", "tiktok")

DEFAULT_DAILY_PUBLISH_LIMITS: dict[str, int] = {
    "wechat": 1,
    "xiaohongshu": 3,
    "douyin": 2,
    "channels": 2,
}
EXTRA_DOMESTIC_DEFAULT_DAILY_PUBLISH_LIMITS: dict[str, int] = {
    "zhihu": 2,
    "bilibili": 2,
    "toutiao": 3,
}
GLOBAL_DEFAULT_DAILY_PUBLISH_LIMITS: dict[str, int] = {
    "x": 3,
    "facebook": 2,
    "linkedin": 2,
    "threads": 3,
    "instagram": 2,
    "tiktok": 2,
}
ALL_DEFAULT_DAILY_PUBLISH_LIMITS: dict[str, int] = {
    **DEFAULT_DAILY_PUBLISH_LIMITS,
    **EXTRA_DOMESTIC_DEFAULT_DAILY_PUBLISH_LIMITS,
    **GLOBAL_DEFAULT_DAILY_PUBLISH_LIMITS,
}
MAX_DAILY_PUBLISH_LIMIT = 50
DEFAULT_PENDING_BACKLOG_CAP = 10
MAX_PENDING_BACKLOG_CAP = 100
PENDING_BACKLOG_STATUSES = ("draft_generated", "pending_upload", "needs_review")


def normalize_daily_publish_limits(raw: dict[str, Any] | None) -> dict[str, int]:
    """Return all 4 platforms' daily publish limits clamped safely to 0..MAX_DAILY_PUBLISH_LIMIT."""
    result = dict(DEFAULT_DAILY_PUBLISH_LIMITS)
    if not isinstance(raw, dict):
        return result
    for plat, default_val in DEFAULT_DAILY_PUBLISH_LIMITS.items():
        if plat not in raw or raw[plat] is None:
            continue
        val = raw[plat]
        if isinstance(val, bool):
            continue
        try:
            num = int(val)
        except (TypeError, ValueError):
            num = default_val
        result[plat] = max(0, min(MAX_DAILY_PUBLISH_LIMIT, num))
    return result

VALID_SOURCE_TYPES = (
    "hot_trend",
    "benchmark_today",
    "benchmark_history",
    "weekly_topic",
    "original",
    "user_upload",
)

VALID_COMMENT_STATUSES = ("pending", "replied", "ignored")
SUPPORTED_MATRIX_PLATFORMS = (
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
MAX_ACCOUNTS_PER_PLATFORM = 50
_SAFE_ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SAFE_BROWSER_PROFILE_RE = re.compile(
    r"^(edge|chrome|isolated_edge|isolated_chrome):([A-Za-z0-9][A-Za-z0-9 _.-]{0,63})$"
)


def normalize_browser_profile_spec(value: str | None) -> str:
    """Validate optional normal browser profile spec: '' or '(edge|chrome|isolated_edge|isolated_chrome):<name>' (zero CDP)."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    m = _SAFE_BROWSER_PROFILE_RE.fullmatch(raw)
    if not m:
        raise ValueError(
            "浏览器配置格式无效，需为 chrome:<配置名>、edge:<配置名>、isolated_chrome:<标识> 或 isolated_edge:<标识>"
        )
    browser = m.group(1).lower()
    prof_dir = m.group(2).strip()
    if not prof_dir or ".." in prof_dir or "/" in prof_dir or "\\" in prof_dir or prof_dir.startswith("-"):
        raise ValueError(f"非法的浏览器配置目录名: {prof_dir!r}")
    return f"{browser}:{prof_dir}"


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _safe_segment(value: str, label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (value or "").strip()).strip("._")
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"Invalid {label}: {value!r}")
    return cleaned


def get_project_profile_dir(
    project_id: str,
    platform: str,
    root: Path | str = Path("data/browser_profiles"),
) -> Path:
    """Return physically isolated browser profile path: data/browser_profiles/<project_id>/<platform>."""
    safe_pid = _safe_segment(project_id, "project_id")
    safe_plat = _safe_segment(platform.lower(), "platform")
    return Path(root) / safe_pid / safe_plat


def make_source_fingerprint(platform: str, account_id: str, url_or_title: str) -> str:
    """Compute a stable SHA-256 fingerprint for permanent benchmark deduplication."""
    norm_plat = (platform or "").strip().lower()
    norm_acc = (account_id or "").strip().lower()
    norm_ref = re.sub(r"\s+", " ", (url_or_title or "").strip().lower())
    raw = f"{norm_plat}|{norm_acc}|{norm_ref}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def normalize_title_for_dedup(title: str) -> str:
    """Normalize article title by stripping trailing media suffixes, punctuation, and whitespace."""
    text = (title or "").strip()
    if not text:
        return ""
    # Strip trailing media/account suffixes like ' - 量子位', ' - 36Kr', ' - 智源社区', '｜机器之心'
    for _ in range(3):
        stripped = re.sub(r"\s*(?:-|—|–|\||｜|·|_)\s*[^\-—–\|｜·_]{1,20}$", "", text).strip()
        if stripped and stripped != text and len(re.sub(r"[^\w\u4e00-\u9fff]+", "", stripped)) >= 4:
            text = stripped
        else:
            break
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "", text, flags=re.UNICODE).replace("_", "")
    return cleaned.lower()


def compute_title_similarity(title_a: str, title_b: str) -> float:
    """Compute max similarity in [0.0, 1.0] combining char 2-gram Jaccard and SequenceMatcher ratio."""
    na = normalize_title_for_dedup(title_a)
    nb = normalize_title_for_dedup(title_b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    seq_ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    grams_a = {na[i : i + 2] for i in range(len(na) - 1)} if len(na) >= 2 else {na}
    grams_b = {nb[i : i + 2] for i in range(len(nb) - 1)} if len(nb) >= 2 else {nb}
    union = grams_a | grams_b
    jaccard = (len(grams_a & grams_b) / len(union)) if union else 0.0
    return round(min(1.0, max(seq_ratio, jaccard)), 4)


def find_similar_existing_title(
    candidate_title: str,
    existing_titles: list[str],
    *,
    threshold: float = 0.58,
) -> str | None:
    """Return the first existing title with similarity >= threshold (normalized length >= 4), else None."""
    norm_cand = normalize_title_for_dedup(candidate_title)
    if len(norm_cand) < 4:
        return None
    for existing in existing_titles or []:
        if len(normalize_title_for_dedup(existing)) < 4:
            continue
        if compute_title_similarity(candidate_title, existing) >= threshold:
            return existing
    return None


class ProjectStore:
    """Multi-project SQLite store for projects, 6-state draft records, and benchmark dedup."""

    def __init__(self, db_path: Path | str = Path("data/social_growth.db")) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._init_schema()

    def __enter__(self) -> "ProjectStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS projects (
                project_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                account_group TEXT DEFAULT '',
                platforms_json TEXT NOT NULL DEFAULT '[]',
                benchmark_accounts_json TEXT NOT NULL DEFAULT '[]',
                product_brief_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS draft_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                source_type TEXT NOT NULL,
                source_ref TEXT DEFAULT '',
                platform TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                draft_dir TEXT DEFAULT '',
                cover_path TEXT DEFAULT '',
                warnings_count INTEGER NOT NULL DEFAULT 0,
                published_url TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_draft_records_project_status
                ON draft_records (project_id, status, platform);

            CREATE TABLE IF NOT EXISTS benchmark_seen_items (
                project_id TEXT NOT NULL,
                account_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                title TEXT DEFAULT '',
                url TEXT DEFAULT '',
                is_today INTEGER NOT NULL DEFAULT 0,
                fetched_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (project_id, fingerprint)
            );

            CREATE INDEX IF NOT EXISTS idx_benchmark_seen_quota
                ON benchmark_seen_items (project_id, account_id, fetched_date, is_today);

            CREATE TABLE IF NOT EXISTS saved_hot_trends (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL,
                source TEXT DEFAULT '',
                url TEXT DEFAULT '',
                angle_suggestion TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_saved_hot_trends_project
                ON saved_hot_trends (project_id, id);

            CREATE TABLE IF NOT EXISTS original_chat_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                messages_json TEXT NOT NULL DEFAULT '[]',
                summary_outline TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_original_chat_sessions_project
                ON original_chat_sessions (project_id, updated_at);

            CREATE TABLE IF NOT EXISTS user_strategy_profiles (
                project_id TEXT PRIMARY KEY,
                preferences_json TEXT NOT NULL DEFAULT '{}',
                summary_markdown TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS platform_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                platform TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT '',
                post_title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                intent TEXT NOT NULL DEFAULT 'normal',
                reply_drafts_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(project_id, platform, fingerprint)
            );

            CREATE INDEX IF NOT EXISTS idx_platform_comments_project_status
                ON platform_comments (project_id, status, intent, id);

            CREATE TABLE IF NOT EXISTS platform_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                platform TEXT NOT NULL,
                account_id TEXT NOT NULL,
                display_name TEXT NOT NULL,
                daily_limit INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(project_id, platform, account_id)
            );

            CREATE INDEX IF NOT EXISTS idx_platform_accounts_proj_plat
                ON platform_accounts (project_id, platform, id);
            """
        )
        draft_cols = {
            str(r["name"]) for r in self._conn.execute("PRAGMA table_info(draft_records)").fetchall()
        }
        if "published_account_id" not in draft_cols:
            self._conn.execute(
                "ALTER TABLE draft_records ADD COLUMN published_account_id TEXT NOT NULL DEFAULT ''"
            )
        acct_cols = {
            str(r["name"]) for r in self._conn.execute("PRAGMA table_info(platform_accounts)").fetchall()
        }
        if "browser_profile" not in acct_cols:
            self._conn.execute(
                "ALTER TABLE platform_accounts ADD COLUMN browser_profile TEXT NOT NULL DEFAULT ''"
            )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Projects CRUD
    # ------------------------------------------------------------------
    def _row_to_project(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "project_id": row["project_id"],
            "name": row["name"],
            "account_group": row["account_group"],
            "platforms": json.loads(row["platforms_json"]),
            "benchmark_accounts": json.loads(row["benchmark_accounts_json"]),
            "product_brief": json.loads(row["product_brief_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_project(self, project_dict: dict[str, Any]) -> dict[str, Any]:
        project_id = _safe_segment(str(project_dict.get("project_id", "")), "project_id")
        name = str(project_dict.get("name") or project_id).strip()
        account_group = str(project_dict.get("account_group") or "").strip()
        platforms = project_dict.get("platforms") or []
        benchmark_accounts = project_dict.get("benchmark_accounts") or []
        product_brief = project_dict.get("product_brief") or {}
        now = _utc_now()

        existing = self.get_project(project_id)
        created_at = existing["created_at"] if existing else now

        self._conn.execute(
            """
            INSERT INTO projects (
                project_id, name, account_group, platforms_json,
                benchmark_accounts_json, product_brief_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_id) DO UPDATE SET
                name = excluded.name,
                account_group = excluded.account_group,
                platforms_json = excluded.platforms_json,
                benchmark_accounts_json = excluded.benchmark_accounts_json,
                product_brief_json = excluded.product_brief_json,
                updated_at = excluded.updated_at
            """,
            (
                project_id,
                name,
                account_group,
                json.dumps(platforms, ensure_ascii=False),
                json.dumps(benchmark_accounts, ensure_ascii=False),
                json.dumps(product_brief, ensure_ascii=False),
                created_at,
                now,
            ),
        )
        self._conn.commit()
        return self.get_project(project_id)  # type: ignore[return-value]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        return self._row_to_project(row) if row else None

    def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        account_group: str | None = None,
        product_brief: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Update mutable project metadata (name/account_group/product_brief) without changing project_id."""
        pid = str(project_id or "").strip()
        existing = self.get_project(pid)
        if not existing:
            return None

        updates: list[str] = []
        params: list[Any] = []
        if name is not None:
            clean_name = str(name).strip()
            if not clean_name:
                raise ValueError("Project name cannot be empty")
            updates.append("name = ?")
            params.append(clean_name)
        if account_group is not None:
            updates.append("account_group = ?")
            params.append(str(account_group).strip())
        if product_brief is not None:
            if not isinstance(product_brief, dict):
                raise ValueError("product_brief must be a JSON object")
            updates.append("product_brief_json = ?")
            params.append(json.dumps(product_brief, ensure_ascii=False))

        if not updates:
            return existing

        now = _utc_now()
        updates.append("updated_at = ?")
        params.append(now)
        params.append(pid)
        self._conn.execute(
            f"UPDATE projects SET {', '.join(updates)} WHERE project_id = ?",
            tuple(params),
        )
        self._conn.commit()
        return self.get_project(pid)

    def get_daily_publish_limits(self, project_id: str) -> dict[str, int]:
        """Read normalized per-platform daily publish limits from project.product_brief."""
        project = self.get_project(project_id)
        if not project:
            return dict(DEFAULT_DAILY_PUBLISH_LIMITS)
        brief = project.get("product_brief")
        raw_limits = brief.get("daily_publish_limits") if isinstance(brief, dict) else None
        return normalize_daily_publish_limits(raw_limits)

    def update_daily_publish_limits(
        self,
        project_id: str,
        limits: dict[str, Any],
    ) -> dict[str, int]:
        """Merge and persist per-platform daily publish limits into product_brief_json."""
        project = self.get_project(project_id)
        if not project:
            raise ValueError(f"Project not found: {project_id}")
        brief = dict(project.get("product_brief") or {}) if isinstance(project.get("product_brief"), dict) else {}
        merged = dict(self.get_daily_publish_limits(project_id))
        if isinstance(limits, dict):
            merged.update(limits)
        normalized = normalize_daily_publish_limits(merged)
        brief["daily_publish_limits"] = normalized
        self.update_project(project_id, product_brief=brief)
        now = _utc_now()
        for plat, lim in normalized.items():
            self._conn.execute(
                """
                UPDATE platform_accounts
                   SET daily_limit = ?, updated_at = ?
                 WHERE project_id = ? AND platform = ? AND account_id = 'default'
                """,
                (int(lim), now, project_id, plat),
            )
        self._conn.commit()
        return normalized

    def get_pending_backlog_cap(self, project_id: str) -> int:
        """Read pending draft topic backlog cap from project.product_brief (0..100, default 10)."""
        project = self.get_project(project_id)
        if not project:
            return DEFAULT_PENDING_BACKLOG_CAP
        brief = project.get("product_brief")
        if not isinstance(brief, dict) or "pending_backlog_cap" not in brief:
            return DEFAULT_PENDING_BACKLOG_CAP
        raw = brief.get("pending_backlog_cap")
        if raw is None or isinstance(raw, bool):
            return DEFAULT_PENDING_BACKLOG_CAP
        try:
            num = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_PENDING_BACKLOG_CAP
        return max(0, min(MAX_PENDING_BACKLOG_CAP, num))

    def update_pending_backlog_cap(self, project_id: str, cap: int) -> int:
        """Merge and persist pending_backlog_cap into product_brief_json without clobbering other keys."""
        project = self.get_project(project_id)
        if not project:
            raise ValueError(f"Project not found: {project_id}")
        if isinstance(cap, bool):
            raise ValueError("pending_backlog_cap must be an integer")
        try:
            clamped = max(0, min(MAX_PENDING_BACKLOG_CAP, int(cap)))
        except (TypeError, ValueError) as exc:
            raise ValueError("pending_backlog_cap must be an integer") from exc
        brief = (
            dict(project.get("product_brief") or {})
            if isinstance(project.get("product_brief"), dict)
            else {}
        )
        brief["pending_backlog_cap"] = clamped
        self.update_project(project_id, product_brief=brief)
        return clamped

    def count_pending_draft_topics(self, project_id: str) -> int:
        """Count distinct pending draft topics (deduped by draft_dir -> source_ref -> id).

        Excludes raw unrewritten benchmark fetch stubs (benchmark_today/benchmark_history with
        empty draft_dir), which represent fetched source items rather than generated drafts.
        """
        placeholders = ",".join("?" for _ in PENDING_BACKLOG_STATUSES)
        rows = self._conn.execute(
            f"""
            SELECT id, draft_dir, source_ref
              FROM draft_records
             WHERE project_id = ?
               AND status IN ({placeholders})
               AND NOT (
                   TRIM(COALESCE(draft_dir, '')) = ''
                   AND source_type IN ('benchmark_today', 'benchmark_history')
               )
            """,
            (project_id, *PENDING_BACKLOG_STATUSES),
        ).fetchall()
        topic_keys: set[str] = set()
        for row in rows:
            ddir = str(row["draft_dir"] or "").strip()
            sref = str(row["source_ref"] or "").strip()
            if ddir:
                topic_keys.add(f"dir:{ddir}")
            elif sref:
                topic_keys.add(f"ref:{sref}")
            else:
                topic_keys.add(f"id:{int(row['id'])}")
        return len(topic_keys)

    def archive_stale_pending_drafts(
        self,
        project_id: str,
        *,
        older_than_days: int = 7,
        reference_now: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Non-destructively mark stale pending drafts older than N days as 'skipped' (never deletes files)."""
        project = self.get_project(project_id)
        if not project:
            raise ValueError(f"Project not found: {project_id}")
        if isinstance(older_than_days, bool):
            raise ValueError("older_than_days must be an integer")
        try:
            days = max(1, min(365, int(older_than_days)))
        except (TypeError, ValueError) as exc:
            raise ValueError("older_than_days must be an integer") from exc
        if reference_now is None:
            ref_dt = dt.datetime.now(dt.timezone.utc)
        elif reference_now.tzinfo is None:
            ref_dt = reference_now.replace(tzinfo=dt.timezone.utc)
        else:
            ref_dt = reference_now.astimezone(dt.timezone.utc)
        cutoff_iso = (ref_dt - dt.timedelta(days=days)).isoformat()
        now_iso = _utc_now()
        placeholders = ",".join("?" for _ in PENDING_BACKLOG_STATUSES)
        cur = self._conn.execute(
            f"""
            UPDATE draft_records
               SET status = 'skipped', updated_at = ?
             WHERE project_id = ?
               AND status IN ({placeholders})
               AND COALESCE(NULLIF(updated_at, ''), created_at) < ?
            """,
            (now_iso, project_id, *PENDING_BACKLOG_STATUSES, cutoff_iso),
        )
        self._conn.commit()
        return {
            "archived_count": int(cur.rowcount or 0),
            "older_than_days": days,
            "cutoff_utc": cutoff_iso,
            "remaining_pending_topics": self.count_pending_draft_topics(project_id),
        }

    @staticmethod
    def _row_to_platform_account(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "id": int(row["id"]),
            "project_id": row["project_id"],
            "platform": row["platform"],
            "account_id": row["account_id"],
            "display_name": row["display_name"],
            "daily_limit": int(row["daily_limit"]),
            "enabled": bool(int(row["enabled"])),
            "browser_profile": str(row["browser_profile"] or "") if "browser_profile" in keys else "",
            "is_default": row["account_id"] == "default",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_platform_accounts(
        self,
        project_id: str,
        platform: str | None = None,
    ) -> list[dict[str, Any]]:
        """List all matrix accounts for a project (always ensuring a 'default' primary account per platform)."""
        project = self.get_project(project_id)
        if not project:
            return []
        limits = self.get_daily_publish_limits(project_id)
        if platform is not None:
            plat_key = str(platform).strip().lower()
            if plat_key not in SUPPORTED_MATRIX_PLATFORMS:
                raise ValueError(f"Unsupported platform: {platform!r}")
            target_plats = [plat_key]
        else:
            target_plats = list(SUPPORTED_MATRIX_PLATFORMS)

        rows = self._conn.execute(
            """
            SELECT * FROM platform_accounts
            WHERE project_id = ?
            ORDER BY CASE WHEN account_id = 'default' THEN 0 ELSE 1 END, id ASC
            """,
            (project_id,),
        ).fetchall()
        by_plat: dict[str, list[dict[str, Any]]] = {p: [] for p in SUPPORTED_MATRIX_PLATFORMS}
        for row in rows:
            item = self._row_to_platform_account(row)
            p = item["platform"]
            if p in by_plat:
                by_plat[p].append(item)

        now = _utc_now()
        out: list[dict[str, Any]] = []
        for plat in target_plats:
            items = by_plat.get(plat) or []
            default_item = next((x for x in items if x["account_id"] == "default"), None)
            if default_item is None:
                default_item = {
                    "id": 0,
                    "project_id": project_id,
                    "platform": plat,
                    "account_id": "default",
                    "display_name": "默认主号",
                    "daily_limit": int(limits.get(plat, ALL_DEFAULT_DAILY_PUBLISH_LIMITS[plat])),
                    "enabled": True,
                    "browser_profile": "",
                    "is_default": True,
                    "created_at": project.get("created_at") or now,
                    "updated_at": project.get("updated_at") or now,
                }
                out.append(default_item)
                out.extend(items)
            else:
                default_item["daily_limit"] = int(limits.get(plat, default_item["daily_limit"]))
                out.append(default_item)
                out.extend(x for x in items if x["account_id"] != "default")
        return out

    def add_platform_account(
        self,
        project_id: str,
        platform: str,
        display_name: str,
        *,
        daily_limit: int | None = None,
        account_id: str | None = None,
        browser_profile: str | None = None,
    ) -> dict[str, Any]:
        """Add an additional isolated matrix account under (project_id, platform) (max 10 per platform)."""
        if not self.get_project(project_id):
            raise KeyError(f"Project not found: {project_id}")
        plat = str(platform or "").strip().lower()
        if plat not in SUPPORTED_MATRIX_PLATFORMS:
            raise ValueError(f"Unsupported platform: {platform!r}")
        clean_name = str(display_name or "").strip()
        if not clean_name:
            raise ValueError("账号昵称不能为空")

        existing = self.list_platform_accounts(project_id, plat)
        if len(existing) >= MAX_ACCOUNTS_PER_PLATFORM:
            raise ValueError(f"单平台矩阵账号上限为 {MAX_ACCOUNTS_PER_PLATFORM} 个")

        existing_ids = {str(x["account_id"]) for x in existing}
        if account_id is not None and str(account_id).strip():
            aid = str(account_id).strip().lower()
            if aid == "default" or not _SAFE_ACCOUNT_ID_RE.fullmatch(aid):
                raise ValueError(
                    f"Invalid account_id: {account_id!r} (only lowercase letters, digits, '_' and '-', and cannot be 'default')"
                )
            if aid in existing_ids:
                raise ValueError(f"账号 ID 已存在: {aid}")
        else:
            idx = max(2, len(existing) + 1)
            while f"acc_{idx}" in existing_ids:
                idx += 1
            aid = f"acc_{idx}"

        if daily_limit is None:
            lim = ALL_DEFAULT_DAILY_PUBLISH_LIMITS[plat]
        else:
            if isinstance(daily_limit, bool):
                raise ValueError("daily_limit 必须为整数")
            lim = max(0, min(MAX_DAILY_PUBLISH_LIMIT, int(daily_limit)))

        raw_bp = str(browser_profile or "").strip()
        if raw_bp == "__auto_chrome__":
            raw_bp = f"isolated_chrome:{plat}_{aid}"
        elif raw_bp == "__auto_edge__":
            raw_bp = f"isolated_edge:{plat}_{aid}"
        norm_bp = normalize_browser_profile_spec(raw_bp)
        now = _utc_now()
        cur = self._conn.execute(
            """
            INSERT INTO platform_accounts (
                project_id, platform, account_id, display_name, daily_limit, enabled, browser_profile, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (project_id, plat, aid, clean_name, lim, norm_bp, now, now),
        )
        self._conn.commit()
        row = self._conn.execute("SELECT * FROM platform_accounts WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_platform_account(row)

    def update_platform_account(
        self,
        project_id: str,
        platform: str,
        account_id: str,
        *,
        display_name: str | None = None,
        daily_limit: int | None = None,
        enabled: bool | None = None,
        browser_profile: str | None = None,
    ) -> dict[str, Any]:
        """Update display_name / daily_limit / enabled for a platform account (syncing default limit to project)."""
        if not self.get_project(project_id):
            raise KeyError(f"Project not found: {project_id}")
        plat = str(platform or "").strip().lower()
        if plat not in SUPPORTED_MATRIX_PLATFORMS:
            raise ValueError(f"Unsupported platform: {platform!r}")
        aid = str(account_id or "").strip().lower()
        if not aid:
            raise ValueError("account_id 不能为空")

        now = _utc_now()
        row = self._conn.execute(
            "SELECT * FROM platform_accounts WHERE project_id = ? AND platform = ? AND account_id = ?",
            (project_id, plat, aid),
        ).fetchone()

        if row is None:
            if aid != "default":
                raise KeyError(f"Platform account not found: {plat}/{aid}")
            limits = self.get_daily_publish_limits(project_id)
            init_lim = int(limits.get(plat, ALL_DEFAULT_DAILY_PUBLISH_LIMITS[plat]))
            self._conn.execute(
                """
                INSERT INTO platform_accounts (
                    project_id, platform, account_id, display_name, daily_limit, enabled, created_at, updated_at
                ) VALUES (?, ?, 'default', '默认主号', ?, 1, ?, ?)
                """,
                (project_id, plat, init_lim, now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM platform_accounts WHERE project_id = ? AND platform = ? AND account_id = 'default'",
                (project_id, plat),
            ).fetchone()

        next_name = str(display_name).strip() if display_name is not None else str(row["display_name"])
        if not next_name:
            raise ValueError("账号昵称不能为空")
        if daily_limit is not None:
            if isinstance(daily_limit, bool):
                raise ValueError("daily_limit 必须为整数")
            next_lim = max(0, min(MAX_DAILY_PUBLISH_LIMIT, int(daily_limit)))
        else:
            next_lim = int(row["daily_limit"])
        next_enabled = int(bool(enabled)) if enabled is not None else int(row["enabled"])
        next_bp = (
            normalize_browser_profile_spec(browser_profile)
            if browser_profile is not None
            else str(row["browser_profile"] or "")
        )

        self._conn.execute(
            """
            UPDATE platform_accounts
               SET display_name = ?, daily_limit = ?, enabled = ?, browser_profile = ?, updated_at = ?
             WHERE project_id = ? AND platform = ? AND account_id = ?
            """,
            (next_name, next_lim, next_enabled, next_bp, now, project_id, plat, aid),
        )
        self._conn.commit()

        if aid == "default" and daily_limit is not None and plat in DEFAULT_DAILY_PUBLISH_LIMITS:
            self.update_daily_publish_limits(project_id, {plat: next_lim})

        updated = self._conn.execute(
            "SELECT * FROM platform_accounts WHERE project_id = ? AND platform = ? AND account_id = ?",
            (project_id, plat, aid),
        ).fetchone()
        return self._row_to_platform_account(updated)

    def delete_platform_account(self, project_id: str, platform: str, account_id: str) -> bool:
        """Delete a non-default matrix account (deleting 'default' raises ValueError)."""
        plat = str(platform or "").strip().lower()
        aid = str(account_id or "").strip().lower()
        if aid == "default":
            raise ValueError("默认主号不可删除")
        cur = self._conn.execute(
            "DELETE FROM platform_accounts WHERE project_id = ? AND platform = ? AND account_id = ?",
            (project_id, plat, aid),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def count_today_pushed_by_account(
        self,
        project_id: str,
        platform: str,
        account_id: str = "default",
        *,
        utc_date: str | None = None,
    ) -> int:
        """Count today's in_draft_box/published records for a specific (project_id, platform, account_id)."""
        day = (utc_date or dt.datetime.now(dt.timezone.utc).date().isoformat()).strip()
        plat = str(platform or "").strip().lower()
        aid = str(account_id or "default").strip().lower() or "default"
        if aid == "default":
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM draft_records
                WHERE project_id = ?
                  AND platform = ?
                  AND status IN ('in_draft_box', 'published')
                  AND updated_at LIKE ?
                  AND COALESCE(published_account_id, '') IN ('', 'default')
                """,
                (project_id, plat, f"{day}%"),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM draft_records
                WHERE project_id = ?
                  AND platform = ?
                  AND status IN ('in_draft_box', 'published')
                  AND updated_at LIKE ?
                  AND published_account_id = ?
                """,
                (project_id, plat, f"{day}%", aid),
            ).fetchone()
        return int(row["cnt"] or 0) if row else 0

    def count_today_pushed_by_platform(
        self,
        project_id: str,
        *,
        today_str: str | None = None,
    ) -> dict[str, int]:
        """Count today's in_draft_box/published records per platform by updated_at date prefix."""
        day = (today_str or dt.date.today().isoformat()).strip()
        counts = {plat: 0 for plat in DEFAULT_DAILY_PUBLISH_LIMITS}
        rows = self._conn.execute(
            """
            SELECT platform, COUNT(*) AS cnt
            FROM draft_records
            WHERE project_id = ?
              AND status IN ('in_draft_box', 'published')
              AND updated_at LIKE ?
            GROUP BY platform
            """,
            (project_id, f"{day}%"),
        ).fetchall()
        for row in rows:
            plat = str(row["platform"] or "").strip().lower()
            if plat in counts:
                counts[plat] = int(row["cnt"] or 0)
        return counts

    @staticmethod
    def _row_to_chat_session(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "project_id": row["project_id"],
            "title": row["title"] or "",
            "messages": json.loads(row["messages_json"] or "[]"),
            "summary_outline": row["summary_outline"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def save_chat_session(
        self,
        project_id: str,
        messages: list[dict[str, Any]],
        *,
        session_id: int | None = None,
        title: str = "",
        summary_outline: str = "",
    ) -> dict[str, Any]:
        """Insert or update a persisted WeChat-style original creation chat session."""
        now = _utc_now()
        clean_msgs = [
            {
                "role": str(m.get("role") or "user").strip().lower(),
                "content": str(m.get("content") or "").strip(),
            }
            for m in (messages or [])
            if isinstance(m, dict) and str(m.get("content") or "").strip()
        ]
        clean_title = str(title or "").strip()
        if not clean_title:
            first_user = next((m["content"] for m in clean_msgs if m["role"] == "user"), "")
            clean_title = first_user[:32] if first_user else "原创讨论"
        msgs_json = json.dumps(clean_msgs, ensure_ascii=False)
        clean_outline = str(summary_outline or "").strip()

        if session_id is not None:
            row = self._conn.execute(
                "SELECT id FROM original_chat_sessions WHERE id = ? AND project_id = ?",
                (int(session_id), project_id),
            ).fetchone()
            if row is not None:
                self._conn.execute(
                    """
                    UPDATE original_chat_sessions
                    SET title = ?, messages_json = ?, summary_outline = ?, updated_at = ?
                    WHERE id = ? AND project_id = ?
                    """,
                    (clean_title, msgs_json, clean_outline, now, int(session_id), project_id),
                )
                self._conn.commit()
                updated = self._conn.execute(
                    "SELECT * FROM original_chat_sessions WHERE id = ?",
                    (int(session_id),),
                ).fetchone()
                return self._row_to_chat_session(updated)

        cur = self._conn.execute(
            """
            INSERT INTO original_chat_sessions (
                project_id, title, messages_json, summary_outline, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (project_id, clean_title, msgs_json, clean_outline, now, now),
        )
        self._conn.commit()
        new_row = self._conn.execute(
            "SELECT * FROM original_chat_sessions WHERE id = ?",
            (int(cur.lastrowid),),
        ).fetchone()
        return self._row_to_chat_session(new_row)

    def list_chat_sessions(self, project_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM original_chat_sessions
            WHERE project_id = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            (project_id, max(1, int(limit))),
        ).fetchall()
        return [self._row_to_chat_session(r) for r in rows]

    def get_latest_chat_session(self, project_id: str) -> dict[str, Any] | None:
        items = self.list_chat_sessions(project_id, limit=1)
        return items[0] if items else None

    def get_user_strategy_profile(self, project_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM user_strategy_profiles WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        if not row:
            return {
                "project_id": project_id,
                "preferences": {
                    "core_topics": [],
                    "tone_style": "",
                    "audience_focus": "",
                    "media_preference": "优先自动生成配图与短视频",
                    "taboos": [],
                },
                "summary_markdown": "",
                "updated_at": "",
            }
        return {
            "project_id": row["project_id"],
            "preferences": json.loads(row["preferences_json"] or "{}"),
            "summary_markdown": row["summary_markdown"] or "",
            "updated_at": row["updated_at"] or "",
        }

    def upsert_user_strategy_profile(
        self,
        project_id: str,
        preferences: dict[str, Any],
        summary_markdown: str,
    ) -> dict[str, Any]:
        now = _utc_now()
        pref_obj = preferences if isinstance(preferences, dict) else {}
        self._conn.execute(
            """
            INSERT INTO user_strategy_profiles (project_id, preferences_json, summary_markdown, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(project_id) DO UPDATE SET
                preferences_json = excluded.preferences_json,
                summary_markdown = excluded.summary_markdown,
                updated_at = excluded.updated_at
            """,
            (project_id, json.dumps(pref_obj, ensure_ascii=False), str(summary_markdown or "").strip(), now),
        )
        self._conn.commit()
        return self.get_user_strategy_profile(project_id)

    def has_today_user_original_task(
        self,
        project_id: str,
        *,
        today_str: str | None = None,
    ) -> bool:
        """Return True if the project already has an original draft or chat session created/updated today."""
        day = (today_str or dt.date.today().isoformat()).strip()
        like_pat = f"{day}%"
        row_draft = self._conn.execute(
            """
            SELECT 1 FROM draft_records
            WHERE project_id = ?
              AND source_type = 'original'
              AND (created_at LIKE ? OR updated_at LIKE ?)
            LIMIT 1
            """,
            (project_id, like_pat, like_pat),
        ).fetchone()
        if row_draft is not None:
            return True
        row_chat = self._conn.execute(
            """
            SELECT 1 FROM original_chat_sessions
            WHERE project_id = ?
              AND (created_at LIKE ? OR updated_at LIKE ?)
            LIMIT 1
            """,
            (project_id, like_pat, like_pat),
        ).fetchone()
        return row_chat is not None

    @staticmethod
    def _row_to_comment(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "project_id": row["project_id"],
            "platform": row["platform"],
            "fingerprint": row["fingerprint"],
            "author": row["author"] or "",
            "post_title": row["post_title"] or "",
            "content": row["content"] or "",
            "intent": row["intent"] or "normal",
            "reply_drafts": json.loads(row["reply_drafts_json"] or "[]"),
            "status": row["status"] or "pending",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_comment_record(
        self,
        project_id: str,
        *,
        platform: str,
        author: str,
        post_title: str,
        content: str,
        intent: str = "normal",
        reply_drafts: list[str] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a comment record deduplicated permanently by sha256(platform|author|content)."""
        plat = str(platform or "").strip().lower()
        clean_author = str(author or "").strip()
        clean_content = str(content or "").strip()
        clean_post = str(post_title or "").strip()
        clean_intent = str(intent or "normal").strip().lower()
        if clean_intent not in ("high", "normal", "negative"):
            clean_intent = "normal"
        fp = hashlib.sha256(f"{plat}|{clean_author}|{clean_content}".encode("utf-8")).hexdigest()[:32]

        existing = self._conn.execute(
            """
            SELECT * FROM platform_comments
            WHERE project_id = ? AND platform = ? AND fingerprint = ?
            """,
            (project_id, plat, fp),
        ).fetchone()
        if existing is not None:
            return self._row_to_comment(existing), False

        now = _utc_now()
        drafts_list = [str(x).strip() for x in (reply_drafts or []) if str(x).strip()]
        cur = self._conn.execute(
            """
            INSERT INTO platform_comments (
                project_id, platform, fingerprint, author, post_title, content,
                intent, reply_drafts_json, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                project_id,
                plat,
                fp,
                clean_author,
                clean_post,
                clean_content,
                clean_intent,
                json.dumps(drafts_list, ensure_ascii=False),
                now,
                now,
            ),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM platform_comments WHERE id = ?",
            (int(cur.lastrowid),),
        ).fetchone()
        return self._row_to_comment(row), True

    def list_comment_records(
        self,
        project_id: str,
        *,
        status: str | None = None,
        platform: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List comment records prioritized by high intent first, then newest id DESC."""
        clauses = ["project_id = ?"]
        params: list[Any] = [project_id]
        if status and status != "all":
            clauses.append("status = ?")
            params.append(str(status).strip().lower())
        if platform and platform != "all":
            clauses.append("platform = ?")
            params.append(str(platform).strip().lower())
        params.append(max(1, int(limit)))
        rows = self._conn.execute(
            f"""
            SELECT * FROM platform_comments
            WHERE {' AND '.join(clauses)}
            ORDER BY CASE WHEN intent = 'high' THEN 0 WHEN intent = 'negative' THEN 1 ELSE 2 END, id DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
        return [self._row_to_comment(r) for r in rows]

    def update_comment_status(self, comment_id: int, status: str) -> dict[str, Any] | None:
        st = str(status or "").strip().lower()
        if st not in VALID_COMMENT_STATUSES:
            raise ValueError(f"Invalid comment status: {status!r} (allowed: {VALID_COMMENT_STATUSES})")
        row = self._conn.execute(
            "SELECT id FROM platform_comments WHERE id = ?",
            (int(comment_id),),
        ).fetchone()
        if row is None:
            return None
        now = _utc_now()
        self._conn.execute(
            "UPDATE platform_comments SET status = ?, updated_at = ? WHERE id = ?",
            (st, now, int(comment_id)),
        )
        self._conn.commit()
        updated = self._conn.execute(
            "SELECT * FROM platform_comments WHERE id = ?",
            (int(comment_id),),
        ).fetchone()
        return self._row_to_comment(updated) if updated else None

    def list_projects(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM projects ORDER BY created_at ASC, project_id ASC"
        ).fetchall()
        return [self._row_to_project(r) for r in rows]

    def list_project_platforms(
        self,
        project_id: str,
        profile_root: Path | str = Path("data/browser_profiles"),
    ) -> list[dict[str, Any]]:
        project = self.get_project(project_id)
        if not project:
            raise KeyError(f"Project not found: {project_id}")

        results: list[dict[str, Any]] = []
        for entry in project.get("platforms") or []:
            plat = str(entry.get("platform", "")).strip().lower()
            if not plat:
                continue
            prof_dir = get_project_profile_dir(project_id, plat, root=profile_root)
            logged_in = prof_dir.is_dir() and any(prof_dir.iterdir())
            results.append(
                {
                    "platform": plat,
                    "account_label": str(entry.get("account_label") or plat),
                    "enabled": bool(entry.get("enabled", True)),
                    "profile_dir": str(prof_dir),
                    "logged_in": logged_in,
                }
            )
        return results

    def add_benchmark_account(self, project_id: str, account_dict: dict[str, Any]) -> dict[str, Any]:
        project = self.get_project(project_id)
        if not project:
            raise KeyError(f"Project not found: {project_id}")
        platform = str(account_dict.get("platform") or "xiaohongshu").strip().lower()
        name = str(account_dict.get("name") or "").strip()
        if not name:
            raise ValueError("Benchmark account name is required")
        url = str(account_dict.get("url") or account_dict.get("feed_url") or "").strip()
        feed_url = str(account_dict.get("feed_url") or url).strip()
        raw_id = str(account_dict.get("id") or f"bench-{platform}-{abs(hash(name + url)) % 100000}")
        acc_id = _safe_segment(raw_id, "account_id")
        daily_limit = max(1, int(account_dict.get("daily_history_limit", 10)))

        new_acc = {
            "id": acc_id,
            "platform": platform,
            "name": name,
            "url": url,
            "feed_url": feed_url,
            "daily_history_limit": daily_limit,
        }
        accounts = [
            a for a in (project.get("benchmark_accounts") or []) if a.get("id") != acc_id
        ]
        accounts.append(new_acc)
        project["benchmark_accounts"] = accounts
        self.upsert_project(project)
        return new_acc

    def remove_benchmark_account(self, project_id: str, account_id: str) -> bool:
        project = self.get_project(project_id)
        if not project:
            raise KeyError(f"Project not found: {project_id}")
        old = project.get("benchmark_accounts") or []
        new_list = [a for a in old if a.get("id") != account_id]
        if len(new_list) == len(old):
            return False
        project["benchmark_accounts"] = new_list
        self.upsert_project(project)
        return True

    # ------------------------------------------------------------------
    # Saved Hot Trends CRUD
    # ------------------------------------------------------------------
    def save_hot_trend(
        self,
        project_id: str,
        *,
        title: str,
        source: str = "",
        url: str = "",
        angle_suggestion: str = "",
    ) -> dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("Hot trend title is required")
        now = _utc_now()
        cur = self._conn.execute(
            """
            INSERT INTO saved_hot_trends (
                project_id, title, source, url, angle_suggestion, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (project_id, clean_title, source.strip(), url.strip(), angle_suggestion.strip(), now),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM saved_hot_trends WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return dict(row)

    def list_saved_hot_trends(self, project_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM saved_hot_trends WHERE project_id = ? ORDER BY id DESC",
            (project_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_hot_trend(self, trend_id: int) -> bool:
        cur = self._conn.execute(
            "DELETE FROM saved_hot_trends WHERE id = ?", (int(trend_id),)
        )
        self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # 6-State Draft Lifecycle
    # ------------------------------------------------------------------
    def _row_to_draft(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "project_id": row["project_id"],
            "source_type": row["source_type"],
            "source_ref": row["source_ref"],
            "platform": row["platform"],
            "title": row["title"],
            "status": row["status"],
            "draft_dir": row["draft_dir"],
            "cover_path": row["cover_path"],
            "warnings_count": row["warnings_count"],
            "published_url": row["published_url"],
            "published_account_id": str(row["published_account_id"] or "") if "published_account_id" in row.keys() else "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_draft_record(
        self,
        project_id: str,
        *,
        source_type: str,
        source_ref: str,
        platform: str,
        title: str,
        status: str = "draft_generated",
        draft_dir: str = "",
        cover_path: str = "",
        warnings_count: int = 0,
    ) -> dict[str, Any]:
        if status not in DRAFT_STATUSES:
            raise ValueError(f"Invalid draft status: {status!r} (allowed: {DRAFT_STATUSES})")
        if source_type not in VALID_SOURCE_TYPES:
            raise ValueError(
                f"Invalid source_type: {source_type!r} (allowed: {VALID_SOURCE_TYPES})"
            )
        now = _utc_now()
        cur = self._conn.execute(
            """
            INSERT INTO draft_records (
                project_id, source_type, source_ref, platform, title,
                status, draft_dir, cover_path, warnings_count, published_url,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
            """,
            (
                project_id,
                source_type,
                source_ref,
                platform.strip().lower(),
                title.strip(),
                status,
                draft_dir,
                cover_path,
                int(warnings_count),
                now,
                now,
            ),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM draft_records WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return self._row_to_draft(row)

    def update_draft_status(
        self,
        draft_id: int,
        new_status: str,
        *,
        published_url: str = "",
        published_account_id: str | None = None,
    ) -> dict[str, Any]:
        if new_status not in DRAFT_STATUSES:
            raise ValueError(
                f"Invalid draft status: {new_status!r} (allowed: {DRAFT_STATUSES})"
            )
        existing = self._conn.execute(
            "SELECT * FROM draft_records WHERE id = ?", (draft_id,)
        ).fetchone()
        if not existing:
            raise KeyError(f"Draft record not found: {draft_id}")

        now = _utc_now()
        final_url = published_url if published_url else existing["published_url"]
        existing_acct = (
            str(existing["published_account_id"] or "")
            if "published_account_id" in existing.keys()
            else ""
        )
        final_acct = (
            str(published_account_id).strip()
            if published_account_id is not None
            else existing_acct
        )
        self._conn.execute(
            """
            UPDATE draft_records
               SET status = ?, published_url = ?, published_account_id = ?, updated_at = ?
             WHERE id = ?
            """,
            (new_status, final_url, final_acct, now, draft_id),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM draft_records WHERE id = ?", (draft_id,)
        ).fetchone()
        return self._row_to_draft(row)

    def update_draft_bundle(
        self,
        draft_id: int,
        *,
        draft_dir: str,
        cover_path: str = "",
        warnings_count: int = 0,
    ) -> dict[str, Any]:
        existing = self._conn.execute(
            "SELECT * FROM draft_records WHERE id = ?", (int(draft_id),)
        ).fetchone()
        if not existing:
            raise KeyError(f"Draft record not found: {draft_id}")

        now = _utc_now()
        self._conn.execute(
            """
            UPDATE draft_records
               SET draft_dir = ?, cover_path = ?, warnings_count = ?, updated_at = ?
             WHERE id = ?
            """,
            (draft_dir, cover_path, int(warnings_count), now, int(draft_id)),
        )
        self._conn.commit()
        row = self._conn.execute(
            "SELECT * FROM draft_records WHERE id = ?", (int(draft_id),)
        ).fetchone()
        return self._row_to_draft(row)

    def get_draft(self, draft_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM draft_records WHERE id = ?", (int(draft_id),)
        ).fetchone()
        return self._row_to_draft(row) if row else None

    def list_drafts(
        self,
        project_id: str,
        *,
        platform: str | None = None,
        status: str | None = None,
        source_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["project_id = ?"]
        params: list[Any] = [project_id]
        if platform:
            clauses.append("platform = ?")
            params.append(platform.strip().lower())
        if status:
            if status not in DRAFT_STATUSES:
                raise ValueError(f"Invalid status filter: {status!r}")
            clauses.append("status = ?")
            params.append(status)
        if source_type:
            clauses.append("source_type = ?")
            params.append(source_type)
        params.append(max(1, int(limit)))

        sql = (
            f"SELECT * FROM draft_records WHERE {' AND '.join(clauses)} "
            "ORDER BY id DESC LIMIT ?"
        )
        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_draft(r) for r in rows]

    # ------------------------------------------------------------------
    # Permanent Benchmark Deduplication
    # ------------------------------------------------------------------
    def is_benchmark_seen(self, project_id: str, fingerprint: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM benchmark_seen_items WHERE project_id = ? AND fingerprint = ?",
            (project_id, fingerprint),
        ).fetchone()
        return row is not None

    def mark_benchmark_seen(
        self,
        project_id: str,
        account_id: str,
        fingerprint: str,
        title: str,
        url: str,
        is_today: bool,
        fetched_date: str,
    ) -> bool:
        now = _utc_now()
        cur = self._conn.execute(
            """
            INSERT OR IGNORE INTO benchmark_seen_items (
                project_id, account_id, fingerprint, title, url,
                is_today, fetched_date, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_id,
                account_id,
                fingerprint,
                title.strip(),
                url.strip(),
                1 if is_today else 0,
                fetched_date,
                now,
            ),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def count_today_history_fetched(
        self,
        project_id: str,
        account_id: str,
        date_str: str,
    ) -> int:
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt
              FROM benchmark_seen_items
             WHERE project_id = ?
               AND account_id = ?
               AND fetched_date = ?
               AND is_today = 0
            """,
            (project_id, account_id, date_str),
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def list_benchmark_items(
        self,
        project_id: str,
        *,
        account_id: str | None = None,
        range_mode: str = "10d",
        today_str: str | None = None,
    ) -> list[dict[str, Any]]:
        """List seen benchmark items filtered by account_id and date window (today|10d|30d|all)."""
        ref_str = today_str or dt.date.today().isoformat()
        ref_date = dt.date.fromisoformat(ref_str)

        clauses = ["project_id = ?"]
        params: list[Any] = [project_id]
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)

        mode = (range_mode or "10d").strip().lower()
        if mode == "today":
            clauses.append("fetched_date = ?")
            params.append(ref_str)
        elif mode == "10d":
            cutoff = (ref_date - dt.timedelta(days=9)).isoformat()
            clauses.append("fetched_date >= ?")
            params.append(cutoff)
        elif mode == "30d":
            cutoff = (ref_date - dt.timedelta(days=29)).isoformat()
            clauses.append("fetched_date >= ?")
            params.append(cutoff)
        elif mode != "all":
            raise ValueError(f"Invalid range_mode: {range_mode!r} (expected today|10d|30d|all)")

        rows = self._conn.execute(
            f"SELECT * FROM benchmark_seen_items WHERE {' AND '.join(clauses)} "
            "ORDER BY fetched_date DESC, created_at DESC",
            params,
        ).fetchall()

        # Index project drafts by source_ref for O(1) attachment
        drafts = self.list_drafts(project_id, limit=500)
        draft_by_ref: dict[str, dict[str, Any]] = {}
        for d in drafts:
            ref_val = d.get("source_ref") or ""
            if ref_val and ref_val not in draft_by_ref:
                draft_by_ref[ref_val] = d

        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["is_today"] = bool(item["is_today"])
            linked = draft_by_ref.get(item["url"]) or draft_by_ref.get(item["title"])
            item["draft"] = linked
            results.append(item)
        return results

    def get_benchmark_stats(
        self,
        project_id: str,
        account_id: str,
        date_str: str,
        daily_history_limit: int = 10,
    ) -> dict[str, int]:
        today_latest = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt
              FROM benchmark_seen_items
             WHERE project_id = ? AND account_id = ? AND fetched_date = ? AND is_today = 1
            """,
            (project_id, account_id, date_str),
        ).fetchone()
        history_today = self.count_today_history_fetched(project_id, account_id, date_str)
        total_deduped = self._conn.execute(
            """
            SELECT COUNT(*) AS cnt
              FROM benchmark_seen_items
             WHERE project_id = ? AND account_id = ?
            """,
            (project_id, account_id),
        ).fetchone()
        return {
            "today_latest_count": int(today_latest["cnt"]) if today_latest else 0,
            "history_today_count": history_today,
            "history_daily_limit": int(daily_history_limit),
            "total_deduped_count": int(total_deduped["cnt"]) if total_deduped else 0,
        }
