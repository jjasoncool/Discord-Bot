"""後端 admin 的登記與 Ollama 的 admin：`llm/client/backend_admin.py`、`llm/client/ollama_admin.py`。

守的底線：
  1. `admin_for`：lemonade → LemonadeAdmin、ollama → OllamaAdmin、其他（vLLM、None）→ None；通用流程靠這個 None 不做後端專屬的事。
  2. OllamaAdmin：卸載是空的 /api/generate 帶 keep_alive=0（不走對話端點）；非 2xx 丟 LlmAPIError、連不上丟 LlmConnectionError；
     沒有載入與重載 API：ensure_loaded 不打任何東西、heal 回 False、unwrap 原樣回。
  3. `chat_style_for`：Ollama 用自己的寫法；vLLM、不認得的都用模板變數（同一個物件，不各寫一份）；Lemonade 是模板變數
     再加思考預算（繼承，不複製）。寫法本身（各家欄位）在 test_llm_think_override 守。
     思考的鍵：Ollama 的 OpenAI 相容端點是 `reasoning`，Lemonade（llama.cpp）是 `reasoning_content`；讀回應、放回工具輪都照它。
  4. `snapshot_probes`：每家打自己的唯讀端點，不認得的後端不打。

不打網路：把 httpx 的 post 換成假的。
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

import httpx

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.client.backend_admin import LlamaCppStyle, TemplateStyle, admin_for, chat_style_for, snapshot_probes  # noqa: E402
from llm.client.http_client import LlmAPIError, LlmConnectionError  # noqa: E402
from llm.client.lemonade_admin import LemonadeAdmin  # noqa: E402
from llm.client.ollama_admin import OllamaAdmin, OllamaChatStyle  # noqa: E402


class AdminForTests(unittest.TestCase):
    def test_each_backend_gets_its_own_admin_or_none(self):
        self.assertIsInstance(admin_for("lemonade", "http://b"), LemonadeAdmin)
        self.assertIsInstance(admin_for("ollama", "http://b"), OllamaAdmin)
        self.assertIsNone(admin_for("vllm", "http://b"))
        self.assertIsNone(admin_for(None, "http://b"))


class OllamaAdminTests(unittest.TestCase):
    def _admin(self, post):
        admin = OllamaAdmin("http://ollama.test/")
        admin._http = SimpleNamespace(post=post)
        return admin

    def test_unload_sends_keep_alive_zero_to_generate(self):
        post = mock.Mock(return_value=SimpleNamespace(is_success=True, status_code=200, text=""))
        self._admin(post).unload(model="m1")
        url, kwargs = post.call_args.args[0], post.call_args.kwargs
        self.assertEqual(url, "http://ollama.test/api/generate")
        self.assertEqual(kwargs["json"], {"model": "m1", "keep_alive": 0})

    def test_unload_failures_use_the_shared_exceptions(self):
        bad = mock.Mock(return_value=SimpleNamespace(is_success=False, status_code=500, text="boom"))
        with self.assertRaises(LlmAPIError):
            self._admin(bad).unload(model="m1")
        with self.assertRaises(LlmConnectionError):
            self._admin(mock.Mock(side_effect=httpx.ConnectError("refused"))).unload(model="m1")

    def test_no_load_or_reload_api(self):
        post = mock.Mock()
        admin = self._admin(post)
        admin.ensure_loaded(model="m1", options={"ctx_size": 8192})
        self.assertFalse(admin.heal("m1", reason="r"))
        self.assertEqual(admin.unwrap({"data": [1]}), {"data": [1]})
        post.assert_not_called()


class ChatStyleForTests(unittest.TestCase):
    def test_ollama_has_its_own_style(self):
        self.assertIsInstance(chat_style_for("ollama"), OllamaChatStyle)

    def test_template_backends_share_one_style(self):
        styles = [chat_style_for(name) for name in ("vllm", None, "something-new")]
        self.assertTrue(all(type(style) is TemplateStyle for style in styles))
        self.assertTrue(all(style is styles[0] for style in styles), "寫法一字不差就共用，不各建一份")

    def test_lemonade_adds_the_budget_on_top_of_the_template_style(self):
        # 只有 llama.cpp 的 server 收思考預算；模板變數那一半照舊共用
        style = chat_style_for("lemonade")
        self.assertIsInstance(style, LlamaCppStyle)
        self.assertIsInstance(style, TemplateStyle)

    def test_each_style_names_where_the_thought_goes(self):
        # 鍵錯了，讀回應拿不到思考、放回去後端也不交給模板，兩邊都不報錯
        self.assertEqual("reasoning", chat_style_for("ollama").reasoning_key)
        self.assertEqual("reasoning_content", chat_style_for("lemonade").reasoning_key)


class SnapshotProbesTests(unittest.TestCase):
    def test_each_backend_gets_its_own_endpoints(self):
        self.assertIn("/api/v1/health", [path for _, path in snapshot_probes("lemonade")])
        self.assertIn("/api/ps", [path for _, path in snapshot_probes("ollama")])
        self.assertIn("/v1/models", [path for _, path in snapshot_probes("vllm")])

    def test_unknown_backend_gets_nothing(self):
        self.assertEqual(snapshot_probes(None), ())
        self.assertEqual(snapshot_probes("something-new"), ())


if __name__ == "__main__":
    unittest.main()
