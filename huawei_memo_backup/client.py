"""华为云空间备忘录客户端。

通过登录态 Cookie 调用 cloud.huawei.com 的私有接口抓取备忘录、待办与图片。

接口（均在真实账号上验证过）：
  - 列表：POST /notepad/simplenote/query    → noteList / taskList / discardList + startCursor
  - 分类：POST /notepad/notetag/query       → backLoglist（分类名、颜色）
  - 详情：POST /notepad/note/query          → content.html_content + attachments
  - 下载：GET  /proxy/v1/download/<enc>     → 附件二进制

注意：这些都是华为未公开的内部接口，随时可能变化；本工具仅用于备份你
自己账号下的数据。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from typing import Any, Iterator
from urllib.parse import quote

import requests

from .models import Attachment, Note, Todo, to_bool, to_int

logger = logging.getLogger(__name__)

BASE = "https://cloud.huawei.com"
LIST_URL = f"{BASE}/notepad/simplenote/query"
DETAIL_URL = f"{BASE}/notepad/note/query"
TAG_URL = f"{BASE}/notepad/notetag/query"
DOWNLOAD_BASE = f"{BASE}/proxy/v1/download/"

# 下载路径模板：kind / noteGuid / assetId / versionId 四个占位
DOWNLOAD_PATH_TMPL = (
    "/v2/dataSync/callback/v1/1001/kind/{kind}/record/{note_guid}"
    "/assets/{asset_id}/revisions/{version_id}"
)

DEFAULT_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "Origin": BASE,
    "Referer": f"{BASE}/",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}


class HuaweiCloudError(RuntimeError):
    """调用华为云接口失败时抛出。"""


class HuaweiCloudAuthError(HuaweiCloudError):
    """登录态失效 / 无权限：属于「配置或凭证问题」，CLI 用退出码 2 表示。"""


class HuaweiCloudClient:
    """封装华为云备忘录抓取逻辑。"""

    def __init__(
        self,
        cookie: str,
        request_interval: float = 0.5,
        timeout: int = 30,
    ) -> None:
        if not cookie or not cookie.strip():
            raise ValueError("Cookie 不能为空，请先登录 cloud.huawei.com 并复制 Cookie。")
        self.cookie = cookie.strip()
        self.request_interval = max(0.0, request_interval)
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        # 关键：把 Cookie 装进 cookie jar（带 domain），而不是钉成静态请求头。
        # 静态 Cookie 头会导致 /proxy 下载令牌服务校验失败（403）。
        self._load_cookies(self.cookie)
        # 由列表接口返回，详情/下载都需要
        self.start_cursor: str = ""
        # 列表分页统计：页数与"是否确认完整"
        self.pages_fetched: int = 0
        self.pagination_complete: bool = True
        # 列表里没有 guid 的条目（无法拉详情，交由报告记录）
        self.notes_without_guid: list[str] = []
        # 列表响应缺少 taskList 字段（待办可能为空，也可能接口变更）
        self.todos_missing: bool = False
        # 最近一次附件下载失败的原因，供备份报告使用
        self.last_download_error: str = ""
        # 403 提示是否已打印（实例级，避免跨实例静默）
        self._warned_403 = False

    def _load_cookies(self, cookie_str: str) -> None:
        for part in cookie_str.split(";"):
            # 兼容记事本保存的 cookie.txt：BOM 会粘在第一个 cookie 名前面
            part = part.replace("\ufeff", "").strip()
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            key = key.strip()
            if key:
                self.session.cookies.set(
                    key, value.strip(), domain="cloud.huawei.com"
                )

    # ------------------------------------------------------------------ #
    # 底层请求
    # ------------------------------------------------------------------ #
    @staticmethod
    def _trace_id() -> str:
        return uuid.uuid4().hex

    # 批量请求下接口偶发 429/5xx 或连接重置，做有限次退避重试
    MAX_RETRIES = 3
    RETRY_STATUS = frozenset({429, 500, 502, 503, 504})

    @staticmethod
    def _retry_delay(resp: Any, attempt: int) -> float:
        """优先遵守 Retry-After，否则指数退避（1s / 2s / 4s 上限 8s）。"""
        retry_after = ""
        if resp is not None:
            retry_after = str(resp.headers.get("Retry-After") or "").strip()
        if retry_after.isdigit():
            return min(float(retry_after), 30.0)
        return min(2 ** (attempt - 1), 8.0)

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """带退避重试的请求；仅对网络异常与 429/5xx 重试，4xx 直接返回。"""
        last_error: Any = None
        resp: Any = None
        for attempt in range(1, self.MAX_RETRIES + 1):
            resp = None
            try:
                resp = self.session.request(method, url, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_error = exc
            except requests.RequestException as exc:
                raise HuaweiCloudError(f"请求 {url} 失败：{exc}") from exc
            else:
                if resp.status_code not in self.RETRY_STATUS:
                    return resp
                last_error = f"HTTP {resp.status_code}"
            if attempt < self.MAX_RETRIES:
                delay = self._retry_delay(resp, attempt)
                logger.warning(
                    "请求 %s 失败（%s），%.0fs 后重试（%d/%d）。",
                    url, last_error, delay, attempt, self.MAX_RETRIES,
                )
                time.sleep(delay)
        raise HuaweiCloudError(
            f"请求 {url} 失败，已重试 {self.MAX_RETRIES} 次：{last_error}"
        )

    def _post_json(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._request(
            "POST", url, data=json.dumps(payload), timeout=self.timeout
        )

        if resp.status_code != 200:
            error_cls = HuaweiCloudAuthError if resp.status_code in (401, 403) else HuaweiCloudError
            raise error_cls(
                f"请求 {url} 返回 HTTP {resp.status_code}，"
                f"可能是 Cookie 失效或接口已变更。响应片段：{resp.text[:200]}"
            )

        text = resp.text.strip()
        if not text:
            raise HuaweiCloudAuthError(f"请求 {url} 返回空响应，Cookie 可能已失效。")

        try:
            data = resp.json()
        except json.JSONDecodeError as exc:
            raise HuaweiCloudAuthError(
                f"请求 {url} 返回的不是 JSON，通常意味着未登录或 Cookie 失效。"
                f"响应片段：{text[:200]}"
            ) from exc

        self._check_result(url, data)
        return data

    @staticmethod
    def _check_result(url: str, data: dict[str, Any]) -> None:
        """检查华为接口的 Result 业务码。

        只认白名单 code（0/200），其余一律视为业务错误——desc 里出现 "success"
        并不代表成功（"not success" 之类也会命中），因此不再用文本兜底。
        """
        result = data.get("Result")
        if not isinstance(result, dict):
            return
        code = str(result.get("code", "0")).strip()
        desc = str(result.get("desc") or "")
        if code not in ("0", "200", ""):
            raise HuaweiCloudError(
                f"接口 {url} 返回业务错误：code={code} desc={desc}"
                "（Cookie 失效、无权限或接口变更时常见）。"
            )

    def _sleep(self) -> None:
        if self.request_interval:
            time.sleep(self.request_interval)

    # ------------------------------------------------------------------ #
    # 列表：笔记 + 待办 + 回收站
    # ------------------------------------------------------------------ #
    # 会出现在响应里的分页/续拉字段名（接口未公开，按需探测）
    _NEXT_CURSOR_KEYS = ("nextCursor", "nextPageToken", "nextPage", "endCursor")
    _HAS_MORE_KEYS = ("hasMore", "has_more", "more")
    MAX_PAGES = 200

    @classmethod
    def _next_cursor(cls, rsp: dict[str, Any], data: dict[str, Any]) -> str:
        """从响应里探测「还有下一页」的游标；没有明确分页字段就返回空串。

        注意：顶层 startCursor 是详情接口要回传的游标，不是翻页游标，不能复用。
        """
        for holder in (rsp, data):
            for key in cls._NEXT_CURSOR_KEYS:
                value = holder.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        for holder in (rsp, data):
            for key in cls._HAS_MORE_KEYS:
                if to_bool(holder.get(key)):
                    cursor = str(holder.get("cursor") or holder.get("startCursor") or "").strip()
                    return cursor
        return ""

    def list_all(self) -> tuple[list[Note], list[Todo]]:
        """拉取全部笔记与待办。

        先拉一页；仅当响应里出现明确的分页字段时才会继续翻页（该分支受接口行为
        约束，未经真实账号验证），并按 guid 去重，避免重复条目。
        拿不到 guid 的条目无法拉详情，记入 ``notes_without_guid`` 由调用方计入报告，
        不再静默丢弃。
        """
        notes: list[Note] = []
        todos: list[Todo] = []
        seen_notes: set[str] = set()
        seen_todos: set[str] = set()
        self.notes_without_guid = []
        self.pagination_complete = True
        self.pages_fetched = 0
        cursor = ""

        for page in range(1, self.MAX_PAGES + 1):
            self.pages_fetched = page
            payload: dict[str, Any] = {"guids": "", "traceId": self._trace_id()}
            if cursor:
                payload["startCursor"] = cursor
            data = self._post_json(LIST_URL, payload)
            if page == 1:
                self.start_cursor = str(data.get("startCursor") or "")
            rsp = data.get("rspInfo") or {}

            note_items = rsp.get("noteList")
            if note_items is None:
                raise HuaweiCloudError(
                    "列表接口未返回 noteList 字段，接口结构可能已变更。"
                    f"实际顶层字段：{list(data.keys())}，rspInfo 字段：{list(rsp.keys())}"
                )

            for it in note_items:
                note = self._parse_note_summary(it)
                if not note.guid:
                    self.notes_without_guid.append(note.display_title or "无标题")
                    continue
                if note.guid not in seen_notes:
                    seen_notes.add(note.guid)
                    notes.append(note)
            if "taskList" not in rsp:
                self.todos_missing = True
                logger.warning(
                    "列表接口未返回 taskList 字段：待办可能为空，也可能接口已变更。"
                    "实际 rspInfo 字段：%s", list(rsp.keys()),
                )
            for it in rsp.get("taskList") or []:
                todo = self._parse_todo(it)
                if not todo.body and not todo.guid:
                    continue
                # 只有拿到 guid 的待办才参与去重：多条无 guid 待办是不同条目，
                # 用空串当统一键会把第二条之后的全丢掉。
                if todo.guid:
                    if todo.guid in seen_todos:
                        continue
                    seen_todos.add(todo.guid)
                todos.append(todo)

            next_cursor = self._next_cursor(rsp, data)
            if not next_cursor:
                if self._declares_more(rsp, data):
                    self.pagination_complete = False
                    logger.warning(
                        "列表第 %d 页声明还有数据，但未给出可用的翻页游标，可能只备份了前 %d 页。",
                        page, page,
                    )
                break
            if next_cursor == cursor:
                logger.warning("列表第 %d 页返回了重复游标，停止翻页以避死循环。", page)
                break
            logger.info("列表第 %d 页返回 %d 条，继续翻页。", page, len(note_items))
            cursor = next_cursor
            self._sleep()
        else:
            self.pagination_complete = False
            logger.warning("列表翻页达到上限 %d 页，可能仍有数据未拉取。", self.MAX_PAGES)

        if self.notes_without_guid:
            logger.warning(
                "%d 条笔记没有 guid，无法拉取详情（已计入报告）：%s",
                len(self.notes_without_guid), "、".join(self.notes_without_guid[:5]),
            )
        logger.info("获取到 %d 条笔记、%d 条待办。", len(notes), len(todos))
        return notes, todos

    @classmethod
    def _declares_more(cls, rsp: dict[str, Any], data: dict[str, Any]) -> bool:
        """响应是否声称"还有下一页"（用于把"没游标"判成不完整）。"""
        return any(
            to_bool(holder.get(key))
            for holder in (rsp, data)
            for key in cls._HAS_MORE_KEYS
        )

    @staticmethod
    def _load_data(item: dict[str, Any]) -> dict[str, Any]:
        raw = item.get("data")
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {}
        if isinstance(raw, dict):
            return raw
        return {}

    def _parse_note_summary(self, item: dict[str, Any]) -> Note:
        data = self._load_data(item)
        guid = str(data.get("guid") or item.get("guid") or "")
        return Note(
            guid=guid,
            kind=str(item.get("kind") or "newnote"),
            note_guid=str(item.get("noteGuid") or ""),
            title=str(data.get("title") or ""),
            created=data.get("created") or data.get("createTime"),
            modified=data.get("modified") or data.get("modifyTime"),
            tag_id=str(data.get("tag_id") or ""),
            fold_id=str(data.get("fold_id") or ""),
            favorite=to_bool(data.get("favorite")),
            has_attachment=to_bool(data.get("has_attachment")),
            has_todo=to_bool(data.get("has_todo")),
            raw_summary={"item": item, "data": data},
        )

    def _parse_todo(self, item: dict[str, Any]) -> Todo:
        data = self._load_data(item)
        return Todo(
            guid=str(data.get("guid") or item.get("guid") or ""),
            body=str(data.get("mBody") or ""),
            completed=to_bool(data.get("mComplete")),
            created=data.get("mOrdinaDate") or data.get("mCreatedTime"),
            modified=data.get("mModifiedTime"),
            due_date=data.get("mDueDate"),
            reminder_time=data.get("mReminderTime"),
            importance=to_int(data.get("mImportance")),
            raw=data,
        )

    # ------------------------------------------------------------------ #
    # 分类标签
    # ------------------------------------------------------------------ #
    def fetch_tags(self) -> dict[str, dict[str, str]]:
        """返回 {guid: {"name":..., "color":...}} 的分类映射。"""
        try:
            data = self._post_json(TAG_URL, {"traceId": self._trace_id()})
        except HuaweiCloudError as exc:
            logger.warning("获取分类失败（忽略）：%s", exc)
            return {}
        rsp = data.get("rspInfo") or {}
        tags: dict[str, dict[str, str]] = {}
        for item in rsp.get("backLoglist") or []:
            d = self._load_data(item)
            content_raw = d.get("content")
            content: dict[str, Any] = content_raw if isinstance(content_raw, dict) else d
            guid = str(content.get("guid") or item.get("guid") or "")
            name = str(content.get("name") or "")
            if guid and name:
                tags[guid] = {"name": name, "color": str(content.get("color") or "")}
        logger.info("获取到 %d 个分类。", len(tags))
        return tags

    # ------------------------------------------------------------------ #
    # 笔记详情
    # ------------------------------------------------------------------ #
    def fetch_note_detail(self, note: Note) -> Note:
        """根据 guid + kind 拉取正文与附件，回填到 note。"""
        payload = {
            "ctagNoteInfo": "",
            "startCursor": self.start_cursor,
            "guid": note.guid,
            "kind": note.kind or "newnote",
            "traceId": self._trace_id(),
        }
        data = self._post_json(DETAIL_URL, payload)
        rsp = data.get("rspInfo")
        if not isinstance(rsp, dict) or not rsp:
            result = data.get("Result") or {}
            raise HuaweiCloudError(
                f"笔记 {note.guid} 详情为空（kind={note.kind}）：{result}"
            )

        detail_raw = rsp.get("data")
        detail: dict[str, Any] = {}
        if isinstance(detail_raw, str):
            if detail_raw.strip():
                try:
                    detail = json.loads(detail_raw)
                except json.JSONDecodeError as exc:
                    # 正文解析不出来 ≠ 空笔记：必须记失败，否则会导出成空正文的假笔记
                    raise HuaweiCloudError(
                        f"笔记 {note.guid} 详情不是合法 JSON（kind={note.kind}）："
                        f"{detail_raw[:120]}"
                    ) from exc
        elif isinstance(detail_raw, dict):
            detail = detail_raw
        elif detail_raw not in (None, ""):
            raise HuaweiCloudError(
                f"笔记 {note.guid} 详情字段类型异常（{type(detail_raw).__name__}），"
                "接口结构可能已变更。"
            )
        if not isinstance(detail, dict):
            raise HuaweiCloudError(
                f"笔记 {note.guid} 详情不是对象（{type(detail).__name__}），接口结构可能已变更。"
            )
        note.raw_detail = detail

        content = detail.get("content")
        if isinstance(content, dict):
            note.html_content = str(
                content.get("html_content") or content.get("content") or ""
            )
            if not note.title:
                note.title = str(content.get("title") or "")
        elif isinstance(content, str):
            note.html_content = content

        note.attachments = self._parse_attachments(rsp.get("attachments"), note)
        return note

    @staticmethod
    def _parse_attachments(raw_list: Any, note: Note) -> list[Attachment]:
        if not isinstance(raw_list, list):
            return []
        out: list[Attachment] = []
        for f in raw_list:
            if not isinstance(f, dict):
                continue
            usage = str(f.get("usage") or f.get("name") or "")
            out.append(
                Attachment(
                    name=usage,
                    asset_id=str(f.get("assetId") or ""),
                    version_id=str(f.get("versionId") or ""),
                    kind=note.kind,
                    note_guid=note.guid,
                    resource_type=to_int(f.get("resourceType")),
                    resource_length=to_int(f.get("resourceLength")),
                    hash=str(f.get("hash") or f.get("fileHash") or ""),
                    is_original="_original." in usage,
                    raw=f,
                )
            )
        return out

    def iter_notes_with_detail(self, notes: list[Note]) -> Iterator[Note]:
        """依次拉取每条笔记的详情。

        单条失败时把原因写进 ``note.detail_error`` 并继续，由调用方决定跳过该条，
        避免产出一堆「标题正确、正文为空」的假笔记。
        """
        total = len(notes)
        for idx, note in enumerate(notes, start=1):
            try:
                self.fetch_note_detail(note)
            except HuaweiCloudError as exc:
                note.detail_error = str(exc)
                logger.error("拉取笔记 %s 详情失败：%s", note.guid, exc)
            except Exception as exc:  # noqa: BLE001
                # 单条解析异常不应中断整批备份
                note.detail_error = f"{type(exc).__name__}: {exc}"
                logger.exception("拉取笔记 %s 详情时发生未预期错误。", note.guid)
            logger.info("[%d/%d] %s", idx, total, note.display_title)
            yield note
            self._sleep()

    # ------------------------------------------------------------------ #
    # 附件下载
    # ------------------------------------------------------------------ #
    def _download_url(self, att: Attachment) -> str:
        path = DOWNLOAD_PATH_TMPL.format(
            kind=att.kind,
            note_guid=att.note_guid,
            asset_id=att.asset_id,
            version_id=att.version_id,
        )
        return DOWNLOAD_BASE + quote(path, safe="")

    # 下载请求附带的头，与网页端前端保持一致
    _DOWNLOAD_HEADERS = {
        "x-hw-client-mode": "frontend",
        "x-hw-os-brand": "Web",
    }

    def download_attachment(self, att: Attachment, dest_path: str) -> bool:
        """下载单个附件到指定路径，成功返回 True。

        先写 ``.part`` 临时文件，校验大小/哈希通过后再 ``os.replace`` 原子替换：
        网络中断会重下整个文件，磁盘写入错误直接失败，任何失败都不会在目标
        位置留下残缺文件。
        """
        if not att.downloadable:
            self.last_download_error = "附件缺少 assetId/versionId，无法下载"
            return False
        self.last_download_error = ""
        try:
            os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
        except OSError as exc:
            self.last_download_error = f"创建附件目录失败：{exc}"
            logger.warning("创建附件目录失败（%s）：%s", dest_path, exc)
            return False

        url = self._download_url(att)
        part = dest_path + ".part"
        last_error: Any = None

        for attempt in range(1, self.MAX_RETRIES + 1):
            resp = None
            headers = dict(self._DOWNLOAD_HEADERS)
            headers["x-hw-trace-id"] = self._trace_id()
            try:
                resp = self.session.get(
                    url, headers=headers, timeout=self.timeout, stream=True
                )
                status = resp.status_code
                if status == 403:
                    self.last_download_error = "HTTP 403（登录态可能已失效）"
                    self._warn_403_once()
                    return False
                if status in self.RETRY_STATUS:
                    last_error = f"HTTP {status}"
                elif status >= 400:
                    self.last_download_error = f"HTTP {status}"
                    logger.warning("下载附件 %s 失败：HTTP %s", att.name, status)
                    return False
                else:
                    self._stream_to_file(resp, part)
                    problem = self._verify_file(part, att)
                    if problem:
                        last_error = problem
                        self._remove_partial(part)
                    else:
                        os.replace(part, dest_path)
                        att.local_path = dest_path
                        return True
            except requests.RequestException as exc:
                # 下载过程中断（ChunkedEncodingError / ConnectionError / Timeout）
                last_error = exc
                self._remove_partial(part)
            except OSError as exc:
                # 磁盘写入错误：重试没有意义
                self.last_download_error = f"写入失败：{exc}"
                logger.warning("写入附件 %s 失败（磁盘）：%s", att.name, exc)
                self._remove_partial(part)
                return False
            finally:
                if resp is not None:
                    resp.close()

            if attempt < self.MAX_RETRIES:
                delay = self._retry_delay(None, attempt)
                logger.warning(
                    "下载附件 %s 失败（%s），%.0fs 后重试（%d/%d）。",
                    att.name, last_error, delay, attempt, self.MAX_RETRIES,
                )
                time.sleep(delay)

        self.last_download_error = f"已重试 {self.MAX_RETRIES} 次：{last_error}"
        logger.warning("下载附件 %s 失败，已重试 %d 次：%s", att.name, self.MAX_RETRIES, last_error)
        return False

    @staticmethod
    def _stream_to_file(resp: Any, path: str) -> None:
        """把响应体写进临时文件；网络异常原样抛出，磁盘异常按 OSError 抛出。"""
        with open(path, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=8192):
                if chunk:
                    fh.write(chunk)

    @classmethod
    def _verify_file(cls, path: str, att: Attachment) -> str:
        """校验下载结果；通过返回空串，否则返回失败原因。"""
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            return f"无法读取临时文件：{exc}"
        if att.resource_length > 0 and size != att.resource_length:
            return f"大小不符（期望 {att.resource_length}，实际 {size}）"
        if att.hash:
            expected = cls._norm_hash(att.hash)
            try:
                actual = cls._file_hash(path, att.hash)
            except OSError as exc:
                return f"计算哈希失败：{exc}"
            if expected and actual != expected:
                return f"哈希不符（期望 {expected[:12]}…，实际 {actual[:12]}…）"
        return ""

    @staticmethod
    def _norm_hash(raw: str) -> str:
        value = str(raw).strip().lower()
        for prefix in ("sha256:", "sha1:", "md5:"):
            if value.startswith(prefix):
                return value[len(prefix):].strip()
        return value

    @staticmethod
    def _hash_algo(raw: str) -> str:
        value = str(raw).strip().lower()
        for algo in ("md5", "sha1", "sha256"):
            if value.startswith(f"{algo}:"):
                return algo
        return {32: "md5", 40: "sha1", 64: "sha256"}.get(len(value), "sha256")

    @classmethod
    def _file_hash(cls, path: str, raw: str) -> str:
        digest = hashlib.new(cls._hash_algo(raw))
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _remove_partial(path: str) -> None:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    def _warn_403_once(self) -> None:
        """403 只在本次备份里提示一次，避免刷屏（按实例计数，不跨实例共享）。"""
        if self._warned_403:
            logger.debug("下载附件再次遇到 403，已忽略后续同类提示。")
            return
        self._warned_403 = True
        logger.warning(
            "下载图片 403 Forbidden：登录会话可能已过期（图片下载的令牌服务校验较严）。\n"
            "  → 请重新登录 cloud.huawei.com，复制最新的完整 Cookie 存成 cookie.txt，\n"
            "    再运行 python -m huawei_memo_backup --cookie-file cookie.txt"
        )
