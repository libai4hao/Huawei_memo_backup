"""命令行入口。

用法示例：
    python -m huawei_memo_backup --cookie "..." --format md html pdf
    python -m huawei_memo_backup --config config.json
    python -m huawei_memo_backup            # 交互式选择格式 + 粘贴 Cookie

退出码：
    0 所有要求的备份任务都完成
    1 发生致命错误（接口结构变化、磁盘错误等）
    2 配置或凭证问题（Cookie 缺失/失效、配置文件非法）
    3 部分成功：有笔记/附件/格式失败，或分页未确认完整
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import Any, Optional

from .backup import run_backup
from .client import HuaweiCloudAuthError, HuaweiCloudError
from .exporters import SUPPORTED_FORMATS
from .report import EXIT_CONFIG, EXIT_FATAL, REPORT_FILE

logger = logging.getLogger("huawei_memo_backup")


class CliError(Exception):
    """配置或凭证类问题：统一映射成退出码 2。"""


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )


def _load_config(path: str) -> dict:
    if not os.path.exists(path):
        raise CliError(f"配置文件不存在：{path}")
    # utf-8-sig：兼容记事本保存的带 BOM 文件（否则 json.load 会直接报错）
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise CliError(f"配置文件不是合法 JSON：{path}（{exc}）") from exc
    except OSError as exc:
        raise CliError(f"配置文件无法读取：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise CliError(f"配置文件根节点必须是对象（{{}}），实际是 {type(data).__name__}：{path}")
    return data


def _normalize_cookie(cookie: str) -> str:
    """去掉换行 / BOM 等，避免粘贴或文件保存时混入的空白破坏 Cookie。"""
    return " ".join(cookie.replace("\ufeff", " ").split()).strip()


def _read_cookie_from_file(path: str) -> str:
    # utf-8-sig：BOM 会粘成 \ufeffJSESSIONID，导致登录态静默失效
    if not os.path.exists(path):
        raise CliError(f"Cookie 文件不存在：{path}")
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            text = fh.read()
    except OSError as exc:
        raise CliError(f"Cookie 文件无法读取：{path}（{exc}）") from exc
    cookie = _normalize_cookie(text)
    if not cookie:
        raise CliError(f"Cookie 文件是空的：{path}")
    return cookie


def _prompt_formats() -> list[str]:
    print("\n请选择要导出的格式（可多选，用空格或逗号分隔，直接回车表示全选）：")
    for i, fmt in enumerate(SUPPORTED_FORMATS, start=1):
        print(f"  {i}. {fmt}")
    raw = input("你的选择：").strip()
    if not raw:
        return list(SUPPORTED_FORMATS)
    chosen: list[str] = []
    for token in raw.replace(",", " ").split():
        if token.isdigit():
            idx = int(token) - 1
            if 0 <= idx < len(SUPPORTED_FORMATS):
                chosen.append(SUPPORTED_FORMATS[idx])
        elif token.lower() in SUPPORTED_FORMATS:
            chosen.append(token.lower())
    return chosen or list(SUPPORTED_FORMATS)


def _prompt_cookie() -> str:
    print(
        "\n[提示] Cookie 很长，也可以存成文本文件后用 --cookie-file cookie.txt 运行，更省心。\n"
        "现在粘贴请确保一次性粘贴完整（获取方法见 README）："
    )
    return _normalize_cookie(input("Cookie："))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="huawei_memo_backup",
        description="华为云空间备忘录备份工具：抓取网页端备忘录并导出为多种格式。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--cookie",
        help="登录 cloud.huawei.com 后复制的 Cookie 字符串"
             "（会留在 shell 历史和进程列表里，建议改用 --cookie-file）",
    )
    parser.add_argument("--cookie-file", help="保存 Cookie 的文本文件路径")
    parser.add_argument("--config", help="JSON 配置文件路径（可写入 cookie/formats 等）")
    parser.add_argument(
        "-f",
        "--format",
        nargs="+",
        choices=SUPPORTED_FORMATS,
        metavar="FORMAT",
        help=f"导出格式，可多选：{', '.join(SUPPORTED_FORMATS)}（默认全部）",
    )
    parser.add_argument(
        "-o", "--output", default=None,
        help="输出目录（默认：output；也可在配置文件里写 output_dir）",
    )
    parser.add_argument(
        "--no-attachments", action="store_true", help="不下载图片等附件"
    )
    parser.add_argument(
        "--no-todos", action="store_true", help="不导出待办事项"
    )
    parser.add_argument(
        "--interval", type=float, default=None,
        help="每条详情请求之间的间隔秒数（默认 0.5）",
    )
    parser.add_argument(
        "--pdf-font", default=None,
        help="导出 PDF 时使用的中文 TTF 字体文件路径（可选）",
    )
    parser.add_argument(
        "--include-raw", action="store_true", default=None,
        help="JSON 导出附带接口原始响应（默认关闭，便于排查接口变化）",
    )
    parser.add_argument(
        "-y", "--yes", action="store_true", help="非交互模式：不弹出任何提示"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    return parser


def _validate_settings(settings: dict[str, Any], config: dict[str, Any]) -> None:
    """把配置里的类型/取值问题提前拦成清晰的 CLI 错误，而不是跑到一半崩掉。"""
    formats = settings["formats"]
    if not isinstance(formats, list) or not formats:
        raise CliError(f"formats 必须是非空列表，实际是：{formats!r}")
    invalid = [
        f for f in formats
        if not isinstance(f, str) or f.lower().strip() not in SUPPORTED_FORMATS
    ]
    if invalid:
        raise CliError(
            f"formats 含不支持的格式：{invalid}（支持：{', '.join(SUPPORTED_FORMATS)}）"
        )
    settings["formats"] = [f.lower().strip() for f in formats]

    try:
        interval = float(settings["request_interval"])
    except (TypeError, ValueError) as exc:
        raise CliError(
            f"request_interval 必须是数字，实际是：{settings['request_interval']!r}"
        ) from exc
    if interval < 0 or interval > 3600:
        raise CliError(f"request_interval 必须在 0～3600 秒之间，实际是：{interval}")
    settings["request_interval"] = interval

    output_dir = settings["output_dir"]
    if not isinstance(output_dir, str) or not output_dir.strip():
        raise CliError(f"output_dir 必须是非空字符串，实际是：{output_dir!r}")

    for key in ("download_attachments", "include_todos", "include_raw"):
        if not isinstance(settings[key], bool):
            raise CliError(f"{key} 必须是 true/false，实际是：{settings[key]!r}")

    unknown = set(config) - {
        "cookie", "cookie_file", "formats", "output_dir", "download_attachments",
        "include_todos", "request_interval", "pdf_font", "include_raw",
    }
    if unknown:
        logger.warning("配置文件里有未识别的字段（已忽略）：%s", "、".join(sorted(unknown)))


def resolve_settings(args: argparse.Namespace) -> dict:
    """合并配置文件、命令行参数、交互输入，得到最终配置。

    优先级：命令行 > 配置文件 > 环境变量。命令行用 None 作默认值，
    这样「显式传了和默认值相同的参数」也能正确覆盖配置文件。
    """
    config: dict = {}
    if args.config:
        config = _load_config(args.config)

    cookie = args.cookie or ""
    if not cookie and args.cookie_file:
        cookie = _read_cookie_from_file(args.cookie_file)
    if not cookie:
        cookie = config.get("cookie") or ""
    if not cookie and config.get("cookie_file"):
        cookie = _read_cookie_from_file(config["cookie_file"])
    if not cookie:
        cookie = os.environ.get("HUAWEI_CLOUD_COOKIE", "")

    formats = args.format or config.get("formats") or None

    output_dir = args.output or config.get("output_dir") or "output"

    download_attachments = config.get("download_attachments", True)
    if args.no_attachments:
        download_attachments = False

    include_todos = config.get("include_todos", True)
    if args.no_todos:
        include_todos = False

    if args.interval is not None:
        interval = args.interval
    else:
        interval = config.get("request_interval", 0.5)
    pdf_font = args.pdf_font if args.pdf_font is not None else config.get("pdf_font", "")

    if args.include_raw is not None:
        include_raw = args.include_raw
    else:
        include_raw = config.get("include_raw", False)

    # 交互补全（非 -y 模式）
    if not args.yes:
        if not formats:
            formats = _prompt_formats()
        if not cookie:
            cookie = _prompt_cookie()

    if not formats:
        formats = list(SUPPORTED_FORMATS)

    settings = {
        "cookie": _normalize_cookie(cookie) if cookie else cookie,
        "formats": formats,
        "output_dir": output_dir,
        "download_attachments": download_attachments,
        "include_todos": include_todos,
        "request_interval": interval,
        "pdf_font": pdf_font,
        "include_raw": include_raw,
    }
    _validate_settings(settings, config)
    return settings


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    try:
        settings = resolve_settings(args)
    except CliError as exc:
        logger.error("%s", exc)
        return EXIT_CONFIG

    if not settings["cookie"]:
        logger.error("缺少 Cookie。请通过 --cookie / --cookie-file / --config 提供，或在交互模式下粘贴。")
        return EXIT_CONFIG

    logger.info("导出格式：%s", ", ".join(settings["formats"]))
    logger.info("输出目录：%s", os.path.abspath(settings["output_dir"]))
    if args.cookie:
        logger.warning(
            "Cookie 通过 --cookie 传入，会留在 shell 历史与进程命令行里；"
            "建议改用 --cookie-file <文件> 或写进配置文件。"
        )

    try:
        report = run_backup(
            cookie=settings["cookie"],
            output_dir=settings["output_dir"],
            formats=settings["formats"],
            download_attachments=settings["download_attachments"],
            include_todos=settings["include_todos"],
            request_interval=settings["request_interval"],
            pdf_font=settings["pdf_font"],
            include_raw=settings["include_raw"],
        )
    except HuaweiCloudAuthError as exc:
        logger.error("登录态无效或没有权限：%s", exc)
        return EXIT_CONFIG
    except HuaweiCloudError as exc:
        logger.error("备份失败：%s", exc)
        return EXIT_FATAL
    except Exception as exc:  # noqa: BLE001
        logger.exception("备份异常终止：%s", exc)
        return EXIT_FATAL

    logger.info(
        "完成！共生成 %d 个文件，保存在：%s", report.files_written,
        os.path.abspath(settings["output_dir"]),
    )
    logger.info("备份报告：%s", os.path.join(os.path.abspath(settings["output_dir"]), REPORT_FILE))
    if report.missing:
        logger.warning("备份不完整：%s", "；".join(report.missing))
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
