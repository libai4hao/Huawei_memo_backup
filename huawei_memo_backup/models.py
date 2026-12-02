"""数据模型定义。

将华为云返回的原始 JSON 归一化为统一的 Note / Todo / Attachment 对象，
供解析器和各个导出器使用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Union

_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')

# Windows 保留设备名：即便带扩展名也不建议使用，否则资源管理器/云同步/打包工具会异常
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def guard_reserved_name(name: str) -> str:
    """给 Windows 保留名加下划线前缀（CON -> _CON）。"""
    if name.split(".")[0].strip().upper() in _RESERVED_NAMES:
        return f"_{name}"
    return name


def to_bool(value: Any) -> bool:
    """把接口字段转成布尔。

    华为接口部分字段会返回 "0" / "false" 这类字符串，直接用 bool() 会得到 True，
    因此这里显式按真值语义判断。
    """
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    return bool(value)


def to_int(value: Any, default: int = 0) -> int:
    """宽松转整数：接口偶发返回空串或非数字时不要整批崩掉。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_datetime(ts: Optional[int]) -> Optional[datetime]:
    """把华为返回的时间戳（秒或毫秒）转换为本地 datetime。"""
    if ts is None:
        return None
    try:
        value = int(ts)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    # 大于 10^12 视为毫秒级时间戳
    if value > 1_000_000_000_000:
        value = value // 1000
    try:
        return datetime.fromtimestamp(value)
    except (OverflowError, OSError, ValueError):
        return None


@dataclass
class Attachment:
    """备忘录中的附件（通常是图片）。

    下载所需的关键字段为 kind + note_guid + asset_id + version_id，
    用于拼出 /proxy/v1/download 的下载路径。
    """

    name: str = ""
    asset_id: str = ""
    version_id: str = ""
    kind: str = ""
    note_guid: str = ""
    resource_type: int = 0
    resource_length: int = 0
    hash: str = ""
    is_original: bool = False
    local_path: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def downloadable(self) -> bool:
        return bool(self.asset_id and self.version_id and self.note_guid and self.kind)


# content_blocks 中的一个块：("text", 文本) 或 ("image", Attachment)
ContentBlock = tuple[str, Union[str, Attachment]]


@dataclass
class Note:
    """一条归一化后的备忘录。"""

    guid: str
    kind: str = "newnote"
    note_guid: str = ""
    title: str = ""
    html_content: str = ""
    text_content: str = ""
    created: Optional[int] = None
    modified: Optional[int] = None
    folder: str = ""
    tag_id: str = ""
    fold_id: str = ""
    favorite: bool = False
    has_attachment: bool = False
    has_todo: bool = False
    attachments: list[Attachment] = field(default_factory=list)
    # 有序的图文块，供导出器还原图文混排顺序
    content_blocks: list[ContentBlock] = field(default_factory=list)
    # 保留原始数据，方便排查网页端到底返回了什么
    raw_summary: dict[str, Any] = field(default_factory=dict)
    raw_detail: dict[str, Any] = field(default_factory=dict)
    # 详情拉取失败时写入原因，导出阶段据此跳过，避免产出空正文的假笔记
    detail_error: str = ""

    @property
    def created_dt(self) -> Optional[datetime]:
        return _to_datetime(self.created)

    @property
    def modified_dt(self) -> Optional[datetime]:
        return _to_datetime(self.modified)

    @property
    def display_title(self) -> str:
        """用于展示的标题：没有标题时取正文首行。"""
        if self.title.strip():
            return self.title.strip().splitlines()[0][:50]
        first_line = (self.text_content or "").strip().splitlines()
        if first_line:
            return first_line[0][:50]
        return "无标题"

    def safe_filename(self, max_len: int = 60) -> str:
        """生成可用作文件名的安全字符串（不含扩展名）。"""
        base = _INVALID_FILENAME_CHARS.sub("_", self.display_title).strip().strip(".")
        base = re.sub(r"\s+", " ", base)
        if not base:
            base = "无标题"
        if len(base) > max_len:
            base = base[:max_len].rstrip()
        return guard_reserved_name(base or "无标题")

    def to_dict(self, include_raw: bool = False) -> dict[str, Any]:
        """转成可 JSON 序列化的字典。

        ``include_raw`` 为真时附带 ``raw_summary`` / ``raw_detail``（接口原始响应），
        用于排查接口变更；默认关闭，避免备份文件体积和敏感字段无谓膨胀。
        """
        data: dict[str, Any] = {
            "guid": self.guid,
            "kind": self.kind,
            "note_guid": self.note_guid,
            "title": self.title,
            "folder": self.folder,
            "favorite": self.favorite,
            "created": self.created,
            "modified": self.modified,
            "created_readable": self.created_dt.isoformat() if self.created_dt else None,
            "modified_readable": self.modified_dt.isoformat() if self.modified_dt else None,
            "text_content": self.text_content,
            "html_content": self.html_content,
            "detail_error": self.detail_error,
            "attachments": [
                {
                    "name": a.name,
                    "asset_id": a.asset_id,
                    "version_id": a.version_id,
                    "resource_type": a.resource_type,
                    "resource_length": a.resource_length,
                    "hash": a.hash,
                    "is_original": a.is_original,
                    "local_path": a.local_path,
                }
                for a in self.attachments
            ],
        }
        if include_raw:
            data["raw_summary"] = self.raw_summary
            data["raw_detail"] = self.raw_detail
        return data


@dataclass
class Todo:
    """一条待办事项（来自列表接口的 taskList）。"""

    guid: str = ""
    body: str = ""
    completed: bool = False
    created: Optional[int] = None
    modified: Optional[int] = None
    due_date: Optional[int] = None
    reminder_time: Optional[int] = None
    importance: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def modified_dt(self) -> Optional[datetime]:
        return _to_datetime(self.modified)

    @property
    def reminder_dt(self) -> Optional[datetime]:
        return _to_datetime(self.reminder_time)

    @property
    def due_dt(self) -> Optional[datetime]:
        return _to_datetime(self.due_date)

    def to_dict(self, include_raw: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "guid": self.guid,
            "body": self.body,
            "completed": self.completed,
            "importance": self.importance,
            "created": self.created,
            "modified": self.modified,
            "due_date": self.due_date,
            "due_readable": self.due_dt.isoformat() if self.due_dt else None,
            "reminder_time": self.reminder_time,
            "reminder_readable": self.reminder_dt.isoformat() if self.reminder_dt else None,
        }
        if include_raw:
            data["raw"] = self.raw
        return data
