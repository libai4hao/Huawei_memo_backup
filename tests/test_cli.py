"""CLI 测试：配置读取容错与参数优先级。"""

import json
import os
import tempfile
import unittest
from unittest import mock

from huawei_memo_backup import cli


class CliTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name, content, encoding="utf-8"):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding=encoding) as fh:
            fh.write(content)
        return path


class TestConfigLoading(CliTestBase):
    def test_plain_json(self):
        path = self.write("c.json", json.dumps({"cookie": "a=1"}))
        self.assertEqual(cli._load_config(path)["cookie"], "a=1")

    def test_bom_json(self):
        # 记事本另存为 UTF-8 会带 BOM
        path = self.write("c.json", json.dumps({"cookie": "a=1"}), encoding="utf-8-sig")
        self.assertEqual(cli._load_config(path)["cookie"], "a=1")

    def test_invalid_json_exits_cleanly(self):
        path = self.write("bad.json", "{not json")
        with self.assertRaises(SystemExit):
            cli._load_config(path)

    def test_missing_file(self):
        with self.assertRaises(SystemExit):
            cli._load_config(os.path.join(self.tmp, "nope.json"))


class TestCookieFile(CliTestBase):
    def test_bom_stripped(self):
        path = self.write("cookie.txt", "JSESSIONID=abc; token=xyz", encoding="utf-8-sig")
        self.assertEqual(cli._read_cookie_from_file(path), "JSESSIONID=abc; token=xyz")

    def test_multiline_collapsed(self):
        path = self.write("cookie.txt", "JSESSIONID=abc;\n  token=xyz\n")
        self.assertEqual(cli._read_cookie_from_file(path), "JSESSIONID=abc; token=xyz")


class TestResolveSettings(CliTestBase):
    def resolve(self, argv):
        return cli.resolve_settings(cli.build_parser().parse_args(argv))

    def test_cli_cookie_file_beats_config_cookie(self):
        cfg = self.write("c.json", json.dumps({"cookie": "FROM_CONFIG"}))
        ck = self.write("ck.txt", "FROM_CLI_FILE")
        settings = self.resolve(["--config", cfg, "--cookie-file", ck, "-y"])
        self.assertEqual(settings["cookie"], "FROM_CLI_FILE")

    def test_config_cookie_beats_env(self):
        cfg = self.write("c.json", json.dumps({"cookie": "FROM_CONFIG"}))
        with mock.patch.dict(os.environ, {"HUAWEI_CLOUD_COOKIE": "FROM_ENV"}):
            self.assertEqual(self.resolve(["--config", cfg, "-y"])["cookie"], "FROM_CONFIG")

    def test_env_used_last(self):
        with mock.patch.dict(os.environ, {"HUAWEI_CLOUD_COOKIE": "FROM_ENV"}):
            self.assertEqual(self.resolve(["-y"])["cookie"], "FROM_ENV")

    def test_explicit_default_like_values_still_win(self):
        cfg = self.write("c.json", json.dumps({
            "output_dir": "cfg_out", "request_interval": 9, "pdf_font": "cfg.ttf",
        }))
        settings = self.resolve([
            "--config", cfg, "-y",
            "-o", "output", "--interval", "0.5", "--pdf-font", "",
        ])
        self.assertEqual(settings["output_dir"], "output")
        self.assertEqual(settings["request_interval"], 0.5)
        self.assertEqual(settings["pdf_font"], "")

    def test_defaults_when_nothing_given(self):
        settings = self.resolve(["-y", "--cookie", "a=1"])
        self.assertEqual(settings["output_dir"], "output")
        self.assertEqual(settings["request_interval"], 0.5)
        self.assertEqual(settings["formats"], list(cli.SUPPORTED_FORMATS))

    def test_config_values_used_when_cli_silent(self):
        cfg = self.write("c.json", json.dumps({
            "cookie": "a=1", "output_dir": "cfg_out", "formats": ["md"],
            "request_interval": 1.5, "download_attachments": False, "include_todos": False,
        }))
        settings = self.resolve(["--config", cfg, "-y"])
        self.assertEqual(settings["output_dir"], "cfg_out")
        self.assertEqual(settings["formats"], ["md"])
        self.assertEqual(settings["request_interval"], 1.5)
        self.assertFalse(settings["download_attachments"])
        self.assertFalse(settings["include_todos"])

    def test_no_flags_disable(self):
        settings = self.resolve(["-y", "--cookie", "a=1", "--no-attachments", "--no-todos"])
        self.assertFalse(settings["download_attachments"])
        self.assertFalse(settings["include_todos"])


class TestMain(CliTestBase):
    def test_exit_code_three_on_partial_failure(self):
        fake = {
            "md": [os.path.join(self.tmp, "a.md")],
            "_failed": [os.path.join(self.tmp, "failed-notes.txt")],
        }
        with mock.patch.object(cli, "run_backup", return_value=fake):
            self.assertEqual(cli.main(["-y", "--cookie", "a=1", "-o", self.tmp]), 3)

    def test_exit_code_zero_on_success(self):
        with mock.patch.object(cli, "run_backup", return_value={"md": []}):
            self.assertEqual(cli.main(["-y", "--cookie", "a=1", "-o", self.tmp]), 0)

    def test_missing_cookie_returns_two(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cli.main(["-y"]), 2)


if __name__ == "__main__":
    unittest.main()
