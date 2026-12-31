"""驗證 Hermes 啟動所依賴的 bot 健康探針，不實際啟動容器。

守的底線：啟動檢查交給 bot 執行，讓工具能先回應探測。bot 不健康就失敗，且不查工具端點；沒設工具金鑰時只查 bot。
工具已啟用時，只接受未帶憑證的請求收到 401，確認端點已上線且要求驗證。
直接執行 Compose 內嵌的探針，用假的 HTTP 回應核對退出碼與請求。

同檔另有瀏覽器備援那張網路的接法（`BrowserNetworkTests`），守的底線：search-mcp 擋那段子網裡閘道以外的來源，
Compose 寫死的子網與閘道要跟程式的設定一樣（放行的閘道是主機連進來時看到的來源，寫錯會把主機擋在外面或把容器
放進來）；那張網路上只有瀏覽器與 search-mcp。只讀檔案，不碰 docker。
"""

import ipaddress
import os
from pathlib import Path
import re
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError


ROOT = Path(__file__).resolve().parents[2]


def compose_block(text, section, name):
    """Compose 檔裡 `section`（services、networks）底下 `name` 那一段的原文。"""
    top = re.search(rf"^{section}:\n(.*?)(?=^\S|\Z)", text, re.M | re.S)
    block = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  \S|\Z)", top[1] if top else "", re.M | re.S)
    if block is None:
        raise AssertionError(f"找不到 {section} 的 {name}")
    return block[1]


def service_networks(text, name):
    """那個服務接了哪幾張網路（清單或對照表兩種寫法都認）→ {網路: 那張網路底下的設定原文}。"""
    block = re.search(r"^    networks:\n((?:^(?: {6}.*)?\n)+)", compose_block(text, "services", name), re.M)
    if block is None:
        return {}
    found, current = {}, None
    for line in block[1].splitlines():
        entry = re.match(r"^ {6}(?:- )?([\w-]+)(?::.*)?$", line)
        if entry and not line.strip().startswith("#"):
            current = entry[1]
            found[current] = ""
        elif current is not None and line.startswith(" " * 8):
            found[current] += line.strip() + "\n"
    return found


class BrowserNetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compose = (ROOT / "docker-compose.yaml").read_text(encoding="utf-8")
        cls.settings = (ROOT / "src" / "sys_settings" / "search_settings.py").read_text(encoding="utf-8")
        cls.services = re.findall(r"^  ([\w-]+):\n", re.search(r"^services:\n(.*?)(?=^\S|\Z)", cls.compose,
                                                               re.M | re.S)[1], re.M)

    def setting(self, name):
        """`SearchSettings` 那個欄位預設值裡的每個字串。"""
        found = re.search(rf"^    {name}: tuple\[str, \.\.\.\] = \((.*)\)$", self.settings, re.M)
        self.assertIsNotNone(found, f"找不到 SearchSettings.{name} 的預設值")
        return re.findall(r'"([^"]+)"', found[1])

    def test_the_subnet_and_gateway_search_mcp_goes_by_are_the_ones_compose_gives_the_browser_network(self):
        network = compose_block(self.compose, "networks", "browser-net")
        subnets = re.findall(r"- subnet: (\S+)", network)
        gateways = re.findall(r"^\s+gateway: (\S+)", network, re.M)
        self.assertEqual(len(subnets), 1, "browser-net 的子網要寫死：自動分配的話重建網路後可能換一段，擋的就不是它了")
        self.assertEqual(len(gateways), 1, "閘道也要寫死：放行的就是這個位址")
        self.assertEqual(self.setting("mcp_blocked_subnets"), subnets)
        self.assertEqual(self.setting("mcp_allowed_gateways"), gateways,
                         "放行的要剛好是那張網路的閘道：多放一個位址，分到那個位址的容器就進得來")
        self.assertIn(ipaddress.ip_address(gateways[0]), ipaddress.ip_network(subnets[0]))

    def test_only_the_browser_and_search_mcp_are_on_the_browser_network(self):
        members = {name for name in self.services if "browser-net" in service_networks(self.compose, name)}
        self.assertEqual(members, {"camofox", "search-mcp"}, "開到的網頁連得到的只有這兩個")
        self.assertEqual(set(service_networks(self.compose, "camofox")), {"browser-net"},
                         "瀏覽器不接其他網路：碰不到 bot、資料庫與 Hermes")

    def test_search_mcp_keeps_its_default_route_on_discord_net(self):
        networks = service_networks(self.compose, "search-mcp")
        self.assertEqual(set(networks), {"discord-net", "hermes-net", "browser-net"})
        self.assertIn("gw_priority: 1", networks["discord-net"], "預設路由留在 discord-net（多一層，不靠它擋）")
        self.assertNotIn("gw_priority", networks["browser-net"] + networks["hermes-net"])


class ComposeHealthcheckTests(unittest.TestCase):
    def test_bot_owns_the_startup_gate_and_receives_shutdown(self):
        """容器先跑完檢查才啟動 bot，會讓 Hermes 在此期間用完重連次數。"""
        bot = compose_block((ROOT / "docker-compose.yaml").read_text(encoding="utf-8"), "services", "discord-bot")
        self.assertIn('    command: ["python", "discord_bot.py", "--startup-gate"]', bot.splitlines())
        self.assertIn("    stop_signal: SIGINT", bot.splitlines())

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