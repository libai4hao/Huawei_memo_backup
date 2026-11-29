"""models 纯函数与数据类测试（不需要网络）。"""

import unittest
from datetime import datetime

from huawei_memo_backup.models import (
    Attachment,
    Note,
    Todo,
    _to_datetime,
    guard_reserved_name,
    to_bool,
    to_int,
)


class TestToBool(unittest.TestCase):
    def test_string_false_values(self):
        for value in ("false", "0", "no", "off", "", " False "):
            self.assertFalse(to_bool(value), msg=repr(value))

    def test_string_true_values(self):
        for value in ("1", "true", "yes", "on", " TRUE "):
            self.assertTrue(to_bool(value), msg=repr(value))

    def test_native_values(self):
        self.assertTrue(to_bool(1))
        self.assertTrue(to_bool(True))
        self.assertFalse(to_bool(0))
        self.assertFalse(to_bool(None))


class TestToInt(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(to_int("12"), 12)
        self.assertEqual(to_int(3.9), 3)
        self.assertEqual(to_int(0), 0)

    def test_invalid_falls_back(self):
        self.assertEqual(to_int(None), 0)
        self.assertEqual(to_int(""), 0)
        self.assertEqual(to_int("12KB"), 0)
        self.assertEqual(to_int("x", default=-1), -1)


class TestToDatetime(unittest.TestCase):
    def test_seconds_and_milliseconds(self):
        self.assertEqual(_to_datetime(1735689600), datetime.fromtimestamp(1735689600))
        self.assertEqual(_to_datetime(1735689600000), datetime.fromtimestamp(1735689600))
        self.assertEqual(_to_datetime("1735689600000"), datetime.fromtimestamp(1735689600))

    def test_invalid(self):
        self.assertIsNone(_to_datetime(None))
        self.assertIsNone(_to_datetime(0))
        self.assertIsNone(_to_datetime(-5))
        self.assertIsNone(_to_datetime("abc"))


class TestGuardReserved(unittest.TestCase):
    def test_reserved_names(self):
        self.assertEqual(guard_reserved_name("CON"), "_CON")
        self.assertEqual(guard_reserved_name("com1"), "_com1")
        self.assertEqual(guard_reserved_name("CON.txt"), "_CON.txt")

    def test_normal_names_untouched(self):
        self.assertEqual(guard_reserved_name("会议纪要"), "会议纪要")
        self.assertEqual(guard_reserved_name("console"), "console")


class TestNoteDisplay(unittest.TestCase):
    def test_title_preferred(self):
        self.assertEqual(Note(guid="g", title="标题第一行\n第二行").display_title, "标题第一行")

    def test_falls_back_to_text(self):
        note = Note(guid="g", title="   ", text_content="正文首行\n次行")
        self.assertEqual(note.display_title, "正文首行")

    def test_blank_note(self):
        self.assertEqual(Note(guid="g").display_title, "无标题")

    def test_title_truncated(self):
        self.assertEqual(len(Note(guid="g", title="长" * 80).display_title), 50)


class TestSafeFilename(unittest.TestCase):
    def test_invalid_chars_replaced(self):
        self.assertEqual(Note(guid="g", title='a/b:c*d?"e<f>g|h').safe_filename(), "a_b_c_d__e_f_g_h")

    def test_reserved(self):
        self.assertEqual(Note(guid="g", title="NUL").safe_filename(), "_NUL")

    def test_truncated(self):
        self.assertEqual(len(Note(guid="g", title="长" * 100).safe_filename(max_len=10)), 10)

    def test_empty_fallback(self):
        self.assertEqual(Note(guid="g", title="...").safe_filename(), "无标题")


class TestToDict(unittest.TestCase):
    def test_note_fields(self):
        note = Note(guid="g1", note_guid="n1", title="t", created=1735689600)
        data = note.to_dict()
        self.assertEqual(data["note_guid"], "n1")
        self.assertEqual(data["detail_error"], "")
        self.assertIsNotNone(data["created_readable"])

    def test_attachment_hash_exported(self):
        note = Note(guid="g1")
        note.attachments = [Attachment(name="a.jpg", hash="abc")]
        self.assertEqual(note.to_dict()["attachments"][0]["hash"], "abc")

    def test_todo_due_date(self):
        todo = Todo(guid="t1", body="交报告", due_date=1735689600000)
        self.assertEqual(todo.due_dt, datetime.fromtimestamp(1735689600))
        self.assertIsNotNone(todo.to_dict()["due_readable"])


if __name__ == "__main__":
    unittest.main()
