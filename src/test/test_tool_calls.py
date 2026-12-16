"""工具呼叫的訊息格式（`llm/client/tool_calls.py`）：人格萃取的 agent 與 /askai 的情報搜尋共用。

守的底線：
  - 模型要呼叫工具的那則 assistant 訊息原樣放回（含 tool_calls），工具結果用 `role: tool` 對上同一個 tool_call_id
  - 那一步有思考就放在呼叫端給的鍵（照後端）、沒有就不加鍵；有思考卻沒給鍵直接報錯，不默默丟掉
  - 參數不是合法 JSON object 時丟 `ToolArgumentError`，訊息可以原文回給模型修正；有的後端直接給 dict 也收
  - 幾組工具合成一組（`combine_runners`）：宣告照順序接、規則依序接（空的略過）、呼叫交給宣告它的那一組；
    沒有工具的那組連規則一起略過；都沒有回 None、只剩一組回它本身；名稱重複直接報錯
  - 守衛：別處自己組 `role: tool` 或帶 tool_call_id 的 dict 會被擋

執行：
    cd src && python -m unittest test.test_tool_calls -v
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.client.tool_calls import (  # noqa: E402
    ToolArgumentError,
    assistant_message,
    call_name_and_arguments,
    combine_runners,
    has_tool_call_text,
    parse_arguments,
    tool_message,
)
from test.test_shared_conventions import _find_tool_call_messages  # noqa: E402

CALL = {"id": "call_1", "type": "function", "function": {"name": "search", "arguments": '{"query": "深塔"}'}}


class ToolCallMessageTests(unittest.TestCase):
    def test_round_trip_keeps_the_call_id(self):
        self.assertEqual(assistant_message("", [CALL]), {"role": "assistant", "content": "", "tool_calls": [CALL]})
        self.assertEqual(tool_message(CALL, '{"results": []}'),
                         {"role": "tool", "tool_call_id": "call_1", "name": "search", "content": '{"results": []}'})

    def test_the_step_s_thought_goes_under_the_backend_s_key(self):
        # 模板把 assistant 訊息的思考渲染回提示詞：查完回來那一步要看得到自己前面想過的
        for key in ("reasoning_content", "reasoning"):
            with self.subTest(key=key):
                self.assertEqual(assistant_message("", [CALL], reasoning="先查深塔", reasoning_key=key),
                                 {"role": "assistant", "content": "", "tool_calls": [CALL], key: "先查深塔"})
        self.assertEqual(assistant_message("", [CALL], reasoning="", reasoning_key="reasoning_content"),
                         {"role": "assistant", "content": "", "tool_calls": [CALL]}, "沒思考就不加思考的鍵")

    def test_a_thought_without_a_key_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            assistant_message("", [CALL], reasoning="先查深塔")

    def test_name_and_arguments(self):
        self.assertEqual(call_name_and_arguments(CALL), ("search", '{"query": "深塔"}'))
        self.assertEqual(call_name_and_arguments({"id": "x"}), ("", "{}"))

    def test_arguments_are_parsed_or_rejected_with_a_readable_reason(self):
        self.assertEqual(parse_arguments('{"query": "深塔"}'), {"query": "深塔"})
        self.assertEqual(parse_arguments({"query": "深塔"}), {"query": "深塔"})   # 有的後端直接給 dict
        self.assertEqual(parse_arguments(""), {})
        for bad, reason in (("{壞掉", "不是合法 JSON"), ("[1, 2]", "JSON object")):
            with self.subTest(bad=bad), self.assertRaises(ToolArgumentError) as ctx:
                parse_arguments(bad)
            self.assertIn(reason, str(ctx.exception))


def declare(name):
    return {"type": "function", "function": {"name": name, "description": name, "parameters": {}}}


class FakeTools:
    def __init__(self, names, instructions=""):
        self.tools = [declare(n) for n in names]
        self.instructions = instructions
        self.executed = []

    async def execute(self, name, arguments):
        self.executed.append((name, arguments))
        return f"{name} 的結果"


class CombineRunnersTests(unittest.TestCase):
    def test_tools_rules_and_calls_go_to_the_right_set(self):
        intel = FakeTools(["search", "fetch"], "【情報規則】")
        web = FakeTools(["web_search"], "【網路規則】")

        combined = combine_runners(intel, web)

        self.assertEqual([t["function"]["name"] for t in combined.tools], ["search", "fetch", "web_search"])
        self.assertEqual(combined.tools, combined.tools)                    # 每輪同一份
        self.assertEqual(combined.instructions, "【情報規則】\n\n【網路規則】")
        self.assertEqual(asyncio.run(combined.execute("web_search", '{"query": "颱風"}')), "web_search 的結果")
        self.assertEqual(asyncio.run(combined.execute("fetch", "{}")), "fetch 的結果")
        self.assertEqual(web.executed, [("web_search", '{"query": "颱風"}')])
        self.assertEqual(intel.executed, [("fetch", "{}")])

    def test_unknown_tool_is_an_error_for_the_model(self):
        combined = combine_runners(FakeTools(["search"]), FakeTools(["web_search"]))

        reply = json.loads(asyncio.run(combined.execute("weather", "{}")))

        self.assertIn("weather", reply["error"])
        self.assertIn("web_search", reply["error"])

    def test_missing_or_empty_sets_are_skipped_with_their_rules(self):
        web = FakeTools(["web_search"], "【網路規則】")

        self.assertIsNone(combine_runners())
        self.assertIsNone(combine_runners(None, FakeTools([], "【沒工具的規則】")))
        self.assertIs(combine_runners(None, web), web)
        # 第一組的規則只有空白，也算沒有規則
        combined = combine_runners(FakeTools(["search"], "  "), FakeTools([], "【沒工具的規則】"), web)
        self.assertEqual(combined.instructions, "【網路規則】")

    def test_duplicate_names_are_a_programming_error(self):
        with self.assertRaises(ValueError):
            combine_runners(FakeTools(["search"]), FakeTools(["search"]))


class GuardTests(unittest.TestCase):
    def test_handwritten_tool_messages_are_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.py"
            path.write_text('a = {"role": "tool", "content": "x"}\nb = {"tool_call_id": "1"}\nc = {"role": "user"}\n',
                            encoding="utf-8")
            # 回的是行號：第 1、2 行該擋，一般的 role: user 不算
            self.assertEqual(_find_tool_call_messages(path), [1, 2])



class ToolCallTextTest(unittest.TestCase):
    """模型把工具呼叫寫成文字漏進回答時要認得出來：那不是回答，貼出去群友只會看到一段標記。"""

    def test_tool_calls_written_as_text_are_recognised(self):
        for text in ("<tool_call>\n<function=fetch>\n<parameter=id>\nptt:1\n</parameter>\n</function>\n</tool_call>",
                     "我再查一下 <function=search>", "</tool_call>"):
            with self.subTest(text=text[:20]):
                self.assertTrue(has_tool_call_text(text))

    def test_ordinary_answers_and_empty_text_are_not(self):
        for text in ("莉莉的技能順序是共鳴回路 > 共鳴解放", "", None, "function 是什麼意思"):
            with self.subTest(text=text):
                self.assertFalse(has_tool_call_text(text))


if __name__ == "__main__":
    unittest.main()
