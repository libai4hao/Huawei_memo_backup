"""测试公共小工具（不引入额外依赖）。"""

import os


def read_text(path):
    """读取 UTF-8 文本（显式关闭文件，避免 ResourceWarning）。"""
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def write_bytes(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path
