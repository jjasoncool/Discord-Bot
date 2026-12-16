"""人格 agent 的執行迴圈（`llm/persona/agent/agent.py`）。
agent 是黑箱，它回的狀態是除錯與算失敗率唯一的依據。

守的底線：
  - 各種模型行為都收斂成明確的狀態（ok、max_steps、no_tools、rejected_schema、context_exceeded、timeout、error）
  - 收集步與產出步都帶輸出上限；第 1 步不叫工具重叫一次，再不叫就不進產出
  - 例外也收斂成狀態、不往外拋：批次裡一個人失敗不能波及其他人
  - 工具結果用 `role:"tool"`＋正確的 `tool_call_id` 回填，不然模型接不上；那一步有思考就跟著放回
  - 收集階段一律不思考：選下一個工具是機械決策，選項已被 schema 限死
  - 群友暱稱表附在指示後面、跟共用規則檔講同一張表：不然模型會把叫人的暱稱寫成某人的口頭禪

同檔另有沿用舊描述（keep）與佐證、思考與 token 預算、工具分派幾組。模型與資料庫都是假的。
"""

import asyncio
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.client.http_client import LlmTimeoutError  # noqa: E402
from llm.persona.agent import agent, store, tools  # noqa: E402
from services.llm_service import ChatMessageResult  # noqa: E402

ALICE = "1001"
VALID_DIFF = json.dumps({
    "user_id": ALICE,
    "changes": [{
        "type": "add", "trait": "吐槽擔當", "text": "習慣用反話虧隊友",
        "reason": "現場對方跟著笑", "evidence_msg_ids": ["m1"],
    }],
    "confidence": "high",
    "notes": "",
}, ensure_ascii=False)


def tool_call(name, arguments, call_id="call_1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


def says(content="", tool_calls=None):
    return ChatMessageResult(
        content=content, tool_calls=tool_calls or [],
        finish_reason="tool_calls" if tool_calls else "stop", usage={},
    )


def reads():
    """收集的一步：叫一次工具。第 1 步沒叫工具會被重叫、再不叫就收掉，要進產出的腳本從這步開始。"""
    return says(tool_calls=[tool_call("get_messages", '{"user_id": "1001"}')])


class FakeService:
    """依序吐出預先排好的回應，並記錄每次呼叫的參數。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def chat_with_tools(self, **kwargs):
        # messages 是傳參考、迴圈會持續 append，直接存會拿到最終狀態而非「當下送出的內容」
        self.calls.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        if not self.script:
            return says(VALID_DIFF)      # 排好的回應用完就一直回合法的 diff，迴圈多走幾步也收得了尾
        nxt = self.script.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def fake_ctx(payload='{"messages": []}'):
    return tools.ToolContext.build(
        guild_id=1, allowed_ids=[ALICE], fetch=lambda sql, params: []
    )


def run(service, **kwargs):
    kwargs.setdefault("user_id", ALICE)
    kwargs.setdefault("ctx", fake_ctx())
    kwargs.setdefault("model", "test-model")
    return asyncio.run(agent.run_for_user(llm_service=service, **kwargs))


class HappyPathTests(unittest.TestCase):
    def test_collects_then_produces_diff(self):
        svc = FakeService([
            says(tool_calls=[tool_call("get_current_persona", '{"user_id": "1001"}')]),
            says(tool_calls=[tool_call("get_messages", '{"user_id": "1001", "days": 7}')]),
            says("看夠了"),          # 不再呼叫工具 → 跳出收集
            says(VALID_DIFF),        # 產出階段
        ])
        result = run(svc)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.diff["changes"][0]["trait"], "吐槽擔當")
        self.assertEqual([t.tool for t in result.trace],
                         ["get_current_persona", "get_messages"])

    def test_tool_results_are_fed_back_with_call_id(self):
        svc = FakeService([
            says(tool_calls=[tool_call("get_messages", '{"user_id": "1001"}', "abc123")]),
            says("夠了"),
            says(VALID_DIFF),
        ])
        run(svc)
        # 第二次呼叫模型時，messages 必須已包含 assistant(tool_calls) + tool(結果)
        messages = svc.calls[1]["messages"]
        assistant = messages[-2]
        tool_msg = messages[-1]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["tool_calls"][0]["id"], "abc123")
        self.assertEqual(tool_msg["role"], "tool")
        self.assertEqual(tool_msg["tool_call_id"], "abc123")
        self.assertEqual(tool_msg["name"], "get_messages")

    def test_a_collect_step_s_thought_goes_back_with_its_call(self):
        # 收集步關著思考，平常沒得帶；後端照樣回了思考時要跟著放回，不然下一步看不到自己前面想過的
        thought = ChatMessageResult(content="", tool_calls=[tool_call("get_messages", '{"user_id": "1001"}')],
                                    finish_reason="tool_calls", usage={}, reasoning="先看最近七天",
                                    reasoning_key="reasoning_content")
        svc = FakeService([thought, says("夠了"), says(VALID_DIFF)])
        run(svc)
        self.assertEqual("先看最近七天", svc.calls[1]["messages"][-2].get("reasoning_content"))

    def test_final_step_gets_a_longer_timeout(self):
        """產出步驟若開 thinking 會吐數千推理 token，300 秒預設不夠。"""
        svc = FakeService([reads(), says("夠了"), says(VALID_DIFF)])
        run(svc)
        self.assertEqual(svc.calls[-1]["timeout"], agent.FINAL_TIMEOUT_SECONDS)
        self.assertNotIn("timeout", svc.calls[0])

    def test_collecting_never_thinks_and_producing_follows_the_switch(self):
        """收集階段一律關 thinking；產出階段跟著 `FINAL_STEP_THINKING`。

        產出階段預設也是關的——mock benchmark（四陷阱各兩次）顯示開關對品質沒有可測
        差異，開啟那組反而出現一次自相矛盾，代價卻是慢 4.5 倍；真實資料上更是三戰三敗
        （推理把 context 用光）。開關保留，日後想比較隨時能開。
        """
        svc = FakeService([
            says(tool_calls=[tool_call("get_messages", '{"user_id": "1001"}')]),
            says("夠了"),
            says(VALID_DIFF),
        ])
        run(svc)
        self.assertTrue(all(c["think"] is False for c in svc.calls[:-1]),
                        "收集階段必須關閉 thinking")
        self.assertIs(svc.calls[-1]["think"], agent.FINAL_STEP_THINKING,
                      "產出階段要跟著開關，不是寫死")
        self.assertIn("response_format", svc.calls[-1])
        self.assertNotIn("response_format", svc.calls[0])
        self.assertIn("tools", svc.calls[0])


class GuardrailTests(unittest.TestCase):
    """收手與出錯：步數或 token 預算用完照樣產出 diff；輸出不是 JSON、模型出錯收斂成狀態，不往外丟。"""

    def test_max_steps_still_produces_diff_but_flags_status(self):
        svc = FakeService(
            [says(tool_calls=[tool_call("get_messages", '{"user_id": "1001"}')])] * 3
            + [says(VALID_DIFF)]
        )
        result = run(svc, max_steps=3)
        self.assertEqual(result.status, "max_steps")
        self.assertIsNotNone(result.diff)
        self.assertEqual(result.steps, 3)

    def test_token_budget_stops_collection_early(self):
        big = '{"messages": [' + '"x"' * 4000 + ']}'
        svc = FakeService([
            says(tool_calls=[tool_call("get_messages", '{"user_id": "1001"}')]),
            says(VALID_DIFF),
        ])
        ctx = tools.ToolContext.build(
            guild_id=1, allowed_ids=[ALICE],
            fetch=lambda sql, params: [("m1", "c1", "2026-08-01T00:00:00+00:00", ALICE, big)],
        )
        result = run(svc, ctx=ctx, token_budget=100)
        self.assertEqual(result.steps, 1, "預算用盡後不該再收集")
        self.assertIsNotNone(result.diff)
        # 產出階段的提示要告知模型不能再撈資料
        self.assertIn("已達上限", svc.calls[-1]["messages"][-1]["content"])

    def test_unparsable_final_output_is_rejected(self):
        svc = FakeService([reads(), says("夠了"), says("這不是 JSON")])
        result = run(svc)
        self.assertEqual(result.status, "rejected_schema")
        self.assertIsNone(result.diff)
        self.assertIn("JSON", result.error)
        self.assertNotIn("輸出上限", result.error, "沒撞上限的不能標成被截斷")

    def test_llm_failure_becomes_status_not_exception(self):
        svc = FakeService([RuntimeError("backend wedged")])
        result = run(svc)
        self.assertEqual(result.status, "error")
        self.assertIn("RuntimeError", result.error)
        self.assertGreaterEqual(result.duration_ms, 0)


class OutputCapTests(unittest.TestCase):
    """兩種步驟都帶輸出上限：沒有上限時，寫個不停的那次要跑到逾時才放棄、白佔顯示卡。"""

    def test_each_step_sends_its_cap(self):
        svc = FakeService([reads(), says("夠了"), says(VALID_DIFF)])
        run(svc)
        self.assertEqual([c["max_tokens"] for c in svc.calls[:-1]], [agent.COLLECT_MAX_TOKENS] * 2)
        self.assertEqual(svc.calls[-1]["max_tokens"], agent.FINAL_MAX_TOKENS)

    def test_output_cut_at_the_cap_is_rejected_without_a_retry(self):
        """寫到上限的 JSON 被截斷：記成解析失敗、不重答；log 要留結尾，才看得出在哪裡打轉。"""
        cut = ChatMessageResult(
            content='{"user_id": "1001", "changes": [' + '{"note": "又說一次"},' * 400 + '{"note": "寫到這裡被切',
            tool_calls=[], finish_reason="length", usage={},
        )
        svc = FakeService([reads(), says("夠了"), cut])
        with self.assertLogs(agent.logger, "ERROR") as logs:
            result = run(svc)
        self.assertEqual(result.status, "rejected_schema")
        self.assertIsNone(result.diff)
        self.assertIn("輸出上限", result.error)
        self.assertEqual(len(svc.calls), 3, "撞到上限不重答")
        line = next(m for m in logs.output if "解析失敗" in m)
        self.assertIn('"changes": [', line, "開頭")
        self.assertIn("寫到這裡被切", line, "結尾")


class FirstStepWithoutToolsTests(unittest.TestCase):
    """第 1 步就不叫工具：手上沒有任何資料，進產出也寫不出版本，只是白跑一次最長的那步。"""

    def test_first_step_is_asked_once_more(self):
        svc = FakeService([says("我直接回答"), reads(), says("夠了"), says(VALID_DIFF)])
        result = run(svc)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.steps, 2)
        self.assertEqual(svc.calls[1]["messages"], svc.calls[0]["messages"],
                         "重叫的是同一步，沒叫工具的那次回答不接上去")

    def test_still_no_tools_stops_before_producing(self):
        svc = FakeService([says("我直接回答"), says("還是直接回答")])
        result = run(svc)
        self.assertEqual(result.status, "no_tools")
        self.assertIsNone(result.diff)
        self.assertEqual(len(svc.calls), 2)
        self.assertFalse(any("response_format" in c for c in svc.calls), "不進產出")
        self.assertTrue(store._is_failure(result.status, None), "算失敗：一直這樣的人才會被隔離、浮出來")

    def test_later_steps_are_not_asked_again(self):
        svc = FakeService([reads(), says("夠了"), says(VALID_DIFF)])
        result = run(svc)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(svc.calls), 3, "第 2 步之後不叫工具就是看夠了，直接產出")


class TimeoutTests(unittest.TestCase):
    """逾時自成一種狀態（連續失敗不算它，見 store 的測試），是預期中的失敗、不印 traceback。"""

    def test_timeout_in_either_phase(self):
        timed_out = LlmTimeoutError("POST /chat/completions timed out")
        for phase, script in (("收集", [timed_out]), ("產出", [reads(), says("夠了"), timed_out])):
            with self.subTest(phase=phase):
                with self.assertLogs(agent.logger, "INFO") as logs:
                    result = run(FakeService(script))
                self.assertEqual(result.status, store.TIMEOUT)
                self.assertIn("LlmTimeoutError", result.error)
                self.assertIsNone(result.diff)
                self.assertFalse(any(r.exc_info for r in logs.records), "不印 traceback")


class ContextExceededTests(unittest.TestCase):
    """context 不足時直接放棄，不產出降級結果。

    裁掉舊的工具結果再重試的話，模型手上只剩空殼，卻會回一個格式正確、理由充分、
    confidence 標 low 的「資料不足」——假陰性，不看 trace 分不出來。批次任務明晚會重跑，
    沒有理由接受被削過的輸入。
    """

    class ContextError(Exception):
        detail = '{"error": {"message": "Context size has been exceeded."}}'

    def test_context_error_becomes_its_own_status(self):
        svc = FakeService([reads(), says("夠了"), self.ContextError("HTTP 500")])
        result = run(svc)
        self.assertEqual(result.status, "context_exceeded")
        self.assertIsNone(result.diff, "不得產出降級結果")

    def test_context_error_is_not_retried(self):
        svc = FakeService([self.ContextError("HTTP 500"), says(VALID_DIFF)])
        result = run(svc)
        self.assertEqual(result.status, "context_exceeded")
        self.assertEqual(len(svc.calls), 1, "不重試——重試等於送出被削過的輸入")

    def test_other_errors_still_map_to_error(self):
        svc = FakeService([RuntimeError("something else")])
        self.assertEqual(run(svc).status, "error")

    def test_fixed_overhead_counted_in_budget(self):
        """工具宣告每次呼叫都重送，不計入會系統性低估約 1,500 token。"""
        svc = FakeService([reads(), says("夠了"), says(VALID_DIFF)])
        result = run(svc)
        self.assertGreater(result.estimated_tokens, 800,
                           "起始預算至少要含 system prompt + 工具宣告")


class PromptLayeringTests(unittest.TestCase):
    """prompt 是三層疊加，不是自己複製一份。

    agent 的 prompt 若自己抄一份角色設定、繁中限制、不編造、表情規則、描述品質規則，
    日後調整其中一邊就會靜默分岔。
    這些測試守住「共用的是檔案」這個結構。
    """

    def test_system_prompt_contains_all_three_layers(self):
        sp = agent.load_prompts()["system_prompt"]
        self.assertIn("社群觀察專家", sp, "① 沿用萃取的角色設定")
        self.assertIn(":xxx:", sp, "① 沿用萃取的自訂表情規則")
        self.assertIn("嚴禁出現", sp, "② 沿用共用的描述品質規則")
        self.assertIn("互損型", sp, "③ agent 專屬的互損文化判讀")
        self.assertIn("get_conversation", sp, "③ agent 專屬的工具工作流")

    def test_agent_layer_does_not_duplicate_shared_rules(self):
        """agent 自己的檔案不該再抄一份共用規則。"""
        import json as _json
        from pathlib import Path

        own = _json.loads(
            Path("/app/settings/prompts/persona_agent_prompt.json").read_text(
                encoding="utf-8"
            )
        )
        layer = own["system_layer"]
        for duplicated in ("常用貼圖表達情感", ":xxx:", "只能使用繁體中文"):
            self.assertNotIn(
                duplicated, layer,
                f"「{duplicated}」屬於共用層，agent 層不該再抄一份",
            )


    def test_description_rules_file_is_not_empty(self):
        from llm.persona.personality_extractor import load_description_rules

        self.assertGreater(len(load_description_rules()), 50)


class NicknameNoteTests(unittest.TestCase):
    """真實案例：KaTsuO 被寫成「『喵』語尾是他的口頭禪」，其實他是在叫阿喵（柔柔喵）。旁人在工具
    回傳裡只是「他人1」，模型分不出哪些詞是在叫人，所以每次執行都附上群友暱稱表。"""

    NOTE = agent.nickname_note({"9": ("❤️柔柔喵❤️-時渺", ["柔喵", "阿喵"]), "8": ("阿狗", ["阿狗"])})

    def test_note_lists_each_member_with_nicknames(self):
        self.assertIn("❤️柔柔喵❤️-時渺：柔喵、阿喵", self.NOTE)
        self.assertIn("阿狗：阿狗", self.NOTE)
        self.assertEqual(agent.nickname_note({}), "", "沒有人有暱稱就不附")

    def test_target_is_marked_and_listed_first(self):
        """真實案例：指示只有 user_id，模型不知道本人叫什麼——別人喊糯糯「一野」，被寫成另一個人的暱稱。"""
        note = agent.nickname_note({"8": ("克羅", []), "9": ("糯糯 弗糯糯", ["一野shout死你"])}, target_id="9")
        lines = note.splitlines()
        self.assertEqual(lines[1], "- 糯糯 弗糯糯：一野shout死你（本人）")
        self.assertEqual(lines[2], "- 克羅")
        self.assertNotIn("9", "".join(lines[1:]).replace("糯糯", ""), "不放 user_id：會被抄成證據")

    def test_note_follows_the_instruction(self):
        svc = FakeService([says("看夠了"), says(VALID_DIFF)])
        ctx = tools.ToolContext.build(guild_id=1, allowed_ids=[ALICE], fetch=lambda sql, params: [],
                                      nickname_note=self.NOTE)
        run(svc, ctx=ctx)
        instruction = svc.calls[0]["messages"][1]["content"]
        self.assertIn(ALICE, instruction)
        self.assertIn("柔喵、阿喵", instruction)

    def test_without_note_the_instruction_is_unchanged(self):
        svc = FakeService([says("看夠了"), says(VALID_DIFF)])
        run(svc)
        self.assertNotIn("群友的稱呼", svc.calls[0]["messages"][1]["content"])

    def test_shared_rules_refer_to_the_same_table(self):
        """規則檔教模型怎麼用這張表，靠的是表頭名稱；改了一邊另一邊要跟著改。"""
        from llm.persona.personality_extractor import load_description_rules

        header = self.NOTE.splitlines()[0]
        table_name = header[:header.index("】") + 1]
        self.assertIn(table_name, load_description_rules())
        self.assertIn("不是口頭禪", load_description_rules())
        self.assertIn("本人", load_description_rules(), "表上標本人，規則要講那是誰")


class ThinkingBudgetTests(unittest.TestCase):
    """thinking 需要 context 才想得完，而 prompt 與生成是共用同一個 context。

    實測一次：prompt 22,379 + 推理 10,387 ＝ 32,766，`finish_reason=length`、
    `content` 全空——不是失敗，是「想太久，還沒開始寫答案就沒紙了」。
    純估算擋不住（當時估 14,501、實際 22,379），所以預算以伺服器回報的
    `usage.prompt_tokens` 為準。
    """

    def test_budget_follows_server_reported_tokens(self):
        """伺服器回報的實際值要覆蓋估算，否則低估 1.5 倍還不自知。

        估算說「才幾十個 token」，伺服器說「已經 14,200」（預算 14,000）——以伺服器為準才會停手。
        """
        svc = FakeService([
            ChatMessageResult(
                content="", tool_calls=[tool_call("get_messages", '{"user_id": "1001"}')],
                finish_reason="tool_calls", usage={"prompt_tokens": 14200},
            ),
            says(VALID_DIFF),  # 預算用盡後直接進產出階段
        ])
        ctx = tools.ToolContext.build(
            guild_id=1, allowed_ids=[ALICE],
            fetch=lambda sql, params: [
                ("m1", "c1", "2026-08-01T00:00:00+00:00", ALICE, "字" * 100)
            ],
        )
        result = run(svc, ctx=ctx, token_budget=14000)
        # 伺服器說已 14,200（超過 14,000 預算）→ 批量工具被擋、本步無執行 → 停止收集
        self.assertEqual(result.steps, 1)
        self.assertIsNotNone(result.diff)
        self.assertIn("已達上限", svc.calls[-1]["messages"][-1]["content"])

    def test_falls_back_to_no_thinking_when_context_runs_out(self):
        """thinking 開著時才需要這條保底：輸入完全沒動，只是少了深思。

        與「裁掉資料再問」是兩回事——那個會產出假陰性，這個只是品質降一級且有旗標。
        """
        from services.llm_service import LLMAPIError

        # 想光的是 context 時服務層回 empty_content，想光的是輸出上限時回 length
        for kind in ("empty_content", "length"):
            with self.subTest(kind=kind):
                svc = FakeService([
                    reads(),
                    says("夠了"),
                    LLMAPIError("沒有產出內容", kind=kind),
                    says(VALID_DIFF),
                ])
                with mock.patch.object(agent, "FINAL_STEP_THINKING", True):
                    result = run(svc)
                self.assertEqual(result.status, "ok")
                self.assertTrue(result.thinking_exhausted, "必須標記，評測時要分開看")
                self.assertIsNotNone(result.diff)
                self.assertIs(svc.calls[-1]["think"], False, "重試要關掉 thinking")
                self.assertIs(svc.calls[-2]["think"], True, "第一次仍要開 thinking")

    def test_empty_content_is_a_real_error_when_thinking_is_off(self):
        """thinking 本來就關著還空 content → 是真的異常，不該吞掉當成「想太久」。"""
        from services.llm_service import LLMAPIError

        svc = FakeService([
            reads(),
            says("夠了"),
            LLMAPIError("空 content 且無 tool_calls", kind="empty_content"),
        ])
        result = run(svc)
        self.assertEqual(result.status, "error")
        self.assertFalse(result.thinking_exhausted)

    def test_other_api_errors_are_not_retried(self):
        from services.llm_service import LLMAPIError

        svc = FakeService([reads(), says("夠了"), LLMAPIError("無 choices", kind="no_choices")])
        result = run(svc)
        self.assertEqual(result.status, "error")
        self.assertFalse(result.thinking_exhausted)


class EstimateCalibrationTests(unittest.TestCase):
    """估算的自我校正。

    **這組測試存在的原因**：校正分支只在上一輪有待估的增量（pending）、伺服器回報又有成長時
    才走得到，假資料不刻意造就永遠沒執行過；裡面名字打錯也只有執行時才會 `NameError`
    （`py_compile` 抓不到）。這組確保它真的跑到。**沒被執行過的分支等於沒測。**
    """

    def _svc(self, usages):
        return FakeService([
            ChatMessageResult(
                content="",
                tool_calls=[tool_call("get_messages", '{"user_id": "1001"}')],
                finish_reason="tool_calls", usage={"prompt_tokens": u},
            )
            for u in usages
        ] + [says(VALID_DIFF)])

    def _ctx(self, chars):
        return tools.ToolContext.build(
            guild_id=1, allowed_ids=[ALICE],
            fetch=lambda sql, params: [
                ("m1", "c1", "2026-08-01T00:00:00+00:00", ALICE, "字" * chars)
            ],
        )

    def test_calibration_branch_actually_runs(self):
        """最基本的一條：走得到那段程式碼，不會 NameError。"""
        result = run(self._svc([1000, 3000]), ctx=self._ctx(200), token_budget=99999)
        self.assertIn(result.status, ("ok", "max_steps"))
        self.assertIsNotNone(result.diff)

    def test_scale_is_computed_from_the_observed_growth(self):
        """伺服器說長了 2,000、我們只估了幾百 → 係數應該被放大到上限。

        直接驗係數本身，不去推測步數——步數受預算、search 保留額度、假資料長度
        多個門檻交互影響，斷言步數只會測到我自己的算術。
        """
        with self.assertLogs(level="INFO") as logs:
            run(self._svc([1000, 3000]), ctx=self._ctx(200), token_budget=99999)
        calib = [m for m in logs.output if "估算校正" in m]
        self.assertTrue(calib, "校正分支必須真的被執行到")
        lo, hi = agent.ESTIMATE_SCALE_RANGE
        self.assertIn(f"係數 {hi:.2f}", calib[0],
                      "低估近 10 倍 → 係數應被夾在上限")

    def test_scale_is_clamped(self):
        """單次異常不該把係數帶到離譜的值。"""
        lo, hi = agent.ESTIMATE_SCALE_RANGE
        self.assertGreaterEqual(lo, 1.0)
        self.assertLessEqual(hi, 10.0)


class SearchReserveTests(unittest.TestCase):
    """預算用盡後仍要放行 search_messages。

    實測：模型在最後一步搜「PY」「米拉」「機械」——問題問得完全正確，卻正好撞上預算
    用盡，三個都回佔位字串，只好寫「無法確認」。但那些詞在 14 天內都還在（PY 出現
    14 次）。search 回傳小、是查證用的，不該跟批量撈資料搶同一份額度。
    """

    def _svc(self, tool_name):
        return FakeService([
            ChatMessageResult(
                content="", tool_calls=[tool_call(tool_name, '{"user_id": "1001", "keyword": "PY"}')],
                finish_reason="tool_calls", usage={"prompt_tokens": 12500},
            ),
            says(VALID_DIFF),
        ])

    def _ctx(self):
        return tools.ToolContext.build(
            guild_id=1, allowed_ids=[ALICE],
            fetch=lambda sql, params: [
                ("m1", "c1", "2026-08-01T00:00:00+00:00", ALICE, "PY")
            ],
        )

    def test_search_runs_past_the_budget(self):
        svc = self._svc("search_messages")
        result = run(svc, ctx=self._ctx(), token_budget=12000)
        payload = result.trace[0].result_preview
        self.assertNotIn("已達本次資料上限", payload, "search 應該走保留額度被放行")

    def test_bulk_tools_still_blocked(self):
        svc = self._svc("get_messages")
        result = run(svc, ctx=self._ctx(), token_budget=12000)
        self.assertIn("已達本次資料上限", result.trace[0].result_preview,
                      "批量工具沒有保留額度，照樣要擋")


class FailureCountingTests(unittest.TestCase):
    """連續失敗計數不該把「資料不足」算成失敗。

    話少的人本來就會 `confidence=low`。把它算成失敗，預算會一路降 70% → 50% →
    第三次隔離——而他們正是最需要多撈資料的族群，方向剛好相反。
    """

    def test_low_confidence_is_not_a_failure(self):
        from llm.persona.agent.store import _is_failure

        self.assertFalse(_is_failure("ok", None))
        self.assertFalse(
            _is_failure("ok", "confidence=low（模型自認資料不足，不寫入新版本）"),
            "資料不足是合法結果，不是失敗",
        )

    def test_real_problems_still_count(self):
        from llm.persona.agent.store import _is_failure

        self.assertTrue(_is_failure("ok", "沒有任何一項通過驗證"))
        self.assertTrue(_is_failure("error", None))
        self.assertTrue(_is_failure("context_exceeded", None))
        self.assertTrue(_is_failure("max_steps", None))


class BlockingCallTests(unittest.TestCase):
    """async 進入點裡的同步 DB 呼叫必須走 executor。

    `store`、`validation`、`batch.select_targets` 走同步 psycopg2；直接在 async 裡呼叫
    會卡住整個 event loop（音樂、Discord 心跳、插話全停）。批次跑 10 人就是 60 次阻塞，
    而 `select_targets` 那句實測就要 1 秒。
    掃 AST 而不是靠人記得——這種錯誤不會報錯，只會讓 bot 間歇性卡頓。

    **掃描對象是清單而不是單一函式**：每個 async 進入點都要列，只掃一支的話，另一支
    （例如 `run_batch`）裸呼叫 `select_targets` 不會被擋。
    新的 async 進入點要同時加進 `ASYNC_ENTRYPOINTS` 與 `modules`；它用到、不帶模組名的同步 DB 函式加進 `bare_names`。
    """

    #: (顯示名稱, 函式名, 不可以直接 模組.xxx() 呼叫的同步模組)
    ASYNC_ENTRYPOINTS = [
        ("agent.run_and_persist", "run_and_persist", {"store", "validation"}),
        ("batch.run_batch", "run_batch", {"store", "validation"}),
        ("publish.run_publish", "run_publish", {"store", "validation"}),
    ]

    def test_no_bare_sync_db_call_in_async(self):
        import ast
        import inspect

        from llm.persona.agent import batch, publish

        modules = {"run_and_persist": agent, "run_batch": batch, "run_publish": publish}
        # 裸呼叫的同步函式（非 module.attr 形式）也要擋
        bare_names = {"select_targets", "load_guild_state", "build_plans"}
        offenders = []
        for label, attr, banned in self.ASYNC_ENTRYPOINTS:
            src = inspect.getsource(getattr(modules[attr], attr))
            for node in ast.walk(ast.parse(src.lstrip())):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if (
                    isinstance(fn, ast.Attribute)
                    and isinstance(fn.value, ast.Name)
                    and fn.value.id in banned
                ):
                    offenders.append(f"{label}: {fn.value.id}.{fn.attr} (line {node.lineno})")
                elif isinstance(fn, ast.Name) and fn.id in bare_names:
                    offenders.append(f"{label}: {fn.id}() (line {node.lineno})")
        self.assertEqual(
            offenders, [],
            f"這些同步 DB 呼叫沒有走 executor，會卡住 event loop：{offenders}",
        )


class DispatchTests(unittest.TestCase):
    """模型填錯東西時，要回錯誤 JSON 讓它自行修正，而不是中斷 loop。"""

    def test_unknown_tool(self):
        payload = json.loads(tools.dispatch(fake_ctx(), name="get_everything", arguments="{}"))
        self.assertIn("error", payload)
        self.assertIn("get_messages", payload["error"])

    def test_malformed_arguments_json(self):
        payload = json.loads(
            tools.dispatch(fake_ctx(), name="get_messages", arguments="{user_id: 1001")
        )
        self.assertIn("error", payload)

    def test_unexpected_keyword(self):
        payload = json.loads(tools.dispatch(
            fake_ctx(), name="get_messages",
            arguments='{"user_id": "1001", "sort_by": "vibes"}',
        ))
        self.assertIn("error", payload)
        self.assertIn("參數不符", payload["error"])

    def test_routes_to_the_right_tool(self):
        payload = json.loads(tools.dispatch(
            fake_ctx(), name="get_messages", arguments='{"user_id": "1001", "days": 3}'
        ))
        self.assertEqual(payload["days"], 3)


class ToolDefinitionTests(unittest.TestCase):
    def test_all_four_tools_declared_and_dispatchable(self):
        names = [t["function"]["name"] for t in tools.TOOL_DEFINITIONS]
        self.assertEqual(sorted(names), [
            "get_conversation", "get_current_persona", "get_messages", "search_messages",
        ])
        for name in names:
            self.assertIn(name, tools._TOOL_FUNCS, f"{name} 有宣告卻無法派發")

    def test_conversation_description_explains_why_it_matters(self):
        """描述是寫給模型看的：不強調「碎片讀不出語氣」，它會懶得呼叫這支。"""
        desc = next(
            t["function"]["description"] for t in tools.TOOL_DEFINITIONS
            if t["function"]["name"] == "get_conversation"
        )
        self.assertIn("語氣", desc)


class ResolveKeepsTests(unittest.TestCase):
    """`keep` 要真的是 keep——文字沿用上一版原文，不採用模型重寫的版本。

    模型標 keep 時可能連文字一起改寫（實測 43.7% 的 keep 文字變了），所以 keep 一律換回
    上一版原文，想改就得標 revise。下面兩組資料是從 `persona_agent_versions` 撈出來的真實案例。
    """

    BASE = [
        {"trait": "口頭禪", "text": "「何意味」是固定口頭禪，用來表達困惑，常搭配疑惑類表情一起發。"},
        {"trait": "貼圖使用習慣", "text": "貼圖使用極少，僅在看戲/吃瓜情境下偶爾用（吃瓜、疑惑類），情緒表達幾乎全靠打字"},
    ]

    def test_keep_restores_the_original_wording(self):
        """真實案例：標 keep 卻多寫了「或無言」。"""
        out = agent.resolve_keeps([
            {"type": "keep", "ref": 1,
             "text": "「何意味」是固定口頭禪，用來表達困惑或無言，常搭配疑惑類表情一起發。"},
        ], self.BASE)
        self.assertEqual(out[0]["text"], self.BASE[0]["text"])

    def test_keep_does_not_lose_information(self):
        """真實案例：標 keep 卻把「僅在看戲/吃瓜情境」整段砍掉。"""
        out = agent.resolve_keeps([
            {"type": "keep", "ref": 2, "text": "貼圖使用極少，情緒表達幾乎全靠打字"},
        ], self.BASE)
        self.assertIn("看戲/吃瓜情境", out[0]["text"], "keep 不可以遺失資訊")

    def test_revise_keeps_the_models_text(self):
        """想改就得標 revise——那才會被記成一次真正的修正。"""
        out = agent.resolve_keeps([
            {"type": "revise", "ref": 1, "text": "改成新的說法"},
        ], self.BASE)
        self.assertEqual(out[0]["text"], "改成新的說法")

    def test_add_is_untouched(self):
        out = agent.resolve_keeps([
            {"type": "add", "ref": 0, "text": "全新的特徵"},
        ], self.BASE)
        self.assertEqual(out[0]["text"], "全新的特徵")

    def test_bad_ref_falls_back_to_the_models_text(self):
        """第一次跑是以 production 的散文為基準，沒有可指涉的項目。"""
        for bad in (0, 99, None, "x"):
            out = agent.resolve_keeps(
                [{"type": "keep", "ref": bad, "text": "模型寫的"}], self.BASE)
            self.assertEqual(out[0]["text"], "模型寫的", f"ref={bad!r} 應保留原樣")
        out = agent.resolve_keeps([{"type": "keep", "ref": 1, "text": "模型寫的"}], None)
        self.assertEqual(out[0]["text"], "模型寫的", "上一版沒有 changes 時保留原樣")

    def test_keep_restores_the_original_trait(self):
        """真實案例：一晚 17 個 keep 因為 trait 留空被退件，項目跟著消失。"""
        out = agent.resolve_keeps([{"type": "keep", "ref": 1, "trait": ""}], self.BASE)
        self.assertEqual(out[0]["trait"], "口頭禪")

    def test_models_trait_used_when_original_has_none(self):
        base = [{"trait": "", "text": "有文字沒 trait"}]
        out = agent.resolve_keeps([{"type": "keep", "ref": 1, "trait": "模型補的"}], base)
        self.assertEqual(out[0]["trait"], "模型補的")


class InheritKeepEvidenceTests(unittest.TestCase):
    """keep 沿用上一版的證據——這句話和它的依據要一直綁在一起。

    「糯糯」那項的真實經過：寫下時證據是「這個糯糯不是 此糯糯」（撐住「糾正」），
    之後每晚 keep 都從最近 7 天重挑證據，三週後只剩「我是肥糯糯..剛入坑的新手」
    這類——文字一字沒改，評審卻只看得到撐住其中一句的證據，判成「部分成立」。
    """

    BASE = [
        {"type": "add", "trait": "糯糯梗", "text": "「糯糯」是他的專屬梗",
         "evidence_msg_ids": ["1544302219510292480", "1547184851646423110"]},
        {"type": "drop", "trait": "", "text": "", "evidence_msg_ids": []},
        {"type": "keep", "trait": "肥", "text": "「肥」是常用詞", "evidence_msg_ids": ["e3"]},
    ]

    def test_original_evidence_travels_with_the_keep(self):
        out = agent.inherit_keep_evidence(
            [{"type": "keep", "ref": 1, "evidence_msg_ids": []}], self.BASE)
        self.assertEqual(out[0]["evidence_msg_ids"],
                         ["1544302219510292480", "1547184851646423110"])

    def test_new_evidence_is_appended_not_swapped(self):
        """今晚新附的接在後面——舊的不能被換掉，那正是衰減的機制。"""
        out = agent.inherit_keep_evidence(
            [{"type": "keep", "ref": 1,
              "evidence_msg_ids": ["1552306186831794217", "1547184851646423110"]}],
            self.BASE)
        self.assertEqual(out[0]["evidence_msg_ids"], [
            "1544302219510292480", "1547184851646423110", "1552306186831794217",
        ], "重複的只留一份，新的接在最後")

    def test_numbering_matches_what_the_model_saw(self):
        """編號含被 drop 掉的位置（第 2 項），ref=3 要對到第 3 個 change，不是第 2 個。"""
        out = agent.inherit_keep_evidence(
            [{"type": "keep", "ref": 3, "evidence_msg_ids": []}], self.BASE)
        self.assertEqual(out[0]["evidence_msg_ids"], ["e3"])

    def test_cap_keeps_the_oldest_and_the_newest(self):
        """上限 8＋4：最早的是這句話的依據，最新的是最近一次佐證，中間的才捨棄。"""
        base = [{"type": "add", "trait": "t", "text": "x",
                 "evidence_msg_ids": [f"old{i}" for i in range(10)]}]
        out = agent.inherit_keep_evidence(
            [{"type": "keep", "ref": 1, "evidence_msg_ids": ["new1", "new2"]}], base)
        ids = out[0]["evidence_msg_ids"]
        self.assertEqual(len(ids), agent.KEEP_EVIDENCE_HEAD + agent.KEEP_EVIDENCE_TAIL)
        self.assertEqual(ids[:8], [f"old{i}" for i in range(8)])
        self.assertEqual(ids[-2:], ["new1", "new2"])

    def test_only_keep_is_touched(self):
        """revise 不沿用：它常是在推翻原句。真實案例——原句「會主動拋出職場與產業評論
        （台積電抓工時、台奴…）」被 revise 成「不再是高頻的產業評論發起者」，沿用的話
        撐原句的證據會掛到新句底下，剛好相反。"""
        changes = [
            {"type": "revise", "ref": 1, "evidence_msg_ids": ["r"]},
            {"type": "add", "ref": 0, "evidence_msg_ids": ["a"]},
            {"type": "drop", "ref": 3, "evidence_msg_ids": []},
        ]
        self.assertEqual(agent.inherit_keep_evidence(changes, self.BASE), changes)

    def test_unresolvable_ref_is_left_alone(self):
        for base in (None, self.BASE):
            out = agent.inherit_keep_evidence(
                [{"type": "keep", "ref": 99, "evidence_msg_ids": ["m"]}], base)
            self.assertEqual(out[0]["evidence_msg_ids"], ["m"])

    def test_swapped_evidence_comes_back_from_history(self):
        """米拉第 6 項真實案例：上一版只剩被換進來的無關證據，正確的那則在更早的版本裡。"""
        text = "會用具體的商業/管理術語形容遊戲/商業決策（「智障的8:2原則還是太煩了」）"
        right, wrong = "1549060752508452916", "1550426276672577557"
        base = [{"type": "keep", "trait": "商業術語", "text": text, "evidence_msg_ids": [wrong]}]
        keep = [{"type": "keep", "ref": 1, "evidence_msg_ids": []}]

        only_prev = agent.inherit_keep_evidence(keep, base)
        self.assertEqual(only_prev[0]["evidence_msg_ids"], [wrong], "只看上一版就只有錯的")

        out = agent.inherit_keep_evidence(keep, base, {text: [right, wrong]})
        self.assertEqual(out[0]["evidence_msg_ids"], [right, wrong],
                         "寫下這句話時的依據要回來，而且排在最前面")

    def test_history_is_looked_up_by_the_original_text(self):
        """歷史用上一版的原文查，不是模型寫的 text（keep 的 text 本來就該是空的）。"""
        out = agent.inherit_keep_evidence(
            [{"type": "keep", "ref": 1, "text": "模型亂寫的", "evidence_msg_ids": []}],
            self.BASE, {"「糯糯」是他的專屬梗": ["h1"], "模型亂寫的": ["nope"]})
        self.assertEqual(out[0]["evidence_msg_ids"][0], "h1")
        self.assertNotIn("nope", out[0]["evidence_msg_ids"])

    @staticmethod
    def _sf(month, day, seq=0):
        """造出 2026 年某天（UTC 中午）的 Discord snowflake id。"""
        from datetime import datetime, timezone
        ms = int(datetime(2026, month, day, 12, tzinfo=timezone.utc).timestamp() * 1000)
        return str(((ms - 1420070400000) << 22) + seq)   # 1420070400000：Discord id 計時的起點（2015 年初，毫秒）

    def test_cap_keeps_the_newest_by_message_time_not_position(self):
        """真實案例（550519819263541258 第 3 項，歷史 17 則）。

        上一版兩則 09-20 的證據，在歷史裡排第 9、10 位（第一次被引用得早），
        依位置取「最後 4 則」會把它們和 09-21 那則一起裁掉，last_seen 倒退成 09-19。
        """
        sf = self._sf
        hist = ([sf(9, 18, k) for k in range(6)] + [sf(9, 19, k) for k in range(2)]
                + [sf(9, 20, 0), sf(9, 20, 1), sf(9, 19, 9), sf(9, 21, 0),
                   sf(9, 4, 0), sf(9, 12, 0), sf(9, 17, 0), sf(9, 17, 1), sf(9, 18, 9)])
        text = "「糯糯」是他的專屬梗"
        base = [{"type": "keep", "trait": "t", "text": text,
                 "evidence_msg_ids": [sf(9, 20, 0), sf(9, 20, 1), sf(9, 19, 9)]}]
        out = agent.inherit_keep_evidence(
            [{"type": "keep", "ref": 1, "evidence_msg_ids": []}], base, {text: hist})
        ids = out[0]["evidence_msg_ids"]
        self.assertEqual(len(ids), 12)
        self.assertEqual(ids[:8], hist[:8], "最早被引用的 8 則是這句話的依據")
        for keep_me in (sf(9, 20, 0), sf(9, 20, 1), sf(9, 21, 0)):
            self.assertIn(keep_me, ids, "訊息時間最新的不可以被裁掉")
        self.assertNotIn(sf(9, 4, 0), ids, "中段最舊的才該被裁")

        from datetime import datetime, timezone
        now = datetime(2026, 9, 24, 12, tzinfo=timezone.utc)
        self.assertTrue(tools._last_seen(ids, now=now).startswith("09-21"),
                        "last_seen 不可以倒退")

    def test_recited_evidence_survives_the_cap(self):
        """prompt 說「附上新佐證會更新 last_seen」——模型照做，那則就必須留下。"""
        sf = self._sf
        hist = [sf(9, 1, k) for k in range(8)] + [sf(9, 20, 0)] + [sf(9, 5, k) for k in range(6)]
        text = "「糯糯」是他的專屬梗"
        base = [{"type": "keep", "trait": "t", "text": text, "evidence_msg_ids": [sf(9, 20, 0)]}]
        out = agent.inherit_keep_evidence(
            [{"type": "keep", "ref": 1, "evidence_msg_ids": [sf(9, 20, 0)]}], base, {text: hist})
        self.assertIn(sf(9, 20, 0), out[0]["evidence_msg_ids"])

    def test_future_id_does_not_take_a_newest_slot(self):
        """未來時間只可能是錯的 id（`_last_seen` 也不採計）——不能佔住「最新 4 則」。"""
        sf = self._sf
        future = str(2**63 - 1)   # 2084 年
        ids = [sf(8, d) for d in range(1, 9)] + [future, sf(9, 20)] + [sf(9, 1, k) for k in range(4)]
        out = agent._cap_evidence(ids)
        self.assertNotIn(future, out)
        self.assertIn(sf(9, 20), out)

    def test_old_ids_attached_tonight_do_not_push_out_the_newest(self):
        """情境：模型用 search_messages 找到一批舊訊息附上來。

        若「今晚附的一律保留」，最新的名額會被擠光——附 4 則 07-01 的舊訊息，
        last_seen 就從 09-20 倒退成 09-01；附 13 則連最早的依據都被清空。
        最新幾則依訊息時間挑，新的佐證本來就一定留得下，不需要另外保護。
        """
        from datetime import datetime, timezone
        sf = self._sf
        text = "「糯糯」是他的專屬梗"
        hist = [sf(9, 1, k) for k in range(8)] + [sf(9, 20, k) for k in range(6)]
        base = [{"type": "keep", "trait": "t", "text": text, "evidence_msg_ids": hist[-1:]}]
        now = datetime(2026, 9, 25, tzinfo=timezone.utc)
        for n in (4, 5, 13):
            old = [sf(7, 1, k) for k in range(n)]
            ids = agent.inherit_keep_evidence(
                [{"type": "keep", "ref": 1, "evidence_msg_ids": old}], base, {text: hist}
            )[0]["evidence_msg_ids"]
            self.assertEqual(ids[:8], hist[:8], f"附 {n} 則：最早的依據要在")
            self.assertTrue(tools._last_seen(ids, now=now).startswith("09-20"),
                            f"附 {n} 則：last_seen 不可以倒退")

    def test_long_history_keeps_the_earliest(self):
        """歷史很長時，最早的（寫下這句話時的依據）不能被湊數的擠掉。"""
        hist = {"「糯糯」是他的專屬梗": [f"h{i}" for i in range(20)]}
        new = self._sf(9, 23)   # 今晚新附的是最近的真實訊息
        out = agent.inherit_keep_evidence(
            [{"type": "keep", "ref": 1, "evidence_msg_ids": [new]}], self.BASE, hist)
        ids = out[0]["evidence_msg_ids"]
        self.assertEqual(ids[:8], [f"h{i}" for i in range(8)])
        self.assertIn(new, ids, "今晚新附的一定留著")


class KeepEndToEndTests(unittest.TestCase):
    """走一次真實的 `run_and_persist`：解析 keep → 驗證 → 沿用證據 → 寫入。

    資料取自真實消失過的項目：模型標 keep、證據留空、reason 寫「保守保留」。
    要求 keep 附本週證據的話，這種項目會全被退件：實測一個人 5 項這樣沒了，從 14 項掉到 9 項。
    """

    PREV = [
        {"type": "keep", "trait": "汐黑記帳制度",
         "text": "對「汐黑」會正式記帳，把每次黑汐的行為記成可抵銷的「罪」",
         "evidence_msg_ids": ["1544302219510292480"]},
        {"type": "keep", "trait": "6+5口頭禪",
         "text": "「6+5」是口頭禪，且幾乎都用在「汐的隊友」身上",
         "evidence_msg_ids": ["1547184851646423110"]},
    ]

    def _run(self, changes, history=None, served=3, diff_user=ALICE, write_result=4):
        written = {}
        recorded = {}
        run = agent.AgentRun(user_id=ALICE, status="ok", diff={
            "user_id": diff_user, "changes": changes, "confidence": "medium", "notes": "",
        })

        async def fake_run_for_user(**kw):
            # 模擬模型呼叫 get_current_persona 拿到的版本（真的工具會記在 ctx 上）
            if served is not None:
                kw["ctx"].served_versions[ALICE] = served
            return run

        def fake_write_version(**kw):
            written.update(kw)
            return write_result

        from llm.persona.agent import store
        # 證據反查：數字 id 都當成本人真的說過的訊息（原文空白），其他的查不到
        ctx = tools.ToolContext.build(
            guild_id=1, allowed_ids=[ALICE],
            fetch=lambda sql, params: [(i, "") for i in params[1] if i.isdigit()],
        )
        with mock.patch.object(agent, "run_for_user", side_effect=fake_run_for_user), \
             mock.patch.object(store, "failure_streak", return_value=store.FailureStreak()), \
             mock.patch.object(store, "latest_version",
                               return_value={"version": 3, "changes": self.PREV}), \
             mock.patch.object(store, "evidence_history", return_value=history or {}), \
             mock.patch.object(store, "write_version", side_effect=fake_write_version), \
             mock.patch.object(store, "record_run",
                               side_effect=lambda **kw: recorded.update(kw) or True):
            asyncio.run(agent.run_and_persist(
                user_id=ALICE, guild_id=1, ctx=ctx, model="m", run_id="b", save=True,
            ))
        return written, recorded

    def test_honest_keeps_survive_with_their_original_evidence(self):
        reason = "本週發言未出現，無反證亦無正證，保守保留，信心降為 medium。"
        written, recorded = self._run([
            {"type": "keep", "ref": 1, "trait": "", "text": "", "reason": reason,
             "evidence_msg_ids": []},
            {"type": "keep", "ref": 2, "trait": "", "text": "", "reason": reason,
             "evidence_msg_ids": []},
        ])
        self.assertEqual(recorded["rejected"], [], "老實說「沒看到、保留」不該被退件")
        self.assertEqual(recorded["ref_accounting"]["lost"], [])
        kept = written["changes"]
        self.assertEqual([c["text"] for c in kept], [c["text"] for c in self.PREV])
        self.assertEqual([c["trait"] for c in kept], ["汐黑記帳制度", "6+5口頭禪"])
        self.assertEqual([c["evidence_msg_ids"] for c in kept],
                         [c["evidence_msg_ids"] for c in self.PREV],
                         "證據要跟著這句話走")
        self.assertIn("汐黑", written["persona_text"])

    def test_inherited_ids_are_not_recounted_as_claims(self):
        """沿用的 id 寫入時就驗過了——再算進 evidence_claimed 會讓幻覺率的分母灌水。"""
        _, recorded = self._run([
            {"type": "keep", "ref": 1, "trait": "", "text": "", "reason": "r",
             "evidence_msg_ids": ["1552306186831794217"]},
            {"type": "keep", "ref": 2, "trait": "", "text": "", "reason": "r",
             "evidence_msg_ids": []},
        ])
        self.assertEqual(recorded["evidence_claimed"], 1, "只算模型今晚附的那一個")

    def test_unreadable_previous_version_writes_nothing(self):
        """讀上一版失敗時不可以寫入：每個 keep 都會被退件，只剩 add 被寫成新版本。

        重現過：10 項 keep＋1 項 add，讀取失敗時寫出了只有 1 項的版本，
        而且 ref_accounting 是 None、lost 也記不到。
        """
        from llm.persona.agent import store
        changes = [{"type": "keep", "ref": n, "trait": "", "text": "", "reason": "r",
                    "evidence_msg_ids": []} for n in (1, 2)]
        changes.append({"type": "add", "ref": 0, "trait": "新", "text": "新特徵",
                        "reason": "r", "evidence_msg_ids": ["1552306186831794217"]})
        run = agent.AgentRun(user_id=ALICE, status="ok", diff={
            "user_id": ALICE, "changes": changes, "confidence": "medium", "notes": ""})

        async def fake_run_for_user(**kw):
            return run

        recorded = {}
        ctx = tools.ToolContext.build(
            guild_id=1, allowed_ids=[ALICE],
            fetch=lambda sql, params: [(i, "") for i in params[1] if i.isdigit()],
        )
        with mock.patch.object(agent, "run_for_user", side_effect=fake_run_for_user), \
             mock.patch.object(store, "failure_streak", return_value=store.FailureStreak()), \
             mock.patch.object(store, "latest_version", side_effect=RuntimeError("db down")), \
             mock.patch.object(store, "write_version",
                               side_effect=AssertionError("讀不到上一版時不可以寫入")), \
             mock.patch.object(store, "record_run",
                               side_effect=lambda **kw: recorded.update(kw) or True):
            asyncio.run(agent.run_and_persist(
                user_id=ALICE, guild_id=1, ctx=ctx, model="m", run_id="b", save=True,
            ))
        self.assertIn("讀取上一版失敗", recorded["skip_reason"], "要記下為什麼沒寫")

    def test_model_that_never_saw_the_previous_version_writes_nothing(self):
        """工具讀上一版失敗（或模型沒呼叫），寫入時卻讀得到：模型的 diff 交代不到上一版的
        條目，照寫的話沒被提到的會全部消失。"""
        add = [{"type": "add", "ref": 0, "trait": "新", "text": "新特徵", "reason": "r",
                "evidence_msg_ids": ["1552306186831794217"]}]
        for served in (None, 2):          # 沒拿到、拿到舊的一版
            with self.subTest(served=served):
                written, recorded = self._run(add, served=served)
                self.assertEqual(written, {}, "模型沒看到上一版時不可以寫入")
                self.assertIn("模型看到的不是上一版 v3", recorded["skip_reason"])

    def test_blocked_run_records_no_lost_items(self):
        """沒寫入就沒有東西消失：lost 要是空的（跟驗證層自己擋下時一致），不然加總會高估。"""
        # 第 1 項的 revise 附假 id 被退件；其餘通過，才會真的寫出版本（對照組）
        bogus = [{"type": "revise", "ref": 1, "trait": "改", "text": "改寫第一項", "reason": "r",
                  "evidence_msg_ids": ["not-a-real-id"]},
                 {"type": "keep", "ref": 2, "trait": "", "text": "", "reason": "r",
                  "evidence_msg_ids": []},
                 {"type": "add", "ref": 0, "trait": "新", "text": "新特徵", "reason": "r",
                  "evidence_msg_ids": ["1552306186831794217"]}]
        _, wrote = self._run(bogus, served=3)
        self.assertEqual(wrote["ref_accounting"]["lost"], [1], "對照組：真的寫入時第 1 項會消失")
        _, blocked = self._run(bogus, served=None)
        self.assertEqual(blocked["ref_accounting"]["lost"], [])

    def test_validation_reason_is_not_overwritten(self):
        """驗證層的原因比較根本（user_id 不符），不能被「沒拿到上一版」蓋掉。"""
        add = [{"type": "add", "ref": 0, "trait": "新", "text": "新特徵", "reason": "r",
                "evidence_msg_ids": ["1552306186831794217"]}]
        _, recorded = self._run(add, served=None, diff_user="999")
        self.assertIn("user_id 不符", recorded["skip_reason"])

    def test_failed_write_is_recorded_as_a_failure(self):
        """版本沒寫成卻記 ok 的話：連續失敗歸零、隔天不重跑，通過驗證的內容也沒地方查。"""
        from llm.persona.agent import store
        keeps = [{"type": "keep", "ref": n, "trait": "", "text": "", "reason": "r",
                  "evidence_msg_ids": []} for n in (1, 2)]
        _, recorded = self._run(keeps, write_result=None)
        self.assertNotEqual(recorded["status"], "ok")
        self.assertIn("寫入版本失敗", recorded["skip_reason"] or "")
        self.assertTrue(store._is_failure(recorded["status"], recorded["skip_reason"]),
                        "要算進連續失敗")
        self.assertEqual([c["text"] for c in recorded["skipped_changes"]],
                         [c["text"] for c in self.PREV], "沒寫成的內容要留在 runs 表")
        self.assertEqual(recorded["ref_accounting"]["lost"], [], "沒寫入就沒有東西消失")

    def test_only_drops_never_write_an_empty_description(self):
        """只剩刪除時寫出去的描述是空的——留著上一版。"""
        drops = [{"type": "drop", "ref": n, "trait": "", "text": "", "reason": "過時",
                  "evidence_msg_ids": []} for n in (1, 2)]
        written, recorded = self._run(drops)
        self.assertEqual(written, {}, "不可以寫出空描述的版本")
        self.assertIn("只剩刪除", recorded["skip_reason"] or "")

    def test_history_reaches_the_written_version(self):
        """歷史裡被換掉的證據要真的寫進新版本，不是只在函式裡算對。"""
        early = "1549060752508452916"
        written, recorded = self._run(
            [{"type": "keep", "ref": 1, "trait": "", "text": "", "reason": "r",
              "evidence_msg_ids": []},
             {"type": "keep", "ref": 2, "trait": "", "text": "", "reason": "r",
              "evidence_msg_ids": []}],
            history={self.PREV[0]["text"]: [early, *self.PREV[0]["evidence_msg_ids"]]},
        )
        self.assertEqual(written["changes"][0]["evidence_msg_ids"],
                         [early, *self.PREV[0]["evidence_msg_ids"]])
        self.assertEqual(written["changes"][1]["evidence_msg_ids"],
                         self.PREV[1]["evidence_msg_ids"], "沒有歷史的照舊沿用上一版")
        self.assertEqual(recorded["evidence_claimed"], 0, "歷史的 id 不算今晚宣稱的")


class DropCompositionTests(unittest.TestCase):
    """drop 不可以串進描述，也不可以在下一晚復活。"""

    def test_drop_is_not_composed_even_with_text(self):
        """模型可能在 drop 的 text 欄寫了東西——那也不能出現在描述裡。"""
        text = agent.compose_persona_text([
            {"type": "keep", "text": "留下的"},
            {"type": "drop", "text": "應該被刪掉的"},
        ])
        self.assertEqual(text, "留下的")

    def test_dropped_item_does_not_come_back_next_night(self):
        """drop 會跟著 changes 存進版本表；下一晚重新編號時不可以把它當一般項目。"""
        from llm.persona.agent import tools
        items = tools._persona_items([
            {"type": "keep", "trait": "a", "text": "留下的"},
            {"type": "drop", "trait": "b", "text": "應該被刪掉的"},
        ])
        self.assertEqual([i["text"] for i in items], ["留下的"])


if __name__ == "__main__":
    unittest.main()


class PromptFileLoaderTests(unittest.TestCase):
    """`utils.hot_files` 讀檔：缺檔不炸、改檔即生效。"""

    def test_missing_file_is_not_fatal_for_text(self):
        from utils import hot_files

        self.assertEqual(hot_files.read_text("/nope/missing.txt"), "")

    def test_missing_file_returns_none_for_json(self):
        from utils import hot_files

        self.assertIsNone(hot_files.read_json("/nope/missing.json"))

    def test_cache_returns_same_object_until_mtime_changes(self):
        import os
        import tempfile

        from utils import hot_files

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False,
                                         encoding="utf-8") as fh:
            fh.write("第一版")
            path = fh.name
        try:
            self.assertEqual(hot_files.read_text(path), "第一版")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("第二版")
            # mtime 解析度可能不足以區分連續兩次寫入 → 明確往前推
            stat = os.stat(path)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            self.assertEqual(hot_files.read_text(path), "第二版", "改檔要即時生效")
        finally:
            os.unlink(path)
