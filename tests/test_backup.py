"""备份编排测试：失败跳过、报告生成、附件命名与去重下载。"""

import os
import tempfile
import unittest

from huawei_memo_backup import backup
from huawei_memo_backup.models import Attachment, Note

from .helpers import read_text, write_bytes


def _att(name="x.jpg", length=4, guid="aaaa1111"):
    return Attachment(
        name=name, asset_id="1", version_id="1", kind="newnote",
        note_guid=guid, resource_length=length,
    )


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


class TestAlreadyDownloaded(unittest.TestCase):
    def test_matching_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_bytes(os.path.join(tmp, "a.jpg"), b"1234")
            self.assertTrue(backup._already_downloaded(path, _att(length=4)))
            self.assertFalse(backup._already_downloaded(path, _att(length=5)))
            self.assertFalse(backup._already_downloaded(path, _att(length=0)))
            self.assertFalse(backup._already_downloaded(path + ".none", _att(length=4)))


class FakeClient:
    notes = []
    fail_guids = ()

    def __init__(self, cookie, request_interval=0.5):
        self.cookie = cookie
        self.request_interval = request_interval

    def list_all(self):
        return list(self.notes), []

    def fetch_tags(self):
        return {"tag1": {"name": "工作", "color": "#fff"}}

    def iter_notes_with_detail(self, notes):
        for note in notes:
            if note.guid in self.fail_guids:
                note.detail_error = "HTTP 500"
            yield note

    def download_attachment(self, att, dest):
        write_bytes(dest, b"1234")
        att.local_path = dest
        return True


def _note(guid="ok1", title="好笔记", tag_id="tag1"):
    note = Note(guid=guid, title=title, tag_id=tag_id)
    note.html_content = f'<note><element type="Text"><hw_font>{title}</hw_font></element></note>'
    return note


class TestRunBackup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self._orig = backup.HuaweiCloudClient

    def tearDown(self):
        backup.HuaweiCloudClient = self._orig
        self._tmp.cleanup()

    def install(self, notes, fail=()):
        backup.HuaweiCloudClient = type("Fake", (FakeClient,), {"notes": notes, "fail_guids": fail})

    def test_failed_note_skipped_and_reported(self):
        self.install([_note(), _note(guid="bad1", title="坏笔记")], fail=("bad1",))

        results = backup.run_backup("cookie", self.tmp, ["md", "json"], download_attachments=False)

        exported = os.listdir(os.path.join(self.tmp, "md", "工作"))
        self.assertTrue(any("好笔记" in name for name in exported))
        self.assertFalse(any("坏笔记" in name for name in exported))

        report = results["_failed"][0]
        body = read_text(report)
        self.assertIn("bad1", body)
        self.assertIn("HTTP 500", body)

        payload = read_text(os.path.join(self.tmp, "json", "notes.json"))
        self.assertIn("好笔记", payload)
        self.assertNotIn("坏笔记", payload)

    def test_no_failures_means_no_report(self):
        self.install([_note()])
        results = backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        self.assertNotIn("_failed", results)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, backup._FAILED_REPORT)))

    def test_stale_report_removed(self):
        stale = os.path.join(self.tmp, backup._FAILED_REPORT)
        open(stale, "w").close()
        self.install([_note()])
        backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        self.assertFalse(os.path.exists(stale))

    def test_attachments_downloaded_and_named(self):
        note = _note(guid="aaaa1111")
        note.attachments = [_att()]
        self.install([note])

        backup.run_backup("cookie", self.tmp, ["md"])

        files = os.listdir(os.path.join(self.tmp, "attachments"))
        self.assertEqual(len(files), 1)
        self.assertIn("aaaa1111", files[0])

    def test_existing_attachment_not_redownloaded(self):
        note = _note()
        note.attachments = [_att(length=4)]
        self.install([note])
        backup.run_backup("cookie", self.tmp, ["md"])
        path = os.path.join(self.tmp, "attachments", os.listdir(os.path.join(self.tmp, "attachments"))[0])
        os.utime(path, (0, 0))

        class NoDownload(FakeClient):
            calls = 0

            def download_attachment(self, att, dest):
                type(self).calls += 1
                return True

        backup.HuaweiCloudClient = type("Fake2", (NoDownload,), {"notes": [note], "fail_guids": ()})
        backup.run_backup("cookie", self.tmp, ["md"])
        self.assertEqual(NoDownload.calls, 0)

    def test_no_todos(self):
        self.install([_note()])
        backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False, include_todos=False)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "md", "待办清单.md")))

    def test_parse_fills_content(self):
        self.install([_note(guid="ok1", title="正文")])
        backup.run_backup("cookie", self.tmp, ["md"], download_attachments=False)
        body = read_text(os.path.join(self.tmp, "md", "工作", "正文.md"))
        self.assertIn("正文", body)


if __name__ == "__main__":
    unittest.main()
