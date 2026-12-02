"""备份报告与清单：把"跑完了"变成"能证明备份完整"。

三个产物（都写在输出目录根部）：

- ``backup-report.json``：本次任务的统计、成功/失败计数与退出码依据
- ``manifest.json``：笔记/附件与本地文件的映射，重跑时据此复用同一路径
- ``failed-items.json``：失败项目明细（笔记 / 附件 / 导出 / 分页），可重试
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

REPORT_FILE = "backup-report.json"
MANIFEST_FILE = "manifest.json"
FAILED_FILE = "failed-items.json"

EXIT_OK = 0
EXIT_FATAL = 1
EXIT_CONFIG = 2
EXIT_PARTIAL = 3


@dataclass
class Failure:
    """一条失败明细。``kind`` 取 note / attachment / export / pagination / list。"""

    kind: str
    item_id: str = ""
    title: str = ""
    stage: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "id": self.item_id,
            "title": self.title,
            "stage": self.stage,
            "reason": self.reason,
        }


@dataclass
class BackupReport:
    """一次备份任务的完整统计。退出码由 :attr:`exit_code` 统一给出。"""

    output_dir: str = ""
    started_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    formats_requested: list[str] = field(default_factory=list)
    formats_succeeded: dict[str, int] = field(default_factory=dict)
    formats_failed: dict[str, str] = field(default_factory=dict)
    notes_total: int = 0
    notes_success: int = 0
    notes_failed: int = 0
    notes_without_guid: int = 0
    todos_total: int = 0
    attachments_total: int = 0
    attachments_success: int = 0
    attachments_failed: int = 0
    attachments_skipped: int = 0
    pages: int = 0
    pagination_complete: bool = True
    failures: list[Failure] = field(default_factory=list)
    # 不构成失败、但需要让用户看到的异常情况（如接口少了 taskList 字段）
    warnings: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ #
    # 统计
    # ------------------------------------------------------------------ #
    @property
    def files_written(self) -> int:
        return sum(self.formats_succeeded.values())

    @property
    def complete(self) -> bool:
        """是否"所有要求的备份任务都完成"。"""
        return not self.missing

    @property
    def missing(self) -> list[str]:
        """列出让本次备份不完整的所有原因（空列表表示完整）。"""
        reasons: list[str] = []
        if self.notes_failed:
            reasons.append(f"{self.notes_failed} 条笔记详情拉取失败")
        if self.notes_without_guid:
            reasons.append(f"{self.notes_without_guid} 条笔记缺少 guid 无法抓取")
        if self.attachments_failed:
            reasons.append(f"{self.attachments_failed} 个附件下载失败")
        if self.formats_failed:
            reasons.append("导出失败：" + "、".join(sorted(self.formats_failed)))
        if not self.pagination_complete:
            reasons.append("分页未确认完整")
        return reasons

    @property
    def exit_code(self) -> int:
        """0 完整 / 3 部分成功。1 与 2 由调用方（致命错误、配置错误）决定。"""
        return EXIT_PARTIAL if self.missing else EXIT_OK

    def add_failure(
        self,
        kind: str,
        item_id: str = "",
        title: str = "",
        stage: str = "",
        reason: str = "",
    ) -> None:
        self.failures.append(
            Failure(kind=kind, item_id=item_id, title=title, stage=stage, reason=reason)
        )

    # ------------------------------------------------------------------ #
    # 落盘
    # ------------------------------------------------------------------ #
    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.started_at,
            "output_dir": os.path.abspath(self.output_dir) if self.output_dir else "",
            "complete": self.complete,
            "missing": self.missing,
            "exit_code": self.exit_code,
            "pagination": {"pages": self.pages, "complete": self.pagination_complete},
            "notes": {
                "total": self.notes_total,
                "success": self.notes_success,
                "failed": self.notes_failed,
                "without_guid": self.notes_without_guid,
            },
            "todos": {"total": self.todos_total},
            "attachments": {
                "total": self.attachments_total,
                "success": self.attachments_success,
                "failed": self.attachments_failed,
                "skipped": self.attachments_skipped,
            },
            "exports": {
                "requested": list(self.formats_requested),
                "succeeded": dict(self.formats_succeeded),
                "failed": dict(self.formats_failed),
            },
            "failure_count": len(self.failures),
            "warnings": list(self.warnings),
        }

    def write(self, output_dir: str) -> list[str]:
        """写出 backup-report.json 与 failed-items.json，返回两个路径。"""
        os.makedirs(output_dir, exist_ok=True)
        report_path = os.path.join(output_dir, REPORT_FILE)
        failed_path = os.path.join(output_dir, FAILED_FILE)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, ensure_ascii=False, indent=2)
        payload = {
            "generated_at": self.started_at,
            "count": len(self.failures),
            "items": [f.to_dict() for f in self.failures],
        }
        with open(failed_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        return [report_path, failed_path]


class Manifest:
    """输出目录内文件的路径索引，重跑时复用同一路径，避免 ``_2``、``_3`` 堆积。"""

    def __init__(self, root: str, files: Optional[dict[str, Any]] = None) -> None:
        self.root = root
        self.files: dict[str, Any] = files or {}

    @classmethod
    def load(cls, root: str) -> "Manifest":
        path = os.path.join(root, MANIFEST_FILE)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return cls(root)
        files = data.get("files") if isinstance(data, dict) else None
        return cls(root, files if isinstance(files, dict) else {})

    def get(self, key: str) -> Optional[str]:
        entry = self.files.get(key)
        if isinstance(entry, dict):
            path = entry.get("path")
            return str(path) if path else None
        if isinstance(entry, str):
            return entry
        return None

    def absolute(self, key_or_path: str) -> str:
        path = self.get(key_or_path) or key_or_path
        return os.path.normcase(os.path.abspath(os.path.join(self.root, path)))

    def set(self, key: str, rel_path: str, **extra: Any) -> None:
        entry: dict[str, Any] = {"path": rel_path.replace("\\", "/"), "updated": datetime.now().isoformat(timespec="seconds")}
        entry.update(extra)
        self.files[key] = entry

    def save(self, stats: Optional[dict[str, Any]] = None) -> str:
        os.makedirs(self.root, exist_ok=True)
        path = os.path.join(self.root, MANIFEST_FILE)
        payload: dict[str, Any] = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "files": self.files,
        }
        if stats:
            payload["stats"] = stats
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        return path
