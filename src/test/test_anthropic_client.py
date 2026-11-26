"""Claude 的客戶端（`llm/client/anthropic_client.py`）。

守的底線：
  - 訊息轉換：system 抽出來；user 的文字與圖（OpenAI 的 image_url、Ollama 的 images）轉成 Claude 的區塊，不是 JPEG／PNG
    的圖先轉成 PNG；assistant 有 Claude 原本的區塊就原封送回（思考區塊含簽章），沒有才照文字與工具呼叫組；同一輪的
    工具結果與後面接的提醒併在同一則 user；連續同角色的併成一則；空字串略過；第一則或最後一則不是 user 就丟 ValueError
  - 工具宣告轉成 Claude 的格式
  - 回應：文字只收文字區塊；工具呼叫轉成 OpenAI 格式；要送回的區塊原封保留；拒答帶類別；有官方換手區塊時，
    它前面的思考與工具呼叫不送回、那顆寫到一半的文字不算回答，工具呼叫只取換手之後的
  - 錯誤分類：工作區、組織上限與預付額度用完（都是 400，看訊息開頭）、月上限（429 加 error_code）、一般限流、529、
    5xx、401／403、其他 400、逾時、連不上；哪些改用本地、哪些通知群主
  - 送出：不送 temperature／top_p；思考 adaptive、深淺照 effort；system 最後一塊下快取點、要的話最後一則 user 的
    最後一塊下 5 分鐘的；官方換手預設開（beta 與 fallbacks）；不改呼叫端交進來的東西；金鑰明確給、同一個工作區只建
    一次客戶端；沒金鑰丟 no_key；套件丟的錯換成 ClaudeCallError
  - 套件沒裝時 warm_import 回 False，模組本身照樣 import 得起來

anthropic 套件換成假的（形狀照套件：`beta.messages.stream(...)` 的 async context manager、`get_final_message()`、
`to_dict()`），不碰網路。

執行：
    cd src && python -m unittest test.test_anthropic_client -v
"""
import asyncio
import base64
import contextlib
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from llm.client import anthropic_client as ac  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG = b"\xff\xd8\xff" + b"\x00" * 8
GIF = b"GIF89a" + b"\x00" * 8
THINKING = {"type": "thinking", "thinking": "", "signature": "sig-1"}
TOOL_USE = {"type": "tool_use", "id": "tu_1", "name": "search", "input": {"query": "版本"}}


def b64(data):
    return base64.b64encode(data).decode("ascii")


class ConvertMessagesTests(unittest.TestCase):
    def test_system_text_and_images(self):
        system, turns = ac.to_claude_messages([
            {"role": "system", "content": "你是琇紫"},
            {"role": "user", "content": "看圖", "images": [b64(JPEG)]},
            {"role": "user", "content": [{"type": "text", "text": "還有這張"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64(PNG)}},
                                         {"type": "text", "text": "  "}]},
        ])
        self.assertEqual(system, [{"type": "text", "text": "你是琇紫"}])
        self.assertEqual(len(turns), 1, "連續的 user 併成一則")
        kinds = [(b["type"], b.get("source", {}).get("media_type")) for b in turns[0]["content"]]
        self.assertEqual(kinds, [("image", "image/jpeg"), ("text", None), ("text", None), ("image", "image/png")],
                         "Ollama 的圖排在那則文字前面；空字串略過")

    def test_other_image_formats_become_png(self):
        with mock.patch.object(ac, "to_png_first_frame", return_value=PNG) as convert:
            _, turns = ac.to_claude_messages([{"role": "user", "content": "", "images": [b64(GIF)]}])
        convert.assert_called_once_with(GIF)
        self.assertEqual(turns[0]["content"][0]["source"]["media_type"], "image/png")

    def test_claude_blocks_are_replayed_untouched_and_tool_results_share_one_user_turn(self):
        original = [THINKING, {"type": "text", "text": "我查一下"}, TOOL_USE]
        history = [
            {"role": "user", "content": "最新版本？"},
            {"role": "assistant", "content": "我查一下", "tool_calls": [{"id": "x", "function": {"name": "nope"}}],
             ac.CLAUDE_BLOCKS_KEY: original},
            {"role": "tool", "tool_call_id": "tu_1", "name": "search", "content": "{\"results\": []}"},
            {"role": "user", "content": "（不能再查了）"},
        ]
        _, turns = ac.to_claude_messages(history)
        self.assertEqual(turns[1], {"role": "assistant", "content": original}, "原本的區塊原封送回、不照 tool_calls 重組")
        self.assertIsNot(turns[1]["content"][0], THINKING, "送出的是複本")
        self.assertEqual([b["type"] for b in turns[2]["content"]], ["tool_result", "text"])
        self.assertEqual(turns[2]["content"][0]["tool_use_id"], "tu_1")

    def test_a_bot_built_assistant_turn_is_rebuilt_from_text_and_calls(self):
        _, turns = ac.to_claude_messages([
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "search", "arguments": "{\"query\": \"x\"}"}},
                {"id": "c2", "type": "function", "function": {"name": "fetch", "arguments": "不是 JSON"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "a"},
            {"role": "tool", "tool_call_id": "c2", "content": "b"},
        ])
        self.assertEqual(turns[1]["content"], [{"type": "tool_use", "id": "c1", "name": "search", "input": {"query": "x"}},
                                               {"type": "tool_use", "id": "c2", "name": "fetch", "input": {}}])
        self.assertEqual([b["tool_use_id"] for b in turns[2]["content"]], ["c1", "c2"])

    def test_first_and_last_turns_must_be_user(self):
        for messages in ([{"role": "assistant", "content": "嗨"}, {"role": "user", "content": "q"}],
                         [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
                         [{"role": "system", "content": "s"}]):
            with self.subTest(messages=messages), self.assertRaises(ValueError):
                ac.to_claude_messages(messages)

    def test_tools(self):
        tools = [{"type": "function", "function": {"name": "search", "description": "找", "parameters": {"type": "object"}}},
                 {"type": "function", "function": {"name": "noop"}}]
        self.assertEqual(ac.to_claude_tools(tools), [
            {"name": "search", "description": "找", "input_schema": {"type": "object"}},
            {"name": "noop", "description": "", "input_schema": {"type": "object", "properties": {}}}])


class ReplyTests(unittest.TestCase):
    def test_text_calls_and_blocks(self):
        reply = ac.from_claude_message({"model": "claude-x", "stop_reason": "tool_use", "usage": {"input_tokens": 3},
                                        "content": [THINKING, {"type": "text", "text": "好，"},
                                                    {"type": "text", "text": "查"}, TOOL_USE]})
        self.assertEqual(reply.text, "好，查")
        self.assertEqual(reply.tool_calls, [{"id": "tu_1", "type": "function",
                                             "function": {"name": "search", "arguments": '{"query": "版本"}'}}])
        self.assertEqual(reply.blocks[0], THINKING)
        self.assertEqual((reply.model, reply.usage, reply.refused), ("claude-x", {"input_tokens": 3}, False))

    def test_a_refusal_carries_its_category(self):
        reply = ac.from_claude_message({"stop_reason": "refusal", "stop_details": {"category": "general_harms"},
                                        "content": []})
        self.assertTrue(reply.refused)
        self.assertEqual(reply.refusal_category, "general_harms")

    def test_after_a_handoff_only_the_new_models_work_counts(self):
        handoff = {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}, "trigger": {}}
        reply = ac.from_claude_message({"model": "b", "stop_reason": "end_turn", "content": [
            THINKING, {"type": "text", "text": "寫到一半"}, TOOL_USE, handoff,
            {"type": "thinking", "thinking": "", "signature": "sig-2"}, {"type": "text", "text": "接手的回答"}]})
        self.assertEqual(reply.text, "接手的回答")
        self.assertEqual(reply.tool_calls, [])
        self.assertEqual([b["type"] for b in reply.blocks], ["text", "fallback", "thinking", "text"])
        self.assertEqual(reply.blocks[2]["signature"], "sig-2")


class FakeStatusError(Exception):
    def __init__(self, status, message, error_code=None):
        super().__init__(message)
        self.status_code, self.api_message, self.error_code, self.request_id = status, message, error_code, "req_1"


class APITimeoutError(Exception):
    pass


class APIConnectionError(Exception):
    pass


class ClassifyTests(unittest.TestCase):
    def test_kinds(self):
        cases = [
            (FakeStatusError(400, "You have reached your specified workspace API usage limits."), "workspace_limit", True),
            (FakeStatusError(400, "You have reached your specified API usage limits."), "org_limit", True),
            (FakeStatusError(400, "Your credit balance is too low to access the API."), "credit", True),
            (FakeStatusError(400, "messages.1: Invalid signature"), "bad_request", True),
            (FakeStatusError(429, "over", "enforced_spend_limit_reached"), "spend_limit", True),
            (FakeStatusError(429, "slow down", "ramp_limit_exceeded"), "rate_limit", False),
            (FakeStatusError(401, "bad key"), "auth", True),
            (FakeStatusError(403, "nope"), "auth", True),
            (FakeStatusError(529, "overloaded"), "overloaded", False),
            (FakeStatusError(500, "oops"), "server", False),
            (APITimeoutError("timed out"), "timeout", False),
            (APIConnectionError("refused"), "connection", False),
        ]
        for exc, kind, alert in cases:
            with self.subTest(kind=kind):
                error = ac.classify_error(exc)
                self.assertEqual((error.kind, error.alert_owner, error.local_fallback), (kind, alert, True))
        self.assertEqual(ac.classify_error(FakeStatusError(401, "x")).request_id, "req_1")


class FakeStream:
    def __init__(self, message):
        self.message = message

    async def get_final_message(self):
        return self.message


class FakeSdk:
    """形狀照 anthropic 套件：`beta.messages.stream(betas=..., **params)` 是 async context manager。"""

    def __init__(self, key, *, timeout, max_retries, message=None, error=None):
        self.key, self.timeout, self.max_retries = key, timeout, max_retries
        self.calls = []
        self.message = message
        self.error = error
        self.beta = self
        self.messages = self

    @contextlib.asynccontextmanager
    async def stream(self, *, betas, **params):
        self.calls.append((betas, params))
        if self.error:
            raise self.error
        yield FakeStream(self.message)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.made = []
        self.error = None

        def factory(key, *, timeout, max_retries):
            sdk = FakeSdk(key, timeout=timeout, max_retries=max_retries, error=self.error,
                          message=mock.Mock(to_dict=lambda: {"model": "claude-x", "stop_reason": "end_turn",
                                                             "content": [{"type": "text", "text": "嗨"}]}))
            self.made.append(sdk)
            return sdk

        self.client = ac.ClaudeClient(keys={"sponsor": "sk-sponsor", "nightly": ""}, factory=factory, max_retries=1)
        self.system, self.turns = ac.to_claude_messages([{"role": "system", "content": "人設"},
                                                         {"role": "user", "content": "嗨"}])

    async def test_the_request_shape(self):
        tools = ac.to_claude_tools([{"type": "function", "function": {"name": "search"}}])
        reply = await self.client.create(workspace="sponsor", model="claude-x", system=self.system, messages=self.turns,
                                         max_tokens=16000, effort="low", tools=tools, tool_choice={"type": "none"},
                                         cache_tail=True)
        self.assertEqual(reply.text, "嗨")
        sdk = self.made[0]
        self.assertEqual((sdk.key, sdk.max_retries), ("sk-sponsor", 1))
        betas, params = sdk.calls[0]
        self.assertEqual(betas, [ac.FALLBACK_BETA])
        self.assertEqual(params["fallbacks"], "default")
        self.assertNotIn("temperature", params)
        self.assertNotIn("top_p", params)
        self.assertEqual((params["thinking"], params["output_config"], params["max_tokens"]),
                         ({"type": "adaptive"}, {"effort": "low"}, 16000))
        self.assertEqual(params["system"][-1]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        self.assertEqual(params["messages"][-1]["content"][-1]["cache_control"], {"type": "ephemeral", "ttl": "5m"})
        self.assertEqual(params["tool_choice"], {"type": "none"})
        self.assertNotIn("cache_control", self.system[-1], "不改呼叫端交進來的")
        self.assertNotIn("cache_control", self.turns[-1]["content"][-1])

    async def test_no_fallbacks_no_tail_cache_and_one_client_per_workspace(self):
        await self.client.create(workspace="sponsor", model="m", system=self.system, messages=self.turns,
                                 max_tokens=1000, effort="medium", fallbacks=False)
        await self.client.create(workspace="sponsor", model="m", system=self.system, messages=self.turns,
                                 max_tokens=1000, effort="medium")
        self.assertEqual(len(self.made), 1)
        betas, params = self.made[0].calls[0]
        self.assertEqual(betas, [])
        self.assertNotIn("fallbacks", params)
        self.assertNotIn("cache_control", params["messages"][-1]["content"][-1])

    async def test_a_missing_key_and_sdk_errors_become_claude_errors(self):
        with self.assertRaises(ac.ClaudeCallError) as ctx:
            await self.client.create(workspace="nightly", model="m", system=[], messages=self.turns, max_tokens=1,
                                     effort="low")
        self.assertEqual(ctx.exception.kind, "no_key")
        self.assertFalse(self.client.has_key("nightly"))
        self.error = FakeStatusError(400, "Your credit balance is too low")
        client = ac.ClaudeClient(keys={"sponsor": "k"}, factory=lambda key, **kw: FakeSdk(key, error=self.error, **kw))
        with self.assertRaises(ac.ClaudeCallError) as ctx:
            await client.create(workspace="sponsor", model="m", system=[], messages=self.turns, max_tokens=1, effort="low")
        self.assertEqual(ctx.exception.kind, "credit")
        self.assertIsInstance(ctx.exception.__cause__, FakeStatusError)


class WarmImportTests(unittest.TestCase):
    def test_reports_whether_the_package_is_there(self):
        with mock.patch.object(ac.importlib, "import_module", side_effect=ImportError):
            self.assertFalse(ac.warm_import())
        with mock.patch.object(ac.importlib, "import_module", return_value=object()):
            self.assertTrue(ac.warm_import())


if __name__ == "__main__":
    unittest.main()
