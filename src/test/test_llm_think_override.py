"""思考開關與強度送出前怎麼寫（`LLMService._build_chat_extra_body`＋`backend_admin.chat_style_for`）。

守的底線：
  - 只看設定檔頂層，呼叫端指定的優先；extra_body 裡舊寫法的思考設定不生效、記一次警告
  - 照後端翻寫法：Lemonade、vLLM 用 `chat_template_kwargs`，Ollama 用頂層 `reasoning_effort`；收不到的欄位不送
  - 強度只送這顆模型收的，不收往下換、不往上，沒有就不帶：模板收到不認得的強度，整個請求失敗
  - 關著思考一律不帶強度：模板收到「思考關＋強度」，整個請求失敗
  - 思考預算只送 llama.cpp 的後端（Lemonade）、只在開著思考時帶，連同收尾那句；vLLM、Ollama 不帶，沒給預算也不帶；
    設定檔 extra_body 寫了預算欄位不送、記警告
  - 拿到閘門才決定送哪顆：排隊時主模型換了送新的、強度照新的；清空的讀字、換掉的審核模型不送

用暫存設定檔、不碰網路；只有「正式設定檔的主模型、插話、人格模型都登記了強度」那案讀正式檔。
"""

import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from services import llm_service as llm_service_module  # noqa: E402
from services.llm_service import LLMService  # noqa: E402
from sys_settings.llm_settings import (  # noqa: E402
    LLM_RUNTIME_CONFIG_PATH, REASONING_EFFORT_ORDER, BackendProfile, LLMRuntimeConfig, fit_reasoning_effort,
    load_llm_runtime_config,
)

# 舊寫法：思考開關寫在各家的 extra_body（這樣寫的設定檔照樣要送出一樣的內容）
LEMONADE_EXTRA_OLD = {"chat_template_kwargs": {"enable_thinking": True}, "cache_prompt": True}
OLLAMA_EXTRA_OLD = {"think": True, "keep_alive": "10m", "options": {"num_ctx": 16384, "repeat_penalty": 1.15}}
# 現在的寫法：extra_body 只留那家獨有的
LEMONADE_EXTRA = {"cache_prompt": True}
OLLAMA_EXTRA = {"keep_alive": "10m"}


#: 測試用的模型與它收的強度（預設收 medium、low 兩級）
MODEL = "main-model"
ACCEPTS = ("medium", "low")


def service_with(backend, extra_body, *, think=True, effort=None, accepts=ACCEPTS):
    """繞過 __init__（會讀 prompt 檔），只裝上待測方法需要的狀態。`accepts`：這顆模型收哪些強度；None＝設定檔沒登記這顆。"""
    svc = LLMService.__new__(LLMService)
    config = LLMRuntimeConfig(
        backend=backend,
        model=MODEL,
        embed_model="embed-model",
        backends={backend: BackendProfile(extra_body=dict(extra_body))},
        think=think,
        reasoning_effort=effort,
        reasoning_efforts={} if accepts is None else {MODEL: list(accepts)},
    )
    svc._load_runtime_config_cached = lambda: config  # type: ignore[method-assign]
    return svc


def build(svc, **kwargs):
    for name in ("think", "repeat_penalty", "num_ctx", "keep_alive"):
        kwargs.setdefault(name, None)
    kwargs.setdefault("model", MODEL)
    return svc._build_chat_extra_body(**kwargs)


class _Base(unittest.TestCase):
    """同一種情況的警告一個行程只記一次：每個測試前清掉「記過了」的紀錄，前一個測試才不會吃掉後面要等的警告。"""

    def setUp(self):
        llm_service_module._stale_think_keys_warned.clear()
        llm_service_module._effort_changes_warned.clear()


class LiveConfigTests(_Base):
    """設定檔的 extra_body 還留著舊寫法時，各功能送出的內容不能變。"""

    def test_default_request_is_unchanged(self):
        self.assertEqual(build(service_with("lemonade", LEMONADE_EXTRA_OLD)), LEMONADE_EXTRA_OLD)

    def test_interjection_at_medium_is_unchanged(self):
        body = build(service_with("lemonade", LEMONADE_EXTRA_OLD), reasoning_effort="medium")
        self.assertEqual(body, {"chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "medium"},
                                "cache_prompt": True})

    def test_thinking_off_is_unchanged(self):
        body = build(service_with("lemonade", LEMONADE_EXTRA_OLD), think=False)
        self.assertEqual(body, {"chat_template_kwargs": {"enable_thinking": False}, "cache_prompt": True})

    def test_moving_the_switch_to_the_top_level_sends_the_same_body(self):
        before = build(service_with("lemonade", LEMONADE_EXTRA_OLD), reasoning_effort="medium")
        after = build(service_with("lemonade", LEMONADE_EXTRA), reasoning_effort="medium")
        self.assertEqual(before, after)


class ThinkTests(_Base):
    def test_top_level_think_decides_when_the_caller_says_nothing(self):
        body = build(service_with("lemonade", LEMONADE_EXTRA, think=False))
        self.assertIs(body["chat_template_kwargs"]["enable_thinking"], False)

    def test_the_caller_wins_over_the_top_level(self):
        body = build(service_with("lemonade", LEMONADE_EXTRA, think=False), think=True)
        self.assertIs(body["chat_template_kwargs"]["enable_thinking"], True)

    def test_vllm_uses_the_same_template_switch(self):
        # vLLM 也要收到思考開關：不然關掉思考的功能（人格萃取的收集步驟、探測）在 vLLM 上照樣思考
        body = build(service_with("vllm", {}), think=False)
        self.assertEqual(body, {"chat_template_kwargs": {"enable_thinking": False}})

    def test_ollama_turns_thinking_off_with_reasoning_effort_none(self):
        body = build(service_with("ollama", OLLAMA_EXTRA), think=False)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertNotIn("think", body, "Ollama 的 OpenAI 相容端點沒有 think 欄位")
        self.assertNotIn("chat_template_kwargs", body)

    def test_ollama_thinking_on_sends_nothing(self):
        self.assertEqual(build(service_with("ollama", OLLAMA_EXTRA)), OLLAMA_EXTRA)

    def test_resolve_reads_only_the_top_level(self):
        svc = service_with("lemonade", {"chat_template_kwargs": {"enable_thinking": False}}, think=True)
        self.assertTrue(svc.resolve_request_think(), "各家 extra_body 裡的舊寫法不算數")
        self.assertFalse(svc.resolve_request_think(False))

    def test_without_a_config_it_thinks(self):
        svc = LLMService.__new__(LLMService)
        svc._load_runtime_config_cached = lambda: None  # type: ignore[method-assign]
        self.assertTrue(svc.resolve_request_think())
        self.assertIs(build(svc)["chat_template_kwargs"]["enable_thinking"], True)


class EffortTests(_Base):
    """思考強度從哪來（呼叫端指定的優先，再來頂層）、各家後端寫在哪裡。"""

    def test_generation_config_rejects_bad_fields_and_duplicate_model_names(self):
        from pydantic import ValidationError

        for profiles in (
            {MODEL: {"top_p": 1.1}},
            {MODEL: {"temperature": -0.1}},
            {MODEL: {"reasoning_effort": "max"}},
            {MODEL: {"temp": 0.6}},
            {MODEL: {}, f"user.{MODEL}": {}},
        ):
            with self.subTest(profiles=profiles), self.assertRaises(ValidationError):
                LLMRuntimeConfig(model=MODEL, embed_model="e", model_generation_options=profiles)

    def test_top_level_effort_is_used_when_the_caller_says_nothing(self):
        body = build(service_with("lemonade", LEMONADE_EXTRA, effort="low"))
        self.assertEqual(body["chat_template_kwargs"]["reasoning_effort"], "low")

    def test_the_caller_wins_over_the_top_level(self):
        body = build(service_with("lemonade", LEMONADE_EXTRA, effort="low"), reasoning_effort="medium")
        self.assertEqual(body["chat_template_kwargs"]["reasoning_effort"], "medium")

    def test_no_effort_anywhere_sends_none(self):
        self.assertNotIn("reasoning_effort", build(service_with("lemonade", LEMONADE_EXTRA))["chat_template_kwargs"])

    def test_vllm_gets_it_in_the_template_kwargs(self):
        body = build(service_with("vllm", {}), reasoning_effort="medium")
        self.assertEqual(body["chat_template_kwargs"]["reasoning_effort"], "medium")

    def test_ollama_gets_it_at_the_top_level(self):
        body = build(service_with("ollama", OLLAMA_EXTRA), reasoning_effort="medium")
        self.assertEqual(body["reasoning_effort"], "medium")
        self.assertNotIn("chat_template_kwargs", body)

    def test_ollama_thinking_off_beats_the_effort(self):
        body = build(service_with("ollama", OLLAMA_EXTRA), think=False, reasoning_effort="medium")
        self.assertEqual(body["reasoning_effort"], "none")


class EffortPerModelTests(_Base):
    """每顆模型的模板只收幾種強度，收到不認得的、或關著思考卻帶了強度，整個請求失敗：送出前照那顆收的換。"""

    NO_MEDIUM = ("xhigh", "high", "low")
    NO_HIGH = ("xhigh", "medium", "low")

    def effort(self, wanted, accepts, **kwargs):
        body = build(service_with("lemonade", LEMONADE_EXTRA, accepts=accepts), reasoning_effort=wanted, **kwargs)
        return body["chat_template_kwargs"].get("reasoning_effort")

    def test_a_level_the_model_takes_is_sent_as_is(self):
        for level in self.NO_MEDIUM:
            with self.subTest(level=level), self.assertNoLogs(llm_service_module.logger, "WARNING"):
                self.assertEqual(level, self.effort(level, self.NO_MEDIUM))

    def test_a_level_it_does_not_take_steps_down_never_up(self):
        with self.assertLogs(llm_service_module.logger, "WARNING") as logs:
            self.assertEqual("low", self.effort("medium", self.NO_MEDIUM), "medium 不收：往下是 low，不是往上的 high")
        self.assertIn("medium", logs.output[0])
        self.assertIn("low", logs.output[0])
        self.assertIn(MODEL, logs.output[0])
        with self.assertLogs(llm_service_module.logger, "WARNING"):
            self.assertEqual("medium", self.effort("high", self.NO_HIGH))

    def test_nothing_below_means_no_effort_is_sent(self):
        with self.assertLogs(llm_service_module.logger, "WARNING"):
            self.assertIsNone(self.effort("low", ("xhigh", "high")))
        llm_service_module._effort_changes_warned.clear()   # 同一顆、同一級只記一次：下面是另一種情況，重新算
        with self.assertLogs(llm_service_module.logger, "WARNING"):
            self.assertIsNone(self.effort("low", ()), "登記成空清單＝這顆什麼強度都不收")

    def test_a_model_that_is_not_listed_gets_no_effort(self):
        with self.assertLogs(llm_service_module.logger, "WARNING") as logs:
            self.assertIsNone(self.effort("low", None))
        self.assertIn("reasoning_efforts", logs.output[0], "警告要講去哪裡登記")

    def test_the_top_level_effort_is_fitted_too(self):
        svc = service_with("lemonade", LEMONADE_EXTRA, effort="medium", accepts=self.NO_MEDIUM)
        with self.assertLogs(llm_service_module.logger, "WARNING"):
            self.assertEqual("low", build(svc)["chat_template_kwargs"]["reasoning_effort"])

    def test_thinking_off_never_carries_an_effort(self):
        for wanted in ("low", "medium", "xhigh"):
            with self.subTest(wanted=wanted), self.assertNoLogs(llm_service_module.logger, "WARNING"):
                self.assertIsNone(self.effort(wanted, self.NO_MEDIUM, think=False))
        svc = service_with("lemonade", LEMONADE_EXTRA, think=False, effort="low", accepts=self.NO_MEDIUM)
        self.assertEqual({"enable_thinking": False}, build(svc)["chat_template_kwargs"], "頂層關思考時頂層的強度也不帶")

    def test_the_other_models_list_does_not_apply(self):
        svc = service_with("lemonade", LEMONADE_EXTRA, accepts=self.NO_MEDIUM)
        with self.assertLogs(llm_service_module.logger, "WARNING"):
            body = build(svc, model="some-other-model", reasoning_effort="low")
        self.assertNotIn("reasoning_effort", body["chat_template_kwargs"], "照送請求的那顆查，不是照主模型")

    def test_the_warning_is_logged_once_per_model_and_level(self):
        svc = service_with("lemonade", LEMONADE_EXTRA, accepts=self.NO_MEDIUM)
        with self.assertLogs(llm_service_module.logger, "WARNING") as logs:
            for _ in range(3):
                build(svc, reasoning_effort="medium")
            build(svc, reasoning_effort="medium", model="another")
        self.assertEqual(2, len(logs.output), "同一顆、同一級只記一次；換一顆另記")
        svc = service_with("lemonade", LEMONADE_EXTRA, accepts=("xhigh", "high"))
        with self.assertLogs(llm_service_module.logger, "WARNING") as logs:
            self.assertIsNone(build(svc, reasoning_effort="medium")["chat_template_kwargs"].get("reasoning_effort"))
        self.assertIn("往下沒有", logs.output[0], "設定檔改了收哪些、換成的結果不同，要再記一次")

    def test_fit_reasoning_effort_walks_down_the_order(self):
        self.assertEqual(("xhigh", "high", "medium", "low"), REASONING_EFFORT_ORDER)
        cases = [("xhigh", self.NO_HIGH, "xhigh"), ("high", self.NO_HIGH, "medium"), ("medium", self.NO_MEDIUM, "low"),
                 ("xhigh", ("low",), "low"), ("low", ("xhigh",), None), (None, self.NO_MEDIUM, None), ("", self.NO_MEDIUM, None),
                 ("low", None, None), ("max", self.NO_MEDIUM, None)]
        for wanted, accepted, expected in cases:
            with self.subTest(wanted=wanted, accepted=accepted):
                self.assertEqual(expected, fit_reasoning_effort(wanted, accepted))

    def test_the_config_rejects_a_level_that_is_not_one_of_the_four(self):
        from pydantic import ValidationError
        for bad in ({MODEL: ["max"]}, {MODEL: ["HIGH"]}, {MODEL: "low"}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                LLMRuntimeConfig(backend="lemonade", model=MODEL, embed_model="e", reasoning_efforts=bad)

    def test_the_nightly_online_efforts_do_not_widen_with_the_local_ones(self):
        """夜間資料庫交給線上模型的強度是另一個型別：本地模板放寬到四級，不代表線上那顆也收。"""
        from pydantic import ValidationError
        from sys_settings.llm_settings import KnowledgeJobSettings
        self.assertEqual("medium", KnowledgeJobSettings(reasoning_effort="medium").reasoning_effort)
        for bad in ("xhigh", "high"):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                KnowledgeJobSettings(reasoning_effort=bad)

    def test_the_real_config_lists_every_model_it_asks_to_think(self):
        """線上的設定檔：主模型、插話、人格三個欄位用的模型都要登記收哪些強度，不然設了強度也不會帶。"""
        config = load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH)
        for field in ("model", "ambient_model", "personality_model"):
            name = getattr(config, field)
            if name:
                with self.subTest(field=field, model=name):
                    self.assertIn(name, config.reasoning_efforts)
                    self.assertTrue(config.reasoning_efforts[name])


class StaleProfileKeyTests(_Base):
    """extra_body 裡還寫著思考設定：不生效、記一次警告，不改到設定檔的快取物件。"""

    def test_an_effort_left_in_the_profile_is_not_sent(self):
        svc = service_with("lemonade", {"chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "low"}})
        with self.assertLogs(llm_service_module.logger, "WARNING") as logs:
            body = build(svc)
        self.assertNotIn("reasoning_effort", body["chat_template_kwargs"])
        self.assertIn("reasoning_effort", logs.output[0])

    def test_the_warning_is_logged_once(self):
        svc = service_with("ollama", OLLAMA_EXTRA_OLD)
        with self.assertLogs(llm_service_module.logger, "WARNING"):
            build(svc)
        with self.assertNoLogs(llm_service_module.logger, "WARNING"):
            build(svc)

    def test_the_ollama_think_field_is_dropped(self):
        body = build(service_with("ollama", OLLAMA_EXTRA_OLD), think=False)
        self.assertNotIn("think", body)
        self.assertEqual(body["reasoning_effort"], "none")

    def test_ollama_options_are_dropped_with_a_warning(self):
        # OpenAI 相容端點沒有 options：上下文長度寫在這裡以為生效、其實照 Modelfile 跑
        with self.assertLogs(llm_service_module.logger, "WARNING") as logs:
            body = build(service_with("ollama", OLLAMA_EXTRA_OLD))
        self.assertNotIn("options", body)
        self.assertEqual(body["keep_alive"], "10m", "那家認得的欄位照送")
        self.assertIn("options", logs.output[0])

    def test_a_clean_profile_logs_nothing(self):
        with self.assertNoLogs(llm_service_module.logger, "WARNING"):
            build(service_with("lemonade", LEMONADE_EXTRA), think=False, reasoning_effort="medium")

    def test_the_cached_config_is_not_changed(self):
        svc = service_with("lemonade", LEMONADE_EXTRA_OLD)
        build(svc, think=False, reasoning_effort="medium")
        self.assertEqual(svc._load_runtime_config_cached().backends["lemonade"].extra_body, LEMONADE_EXTRA_OLD)


class ReasoningBudgetTests(_Base):
    """思考預算：只有 llama.cpp 的 server 收這兩個欄位；別家收到不認得的欄位可能整個請求失敗，關著思考也沒東西可切。"""

    def budget_body(self, backend, extra, **kwargs):
        svc = service_with(backend, extra)
        svc.settings = llm_service_module.LLM_SERVICE_SETTINGS
        return build(svc, **kwargs)

    def test_lemonade_gets_the_budget_and_the_closing_line(self):
        body = self.budget_body("lemonade", LEMONADE_EXTRA, reasoning_budget=4000)
        self.assertEqual(4000, body["reasoning_budget_tokens"])
        self.assertEqual(llm_service_module.LLM_SERVICE_SETTINGS.reasoning_budget_message, body["reasoning_budget_message"])
        self.assertIs(True, body["chat_template_kwargs"]["enable_thinking"], "模板變數照舊")

    def test_no_budget_sends_neither_field(self):
        body = self.budget_body("lemonade", LEMONADE_EXTRA)
        self.assertNotIn("reasoning_budget_tokens", body)
        self.assertNotIn("reasoning_budget_message", body)

    def test_thinking_off_carries_no_budget(self):
        body = self.budget_body("lemonade", LEMONADE_EXTRA, think=False, reasoning_budget=4000)
        self.assertNotIn("reasoning_budget_tokens", body)
        self.assertNotIn("reasoning_budget_message", body)

    def test_vllm_and_ollama_get_no_budget(self):
        for backend, extra in (("vllm", {}), ("ollama", OLLAMA_EXTRA)):
            with self.subTest(backend=backend):
                body = self.budget_body(backend, extra, reasoning_budget=4000)
                self.assertFalse([key for key in body if "budget" in key], body)

    def test_a_budget_written_in_the_profile_is_dropped_with_a_warning(self):
        # 寫在設定檔的話，每個開著思考的請求（/askai、被點名、人格 agent）都會被切，不只呼叫端要的那幾個
        written = {"reasoning_budget_tokens": 50, "thinking_budget_tokens": 50, "reasoning_budget_message": "停"}
        for backend in ("lemonade", "vllm"):
            with self.subTest(backend=backend):
                llm_service_module._stale_think_keys_warned.clear()
                with self.assertLogs(llm_service_module.logger, "WARNING") as logs:
                    body = self.budget_body(backend, {**LEMONADE_EXTRA, **written})
                self.assertFalse([key for key in body if "budget" in key], body)
                self.assertIn("reasoning_budget_tokens", logs.output[0])
        body = self.budget_body("lemonade", {**LEMONADE_EXTRA, **written}, reasoning_budget=4000)
        self.assertEqual(4000, body["reasoning_budget_tokens"], "呼叫端給的照送")
        self.assertEqual(llm_service_module.LLM_SERVICE_SETTINGS.reasoning_budget_message, body["reasoning_budget_message"])
        self.assertNotIn("thinking_budget_tokens", body)


class UnreachableKnobsTests(_Base):
    """那家後端收不到的參數不送：Lemonade 不收 Ollama 的那幾個，Ollama 的 OpenAI 相容端點沒有 options。"""

    def test_lemonade_does_not_get_ollama_knobs(self):
        body = build(service_with("lemonade", LEMONADE_EXTRA), keep_alive="30m", num_ctx=32768, repeat_penalty=1.05)
        for name in ("keep_alive", "options", "num_ctx", "repeat_penalty"):
            self.assertNotIn(name, body)

    def test_ollama_gets_keep_alive_but_not_the_context_size(self):
        body = build(service_with("ollama", OLLAMA_EXTRA), keep_alive="1h", num_ctx=2048, repeat_penalty=1.05)
        self.assertEqual(body["keep_alive"], "1h")
        self.assertNotIn("options", body, "OpenAI 相容端點沒有 options，送了也收不到")


if __name__ == "__main__":
    unittest.main()


# 主模型 A、讀字 X、審核是換入清單裡的那顆；A 只收 xhigh、B 只收 medium 與 low，改送 B 時看得出強度跟著換
GATE_CONFIG = {
    "backend": "lemonade", "model": "A", "ambient_model": "A", "embed_model": "emb", "ocr_model": "X",
    "moderation_model": "user.M1", "think": True, "reasoning_effort": "xhigh",
    "reasoning_efforts": {"A": ["xhigh"], "B": ["medium", "low"]},
    "backends": {"lemonade": {"model_load_options": {"A": {"ctx_size": 1}, "B": {"ctx_size": 2}},
                              "swap_in_models": ["user.M1"]}},
}


class _GateClient:
    """假的後端：記下送了哪顆、帶什麼 extra_body；admin 記確認載入。"""

    def __init__(self):
        self.sent = []
        self.sampling = []
        self.ensured = []
        self.admin = self

    def ensure_loaded(self, *, model, options, load_timeout=180.0):
        self.ensured.append(model)

    def is_loaded(self, model):
        return True

    def load(self, **kwargs):
        raise AssertionError("不該載入")

    def unload(self, **kwargs):
        raise AssertionError("不該卸載")

    async def chat_completion(self, *, model, messages, extra_body=None, **kwargs):
        self.sent.append((model, extra_body))
        self.sampling.append(tuple((extra_body or {}).get(key, kwargs.get(key)) for key in ("temperature", "top_p")))
        return {"choices": [{"message": {"content": f"from {model}"}, "finish_reason": "stop"}]}


class GateModelTests(unittest.IsolatedAsyncioTestCase):
    """拿到閘門才決定送哪顆（`gate_model`）：排隊時主模型換了送新的；換下來的讀字、審核模型不送。"""

    def setUp(self):
        from sys_settings import llm_settings
        from utils import hot_files
        self.llm_settings, self.hot_files = llm_settings, hot_files
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "llm_runtime_config.json"
        llm_settings._reset_replacements()
        self.addCleanup(llm_settings._reset_replacements)
        self.addCleanup(hot_files.forget, self.path)
        self.stamp = time.time()
        self.write(GATE_CONFIG)
        svc = LLMService.__new__(LLMService)
        svc.settings = llm_service_module.LLM_SERVICE_SETTINGS.model_copy(update={"llm_runtime_model_path": str(self.path)})
        svc._load_runtime_config_cached = lambda: load_llm_runtime_config(self.path)  # type: ignore[method-assign]
        svc.base_url = "http://backend.test"
        svc.timeout = 30
        svc.model_default = "A"
        svc.context_safety_rules = llm_service_module.load_context_safety_rules(svc.settings.llm_context_safety_rules_path)
        svc._client = _GateClient()
        self.svc, self.client = svc, svc._client
        llm_service_module._effort_changes_warned.clear()
        patcher = unittest.mock.patch.object(llm_service_module, "_SWAP_LEFTOVERS_CHECKED", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.stamp += 2
        os.utime(self.path, (self.stamp, self.stamp))
        self.hot_files.forget(self.path)
        load_llm_runtime_config(self.path)

    def changed(self, **fields):
        data = json.loads(json.dumps(GATE_CONFIG))
        backend = fields.pop("lemonade", None)
        data.update(fields)
        if backend:
            data["backends"]["lemonade"].update(backend)
        self.write(data)

    async def test_wait_limit_only_applies_before_the_model_owns_the_gate(self):
        """同樣的零秒排隊上限，忙碌時不碰後端，立刻拿到時允許推論讓出執行權。"""
        import asyncio
        from llm.client import gpu_gate

        async def ask():
            return await self.svc.chat_with_tools(
                model="A", messages=[{"role": "user", "content": "話題"}],
                loaded_only=True, gate_wait_seconds=0, timeout=6)

        original = self.client.chat_completion

        async def reply(**kwargs):
            self.assertEqual(6, kwargs["timeout"])
            await asyncio.sleep(0)
            return await original(**kwargs)

        with (unittest.mock.patch.object(self.svc, "model_loaded", return_value=True),
              unittest.mock.patch.object(self.client, "chat_completion", side_effect=reply) as sent,
              unittest.mock.patch.object(gpu_gate, "_CROSS_PROCESS_YIELD_S", 0)):
            async with gpu_gate.gpu_exclusive("active"):
                with self.assertRaises(gpu_gate.GpuBusy):
                    await ask()
                self.assertEqual("active", gpu_gate.current_owner())
                sent.assert_not_awaited()
            await ask()
            sent.assert_awaited_once()
            self.assertFalse(gpu_gate.stream_busy())

    async def test_queued_classification_keeps_its_place_while_the_prompt_is_open(self):
        """第一題的閘門交棒先於後到的同級請求和插話，收回按鈕慢也不能占住顯示卡。"""
        import asyncio
        from llm.client import gpu_gate
        from utils import output_intent

        shown, close = asyncio.Event(), asyncio.Event()
        order, tasks, buttons = [], [], []
        paid = unittest.mock.AsyncMock()

        async def choose(busy, *, pending):
            self.assertTrue(busy)
            buttons.append(pending)
            shown.set()
            await pending.ready
            await close.wait()
            return "local"

        async def loaded(model):
            # 實際送出前先查模型在不在，這一刻按鈕就必須已經失效。
            self.assertTrue(buttons[0].ready.done())
            self.assertFalse(buttons[0].withdraw())
            await asyncio.sleep(0)
            return True

        async def reply(**kwargs):
            order.append("分類")
            data = dict(task="chat", check="ok", lookup="none", encoding="none", identify=False)
            return {"choices": [{"message": {"content": json.dumps(data)}, "finish_reason": "stop"}]}

        async def next_turn(label, priority):
            with gpu_gate.gpu_priority(priority):
                async with gpu_gate.stream_exclusive():
                    order.append(label)

        with (unittest.mock.patch.object(output_intent, "GPU_WAIT_SECONDS", 0),
              unittest.mock.patch.object(self.svc, "model_loaded", side_effect=loaded),
              unittest.mock.patch.object(self.client, "chat_completion", side_effect=reply) as send,
              unittest.mock.patch.object(gpu_gate, "_CROSS_PROCESS_YIELD_S", 0)):
            try:
                async with gpu_gate.gpu_exclusive("current"):
                    with gpu_gate.gpu_priority(gpu_gate.Priority.INTERACTIVE):
                        first = asyncio.create_task(output_intent.classify(
                            self.svc, "A", "問候", [], choose=choose, fallback=paid))
                    tasks.append(first)
                    await asyncio.wait_for(shown.wait(), 2)
                    tasks.append(asyncio.create_task(next_turn("插話", gpu_gate.Priority.AMBIENT)))
                    tasks.append(asyncio.create_task(next_turn("第二題", gpu_gate.Priority.INTERACTIVE)))
                    await asyncio.sleep(0)
                    self.assertEqual("current", gpu_gate.current_owner())
                    self.assertFalse(order)
                await asyncio.wait_for(asyncio.gather(*tasks[1:]), 3)
                self.assertEqual(["分類", "第二題", "插話"], order)
                self.assertFalse(gpu_gate.stream_busy())
                self.assertFalse(first.done())
                close.set()
                self.assertEqual("chat", (await asyncio.wait_for(first, 2)).task)
                send.assert_awaited_once()
                paid.assert_not_awaited()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_loaded_only_never_loads_or_replaces_the_model(self):
        """需求分類不應擠掉其他工作。即使模型剛被換下，也不能改用新模型完成一半的複核。"""
        async def ask():
            return await self.svc.chat_with_tools(model="A", messages=[{"role": "user", "content": "話題"}],
                                                  loaded_only=True)

        with unittest.mock.patch.object(self.client, "chat_completion", wraps=self.client.chat_completion) as send:
            with unittest.mock.patch.object(self.svc, "model_loaded", return_value=True):
                await ask()
            self.assertFalse(send.await_args.kwargs["self_heal"])
            for loaded in (False, None):
                with unittest.mock.patch.object(self.svc, "model_loaded", return_value=loaded):
                    with self.assertRaises(ConnectionError):
                        await ask()
            self.changed(model="B", ambient_model="B")
            with self.assertRaises(ConnectionError):
                await ask()
            self.assertEqual(1, send.await_count)
            self.assertFalse(self.client.ensured)

    async def test_a_request_queued_for_the_old_main_goes_to_the_new_one(self):
        self.changed(model="B", ambient_model="B")
        with self.assertLogs("services.llm_service", "INFO") as logs:
            reply = await self.svc.chat_raw(model="A", messages=[{"role": "user", "content": "嗨"}])
        self.assertEqual("from B", reply)
        model, extra = self.client.sent[0]
        self.assertEqual("B", model)
        self.assertEqual("medium", extra["chat_template_kwargs"]["reasoning_effort"], "強度照實際送的那顆換")
        self.assertEqual(["B"], self.client.ensured, "確認載入的是新的那顆")
        self.assertTrue(any("改送 B" in line for line in logs.output))

    async def test_generation_profiles_follow_the_sent_model_and_allow_overrides(self):
        """取樣參數與強度照實際送的那顆（B）的預設，單次指定的優先；後端 extra_body 的共用溫度蓋不過它們。"""
        self.changed(model="B", ambient_model="B", model_generation_options={
            "A": {"temperature": 1.0, "top_p": 0.95, "reasoning_effort": "xhigh"},
            "B": {"temperature": 0.6, "top_p": 0.8, "reasoning_effort": "low"},
        }, lemonade={"extra_body": {"temperature": 0.9, "top_p": 0.9}})
        messages = [{"role": "user", "content": "嗨"}]
        await self.svc.chat_raw(model="A", messages=messages, max_tokens=42)
        await self.svc.chat_with_tools(model="B", messages=messages, temperature=0.0,
                                       reasoning_effort="medium", max_tokens=24)
        await self.svc.chat_raw(model="B", messages=messages, think=False)
        self.assertEqual([(0.6, 0.8), (0.0, 0.8), (0.6, 0.8)], self.client.sampling)
        self.assertEqual(["B", "B", "B"], [model for model, _ in self.client.sent])
        first, second, third = [body for _, body in self.client.sent]
        self.assertEqual("low", first["chat_template_kwargs"]["reasoning_effort"])
        self.assertEqual("medium", second["chat_template_kwargs"]["reasoning_effort"])
        self.assertEqual({"enable_thinking": False}, third["chat_template_kwargs"])
        self.assertEqual((42, 24), (first["max_tokens"], second["max_tokens"]))

    async def test_the_budget_reaches_the_request_from_both_send_paths(self):
        messages = [{"role": "user", "content": "嗨"}]
        await self.svc.chat_raw(model="A", messages=messages, reasoning_budget=300)
        await self.svc.chat_with_tools(model="A", messages=messages, reasoning_budget=200)
        await self.svc.chat_raw(model="A", messages=messages)
        self.assertEqual([300, 200, None], [body.get("reasoning_budget_tokens") for _, body in self.client.sent])

    async def test_a_request_for_the_cleared_ocr_model_is_not_sent(self):
        self.changed(ocr_model=None)
        with self.assertRaises(llm_service_module.ModelRetired) as caught:
            await self.svc.chat_raw(model="X", messages=[{"role": "user", "content": "讀字"}], self_heal=False)
        self.assertEqual("model_swap", caught.exception.kind)
        self.assertEqual([], self.client.sent)

    async def test_the_old_moderation_model_on_the_normal_path_is_not_sent(self):
        self.changed(moderation_model="user.M2", lemonade={"swap_in_models": ["user.M2"]})
        with self.assertRaises(llm_service_module.ModelRetired):
            await self.svc.chat_raw(model="user.M1", messages=[{"role": "user", "content": "審核"}])
        self.assertEqual([], self.client.sent, "沒送到新的審核模型、也沒照一般路徑送舊的")

    def test_a_swap_in_name_on_the_normal_path_is_refused(self):
        with self.assertRaises(llm_service_module.ModelRetired):
            self.svc.gate_model("user.M1")
        self.assertEqual("A", self.svc.gate_model("A"))

    async def test_probing_the_cleared_ocr_model_sends_nothing(self):
        self.changed(ocr_model=None)
        result = await self.svc.probe_as_is("X", messages=[{"role": "user", "content": "x"}], timeout=5)
        self.assertFalse(result.ok)
        self.assertIn("換下來", result.detail)

    async def test_generate_reply_reports_model_swap(self):
        self.changed(ocr_model=None)
        result = await self.svc.generate_reply(prompt="讀這張", system="你是讀字員", model="X", think=False)
        self.assertEqual("model_swap", result.error_kind)
        self.assertEqual([], self.client.sent)
