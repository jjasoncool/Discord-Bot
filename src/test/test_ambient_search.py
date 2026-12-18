"""插話時先查一次（`llm.ambient.ambient_search`）：遊戲情報、網路、這個頻道的聊天紀錄，
跟判斷要不要插話在同一次生成裡。

守的底線：
  - 網路搜尋的查詢字含群友名字就擋下、不送出網；情報與聊天紀錄只查本機，不檢查名字
  - 一次插話只執行第一個呼叫（三種工具共用）；每天額度用完不宣告工具，記錄模式也扣（成本在多出來的那一輪）
  - 記錄模式只記查詢字、不真的查；on 與記錄模式的宣告和規則一字不差，切換時提示詞快取不失效
  - 聊天紀錄的宣告沒有 channel 參數：她在公開頻道回話，只查所在的頻道、不讓模型選
  - 網路搜尋改用 Claude 備援時，花費記在夜間工作區

同檔另有工具失敗與逾時、名字檢查名單的來源幾組。情報、網路、聊天紀錄的工具都是假的。
"""

import asyncio
import json
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.ambient import ambient_search  # noqa: E402
from sys_settings.llm_settings import AmbientSearchSettings  # noqa: E402

NOON = datetime(2026, 10, 17, 12, 0)


class FakeIntel:
    def __init__(self):
        self.executed = []
        self.tools = [
            {"type": "function", "function": {"name": "search", "description": "查情報", "parameters": {}}},
            {"type": "function", "function": {"name": "fetch", "description": "讀全文", "parameters": {}}},
        ]

    async def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return json.dumps({"results": [{"id": "a:1"}]})


class FakeWeb:
    def __init__(self):
        self.executed = []
        self.instructions = ""
        self.tools = [{"type": "function", "function": {"name": "web_search", "description": "查網路", "parameters": {}}}]

    async def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return json.dumps({"results": [{"title": "t"}]})


async def NAMES():
    return ["糯糯", "一野"]


class FakeChat:
    def __init__(self):
        self.executed = []

    async def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return json.dumps({"mode": "phrase", "total": 3, "speakers": []})


def _switch(chat):
    return mock.patch.object(ambient_search.switches, "current",
                             lambda: SimpleNamespace(ambient_chat_search_mode=chat, ambient_search_mode="on"))


class PrepareTests(unittest.IsolatedAsyncioTestCase):
    """準備這次插話：宣告哪幾個工具、帶哪段規則；開關、額度、情報逾時怎麼影響。"""

    def setUp(self):
        ambient_search._QUOTA.reset()
        self.addCleanup(ambient_search._QUOTA.reset)
        self.intel = FakeIntel()
        for patcher in (
            mock.patch.object(ambient_search, "mode", return_value="dry_run"),
            mock.patch.object(ambient_search, "prepare_intel_session", mock.AsyncMock(return_value=self.intel)),
            mock.patch.object(ambient_search, "WebSearchTools", lambda **kw: FakeWeb()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def prepare(self, **kw):
        return await ambient_search.prepare("這波是標準的何意味", now=lambda: NOON, names=NAMES, **kw)

    async def test_the_web_tool_asks_search_mcp_and_bills_the_claude_fallback_to_nightly_work(self):
        seen = {}

        def capture(**kw):
            seen.update(kw)
            return FakeWeb()

        with mock.patch.object(ambient_search, "WebSearchTools", capture), \
                mock.patch.object(ambient_search, "remote_web_search", lambda charge: ("remote", charge)):
            await self.prepare()
        kind, charge = seen["search"]
        self.assertEqual((kind, charge.workspace, charge.feature), ("remote", "nightly", "web_fallback"))
        self.assertNotIn("fallback", seen, "不在 bot 這個行程查，也不在這裡接備援")

    async def test_off_means_no_tools(self):
        with mock.patch.object(ambient_search, "mode", return_value="off"):
            self.assertIsNone(await self.prepare())

    async def test_record_mode_declares_intel_search_and_web_search_with_the_ambient_rules(self):
        tools = await self.prepare()
        self.assertEqual("dry_run", tools.mode)
        self.assertEqual(["search", "web_search"], [t["function"]["name"] for t in tools.tools])   # 沒有 fetch
        self.assertIn("插話", tools.instructions)                 # 插話自己的規則檔（正式路徑讀得到）
        self.assertNotIn("附引用的網址", tools.instructions)      # 不是 /askai 那份

    async def test_on_declares_the_same_tools_and_rules_as_record_mode(self):
        record_mode = await self.prepare()
        with mock.patch.object(ambient_search, "mode", return_value="on"):
            on = await self.prepare()
        self.assertEqual("on", on.mode)
        self.assertEqual(record_mode.tools, on.tools)
        self.assertEqual(record_mode.instructions, on.instructions)

    async def test_quota_exhausted_means_no_tools_today(self):
        for _ in range(AmbientSearchSettings().daily_limit):
            ambient_search._QUOTA.take(NOON)
        self.assertIsNone(await self.prepare())

    async def test_intel_taking_too_long_leaves_only_web_search(self):
        async def slow(**kwargs):
            await asyncio.sleep(1)

        with mock.patch.object(ambient_search, "prepare_intel_session", slow):
            tools = await self.prepare(settings=AmbientSearchSettings(intel_prepare_seconds=0.01))
        self.assertEqual(["web_search"], [t["function"]["name"] for t in tools.tools])


    # ── 聊天紀錄搜尋 ──
    async def test_chat_search_is_declared_when_its_switch_is_on_and_a_builder_is_given(self):
        built = []
        with _switch("on"):
            tools = await self.prepare(chat=lambda: built.append(1))
        self.assertEqual(["search", "web_search", "chat_search"], [t["function"]["name"] for t in tools.tools])
        declared = tools.tools[-1]["function"]
        self.assertNotIn("channel", declared["parameters"]["properties"], "插話只查所在的頻道，不讓模型選")
        self.assertIn("插話時的查詢規則", tools.instructions)
        self.assertIn("查這個頻道的聊天紀錄", tools.instructions)     # 同一份規則檔的兩段在正式路徑都讀得到
        self.assertLess(tools.instructions.index("插話時的查詢規則"), tools.instructions.index("查這個頻道的聊天紀錄"))
        self.assertEqual([], built, "宣告時不建工具：建它要掃整個伺服器的成員名單")

    async def test_chat_search_is_not_declared_with_its_switch_off_or_without_a_builder(self):
        with _switch("off"):
            off = await self.prepare(chat=FakeChat)
        with _switch("on"):
            no_builder = await self.prepare()
        for tools in (off, no_builder):
            self.assertEqual(["search", "web_search"], [t["function"]["name"] for t in tools.tools])
            self.assertNotIn("chat_search", tools.instructions, "工具沒宣告，規則就不能提到它")

    async def test_without_chat_search_the_rules_stop_before_its_section(self):
        with _switch("on"):
            with_chat = await self.prepare(chat=FakeChat)
            without = await self.prepare()
        heading = ambient_search.CHAT_RULES_HEADING
        self.assertIn(heading, with_chat.instructions, "正式的規則檔裡要有這個標題")
        self.assertEqual(with_chat.instructions.split(heading)[0].rstrip(), without.instructions)
        self.assertTrue(without.instructions.endswith("不要插。"), without.instructions[-40:])

    async def test_the_chat_search_declaration_does_not_depend_on_who_triggered_it(self):
        with _switch("on"):
            first, second = await self.prepare(chat=FakeChat), await self.prepare(chat=lambda: None)
        self.assertEqual(first.tools, second.tools)
        self.assertEqual(first.instructions, second.instructions)


class ExecuteTests(unittest.IsolatedAsyncioTestCase):
    """模型真的呼叫工具時：只執行第一個、扣額度、出網的才做名字檢查、記錄模式只記不查。"""

    def setUp(self):
        ambient_search._QUOTA.reset()
        self.addCleanup(ambient_search._QUOTA.reset)
        self.intel, self.web = FakeIntel(), FakeWeb()

    def tools(self, mode="dry_run", limit=30, chat=None):
        return ambient_search.AmbientSearchTools(
            mode=mode, intel=self.intel, web=self.web, names=NAMES, now=lambda: NOON,
            settings=AmbientSearchSettings(daily_limit=limit), chat=chat,
        )

    def _chat(self):
        self.chat, self.chat_built = FakeChat(), 0

        def build():
            self.chat_built += 1
            return self.chat

        return build

    async def test_chat_search_goes_to_the_channel_locked_tool_and_may_name_a_member(self):
        tools = self.tools(mode="on", chat=self._chat())
        member = (await NAMES())[0]      # 名字檢查名單上的人
        payload = await self.call(tools, "chat_search", {"query": "好了啦", "mode": "phrase", "author": member})
        self.assertEqual(3, payload["total"])
        self.assertEqual(1, len(self.chat.executed))
        self.assertEqual("chat_search", self.chat.executed[0][0])
        self.assertEqual(([], []), (self.web.executed, self.intel.executed))
        self.assertEqual(("好了啦", "ok"), (tools.records[0]["query"], tools.records[0]["verdict"]))
        self.assertEqual(1, ambient_search._QUOTA.used(NOON), "和另外兩個工具共用每天的額度")

    async def test_a_chat_search_whose_query_names_a_member_is_not_blocked(self):
        tools = self.tools(mode="on", chat=self._chat())
        member = (await NAMES())[0]
        payload = await self.call(tools, "chat_search", {"query": f"{member} 好了啦"})
        self.assertNotIn("error", payload, "只查本機，名字檢查是給會出網的那個用的")

    async def test_chat_search_shares_the_one_call_per_pass(self):
        tools = self.tools(mode="on", chat=self._chat())
        await self.call(tools, "web_search", {"query": "何意味 梗 意思"})
        payload = await self.call(tools, "chat_search", {"query": "好了啦"})
        self.assertIn("只能查一次", payload["error"])
        self.assertEqual(0, self.chat_built)

    async def test_record_mode_does_not_search_the_chat_either(self):
        tools = self.tools(chat=self._chat())
        payload = await self.call(tools, "chat_search", {"query": "好了啦"})
        self.assertEqual(ambient_search.RECORD_MODE_NOTE, payload["note"])
        self.assertEqual(0, self.chat_built)
        self.assertEqual("recorded", tools.records[0]["verdict"])

    async def call(self, tools, name, args):
        return json.loads(await tools.execute(name, json.dumps(args, ensure_ascii=False)))

    async def test_record_mode_records_the_query_without_calling_anything(self):
        tools = self.tools()
        payload = await self.call(tools, "web_search", {"query": "何意味 梗 意思", "kind": "general"})
        self.assertEqual(([], ambient_search.RECORD_MODE_NOTE), (payload["results"], payload["note"]))
        self.assertEqual([], self.web.executed)
        self.assertEqual(("何意味 梗 意思", "recorded"), (tools.records[0]["query"], tools.records[0]["verdict"]))
        self.assertEqual(1, ambient_search._QUOTA.used(NOON), "記錄模式也扣額度")

    async def test_only_the_first_call_of_a_pass_is_executed(self):
        tools = self.tools()
        await self.call(tools, "web_search", {"query": "何意味 梗"})
        second = await self.call(tools, "search", {"query": "3.7 新角色"})
        self.assertIn("只能查一次", second["error"])
        self.assertEqual("second_call", tools.records[1]["verdict"])
        self.assertEqual(1, ambient_search._QUOTA.used(NOON))

    async def test_a_query_naming_a_member_is_blocked_before_leaving(self):
        # 這裡只驗名字；#尾碼、長數字這類識別碼的擋法在 test_member_names 驗
        tools = self.tools(mode="on")
        payload = await self.call(tools, "web_search", {"query": "糯糯 生日"})
        self.assertIn("群友的名字", payload["error"])
        self.assertEqual([], self.web.executed)
        self.assertEqual("blocked:群友名字", tools.records[0]["verdict"])

    async def test_the_whole_query_is_name_checked_even_though_the_log_is_cut(self):
        tools = self.tools(mode="on")
        payload = await self.call(tools, "web_search", {"query": "鳴潮 " * 110 + "糯糯 生日"})   # 名字在第 200 字之後
        self.assertIn("群友的名字", payload["error"])
        self.assertEqual([], self.web.executed)
        self.assertEqual(200, len(tools.records[0]["query"]), "紀錄才截短")

    async def test_intel_queries_are_not_name_checked(self):
        tools = self.tools(mode="on")
        payload = await self.call(tools, "search", {"query": "糯糯 生日"})
        self.assertEqual([{"id": "a:1"}], payload["results"])
        self.assertEqual(1, len(self.intel.executed))

    async def test_on_runs_the_web_tool_for_a_clean_query(self):
        tools = self.tools(mode="on")
        payload = await self.call(tools, "web_search", {"query": "何意味 梗 意思"})
        self.assertEqual([{"title": "t"}], payload["results"])
        self.assertEqual("ok", tools.records[0]["verdict"])

    async def test_the_web_calls_are_handed_on_for_the_source_line(self):
        """用到 Claude 網搜備援時，送出的插話照這份呼叫紀錄附來源。"""
        self.web.calls = [{"query": "q", "fallback_source": "claude", "fallback_urls": ["https://a.example"]}]
        self.assertEqual(self.web.calls, self.tools(mode="on").web_calls)
        del self.web.calls
        self.assertEqual([], self.tools(mode="on").web_calls, "網搜那組沒有呼叫紀錄就當沒查")

    async def test_quota_is_checked_at_execution_too(self):
        tools = self.tools(limit=1)
        ambient_search._QUOTA.take(NOON)
        payload = await self.call(tools, "web_search", {"query": "何意味"})
        self.assertIn("額度", payload["error"])
        self.assertEqual("quota", tools.records[0]["verdict"])

    async def test_unknown_tool_and_bad_arguments_come_back_as_errors(self):
        tools = self.tools()
        self.assertIn("沒有名為", (await self.call(tools, "fetch", {"id": "a:1"}))["error"])    # fetch 沒宣告
        self.assertIn("error", json.loads(await tools.execute("web_search", "not json")))

    async def test_tool_failure_does_not_escape(self):
        async def boom(name, arguments):
            raise RuntimeError("searxng down")

        self.web.execute = boom
        tools = self.tools(mode="on")
        with self.assertLogs("llm.ambient.ambient_search", level="WARNING"):
            payload = await self.call(tools, "web_search", {"query": "何意味"})
        self.assertIn("查不到", payload["error"])
        self.assertEqual("failed", tools.records[0]["verdict"])


class NamePartsTests(unittest.IsolatedAsyncioTestCase):
    """名字檢查的名單：全伺服器的 Discord 名字，加上在場的人的自介、印象暱稱；bot 不算。"""

    @staticmethod
    def guild(*members):
        return SimpleNamespace(id=1, members=list(members))

    @staticmethod
    def member(uid, display, global_name=None, bot=False):
        return SimpleNamespace(id=uid, bot=bot, display_name=display, nick=None, global_name=global_name)

    async def test_discord_names_plus_profile_nicknames(self):
        guild = self.guild(self.member(10, "糯糯 弗糯糯", "一野shout死你"), self.member(99, "琇紫", bot=True))
        store = SimpleNamespace(aliases_for_users=lambda guild_id, user_ids: {"10": ["肥糯"]})
        with mock.patch("llm.storage.member_profile_store.get_member_profile_store", return_value=store):
            parts = await ambient_search.name_parts_for(guild, [10])
        self.assertTrue({"糯糯", "弗糯糯", "一野shout死你", "肥糯"} <= parts, parts)
        self.assertNotIn("琇紫", parts)

    async def test_profile_failure_falls_back_to_discord_names(self):
        guild = self.guild(self.member(10, "糯糯"))

        def broken():
            raise RuntimeError("db down")

        with mock.patch("llm.storage.member_profile_store.get_member_profile_store", broken):
            parts = await ambient_search.name_parts_for(guild, [10])
        self.assertIn("糯糯", parts)


if __name__ == "__main__":
    unittest.main()
