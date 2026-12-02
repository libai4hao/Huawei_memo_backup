"""备份编排测试：失败入账、报告产物、附件缓存与重跑复用。"""

import json
import os
import tempfile
import unittest
from unittest import mock

from huawei_memo_backup import backup
from huawei_memo_backup.models import Attachment, Note
from huawei_memo_backup.report import FAILED_FILE, MANIFEST_FILE, REPORT_FILE

from .helpers import read_text, write_bytes


def _att(name="x.jpg", length=4, guid="aaaa1111", version="v1", hash_=""):
    return Attachment(
        name=name, asset_id="asset-1", version_id=version, kind="newnote",
        note_guid=guid, resource_length=length, hash=hash_,
    )


class FakeClient:
    notes = []
    todos = []
    fail_guids = ()
    missing_guids = ()
    download_ok = True
    pagination_complete = True
    pages_fetched = 1

    def __init__(self, cookie, request_interval=0.5):
        self.cookie = cookie
        self.request_interval = request_interval
        self.notes_without_guid = list(type(self).missing_guids)
        self.pagination_complete = type(self).pagination_complete
        self.pages_fetched = type(self).pages_fetched
        self.MAX_PAGES = 200
        self.last_download_error = ""
        self.todos_missing = False
        self.downloads = 0

    def list_all(self):
        return list(self.notes), list(self.todos)

    def fetch_tags(self):
        return {"tag1": {"name": "工作", "color": "#fff"}}

    def iter_notes_with_detail(self, notes):
        for note in notes:
            if note.guid in self.fail_guids:
                note.detail_error = "HTTP 500"
            yield note

    def download_attachment(self, att, dest):
        type(self).downloads += 1
        if not self.download_ok:
            self.last_download_error = "HTTP 500"
            return False
        write_bytes(dest, b"1234")
        att.local_path = dest
        return True


def _note(guid="ok1", title="好笔记", tag_id="tag1"):
    note = Note(guid=guid, title=title, tag_id=tag_id)
    note.html_content = f'<note><element type="Text"><hw_font>{title}</hw_font></element></note>'
    return note


class TestCacheCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.path = os.path.join(self.tmp, "a.jpg")

    def tearDown(self):
        self._tmp.cleanup()

    def _sidecar(self, **meta):
        with open(self.path + backup._META_SUFFIX, "w", encoding="utf-8") as fh:
            json.dump(meta, fh)

    def test_matching_version_and_size(self):
        write_bytes(self.path, b"1234")
        self._sidecar(asset_id="asset-1", version_id="v1", resource_length=4, hash="")
        self.assertTrue(backup._cache_ok(self.path, _att(length=4)))

    def test_size_matches_but_version_changed(self):
        write_bytes(self.path, b"1234")
        self._sidecar(asset_id="asset-1", version_id="v1", resource_length=4, hash="")
        self.assertFalse(backup._cache_ok(self.path, _att(length=4, version="v2")))

    def test_hash_mismatch(self):
        write_bytes(self.path, b"1234")
        self._sidecar(asset_id="asset-1", version_id="v1", resource_length=4, hash="old")
        self.assertFalse(backup._cache_ok(self.path, _att(length=4, hash_="new")))

    def test_missing_sidecar(self):
        write_bytes(self.path, b"1234")
        self.assertFalse(backup._cache_ok(self.path, _att(length=4)))

    def test_size_mismatch(self):
        write_bytes(self.path, b"12")
        self._sidecar(asset_id="asset-1", version_id="v1", resource_length=2, hash="")
        self.assertFalse(backup._cache_ok(self.path, _att(length=4)))


class TestAttachmentFilename(unittest.TestCase):
    def test_guid_prefix_avoids_collision(self):
        a = Note(guid="aaaa1111bbbb", title="会议纪要")
        b = Note(guid="cccc2222dddd", title="会议纪要")
        self.assertNotEqual(
            backup._attachment_filename(a, 0, _att()),
            backup._attachment_filename(b, 0, _att()),
        )
        self.assertIn("aaaa1111", backup._attachment_filename(a, 0, _att()))

    def test_missing_guid_fallback(self):
        self.assertIn("noguid", backup._attachment_filename(Note(guid="", title="t"), 0, _att()))

    def test_extension_fallback(self):
        name = backup._attachment_filename(Note(guid="g", title="t"), 0, _att(name="noext"))
        self.assertTrue(name.endswith(".jpg"))


class TestRunBackup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self._orig = backup.HuaweiCloudClient
        FakeClient.downloads = 0

    def tearDown(self):
        backup.HuaweiCloudClient = self._orig
        self._tmp.cleanup()

    def install(self, notes, fail=(), todos=(), **attrs):
        cls = type(
            "Fake", (FakeClient,),
            {"notes": notes, "todos": list(todos), "fail_guids": fail, **attrs},
        )
        backup.HuaweiCloudClient = cls
        return cls

    def test_failed_note_skipped_and_reported(self):
        self.install([_note(), _note(guid="bad1", title="坏笔记")], fail=("bad1",))

        report = backup.run_backup("cookie", self.tmp, ["md", "json"], download_attachments=False)

        exported = os.listdir(os.path.join(self.tmp, "md", "工作"))
        self.assertTrue(any("好笔记" in name for name in exported))
        self.assertFalse(any("坏笔记" in name for name in exported))

        body = read_text(os.path.join(self.tmp, "failed-notes.txt"))
        self.assertIn("bad1", body)
        self.assertIn("HTTP 500", body)

        payload = read_text(os.path.join(self.tmp, "json", "notes.json"))
        self.assertIn("好笔记", payload)
        self.assertNotIn("坏笔记", payload)

        self.assertEqual(report.notes_failed, 1)
        self.assertEqual(report.notes_success, 1)
        self.assertEqual(report.exit_code, 3)
        self.assertTrue(report.missing)

    def test_report_artifacts_written(self):
        self.install([_note()])
        report = backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        for name in (REPORT_FILE, FAILED_FILE, MANIFEST_FILE):
            self.assertTrue(os.path.exists(os.path.join(self.tmp, name)), msg=name)
        payload = json.loads(read_text(os.path.join(self.tmp, REPORT_FILE)))
        self.assertTrue(payload["complete"])
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(report.exit_code, 0)

    def test_no_failures_means_no_report(self):
        self.install([_note()])
        report = backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "failed-notes.txt")))
        self.assertEqual(report.failures, [])

    def test_stale_report_removed(self):
        stale = os.path.join(self.tmp, "failed-notes.txt")
        open(stale, "w").close()
        self.install([_note()])
        backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        self.assertFalse(os.path.exists(stale))

    def test_attachments_downloaded_and_named(self):
        note = _note(guid="aaaa1111")
        note.attachments = [_att()]
        self.install([note])

        report = backup.run_backup("cookie", self.tmp, ["md"])

        files = [f for f in os.listdir(os.path.join(self.tmp, "attachments")) if f.endswith(".jpg")]
        self.assertEqual(len(files), 1)
        self.assertIn("aaaa1111", files[0])
        self.assertEqual(report.attachments_success, 1)
        self.assertEqual(report.attachments_total, 1)
        sidecar = os.path.join(self.tmp, "attachments", files[0] + backup._META_SUFFIX)
        self.assertTrue(os.path.exists(sidecar), "应写入附件版本侧车")
        self.assertEqual(report.exit_code, 0)

    def test_existing_attachment_not_redownloaded(self):
        note = _note()
        note.attachments = [_att(length=4)]
        cls = self.install([note])
        backup.run_backup("cookie", self.tmp, ["md"])
        before = cls.downloads

        backup.run_backup("cookie", self.tmp, ["md"])
        self.assertEqual(cls.downloads, before, "版本未变时不应再次下载")

    def test_attachment_failure_is_reported(self):
        note = _note()
        note.attachments = [_att()]
        self.install([note], download_ok=False)

        report = backup.run_backup("cookie", self.tmp, ["md"])

        self.assertEqual(report.attachments_failed, 1)
        self.assertEqual(report.exit_code, 3)
        payload = json.loads(read_text(os.path.join(self.tmp, FAILED_FILE)))
        kinds = [item["kind"] for item in payload["items"]]
        self.assertIn("attachment", kinds)

    def test_export_failure_is_reported(self):
        self.install([_note()])

        def boom(*args, **kwargs):
            raise RuntimeError("PDF 字体注册失败")

        with mock.patch.object(backup, "get_exporter", side_effect=boom):
            report = backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)

        self.assertIn("md", report.formats_failed)
        self.assertEqual(report.exit_code, 3)

    def test_pagination_incomplete_is_reported(self):
        self.install([_note()], pagination_complete=False, pages_fetched=200)
        report = backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        self.assertFalse(report.pagination_complete)
        self.assertEqual(report.exit_code, 3)

    def test_note_without_guid_counted(self):
        self.install([_note()], missing_guids=["没有 guid 的笔记"])
        report = backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        self.assertEqual(report.notes_without_guid, 1)
        self.assertEqual(report.notes_total, 2)
        self.assertEqual(report.exit_code, 3)

    def test_skipped_attachments_counted(self):
        note = _note()
        note.attachments = [_att(), _att(name="handwriting.txt"), Attachment(name="no-asset.jpg")]
        self.install([note])
        report = backup.run_backup("cookie", self.tmp, ["md"])
        self.assertEqual(report.attachments_total, 1)
        self.assertEqual(report.attachments_skipped, 2)

    def test_no_todos(self):
        self.install([_note()])
        backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False, include_todos=False)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "md", "待办清单.md")))

    def test_parse_fills_content(self):
        self.install([_note(guid="ok1", title="正文")])
        backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        body = read_text(os.path.join(self.tmp, "md", "工作", "正文.md"))
        self.assertIn("正文", body)

    def test_rerun_reuses_manifest_path(self):
        self.install([_note()])
        backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        files = sorted(os.listdir(os.path.join(self.tmp, "md", "工作")))
        self.assertEqual(files, ["好笔记.md"], f"重跑不应产生副本：{files}")


if __name__ == "__main__":
    unittest.main()
