"""客户端测试：重试用尽、Retry-After、业务码、Cookie 装载、分页探测。

全部使用假 session，不产生任何网络请求。
"""

import json
import os
import tempfile
import unittest

import requests

from huawei_memo_backup import client as client_module
from huawei_memo_backup.client import (
    LIST_URL,
    HuaweiCloudClient,
    HuaweiCloudError,
)
from huawei_memo_backup.models import Attachment

from .helpers import read_bytes


class FakeResponse:
    def __init__(self, status_code, body=b"", headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.closed = False

    @property
    def text(self):
        return self._body.decode("utf-8")

    def json(self):
        return json.loads(self._body)

    def iter_content(self, chunk_size=8192):
        yield self._body

    def close(self):
        self.closed = True


class BrokenStreamResponse(FakeResponse):
    """先吐一部分内容，再模拟连接中断（ChunkedEncodingError）。"""

    def __init__(self, body=b"12"):
        super().__init__(200, body)
    def iter_content(self, chunk_size=8192):
        yield self._body
        raise requests.exceptions.ChunkedEncodingError("connection broken")


class FakeSession:
    def __init__(self, plan):
        self.plan = list(plan)
        self.calls = 0

    def request(self, method, url, **kwargs):
        self.calls += 1
        step = self.plan.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


def make_client(plan):
    client = HuaweiCloudClient("JSESSIONID=abc")
    client.session = FakeSession(plan)
    return client


class ClientTestBase(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        self._orig_sleep = client_module.time.sleep
        client_module.time.sleep = lambda s: self.sleeps.append(s)

    def tearDown(self):
        client_module.time.sleep = self._orig_sleep


class TestRequestRetry(ClientTestBase):
    OK = b'{"Result":{"code":0},"rspInfo":{"noteList":[]}}'

    def test_retries_then_succeeds(self):
        client = make_client([requests.ConnectionError("boom"), requests.Timeout("slow"), FakeResponse(200, self.OK)])
        data = client._post_json(LIST_URL, {})
        self.assertEqual(data["Result"]["code"], 0)
        self.assertEqual(self.sleeps, [1, 2])

    def test_raises_after_retries_exhausted(self):
        client = make_client([FakeResponse(503), FakeResponse(502), FakeResponse(500)])
        with self.assertRaises(HuaweiCloudError):
            client._post_json(LIST_URL, {})
        self.assertEqual(client.session.calls, 3)

    def test_honours_retry_after(self):
        client = make_client([FakeResponse(429, headers={"Retry-After": "7"}), FakeResponse(200, self.OK)])
        client._post_json(LIST_URL, {})
        self.assertEqual(self.sleeps, [7.0])

    def test_client_error_not_retried(self):
        client = make_client([FakeResponse(400, b"bad")])
        with self.assertRaises(HuaweiCloudError):
            client._post_json(LIST_URL, {})
        self.assertEqual(client.session.calls, 1)

    def test_business_code_error(self):
        client = make_client([FakeResponse(200, b'{"Result":{"code":1001,"desc":"expired"}}')])
        with self.assertRaises(HuaweiCloudError):
            client._post_json(LIST_URL, {})

    def test_null_desc_does_not_crash(self):
        client = make_client([FakeResponse(200, b'{"Result":{"code":0,"desc":null},"rspInfo":{}}')])
        self.assertEqual(client._post_json(LIST_URL, {})["Result"]["desc"], None)

    def test_success_code_with_success_word_still_checked(self):
        client = make_client([FakeResponse(200, b'{"Result":{"code":500,"desc":"not success"}}')])
        with self.assertRaises(HuaweiCloudError):
            client._post_json(LIST_URL, {})


class TestPaginationProbe(unittest.TestCase):
    def test_absent_fields_mean_single_page(self):
        self.assertEqual(HuaweiCloudClient._next_cursor({"noteList": []}, {"startCursor": "A"}), "")

    def test_next_cursor(self):
        self.assertEqual(HuaweiCloudClient._next_cursor({"nextCursor": "B2"}, {}), "B2")

    def test_has_more_with_cursor(self):
        self.assertEqual(HuaweiCloudClient._next_cursor({"hasMore": "true", "cursor": "C3"}, {}), "C3")

    def test_has_more_false(self):
        self.assertEqual(HuaweiCloudClient._next_cursor({"hasMore": "false"}, {}), "")


class TestCookieLoading(unittest.TestCase):
    def test_cookie_split_and_bom(self):
        client = HuaweiCloudClient("\ufeffJSESSIONID=abc; token = xyz ; broken")
        jar = {c.name: c.value for c in client.session.cookies}
        self.assertEqual(jar["JSESSIONID"], "abc")
        self.assertEqual(jar["token"], "xyz")
        self.assertNotIn("\ufeffJSESSIONID", jar)

    def test_empty_cookie_rejected(self):
        with self.assertRaises(ValueError):
            HuaweiCloudClient("   ")


class TestDownload(ClientTestBase):
    def _attachment(self):
        return Attachment(
            name="a.jpg", asset_id="1", version_id="1",
            kind="newnote", note_guid="g", resource_length=5,
        )

    def test_retry_then_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "a.jpg")
            att = self._attachment()
            client = make_client([FakeResponse(500), FakeResponse(200, b"12345")])
            self.assertTrue(client.download_attachment(att, dest))
            self.assertEqual(read_bytes(dest), b"12345")
            self.assertEqual(att.local_path, dest)

    def test_403_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "a.jpg")
            client = make_client([FakeResponse(403)])
            self.assertFalse(client.download_attachment(self._attachment(), dest))
            self.assertEqual(client.session.calls, 1)
            self.assertFalse(os.path.exists(dest))

    def test_write_failure_leaves_no_file(self):
        client = make_client([FakeResponse(200, b"12345")])
        with tempfile.TemporaryDirectory() as tmp:
            blocker = os.path.join(tmp, "blocker")
            open(blocker, "w").close()
            dest = os.path.join(blocker, "a.jpg")  # 父路径是文件，必然创建/写入失败
            self.assertFalse(client.download_attachment(self._attachment(), dest))
            self.assertFalse(os.path.exists(dest))

    def test_stream_interruption_retries_whole_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "a.jpg")
            client = make_client([BrokenStreamResponse(), FakeResponse(200, b"12345")])
            self.assertTrue(client.download_attachment(self._attachment(), dest))
            self.assertEqual(read_bytes(dest), b"12345")
            self.assertEqual(client.session.calls, 2, "流中断后应重新发起下载")
            self.assertFalse(os.path.exists(dest + ".part"), "不应留下 .part 临时文件")

    def test_hash_mismatch_is_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "a.jpg")
            att = self._attachment()
            att.hash = "0" * 64  # 与内容不符的 sha256
            client = make_client([FakeResponse(200, b"12345")] * 3)
            self.assertFalse(client.download_attachment(att, dest))
            self.assertFalse(os.path.exists(dest))
            self.assertIn("哈希", client.last_download_error)

    def test_reported_error_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "a.jpg")
            client = make_client([FakeResponse(404)])
            self.assertFalse(client.download_attachment(self._attachment(), dest))
            self.assertIn("404", client.last_download_error)

    def test_not_downloadable(self):
        client = make_client([])
        self.assertFalse(client.download_attachment(Attachment(name="x.jpg"), "x.jpg"))


if __name__ == "__main__":
    unittest.main()
