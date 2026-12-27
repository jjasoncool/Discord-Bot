"""`LLMService.generate_reply` 的工具輪（/askai 查情報）：模型自己決定要不要先查，再回答。

守的底線：
  - 不用查的問題只呼叫模型一次，設定和沒有工具時一樣（原本的思考設定、不限長度）
  - 要查：工具在兩次模型呼叫之間執行，結果用 `role: tool` 對上同一個 tool_call_id
  - 每一輪的思考設定、工具清單都一樣（切換思考開關或拿掉工具，提示詞快取就接不上）
  - 最多查 `max_tool_rounds` 輪；查滿還想查（就算順手寫了一句「讓我再查一下」）先提醒一次，再不行改用不帶工具的
    呼叫，保證有文字——那句開場白不能被當成回答送出
  - 呼叫端指定的工具（/askai 的讀圖）只叫它們的那幾輪另外算、不佔一般的輪數，用完另外的輪數才算一般的；
    和別的工具混在同一輪就算一般的
  - 第一次呼叫就被後端拒絕（例如不支援工具）或什麼都沒產出：改用不帶工具的呼叫，照原本的方式回答
  - 查過之後才失敗：照實回報錯誤（不改用沒查的回答），錯誤紀錄裡看得到已經查了什麼
  - 給了長度上限、思考卻把上限用完還沒寫出答案：不用同樣的思考設定重跑（只會再想完一次），改成關掉思考、
    不帶工具、用已經查到的資料再答一次；仍沒答案才回「想太久」，不叫人把問題拆小。沒給上限的呼叫端不重答
  - 答案才開了頭就被上限切（結尾帶截斷註記，帶工具的路徑也會加）：一樣關掉思考再答一次；重答仍被切就照截斷的回答
  - 呼叫端可以不要這兩種重答（插話的自發輪：沒人在等）：撞到上限只呼叫一次、回「想太久」（`length`）
  - 思考預算帶到每一次開著思考的呼叫（工具輪每一輪、一般呼叫），關掉思考的重答不帶
  - 這兩種重答都帶上撞到上限那次回應自己的思考（`_thought_excerpt`），當成最後一則 user 訊息、在不能再查的提醒之後；
    不太長就整段帶（前段已經想好的結論不能丟），太長留頭尾兩段、中間標略過；節錄不拿別輪的思考來補，那次沒有思考就不加
  - 呼叫端給的逾時交到每一次模型呼叫：工具輪的每一輪、關掉思考的重答
  - 查滿輪數的提醒文字由呼叫端給（沒給就用 /askai 那句）；呼叫端可以不要「改用不帶工具的呼叫」這條退路：
    第一次呼叫失敗照實回報、提醒後還要工具就回空字串（插話把空字串當沒話講）
  - 工具的使用規則只在有工具時接在系統提示詞後面；網路搜尋的指示知道這次有工具
  - 沒給工具、或工具清單是空的：跟原本一樣一問一答
  - 模型呼叫失敗：一樣回友善錯誤訊息（和沒有工具的路徑共用）；後端回 HTTP 錯誤時細節是狀態碼
  - askai_prompt.txt 記到的內容包含工具呼叫與結果
  - Claude 的模型在 bot 裡不送（一律經 Hermes）：送出前就擋下、不碰本地後端與閘門；`generate_reply` 回
    `claude_unavailable`（細節 `not_via_hermes`）與給人看的一句，不走任何退路（不帶工具重問、退成 PNG、關思考重答）

執行：
    cd src && python -m unittest test.test_generate_reply_tools -v
"""

import base64
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先載入單測隔離設定，避免專案模組先讀到正式路徑
from llm.client.http_client import LlmTimeoutError  # noqa: E402
from services.llm_service import LLMAPIError, TOOL_ROUNDS_NUDGE, TRUNCATED_NOTE  # noqa: E402
from services.llm_service import REASONING_NOTE_CHARS, REASONING_NOTE_HEAD_CHARS, THOUGHT_GAP_MARK  # noqa: E402
from services.llm_service import CutThought, _thought_excerpt, collect_reasoning  # noqa: E402
from llm.prompt.prompt_builder import PromptBundle  # noqa: E402
from services.llm_service import CLAUDE_REPLIES, ChatMessageResult, ClaudeUnavailable, LLMService  # noqa: E402

BUNDLE = PromptBundle(messages=[{"role": "system", "content": "你是 bot"}, {"role": "user", "content": "深塔多久重置？"}],
                      prompt_record_log="PROMPT")
TOOLS = [{"type": "function", "function": {"name": "search", "description": "搜", "parameters": {}}}]


def call(call_id, name="search", arguments='{"query": "深塔 重置"}'):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def wants(*calls):
    return ChatMessageResult(content="", tool_calls=list(calls), finish_reason="tool_calls", usage={})


def says(text, finish="stop"):
    return ChatMessageResult(content=text, tool_calls=[], finish_reason=finish, usage={})


class FakeRunner:
    def __init__(self, tools=TOOLS, instructions="【查詢規則】先查再答"):
        self.tools = tools
        self.instructions = instructions
        self.executed = []

    async def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return '{"results": [{"id": "article:1", "title": "深塔兩週重置"}]}'


class GenerateReplyToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        svc = LLMService.__new__(LLMService)
        svc.context_safety_rules = None
        svc.settings = SimpleNamespace(latest_open_tag="<l>", latest_close_tag="</l>")
        svc._resolve_runtime_model = lambda model: "main-model"
        svc.resolve_request_think = lambda think=None: True
        self.model_calls = []
        self.replies = []

        async def chat_with_tools(**kwargs):
            self.model_calls.append({**kwargs, "messages": list(kwargs["messages"])})
            return self.replies.pop(0)

        svc.chat_with_tools = chat_with_tools
        svc.chat_raw = mock.AsyncMock(return_value="一般回答")
        self.svc = svc
        patcher = mock.patch("services.llm_service.build_prompt_bundle", return_value=BUNDLE)
        self.build = patcher.start()
        self.addCleanup(patcher.stop)

    async def ask(self, runner, **kwargs):
        return await self.svc.generate_reply(prompt="深塔多久重置？", system="你是 bot", tool_runner=runner, **kwargs)

    async def test_the_style_refs_note_reaches_the_prompt_builder(self):
        # 插話的語氣參考句來自句庫時要換掉開頭說明，中間漏傳的話模型會看到「你過去講過」
        self.replies = [says("正式回答")]
        await self.ask(FakeRunner(), style_refs=["一句"], style_refs_note="（換一段說明）")
        self.assertEqual("（換一段說明）", self.build.call_args.kwargs["style_refs_note"])

    async def test_the_picture_note_reaches_the_prompt_builder(self):
        # 插話的圖片清單（每張圖是誰貼的）；中間漏傳的話模型只會看到 /askai 那句「使用者上傳圖片」
        self.replies = [says("正式回答")]
        await self.ask(FakeRunner(), images=["aGVsbG8="], image_note="第 1 張：甲貼的")
        self.assertEqual("第 1 張：甲貼的", self.build.call_args.kwargs["image_note"])

    async def test_the_reasoning_effort_reaches_every_model_call(self):
        self.replies = [says("正式回答")]
        await self.ask(FakeRunner(), reasoning_effort="medium")
        self.assertEqual("medium", self.model_calls[0]["reasoning_effort"])
        self.svc.chat_raw.reset_mock()
        await self.svc.generate_reply(prompt="沒有工具", system="你是 bot", reasoning_effort="medium")
        self.assertEqual("medium", self.svc.chat_raw.await_args.kwargs["reasoning_effort"])

    async def test_no_search_needed_is_a_single_call_with_the_normal_settings(self):
        self.replies = [says("正式回答")]
        runner = FakeRunner()

        result = await self.ask(runner)

        self.assertEqual(result.reply, "正式回答")
        (only,) = self.model_calls                                     # 不查就只問一次
        self.assertEqual(only["think"], True)
        self.assertIsNone(only.get("max_tokens"), "沒給上限就不限長度")
        self.assertEqual(only["messages"], BUNDLE.messages)
        self.assertEqual(runner.executed, [])
        self.assertEqual(result.prompt_record_log, "PROMPT")

    async def test_search_then_answer(self):
        self.replies = [wants(call("c1")), says("深塔每兩週重置。\n\n<https://example.com>")]
        runner = FakeRunner()

        result = await self.ask(runner)

        self.assertEqual(result.reply, "深塔每兩週重置。\n\n<https://example.com>")
        self.assertEqual(runner.executed, [("search", '{"query": "深塔 重置"}')])
        final = self.model_calls[-1]
        self.assertEqual(final["think"], True)
        self.assertEqual(final["messages"][-2]["tool_calls"][0]["id"], "c1")
        self.assertEqual(final["messages"][-1]["role"], "tool")
        self.assertEqual(final["messages"][-1]["tool_call_id"], "c1")
        self.assertIn("article:1", final["messages"][-1]["content"])
        self.assertEqual(result.messages_sent, final["messages"])
        self.assertIn("<tool_rounds>", result.prompt_record_log)
        self.assertIn("search", result.prompt_record_log)

    async def test_every_round_carries_the_same_tools_and_think_setting(self):
        self.replies = [wants(call("c1")), wants(call("c2", "fetch", '{"id": "article:1"}')), says("答")]

        await self.ask(FakeRunner())

        self.assertEqual(len(self.model_calls), 3)
        self.assertTrue(all(c["tools"] == TOOLS for c in self.model_calls))
        self.assertEqual([c["think"] for c in self.model_calls], [True, True, True])

    async def test_rounds_are_capped_then_nudged_then_answered_without_tools(self):
        self.replies = [wants(call("c1")), wants(call("c2")), wants(call("c3")), wants(call("c4"))]
        runner = FakeRunner()

        result = await self.ask(runner, max_tool_rounds=2)

        self.assertEqual(len(runner.executed), 2)                    # 只查 2 輪
        self.assertIn("不能再查了", self.model_calls[-1]["messages"][-1]["content"])
        self.assertEqual(result.reply, "一般回答")                   # 還是只想查 → 不帶工具的呼叫
        self.assertEqual(self.svc.chat_raw.await_args.kwargs["think"], True)

    async def test_rounds_of_separate_tools_do_not_use_up_the_normal_rounds(self):
        read = lambda cid: call(cid, "read_images", '{"id": "bahamut:1"}')  # noqa: E731
        self.replies = [wants(call("c1")), wants(call("c2", "fetch", '{"id": "bahamut:1"}')), wants(read("c3")),
                        wants(read("c4")), says("答")]
        runner = FakeRunner()
        result = await self.ask(runner, max_tool_rounds=2, separate_tools=frozenset({"read_images"}), separate_rounds=1)
        self.assertEqual([name for name, _ in runner.executed], ["search", "fetch", "read_images"])  # 第二次讀圖沒輪到
        self.assertEqual(result.reply, "答")
        self.assertIn("[第 3 輪] read_images", result.prompt_record_log)

    async def test_a_separate_round_first_leaves_the_normal_rounds_untouched(self):
        read = call("c1", "read_images", '{"id": "bahamut:1"}')
        self.replies = [wants(read), wants(call("c2")), wants(call("c3", "fetch", '{"id": "bahamut:2"}')), says("答")]
        runner = FakeRunner()
        await self.ask(runner, max_tool_rounds=2, separate_tools=frozenset({"read_images"}), separate_rounds=1)
        self.assertEqual([name for name, _ in runner.executed], ["read_images", "search", "fetch"])

    async def test_a_round_mixing_separate_and_normal_tools_counts_as_normal(self):
        mixed = wants(call("c1"), call("c2", "read_images", '{"id": "bahamut:1"}'))
        self.replies = [mixed, wants(call("c3")), says("答")]
        runner = FakeRunner()
        await self.ask(runner, max_tool_rounds=1, separate_tools=frozenset({"read_images"}), separate_rounds=1)
        self.assertEqual([name for name, _ in runner.executed], ["search", "read_images"])   # 混在一起：佔掉唯一的一般輪

    async def test_after_the_rounds_run_out_one_more_round_may_only_read_full_text(self):
        """兩輪都搜尋、第二次才搜到那篇：還能再讀它的全文；之後想再搜就提醒不能再查。"""
        fetch = lambda cid: call(cid, "fetch", '{"id": "bahamut:1"}')  # noqa: E731
        self.replies = [wants(call("c1")), wants(call("c2")), wants(fetch("c3")), wants(call("c4")), says("答")]
        runner = FakeRunner()
        result = await self.ask(runner, max_tool_rounds=2, after_limit_tools=frozenset({"fetch"}), after_limit_rounds=1)
        self.assertEqual([name for name, _ in runner.executed], ["search", "search", "fetch"])
        self.assertIn("不能再查了", self.model_calls[-1]["messages"][-1]["content"])
        self.assertEqual(result.reply, "答")

    async def test_the_extra_round_does_not_take_a_search_or_a_second_read(self):
        fetch = lambda cid: call(cid, "fetch", '{"id": "bahamut:1"}')  # noqa: E731
        both = wants(call("c3"), fetch("c4"))                       # 搜尋夾讀全文：不算只讀全文
        self.replies = [wants(call("c1")), wants(call("c2")), both, says("答")]
        runner = FakeRunner()
        await self.ask(runner, max_tool_rounds=2, after_limit_tools=frozenset({"fetch"}), after_limit_rounds=1)
        self.assertEqual([name for name, _ in runner.executed], ["search", "search"])

        self.replies = [wants(call("c1")), wants(call("c2")), wants(fetch("c3")), wants(fetch("c4")), says("答")]
        runner = FakeRunner()
        await self.ask(runner, max_tool_rounds=2, after_limit_tools=frozenset({"fetch"}), after_limit_rounds=1)
        self.assertEqual([name for name, _ in runner.executed], ["search", "search", "fetch"])   # 只多一輪

    async def test_reading_full_text_before_the_limit_still_uses_a_normal_round(self):
        """先讀全文再搜兩次：讀全文佔掉一般輪，第二次搜尋就超過了（收尾輪不能拿來多搜一次）。"""
        fetch = lambda cid: call(cid, "fetch", '{"id": "bahamut:1"}')  # noqa: E731
        self.replies = [wants(fetch("c1")), wants(call("c2")), wants(call("c3")), says("答")]
        runner = FakeRunner()
        await self.ask(runner, max_tool_rounds=2, after_limit_tools=frozenset({"fetch"}), after_limit_rounds=1)
        self.assertEqual([name for name, _ in runner.executed], ["fetch", "search"])

    async def test_a_plain_fallback_that_only_writes_a_tool_call_is_not_the_answer(self):
        """查滿、提醒後還要查，改用不帶工具的呼叫：那次也可能只寫出一段工具呼叫的文字。"""
        self.replies = [wants(call("c1")), wants(call("c2")), wants(call("c3"))]
        self.svc.chat_raw = mock.AsyncMock(return_value="<tool_call><function=search></function></tool_call>")
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.ask(FakeRunner(), max_tool_rounds=1)
        self.assertEqual("tool_text", result.error_kind)
        self.assertNotIn("<function=", result.reply)

    async def test_a_preamble_with_more_tool_calls_is_not_sent_as_the_answer(self):
        self.replies = [wants(call("c1")), wants(call("c2")),
                        ChatMessageResult(content="讓我再查一下 3.2 的卡池。", tool_calls=[call("c3")],
                                          finish_reason="tool_calls", usage={}),
                        says("查到的整理")]

        result = await self.ask(FakeRunner(), max_tool_rounds=2)

        self.assertEqual(result.reply, "查到的整理")
        self.assertIn("不能再查了", self.model_calls[-1]["messages"][-1]["content"])

    async def test_blank_text_is_not_an_answer(self):
        self.replies = [wants(call("c1")), says("\n\n"), says("真的回答")]

        result = await self.ask(FakeRunner(), max_tool_rounds=1)

        self.assertEqual(result.reply, "真的回答")

    async def test_first_call_failing_falls_back_to_the_plain_answer(self):
        failures = {
            "後端拒絕": LLMAPIError("HTTP 500", status=500),
            "什麼都沒產出": LLMAPIError("回應格式異常: 空 content 且無 tool_calls", kind="empty_content"),
        }
        for label, failure in failures.items():
            with self.subTest(label):
                self.svc.chat_raw.reset_mock()

                async def chat_with_tools(failure=failure, **kwargs):
                    raise failure

                self.svc.chat_with_tools = chat_with_tools
                with self.assertLogs("services.llm_service", level="WARNING"):
                    result = await self.ask(FakeRunner())

                self.assertEqual(result.reply, "一般回答")
                self.assertIsNone(result.error_kind)
                plain = self.svc.chat_raw.await_args.kwargs
                self.assertEqual(plain["think"], True)
                self.assertNotIn("tools", plain)

    async def test_failure_after_searching_keeps_the_rounds_in_the_record(self):
        calls = {"n": 0}

        async def chat_with_tools(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return wants(call("c1"))
            raise LlmTimeoutError("逾時")

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="ERROR"):
            result = await self.ask(FakeRunner())

        self.assertEqual(result.error_kind, "timeout")
        self.assertEqual(result.messages_sent[-1]["role"], "tool")
        self.assertIn("<tool_rounds>", result.prompt_record_log)

    async def test_backend_error_after_searching_is_reported_not_answered_without_tools(self):
        calls = {"n": 0}

        async def chat_with_tools(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return wants(call("c1"))
            raise LLMAPIError("HTTP 500", status=500)

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="ERROR"):
            result = await self.ask(FakeRunner())

        self.assertEqual(result.error_kind, "http_error")              # 查到的資料不能被悄悄丟掉、改用沒查的回答
        self.assertEqual("500", result.error_detail, "狀態碼交給呼叫端分暫時的（5xx）與這題本身的（4xx）")
        self.svc.chat_raw.assert_not_awaited()
        self.assertEqual(result.messages_sent[-1]["role"], "tool")

    async def test_usage_rules_are_added_only_when_there_are_tools(self):
        self.replies = [says("答")]
        await self.ask(FakeRunner())
        with_tools = self.build.call_args.kwargs
        await self.ask(None)
        without = self.build.call_args.kwargs

        self.assertIn("【查詢規則】先查再答", with_tools["system"])
        self.assertTrue(with_tools["has_tools"])
        self.assertEqual(without["system"], "你是 bot")
        self.assertFalse(without["has_tools"])

    async def test_without_tools_it_is_a_single_plain_call(self):
        for runner in (None, FakeRunner(tools=[])):
            with self.subTest(runner=runner):
                self.model_calls.clear()
                result = await self.ask(runner)
                self.assertEqual(result.reply, "一般回答")
                self.assertEqual(self.model_calls, [])

    async def test_model_failures_become_the_usual_friendly_message(self):
        async def boom(**kwargs):
            raise LlmTimeoutError("逾時")

        self.svc.chat_with_tools = boom
        with self.assertLogs("services.llm_service", level="ERROR"):
            result = await self.ask(FakeRunner())

        self.assertEqual(result.error_kind, "timeout")
        self.assertTrue(result.reply.startswith("⚠️"))


class CallerControlledLoopTests(GenerateReplyToolTests):
    """插話也用同一個迴圈：提醒文字由呼叫端給；呼叫端可以不要「改用不帶工具的呼叫」這條退路。"""

    async def test_the_nudge_is_the_callers_words(self):
        self.replies = [wants(call("c1")), wants(call("c2")), says("最後回答")]

        await self.ask(FakeRunner(), max_tool_rounds=1, tool_nudge="（系統：這次不能再查了，沒把握就 [PASS]）")

        self.assertEqual(self.model_calls[-1]["messages"][-1],
                         {"role": "user", "content": "（系統：這次不能再查了，沒把握就 [PASS]）"})

    async def test_the_default_nudge_is_askais(self):
        self.replies = [wants(call("c1")), wants(call("c2")), says("最後回答")]

        await self.ask(FakeRunner(), max_tool_rounds=1)

        self.assertEqual(self.model_calls[-1]["messages"][-1]["content"], TOOL_ROUNDS_NUDGE)

    async def test_without_the_plain_fallback_a_first_call_failure_is_reported(self):
        async def chat_with_tools(**kwargs):
            raise LLMAPIError("回應格式異常: 空 content 且無 tool_calls", kind="empty_content")

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="ERROR"):
            result = await self.ask(FakeRunner(), tools_plain_fallback=False)

        self.assertEqual(result.error_kind, "empty_content")
        self.svc.chat_raw.assert_not_awaited()

    async def test_without_the_plain_fallback_still_wanting_tools_after_the_nudge_means_nothing_to_say(self):
        self.replies = [wants(call("c1")), wants(call("c2")), wants(call("c3"))]

        result = await self.ask(FakeRunner(), max_tool_rounds=1, tools_plain_fallback=False)

        self.assertEqual(result.reply, "")
        self.assertIsNone(result.error_kind)
        self.svc.chat_raw.assert_not_awaited()
        self.assertEqual(len(self.model_calls), 3, "叫工具 → 提醒 → 還要工具就停，不多呼叫一次")


class AnswerLengthCapTests(GenerateReplyToolTests):
    """回答長度上限（max_tokens）要一路帶到每一次模型呼叫：帶工具的每一輪、改用一般呼叫時都一樣；沒給就不送。"""

    async def test_max_tokens_reaches_every_model_call(self):
        runner = FakeRunner()
        self.replies = [wants(call("c1")), says("查完了：兩週重置")]
        with mock.patch("services.llm_service.build_prompt_bundle", return_value=BUNDLE):
            await self.svc.generate_reply(prompt="深塔多久重置？", tool_runner=runner, max_tokens=4096)
        self.assertEqual([4096, 4096], [c["max_tokens"] for c in self.model_calls])

    async def test_plain_answer_carries_the_cap_and_no_cap_means_unlimited(self):
        with mock.patch("services.llm_service.build_prompt_bundle", return_value=BUNDLE):
            await self.svc.generate_reply(prompt="深塔多久重置？", max_tokens=4096)
            self.assertEqual(4096, self.svc.chat_raw.await_args.kwargs["max_tokens"])
            await self.svc.generate_reply(prompt="深塔多久重置？")
            self.assertIsNone(self.svc.chat_raw.await_args.kwargs["max_tokens"])


def thought_too_long():
    return LLMAPIError("回答超過長度上限，沒有產出內容", kind="length")


class CutOffAnswerTests(GenerateReplyToolTests):
    """思考用掉大半上限、答案才開了頭就被切：關掉思考再答一次。"""

    async def test_a_cut_off_plain_answer_is_answered_again_without_thinking(self):
        self.svc.chat_raw = mock.AsyncMock(side_effect=["半句\n" + TRUNCATED_NOTE, "完整的回答"])

        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="深塔多久重置？", system="你是 bot", max_tokens=3000)

        self.assertEqual(result.reply, "完整的回答")
        self.assertIsNone(result.error_kind)
        first, second = self.svc.chat_raw.await_args_list
        self.assertEqual((True, False), (first.kwargs["think"], second.kwargs["think"]))

    async def test_a_cut_off_answer_after_searching_gets_the_note_and_is_answered_again(self):
        self.replies = [wants(call("c1")), says("半句", finish="length")]

        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.ask(FakeRunner(), max_tokens=3000)

        self.assertEqual(result.reply, "一般回答")                           # chat_raw 關掉思考的那次
        plain = self.svc.chat_raw.await_args.kwargs
        self.assertIs(plain["think"], False)
        self.assertEqual(plain["messages"][-2]["role"], "tool", "重答帶著已經查到的資料")
        self.assertIn("不能再查了", plain["messages"][-1]["content"])

    async def test_still_cut_off_without_thinking_keeps_the_note(self):
        self.svc.chat_raw = mock.AsyncMock(return_value="又是半句\n" + TRUNCATED_NOTE)

        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="深塔多久重置？", system="你是 bot", max_tokens=3000)

        self.assertTrue(result.reply.endswith(TRUNCATED_NOTE), "呼叫端看得出結尾不是寫完的")
        self.assertEqual(2, self.svc.chat_raw.await_count, "只重答一次")

    async def test_without_a_cap_a_cut_off_tool_answer_is_returned_as_is(self):
        self.replies = [wants(call("c1")), says("半句", finish="length")]

        result = await self.ask(FakeRunner())

        self.assertEqual(result.reply, "半句")
        self.svc.chat_raw.assert_not_awaited()


class ThoughtTooLongTests(GenerateReplyToolTests):
    """思考把長度上限用完、沒寫出答案（實測：一題翻譯兩次各寫滿 4,096 token 的思考，最後回「請拆小」）。"""

    async def test_first_tool_round_running_out_is_answered_once_without_thinking(self):
        async def chat_with_tools(**kwargs):
            self.model_calls.append(kwargs)
            raise thought_too_long()

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.ask(FakeRunner(), max_tokens=4096)

        self.assertEqual(result.reply, "一般回答")
        self.assertIsNone(result.error_kind)
        self.assertEqual(len(self.model_calls), 1)
        self.svc.chat_raw.assert_awaited_once()                       # 不再用同樣的思考、不帶工具重跑一次
        retry = self.svc.chat_raw.await_args.kwargs
        self.assertIs(retry["think"], False)
        self.assertEqual(retry["max_tokens"], 4096)
        self.assertNotIn("tools", retry)

    async def test_running_out_after_searching_answers_from_what_was_found(self):
        calls = {"n": 0}

        async def chat_with_tools(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return wants(call("c1"))
            raise thought_too_long()

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.ask(FakeRunner(), max_tokens=4096)

        self.assertEqual(result.reply, "一般回答")
        retry_messages = self.svc.chat_raw.await_args.kwargs["messages"]
        self.assertEqual(retry_messages[-2]["role"], "tool")          # 查到的資料跟著重答，不白查
        self.assertEqual(retry_messages[-1]["role"], "user")          # 先講明不能再查，不然會把呼叫寫成文字
        self.assertIn("不能再查了", retry_messages[-1]["content"])
        self.assertIs(self.svc.chat_raw.await_args.kwargs["think"], False)

    async def test_a_retry_that_only_writes_a_tool_call_is_not_the_answer(self):
        """想太久關掉思考重答，模型照著前面的工具輪把「再讀一篇」寫成文字：那段標記不能當回答送出。"""
        calls = {"n": 0}

        async def chat_with_tools(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return wants(call("c1"))
            raise thought_too_long()

        self.svc.chat_with_tools = chat_with_tools
        self.svc.chat_raw = mock.AsyncMock(return_value="<tool_call>\n<function=fetch>\n</function>\n</tool_call>")
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.ask(FakeRunner(), max_tokens=4096)

        self.assertEqual("tool_text", result.error_kind)
        self.assertNotIn("<tool_call>", result.reply)
        self.assertIn("查到一半", result.reply)

    async def test_without_tools_a_retry_needs_no_reminder(self):
        self.svc.chat_raw = mock.AsyncMock(side_effect=[thought_too_long(), "不思考的回答"])
        with self.assertLogs("services.llm_service", level="WARNING"):
            await self.svc.generate_reply(prompt="翻譯一下", max_tokens=4096)
        retry_messages = self.svc.chat_raw.await_args.kwargs["messages"]
        self.assertNotIn("不能再查了", str(retry_messages[-1].get("content")))

    async def test_plain_answer_running_out_is_answered_once_without_thinking(self):
        self.svc.chat_raw = mock.AsyncMock(side_effect=[thought_too_long(), "不思考的回答"])
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="翻譯一下", max_tokens=4096)

        self.assertEqual(result.reply, "不思考的回答")
        self.assertIsNone(result.error_kind)
        first, second = [c.kwargs for c in self.svc.chat_raw.await_args_list]
        self.assertIs(first["think"], True)
        self.assertIs(second["think"], False)

    async def test_still_nothing_without_thinking_says_it_thought_too_long(self):
        self.svc.chat_raw = mock.AsyncMock(side_effect=[thought_too_long(), thought_too_long()])
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="翻譯一下", max_tokens=4096)

        self.assertEqual("length", result.error_kind)
        self.assertIn("想太久", result.reply)
        self.assertNotIn("拆小", result.reply)
        self.assertEqual(self.svc.chat_raw.await_count, 2)

    async def test_running_out_with_a_gif_does_not_retry_as_png_first(self):
        # 退成 PNG 是給「後端解不了這個圖檔格式」用的；想太久跟圖無關，退了只會用同樣的思考再想完一次
        import base64
        import io

        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8), (200, 30, 30)).save(buffer, format="GIF")
        gif = base64.b64encode(buffer.getvalue()).decode("ascii")
        with_gif = PromptBundle(messages=[{"role": "system", "content": "你是 bot"},
                                          {"role": "user", "content": "這張圖在說什麼", "images": [gif]}],
                                prompt_record_log="PROMPT")
        self.build.return_value = with_gif
        self.svc.chat_raw = mock.AsyncMock(side_effect=[thought_too_long(), "不思考的回答"])
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="這張圖在說什麼", max_tokens=4096)

        self.assertEqual(result.reply, "不思考的回答")
        self.assertEqual(self.svc.chat_raw.await_count, 2)
        self.assertIs(self.svc.chat_raw.await_args.kwargs["think"], False)

    async def test_callers_without_a_cap_are_not_retried(self):
        self.svc.chat_raw = mock.AsyncMock(side_effect=thought_too_long())
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="插話")

        self.assertEqual("length", result.error_kind)
        self.svc.chat_raw.assert_awaited_once()


class NoRetryTests(GenerateReplyToolTests):
    """呼叫端不要關掉思考重答（`retry_without_thinking=False`）：撞到上限就是這輪想太久，不多佔一次顯示卡。"""

    async def test_running_out_on_a_plain_answer_is_not_retried(self):
        self.svc.chat_raw = mock.AsyncMock(side_effect=thought_too_long())
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="插話", max_tokens=9000, retry_without_thinking=False)
        self.assertEqual("length", result.error_kind)
        self.assertIsNone(result.error_detail, "什麼都沒寫出來")
        self.svc.chat_raw.assert_awaited_once()

    async def test_running_out_in_a_tool_round_is_not_retried(self):
        async def chat_with_tools(**kwargs):
            self.model_calls.append(kwargs)
            raise thought_too_long()

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.ask(FakeRunner(), max_tokens=9000, retry_without_thinking=False)
        self.assertEqual("length", result.error_kind)
        self.assertEqual(1, len(self.model_calls))
        self.svc.chat_raw.assert_not_awaited()

    async def test_a_cut_off_answer_is_too_long_not_half_sent(self):
        for tools in (False, True):
            with self.subTest(tools=tools):
                self.svc.chat_raw = mock.AsyncMock(return_value="半句\n" + TRUNCATED_NOTE)
                self.replies = [says("半句", finish="length")]
                with self.assertLogs("services.llm_service", level="WARNING"):
                    if tools:
                        result = await self.ask(FakeRunner(), max_tokens=9000, retry_without_thinking=False)
                    else:
                        result = await self.svc.generate_reply(prompt="插話", max_tokens=9000,
                                                               retry_without_thinking=False)
                self.assertEqual("length", result.error_kind)
                self.assertNotIn("半句", result.reply)
                self.assertEqual("半句", result.error_detail, "寫到一半的回答交給呼叫端記下來，不當回答")
                self.assertEqual(0 if tools else 1, self.svc.chat_raw.await_count, "不關掉思考重答")


class ReasoningBudgetTests(GenerateReplyToolTests):
    """思考預算交到每一次開著思考的呼叫；關掉思考的重答沒有思考可切，不帶。"""

    async def test_every_thinking_call_carries_the_budget(self):
        self.replies = [wants(call("c1")), says("查完了")]
        await self.ask(FakeRunner(), reasoning_budget=4000)
        self.assertEqual([4000, 4000], [c["reasoning_budget"] for c in self.model_calls])
        await self.svc.generate_reply(prompt="沒有工具", reasoning_budget=4000)
        self.assertEqual(4000, self.svc.chat_raw.await_args.kwargs["reasoning_budget"])

    async def test_the_retry_without_thinking_carries_none(self):
        self.svc.chat_raw = mock.AsyncMock(side_effect=[thought_too_long(), "不思考的回答"])
        with self.assertLogs("services.llm_service", level="WARNING"):
            await self.svc.generate_reply(prompt="翻譯一下", max_tokens=4096, reasoning_budget=4000)
        first, retry = [c.kwargs for c in self.svc.chat_raw.await_args_list]
        self.assertEqual(4000, first["reasoning_budget"])
        self.assertIsNone(retry.get("reasoning_budget"))


#: 前段就想好的結論
EARLY_CONCLUSION = "結論：認錯，兩萬八是逐月的"
#: 撞到上限的思考（沒超過整段帶的上限）：結論在前段，後段一直在想要不要查（一行一百字），尾段沒有結論
LONG_THOUGHT = ("先算一次\n" + EARLY_CONCLUSION + "\n"
                + "".join(f"第{n:02d}行要不要再查" + "想" * 91 + "\n" for n in range(130))
                + "那就先查官方公告")


def lines_thought(lines: int) -> str:
    """一行一百字、共 `lines` 行的思考：第一行是結論，最後一行是收尾，中間每行標行號。"""
    return EARLY_CONCLUSION + "\n" + "".join(f"第{n:03d}行" + "想" * 95 + "\n" for n in range(lines)) + "收尾：先查官方公告"


def tail_in(note: str) -> str:
    """重答那則裡 <thinking> 包著的字。"""
    return note.split("<thinking>\n", 1)[1].split("\n</thinking>", 1)[0]


class CutThoughtRetryTests(unittest.IsolatedAsyncioTestCase):
    """關掉思考重答時帶上撞到上限那次思考的最後一段，重答才照著已經想到的結論寫。"""

    def setUp(self):
        GenerateReplyToolTests.setUp(self)

    ask = GenerateReplyToolTests.ask

    def hits_the_cap(self, outcome, thought=LONG_THOUGHT):
        """模型呼叫的替身：照真的那樣把這次的思考寫進 `cut_thought`，再回 `outcome`（例外就丟）。"""
        async def fake(**kwargs):
            kwargs["cut_thought"].text = thought
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return fake

    def raw_then(self, first, then):
        """`chat_raw` 的替身：第一次交給 `first`、之後回 `then`；送出的參數依序收進回傳的 list。"""
        calls = []

        async def chat_raw(**kwargs):
            calls.append(kwargs)
            return await first(**kwargs) if len(calls) == 1 else then

        self.svc.chat_raw = chat_raw
        return calls

    async def test_a_plain_answer_that_ran_out_carries_the_end_of_the_thought(self):
        raw_calls = self.raw_then(self.hits_the_cap(thought_too_long()), "照結論的回答")
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="深塔多久重置？", system="你是 bot", max_tokens=3000)

        self.assertEqual("照結論的回答", result.reply)
        self.assertIsNone(result.error_kind)
        retry = raw_calls[1]
        self.assertTrue(raw_calls[0]["think"])
        self.assertIs(retry["think"], False)
        self.assertNotIn("tools", retry)
        self.assertEqual(3000, retry["max_tokens"])
        self.assertEqual(BUNDLE.messages, retry["messages"][:2], "原本的兩段不動")
        note = retry["messages"][-1]
        self.assertEqual("user", note["role"])
        self.assertIn(EARLY_CONCLUSION, tail_in(note["content"]), "前段想好的結論要帶到：只帶尾段時重答會推翻它")
        self.assertEqual(LONG_THOUGHT, tail_in(note["content"]), "沒超過上限就整段帶")
        self.assertNotIn(THOUGHT_GAP_MARK, note["content"])
        self.assertIn("沒想完", note["content"])

    async def test_a_thought_over_the_limit_keeps_the_head_and_the_tail(self):
        raw_calls = self.raw_then(self.hits_the_cap(thought_too_long(), thought=lines_thought(200)), "照結論的回答")
        with self.assertLogs("services.llm_service", level="WARNING"):
            await self.svc.generate_reply(prompt="深塔多久重置？", system="你是 bot", max_tokens=8192)

        carried = tail_in(raw_calls[1]["messages"][-1]["content"])
        head, tail = carried.split(f"\n{THOUGHT_GAP_MARK}\n")
        self.assertTrue(head.startswith(EARLY_CONCLUSION), "頭段從開頭起")
        self.assertTrue(tail.endswith("收尾：先查官方公告"), "尾段到最後")
        self.assertNotIn("第120行", carried, "中間略過")
        self.assertLessEqual(len(head) + len(tail), REASONING_NOTE_CHARS)
        self.assertGreater(len(head), len(tail), "頭段多留：結論通常在前段成形")

    async def test_the_excerpt_cuts_at_line_breaks(self):
        thought = lines_thought(200)
        head, tail = _thought_excerpt(thought).split(f"\n{THOUGHT_GAP_MARK}\n")
        self.assertTrue(thought.startswith(head + "\n"), "頭段停在一行的結尾，不停在半行")
        self.assertTrue(tail.startswith("第") and thought.endswith("\n" + tail), "尾段從一行的開頭起，不從半行起")
        self.assertGreater(len(head), REASONING_NOTE_HEAD_CHARS - 110)
        short = "想得不長\n結論：回"
        self.assertEqual(short, _thought_excerpt(short), "沒超過上限就整段帶")
        no_breaks = "想" * (REASONING_NOTE_CHARS + 1)
        head, tail = _thought_excerpt(no_breaks).split(f"\n{THOUGHT_GAP_MARK}\n")
        self.assertEqual((REASONING_NOTE_HEAD_CHARS, REASONING_NOTE_CHARS - REASONING_NOTE_HEAD_CHARS),
                         (len(head), len(tail)), "沒有換行就照字數切")
        far = "想" * 5000 + "\n" + "想" * (REASONING_NOTE_CHARS - 5000)
        head, tail = _thought_excerpt(far).split(f"\n{THOUGHT_GAP_MARK}\n")
        self.assertEqual(REASONING_NOTE_HEAD_CHARS, len(head), "換行離得遠就不為了切齊丟掉一大段")

    async def test_the_timeout_reaches_every_model_call_and_the_retry(self):
        calls = {"n": 0}
        seen = []
        cap = self.hits_the_cap(thought_too_long())

        async def chat_with_tools(**kwargs):
            seen.append(kwargs.get("timeout"))
            calls["n"] += 1
            if calls["n"] == 1:
                return wants(call("c1"))
            return await cap(**kwargs)

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="WARNING"):
            await self.ask(FakeRunner(), max_tokens=8192, timeout=420)

        self.assertEqual([420, 420], seen, "工具輪的每一輪")
        self.assertEqual(420, self.svc.chat_raw.await_args.kwargs["timeout"], "關掉思考的重答")

    async def test_after_searching_the_thought_follows_the_reminder(self):
        calls = {"n": 0}
        cap = self.hits_the_cap(thought_too_long())

        async def chat_with_tools(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return wants(call("c1"))
            return await cap(**kwargs)

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.ask(FakeRunner(), max_tokens=4096)

        self.assertEqual("一般回答", result.reply)
        retry = self.svc.chat_raw.await_args.kwargs
        self.assertIs(retry["think"], False)
        self.assertNotIn("tools", retry)
        roles = [message["role"] for message in retry["messages"][-3:]]
        self.assertEqual(["tool", "user", "user"], roles)
        self.assertIn("不能再查了", retry["messages"][-2]["content"], "先講不能再查")
        self.assertIn("<thinking>", retry["messages"][-1]["content"], "思考接在提醒之後")

    async def test_a_cut_off_answer_carries_the_finished_thought(self):
        raw_calls = self.raw_then(self.hits_the_cap("半句\n" + TRUNCATED_NOTE), "完整的回答")
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="深塔多久重置？", system="你是 bot", max_tokens=3000)

        self.assertEqual("完整的回答", result.reply)
        note = raw_calls[1]["messages"][-1]["content"]
        self.assertIn(EARLY_CONCLUSION, tail_in(note))
        self.assertIn("回答寫到一半", note)
        self.assertNotIn("沒想完", note, "思考已經寫完，不能說它沒想完")

    async def test_a_cut_off_answer_after_searching_carries_the_thought_too(self):
        self.replies = [wants(call("c1"))]
        cap = self.hits_the_cap(says("半句", finish="length"))

        async def chat_with_tools(**kwargs):
            if self.replies:
                return self.replies.pop(0)
            return await cap(**kwargs)

        self.svc.chat_with_tools = chat_with_tools
        with self.assertLogs("services.llm_service", level="WARNING"):
            await self.ask(FakeRunner(), max_tokens=3000)

        messages = self.svc.chat_raw.await_args.kwargs["messages"]
        self.assertIn("不能再查了", messages[-2]["content"])
        self.assertIn("回答寫到一半", messages[-1]["content"])

    async def test_without_a_thought_nothing_is_added(self):
        raw_calls = self.raw_then(self.hits_the_cap(thought_too_long(), thought=""), "回答")
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="翻譯一下", max_tokens=4096)

        self.assertEqual("回答", result.reply)
        self.assertEqual(BUNDLE.messages, raw_calls[1]["messages"], "沒有思考就照原本的兩段重答")


def make_service():
    """真的 `chat_raw`／`chat_with_tools`／`generate_reply`，只換掉送出的那一層與設定。"""
    from unittest.mock import AsyncMock, MagicMock

    svc = LLMService.__new__(LLMService)
    svc.settings = MagicMock(default_temperature=0.7, default_top_p=0.95, llm_timeout=300)
    svc.timeout = 300
    svc.model_default = "main-model"
    svc.context_safety_rules = None
    svc._client = MagicMock()
    svc._client.chat_completion = AsyncMock()
    svc._client.admin_get = AsyncMock(return_value={"status": 200, "body": {}})
    svc._ensure_model_loaded = AsyncMock()
    svc._build_chat_extra_body = MagicMock(return_value={})
    svc._resolve_runtime_model = lambda model: "main-model"
    svc.resolve_request_think = lambda think=None: True
    runtime = MagicMock()
    runtime.backend = "lemonade"
    svc._load_runtime_config_cached = MagicMock(return_value=runtime)
    return svc


def completion(content="", *, thought="", finish="stop", tool_calls=None):
    message = {"role": "assistant", "content": content}
    if thought:
        message["reasoning_content"] = thought
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message, "finish_reason": finish}], "usage": {"completion_tokens": 10}}


class CutThoughtFromTheResponseTests(unittest.IsolatedAsyncioTestCase):
    """重答帶的思考是撞到上限那次回應自己的思考（鍵照後端），不是別輪的、也不是插話紀錄檔收的那份。"""

    def setUp(self):
        self.svc = make_service()
        patcher = mock.patch("services.llm_service.build_prompt_bundle", return_value=BUNDLE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def sent(self, index):
        return self.svc._client.chat_completion.await_args_list[index].kwargs["messages"]

    async def test_the_thought_comes_from_the_response_that_hit_the_cap(self):
        self.svc._client.chat_completion.side_effect = [completion(thought=LONG_THOUGHT, finish="length"),
                                                        completion("照結論的回答")]
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.svc.generate_reply(prompt="深塔多久重置？", max_tokens=3000)

        self.assertEqual("照結論的回答", result.reply)
        self.assertIs(False, self.svc._build_chat_extra_body.call_args_list[1].kwargs["think"])
        self.assertEqual(LONG_THOUGHT, tail_in(self.sent(1)[-1]["content"]))

    async def test_ollama_s_cut_thought_is_read_under_its_own_key(self):
        # Ollama 的思考在 `reasoning`：照 `reasoning_content` 讀，重答與插話收的思考都會默默變空
        self.svc._load_runtime_config_cached.return_value.backend = "ollama"
        capped = completion(finish="length")
        capped["choices"][0]["message"]["reasoning"] = LONG_THOUGHT
        self.svc._client.chat_completion.side_effect = [capped, completion("照結論的回答")]
        with collect_reasoning() as thoughts, self.assertLogs("services.llm_service", level="WARNING"):
            await self.svc.generate_reply(prompt="深塔多久重置？", max_tokens=3000)

        self.assertEqual(LONG_THOUGHT, tail_in(self.sent(1)[-1]["content"]))
        self.assertEqual(LONG_THOUGHT, thoughts[0])

    async def test_an_earlier_round_s_thought_stays_in_its_own_message_not_the_note(self):
        # 撞到上限那次沒思考：不拿別輪的來補節錄。前一輪的思考只在它自己那則 assistant 訊息裡（工具輪本來就帶），
        # 重答看到的前文跟前面一樣
        self.svc._client.chat_completion.side_effect = [
            completion(thought="第一輪想先查", finish="tool_calls", tool_calls=[call("c1")]),
            completion(finish="length"),
            completion("回答"),
        ]
        with self.assertLogs("services.llm_service", level="WARNING"):
            result = await self.ask_with_tools()

        self.assertEqual("回答", result.reply)
        retry = self.sent(2)
        self.assertNotIn("<thinking>", str(retry), "撞到上限那次沒思考就不附節錄")
        asked = [m for m in retry if m.get("tool_calls")]
        self.assertEqual(["第一輪想先查"], [m.get("reasoning_content") for m in asked])
        self.assertEqual(1, str(retry).count("第一輪想先查"), "只在它自己那則，不另外出現")

    async def test_the_tool_round_that_hit_the_cap_hands_its_own_thought(self):
        self.svc._client.chat_completion.side_effect = [
            completion(thought="第一輪想先查", finish="tool_calls", tool_calls=[call("c1")]),
            completion(thought=LONG_THOUGHT, finish="length"),
            completion("回答"),
        ]
        with self.assertLogs("services.llm_service", level="WARNING"):
            await self.ask_with_tools()

        note = self.sent(2)[-1]["content"]
        self.assertEqual(LONG_THOUGHT, tail_in(note))
        self.assertNotIn("第一輪想先查", note)

    async def test_a_later_cap_without_a_thought_clears_the_earlier_one(self):
        cut = CutThought("上一次的思考")
        self.svc._client.chat_completion.return_value = completion("半句", finish="length")
        with self.assertLogs("services.llm_service", level="WARNING"):
            await self.svc.chat_raw(model="main-model", messages=[], max_tokens=10, cut_thought=cut)
        self.assertEqual("", cut.text)
        self.svc._client.chat_completion.return_value = completion("寫完了", thought="沒撞到上限的思考")
        await self.svc.chat_raw(model="main-model", messages=[], max_tokens=10, cut_thought=cut)
        self.assertEqual("", cut.text, "沒撞到上限的那次不記")

    async def ask_with_tools(self):
        return await self.svc.generate_reply(prompt="深塔多久重置？", tool_runner=FakeRunner(), max_tokens=3000)


class ToolRoundThoughtTests(unittest.IsolatedAsyncioTestCase):
    """工具輪放回的 assistant 訊息帶那一步的思考：模板把它渲染回提示詞，查完回來那一步才接得上前面想過的。
    真的 `chat_with_tools`，只換掉送出的那一層；看的是第二次送出的 messages。"""

    def setUp(self):
        self.svc = make_service()
        patcher = mock.patch("services.llm_service.build_prompt_bundle", return_value=BUNDLE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def asked_in_second_call(self):
        sent = self.svc._client.chat_completion.await_args_list[1].kwargs["messages"]
        return [m for m in sent if m.get("tool_calls")]

    async def ask(self, first):
        self.svc._client.chat_completion.side_effect = [first, completion("兩週重置")]
        result = await self.svc.generate_reply(prompt="深塔多久重置？", tool_runner=FakeRunner())
        self.assertEqual("兩週重置", result.reply)

    async def test_the_thought_of_the_step_that_asked_goes_back(self):
        await self.ask(completion(thought="先查深塔的公告", finish="tool_calls", tool_calls=[call("c1")]))
        self.assertEqual([{"role": "assistant", "content": "", "tool_calls": [call("c1")],
                           "reasoning_content": "先查深塔的公告"}], self.asked_in_second_call())

    async def test_no_thought_adds_no_key(self):
        await self.ask(completion(finish="tool_calls", tool_calls=[call("c1")]))
        self.assertEqual([{"role": "assistant", "content": "", "tool_calls": [call("c1")]}], self.asked_in_second_call())

    async def test_ollama_reads_and_returns_the_thought_under_its_own_key(self):
        # Ollama 的 OpenAI 相容端點，思考在 `reasoning`：讀回應與放回去都照它，不然兩邊都默默變空
        self.svc._load_runtime_config_cached.return_value.backend = "ollama"
        first = completion(finish="tool_calls", tool_calls=[call("c1")])
        first["choices"][0]["message"]["reasoning"] = "先查深塔的公告"
        await self.ask(first)
        self.assertEqual([{"role": "assistant", "content": "", "tool_calls": [call("c1")],
                           "reasoning": "先查深塔的公告"}], self.asked_in_second_call())


class SharedPiecesTests(unittest.TestCase):
    """`generate_reply` 與交給 Hermes 的對話共用的幾件：prompt bundle、Claude 沒答的結果、送 Claude 前的檢查。"""

    def test_the_tool_rules_follow_the_system_prompt_only_with_tools(self):
        svc = SimpleNamespace(context_safety_rules="安全", settings=SimpleNamespace(latest_open_tag="<l>", latest_close_tag="</l>"))
        with mock.patch("services.llm_service.build_prompt_bundle", side_effect=lambda **kw: kw) as build:
            bundle = LLMService.prompt_bundle(svc, "問題", "人設", tool_instructions="工具規則", has_tools=True,
                                              chat_context=["a"])
            self.assertEqual(("人設\n\n工具規則", "問題", True, ["a"], "安全"),
                             (bundle["system"], bundle["user_query_text"], bundle["has_tools"], bundle["chat_context"],
                              bundle["safety_rules"]))
            self.assertEqual("人設", LLMService.prompt_bundle(svc, "問題", "人設")["system"])
            self.assertEqual("工具規則", LLMService.prompt_bundle(svc, "問題", None, tool_instructions="工具規則")["system"])
        self.assertEqual(3, build.call_count)

    def test_the_prompt_fields_are_what_generate_reply_hands_to_the_bundle(self):
        """交給 Hermes 的對話照 `PROMPT_FIELDS` 把同一組參數分成 prompt 與請求兩半：prompt 的每一個都要進得去
        `prompt_bundle`、送請求的（模型、思考、上限…）一個都不能混進去。"""
        import inspect

        from services.llm_service import PROMPT_FIELDS

        reply_params = set(inspect.signature(LLMService.generate_reply).parameters) - {"self"}
        self.assertLessEqual(PROMPT_FIELDS, reply_params, "prompt 的欄位都是 generate_reply 收的")
        for name in ("prompt", "system", "chat_context", "images", "asker_profile", "knowledge_context", "today"):
            self.assertIn(name, PROMPT_FIELDS)
        for name in ("model", "think", "max_tokens", "keep_alive", "trace_id", "tool_runner", "reasoning_effort"):
            self.assertNotIn(name, PROMPT_FIELDS)

    def test_the_claude_failure_result(self):
        from services.llm_service import claude_failure_result

        result = claude_failure_result("claude_quota", "user", "log", [{"role": "user"}])
        self.assertEqual((CLAUDE_REPLIES["claude_quota"], "log", [{"role": "user"}], "claude_quota", "user"),
                         (result.reply, result.prompt_record_log, result.messages_sent, result.error_kind, result.error_detail))
        self.assertIsNone(claude_failure_result("claude_off", None, "", []).error_detail)

    def test_the_checks_before_sending_to_claude(self):
        from services import llm_service as ls

        alerts = []
        with mock.patch.object(ls, "switches", SimpleNamespace(current=lambda: SimpleNamespace(claude_mode="on"))), \
                mock.patch.object(ls, "local_guardrails_text", lambda: "只給本地"), \
                mock.patch.object(ls.owner_alerts, "emit", lambda *a, **k: alerts.append(a[:2])):
            ls.check_claude_request(["人設"], "claude-x")
            with self.assertRaises(ClaudeUnavailable) as ctx:
                ls.check_claude_request(["人設", "…只給本地…"], "claude-x")
            self.assertEqual("claude_guardrail", ctx.exception.kind)
            self.assertEqual([("claude_guardrail", "claude-x")], alerts)
        with mock.patch.object(ls, "switches", SimpleNamespace(current=lambda: SimpleNamespace(claude_mode="off"))):
            with self.assertRaises(ClaudeUnavailable) as ctx:
                ls.check_claude_request(["人設"], "claude-x")
            self.assertEqual("claude_off", ctx.exception.kind)

    def test_claude_ready_kind(self):
        from services import llm_service as ls

        for mode, kind in (("on", None), ("off", "claude_off")):
            with self.subTest(mode=mode), \
                    mock.patch.object(ls, "switches", SimpleNamespace(current=lambda: SimpleNamespace(claude_mode=mode))):
                self.assertEqual(kind, ls.claude_ready_kind())
                if kind is None:
                    ls._claude_ready()
                else:
                    with self.assertRaises(ClaudeUnavailable) as ctx:
                        ls._claude_ready()
                    self.assertEqual(kind, ctx.exception.kind)


class HermesMappingTests(unittest.TestCase):
    """一題交給 Hermes：送的跟本地模型收到的是同一份；做完的樣子換成 `generate_reply` 一樣的結果、`local_reason` 照用。"""

    def bundle(self, images=None):
        user = {"role": "user", "content": "<latest>問題</latest>"}
        if images:
            user["images"] = images
        return PromptBundle(messages=[{"role": "system", "content": "人設與規則"}, user], prompt_record_log="log")

    def test_the_input(self):
        from services.llm_service import hermes_job_input

        self.assertEqual(("人設與規則", "<latest>問題</latest>"), hermes_job_input(self.bundle()))
        png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8).decode()
        with mock.patch("llm.client.anthropic_client.to_png_first_frame", return_value=b"\x89PNG\r\n\x1a\n"):
            instructions, message = hermes_job_input(self.bundle([png, base64.b64encode(b"GIF89a").decode()]))
        self.assertEqual("人設與規則", instructions)
        parts = message[0]["content"]
        self.assertEqual("user", message[0]["role"])
        self.assertEqual(["image_url", "image_url", "text"], [p["type"] for p in parts], "圖在文字前面")
        self.assertTrue(all(p["image_url"]["url"].startswith("data:image/png;base64,") for p in parts[:2]), "GIF 轉成 PNG")
        self.assertEqual("<latest>問題</latest>", parts[2]["text"])

    def test_the_result(self):
        from llm.sponsor.thread_chat import (
            REASON_NIGHTLY_QUOTA, REASON_PAUSED, REASON_PERSON_DAY_QUOTA, REASON_PERSON_QUOTA, REASON_POOL_QUOTA,
            REASON_UNAVAILABLE, local_reason,
        )
        from services.llm_service import _CLAUDE_REPLY_DEFAULT, hermes_reply_result

        ok = hermes_reply_result("completed", "答案", None, None, self.bundle())
        self.assertEqual(("答案", None, "log"), (ok.reply, ok.error_kind, ok.prompt_record_log))
        cases = [
            (("completed", "我沒辦法回答", None, "cyber"), "claude_refusal", "cyber", None),
            (("completed", "", None, "refusal"), "claude_refusal", None, None),
            (("completed", "Hermes 的錯誤說明", ("claude_quota", "user"), None), "claude_quota", "user", REASON_PERSON_QUOTA),
            (("completed", "", ("claude_quota", "user_today"), None), "claude_quota", "user_today", REASON_PERSON_DAY_QUOTA),
            (("failed", "", ("claude_quota", "pool"), None), "claude_quota", "pool", REASON_POOL_QUOTA),
            (("failed", "", ("claude_quota", "nightly"), None), "claude_quota", "nightly", REASON_NIGHTLY_QUOTA),
            (("completed", "", ("claude_off", None), None), "claude_off", None, REASON_PAUSED),
            (("start_failed", "", None, None), "claude_unavailable", "hermes_start_failed", REASON_UNAVAILABLE),
            (("timeout", "半句", None, None), "claude_unavailable", "hermes_timeout", REASON_UNAVAILABLE),
            (("completed", "  ", None, None), "claude_unavailable", "hermes_empty", REASON_UNAVAILABLE),
        ]
        for args, kind, detail, reason in cases:
            with self.subTest(args=args):
                result = hermes_reply_result(*args, self.bundle())
                self.assertEqual((kind, detail, reason), (result.error_kind, result.error_detail, local_reason(result)))
                self.assertEqual(CLAUDE_REPLIES.get(kind, _CLAUDE_REPLY_DEFAULT), result.reply, "跟 generate_reply 同一句")


class ClaudeOnlyViaHermesTests(unittest.IsolatedAsyncioTestCase):
    """Claude 的模型交到 bot 的送出路徑：送出前擋下，不會被當成本地模型的名稱送到後端。"""

    ask = GenerateReplyToolTests.ask

    def setUp(self):
        GenerateReplyToolTests.setUp(self)
        self.blocked = ClaudeUnavailable("Claude 只經 Hermes 送", kind="claude_unavailable", detail="not_via_hermes")
        self.svc._resolve_runtime_model = lambda model: "claude-x"

    async def test_the_send_path_refuses_a_claude_model_before_the_backend(self):
        from services import llm_service as ls

        svc = LLMService.__new__(LLMService)
        svc._client = SimpleNamespace(chat_completion=mock.AsyncMock(side_effect=AssertionError("送到本地後端了")))
        svc._needs_swap = lambda model: False
        with mock.patch.object(ls, "is_claude_model", lambda model: model == "claude-x"), \
                mock.patch.object(ls, "stream_exclusive", mock.Mock(side_effect=AssertionError("拿了 GPU 閘門"))):
            for model in ("claude-x", "gpt-6.2-sol"):
                with self.subTest(model=model), self.assertRaises(ClaudeUnavailable) as ctx:
                    await svc._chat_completion_checked(model=model, messages=[{"role": "user", "content": "嗨"}],
                                                       temperature=0.8, top_p=0.9, timeout=60, extra_body_for=lambda m: {},
                                                       trace_label="t")
                self.assertEqual(("claude_unavailable", "not_via_hermes"), (ctx.exception.kind, ctx.exception.detail))
        svc._client.chat_completion.assert_not_awaited()

    async def test_generate_reply_reports_it_without_any_fallback(self):
        async def chat_with_tools(**kwargs):
            raise self.blocked

        self.svc.chat_with_tools = chat_with_tools
        self.svc.chat_raw = mock.AsyncMock(side_effect=self.blocked)
        for runner in (FakeRunner(), None):
            with self.subTest(tools=runner is not None):
                self.svc.chat_raw.reset_mock()
                with self.assertLogs("services.llm_service", "WARNING"):
                    result = await self.ask(runner, max_tokens=4096, images=["aGVsbG8="])
                self.assertEqual(("claude_unavailable", "not_via_hermes"), (result.error_kind, result.error_detail))
                self.assertEqual("⚠️ 所選模型暫時用不了，請稍後再試。", result.reply)
                self.assertEqual(0 if runner is not None else 1, self.svc.chat_raw.await_count,
                                 "帶工具的那次不改用不帶工具的呼叫；不帶工具的只送一次（不退成 PNG 重送）")


if __name__ == "__main__":
    unittest.main()
