"""CLI 测试：配置容错、参数优先级、退出码与配置校验。"""

import json
import os
import tempfile
import unittest
from unittest import mock

from huawei_memo_backup import cli
from huawei_memo_backup.report import BackupReport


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

    def test_invalid_json_is_cli_error(self):
        path = self.write("bad.json", "{not json")
        with self.assertRaises(cli.CliError):
            cli._load_config(path)

    def test_missing_file(self):
        with self.assertRaises(cli.CliError):
            cli._load_config(os.path.join(self.tmp, "nope.json"))

    def test_non_object_root_rejected(self):
        path = self.write("list.json", "[1, 2, 3]")
        with self.assertRaises(cli.CliError):
            cli._load_config(path)


class TestCookieFile(CliTestBase):
    def test_bom_stripped(self):
        path = self.write("cookie.txt", "JSESSIONID=abc; token=xyz", encoding="utf-8-sig")
        self.assertEqual(cli._read_cookie_from_file(path), "JSESSIONID=abc; token=xyz")

    def test_multiline_collapsed(self):
        path = self.write("cookie.txt", "JSESSIONID=abc;\n  token=xyz\n")
        self.assertEqual(cli._read_cookie_from_file(path), "JSESSIONID=abc; token=xyz")

    def test_missing_file_is_cli_error(self):
        with self.assertRaises(cli.CliError) as ctx:
            cli._read_cookie_from_file(os.path.join(self.tmp, "missing.txt"))
        self.assertIn("不存在", str(ctx.exception))

    def test_empty_file_is_cli_error(self):
        path = self.write("empty.txt", "  \n")
        with self.assertRaises(cli.CliError):
            cli._read_cookie_from_file(path)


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
        self.assertFalse(settings["include_raw"])

    def test_config_values_used_when_cli_silent(self):
        cfg = self.write("c.json", json.dumps({
            "cookie": "a=1", "output_dir": "cfg_out", "formats": ["md"],
            "request_interval": 1.5, "download_attachments": False,
            "include_todos": False, "include_raw": True,
        }))
        settings = self.resolve(["--config", cfg, "-y"])
        self.assertEqual(settings["output_dir"], "cfg_out")
        self.assertEqual(settings["formats"], ["md"])
        self.assertEqual(settings["request_interval"], 1.5)
        self.assertFalse(settings["download_attachments"])
        self.assertFalse(settings["include_todos"])
        self.assertTrue(settings["include_raw"])

    def test_no_flags_disable(self):
        settings = self.resolve(["-y", "--cookie", "a=1", "--no-attachments", "--no-todos"])
        self.assertFalse(settings["download_attachments"])
        self.assertFalse(settings["include_todos"])

    def test_invalid_formats_rejected(self):
        cfg = self.write("c.json", json.dumps({"cookie": "a=1", "formats": ["docx"]}))
        with self.assertRaises(cli.CliError):
            self.resolve(["--config", cfg, "-y"])

    def test_negative_interval_rejected(self):
        cfg = self.write("c.json", json.dumps({"cookie": "a=1", "request_interval": -1}))
        with self.assertRaises(cli.CliError):
            self.resolve(["--config", cfg, "-y"])

    def test_non_numeric_interval_rejected(self):
        cfg = self.write("c.json", json.dumps({"cookie": "a=1", "request_interval": "fast"}))
        with self.assertRaises(cli.CliError):
            self.resolve(["--config", cfg, "-y"])

    def test_non_bool_switch_rejected(self):
        cfg = self.write("c.json", json.dumps({"cookie": "a=1", "include_raw": "yes"}))
        with self.assertRaises(cli.CliError):
            self.resolve(["--config", cfg, "-y"])


class TestMain(CliTestBase):
    def _report(self, **kwargs):
        return BackupReport(output_dir=self.tmp, **kwargs)

    def test_exit_code_three_on_partial_failure(self):
        report = self._report(notes_total=2, notes_success=1, notes_failed=1)
        with mock.patch.object(cli, "run_backup", return_value=report):
            self.assertEqual(cli.main(["-y", "--cookie", "a=1", "-o", self.tmp]), 3)

    def test_exit_code_zero_on_success(self):
        report = self._report(formats_succeeded={"md": 1})
        with mock.patch.object(cli, "run_backup", return_value=report):
            self.assertEqual(cli.main(["-y", "--cookie", "a=1", "-o", self.tmp]), 0)

    def test_missing_cookie_returns_two(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cli.main(["-y"]), 2)

    def test_missing_cookie_file_returns_two(self):
        code = cli.main([
            "-y", "--cookie-file", os.path.join(self.tmp, "missing.txt"), "-o", self.tmp,
        ])
        self.assertEqual(code, 2)

    def test_auth_error_returns_two(self):
        from huawei_memo_backup.client import HuaweiCloudAuthError

        with mock.patch.object(cli, "run_backup", side_effect=HuaweiCloudAuthError("401")):
            self.assertEqual(cli.main(["-y", "--cookie", "a=1", "-o", self.tmp]), 2)

    def test_fatal_error_returns_one(self):
        with mock.patch.object(cli, "run_backup", side_effect=RuntimeError("boom")):
            self.assertEqual(cli.main(["-y", "--cookie", "a=1", "-o", self.tmp]), 1)

    def test_include_raw_flag_passed_through(self):
        report = self._report()
        with mock.patch.object(cli, "run_backup", return_value=report) as fake:
            cli.main(["-y", "--cookie", "a=1", "-o", self.tmp, "--include-raw"])
        self.assertTrue(fake.call_args.kwargs["include_raw"])


if __name__ == "__main__":
    unittest.main()
