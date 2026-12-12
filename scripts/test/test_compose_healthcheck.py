"""驗證 Hermes 啟動所依賴的 bot 健康探針，不實際啟動容器。

守的底線：bot 不健康就失敗，且不查工具端點；沒設工具金鑰時只查 bot。
工具已啟用時，只接受未帶憑證的請求收到 401，確認端點已上線且要求驗證。
直接執行 Compose 內嵌的探針，用假的 HTTP 回應核對退出碼與請求。
"""

import os
from pathlib import Path
import re
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError


class ComposeHealthcheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compose = Path(__file__).resolve().parents[2] / "docker-compose.yaml"
        match = re.search(r"^  discord-bot:\n(.*?)(?=^  \S|\Z)", compose.read_text(encoding="utf-8"), re.M | re.S)
        if match is None:
            raise AssertionError("找不到 discord-bot 服務")
        block = re.search(r"^        - -c\n        - \|\n((?:^ {10}[^\n]*\n)+)", match[1], re.M)
        if block is None:
            raise AssertionError("找不到 Compose 內嵌健康檢查")
        cls.probe = compile(textwrap.dedent(block[1]), str(compose), "exec")

    def run_probe(self, bot, mcp=None, **env):
        responses = [bot] if mcp is None else [bot, mcp]
        urlopen = Mock(side_effect=responses)
        with patch.dict(os.environ, env, clear=True), patch("urllib.request.urlopen", urlopen):
            with self.assertRaises(SystemExit) as result:
                exec(self.probe, {})
        return result.exception.code, urlopen.call_args_list

    def test_no_tools_key_only_checks_bot(self):
        code, calls = self.run_probe(SimpleNamespace(status=200))
        self.assertEqual(0, code)
        self.assertEqual([call("http://127.0.0.1:5000/health", timeout=3)], calls)

    def test_unhealthy_bot_does_not_probe_mcp(self):
        code, calls = self.run_probe(SimpleNamespace(status=503), HERMES_TOOLS_KEY="test")
        self.assertEqual(1, code)
        self.assertEqual(1, len(calls))

    def test_enabled_mcp_requires_authentication_challenge(self):
        url = "http://127.0.0.1:5199/mcp"
        for status in (200, 401, 403, 404, 405, 500, 503, None):
            with self.subTest(status=status):
                if status is None:
                    response = URLError("offline")
                elif status == 200:
                    response = SimpleNamespace(status=status)
                else:
                    response = HTTPError(url, status, "test", {}, None)
                    self.addCleanup(response.close)
                code, calls = self.run_probe(SimpleNamespace(status=200), response,
                                             HERMES_TOOLS_KEY="test", HERMES_TOOLS_PORT="5199")
                self.assertEqual(0 if status == 401 else 1, code)
                self.assertEqual(call(url, timeout=3), calls[1])