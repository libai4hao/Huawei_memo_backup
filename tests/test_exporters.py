"""导出器测试：命名清洗、路径预算、各格式落盘与重跑语义。"""

import importlib.util
import json
import os
import tempfile
import unittest

from huawei_memo_backup import exporters
from huawei_memo_backup.exporters import (
    MAX_PATH_BUDGET,
    HtmlExporter,
    JsonExporter,
    MarkdownExporter,
    TxtExporter,
    _safe_dirname,
    _unique_path,
    get_exporter,
)
from huawei_memo_backup.models import Attachment, Note, Todo
from huawei_memo_backup.report import Manifest

from .helpers import read_text, write_bytes

HAS_REPORTLAB = importlib.util.find_spec("reportlab") is not None


def _note(title="示例笔记", folder="工作"):
    note = Note(guid="g1", title=title, created=1735689600, modified=1735689600)
    note.folder = folder
    note.content_blocks = [("text", "正文第一段")]
    note.text_content = "正文第一段"
    return note


class TestSafeDirname(unittest.TestCase):
    def test_invalid_chars(self):
        self.assertEqual(_safe_dirname('a/b:c*d?"e'), "a_b_c_d__e")

    def test_empty(self):
        self.assertEqual(_safe_dirname(""), "未分类")
        self.assertEqual(_safe_dirname("..."), "未分类")

    def test_reserved(self):
        self.assertEqual(_safe_dirname("CON"), "_CON")

    def test_truncated(self):
        self.assertEqual(len(_safe_dirname("分" * 100)), 40)


class TestUniquePath(unittest.TestCase):
    def test_increments(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = _unique_path(tmp, "note", "md")
            self.assertTrue(first.endswith("note.md"))
            open(first, "w").close()
            self.assertTrue(_unique_path(tmp, "note", "md").endswith("note_2.md"))

    def test_respects_path_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            deep = os.path.join(tmp, "d" * 80)
            path = _unique_path(deep, "标" * 120, "md")
            self.assertLessEqual(len(os.path.abspath(path)), MAX_PATH_BUDGET)

    def test_absolute_path_out_of_budget_raises_clearly(self):
        # 预算按绝对路径算：目录本身已超预算时必须明确报错，而不是继续截文件名
        base = tempfile.gettempdir()
        too_deep = os.path.join(base, "x" * max(80, 320 - len(base)))
        with self.assertRaises(exporters.ExportPathError):
            exporters._fit_base(too_deep, "标题", "", "md")

    def test_tight_budget_uses_hash_name(self):
        base = tempfile.gettempdir()
        tight = os.path.join(base, "x" * max(10, 243 - len(base)))
        name = exporters._fit_base(tight, "很长的中文标题" * 5, "", "md")
        self.assertLessEqual(len(name), 8)
        full = os.path.join(tight, f"{name}.md")
        self.assertLessEqual(len(os.path.abspath(full)), MAX_PATH_BUDGET)


class TestFormats(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.note = _note()
        self.todo = Todo(guid="t1", body="交报告", due_date=1735689600, reminder_time=1735689600)

    def tearDown(self):
        self._tmp.cleanup()

    def test_txt_content(self):
        paths = TxtExporter(self.tmp).export([self.note], [self.todo])
        body = read_text([p for p in paths if "示例" in p][0])
        self.assertIn("正文第一段", body)
        todo_body = read_text([p for p in paths if "待办" in p][0])
        self.assertIn("[ ] 交报告", todo_body)
        self.assertIn("截止：", todo_body)
        self.assertIn("提醒：", todo_body)

    def test_md_content(self):
        paths = MarkdownExporter(self.tmp).export([self.note], [self.todo])
        body = read_text([p for p in paths if "示例" in p][0])
        self.assertTrue(body.startswith("# 示例笔记"))
        self.assertIn("分类：工作", body)
        self.assertIn("- [ ] 交报告", read_text([p for p in paths if "待办" in p][0]))

    def test_html_escapes_and_todo_meta(self):
        paths = HtmlExporter(self.tmp).export([self.note], [self.todo])
        body = read_text([p for p in paths if p.endswith(".html") and "待办" not in p][0])
        self.assertIn("示例笔记", body)
        self.assertIn("data-modified=", body)
        self.assertNotIn(".toc", body)
        self.assertIn("截止：", read_text([p for p in paths if "待办" in p][0]))

    def test_html_escapes_dangerous_text(self):
        note = _note(title="<script>alert(1)</script>")
        note.content_blocks = [("text", "<b>x</b>")]
        body = read_text(HtmlExporter(self.tmp).export([note], [])[0])
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;", body)

    def test_json_payload(self):
        payload = json.loads(read_text(JsonExporter(self.tmp).export([self.note], [self.todo])[0]))
        self.assertEqual(payload["note_count"], 1)
        self.assertEqual(payload["todo_count"], 1)
        self.assertIn("detail_error", payload["notes"][0])
        self.assertIsNotNone(payload["todos"][0]["due_readable"])
        self.assertNotIn("raw_summary", payload["notes"][0], "默认不导出原始字段")

    def test_json_include_raw(self):
        self.note.raw_summary = {"item": {"x": 1}}
        self.note.raw_detail = {"content": {"html_content": "<note/>"}}
        todo = Todo(guid="t1", body="交报告", raw={"mBody": "交报告"})
        payload = json.loads(
            read_text(JsonExporter(self.tmp, include_raw=True).export([self.note], [todo])[0])
        )
        self.assertEqual(payload["notes"][0]["raw_summary"], {"item": {"x": 1}})
        self.assertIn("raw_detail", payload["notes"][0])
        self.assertEqual(payload["todos"][0]["raw"], {"mBody": "交报告"})

    def test_rerun_creates_new_snapshot(self):
        for exporter_cls in (MarkdownExporter, HtmlExporter, JsonExporter):
            first = exporter_cls(self.tmp).export([_note()], [])[0]
            second = exporter_cls(self.tmp).export([_note()], [])[0]
            self.assertNotEqual(first, second, msg=exporter_cls.name)

    @unittest.skipUnless(HAS_REPORTLAB, "需要 reportlab")
    def test_pdf_export(self):
        note = _note()
        note.content_blocks = [("text", "中文长行" * 40)]
        try:
            path = exporters.PdfExporter(self.tmp).export([note], [self.todo])[0]
        except RuntimeError as exc:  # reportlab 存在但版本与当前 Python 不兼容
            self.skipTest(f"reportlab 不可用：{exc}")
        self.assertTrue(os.path.exists(path))
        self.assertGreater(os.path.getsize(path), 1000)

    def test_get_exporter(self):
        self.assertIsInstance(get_exporter("md", self.tmp), MarkdownExporter)
        self.assertIsInstance(get_exporter(" PDF ", self.tmp), exporters.PdfExporter)
        with self.assertRaises(ValueError):
            get_exporter("docx", self.tmp)

    def test_image_reference_is_relative(self):
        img = write_bytes(os.path.join(self.tmp, "attachments", "p1.jpg"), b"x")
        note = _note()
        note.content_blocks = [("image", Attachment(name="p1.jpg", local_path=img))]
        path = MarkdownExporter(self.tmp).export([note], [])[0]
        ref = read_text(path).split("](")[1].split(")")[0]
        self.assertEqual(ref, "../../attachments/p1.jpg")
        self.assertTrue(os.path.exists(os.path.normpath(os.path.join(os.path.dirname(path), ref))))


class TestManifestReuse(unittest.TestCase):
    def test_same_note_reuses_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Manifest(tmp)
            exporter = MarkdownExporter(tmp, manifest=manifest)
            first = exporter.export([_note()], [])[0]
            second = exporter.export([_note()], [])[0]
            self.assertEqual(first, second)
            self.assertEqual(len(os.listdir(os.path.join(tmp, "md", "工作"))), 1)

    def test_renamed_note_gets_new_path_old_file_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Manifest(tmp)
            exporter = MarkdownExporter(tmp, manifest=manifest)
            first = exporter.export([_note(title="旧标题")], [])[0]
            second = exporter.export([_note(title="新标题")], [])[0]
            self.assertNotEqual(first, second)
            self.assertTrue(os.path.exists(first), "改名不应删除旧文件")
            self.assertTrue(os.path.exists(second))

    def test_foreign_file_still_gets_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            note_dir = os.path.join(tmp, "md", "工作")
            write_bytes(os.path.join(note_dir, "示例笔记.md"), b"user content")
            path = MarkdownExporter(tmp).export([_note()], [])[0]
            self.assertTrue(path.endswith("示例笔记_2.md"))
            self.assertEqual(
                read_text(os.path.join(note_dir, "示例笔记.md")), "user content"
            )


if __name__ == "__main__":
    unittest.main()
