"""LLM runtime 設定的載入（sys_settings.llm_settings.load_llm_runtime_config）。

守的底線：
  - 檔案沒變就不重讀重驗：十幾個地方每次用到都呼叫它，拿到的是同一份解析結果
  - 改檔即生效：改了模型名稱，下一次呼叫就是新的
  - 改壞了沿用上次的好內容，不讓 bot 失去模型名稱
  - 缺檔、或一開始就是壞的（從沒成功讀過）：拋錯，這些設定沒有合理的預設值
  - Claude 的清單：「是不是 Claude」完全比對清單裡的名字（名稱帶 claude 的本地模型不算、大小寫不同不算），設定讀不到
    當成不是；Claude 的模型填進本地模型的任何欄位（主模型、插話、讀字…、載入選項、換入清單）整份不採用
  - 角色（`model_roles`）：每顆模型擔任哪些工作；人格萃取空著算主模型的、插話空著不算角色、`user.` 前綴不分兩顆
  - 載入參數（`load_options_for`）：`ocr_load_options` 有的照那份、其次 `model_load_options`，名稱照比對鍵、回複本；
    `ocr_load_options` 有它的照讀字模型的載法（`loads_as_ocr`）
  - 預覽一次改法（`preview_llm_runtime_config`）：回驗證器那一句、過了回 None，不寫檔
  - 正式的設定檔：乾爹功能用的 Sonnet 5.5、Opus 5.5 與它們擋下時換手的 Sonnet 5、Opus 5 都在清單裡、有價格
  - 本地模型的名稱比對（`model_key`）：前後空白與 `user.` 前綴不算差別（設定檔寫帶 `user.` 的、後端回不帶的）；
    後端狀態的查詢（`find_loaded`、`is_loaded`）照它比
  - JSON 原地改（`edit_json_text`）：只動改到的那幾行；巢狀同名鍵（`claude.documents.model`）不受影響；行內陣列照行內、
    多行照多行；插在指定的兄弟後面、縮排與逗號對；刪鍵；說明用的 `"_…"` 鍵與中文保留；意思對不上就丟錯、不回結果
  - 寫設定檔（`update_llm_runtime_config`）：寫成、熱讀拿到新的；現在讀不懂、改完驗證不過、`expect` 對不上都確定沒寫、原檔不動；
    換名之後被改回只標 `overwritten`、不算沒寫；測試行程寫正式路徑直接丟錯；測試行程的備份目錄不在正式的 /logs
  - 換下來的模型（`replaced_model`）：主模型那幾欄換下來的轉給新主模型（照著鏈找到最後一顆、繞圈不卡住、不設期限），
    讀字清空、審核換掉記墓碑（不送）；又變回角色或進了換入清單就刪紀錄；兩個路徑各記各的
  - 常駐清單（`resident_models`）：跟換入清單重疊（`user.` 前綴不同也算）整份不採用；同一顆兩份載入參數不採用；
    Claude 的模型進常駐不採用；`resident_models()` 照目前後端、去重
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

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from sys_settings import llm_settings  # noqa: E402
from sys_settings.llm_settings import (  # noqa: E402
    LLM_RUNTIME_CONFIG_PATH, ClaudeBudget, ClaudeSettings, LLMRuntimeConfig, is_claude_model, load_llm_runtime_config,
    model_key,
)
from unittest import mock  # noqa: E402

from utils import hot_files, safe_write  # noqa: E402
from utils.safe_write import JsonDelete, JsonSet, edit_json_text  # noqa: E402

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


#: 照正式設定檔的排版特徵寫的起點：兩格縮排、行內陣列、巢狀同名鍵、說明用的 "_…" 鍵、中文
FIXTURE = """{
  "_說明": "群主手寫的說明，中文不轉義",
  "backend": "lemonade",
  "model": "main-model",
  "ambient_model": "main-model",
  "personality_model": "main-model",
  "embed_model": "embed-model",
  "ocr_model": "ocr",
  "think": true,
  "reasoning_effort": null,
  "reasoning_efforts": {
    "main-model": ["xhigh", "high", "low"]
  },
  "backends": {
    "lemonade": {
      "model_load_options": {
        "main-model": {"ctx_size": 65536, "llamacpp_args": "--n-cpu-moe 3 \\"quoted\\""}
      },
      "swap_in_models": [
        "user.small"
      ],
      "ocr_load_options": {
        "ocr": {"ctx_size": 8192, "llamacpp_device": "vulkan1", "merge_args": false}
      }
    }
  },
  "claude": {
    "models": {"claude-x-1": {"input": 1.0, "output": 2.0, "cache_read": 0.1, "cache_write_5m": 1.2, "cache_write_1h": 2.0}},
    "documents": {"model": "claude-x-1", "slots": 2}
  }
}
"""
RESIDENT = ("backends", "lemonade", "resident_models")


def changed_lines(before: str, after: str) -> list[str]:
    import difflib
    return [line for line in difflib.ndiff(before.splitlines(), after.splitlines()) if line[:1] in "+-"]


class EditJsonTextTests(unittest.TestCase):
    def test_top_level_string_changes_only_its_line(self):
        after = edit_json_text(FIXTURE, [JsonSet(("model",), "new-model")])
        self.assertEqual(changed_lines(FIXTURE, after), ['-   "model": "main-model",', '+   "model": "new-model",'])

    def test_nested_key_with_the_same_name_is_left_alone(self):
        after = edit_json_text(FIXTURE, [JsonSet(("model",), "x")])
        self.assertEqual(json.loads(after)["claude"]["documents"]["model"], "claude-x-1")
        after = edit_json_text(FIXTURE, [JsonSet(("claude", "documents", "model"), "claude-y")])
        self.assertEqual(json.loads(after)["model"], "main-model")

    def test_inline_arrays_stay_inline_and_multiline_stay_multiline(self):
        after = edit_json_text(FIXTURE, [JsonSet(("reasoning_efforts", "main-model"), ["low"]),
                                         JsonSet(("backends", "lemonade", "swap_in_models"), ["user.small", "user.b"])])
        self.assertIn('    "main-model": ["low"]\n', after)
        self.assertIn('      "swap_in_models": [\n        "user.small",\n        "user.b"\n      ],\n', after)

    def test_insert_after_a_sibling_with_its_indent_and_commas(self):
        after = edit_json_text(FIXTURE, [JsonSet(RESIDENT, ["ocr", "main-model"], after="swap_in_models")])
        self.assertIn('      "swap_in_models": [\n        "user.small"\n      ],\n'
                      '      "resident_models": [\n        "ocr",\n        "main-model"\n      ],\n'
                      '      "ocr_load_options"', after)
        self.assertEqual(list(json.loads(after)["backends"]["lemonade"]),
                         ["model_load_options", "swap_in_models", "resident_models", "ocr_load_options"])
        emptied = edit_json_text(after, [JsonSet(RESIDENT, [])])
        self.assertIn('      "resident_models": [],\n', emptied, "清單空了留著空陣列")
        refilled = edit_json_text(emptied, [JsonSet(RESIDENT, ["ocr"])])
        self.assertIn('      "resident_models": [\n        "ocr"\n      ],\n', refilled, "空陣列再加回去照多行")

    def test_insert_at_the_end_when_the_sibling_is_missing(self):
        after = edit_json_text(FIXTURE, [JsonSet(("rerank_model",), "rr", after="nope")])
        self.assertEqual(list(json.loads(after))[-1], "rerank_model")
        self.assertIn('  },\n  "rerank_model": "rr"\n}', after)

    def test_delete_a_member(self):
        after = edit_json_text(FIXTURE, [JsonDelete(("ocr_model",)), JsonDelete(("claude", "documents", "slots"))])
        data = json.loads(after)
        self.assertNotIn("ocr_model", data)
        self.assertEqual(data["claude"]["documents"], {"model": "claude-x-1"})
        self.assertEqual(changed_lines(FIXTURE, after), ['-   "ocr_model": "ocr",',
                                                         '-     "documents": {"model": "claude-x-1", "slots": 2}',
                                                         '+     "documents": {"model": "claude-x-1"}'])

    def test_notes_chinese_escapes_numbers_and_null_survive(self):
        after = edit_json_text(FIXTURE, [JsonSet(("ocr_model",), None), JsonSet(("think",), False)])
        self.assertIn('"_說明": "群主手寫的說明，中文不轉義"', after)
        self.assertIn('"llamacpp_args": "--n-cpu-moe 3 \\"quoted\\""', after)
        self.assertIn('"ocr_model": null,', after)
        self.assertIn('"cache_read": 0.1', after)
        self.assertEqual(len(changed_lines(FIXTURE, after)), 4)

    def test_a_result_that_means_something_else_is_refused(self):
        with mock.patch.object(safe_write, "_apply_one", lambda text, change: text.replace("main-model", "x")):
            with self.assertRaises(ValueError):
                edit_json_text(FIXTURE, [JsonSet(("model",), "x")])


class UpdateRuntimeConfigTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "llm_runtime_config.json"
        self.backup = Path(self.dir.name) / "backup"
        self.path.write_text(FIXTURE, encoding="utf-8")
        hot_files.forget(self.path)
        self.addCleanup(hot_files.forget, self.path)

    def update(self, changes, **kwargs):
        return llm_settings.update_llm_runtime_config(changes, path=self.path, backup_dir=self.backup, **kwargs)

    def test_writes_and_the_hot_read_sees_it(self):
        self.assertEqual(load_llm_runtime_config(self.path).model, "main-model")
        result = self.update([JsonSet(("model",), "new-model")])
        self.assertTrue(result.written)
        self.assertEqual((result.before.model, result.after.model), ("main-model", "new-model"))
        self.assertEqual(load_llm_runtime_config(self.path).model, "new-model")
        self.assertTrue(any(self.backup.glob("llm_runtime_config_*.json")))

    def test_unreadable_invalid_or_conflicting_is_not_written(self):
        cases = [
            ("讀不懂", lambda: self.path.write_text(FIXTURE.replace('"think": true', '"think": tru'), encoding="utf-8"),
             [JsonSet(("model",), "x")], None, llm_settings.RuntimeConfigUnreadable),
            ("驗證不過", None, [JsonSet(("model",), "claude-x-1")], None, llm_settings.RuntimeConfigInvalid),
            ("對不上", None, [JsonSet(("model",), "x")], lambda cfg: "主模型已經不是 A 了" if cfg.model != "A" else None,
             llm_settings.RuntimeConfigConflict),
        ]
        for label, prepare, changes, expect, error in cases:
            with self.subTest(label):
                self.path.write_text(FIXTURE, encoding="utf-8")
                if prepare:
                    prepare()
                before = self.path.read_text(encoding="utf-8")
                with self.assertRaises(error) as caught:
                    self.update(changes, expect=expect)
                self.assertIsInstance(caught.exception, llm_settings.RuntimeConfigNotWritten)
                self.assertEqual(self.path.read_text(encoding="utf-8"), before, "原檔不動")
        with self.assertRaises(llm_settings.RuntimeConfigInvalid) as caught:
            self.update([JsonSet(("model",), "claude-x-1")])
        self.assertIn("Claude 的模型不可填進本地模型的欄位", str(caught.exception), "訊息是驗證器那句")

    def test_an_edit_right_after_the_rename_is_flagged_not_raised(self):
        real = safe_write.replace_text

        def replace_then_reverted(path, text, **kwargs):
            real(path, text, **kwargs)
            Path(path).write_text(FIXTURE, encoding="utf-8")
        with mock.patch.object(safe_write, "replace_text", replace_then_reverted):
            result = self.update([JsonSet(("model",), "new-model")])
        self.assertTrue(result.written)
        self.assertTrue(result.overwritten)

    def test_the_test_process_cannot_write_the_real_file(self):
        written = []
        with mock.patch.object(safe_write, "replace_text", lambda *a, **k: written.append(a)):
            with self.assertRaises(RuntimeError):
                llm_settings.update_llm_runtime_config([JsonSet(("model",), "x")], path=LLM_RUNTIME_CONFIG_PATH,
                                                       backup_dir=self.backup)
        self.assertEqual(written, [])
        self.assertTrue(llm_settings._BLOCK_REAL_WRITES)

    def test_backups_in_the_test_process_stay_out_of_the_real_logs(self):
        from sys_settings.paths import LOGS_DIR
        backup = Path(llm_settings.config_backup_dir()).resolve()
        self.assertNotEqual(backup, (LOGS_DIR / "llm_runtime_config_backup").resolve())
        self.assertFalse(str(backup).startswith(str(LOGS_DIR.resolve()) + os.sep))


class ReplacedModelTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "llm_runtime_config.json"
        llm_settings._reset_replacements()
        self.addCleanup(llm_settings._reset_replacements)
        self.now = 1000.0
        patcher = mock.patch.object(llm_settings, "_replace_clock", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stamp = time.time()
        self.write(FIXTURE)

    def write(self, text, path=None):
        path = path or self.path
        path.write_text(text, encoding="utf-8")
        self.stamp += 2
        os.utime(path, (self.stamp, self.stamp))
        hot_files.forget(path)
        self.addCleanup(hot_files.forget, path)
        load_llm_runtime_config(path)

    def edit(self, changes, path=None):
        path = path or self.path
        self.write(edit_json_text(path.read_text(encoding="utf-8"), changes), path)

    def main_to(self, name):
        self.edit([JsonSet((field,), name) for field in ("model", "ambient_model", "personality_model")])

    def test_main_model_changes_forward_to_the_new_main(self):
        self.main_to("B")
        got = llm_settings.replaced_model("main-model", path=self.path)
        self.assertEqual((got.successor, got.roles), ("B", ("model", "ambient_model", "personality_model")))
        self.assertIsNone(llm_settings.replaced_model("B", path=self.path))

    def test_following_the_chain_and_no_expiry(self):
        self.main_to("B")
        self.main_to("C")
        self.now += 3 * 3600
        self.assertEqual(llm_settings.replaced_model("main-model", path=self.path).successor, "C")
        self.assertEqual(llm_settings.replaced_model("B", path=self.path).successor, "C")

    def test_cleared_ocr_and_replaced_moderation_are_tombstones(self):
        self.edit([JsonSet(("ocr_model",), None), JsonSet(("moderation_model",), "user.small"),
                   JsonDelete(("backends", "lemonade", "ocr_load_options"))])
        self.edit([JsonSet(("moderation_model",), "user.other"),
                   JsonSet(("backends", "lemonade", "swap_in_models"), ["user.other"])])
        ocr = llm_settings.replaced_model("ocr", path=self.path)
        self.assertIsNotNone(ocr)
        self.assertIsNone(ocr.successor, "讀字模型換下來不送")
        small = llm_settings.replaced_model("user.small", path=self.path)
        self.assertIsNone(small.successor)
        self.assertEqual(small.roles, ("moderation_model",))

    def test_a_model_that_comes_back_or_is_still_kept_is_forgotten(self):
        self.main_to("B")
        self.main_to("main-model")
        self.assertIsNone(llm_settings.replaced_model("main-model", path=self.path))
        self.assertEqual(llm_settings.replaced_model("B", path=self.path).successor, "main-model")
        self.edit([JsonSet(("moderation_model",), "user.small")])
        self.edit([JsonSet(("moderation_model",), None)])
        self.assertIsNone(llm_settings.replaced_model("small", path=self.path), "還在換入清單上：不算換下來")

    def test_a_loop_does_not_hang(self):
        table = {"a": llm_settings.Replaced("a", "b", ("model",), 0), "b": llm_settings.Replaced("b", "a", ("model",), 0)}
        with mock.patch.dict(llm_settings._REPLACED, {llm_settings._path_key(self.path): table}):
            self.assertIsNone(llm_settings.replaced_model("a", path=self.path).successor)

    def test_each_path_keeps_its_own_record(self):
        other = Path(self.dir.name) / "other.json"
        self.write(FIXTURE, other)
        self.main_to("B")
        self.assertIsNotNone(llm_settings.replaced_model("main-model", path=self.path))
        self.assertIsNone(llm_settings.replaced_model("main-model", path=other))


class ResidentModelsConfigTests(unittest.TestCase):
    def lemonade(self, **profile):
        return LLMRuntimeConfig.model_validate({**GOOD, "backends": {"lemonade": profile}})

    def test_resident_and_swap_in_cannot_overlap_even_with_a_different_prefix(self):
        with self.assertRaises(ValueError):
            self.lemonade(swap_in_models=["user.small"], resident_models=["small"])
        cfg = self.lemonade(swap_in_models=["user.small"], resident_models=["ocr", " ocr", "other"])
        self.assertEqual(["ocr", "other"], cfg.resident_models(), "去重、照原順序")

    def test_one_model_cannot_have_both_sets_of_load_options(self):
        ocr = {"llamacpp_device": "vulkan1", "merge_args": False}
        with self.assertRaises(ValueError):
            LLMRuntimeConfig.model_validate({**GOOD, "ocr_model": "ocr", "backends": {"lemonade": {
                "model_load_options": {"user.ocr": {"ctx_size": 1}}, "ocr_load_options": {"ocr": ocr}}}})

    def test_a_claude_model_cannot_be_resident(self):
        with self.assertRaises(ValueError):
            LLMRuntimeConfig.model_validate({**GOOD, "claude": {"models": {"claude-x-1": PRICE}},
                                             "backends": {"lemonade": {"resident_models": ["claude-x-1"]}}})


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


class LoadOptionsTests(unittest.TestCase):
    def test_ocr_options_first_then_normal_ones_by_model_key(self):
        cfg = LLMRuntimeConfig.model_validate({**GOOD, "ocr_model": "ocr", "backends": {"lemonade": {
            "model_load_options": {"main-model": {"ctx_size": 65536}, "user.small": {"ctx_size": 4096}},
            "ocr_load_options": {"ocr": {"ctx_size": 8192, "llamacpp_device": "vulkan1", "merge_args": False}}}}})
        self.assertEqual("vulkan1", cfg.load_options_for("ocr")["llamacpp_device"])
        self.assertEqual({"ctx_size": 4096}, cfg.load_options_for("small"), "名稱照比對鍵，不帶 user. 也找得到")
        self.assertEqual({"ctx_size": 65536}, cfg.load_options_for(" main-model "))
        self.assertIsNone(cfg.load_options_for("gemma"), "都沒有：照後端存著的")
        self.assertIsNone(cfg.load_options_for(None))
        cfg.load_options_for("ocr")["ctx_size"] = 1
        self.assertEqual(8192, cfg.load_options_for("ocr")["ctx_size"], "回的是複本")
        self.assertTrue(cfg.loads_as_ocr("ocr"), "照讀字模型的載法：驗的時候讀小白圖")
        self.assertFalse(cfg.loads_as_ocr("main-model"))
        self.assertFalse(cfg.loads_as_ocr(None))


class PreviewTests(unittest.TestCase):
    def test_a_change_is_checked_by_the_validator_without_writing(self):
        """主控台的確認畫面把驗證器那句話照樣顯示出來，不另寫一份規則；不寫檔。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            data = {**GOOD, "moderation_model": "user.small",
                    "backends": {"lemonade": {"swap_in_models": ["user.small"]}}}
            path.write_text(json.dumps(data), encoding="utf-8")
            before = path.read_text(encoding="utf-8")
            self.assertIsNone(llm_settings.preview_llm_runtime_config([JsonSet(("model",), "other")], path=path))
            said = llm_settings.preview_llm_runtime_config([JsonSet(("model",), "user.small")], path=path)
            self.assertIn("swap_in_models 不可放主模型", said)
            self.assertEqual(before, path.read_text(encoding="utf-8"))
            self.assertIsNotNone(llm_settings.preview_llm_runtime_config([], path=Path(tmp) / "missing.json"))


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
