"""第二轮代码审查的回归用例：逐条锁住报告里的结论。

覆盖：无 GUID 待办/笔记、HTML 实体、详情坏 JSON、分页完整性、
taskList 缺失、报告退出码、下载原子性与哈希校验。
"""

import os
import tempfile
import unittest

from huawei_memo_backup.client import HuaweiCloudClient, HuaweiCloudError
from huawei_memo_backup.models import Attachment, Note
from huawei_memo_backup.parser import parse_note
from huawei_memo_backup.report import BackupReport

from .helpers import read_bytes


def _client_with(pages):
    """构造一个按页返回固定响应体的客户端（不联网）。"""
    class C(HuaweiCloudClient):
        def __init__(self, cursor_pages):
            self.request_interval = 0
            self.start_cursor = ""
            self.pages_fetched = 0
            self.pagination_complete = True
            self.notes_without_guid = []
            self.todos_missing = False
            self._warned_403 = False
            self.last_download_error = ""
            self._pages = list(cursor_pages)
            self.calls = 0

        def _post_json(self, url, payload):
            self.calls += 1
            return self._pages[min(self.calls - 1, len(self._pages) - 1)]

    return C(pages)


class TestTodoDedupe(unittest.TestCase):
    def test_multiple_todos_without_guid_all_kept(self):
        data = {"rspInfo": {"noteList": [], "taskList": [
            {"data": '{"guid": "", "mBody": "买牛奶"}'},
            {"data": '{"guid": "", "mBody": "交房租"}'},
            {"data": '{"guid": "", "mBody": "约牙医"}'},
        ]}}
        client = _client_with([data])
        _, todos = client.list_all()
        self.assertEqual([t.body for t in todos], ["买牛奶", "交房租", "约牙医"])

    def test_same_guid_still_deduped(self):
        data = {"rspInfo": {"noteList": [], "taskList": [
            {"data": '{"guid": "g1", "mBody": "A"}'},
            {"data": '{"guid": "g1", "mBody": "A"}'},
        ]}}
        client = _client_with([data])
        _, todos = client.list_all()
        self.assertEqual(len(todos), 1)

    def test_empty_todo_skipped(self):
        data = {"rspInfo": {"noteList": [], "taskList": [{"data": "{}"}]}}
        client = _client_with([data])
        _, todos = client.list_all()
        self.assertEqual(todos, [])


class TestNoteWithoutGuid(unittest.TestCase):
    def test_reported_not_dropped(self):
        data = {"rspInfo": {"noteList": [{"data": '{"title": "无 guid 的笔记"}'}], "taskList": []}}
        client = _client_with([data])
        notes, _ = client.list_all()
        self.assertEqual(notes, [])
        self.assertEqual(client.notes_without_guid, ["无 guid 的笔记"])


class TestPaginationIntegrity(unittest.TestCase):
    def test_max_pages_marks_incomplete(self):
        pages = [
            {"rspInfo": {"noteList": [], "taskList": []}, "nextCursor": f"c{i}"}
            for i in range(1, 6)
        ]
        client = _client_with(pages)
        client.MAX_PAGES = 3
        client.list_all()
        self.assertFalse(client.pagination_complete)
        self.assertEqual(client.pages_fetched, 3)

    def test_has_more_without_cursor_marks_incomplete(self):
        data = {"rspInfo": {"noteList": [], "taskList": [], "hasMore": "true"}}
        client = _client_with([data])
        client.list_all()
        self.assertFalse(client.pagination_complete)

    def test_single_page_is_complete(self):
        data = {"rspInfo": {"noteList": [], "taskList": []}}
        client = _client_with([data])
        client.list_all()
        self.assertTrue(client.pagination_complete)
        self.assertEqual(client.pages_fetched, 1)


class TestTaskListMissing(unittest.TestCase):
    def test_missing_task_list_is_flagged(self):
        data = {"rspInfo": {"noteList": []}}
        client = _client_with([data])
        client.list_all()
        self.assertTrue(client.todos_missing)


class TestDetailParsing(unittest.TestCase):
    def test_bad_json_raises(self):
        class C(HuaweiCloudClient):
            def _post_json(self, url, payload):
                return {"rspInfo": {"data": "not-json", "attachments": []}}

        note = Note(guid="bad")
        with self.assertRaises(HuaweiCloudError):
            C("cookie").fetch_note_detail(note)

    def test_iter_records_detail_error(self):
        class C(HuaweiCloudClient):
            def __init__(self):
                self.request_interval = 0
                self.start_cursor = ""

            def _post_json(self, url, payload):
                return {"rspInfo": {"data": "not-json", "attachments": []}}

        note = Note(guid="bad", title="坏笔记")
        out = list(C().iter_notes_with_detail([note]))
        self.assertEqual(len(out), 1)
        self.assertIn("不是合法 JSON", note.detail_error)

    def test_empty_detail_is_legitimate(self):
        class C(HuaweiCloudClient):
            def _post_json(self, url, payload):
                return {"rspInfo": {"data": "", "attachments": []}}

        note = Note(guid="empty")
        C("cookie").fetch_note_detail(note)
        self.assertEqual(note.detail_error, "")
        self.assertEqual(note.html_content, "")


class TestParserEntities(unittest.TestCase):
    def _text(self, body):
        note = Note(guid="g")
        note.html_content = f'<note><element type="Text">{body}</element></note>'
        parse_note(note)
        return note.text_content

    def test_lt_gt_preserved(self):
        self.assertEqual(self._text("A &lt;B&gt; C"), "A <B> C")

    def test_ampersand(self):
        self.assertEqual(self._text("a &amp; b"), "a & b")

    def test_html_snippet_as_text(self):
        self.assertEqual(self._text("&lt;div&gt;hi&lt;/div&gt;"), "<div>hi</div>")

    def test_decimal_and_hex_entities(self):
        self.assertEqual(self._text("&#25105;&#x4eec;"), "我们")

    def test_plain_text_untouched(self):
        self.assertEqual(self._text("纯文本 & 符号"), "纯文本 & 符号")


class TestReportExitCodes(unittest.TestCase):
    def test_clean_run_is_zero(self):
        self.assertEqual(BackupReport().exit_code, 0)

    def test_each_failure_kind_makes_partial(self):
        cases = [
            {"notes_failed": 1},
            {"notes_without_guid": 1},
            {"attachments_failed": 1},
            {"formats_failed": {"pdf": "boom"}},
            {"pagination_complete": False},
        ]
        for case in cases:
            self.assertEqual(BackupReport(**case).exit_code, 3, msg=str(case))

    def test_missing_lists_reasons(self):
        report = BackupReport(notes_failed=2, attachments_failed=1)
        self.assertEqual(len(report.missing), 2)


class TestDownloadAtomicity(unittest.TestCase):
    def _att(self, hash_=""):
        return Attachment(
            name="a.jpg", asset_id="1", version_id="1", kind="newnote",
            note_guid="g", resource_length=5, hash=hash_,
        )

    def test_success_leaves_no_part_file(self):
        class Resp:
            status_code = 200
            headers = {}

            def iter_content(self, chunk_size=8192):
                yield b"12345"

            def close(self):
                pass

        class Sess:
            def get(self, *a, **kw):
                return Resp()

        class C(HuaweiCloudClient):
            def __init__(self):
                self.session = Sess()
                self.timeout = 5
                self.request_interval = 0
                self._warned_403 = False
                self.last_download_error = ""

        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "a.jpg")
            self.assertTrue(C().download_attachment(self._att(), dest))
            self.assertEqual(read_bytes(dest), b"12345")
            self.assertFalse(os.path.exists(dest + ".part"))

    def test_sha256_prefix_supported(self):
        import hashlib

        digest = hashlib.sha256(b"12345").hexdigest()
        att = self._att(hash_=f"sha256:{digest}")
        self.assertEqual(HuaweiCloudClient._norm_hash(att.hash), digest)
        self.assertEqual(HuaweiCloudClient._hash_algo(att.hash), "sha256")


if __name__ == "__main__":
    unittest.main()
