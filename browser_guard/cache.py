"""BrowserGuard-Agent Step 3 SQLite + JSON 双写自愈选择器缓存模块。

提供持久化缓存表（`selector_entries`）与自愈审计日志表（`healing_audit_log`），
支持：
1. CSS / XPath 双选择器存储与命中计数；
2. 冷启动自动建库与零 Token 缓存回放统计；
3. 前端突变导致选择器失效时的自动更新与审计追踪；
4. 同步导出可读的 JSON 镜像文件。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class CacheEntry:
    """SQLite 中单条持久化选择器缓存记录。"""

    page_key: str
    intent: str
    css_selector: str
    xpath_selector: str
    primary_strategy: str
    grounding_source: str
    hit_count: int
    heal_count: int
    last_tokens_used: int
    updated_at: str


def _utc_now_iso() -> str:
    """返回精确到秒的 UTC ISO 时间戳。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class SQLiteSelectorCache:
    """基于 SQLite 的持久化自愈选择器缓存管理器，并可选同步导出 JSON 镜像。"""

    def __init__(self, db_path: Path, json_mirror_path: Path | None = None) -> None:
        self.db_path = db_path
        self.json_mirror_path = json_mirror_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        """初始化选择器主表与自愈审计日志表。"""
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS selector_entries (
                    page_key TEXT NOT NULL,
                    intent TEXT NOT NULL,
                    css_selector TEXT NOT NULL,
                    xpath_selector TEXT NOT NULL,
                    primary_strategy TEXT NOT NULL,
                    grounding_source TEXT NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    heal_count INTEGER NOT NULL DEFAULT 1,
                    last_tokens_used INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (page_key, intent)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS healing_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    page_key TEXT NOT NULL,
                    intent TEXT NOT NULL,
                    old_selector TEXT NOT NULL,
                    new_css_selector TEXT NOT NULL,
                    new_xpath_selector TEXT NOT NULL,
                    grounding_source TEXT NOT NULL,
                    llm_tokens_used INTEGER NOT NULL DEFAULT 0,
                    llm_reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def reset(self) -> None:
        """清空全部缓存记录与自愈审计日志（用于可复现的验证演练）。"""
        with self._connect() as conn:
            conn.execute("DELETE FROM selector_entries")
            conn.execute("DELETE FROM healing_audit_log")
        self._sync_json_mirror()

    def get(self, page_key: str, intent: str) -> CacheEntry | None:
        """按页面标识与操作意图查询缓存记录。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT page_key, intent, css_selector, xpath_selector, primary_strategy,
                       grounding_source, hit_count, heal_count, last_tokens_used, updated_at
                FROM selector_entries
                WHERE page_key = ? AND intent = ?
                """,
                (page_key, intent),
            ).fetchone()
        if row is None:
            return None
        return CacheEntry(
            page_key=str(row["page_key"]),
            intent=str(row["intent"]),
            css_selector=str(row["css_selector"]),
            xpath_selector=str(row["xpath_selector"]),
            primary_strategy=str(row["primary_strategy"]),
            grounding_source=str(row["grounding_source"]),
            hit_count=int(row["hit_count"]),
            heal_count=int(row["heal_count"]),
            last_tokens_used=int(row["last_tokens_used"]),
            updated_at=str(row["updated_at"]),
        )

    def upsert_healed(
        self,
        page_key: str,
        intent: str,
        css_selector: str,
        xpath_selector: str,
        primary_strategy: str,
        grounding_source: str,
        llm_tokens_used: int,
        llm_reason: str,
        old_selector: str = "",
    ) -> CacheEntry:
        """写入或更新自愈后的 CSS + XPath 双选择器，并记录审计日志。"""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO selector_entries (
                    page_key, intent, css_selector, xpath_selector, primary_strategy,
                    grounding_source, hit_count, heal_count, last_tokens_used, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 0, 1, ?, ?)
                ON CONFLICT(page_key, intent) DO UPDATE SET
                    css_selector = excluded.css_selector,
                    xpath_selector = excluded.xpath_selector,
                    primary_strategy = excluded.primary_strategy,
                    grounding_source = excluded.grounding_source,
                    heal_count = selector_entries.heal_count + 1,
                    last_tokens_used = excluded.last_tokens_used,
                    updated_at = excluded.updated_at
                """,
                (
                    page_key,
                    intent,
                    css_selector,
                    xpath_selector,
                    primary_strategy,
                    grounding_source,
                    llm_tokens_used,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT INTO healing_audit_log (
                    page_key, intent, old_selector, new_css_selector, new_xpath_selector,
                    grounding_source, llm_tokens_used, llm_reason, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    page_key,
                    intent,
                    old_selector,
                    css_selector,
                    xpath_selector,
                    grounding_source,
                    llm_tokens_used,
                    llm_reason,
                    now,
                ),
            )
        self._sync_json_mirror()
        entry = self.get(page_key, intent)
        if entry is None:
            raise RuntimeError(f"写入 SQLite 缓存后未能读取记录: {page_key}/{intent}")
        return entry

    def record_hit(self, page_key: str, intent: str) -> None:
        """记录一次零 Token 缓存命中并同步更新时间。"""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE selector_entries
                SET hit_count = hit_count + 1, updated_at = ?
                WHERE page_key = ? AND intent = ?
                """,
                (now, page_key, intent),
            )
        self._sync_json_mirror()

    def corrupt_entry(
        self,
        page_key: str,
        intent: str,
        broken_css: str = "#broken-mutated-v3",
        broken_xpath: str = "xpath=//button[@data-broken='true']",
    ) -> None:
        """故意破坏指定缓存条目的 CSS 与 XPath 选择器，用于验证自动自愈能力。"""
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE selector_entries
                SET css_selector = ?, xpath_selector = ?, updated_at = ?
                WHERE page_key = ? AND intent = ?
                """,
                (broken_css, broken_xpath, now, page_key, intent),
            )
            if cur.rowcount == 0:
                raise KeyError(f"无法破坏不存在的缓存条目: {page_key}/{intent}")
        self._sync_json_mirror()

    def get_stats(self, page_key: str) -> dict[str, Any]:
        """返回指定页面的缓存条目数、累计命中数、累计自愈数与审计日志条数。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS cached_entries,
                    COALESCE(SUM(hit_count), 0) AS total_hits,
                    COALESCE(SUM(heal_count), 0) AS total_heals
                FROM selector_entries
                WHERE page_key = ?
                """,
                (page_key,),
            ).fetchone()
            audit_row = conn.execute(
                "SELECT COUNT(*) AS audit_events FROM healing_audit_log WHERE page_key = ?",
                (page_key,),
            ).fetchone()
        return {
            "cached_entries": int(row["cached_entries"]),
            "total_hits": int(row["total_hits"]),
            "total_heals": int(row["total_heals"]),
            "audit_events": int(audit_row["audit_events"]),
        }

    def export_json(self, json_path: Path) -> None:
        """将当前 SQLite 选择器缓存与统计导出为可读 JSON 快照。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT page_key, intent, css_selector, xpath_selector, primary_strategy,
                       grounding_source, hit_count, heal_count, last_tokens_used, updated_at
                FROM selector_entries
                ORDER BY page_key, intent
                """
            ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            entry = CacheEntry(
                page_key=str(row["page_key"]),
                intent=str(row["intent"]),
                css_selector=str(row["css_selector"]),
                xpath_selector=str(row["xpath_selector"]),
                primary_strategy=str(row["primary_strategy"]),
                grounding_source=str(row["grounding_source"]),
                hit_count=int(row["hit_count"]),
                heal_count=int(row["heal_count"]),
                last_tokens_used=int(row["last_tokens_used"]),
                updated_at=str(row["updated_at"]),
            )
            grouped.setdefault(entry.page_key, {})[entry.intent] = asdict(entry)

        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(grouped, indent=2, ensure_ascii=False), encoding="utf-8")

    def _sync_json_mirror(self) -> None:
        if self.json_mirror_path is not None:
            self.export_json(self.json_mirror_path)
