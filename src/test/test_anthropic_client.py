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
  - `llm_service` 的 Claude 路徑：不拿 GPU 閘門；沒包在 claude_call 裡、總開關關著、帳停用中都不送；系統提示詞混進
    只給本地模型的守則就擋下、通知群主、不預扣；先預扣（估計大於 0）再送、照實際跑的模型結算，提醒門檻與花費收進
    ClaudeCall；思考深淺、輸出上限、工具與 tool_choice 照交進來的送；回應帶原本的區塊、停止原因換成 OpenAI 的寫法；
    額度不夠回 claude_quota、不送；API 失敗撤銷預扣、該通知的通知、回 claude_unavailable；拒答照樣結算再回 claude_refusal；
    帳寫不進去停用 Claude 到重啟、通知群主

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

    def test_an_image_data_url_is_always_jpeg_or_png(self):
        self.assertEqual("data:image/jpeg;base64," + b64(JPEG), ac.image_data_url(b64(JPEG)))
        self.assertEqual("data:image/png;base64," + b64(PNG), ac.image_data_url("data:image/png;base64," + b64(PNG)))
        with mock.patch.object(ac, "to_png_first_frame", return_value=PNG) as convert:
            self.assertEqual("data:image/png;base64," + b64(PNG), ac.image_data_url(b64(GIF)))
        convert.assert_called_once_with(GIF)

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

    async def test_the_cache_point_goes_before_the_personal_block(self):
        system = [{"type": "text", "text": "人設"}, {"type": "text", "text": "<asker_profile>…", ac.PERSONAL_BLOCK_KEY: True}]
        await self.client.create(workspace="sponsor", model="claude-x", system=system, messages=self.turns,
                                 max_tokens=16000, effort="low")
        _betas, params = self.made[0].calls[0]
        self.assertEqual({"type": "ephemeral", "ttl": "1h"}, params["system"][0].get("cache_control"), "共用的那塊下快取")
        self.assertEqual({"type": "text", "text": "<asker_profile>…"}, params["system"][1],
                         "個人資料不下快取、標記拿掉（API 不收不認得的欄位）")
        self.assertIn(ac.PERSONAL_BLOCK_KEY, system[1], "不改呼叫端交進來的")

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

    async def test_a_missing_package_is_a_claude_error_so_reservations_are_released(self):
        def factory(key, **kw):
            raise ModuleNotFoundError("No module named 'anthropic'")

        client = ac.ClaudeClient(keys={"sponsor": "k"}, factory=factory)
        for call in (lambda: client.create(workspace="sponsor", model="m", system=[], messages=self.turns, max_tokens=1,
                                           effort="low"),
                     lambda: client.list_models("sponsor")):
            with self.assertRaises(ac.ClaudeCallError) as ctx:
                await call()
            self.assertEqual(ctx.exception.kind, "no_sdk")
            self.assertEqual((ctx.exception.local_fallback, ctx.exception.alert_owner), (True, True))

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


class WarmImportTests(unittest.TestCase):
    def test_reports_whether_the_package_is_there(self):
        with mock.patch.object(ac.importlib, "import_module", side_effect=ImportError):
            self.assertFalse(ac.warm_import())
        with mock.patch.object(ac.importlib, "import_module", return_value=object()):
            self.assertTrue(ac.warm_import())


class ClaudeRouteTests(unittest.IsolatedAsyncioTestCase):
    """`LLMService._chat_completion_checked` 碰到 Claude 的模型時走的那條路（客戶端、帳、設定都換成假的）。"""

    async def asyncSetUp(self):
        from types import SimpleNamespace

        from services import claude_usage as cu
        from services import llm_service as ls
        from sys_settings.llm_settings import ClaudeModelPrice

        self.ls, self.cu = ls, cu
        self.svc = ls.LLMService.__new__(ls.LLMService)
        self.prices = {"claude-x": ClaudeModelPrice(input=2, output=10, cache_read=0.1, cache_write_5m=2.5, cache_write_1h=4)}
        self.switch = SimpleNamespace(claude_mode="on", claude_web_fallback_mode="off")
        self.alerts, self.created = [], []
        self.reply = ac.ClaudeReply(text="好", tool_calls=[], blocks=[{"type": "text", "text": "好"}],
                                    stop_reason="end_turn", model="claude-x",
                                    usage={"input_tokens": 1000, "output_tokens": 200})
        self.error = None
        self.local_text = ""
        test = self

        class FakeClient:
            async def create(self, **kwargs):
                test.created.append(kwargs)
                if test.error:
                    raise test.error
                return test.reply

        class FakeLedger:
            def __init__(self):
                self.reserved, self.settled, self.released = [], [], []
                self.reserve_error = self.settle_error = None

            async def areserve(self, charge, estimate):
                if self.reserve_error:
                    raise self.reserve_error
                self.reserved.append((charge, estimate))
                return "R1"

            async def asettle(self, reservation, parts):
                if self.settle_error:
                    raise self.settle_error
                self.settled.append(parts)
                return cu.Settled(cost_usd=cu.cost_usd(parts, test.prices), notices=[cu.Notice("user:7", 0.8, 8.0, 10.0)])

            async def arelease(self, reservation):
                self.released.append(reservation)

            async def anote_credit_out(self):
                self.credit_checks += 1

        self.ledger = FakeLedger()
        self.ledger.credit_checks = 0
        for name, value in (("is_claude_model", lambda model: model == "claude-x"),
                            ("_get_claude_client", lambda: FakeClient()),
                            ("get_ledger", lambda: self.ledger),
                            ("local_guardrails_text", lambda: self.local_text),
                            ("load_llm_runtime_config", lambda path: SimpleNamespace(claude=SimpleNamespace(models=self.prices))),
                            ("_claude_disabled", False),
                            ("stream_exclusive", mock.Mock(side_effect=AssertionError("Claude 不拿 GPU 閘門")))):
            patcher = mock.patch.object(ls, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for patcher in (mock.patch.object(ls.switches, "current", lambda: self.switch),
                        mock.patch.object(ls.owner_alerts, "emit", lambda *args, **kwargs: self.alerts.append(args))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.charge = cu.Charge(cu.SPONSOR, "askai_premium", user_id="7")
        self.messages = [{"role": "system", "content": "人設"}, {"role": "user", "content": "最新版本？"}]

    async def send(self, *, call=True, extra=None, effort="low"):
        extra_body = {"max_tokens": 20000, **(extra or {})}

        async def run():
            return await self.svc._chat_completion_checked(model="claude-x", messages=self.messages, temperature=0.8,
                                                           top_p=0.9, timeout=60, extra_body=extra_body, trace_label="ask-1")

        if not call:
            return await run()
        self.call = self.ls.ClaudeCall(charge=self.charge, effort=effort)
        with self.ls.claude_call(self.call):
            return await run()

    async def test_the_askers_profile_is_sent_after_the_shared_system(self):
        from types import SimpleNamespace

        from llm.prompt.prompt_builder import build_prompt_bundle

        rules = SimpleNamespace(system_safety_prompt="【安全規則】")
        bundle = build_prompt_bundle(safety_rules=rules, latest_open_tag="<q>", latest_close_tag="</q>",
                                     system="人設", user_query_text="嗨",
                                     asker_profile="<asker_profile>\ndisplay_name: 甲#1111\n</asker_profile>")
        self.messages = bundle.messages
        await self.send()
        system = self.created[0]["system"]
        self.assertEqual(2, len(system))
        self.assertEqual("人設\n\n【安全規則】", system[0]["text"], "人設與安全規則是共用的那塊")
        self.assertTrue(system[1]["text"].startswith("<asker_profile>"))
        self.assertTrue(system[1][ac.PERSONAL_BLOCK_KEY], "發問者資料標成個人的，快取點下在它前面")
        self.assertNotIn(ac.PERSONAL_BLOCK_KEY, system[0])
        self.messages = [{"role": "system", "content": "人設"}, {"role": "user", "content": "嗨"}]
        await self.send()
        self.assertEqual([{"type": "text", "text": "人設"}], self.created[1]["system"], "沒有發問者資料就一塊")

    async def kind_of(self, **kwargs):
        with self.assertRaises(self.ls.ClaudeUnavailable) as ctx:
            await self.send(**kwargs)
        return ctx.exception.kind

    async def test_a_reply_is_reserved_sent_settled_and_shaped_like_a_local_one(self):
        tools = [{"type": "function", "function": {"name": "search", "parameters": {"type": "object"}}}]
        choice, completion = await self.send(extra={"tools": tools, "tool_choice": {"type": "none"}})
        self.assertEqual(choice["message"]["content"], "好")
        self.assertEqual(choice["message"][ac.CLAUDE_BLOCKS_KEY], [{"type": "text", "text": "好"}])
        self.assertEqual(choice["finish_reason"], "stop")
        self.assertEqual(completion["usage"], {"prompt_tokens": 1000, "completion_tokens": 200})
        charge, estimate = self.ledger.reserved[0]
        self.assertIs(charge, self.charge)
        self.assertGreater(estimate, 0.2, "輸出上限 20000 照輸出單價算進估計")
        sent = self.created[0]
        self.assertEqual((sent["workspace"], sent["effort"], sent["max_tokens"]), ("sponsor", "low", 20000))
        self.assertEqual(sent["tools"], [{"name": "search", "description": "", "input_schema": {"type": "object"}}])
        self.assertEqual(sent["tool_choice"], {"type": "none"})
        self.assertEqual(sent["system"], [{"type": "text", "text": "人設"}])
        self.assertAlmostEqual(self.call.spent_usd, 0.002 + 0.002)
        self.assertEqual([n.scope for n in self.call.notices], ["user:7"])

    async def test_nothing_is_sent_without_a_charge_with_the_switch_off_or_while_disabled(self):
        self.assertEqual(await self.kind_of(call=False), "claude_unbilled")
        self.switch.claude_mode = "off"
        self.assertEqual(await self.kind_of(), "claude_off")
        self.switch.claude_mode = "on"
        with mock.patch.object(self.ls, "_claude_disabled", True):
            self.assertEqual(await self.kind_of(), "claude_ledger")
        self.assertEqual((self.created, self.ledger.reserved), ([], []))

    async def test_local_only_guardrails_in_the_system_prompt_stop_the_request(self):
        self.local_text = "只給本地的那段"
        self.messages[0]["content"] = "人設\n\n只給本地的那段"
        self.assertEqual(await self.kind_of(), "claude_guardrail")
        self.assertEqual([a[0] for a in self.alerts], ["claude_guardrail"])
        self.assertEqual((self.created, self.ledger.reserved), ([], []), "不預扣、不送")

    async def test_quota_and_api_errors(self):
        self.ledger.reserve_error = self.cu.QuotaExceeded("user", 10.0, 9.99, 0.2)
        with self.assertRaises(self.ls.ClaudeUnavailable) as ctx:
            await self.send()
        self.assertEqual((ctx.exception.kind, ctx.exception.detail), ("claude_quota", "user"),
                         "細節是哪個上限：/askai 高階照它說是個人還是總池用完")
        self.assertEqual(self.created, [])
        self.ledger.reserve_error = None
        self.error = ac.ClaudeCallError("credit", "Your credit balance is too low", status=400)
        with self.assertLogs(self.ls.logger, "WARNING"):
            with self.assertRaises(self.ls.ClaudeUnavailable) as ctx:
                await self.send()
        self.assertEqual((ctx.exception.kind, ctx.exception.detail), ("claude_unavailable", "credit"))
        self.assertEqual(self.ledger.released, ["R1"])
        self.assertEqual([a[:2] for a in self.alerts], [("claude_api", "credit")])
        self.assertEqual(1, self.ledger.credit_checks, "額度不足：請用量帳核對帳上用到總額了沒")

    async def test_a_refusal_is_still_billed_then_reported(self):
        self.reply = ac.ClaudeReply(text="", tool_calls=[], blocks=[], stop_reason="refusal", model="claude-x",
                                    usage={"input_tokens": 500, "output_tokens": 0}, refusal_category="general_harms")
        with self.assertRaises(self.ls.ClaudeUnavailable) as ctx:
            await self.send()
        self.assertEqual((ctx.exception.kind, ctx.exception.detail), ("claude_refusal", "general_harms"))
        self.assertEqual(len(self.ledger.settled), 1)

    async def test_the_status_remembers_the_last_success_and_api_error(self):
        with mock.patch.object(self.ls, "_claude_last", {}):
            await self.send()
            self.assertIn("ok_at", self.ls._claude_last)
            self.error = ac.ClaudeCallError("overloaded", "busy", status=529)
            with self.assertLogs(self.ls.logger, "WARNING"), self.assertRaises(self.ls.ClaudeUnavailable):
                await self.send()
            self.assertEqual((self.ls._claude_last["error_kind"], self.ls._claude_last["alert"]), ("overloaded", False))

    async def test_a_missing_package_releases_alerts_and_does_not_block_research(self):
        self.error = ac.ClaudeCallError("no_sdk", "這個映像沒有 anthropic 套件")
        with mock.patch.object(self.ls, "_claude_last", {}):
            with self.assertLogs(self.ls.logger, "WARNING"), self.assertRaises(self.ls.ClaudeUnavailable) as ctx:
                await self.send()
            self.assertEqual({}, self.ls._claude_last, "轉送（交辦研究）不用套件：不記成連不上")
            self.assertFalse(self.ls.claude_unreachable())
        self.assertEqual((ctx.exception.kind, ctx.exception.detail), ("claude_unavailable", "no_sdk"), "改用本地")
        self.assertEqual(self.ledger.released, ["R1"], "預扣撤銷")
        self.assertEqual([a[:2] for a in self.alerts], [("claude_api", "no_sdk")])

    async def test_the_probe_lists_models_for_each_workspace_with_a_key(self):
        class Probe:
            def has_key(self, workspace):
                return workspace == "sponsor"

            async def list_models(self, workspace):
                return ["claude-x", "claude-y"]

        with mock.patch.object(self.ls, "_get_claude_client", lambda: Probe()):
            ok, text = await self.ls.claude_probe()
            self.assertEqual((ok, text), (True, "sponsor 通（看得到 2 顆模型）"))
            self.assertEqual(self.ls.claude_status()["keys"], ["sponsor"])

    async def test_a_ledger_that_cannot_be_written_disables_claude(self):
        self.ledger.settle_error = self.cu.LedgerError("down")
        choice, _ = await self.send()
        self.assertEqual(choice["message"]["content"], "好", "錢已經花了，這次的回答照給")
        self.assertTrue(self.ls._claude_disabled)
        self.assertEqual([a[0] for a in self.alerts], ["claude_ledger"])
        self.assertEqual(await self.kind_of(), "claude_ledger")


if __name__ == "__main__":
    unittest.main()
