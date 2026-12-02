"""多格式导出器。

支持把备忘录（含图文顺序）与待办导出为：json / txt / md / html / pdf。
每种格式对应一个 Exporter 类，通过 ``get_exporter`` 按名称获取。
"""

from __future__ import annotations

import hashlib
import html
import itertools
import json
import logging
import os
import re
from datetime import datetime
from typing import Optional

from .models import Attachment, Note, Todo, guard_reserved_name
from .report import Manifest

logger = logging.getLogger(__name__)

SUPPORTED_FORMATS = ("json", "txt", "md", "html", "pdf")

_INVALID_DIR_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]')
_TODO_FILENAME = "待办清单"

# Windows 默认 260 字符路径上限（LongPathsEnabled=0 时生效），留一点余量
MAX_PATH_BUDGET = 250
# 预算被压到这么短时改用纯哈希名，避免产生无意义的一两个字符
MIN_READABLE = 8

_warned_truncate = False


class ExportPathError(RuntimeError):
    """输出目录本身太长，任何文件名都放不进路径预算。"""


def _fmt_time(dt: Optional[datetime]) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "未知时间"


def _epoch(dt: Optional[datetime]) -> int:
    """datetime -> 整数秒时间戳（无则 0）。"""
    return int(dt.timestamp()) if dt else 0


def _todo_extras(todo: Todo) -> list[str]:
    """待办的补充时间信息（截止 / 提醒），都没有则返回空列表。"""
    extras: list[str] = []
    if todo.due_dt:
        extras.append(f"截止：{_fmt_time(todo.due_dt)}")
    if todo.reminder_dt:
        extras.append(f"提醒：{_fmt_time(todo.reminder_dt)}")
    return extras


def _set_file_times(path: str, created_dt: Optional[datetime], modified_dt: Optional[datetime]) -> None:
    """把文件的创建/修改时间设为笔记的时间，方便在文件管理器里排序。"""
    modified_ts = modified_dt.timestamp() if modified_dt else None
    created_ts = created_dt.timestamp() if created_dt else None
    if os.name == "nt":
        _win_set_times(path, created_ts, modified_ts)
    elif modified_ts:
        try:
            os.utime(path, (modified_ts, modified_ts))
        except OSError:
            pass


def _win_set_times(path: str, created_ts: Optional[float], modified_ts: Optional[float]) -> None:
    """Windows 下用 SetFileTime 同时设置创建时间与最后修改时间。"""
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:  # noqa: BLE001
        return

    def to_ft(ts: Optional[float]):
        if not ts:
            return None
        val = int(ts * 10_000_000) + 116_444_736_000_000_000
        return wintypes.FILETIME(val & 0xFFFFFFFF, (val >> 32) & 0xFFFFFFFF)

    FILE_WRITE_ATTRIBUTES = 0x100
    OPEN_EXISTING = 3
    invalid = ctypes.c_void_p(-1).value
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    handle = kernel32.CreateFileW(
        str(path), FILE_WRITE_ATTRIBUTES, 0, None, OPEN_EXISTING, 0, None
    )
    if not handle or handle == invalid:
        return
    try:
        ct = to_ft(created_ts)
        mt = to_ft(modified_ts)
        kernel32.SetFileTime(
            handle,
            ctypes.byref(ct) if ct else None,
            None,
            ctypes.byref(mt) if mt else None,
        )
    finally:
        kernel32.CloseHandle(handle)


def _safe_dirname(name: str) -> str:
    """把分类名清洗成安全的文件夹名，空则归入「未分类」。"""
    cleaned = _INVALID_DIR_CHARS.sub("_", name or "").strip().strip(".")
    cleaned = re.sub(r"\s+", " ", cleaned)
    # 分类名来自华为标签，长度不受控，截断避免整体路径超限
    cleaned = cleaned[:40].rstrip()
    return guard_reserved_name(cleaned or "未分类")


def _fit_base(directory: str, base: str, suffix: str, ext: str) -> str:
    """按总路径预算裁剪文件名主干。

    预算按**绝对路径**计算：CLI 默认用相对目录 ``output``，只看相对字符串会漏掉
    当前工作目录的长度，写盘时才会撞上 260 上限。目录本身已超预算时抛出
    :class:`ExportPathError`，不再静默返回一个照样超长的名字。
    """
    global _warned_truncate
    full_dir = os.path.abspath(directory)
    allowed = MAX_PATH_BUDGET - (len(full_dir) + 1 + len(suffix) + len(ext) + 1)
    if allowed < 1:
        raise ExportPathError(
            f"输出目录过长，无法在 {MAX_PATH_BUDGET} 字符预算内生成文件名："
            f"{full_dir}（{len(full_dir)} 字符）。请改用更短的输出目录。"
        )
    if len(base) <= allowed:
        return base
    if allowed < MIN_READABLE:
        # 只剩几个字符：与其截出「会…」这类无意义前缀，不如用定长哈希
        return hashlib.sha1(base.encode("utf-8"), usedforsecurity=False).hexdigest()[:allowed]
    if not _warned_truncate:
        _warned_truncate = True
        logger.warning("输出路径接近 Windows 上限，部分文件名已截断（目录 %d 字符）。", len(full_dir))
    return base[:allowed].rstrip() or base[:allowed]


def _unique_path(directory: str, base: str, ext: str) -> str:
    """在目录下取一个未被占用的路径（重跑时自动加 _2、_3，不覆盖旧快照）。"""
    os.makedirs(directory, exist_ok=True)
    i = 1
    while True:
        suffix = "" if i == 1 else f"_{i}"
        name = _fit_base(directory, base, suffix, ext)
        candidate = os.path.join(directory, f"{name}{suffix}.{ext}")
        if not os.path.exists(candidate):
            return candidate
        i += 1


class BaseExporter:
    """导出器基类。``output_dir`` 为根输出目录，各导出器在其下建立自己的子目录。

    ``manifest`` 有值时，同一 ``key``（格式 + 笔记 guid）会复用上次的路径并覆盖写入，
    不再产生 ``_2`` / ``_3`` 的副本。
    """

    name = ""

    def __init__(self, output_dir: str, manifest: Optional[Manifest] = None) -> None:
        self.root = output_dir
        self.manifest = manifest
        os.makedirs(output_dir, exist_ok=True)

    def export(self, notes: list[Note], todos: list[Todo]) -> list[str]:
        raise NotImplementedError

    def _subdir(self, name: str) -> str:
        path = os.path.join(self.root, name)
        os.makedirs(path, exist_ok=True)
        return path

    def _path(self, key: str, directory: str, base: str, ext: str) -> str:
        """取本条数据的输出路径：上次写过就原地覆盖，否则分配一个新名字。"""
        os.makedirs(directory, exist_ok=True)
        candidate = os.path.join(directory, f"{_fit_base(directory, base, '', ext)}.{ext}")
        previous = self.manifest.get(key) if self.manifest else None
        if previous and self.manifest is not None:
            if self.manifest.absolute(previous) == os.path.normcase(os.path.abspath(candidate)):
                path = candidate
            else:
                # 标题/分类改过名：写到新路径，旧文件保持原样（不删用户数据）
                path = _unique_path(directory, base, ext)
        else:
            path = _unique_path(directory, base, ext)
        if self.manifest is not None:
            self.manifest.set(key, os.path.relpath(path, self.root))
        return path

    @staticmethod
    def _note_key(fmt: str, note: Note) -> str:
        """清单键：优先 guid，没有 guid 时用标题+创建时间哈希（保证稳定）。"""
        if note.guid:
            return f"{fmt}:{note.guid}"
        digest = hashlib.sha1(
            f"{note.display_title}|{note.created}".encode("utf-8"),
            usedforsecurity=False,
        ).hexdigest()[:12]
        return f"{fmt}:noid-{digest}"

    @staticmethod
    def _rel(target_path: str, from_dir: str) -> str:
        """计算 target_path 相对 from_dir 的路径（附件统一在 <root>/attachments）。"""
        return os.path.relpath(target_path, from_dir).replace("\\", "/")


class JsonExporter(BaseExporter):
    """导出为单个 JSON 文件（含笔记、待办；``include_raw`` 打开时带原始字段）。"""

    name = "json"

    def __init__(
        self,
        output_dir: str,
        include_raw: bool = False,
        manifest: Optional[Manifest] = None,
    ) -> None:
        super().__init__(output_dir, manifest)
        self.include_raw = include_raw

    def export(self, notes: list[Note], todos: list[Todo]) -> list[str]:
        path = self._path("json:__bundle__", self._subdir("json"), "notes", "json")
        payload = {
            "exported_at": datetime.now().isoformat(),
            "note_count": len(notes),
            "todo_count": len(todos),
            "include_raw": self.include_raw,
            "notes": [n.to_dict(include_raw=self.include_raw) for n in notes],
            "todos": [t.to_dict(include_raw=self.include_raw) for t in todos],
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        return [path]


class TxtExporter(BaseExporter):
    """每条笔记一个 .txt，待办汇总为一个 .txt。"""

    name = "txt"

    def export(self, notes: list[Note], todos: list[Todo]) -> list[str]:
        base = self._subdir("txt")
        paths: list[str] = []
        for note in notes:
            note_dir = os.path.join(base, _safe_dirname(note.folder))
            path = self._path(self._note_key("txt", note), note_dir, note.safe_filename(), "txt")
            lines = [
                note.display_title,
                "=" * 40,
                f"创建时间：{_fmt_time(note.created_dt)}",
                f"修改时间：{_fmt_time(note.modified_dt)}",
            ]
            if note.folder:
                lines.append(f"分类：{note.folder}")
            lines.append("")
            for kind, value in note.content_blocks or [("text", note.text_content)]:
                if kind == "image" and isinstance(value, Attachment):
                    lines.append(f"[图片: {value.name}]")
                else:
                    lines.append(str(value))
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines).rstrip() + "\n")
            _set_file_times(path, note.created_dt, note.modified_dt)
            paths.append(path)

        if todos:
            paths.append(self._export_todos(todos, base))
        return paths

    def _export_todos(self, todos: list[Todo], base: str) -> str:
        path = self._path("txt:__todos__", base, _TODO_FILENAME, "txt")
        lines = ["待办清单", "=" * 40, ""]
        for t in todos:
            mark = "[x]" if t.completed else "[ ]"
            extras = _todo_extras(t)
            extra = f"  ({'; '.join(extras)})" if extras else ""
            lines.append(f"{mark} {t.body}{extra}")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        return path


class MarkdownExporter(BaseExporter):
    """每条笔记一个 .md，待办汇总为一个 .md。"""

    name = "md"

    def export(self, notes: list[Note], todos: list[Todo]) -> list[str]:
        base = self._subdir("md")
        paths: list[str] = []
        for note in notes:
            note_dir = os.path.join(base, _safe_dirname(note.folder))
            path = self._path(self._note_key("md", note), note_dir, note.safe_filename(), "md")
            parts = [f"# {note.display_title}", ""]
            meta = f"> 创建：{_fmt_time(note.created_dt)}　|　修改：{_fmt_time(note.modified_dt)}"
            if note.folder:
                meta += f"　|　分类：{note.folder}"
            parts.append(meta)
            parts.append("")
            for kind, value in note.content_blocks or [("text", note.text_content)]:
                if kind == "image" and isinstance(value, Attachment):
                    if value.local_path:
                        parts.append(f"![{value.name}]({self._rel(value.local_path, note_dir)})")
                    else:
                        parts.append(f"*(图片: {value.name})*")
                else:
                    parts.append(str(value))
                parts.append("")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(parts).rstrip() + "\n")
            _set_file_times(path, note.created_dt, note.modified_dt)
            paths.append(path)

        if todos:
            paths.append(self._export_todos(todos, base))
        return paths

    def _export_todos(self, todos: list[Todo], base: str) -> str:
        path = self._path("md:__todos__", base, _TODO_FILENAME, "md")
        parts = ["# 待办清单", ""]
        for t in todos:
            mark = "x" if t.completed else " "
            extras = _todo_extras(t)
            extra = f"（{'；'.join(extras)}）" if extras else ""
            parts.append(f"- [{mark}] {t.body}{extra}")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(parts) + "\n")
        return path


class HtmlExporter(BaseExporter):
    """导出为单个 HTML（笔记 + 待办，带排序控件、样式、内联图片）。"""

    name = "html"

    _CSS = """
    body { font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
           max-width: 860px; margin: 0 auto; padding: 24px; color: #222;
           background: #fafafa; line-height: 1.7; }
    h1 { text-align: center; }
    .note { background: #fff; border: 1px solid #e5e5e5; border-radius: 10px;
            padding: 18px 22px; margin: 18px 0; box-shadow: 0 1px 3px rgba(0,0,0,.05); }
    .note h2 { margin: 0 0 6px; font-size: 1.15rem; }
    .meta { color: #888; font-size: .82rem; margin-bottom: 10px; }
    .content { white-space: pre-wrap; word-break: break-word; }
    .content img { max-width: 100%; border-radius: 6px; margin: 8px 0; display: block; }
    .todo { list-style: none; padding-left: 0; }
    .todo li { padding: 3px 0; }
    .done { color: #999; text-decoration: line-through; }
    .controls { text-align: center; margin: 12px 0 4px; }
    .controls button { font: inherit; cursor: pointer; margin: 0 4px; padding: 6px 14px;
        border: 1px solid #ccc; border-radius: 20px; background: #fff; color: #333; }
    .controls button:hover { border-color: #2a6; color: #2a6; }
    """

    _NOTE_SORT_JS = """
<script>
(function(){
  var list=document.getElementById('noteList');
  if(!list) return;
  function sortBy(key,dir){
    var cards=Array.prototype.slice.call(list.children);
    cards.sort(function(a,b){
      var x=+a.dataset[key]||0, y=+b.dataset[key]||0;
      return dir==='asc'? x-y : y-x;
    });
    cards.forEach(function(c){list.appendChild(c);});
  }
  function bind(id,key,label){
    var btn=document.getElementById(id);
    var dir='desc';
    btn.addEventListener('click',function(){
      dir = dir==='desc' ? 'asc' : 'desc';
      btn.textContent = label + (dir==='desc' ? ' ↓' : ' ↑');
      sortBy(key,dir);
    });
  }
  bind('sortCreated','created','按创建时间');
  bind('sortModified','modified','按修改时间');
  sortBy('modified','desc');
})();
</script>
"""

    _TODO_SORT_JS = """
<script>
(function(){
  var list=document.getElementById('todoList');
  if(!list) return;
  var btn=document.getElementById('sortTodo');
  var asc=true;
  btn.addEventListener('click',function(){
    asc=!asc;
    btn.textContent='原始顺序 ' + (asc ? '↓' : '↑');
    var items=Array.prototype.slice.call(list.children);
    items.sort(function(a,b){
      var x=+a.dataset.index, y=+b.dataset.index;
      return asc ? x-y : y-x;
    });
    items.forEach(function(i){list.appendChild(i);});
  });
})();
</script>
"""

    def export(self, notes: list[Note], todos: list[Todo]) -> list[str]:
        out_dir = self._subdir("html")
        paths: list[str] = []

        blocks = [self._render_note(note, f"note-{i}", out_dir) for i, note in enumerate(notes)]
        controls = (
            '<div class="controls">'
            '<button id="sortCreated">按创建时间 ↓</button>'
            '<button id="sortModified">按修改时间 ↓</button>'
            "</div>"
        )
        notes_body = (
            f'<p style="text-align:center;color:#888;">笔记 {len(notes)} 条　'
            f"导出于 {datetime.now():%Y-%m-%d %H:%M}</p>"
            f"{controls}"
            f'<div id="noteList">{"".join(blocks)}</div>'
            f"{self._NOTE_SORT_JS}"
        )
        notes_path = self._path("html:__notes__", out_dir, "notes", "html")
        with open(notes_path, "w", encoding="utf-8") as fh:
            fh.write(self._document("华为备忘录", notes_body))
        paths.append(notes_path)

        if todos:
            todo_body = (
                f'<p style="text-align:center;color:#888;">待办 {len(todos)} 条</p>'
                f"{self._render_todos(todos)}"
                f"{self._TODO_SORT_JS}"
            )
            todo_path = self._path("html:__todos__", out_dir, _TODO_FILENAME, "html")
            with open(todo_path, "w", encoding="utf-8") as fh:
                fh.write(self._document("待办清单", todo_body))
            paths.append(todo_path)

        return paths

    def _document(self, title: str, body: str) -> str:
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>{self._CSS}</style>
</head>
<body>
<h1>{html.escape(title)}</h1>
{body}
</body>
</html>
"""

    def _render_note(self, note: Note, anchor: str, out_dir: str) -> str:
        meta = f"创建：{_fmt_time(note.created_dt)}　|　修改：{_fmt_time(note.modified_dt)}"
        if note.folder:
            meta += f"　|　分类：{html.escape(note.folder)}"
        content_parts: list[str] = []
        for kind, value in note.content_blocks or [("text", note.text_content)]:
            if kind == "image" and isinstance(value, Attachment):
                if value.local_path:
                    content_parts.append(
                        f'<img src="{html.escape(self._rel(value.local_path, out_dir))}" alt="{html.escape(value.name)}">'
                    )
                else:
                    content_parts.append(f"<div>📎 {html.escape(value.name)}</div>")
            else:
                content_parts.append(html.escape(str(value)))
        return (
            f'<div class="note" id="{anchor}" '
            f'data-created="{_epoch(note.created_dt)}" data-modified="{_epoch(note.modified_dt)}">'
            f"<h2>{html.escape(note.display_title)}</h2>"
            f'<div class="meta">{meta}</div>'
            f'<div class="content">{"".join(content_parts)}</div>'
            f"</div>"
        )

    def _render_todos(self, todos: list[Todo]) -> str:
        controls = (
            '<div class="controls"><button id="sortTodo">原始顺序 ↓</button></div>'
        )
        items = []
        for i, t in enumerate(todos):
            cls = "done" if t.completed else ""
            box = "☑" if t.completed else "☐"
            extras = _todo_extras(t)
            extra = f'<span class="meta">（{"；".join(extras)}）</span>' if extras else ""
            items.append(f'<li class="{cls}" data-index="{i}">{box} {html.escape(t.body)} {extra}</li>')
        return (
            f"{controls}"
            '<div class="note"><h2>待办清单</h2>'
            f'<ul class="todo" id="todoList">{"".join(items)}</ul></div>'
        )


class PdfExporter(BaseExporter):
    """导出为单个 PDF（图文混排，支持中文，内联图片）。"""

    name = "pdf"

    def __init__(
        self,
        output_dir: str,
        font: str = "",
        manifest: Optional[Manifest] = None,
    ) -> None:
        super().__init__(output_dir, manifest)
        self.font = font

    def export(self, notes: list[Note], todos: list[Todo]) -> list[str]:
        try:
            from reportlab.lib import utils
            from reportlab.lib.pagesizes import A4
            from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
            from reportlab.lib.units import mm
            from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer
        except ImportError as exc:
            raise RuntimeError("导出 PDF 需要安装 reportlab：pip install reportlab") from exc

        font_name = self._register_font()
        out_dir = self._subdir("pdf")
        base = getSampleStyleSheet()
        # 文档大标题（不进书签）
        head_style = ParagraphStyle("DocHead", parent=base["Heading1"], fontName=font_name, fontSize=18, spaceAfter=10, alignment=1)
        # 每条笔记标题（用它做 PDF 书签/大纲）
        title_style = ParagraphStyle("NoteTitle", parent=base["Heading2"], fontName=font_name, fontSize=14, spaceAfter=4)
        meta_style = ParagraphStyle("M", parent=base["Normal"], fontName=font_name, fontSize=8, textColor="#888888", spaceAfter=6)
        body_style = ParagraphStyle("B", parent=base["Normal"], fontName=font_name, fontSize=10.5, leading=16)

        class _BookmarkDoc(SimpleDocTemplate):
            """在渲染每条笔记标题后，向 PDF 大纲（书签）添加一条目。"""

            _bm_seq = 0

            def afterFlowable(self, flowable):  # noqa: N802
                if isinstance(flowable, Paragraph) and flowable.style.name == "NoteTitle":
                    text = flowable.getPlainText()
                    self._bm_seq += 1
                    key = f"note{self._bm_seq}"
                    self.canv.bookmarkPage(key)
                    self.canv.addOutlineEntry(text, key, level=0, closed=False)

        def new_doc(path: str, doc_title: str, cls=SimpleDocTemplate):
            return cls(
                path, pagesize=A4,
                leftMargin=18 * mm, rightMargin=18 * mm,
                topMargin=18 * mm, bottomMargin=18 * mm,
                title=doc_title,
            )

        paths: list[str] = []

        notes_path = self._path("pdf:__notes__", out_dir, "notes", "pdf")
        notes_doc = new_doc(notes_path, "华为备忘录", cls=_BookmarkDoc)
        max_w = notes_doc.width
        story = [Paragraph(self._mixed("华为备忘录"), head_style), Spacer(1, 8)]
        # 按修改时间倒序
        notes_sorted = sorted(
            notes, key=lambda n: (n.modified_dt.timestamp() if n.modified_dt else 0.0), reverse=True
        )
        for note in notes_sorted:
            story.append(Paragraph(self._mixed(note.display_title), title_style))
            meta = f"创建：{_fmt_time(note.created_dt)} | 修改：{_fmt_time(note.modified_dt)}"
            if note.folder:
                meta += f" | 分类：{note.folder}"
            story.append(Paragraph(self._mixed(meta), meta_style))
            for kind, value in note.content_blocks or [("text", note.text_content)]:
                if kind == "image" and isinstance(value, Attachment) and value.local_path and os.path.exists(value.local_path):
                    try:
                        img = self._fit_image(Image, utils, value.local_path, max_w)
                        if img:
                            story.append(img)
                            story.append(Spacer(1, 4))
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("PDF 插入图片失败 %s：%s", value.local_path, exc)
                elif kind == "image" and isinstance(value, Attachment):
                    story.append(Paragraph(self._mixed(f"[图片: {value.name}]"), meta_style))
                else:
                    body = self._mixed(str(value)).replace("\n", "<br/>")
                    if body.strip():
                        story.append(Paragraph(body, body_style))
            story.append(Spacer(1, 14))
        notes_doc.build(story)
        paths.append(notes_path)

        if todos:
            todo_path = self._path("pdf:__todos__", out_dir, _TODO_FILENAME, "pdf")
            todo_doc = new_doc(todo_path, "待办清单")
            todo_story = [Paragraph(self._mixed("待办清单"), head_style), Spacer(1, 8)]
            for t in todos:
                mark = "[x]" if t.completed else "[  ]"
                extras = _todo_extras(t)
                extra = f"　（{'；'.join(extras)}）" if extras else ""
                todo_story.append(Paragraph(self._mixed(f"{mark} {t.body}{extra}"), body_style))
            todo_doc.build(todo_story)
            paths.append(todo_path)

        return paths

    @staticmethod
    def _fit_image(Image, utils, path: str, max_w: float):
        reader = utils.ImageReader(path)
        iw, ih = reader.getSize()
        if iw <= 0 or ih <= 0:
            return None
        w = min(max_w, iw)
        h = w * ih / iw
        # 限制单图最大高度，避免超出一页
        if h > 500:
            h = 500
            w = h * iw / ih
        return Image(path, width=w, height=h)

    @staticmethod
    def _esc(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    @staticmethod
    def _mixed(text: str) -> str:
        """英文/数字用 Times-Roman（更好看、不挤），中文用已注册的中文字体。

        先做 XML 转义，再把连续的非 CJK 片段包进 <font name="Times-Roman">。
        """
        esc = PdfExporter._esc(text)
        parts: list[str] = []
        for is_latin, group in itertools.groupby(esc, key=lambda c: ord(c) < 0x2E80):
            seg = "".join(group)
            if is_latin and seg.strip():
                parts.append(f'<font name="Times-Roman">{seg}</font>')
            else:
                parts.append(seg)
        return "".join(parts)

    def _register_font(self) -> str:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont

        if self.font and os.path.exists(self.font):
            try:
                pdfmetrics.registerFont(TTFont("UserFont", self.font))
                return "UserFont"
            except Exception as exc:  # noqa: BLE001
                logger.warning("注册指定字体失败：%s，改用内置中文字体。", exc)

        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        for cid in ("STSong-Light", "STSongStd-Light"):
            try:
                pdfmetrics.registerFont(UnicodeCIDFont(cid))
            except Exception as exc:  # noqa: BLE001
                logger.debug("注册内置中文字体 %s 失败：%s", cid, exc)
            else:
                return cid
        logger.warning("未能注册中文字体，PDF 中文可能无法显示。")
        return "Helvetica"


def get_exporter(
    fmt: str,
    output_dir: str,
    pdf_font: str = "",
    include_raw: bool = False,
    manifest: Optional[Manifest] = None,
) -> BaseExporter:
    fmt = fmt.lower().strip()
    if fmt == "json":
        return JsonExporter(output_dir, include_raw=include_raw, manifest=manifest)
    if fmt == "txt":
        return TxtExporter(output_dir, manifest=manifest)
    if fmt == "md":
        return MarkdownExporter(output_dir, manifest=manifest)
    if fmt == "html":
        return HtmlExporter(output_dir, manifest=manifest)
    if fmt == "pdf":
        return PdfExporter(output_dir, font=pdf_font, manifest=manifest)
    raise ValueError(f"不支持的导出格式：{fmt}（支持：{', '.join(SUPPORTED_FORMATS)}）")


