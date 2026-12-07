"""LLM runtime 設定的載入（sys_settings.llm_settings.load_llm_runtime_config）。

守的底線：
  - 檔案沒變就不重讀重驗：十幾個地方每次用到都呼叫它，拿到的是同一份解析結果
  - 改檔即生效：改了模型名稱，下一次呼叫就是新的
  - 改壞了沿用上次的好內容，不讓 bot 失去模型名稱
  - 缺檔、或一開始就是壞的（從沒成功讀過）：拋錯，這些設定沒有合理的預設值
  - Claude 的清單：「是不是 Claude」完全比對清單裡的名字（名稱帶 claude 的本地模型不算、大小寫不同不算），設定讀不到
    當成不是；Claude 的模型填進本地模型的任何欄位（主模型、插話、讀字…、載入選項、換入清單）整份不採用
  - 角色（`model_roles`）：每顆模型擔任哪些工作；人格萃取空著算主模型的、插話空著不算角色、`user.` 前綴不分兩顆
  - 正式的設定檔：乾爹功能用的 Sonnet 5.5、Opus 5.5 與它們擋下時換手的 Sonnet 5、Opus 5 都在清單裡、有價格
  - 本地模型的名稱比對（`model_key`）：前後空白與 `user.` 前綴不算差別（設定檔寫帶 `user.` 的、後端回不帶的）；
    後端狀態的查詢（`find_loaded`、`is_loaded`）照它比
  - 額度分配（`claude.budget`）：沒寫照預設；負的、無限大、每人上限或兩份起點比總額大、門檻不在 0～1 或沒排好整份不採用；
    不認得的欄位不採用、記警告，其他欄位照常生效；`claude` 段多了舊版不認得的欄位照樣讀得進來；環境變數只放兩把金鑰
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from sys_settings import llm_settings  # noqa: E402
from sys_settings.llm_settings import (  # noqa: E402
    LLM_RUNTIME_CONFIG_PATH, ClaudeBudget, ClaudeSettings, LLMRuntimeConfig, is_claude_model, load_llm_runtime_config,
    model_key,
)
from utils import hot_files  # noqa: E402

GOOD = {"backend": "lemonade", "model": "main-model", "embed_model": "embed-model"}


class RuntimeConfigLoaderTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "llm_runtime_config.json"
        self.write(GOOD)

    def write(self, data, raw: str | None = None):
        self.path.write_text(raw if raw is not None else json.dumps(data), encoding="utf-8")
        # 修改時間往後撥，確保和上一版不同（檔案系統的時間解析度可能不夠）
        stamp = time.time() + 2
        os.utime(self.path, (stamp, stamp))
        hot_files.forget(self.path)

    def test_unchanged_file_is_parsed_once(self):
        first = load_llm_runtime_config(self.path)
        second = load_llm_runtime_config(str(self.path))
        self.assertEqual("main-model", first.model)
        self.assertIs(first, second, "檔案沒變就回同一份，不重讀重驗")

    def test_edit_takes_effect_on_next_call(self):
        load_llm_runtime_config(self.path)
        self.path.write_text(json.dumps({**GOOD, "model": "other-model"}), encoding="utf-8")
        stamp = time.time() + 4
        os.utime(self.path, (stamp, stamp))
        self.assertEqual("other-model", load_llm_runtime_config(self.path).model)

    def test_broken_edit_keeps_the_last_good_config(self):
        load_llm_runtime_config(self.path)
        self.path.write_text("{not json", encoding="utf-8")
        stamp = time.time() + 4
        os.utime(self.path, (stamp, stamp))
        with self.assertLogs(hot_files.logger, "WARNING"):
            self.assertEqual("main-model", load_llm_runtime_config(self.path).model)

    def test_missing_or_never_valid_file_raises(self):
        with self.assertLogs(hot_files.logger, "WARNING"), self.assertRaises(RuntimeError):
            load_llm_runtime_config(Path(self.dir.name) / "nope.json")
        self.write(None, raw="{not json")
        with self.assertLogs(hot_files.logger, "WARNING"), self.assertRaises(RuntimeError):
            load_llm_runtime_config(self.path)


PRICE = {"input": 2.0, "output": 10.0, "cache_read": 0.1, "cache_write_5m": 2.5, "cache_write_1h": 4.0}


class ModelKeyTests(unittest.TestCase):
    def test_prefix_and_spaces_do_not_make_two_names_different(self):
        self.assertEqual(model_key(" user.Small-7B "), "Small-7B")
        self.assertEqual(model_key("Small-7B"), model_key("user.Small-7B"))
        self.assertEqual(model_key(None), "")
        self.assertNotEqual(model_key("Small-7B"), model_key("small-7b"), "大小寫不同就是不同的模型")

    def test_backend_lookups_match_through_it(self):
        from services.llm_service import find_loaded
        snapshot = {"Small-7B": {"pid": 1}}
        self.assertEqual(find_loaded(snapshot, " user.Small-7B")["pid"], 1)
        self.assertIsNone(find_loaded(snapshot, "Other"))


class ModelRolesTests(unittest.TestCase):
    def test_each_model_lists_the_jobs_it_does(self):
        cfg = LLMRuntimeConfig.model_validate({**GOOD, "ambient_model": "main-model", "ocr_model": "ocr",
                                               "rerank_model": "rr", "moderation_model": "user.small"})
        roles = cfg.model_roles()
        self.assertEqual(roles["main-model"], ("model", "ambient_model", "personality_model"))
        self.assertEqual(roles["ocr"], ("ocr_model",))
        self.assertEqual(roles["embed-model"], ("embed_model",))
        self.assertEqual(roles["small"], ("moderation_model",), "名稱照比對鍵，不帶 user.")

    def test_empty_personality_follows_main_and_empty_ambient_is_off(self):
        roles = LLMRuntimeConfig.model_validate(GOOD).model_roles()
        self.assertEqual(roles["main-model"], ("model", "personality_model"))
        roles = LLMRuntimeConfig.model_validate({**GOOD, "personality_model": "other"}).model_roles()
        self.assertEqual(roles["main-model"], ("model",))
        self.assertEqual(roles["other"], ("personality_model",))


class ClaudeListTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "llm_runtime_config.json"
        self.path.write_text(json.dumps({**GOOD, "claude": {"models": {"claude-x-1": PRICE}}}), encoding="utf-8")
        hot_files.forget(self.path)
        self.addCleanup(hot_files.forget, self.path)

    def test_only_an_exact_name_on_the_list_is_claude(self):
        self.assertTrue(is_claude_model("claude-x-1", path=self.path))
        self.assertTrue(is_claude_model(" claude-x-1 ", path=self.path))
        for name in ("Claude-x-1", "claude-x", "qwen-claude-x-1-distill", "main-model", "", None):
            self.assertFalse(is_claude_model(name, path=self.path), name)

    def test_an_unreadable_config_means_not_claude(self):
        self.assertFalse(is_claude_model("claude-x-1", path=Path(self.dir.name) / "沒有這個檔.json"))

    def test_a_claude_model_in_any_local_field_rejects_the_whole_config(self):
        claude = {"models": {"claude-x-1": PRICE}}
        for field in ("model", "embed_model", "rerank_model", "moderation_model", "ocr_model", "personality_model",
                      "ambient_model"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                LLMRuntimeConfig.model_validate({**GOOD, field: "claude-x-1", "claude": claude})
        with self.assertRaises(ValueError):
            LLMRuntimeConfig.model_validate({**GOOD, "claude": claude,
                                             "backends": {"lemonade": {"model_load_options": {"claude-x-1": {}}}}})
        with self.assertRaises(ValueError):
            LLMRuntimeConfig.model_validate({**GOOD, "claude": claude,
                                             "backends": {"lemonade": {"swap_in_models": ["claude-x-1"]}}})

    def test_the_real_config_prices_the_sponsor_models_and_their_fallbacks(self):
        models = load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.models
        for name in ("claude-sonnet-5-5", "claude-opus-5-5", "claude-sonnet-5", "claude-opus-5"):
            with self.subTest(model=name):
                price = models[name]
                self.assertGreater(price.input, 0)
                self.assertGreater(price.output, price.input)
                self.assertLess(price.cache_read, price.input)
                self.assertGreater(price.cache_write_1h, price.cache_write_5m)


class ClaudeBudgetTests(unittest.TestCase):
    def test_defaults_when_not_written(self):
        budget = LLMRuntimeConfig.model_validate(GOOD).claude.budget
        self.assertEqual((200.0, 50.0, 150.0, 10.0, 20.0, 2.0, 7, 7, 10, 40, (0.8, 1.0)),
                         (budget.total_usd, budget.nightly_share_usd, budget.sponsor_share_usd, budget.person_usd,
                          budget.reserve_floor_usd, budget.reserve_factor, budget.reserve_window_days,
                          budget.relax_last_days, budget.web_day_limit, budget.web_night_limit, budget.notice_ratios))

    def test_numbers_that_make_no_sense_reject_the_whole_config(self):
        for wrong in ({"total_usd": -1}, {"person_usd": -0.5}, {"reserve_factor": -1}, {"reserve_window_days": 0},
                      {"web_day_limit": -1}, {"total_usd": 5, "person_usd": 10}, {"total_usd": 100},
                      {"nightly_share_usd": 201}, {"total_usd": float("inf")}, {"notice_ratios": [0.8, 1.2]},
                      {"notice_ratios": [1.0, 0.8]}, {"notice_ratios": [0, 1.0]}, {"notice_ratios": [0.8, 0.8]}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                LLMRuntimeConfig.model_validate({**GOOD, "claude": {"budget": wrong}})

    def test_the_environment_only_holds_the_keys(self):
        self.assertEqual({"sponsor_api_key", "nightly_api_key"}, set(ClaudeSettings.model_fields),
                         "額度的數字只在熱讀的設定檔：改了不必重啟，也不會有兩份")

    def test_an_unknown_field_is_ignored_with_a_warning(self):
        with self.assertLogs(llm_settings.logger, "WARNING") as logs:
            budget = ClaudeBudget.model_validate({"total_usd": 150, "person_us": 99})
        self.assertEqual((150.0, 10.0), (budget.total_usd, budget.person_usd), "拼錯的不採用，其他照常")
        self.assertIn("person_us", logs.output[0])
        config = LLMRuntimeConfig.model_validate({**GOOD, "claude": {"models": {}, "later_section": {"x": 1}}})
        self.assertEqual(200.0, config.claude.budget.total_usd, "舊版不認得的段落照樣讀得進來")


if __name__ == "__main__":
    unittest.main()
