"""备份流程编排：抓取 -> 分类映射 -> 详情/下载附件 -> 解析 -> 多格式导出。

结束时除了导出文件，还会写出三份可核验的产物：

- ``backup-report.json``：本次任务的统计与完整性结论
- ``manifest.json``：笔记/附件与本地文件的映射（重跑时复用路径）
- ``failed-items.json``：失败明细，可据此重试
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime

from .client import HuaweiCloudClient
from .exporters import get_exporter
from .models import Attachment, Note
from .parser import parse_note
from .report import BackupReport, Manifest

logger = logging.getLogger(__name__)

_FAILED_REPORT = "failed-notes.txt"
_META_SUFFIX = ".meta.json"
_SAFE_GUID = re.compile(r"[^0-9a-zA-Z]")


def _attachment_filename(note: Note, index: int, att: Attachment) -> str:
    """附件名带笔记 guid 前缀，避免不同笔记标题相同而导致互相覆盖。"""
    base = note.safe_filename(max_len=30)
    ext = os.path.splitext(att.name)[1] or ".jpg"
    guid = _SAFE_GUID.sub("", note.guid or "")[:8] or "noguid"
    return f"{base}_{guid}_{index + 1}{ext}"


def _cache_ok(path: str, att: Attachment) -> bool:
    """缓存是否可信：大小 + 侧车里的 asset_id / version_id / 哈希都要对得上。

    只比大小会让"云端内容换了、字节数没变"的附件一直用旧文件。
    """
    if not os.path.exists(path) or att.resource_length <= 0:
        return False
    try:
        if os.path.getsize(path) != att.resource_length:
            return False
        with open(path + _META_SUFFIX, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict):
        return False
    if str(meta.get("asset_id") or "") != att.asset_id:
        return False
    if str(meta.get("version_id") or "") != att.version_id:
        return False
    try:
        if int(meta.get("resource_length") or 0) != att.resource_length:
            return False
    except (TypeError, ValueError):
        return False
    if att.hash:
        recorded = str(meta.get("hash") or "").lower()
        if not recorded or recorded != att.hash.lower():
            return False
    return True


def _write_sidecar(path: str, att: Attachment) -> None:
    """记录附件的版本信息，供下次判断"还是不是同一个文件"。"""
    meta = {
        "asset_id": att.asset_id,
        "version_id": att.version_id,
        "resource_length": att.resource_length,
        "hash": att.hash,
        "downloaded_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        with open(path + _META_SUFFIX, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=2)
    except OSError as exc:
        logger.debug("写入附件侧车失败 %s：%s", path, exc)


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
    include_raw: bool = False,
) -> BackupReport:
    """执行一次完整备份，返回 :class:`BackupReport`。

    失败不再被吞掉：附件下载失败、导出失败、详情失败、分页不完整都会记进报告，
    并让 :attr:`BackupReport.exit_code` 变成 3。
    """
    os.makedirs(output_dir, exist_ok=True)
    stale_report = os.path.join(output_dir, _FAILED_REPORT)
    if os.path.exists(stale_report):
        try:
            os.remove(stale_report)
        except OSError:
            pass

    report = BackupReport(output_dir=output_dir, formats_requested=list(formats))
    manifest = Manifest.load(output_dir)
    client = HuaweiCloudClient(cookie=cookie, request_interval=request_interval)

    notes, todos = client.list_all()
    report.notes_total = len(notes) + len(client.notes_without_guid)
    report.pages = client.pages_fetched
    report.pagination_complete = client.pagination_complete
    if not report.pagination_complete:
        report.add_failure(
            "pagination", "", "", "list",
            f"只取到 {client.pages_fetched} 页（上限 {client.MAX_PAGES}）或接口未给出续拉游标",
        )
    for title in client.notes_without_guid:
        report.notes_without_guid += 1
        report.add_failure("note", "", title, "list", "接口未返回 guid，无法拉取详情")
    report.todos_total = len(todos) if include_todos else 0
    if include_todos and client.todos_missing:
        report.warnings.append("列表接口未返回 taskList，待办可能是空的，也可能接口已变更")

    tags = client.fetch_tags()
    attachments_dir = os.path.join(output_dir, "attachments")

    failed: list[Note] = []
    for note in client.iter_notes_with_detail(notes):
        if note.detail_error:
            # 详情没拿到就不导出：空正文的笔记比没有笔记更容易误导人
            failed.append(note)
            report.notes_failed += 1
            report.add_failure("note", note.guid, note.display_title, "detail", note.detail_error)
            continue

        report.notes_success += 1
        note.folder = _map_folder(note, tags)
        if download_attachments and note.attachments:
            os.makedirs(attachments_dir, exist_ok=True)
            for idx, att in enumerate(note.attachments):
                # 手写涂鸦的 .txt 矢量数据、缺 assetId 的附件都不下载，但不算失败
                if not att.downloadable or att.name.lower().endswith(".txt"):
                    report.attachments_skipped += 1
                    continue
                report.attachments_total += 1
                filename = _attachment_filename(note, idx, att)
                dest = os.path.join(attachments_dir, filename)
                if _cache_ok(dest, att):
                    att.local_path = dest
                    report.attachments_success += 1
                    logger.debug("附件已存在且版本一致，跳过下载：%s", filename)
                    continue
                if client.download_attachment(att, dest):
                    _write_sidecar(dest, att)
                    report.attachments_success += 1
                    logger.info("已下载附件：%s", filename)
                else:
                    report.attachments_failed += 1
                    report.add_failure(
                        "attachment", att.asset_id or filename, att.name, "download",
                        getattr(client, "last_download_error", "") or "下载失败",
                    )
                    logger.error("附件下载失败：%s（%s）", filename, att.name)
        parse_note(note)

    if failed:
        notes = [n for n in notes if not n.detail_error]
        logger.error(
            "%d 条笔记详情拉取失败，已跳过导出（清单见 %s）。",
            len(failed), os.path.join(output_dir, _FAILED_REPORT),
        )

    if not include_todos:
        todos = []

    if not notes and not todos and not failed:
        logger.warning("没有抓取到任何数据，请检查 Cookie 是否有效。")

    for fmt in formats:
        try:
            exporter = get_exporter(
                fmt, output_dir,
                pdf_font=pdf_font, include_raw=include_raw, manifest=manifest,
            )
            paths = exporter.export(notes, todos)
            report.formats_succeeded[fmt] = len(paths)
            logger.info("已导出 %s：%d 个文件。", fmt, len(paths))
        except Exception as exc:  # noqa: BLE001
            report.formats_failed[fmt] = str(exc)
            report.add_failure("export", fmt, fmt, "export", str(exc))
            logger.error("导出格式 %s 失败：%s", fmt, exc)

    if failed:
        # 失败笔记已经逐条记进 failures，这里只补一份人能直接读的清单
        _write_failed_report(output_dir, failed)

    manifest.save(stats=report.to_dict())
    report.write(output_dir)
    if report.missing:
        logger.warning("备份不完整：%s", "；".join(report.missing))
    else:
        logger.info(
            "备份完整：%d 条笔记、%d 条待办、%d 个附件。",
            report.notes_success, report.todos_total, report.attachments_success,
        )
    return report
