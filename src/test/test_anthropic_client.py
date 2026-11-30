"""Claude 的客戶端（`llm/client/anthropic_client.py`；search-mcp 的網搜備援用它，bot 的轉送端點借錯誤分類）。

守的底線：
  - 圖一律轉成 JPEG 或 PNG 的 data URL（交給 Hermes 的圖），別的格式先轉成 PNG
  - 回應：文字只收文字區塊；工具呼叫轉成 OpenAI 格式；要送回的區塊原封保留；拒答帶類別；有官方換手區塊時，
    它前面的思考與工具呼叫不送回、那顆寫到一半的文字不算回答，工具呼叫只取換手之後的
  - 錯誤分類：工作區、組織上限與預付額度用完（都是 400，看訊息開頭）、月上限（429 加 error_code）、一般限流、529、
    5xx、401／403、其他 400、逾時、連不上；哪些改用本地、哪些通知群主
  - 送出：不送 temperature／top_p；思考 adaptive、深淺照 effort；system 最後一塊下快取點；官方換手預設開（beta 與
    fallbacks）；不改呼叫端交進來的東西；金鑰明確給、同一個工作區只建一次客戶端；沒金鑰丟 no_key；映像沒裝套件丟
    no_sdk（網搜備援照一般的失敗處理）；套件丟的錯換成 ClaudeCallError

anthropic 套件換成假的（形狀照套件：`beta.messages.stream(...)` 的 async context manager、`get_final_message()`、
`to_dict()`），不碰網路。

執行：
    cd src && python -m unittest test.test_anthropic_client -v
"""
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


class ImageTests(unittest.TestCase):
    def test_an_image_data_url_is_always_jpeg_or_png(self):
        self.assertEqual("data:image/jpeg;base64," + b64(JPEG), ac.image_data_url(b64(JPEG)))
        self.assertEqual("data:image/png;base64," + b64(PNG), ac.image_data_url("data:image/png;base64," + b64(PNG)))
        with mock.patch.object(ac, "to_png_first_frame", return_value=PNG) as convert:
            self.assertEqual("data:image/png;base64," + b64(PNG), ac.image_data_url(b64(GIF)))
        convert.assert_called_once_with(GIF)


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

    def __init__(self, key, *, timeout, max_retries, message=None, error=None, base_url=None):
        self.key, self.timeout, self.max_retries, self.base_url = key, timeout, max_retries, base_url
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
        self.base_urls = []
        self.error = None

        def factory(key, *, timeout, max_retries, base_url):
            self.base_urls.append(base_url)
            sdk = FakeSdk(key, timeout=timeout, max_retries=max_retries, error=self.error,
                          message=mock.Mock(to_dict=lambda: {"model": "claude-x", "stop_reason": "end_turn",
                                                             "content": [{"type": "text", "text": "嗨"}]}))
            self.made.append(sdk)
            return sdk

        self.client = ac.ClaudeClient(keys={"sponsor": "sk-sponsor", "nightly": ""}, factory=factory, max_retries=1)
        self.system = [{"type": "text", "text": "人設"}]
        self.turns = [{"role": "user", "content": [{"type": "text", "text": "嗨"}]}]

    async def test_the_request_shape(self):
        tools = [{"name": "search", "description": "", "input_schema": {"type": "object", "properties": {}}}]
        reply = await self.client.create(workspace="sponsor", model="claude-x", system=self.system, messages=self.turns,
                                         max_tokens=16000, effort="low", tools=tools, tool_choice={"type": "none"})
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
        self.assertNotIn("cache_control", params["messages"][-1]["content"][-1])
        self.assertEqual(params["tool_choice"], {"type": "none"})
        self.assertNotIn("cache_control", self.system[-1], "不改呼叫端交進來的")
        self.assertEqual(self.base_urls, [ac.API_BASE_URL], "網址明確給，不讓套件讀環境變數")
        self.assertNotIn("extra_headers", params)

    async def test_another_base_url_and_extra_headers_for_the_bot_relay(self):
        def factory(key, **kw):
            self.base_urls.append(kw.pop("base_url"))
            sdk = FakeSdk(key, message=mock.Mock(to_dict=lambda: {"content": []}), **kw)
            self.made.append(sdk)
            return sdk

        client = ac.ClaudeClient(keys={"websearch": "secret"}, factory=factory, base_url="http://bot:5000/websearch")
        await client.create(workspace="websearch", model="m", system=[], messages=self.turns, max_tokens=10,
                            effort="low", fallbacks=False, extra_headers={"X-Web-Ticket": "t1"})
        self.assertEqual(self.base_urls, ["http://bot:5000/websearch"])
        self.assertEqual(self.made[0].calls[0][1]["extra_headers"], {"X-Web-Ticket": "t1"})

    async def test_no_fallbacks_and_one_client_per_workspace(self):
        await self.client.create(workspace="sponsor", model="m", system=self.system, messages=self.turns,
                                 max_tokens=1000, effort="medium", fallbacks=False)
        await self.client.create(workspace="sponsor", model="m", system=self.system, messages=self.turns,
                                 max_tokens=1000, effort="medium")
        self.assertEqual(len(self.made), 1)
        betas, params = self.made[0].calls[0]
        self.assertEqual(betas, [])
        self.assertNotIn("fallbacks", params)

    async def test_a_missing_package_is_a_claude_error_so_the_caller_handles_it_like_any_failure(self):
        def factory(key, **kw):
            raise ModuleNotFoundError("No module named 'anthropic'")

        client = ac.ClaudeClient(keys={"sponsor": "k"}, factory=factory)
        with self.assertRaises(ac.ClaudeCallError) as ctx:
            await client.create(workspace="sponsor", model="m", system=[], messages=self.turns, max_tokens=1, effort="low")
        self.assertEqual(ctx.exception.kind, "no_sdk")

    def test_status_classification_is_shared_with_the_relay(self):
        for args, kind in (((400, "Your credit balance is too low"), "credit"),
                           ((429, "limit", "enforced_spend_limit_reached"), "spend_limit"),
                           ((429, "slow down"), "rate_limit"), ((401, "bad key"), "auth"),
                           ((529, "busy"), "overloaded"), ((502, "x"), "server"), ((404, "x"), "bad_request")):
            with self.subTest(kind=kind):
                self.assertEqual(ac.classify_status(*args).kind, kind)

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


class ListModelsTests(unittest.IsolatedAsyncioTestCase):
    async def test_models_are_listed_and_errors_classified(self):
        class Page:
            data = [mock.Mock(id="claude-a"), mock.Mock(id="claude-b")]

        class Models:
            def __init__(self, error=None):
                self.error = error

            async def list(self, *, limit):
                if self.error:
                    raise self.error
                return Page()

        client = ac.ClaudeClient(keys={"sponsor": "k"}, factory=lambda key, **kw: mock.Mock(models=Models()))
        self.assertEqual(await client.list_models("sponsor"), ["claude-a", "claude-b"])
        broken = ac.ClaudeClient(keys={"sponsor": "k"},
                                 factory=lambda key, **kw: mock.Mock(models=Models(FakeStatusError(401, "bad"))))
        with self.assertRaises(ac.ClaudeCallError) as ctx:
            await broken.list_models("sponsor")
        self.assertEqual(ctx.exception.kind, "auth")


if __name__ == "__main__":
    unittest.main()
