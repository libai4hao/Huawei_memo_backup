"""备忘录正文解析。

华为备忘录正文形如：

    <note>
      <element type="Text"><hw_font>&#25105;...</hw_font><br></element>
      <element type="Attachment">/data/.../images/xxx.jpg</element>
    </note>

其中中文以 &#xxxxx; 数字实体编码，图片以 Attachment element 按顺序穿插。
本模块把它解析为有序的 content_blocks（文本块 / 图片块），并生成纯文本。
"""

from __future__ import annotations

import os
import re

from bs4 import BeautifulSoup

from .models import Attachment, ContentBlock, Note


def _basename(path: str) -> str:
    return os.path.basename(path.replace("\\", "/")).strip()


def _strip_original(name: str) -> str:
    """把 xxx_original.jpg 归一化为 xxx.jpg，用于匹配。"""
    root, ext = os.path.splitext(name)
    if root.endswith("_original"):
        root = root[: -len("_original")]
    return root + ext


def _match_attachment(filename: str, note: Note) -> Attachment | None:
    """按文件名匹配附件，优先返回原图（_original）。"""
    target = _strip_original(filename)
    candidates = [a for a in note.attachments if _strip_original(a.name) == target]
    if not candidates:
        # 退而求其次：文件名子串匹配
        candidates = [a for a in note.attachments if filename and filename in a.name]
    if not candidates:
        return None
    candidates.sort(key=lambda a: (not a.is_original, -a.resource_length))
    return candidates[0]


def _element_text(el) -> str:
    """把一个 Text element 转为纯文本，保留换行。

    字符实体由 BeautifulSoup 解析时解码一次即可；这里再做 unescape 会把
    ``&amp;lt;`` 这类文本二次解码成标签字符，造成原始文字丢失。
    """
    for br in el.find_all("br"):
        br.replace_with("\n")
    return el.get_text()


def _normalize_whitespace(text: str) -> str:
    text = text.replace("\u00a0", " ").replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip("\n")


def parse_note(note: Note) -> Note:
    """解析 note.html_content，填充 content_blocks 与 text_content。"""
    blocks: list[ContentBlock] = []
    raw = note.html_content or ""

    if raw.strip():
        # 不预先 html.unescape：正文里的 &lt;B&gt; 必须先当文本，不能先变成标签
        soup = BeautifulSoup(raw, "html.parser")
        elements = soup.find_all("element")

        if elements:
            for el in elements:
                etype = str(el.get("type") or "").lower()
                if etype == "attachment":
                    filename = _basename(el.get_text())
                    att = _match_attachment(filename, note)
                    if att is not None:
                        blocks.append(("image", att))
                    else:
                        blocks.append(("text", f"[图片: {filename}]"))
                else:
                    txt = _element_text(el)
                    if txt.strip():
                        blocks.append(("text", txt))
        else:
            # 没有 element 结构，整体当文本
            for br in soup.find_all("br"):
                br.replace_with("\n")
            txt = soup.get_text()
            if txt.strip():
                blocks.append(("text", txt))

    # 合并相邻文本块（导出器按块渲染），同时拼出纯文本
    merged: list[ContentBlock] = []
    chunks: list[str] = []
    for kind, value in blocks:
        if kind == "text":
            text = str(value)
            chunks.append(text)
            if merged and merged[-1][0] == "text":
                merged[-1] = ("text", str(merged[-1][1]) + text)
            else:
                merged.append(("text", text))
        else:
            att = value if isinstance(value, Attachment) else None
            if att is None:
                continue
            # 图片标记单独占一行：只在上一段末尾没有换行时补一个，
            # 避免正文尾部 <br> 与拼接分隔符叠加成多余空行
            if chunks and not chunks[-1].endswith("\n"):
                chunks.append("\n")
            chunks.append(f"[图片: {att.name}]\n")
            merged.append((kind, att))

    note.content_blocks = merged
    note.text_content = _normalize_whitespace("".join(chunks))
    return note
