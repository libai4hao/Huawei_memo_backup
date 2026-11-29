"""备份流程编排：抓取 -> 分类映射 -> 详情/下载附件 -> 解析 -> 多格式导出。"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime

from .client import HuaweiCloudClient
from .exporters import get_exporter
from .models import Attachment, Note
from .parser import parse_note

logger = logging.getLogger(__name__)

_FAILED_REPORT = "failed-notes.txt"
_SAFE_GUID = re.compile(r"[^0-9a-zA-Z]")


def _attachment_filename(note: Note, index: int, att: Attachment) -> str:
    """附件名带笔记 guid 前缀，避免不同笔记标题相同而导致互相覆盖。"""
    base = note.safe_filename(max_len=30)
    ext = os.path.splitext(att.name)[1] or ".jpg"
    guid = _SAFE_GUID.sub("", note.guid or "")[:8] or "noguid"
    return f"{base}_{guid}_{index + 1}{ext}"


def _already_downloaded(path: str, att: Attachment) -> bool:
    """已存在且大小与接口声明一致时跳过重复下载（重跑更省时）。"""
    if not os.path.exists(path) or att.resource_length <= 0:
        return False
    try:
        return os.path.getsize(path) == att.resource_length
    except OSError:
        return False


def _map_folder(note: Note, tags: dict[str, dict[str, str]]) -> str:
    for key in (note.tag_id, note.fold_id):
        if key and key in tags:
            return tags[key]["name"]
    return ""


def _write_failed_report(output_dir: str, failed: list[Note]) -> str:
    """把详情拉取失败的笔记写成清单，便于重跑或手工补抓。"""
    path = os.path.join(output_dir, _FAILED_REPORT)
    lines = [
        "华为备忘录备份：详情拉取失败清单",
        f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"失败 {len(failed)} 条（已跳过导出，避免产出空正文的假笔记）",
        "",
    ]
    for note in failed:
        reason = " ".join((note.detail_error or "未知原因").split())
        lines.append(f"{note.guid}\t{note.display_title}\t{reason}")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


def run_backup(
    cookie: str,
    output_dir: str,
    formats: list[str],
    download_attachments: bool = True,
    include_todos: bool = True,
    request_interval: float = 0.5,
    pdf_font: str = "",
) -> dict[str, list[str]]:
    """执行一次完整备份。

    返回 ``{格式: [生成文件路径...]}``；若有笔记详情拉取失败，额外写入
    一份 ``failed-notes.txt`` 并以 ``"_failed"`` 作为 key 返回该路径。
    """
    os.makedirs(output_dir, exist_ok=True)
    stale_report = os.path.join(output_dir, _FAILED_REPORT)
    if os.path.exists(stale_report):
        try:
            os.remove(stale_report)
        except OSError:
            pass

    client = HuaweiCloudClient(cookie=cookie, request_interval=request_interval)

    notes, todos = client.list_all()
    tags = client.fetch_tags()
    attachments_dir = os.path.join(output_dir, "attachments")

    failed: list[Note] = []
    for note in client.iter_notes_with_detail(notes):
        if note.detail_error:
            # 详情没拿到就不导出：空正文的笔记比没有笔记更容易误导人
            failed.append(note)
            continue
        note.folder = _map_folder(note, tags)
        if download_attachments and note.attachments:
            os.makedirs(attachments_dir, exist_ok=True)
            for idx, att in enumerate(note.attachments):
                if not att.downloadable:
                    continue
                # 手写涂鸦的 .txt 矢量数据不下载，只下图片/附件本体
                if att.name.lower().endswith(".txt"):
                    continue
                filename = _attachment_filename(note, idx, att)
                dest = os.path.join(attachments_dir, filename)
                if _already_downloaded(dest, att):
                    att.local_path = dest
                    logger.debug("附件已存在，跳过下载：%s", filename)
                    continue
                if client.download_attachment(att, dest):
                    logger.info("已下载附件：%s", filename)
        parse_note(note)

    if failed:
        notes = [n for n in notes if not n.detail_error]
        logger.error(
            "%d 条笔记详情拉取失败，已跳过导出（清单见 %s）。",
            len(failed), os.path.join(output_dir, _FAILED_REPORT),
        )

    if not include_todos:
        todos = []

    if not notes and not todos:
        logger.warning("没有抓取到任何数据，请检查 Cookie 是否有效。")

    results: dict[str, list[str]] = {}
    for fmt in formats:
        try:
            exporter = get_exporter(fmt, output_dir, pdf_font=pdf_font)
            paths = exporter.export(notes, todos)
            results[fmt] = paths
            logger.info("已导出 %s：%d 个文件。", fmt, len(paths))
        except Exception as exc:  # noqa: BLE001
            logger.error("导出格式 %s 失败：%s", fmt, exc)
            results[fmt] = []

    if failed:
        results["_failed"] = [_write_failed_report(output_dir, failed)]

    return results
