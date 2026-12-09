"""工具類別與授權（`sys_settings.tool_access`）：模型叫得到的工具各屬哪一類、各功能給各種對象哪幾個。

守的底線：
  - 工具表：search-mcp 的工具、bot 工具端點的工具、本地工具輪的工具都登記了（漏登記就紅）；類別只有三種；Hermes 那邊的
    條目名稱跟 bot 的設定一樣
  - 授權表：正式那份讀得進來；寫壞了（不是 JSON、功能／對象／類別／工具名打錯、少了 categories、多了欄位）整份不收、
    沿用上一次的好內容、同一份壞檔只記一次 warning；bot 啟動後還沒讀成功過、或檔案不見，一律不給工具；`_` 開頭的是說明
  - 狀態面板讀的問題（`table_problem`）：一律不給的兩種、讀得進來卻一個功能的列都沒有標成全擋，沿用上一次與缺了某幾個
    功能的列不算全擋，都說得出是哪裡；改好了、或故意寫空的 categories 就不報
  - 每個功能 × 對象拿到的工具跟收斂前一樣，只有乾爹串與 /askai 高階多了讀網頁與 Claude 做檔；做檔（外部付費模型）只有
    乾爹串與 /askai 高階拿得到，插話、本地 /askai、交辦研究、夜間誰都拿不到
  - 做檔工具只在交給 Hermes、給了這一輪的做檔單、這個功能的授權表有給、開關（claude_mode、claude_document_mode、
    功能自己的 sponsor_chat_mode／askai_premium_mode）開著、設定有開放的格式時才建；設定檔讀不到就不建、照常回答；
    建了就交給 Hermes（放行名單、bot 工具端點、規則都有），記在發問的人與這一串（/askai 高階是這一題的 trace_id）；
    /askai 高階的規則中間換成它自己的（公開回覆在回答底下、不能改上一份）
  - 做檔規則：前兩條與最後一條共用、中間幾條照交檔的地方換，依序編號；乾爹串那份跟拆開之前一字不差
  - 對象：群主照群主那列、沒有就照乾爹、再沒有就照所有人；夜間（system）不往下找；/askai 怎麼判斷群主與乾爹；
    交辦研究下單的是群主時照群主那列
  - 開關關掉拿不到、授權表沒給的開關開著也拿不到（/askai、高階交給 Hermes、乾爹串、插話）；關鍵字模式的網搜也照授權表
  - 情報客戶端只給 bot 自己也叫同名、而且授權表有給的（網路搜尋、讀網頁不給本地模型）
  - Hermes 對話 profile 設定的 include 聯集＝授權表給乾爹串、/askai 高階（任何對象）的聯集；`platform_toolsets.api_server`
    列的正好是 mcp_servers 的每個條目（明寫的空清單是一個工具都不給，少列的條目整組工具都沒有）。discord-bot 容器把
    `config/hermes` 唯讀掛在 /config/hermes（重建容器後才有）；找不到檔案時略過：設 `HERMES_CHAT_CONFIG` 指到那個檔，
    或在看得到 repo 根目錄的地方跑。啟動 gate 只跑 api_server 那項：include 那項連著群主熱改的授權表，對不上不擋啟動。
    執行時轉送端點另外照請求核對少了哪些（`test_llm_proxy` 的 `RelayChatToolGapTests`）
  - 轉送端點照表放行與拒絕、只記不擋在 `test_llm_proxy`（`RelayChatToolTests`、`RelayRecordToolTests`）；交辦研究、夜間
    登記的放行名單在 `test_sponsor`、`test_ambient_knowledge`

執行：
    cd src && python -m unittest test.test_tool_access -v
"""

import asyncio
import contextlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import yaml  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from commands import llm_commands as lc  # noqa: E402
from llm import mcp_server  # noqa: E402
from llm.ambient import ambient_search  # noqa: E402
from llm.retrievers.chat_search import CHAT_SEARCH_TOOL, ONE_CHANNEL_TOOL  # noqa: E402
from llm.retrievers.images.tools import HERMES_READ_TOOL, READ_TOOL, VIEW_TOOL  # noqa: E402
from llm.retrievers.intel import FETCH_TOOL, prepare_intel_session  # noqa: E402
from llm.retrievers.web.tools import WEB_SEARCH_TOOL  # noqa: E402
from llm.sponsor import research  # noqa: E402
from services.claude_documents import DOCUMENT_TOOL, DocumentRound  # noqa: E402
from sys_settings import tool_access  # noqa: E402
from sys_settings.hermes_settings import HermesSettings  # noqa: E402
from sys_settings.llm_settings import ClaudeDocuments  # noqa: E402
from sys_settings.paths import APP_ROOT  # noqa: E402
from test.test_ambient_search import NAMES, NOON, FakeIntel, FakeWeb  # noqa: E402
from test.test_askai_flow import _Harness, _interaction  # noqa: E402

TOOLS = tool_access.TOOLS
#: 收斂前各功能實際拿到的工具（只列各功能真的會用到的對象）：插話不分人、/askai 誰都一樣、高階與乾爹串只有乾爹（群主也算）
#: 進得去、交辦研究與夜間是 Hermes 預設 profile 上的 search-mcp 四個工具
_LOCAL_ASKAI = {"search", "fetch", "chat_search", "read_images", "internet_search"}
_DEFAULT_PROFILE = {"search", "fetch", "internet_search", "read_webpage"}
BEFORE = {
    ("ambient", "everyone"): {"search", "internet_search", "chat_search"},
    **{("askai", who): _LOCAL_ASKAI for who in ("owner", "sponsor", "everyone")},
    **{(feature, who): _LOCAL_ASKAI for feature in ("askai_premium", "sponsor_chat") for who in ("owner", "sponsor")},
    **{("research", who): _DEFAULT_PROFILE for who in ("owner", "sponsor")},
    ("nightly", "system"): _DEFAULT_PROFILE,
}
#: 收斂前轉送端點放行對話工作的名單（`HermesSettings.chat_tools`）
BEFORE_CHAT_WIRE = {"mcp__intel__search", "mcp__intel__fetch", "mcp__intel__internet_search",
                    "mcp__bot_chat__chat_search", "mcp__bot_images__read_images"}
#: Hermes 對話 profile 的功能（`HermesSettings.chat_profile` 上跑的）
CHAT_PROFILE_FEATURES = ("askai_premium", "sponsor_chat")


class _TableFile:
    """把授權表換成暫存檔：每個測試一個新路徑（熱讀照路徑快取），寫入時把修改時間往後推，熱讀一定看得到改了。"""

    def __init__(self, test: unittest.TestCase):
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "tool_access.json"
        self._mtime = 1_700_000_000 * 10**9
        for patch in (mock.patch.object(tool_access, "TOOL_ACCESS_PATH", self.path),
                      mock.patch.object(tool_access, "_reported_mtime", None),
                      mock.patch.object(tool_access, "_missing_warned", False)):
            patch.start()
            test.addCleanup(patch.stop)

    def write(self, data) -> None:
        self.path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self._mtime += 10**9
        os.utime(self.path, ns=(self._mtime, self._mtime))


def _row(*categories, exclude=()):
    return {"categories": list(categories), "except": list(exclude)}


class ToolTableTests(unittest.IsolatedAsyncioTestCase):
    def test_every_tool_has_one_of_the_three_categories_and_a_label(self):
        self.assertEqual(("local", "network", "paid_model"), tool_access.CATEGORIES)
        for name, tool in TOOLS.items():
            with self.subTest(tool=name):
                self.assertEqual(name, tool.name)
                self.assertIn(tool.category, tool_access.CATEGORIES)
                self.assertTrue(tool.label.strip())
        self.assertEqual({"search", "fetch", "chat_search", "read_images"},
                         {n for n, t in TOOLS.items() if t.category == "local"})
        self.assertEqual({"internet_search", "read_webpage"}, {n for n, t in TOOLS.items() if t.category == "network"})
        self.assertEqual({"make_document"}, {n for n, t in TOOLS.items() if t.category == "paid_model"})

    async def test_every_search_mcp_tool_is_registered_under_its_entry(self):
        listed = {tool.name for tool in await mcp_server.server.list_tools()}
        search_mcp = HermesSettings().search_mcp_server
        self.assertEqual(listed, {name for name, tool in TOOLS.items() if tool.server == search_mcp},
                         "search-mcp 加了工具就要在工具表登記類別")

    def test_the_bot_tool_endpoint_tools_are_registered_under_the_bot_entries(self):
        settings = HermesSettings()
        for declaration in (CHAT_SEARCH_TOOL, HERMES_READ_TOOL, DOCUMENT_TOOL):     # discord_bot 交給 HermesTools 的那三個
            tool = TOOLS[declaration["function"]["name"]]
            self.assertIn(tool.server, settings.tools_mcp_servers)
        self.assertEqual({settings.search_mcp_server, *settings.tools_mcp_servers}, {t.server for t in TOOLS.values()})

    def test_every_tool_of_the_bots_own_tool_loop_is_registered(self):
        local = tool_access.local_names(TOOLS)
        for name in (WEB_SEARCH_TOOL["function"]["name"], CHAT_SEARCH_TOOL["function"]["name"],
                     ONE_CHANNEL_TOOL["function"]["name"], READ_TOOL, VIEW_TOOL, FETCH_TOOL, "search"):
            self.assertIn(name, local)

    def test_wire_names(self):
        self.assertEqual("mcp__intel__read_webpage", tool_access.wire_name("read_webpage"))
        self.assertEqual("mcp__bot_images__read_images", tool_access.wire_name("read_images"))
        self.assertIsNone(tool_access.wire_name("memory"))
        self.assertEqual(frozenset({"mcp__intel__search"}), tool_access.wire_names(["search", "memory"]))
        self.assertEqual(len(TOOLS), len(tool_access.all_wire_names()))


class TableFileTests(unittest.TestCase):
    """授權表的格式與熱讀。"""

    def setUp(self):
        self.table = _TableFile(self)

    def test_the_real_file_loads_with_every_feature(self):
        real = tool_access._parse((APP_ROOT / "settings" / "tool_access.json").read_text(encoding="utf-8"))
        self.assertEqual(set(tool_access.FEATURES), set(real))

    def test_a_change_takes_effect_on_the_next_read(self):
        self.table.write({"askai": {"everyone": _row("local")}})
        self.assertEqual({"search", "fetch", "chat_search", "read_images"}, tool_access.allowed_tools("askai", "everyone"))
        self.table.write({"askai": {"everyone": _row("local", "network", exclude=["read_images"])}})
        self.assertEqual({"search", "fetch", "chat_search", "internet_search", "read_webpage"},
                         tool_access.allowed_tools("askai", "everyone"))

    def test_a_broken_file_keeps_the_last_good_one_and_warns_once(self):
        self.table.write({"askai": {"everyone": _row("local")}})
        good = tool_access.allowed_tools("askai", "everyone")
        self.table.write('{"askai": ')
        with self.assertLogs(tool_access.logger, "WARNING") as logs:
            self.assertEqual(good, tool_access.allowed_tools("askai", "everyone"))
            self.assertEqual(good, tool_access.allowed_tools("askai", "everyone"))
        self.assertEqual(1, len(logs.output), "同一份壞檔只記一次")
        self.assertIn("沿用上一次", logs.output[0])

    def test_any_mistake_rejects_the_whole_file(self):
        good = {"askai": {"everyone": _row("local")}, "ambient": {"everyone": _row("network")}}
        mistakes = {
            "不認得的功能": {**good, "askai2": {"everyone": _row("local")}},
            "不認得的對象": {**good, "askai": {"everybody": _row("local")}},
            "不認得的類別": {**good, "askai": {"everyone": _row("local", "cloud")}},
            "不認得的工具": {**good, "askai": {"everyone": _row("local", exclude=["read_image"])}},
            "少了 categories": {**good, "askai": {"everyone": {"except": []}}},
            "多了欄位": {**good, "askai": {"everyone": {**_row("local"), "only": ["search"]}}},
            "類別不是清單": {**good, "askai": {"everyone": {"categories": "local"}}},
            "列不是物件": {**good, "askai": ["local"]},
            "最外層不是物件": [good],
        }
        for label, data in mistakes.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    tool_access._parse(json.dumps(data, ensure_ascii=False))
        self.table.write(good)
        self.assertEqual({"internet_search", "read_webpage"}, tool_access.allowed_tools("ambient", "everyone"))
        self.table.write(mistakes["不認得的工具"])
        with self.assertLogs(tool_access.logger, "WARNING"):
            self.assertEqual({"internet_search", "read_webpage"}, tool_access.allowed_tools("ambient", "everyone"),
                             "壞的是 askai 那列，ambient 也照上一次：整份不收")

    def test_notes_are_ignored_at_every_level(self):
        self.table.write({"_說明": "x", "askai": {"_說明": "y", "everyone": {**_row("network"), "_說明": "z"}}})
        self.assertEqual({"internet_search", "read_webpage"}, tool_access.allowed_tools("askai", "everyone"))

    def test_never_read_or_missing_gives_no_tools(self):
        with self.assertLogs(tool_access.logger, "WARNING") as logs:
            self.assertEqual(frozenset(), tool_access.allowed_tools("askai", "everyone"))
            self.assertEqual(frozenset(), tool_access.allowed_tools("askai", "everyone"))
        self.assertEqual(1, len(logs.output), "檔案不見只記一次")
        self.table.write("不是 JSON")
        with self.assertLogs(tool_access.logger, "WARNING"):
            self.assertEqual(frozenset(), tool_access.allowed_tools("askai", "everyone"), "啟動後還沒讀成功過：一律不給")

    def test_unknown_feature_or_audience_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            tool_access.allowed_tools("askai_pro", "everyone")
        with self.assertRaises(ValueError):
            tool_access.allowed_tools("askai", "admin")


class TableProblemTests(unittest.TestCase):
    """狀態面板讀的授權表問題：一律不給（檔案不見、啟動後還沒讀成功過）、沿用上一次、缺了功能的列，各自講得出是哪個。"""

    def setUp(self):
        self.table = _TableFile(self)
        self.full = {feature: {"system" if feature == "nightly" else "everyone": _row("local")}
                     for feature in tool_access.FEATURES}

    def test_the_real_file_has_no_problem(self):
        self.table.write((APP_ROOT / "settings" / "tool_access.json").read_text(encoding="utf-8"))
        self.assertIsNone(tool_access.table_problem())

    def test_a_missing_file_denies_everything(self):
        with self.assertLogs(tool_access.logger, "WARNING"):
            problem = tool_access.table_problem()
        self.assertTrue(problem.denies_all)
        self.assertIn("找不到", problem.text)

    def test_broken_since_start_denies_everything_and_says_why(self):
        self.table.write({**self.full, "askai2": {"everyone": _row("local")}})
        with self.assertLogs(tool_access.logger, "WARNING"):
            problem = tool_access.table_problem()
        self.assertTrue(problem.denies_all)
        self.assertIn("還沒讀成功過", problem.text)
        self.assertIn("askai2", problem.text, "看詳細要知道是哪裡寫壞")

    def test_broken_after_a_good_read_keeps_the_last_one_and_clears_when_fixed(self):
        self.table.write(self.full)
        self.assertIsNone(tool_access.table_problem())
        self.table.write({**self.full, "askai": {"everyone": _row("local", exclude=["read_image"])}})
        with self.assertLogs(tool_access.logger, "WARNING"):
            problem = tool_access.table_problem()
        self.assertFalse(problem.denies_all)
        self.assertIn("沿用上一次", problem.text)
        self.assertIn("read_image", problem.text)
        self.table.write(self.full)
        self.assertIsNone(tool_access.table_problem(), "改好了就不報")

    def test_a_feature_without_rows_is_named(self):
        self.table.write({**{k: v for k, v in self.full.items() if k != "sponsor_chat"}, "ambient": {}})
        problem = tool_access.table_problem()
        self.assertFalse(problem.denies_all, "別的功能照常給")
        self.assertIn("ambient", problem.text)
        self.assertIn("sponsor_chat", problem.text)
        self.assertNotIn("askai_premium", problem.text)
        self.table.write({**self.full, "ambient": {"everyone": _row()}})
        self.assertIsNone(tool_access.table_problem(), "寫一列空的 categories＝故意關掉，不報")

    def test_a_table_without_any_feature_rows_denies_everything(self):
        for data in ({}, {"_說明": "只剩說明"}):
            self.table.write(data)
            problem = tool_access.table_problem()
            self.assertTrue(problem.denies_all, f"{data}：讀得進來，但每個功能都拿不到工具")
            self.assertIn("一個功能的列都沒有", problem.text)
            self.assertEqual(frozenset(), tool_access.allowed_tools("askai", "everyone"))


class CurrentBehaviorTests(unittest.TestCase):
    """正式的授權表：每個功能 × 對象拿到的跟收斂前一樣，只有乾爹串與 /askai 高階多了讀網頁與做檔。"""

    def test_each_feature_and_audience_gets_what_it_got_before_plus_read_webpage_for_the_chat_profile(self):
        for (feature, who), before in BEFORE.items():
            with self.subTest(feature=feature, audience=who):
                added = {"read_webpage", "make_document"} if feature in CHAT_PROFILE_FEATURES else set()
                self.assertEqual(before | added, set(tool_access.allowed_tools(feature, who)))

    def test_only_the_chat_profile_features_get_the_paid_document_tool(self):
        for feature in tool_access.FEATURES:
            for who in tool_access.AUDIENCES:
                with self.subTest(feature=feature, audience=who):
                    granted = "make_document" in tool_access.allowed_tools(feature, who)
                    self.assertEqual(feature in CHAT_PROFILE_FEATURES and who in ("owner", "sponsor"), granted)

    def test_features_only_sponsors_reach_give_everyone_else_nothing(self):
        for feature in ("askai_premium", "sponsor_chat", "research"):
            self.assertEqual(frozenset(), tool_access.allowed_tools(feature, "everyone"))
        for who in ("owner", "sponsor", "everyone"):
            self.assertEqual(frozenset(), tool_access.allowed_tools("nightly", who), "夜間只有 system 那列")

    def test_the_chat_profile_gets_the_old_relay_list_plus_read_webpage(self):
        union = set()
        for feature in CHAT_PROFILE_FEATURES:
            for who in tool_access.AUDIENCES:
                union |= tool_access.wire_names(tool_access.allowed_tools(feature, who))
        self.assertEqual(BEFORE_CHAT_WIRE | {"mcp__intel__read_webpage", "mcp__bot_docs__make_document"}, union)


class AudienceTests(unittest.TestCase):
    def setUp(self):
        self.table = _TableFile(self)
        self.table.write({
            "askai": {"everyone": _row("local"), "owner": _row("local", "network")},
            "research": {"sponsor": _row("local"), "owner": _row("local", "network", exclude=["read_webpage"])},
            "nightly": {"everyone": _row("local")},
        })

    def test_owner_then_sponsor_then_everyone_and_system_does_not_fall_back(self):
        self.assertEqual(("owner", "sponsor", "everyone"),
                         (tool_access.audience(owner=True, sponsor=True), tool_access.audience(owner=False, sponsor=True),
                          tool_access.audience(owner=False, sponsor=False)))
        local = {"search", "fetch", "chat_search", "read_images"}
        self.assertEqual(local | {"internet_search", "read_webpage"}, tool_access.allowed_tools("askai", "owner"))
        self.assertEqual(local, tool_access.allowed_tools("askai", "sponsor"), "沒寫乾爹那列照所有人")
        self.assertEqual(local, tool_access.allowed_tools("askai", "everyone"))
        self.assertEqual(local, tool_access.allowed_tools("research", "sponsor"))
        self.assertEqual(frozenset(), tool_access.allowed_tools("research", "everyone"))
        self.assertEqual(frozenset(), tool_access.allowed_tools("nightly", "system"), "夜間不往所有人那列找")

    def test_askai_tells_the_owner_sponsors_and_everyone_apart(self):
        owner = SimpleNamespace(id=42, boosting=True)
        sponsor = SimpleNamespace(id=7, boosting=True)
        member = SimpleNamespace(id=8, boosting=False)
        with mock.patch.dict(os.environ, {"OWNER_ID": "42"}), \
                mock.patch.object(lc, "is_sponsor", lambda user: user.boosting):
            self.assertEqual(["owner", "sponsor", "everyone"], [lc._tool_audience(u) for u in (owner, sponsor, member)])
        with mock.patch.dict(os.environ, {"OWNER_ID": "0"}), mock.patch.object(lc, "is_sponsor", lambda user: False):
            self.assertEqual("everyone", lc._tool_audience(SimpleNamespace(id=0)), "沒設群主時誰都不是群主")

    def test_research_ordered_by_the_owner_uses_the_owner_row(self):
        with mock.patch.dict(os.environ, {"OWNER_ID": "42"}):
            self.assertEqual({"mcp__intel__search", "mcp__intel__fetch", "mcp__intel__internet_search",
                              "mcp__bot_chat__chat_search", "mcp__bot_images__read_images"}, research.research_tools("42"))
            self.assertEqual(tool_access.wire_names({"search", "fetch", "chat_search", "read_images"}),
                             research.research_tools("7"))


class AskaiSwitchTests(unittest.IsolatedAsyncioTestCase):
    """/askai、高階、乾爹串：拿到的＝授權表給的 ∩ 開關開著的。"""

    def harness(self, *, on: bool):
        h = _Harness(web_mode="tool" if on else "off", intel_mode="on" if on else "off", chat_mode="on" if on else "off",
                     image_mode="on" if on else "off")
        stack = contextlib.ExitStack()
        for patch in h.patches():
            stack.enter_context(patch)
        self.addCleanup(stack.close)

        async def available_ocr():
            return None
        h.cog._document_images = SimpleNamespace(reader=SimpleNamespace(available_ocr=available_ocr))
        return h

    async def tools(self, h, *, model="主模型", **kwargs):
        interaction = _interaction()
        return await h.cog.askai_tools(guild=interaction.guild, user=interaction.user, model=model, trace_id="t1", **kwargs)

    @staticmethod
    def offered(tools):
        return {"intel": tools.intel_mode == "on", "web": tools.web is not None, "chat": tools.chat is not None,
                "image": tools.image_session is not None}

    async def test_with_everything_switched_on_each_feature_gets_its_row(self):
        h = self.harness(on=True)
        local = await self.tools(h)
        self.assertEqual(tool_access.allowed_tools("askai", "sponsor"), local.allowed)
        self.assertEqual(dict(intel=True, web=True, chat=True, image=True), self.offered(local))
        premium = await self.tools(h, model="claude-opus-5-5")
        self.assertEqual(tool_access.allowed_tools("askai_premium", "sponsor"), premium.allowed)
        self.assertEqual(tool_access.wire_names(premium.allowed - {"make_document"}), lc.hermes_tool_plan(premium).allowed,
                         "高階交給 Hermes 的就是授權表給的（含讀網頁）；做檔要給了這一題的做檔單才有")
        thread = await self.tools(h, model="claude-opus-5-5", feature="sponsor_chat")
        self.assertEqual(tool_access.allowed_tools("sponsor_chat", "sponsor"), thread.allowed)

    async def test_switched_off_tools_are_not_given_even_when_the_table_gives_them(self):
        h = self.harness(on=False)
        for model in ("主模型", "claude-opus-5-5"):
            with self.subTest(model=model):
                tools = await self.tools(h, model=model)
                self.assertEqual(dict(intel=False, web=False, chat=False, image=False), self.offered(tools))
                plan = lc.hermes_tool_plan(tools)
                self.assertEqual((frozenset(), ""), (plan.allowed, plan.rules))

    async def test_tools_the_table_does_not_give_are_not_given_even_when_switched_on(self):
        table = _TableFile(self)
        table.write({"askai": {"everyone": _row("local", exclude=["chat_search", "read_images"])},
                     "askai_premium": {"sponsor": _row("local", "network", exclude=["read_webpage", "fetch"])},
                     "sponsor_chat": {"sponsor": _row("network")}})
        h = self.harness(on=True)
        h.audience = "everyone"
        local = await self.tools(h)
        self.assertEqual(dict(intel=True, web=False, chat=False, image=False), self.offered(local))
        h.audience = "sponsor"
        plan = lc.hermes_tool_plan(await self.tools(h, model="claude-opus-5-5"))
        self.assertEqual({"mcp__intel__search", "mcp__intel__internet_search", "mcp__bot_chat__chat_search",
                          "mcp__bot_images__read_images"}, set(plan.allowed))
        self.assertNotIn("【讀網頁】", plan.rules)
        self.assertNotIn("fetch＝", plan.rules)
        thread = await self.tools(h, model="claude-opus-5-5", feature="sponsor_chat")
        self.assertEqual(dict(intel=False, web=True, chat=False, image=False), self.offered(thread))
        self.assertEqual({"mcp__intel__internet_search", "mcp__intel__read_webpage"}, set(lc.hermes_tool_plan(thread).allowed))

    async def test_the_document_tool_only_for_sponsor_threads_handed_to_hermes_with_its_switches_on(self):
        h = self.harness(on=True)
        h.switch.claude_document_mode = h.switch.claude_mode = "on"
        orders = object()
        settings = [ClaudeDocuments()]
        self.enterContext(mock.patch.object(lc, "get_document_orders", lambda: orders))
        self.enterContext(mock.patch.object(lc, "document_settings", lambda: settings[0]))
        docs = DocumentRound(thread_id=501, reply_targets=[1003, 1002])
        thread = await self.tools(h, model="claude-opus-5-5", feature="sponsor_chat", ref="501", documents=docs)
        tool = thread.documents
        self.assertIsNotNone(tool)
        self.assertEqual(("sponsor", "claude_document", "1111", "501"),
                         (tool.charge.workspace, tool.charge.feature, tool.charge.user_id, tool.charge.ref),
                         "記在發問的乾爹、這一串（我的過往對話照 ref 算得到）")
        self.assertIs(docs, tool.round)
        self.assertIs(orders, tool.orders)
        self.assertEqual(("sponsor_chat", ("docx", "pdf", "pptx")), (tool.feature, tool.formats))
        self.assertEqual(lc.HERMES_SETTINGS.chat_budget_usd, tool.keep_usd,
                         "預扣替這一輪留一件對話工作的預算：工具回了之後 Hermes 還要送請求寫回答")
        plan = lc.hermes_tool_plan(thread)
        self.assertIn("mcp__bot_docs__make_document", plan.allowed)
        self.assertIn("make_document", plan.tool_names)
        self.assertIn("【做檔】", plan.rules)
        self.assertIn("現在能做：Word、PDF、簡報", plan.rules)
        self.assertIn("make_document＝mcp__bot_docs__make_document", plan.rules.splitlines()[-1])
        self.assertIn(DOCUMENT_TOOL, plan.runner.tools, "bot 工具端點替這件跑的那組裡有做檔（服務本身在 test_claude_documents）")
        self.assertIn("對話內容最後有上一份的原稿", tool.instructions, "乾爹串改得了上一份")
        for label, change, kwargs in (
                ("做檔關著", lambda: setattr(h.switch, "claude_document_mode", "off"), {}),
                ("線上模型關著", lambda: setattr(h.switch, "claude_mode", "off"), {}),
                ("乾爹串關著", lambda: setattr(h.switch, "sponsor_chat_mode", "off"), {}),
                ("這一輪沒給做檔單", None, {"documents": None}),
                ("本地模型", None, {"model": "主模型"}),
                ("沒有開放的格式", lambda: settings.__setitem__(0, ClaudeDocuments(sponsor_chat=())), {})):
            with self.subTest(label):
                h.switch.claude_document_mode = h.switch.claude_mode = h.switch.sponsor_chat_mode = "on"
                settings[0] = ClaudeDocuments()
                if change is not None:
                    change()
                args = dict(model="claude-opus-5-5", feature="sponsor_chat", ref="501", documents=docs)
                args.update(kwargs)
                tools = await self.tools(h, **args)
                self.assertIsNone(tools.documents)
                self.assertNotIn("mcp__bot_docs__make_document", lc.hermes_tool_plan(tools).allowed)

    async def test_askai_premium_gets_the_document_tool_with_its_own_rules(self):
        """/askai 高階（沒給 feature、交給 Hermes）照它自己那列與開關給做檔工具：記在發問的乾爹與這一題的 trace_id，
        規則中間換成 /askai 的（公開回覆在回答底下、不能改上一份）。"""
        h = self.harness(on=True)
        h.switch.claude_document_mode = h.switch.claude_mode = "on"
        orders = object()
        settings: list = [ClaudeDocuments(askai_premium=("docx", "pdf"))]

        def read_settings():
            if isinstance(settings[0], Exception):
                raise settings[0]
            return settings[0]

        self.enterContext(mock.patch.object(lc, "get_document_orders", lambda: orders))
        self.enterContext(mock.patch.object(lc, "document_settings", read_settings))
        docs = DocumentRound(thread_id=77, reply_targets=[], lock="askai:1111")
        premium = await self.tools(h, model="claude-opus-5-5", documents=docs)
        tool = premium.documents
        self.assertIsNotNone(tool)
        self.assertEqual(("askai_premium", ("docx", "pdf")), (tool.feature, tool.formats))
        self.assertEqual(("sponsor", "claude_document", "1111", "t1"),
                         (tool.charge.workspace, tool.charge.feature, tool.charge.user_id, tool.charge.ref),
                         "記在發問的乾爹、這一題的 trace_id（跟那題的對話工作同一個 ref）")
        self.assertIs(docs, tool.round)
        self.assertIs(orders, tool.orders)
        self.assertEqual(lc.HERMES_SETTINGS.chat_budget_usd, tool.keep_usd)
        self.assertEqual(lc.document_rules(("docx", "pdf"), middle=lc.ASKAI_DOC_RULES), tool.instructions)
        self.assertIn("這個頻道的人都看得到", tool.instructions)
        self.assertIn("這裡不能改上一份", tool.instructions)
        self.assertNotIn("對話內容最後有上一份的原稿", tool.instructions, "改上一份只有乾爹串有")
        plan = lc.hermes_tool_plan(premium)
        self.assertIn("mcp__bot_docs__make_document", plan.allowed)
        self.assertIn("現在能做：Word、PDF", plan.rules)
        for label, value, change, kwargs in (
                ("沒有開放的格式", ClaudeDocuments(), None, {}),
                ("設定檔讀不到", RuntimeError("讀不到設定"), None, {}),
                ("/askai 高階關著", None, lambda: setattr(h.switch, "askai_premium_mode", "off"), {}),
                ("本地模型", None, None, {"model": "主模型"})):
            with self.subTest(label):
                h.switch.askai_premium_mode = "on"
                settings[0] = value if value is not None else ClaudeDocuments(askai_premium=("docx",))
                if change is not None:
                    change()
                args = dict(model="claude-opus-5-5", documents=docs)
                args.update(kwargs)
                with contextlib.ExitStack() as stack:
                    if isinstance(value, Exception):
                        stack.enter_context(self.assertLogs(lc.logger, "WARNING"))
                    tools = await self.tools(h, **args)
                self.assertIsNone(tools.documents)
                self.assertNotIn("mcp__bot_docs__make_document", lc.hermes_tool_plan(tools).allowed)

    def test_the_sponsor_thread_gets_the_same_document_rules_as_before_they_were_split(self):
        """做檔規則拆成共用與乾爹串才有的之後，乾爹串組出來的字一個字都不變（期望值是拆開前那段原樣貼過來）。"""
        before_the_split = (
            "【做檔】\n"
            "1. 乾爹明講要檔（Word、PDF、簡報、文件、檔案）才用 make_document，不要主動做；沒講格式就做 Word。現在能做：Word；"
            "他要的不在裡面就照實說現在能做哪些。\n"
            "2. content_markdown 放完整的內容（Markdown：標題、段落、清單、表格），照對話與他的要求寫，不加沒查到的資料；要幾種格式"
            "一次給齊，一份內容只叫一次。title 是檔名用的短標題。\n"
            "3. 他要改上一份：對話內容最後有上一份的原稿，照他說的改好、整份重交；那裡寫只附了一部分或沒附上時不能整份重交，"
            "照那裡寫的跟他說。\n"
            "4. 收到「已開始做」：回答只講一兩句，說檔案做好會另外貼上來，不要把內容再貼一次。收到「做不了」：照原因跟他說，不要再叫。"
        )
        self.assertEqual(before_the_split, lc.document_rules(("docx",)))

    def test_other_middle_rules_sit_between_the_shared_ones_and_are_numbered_in_order(self):
        lines = lc.document_rules(("docx", "pdf"), middle=("中間一。", "中間二。")).splitlines()
        self.assertEqual("【做檔】", lines[0])
        self.assertEqual(["1.", "2.", "3.", "4.", "5."], [line.split(" ", 1)[0] for line in lines[1:]])
        self.assertIn("現在能做：Word、PDF；", lines[1])
        self.assertTrue(lines[2].startswith("2. content_markdown 放完整的內容"))
        self.assertEqual(["3. 中間一。", "4. 中間二。"], lines[3:5])
        self.assertTrue(lines[5].startswith("5. 收到「已開始做」"))
        self.assertNotIn("改上一份", "\n".join(lines), "改上一份只有乾爹串有")

    async def test_the_tool_loop_passes_the_table_to_the_intel_client(self):
        h = self.harness(on=True)
        tools = await self.tools(h)
        await h.cog.tool_reply(tools, question="q", claude=None, cancel_event=None, trace_id="t1", prompt="q", model="主模型")
        self.assertEqual([tools.allowed], [call["allowed"] for call in h.intel_calls])

    async def test_keyword_mode_web_search_follows_the_table(self):
        """關鍵字模式先查好塞進提示詞也是送查詢字出網：授權表沒給網路搜尋就當關著。"""
        async def searched(*args):
            return None

        with mock.patch.object(lc.switches, "current", lambda: SimpleNamespace(askai_web_search_mode="keyword")), \
                mock.patch.object(lc, "should_search", lambda q: SimpleNamespace(triggered=True, cleaned_query="q")), \
                mock.patch.object(lc, "_keyword_web_search", searched):
            denied = lc._start_web_search("台北天氣", allowed=False)
            granted = lc._start_web_search("台北天氣", allowed=True)
            await asyncio.gather(*(task for task in (denied[3], granted[3]) if task is not None))
        self.assertEqual(("off", False, None), (denied[0], denied[2], denied[3]))
        self.assertEqual(("keyword", True), (granted[0], granted[2]), "授權表有給就照開關")


class AmbientTests(unittest.IsolatedAsyncioTestCase):
    """插話：宣告哪幾個照授權表的 ambient 那列，開關照舊。"""

    def setUp(self):
        ambient_search._QUOTA.reset()
        self.addCleanup(ambient_search._QUOTA.reset)
        self.intel_allowed = []

        async def intel(**kwargs):
            self.intel_allowed.append(kwargs.get("allowed"))
            return FakeIntel()

        for patch in (mock.patch.object(ambient_search, "mode", return_value="on"),
                      mock.patch.object(ambient_search, "prepare_intel_session", intel),
                      mock.patch.object(ambient_search, "WebSearchTools", lambda **kw: FakeWeb()),
                      mock.patch.object(ambient_search.switches, "current",
                                        lambda: SimpleNamespace(ambient_chat_search_mode="on"))):
            patch.start()
            self.addCleanup(patch.stop)

    async def prepare(self):
        return await ambient_search.prepare("何意味", now=lambda: NOON, names=NAMES, chat=lambda: None)

    @staticmethod
    def names(tools):
        return [t["function"]["name"] for t in tools.tools]

    async def test_the_real_table_gives_search_web_search_and_chat_search(self):
        tools = await self.prepare()
        self.assertEqual(["search", "web_search", "chat_search"], self.names(tools))
        self.assertEqual([tool_access.allowed_tools("ambient", "everyone")], self.intel_allowed)

    async def test_the_switch_still_turns_it_off(self):
        with mock.patch.object(ambient_search, "mode", return_value="off"):
            self.assertIsNone(await self.prepare())

    async def test_what_the_table_does_not_give_is_not_declared(self):
        table = _TableFile(self)
        table.write({"ambient": {"everyone": _row("local", "network", exclude=["internet_search", "chat_search"])}})
        tools = await self.prepare()
        self.assertEqual(["search", "fetch"], self.names(tools), "這裡給了讀全文就宣告讀全文")
        table.write({"ambient": {"everyone": _row("network", exclude=["internet_search"])}})
        self.assertIsNone(await self.prepare(), "一個能用的都沒有：照原本的方式生成")
        self.assertEqual(1, len(self.intel_allowed), "沒給情報的工具就不連 search-mcp")

    def test_the_tool_set_itself_only_declares_what_it_is_given(self):
        """交進來的工具比授權表多（例：別處建好的）也只宣告授權表給的。"""
        tools = ambient_search.AmbientSearchTools(mode="on", intel=FakeIntel(), web=FakeWeb(), names=NAMES,
                                                  now=lambda: NOON, chat=lambda: None, tools=frozenset({"fetch"}))
        self.assertEqual(["fetch"], self.names(tools))
        tools = ambient_search.AmbientSearchTools(mode="on", intel=None, web=FakeWeb(), names=NAMES, now=lambda: NOON,
                                                  chat=lambda: None, tools=frozenset({"internet_search", "chat_search"}))
        self.assertEqual(["web_search", "chat_search"], self.names(tools))


class IntelClientTests(unittest.IsolatedAsyncioTestCase):
    """情報客戶端只給 bot 自己的工具輪也叫同名、而且授權表有給的。"""

    async def offered(self, allowed):
        session = await prepare_intel_session(question="q", server=mcp_server.server, allowed=allowed)
        return {tool["function"]["name"] for tool in session.tools}

    async def test_only_same_named_and_granted_tools(self):
        self.assertEqual({"search", "fetch"}, await self.offered(None))
        self.assertEqual({"search"}, await self.offered(tool_access.allowed_tools("ambient", "everyone")))
        self.assertEqual({"search", "fetch"}, await self.offered(tool_access.allowed_tools("research", "sponsor")),
                         "網路搜尋、讀網頁本地模型不用 search-mcp 的")
        self.assertEqual(set(), await self.offered(frozenset()))


def _chat_config_path():
    """Hermes 對話 profile 的設定檔：`HERMES_CHAT_CONFIG` 指定的，或 repo 根目錄的 config/hermes/chat/config.yaml。"""
    candidates = [os.environ.get("HERMES_CHAT_CONFIG"), str(Path(SRC_DIR).parent / "config" / "hermes" / "chat" / "config.yaml")]
    return next((Path(c) for c in candidates if c and Path(c).is_file()), None)


class HermesChatConfigTests(unittest.TestCase):
    """Hermes 對話 profile 看得到的工具＝授權表給乾爹串、/askai 高階的：多了轉送端點會拿掉（白佔提示詞），少了乾爹用不到。
    api_server 要明列每個 MCP 條目，沒列到的條目整組工具都不會給。"""

    def chat_config(self) -> dict:
        path = _chat_config_path()
        if path is None:
            self.skipTest("看不到 config/hermes/chat/config.yaml：discord-bot 容器要照 docker-compose.yaml 重建後才掛得進來；"
                          "在別處跑設 HERMES_CHAT_CONFIG 指到它")
        return yaml.safe_load(path.read_text(encoding="utf-8"))

    def test_the_include_lists_match_the_table(self):
        config = self.chat_config()
        included = {f"mcp__{server}__{tool}" for server, entry in (config.get("mcp_servers") or {}).items()
                    for tool in ((entry or {}).get("tools") or {}).get("include") or []}
        granted = set()
        for feature in CHAT_PROFILE_FEATURES:
            for who in tool_access.AUDIENCES:
                granted |= tool_access.wire_names(tool_access.allowed_tools(feature, who))
        self.assertEqual(granted, included)

    def test_the_api_server_toolsets_name_every_mcp_entry(self):
        config = self.chat_config()
        toolsets = (config.get("platform_toolsets") or {}).get("api_server")
        self.assertIsInstance(toolsets, list, "沒寫會改用 api_server 的整組預設，帶進轉送端點會拒絕的內建工具")
        self.assertTrue(toolsets, "明寫的空清單是一個工具都不給，連 MCP 條目也不併進來")
        self.assertEqual(set(config.get("mcp_servers") or {}), set(toolsets),
                         "沒列到的 MCP 條目整組工具都不會給；多列的不是這個檔的條目")


if __name__ == "__main__":
    unittest.main()
