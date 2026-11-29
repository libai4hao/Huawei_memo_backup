"""正文解析测试：实体解码、<br> 换行、图文顺序、附件匹配。"""

import unittest

from huawei_memo_backup.models import Attachment, Note
from huawei_memo_backup.parser import parse_note


def _attachment(name, original=False, length=100, guid="g"):
    return Attachment(
        name=name,
        asset_id="1",
        version_id="1",
        kind="newnote",
        note_guid=guid,
        resource_length=length,
        is_original=original,
    )


class TestParseNote(unittest.TestCase):
    def test_entities_and_br(self):
        note = Note(guid="g", html_content='<note><element type="Text"><hw_font>&#20320;&#22909;<br>&#19990;&#30028;</hw_font></element></note>')
        parse_note(note)
        self.assertEqual(note.text_content, "你好\n世界")

    def test_image_keeps_order(self):
        html = (
            '<note><element type="Text"><hw_font>前</hw_font></element>'
            '<element type="Attachment">/data/images/p1.jpg</element>'
            '<element type="Text"><hw_font>后</hw_font></element></note>'
        )
        note = Note(guid="g", html_content=html)
        note.attachments = [_attachment("p1.jpg")]
        parse_note(note)
        self.assertEqual([kind for kind, _ in note.content_blocks], ["text", "image", "text"])
        self.assertIsInstance(note.content_blocks[1][1], Attachment)

    def test_no_extra_blank_line_before_image(self):
        html = (
            '<note><element type="Text"><hw_font>我们<br></hw_font></element>'
            '<element type="Attachment">/d/p1.jpg</element></note>'
        )
        note = Note(guid="g", html_content=html)
        note.attachments = [_attachment("p1.jpg")]
        parse_note(note)
        self.assertEqual(note.text_content, "我们\n[图片: p1.jpg]")

    def test_attachment_prefers_original(self):
        html = '<note><element type="Attachment">/d/p1.jpg</element></note>'
        note = Note(guid="g", html_content=html)
        note.attachments = [
            _attachment("p1.jpg", original=False, length=999),
            _attachment("p1_original.jpg", original=True, length=10),
        ]
        parse_note(note)
        self.assertTrue(note.content_blocks[0][1].is_original)

    def test_unmatched_attachment_becomes_text(self):
        note = Note(guid="g", html_content='<note><element type="Attachment">/d/missing.jpg</element></note>')
        parse_note(note)
        self.assertEqual(note.content_blocks, [("text", "[图片: missing.jpg]")])

    def test_plain_html_without_elements(self):
        note = Note(guid="g", html_content="<div>纯文本<br>第二行</div>")
        parse_note(note)
        self.assertEqual(note.text_content, "纯文本\n第二行")

    def test_empty_content(self):
        note = Note(guid="g", html_content="")
        parse_note(note)
        self.assertEqual(note.content_blocks, [])
        self.assertEqual(note.text_content, "")

    def test_adjacent_text_blocks_merged(self):
        html = (
            '<note><element type="Text"><hw_font>a</hw_font></element>'
            '<element type="Text"><hw_font>b</hw_font></element></note>'
        )
        note = Note(guid="g", html_content=html)
        parse_note(note)
        self.assertEqual(note.content_blocks, [("text", "ab")])


if __name__ == "__main__":
    unittest.main()
