"""功能開關（`sys_settings/switches.py` 與 `settings/switches.json`）。

守的底線：
  - 值從 switches.json 讀，改了下一次用到就生效、不用重啟
  - 預設是關掉也安全的那邊；夜間資料庫的本地補寫預設關、寫錯退回關
  - 檔案不見或整份 JSON 寫壞：全部用預設、只記一次 warning，bot 照常起來（啟動 gate 不驗手改的那份檔）
  - 某一項的值寫錯只那一項退回預設並記 warning，其他項照用
  - 插話的思考強度只在 `ambient_reasoning_effort()` 換算：default＝不指定（插話與換主模型的驗證共用）
  - 插話的思考預算只收 off 或正整數（true、0、字串都退回 off）；插話暫停的開關預設 on

同檔另有不認得的名稱、`_` 開頭的說明鍵一組。switches.json 是暫存檔。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from utils import hot_files
from sys_settings import switches


class SwitchesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / "switches.json"
        patcher = mock.patch.object(switches, "SWITCHES_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        st = self.path.stat()
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))   # 確保修改時間不同
        hot_files.forget(self.path)

    def test_missing_file_uses_defaults_and_warns_once(self):
        with mock.patch.object(switches, "_missing_warned", False):
            with self.assertLogs("sys_settings.switches", "WARNING") as logs:
                for _ in range(3):
                    self.assertEqual(switches.current().telegram_filter_mode, "off")
        self.assertEqual(len(logs.output), 1, "每則訊息都會讀，不能每次都記")

    def test_broken_json_uses_defaults_and_warns_once(self):
        self.path.write_text('{"telegram_filter_mode": "on",,}', encoding="utf-8")
        hot_files.forget(self.path)
        with self.assertLogs("sys_settings.switches", "WARNING") as logs:
            for _ in range(3):
                self.assertEqual(switches.current().telegram_filter_mode, "off")
        self.assertEqual(len(logs.output), 1)
        self.assertIn("不是合法的 JSON", logs.output[0], "要講清楚是寫壞了、全部用預設，不是說找不到")

    def test_edit_takes_effect_without_restart(self):
        self.write({"telegram_filter_mode": "dry_run"})
        self.assertEqual(switches.current().telegram_filter_mode, "dry_run")
        self.write({"telegram_filter_mode": "on"})
        self.assertEqual(switches.current().telegram_filter_mode, "on")

    def test_only_an_explicit_switch_changes_the_paid_search_provider(self):
        active = {"claude_web_fallback_mode": "on", "openai_mode": "on"}
        self.write({**active, "claude_mode": "on"})
        self.assertEqual("claude", switches.web_fallback_provider())
        self.write({**active, "claude_mode": "off"})
        self.assertEqual("openai", switches.web_fallback_provider())
        self.write({**active, "claude_mode": "oops"})
        with self.assertLogs("sys_settings.switches", "WARNING"):
            self.assertIsNone(switches.web_fallback_provider())
        self.write(active)
        self.assertIsNone(switches.web_fallback_provider())
        self.write({"claude_mode": "off", "openai_mode": "on", "claude_web_fallback_mode": "off"})
        self.assertIsNone(switches.web_fallback_provider())

    def test_bad_value_falls_back_to_default(self):
        with self.assertLogs("sys_settings.switches", "WARNING") as logs:
            self.write({"telegram_filter_mode": "onn"})
            self.assertEqual(switches.current().telegram_filter_mode, "off")
        self.assertTrue(any("telegram_filter_mode" in line for line in logs.output))

    def test_unknown_key_warns_and_comments_are_ignored(self):
        with self.assertLogs("sys_settings.switches", "WARNING") as logs:
            self.write({"_說明": "這是說明", "telegram_filter_mod": "on", "telegram_filter_mode": "dry_run"})
            self.assertEqual(switches.current().telegram_filter_mode, "dry_run")
        self.assertTrue(any("telegram_filter_mod'" in line for line in logs.output))
        self.assertFalse(any("_說明" in line for line in logs.output))

    def test_ambient_search_can_be_switched_on(self):
        # 不接受 on 時，手改成 on 只會記一行 warning 然後退回 off：以為開了，其實連記錄模式都停了
        self.write({"ambient_search_mode": "on"})
        self.assertEqual(switches.current().ambient_search_mode, "on")

    def test_a_bad_reasoning_effort_falls_back_to_default(self):
        # 寫錯的值不能送到後端：模板遇到不認得的強度會直接丟例外，所有插話一起失敗。
        # 四級都能填（哪顆模型收哪幾級由送出前的檢查管）；不在四級裡的退回 default
        for level in ("xhigh", "high", "medium", "low"):
            with self.subTest(level=level):
                self.write({"ambient_reasoning_effort": level})
                self.assertEqual(switches.current().ambient_reasoning_effort, level)
        for bad in ("max", "off", "HIGH"):
            with self.subTest(bad=bad), self.assertLogs("sys_settings.switches", "WARNING"):
                self.write({"ambient_reasoning_effort": bad})
                self.assertEqual(switches.current().ambient_reasoning_effort, "default")

    def test_chime_in_effort_turns_default_into_no_effort(self):
        self.assertIsNone(switches.ambient_reasoning_effort(switches.Switches()))
        self.assertEqual(switches.ambient_reasoning_effort(switches.Switches(ambient_reasoning_effort="low")), "low")
        self.write({"ambient_reasoning_effort": "medium"})
        self.assertEqual(switches.ambient_reasoning_effort(), "medium", "沒給就讀目前的開關")

    def test_the_thinking_budget_takes_off_or_a_positive_whole_number(self):
        self.assertIsNone(switches.ambient_reasoning_budget(switches.Switches()), "預設不帶")
        self.write({"ambient_reasoning_budget": 4000})
        self.assertEqual(4000, switches.ambient_reasoning_budget())
        # true 會被當成 1：思考一開始就被切掉；字串的數字多半是想填別的
        for bad in (True, 0, -5, "4000", "on", 2.5):
            with self.subTest(bad=bad), self.assertLogs("sys_settings.switches", "WARNING"):
                self.write({"ambient_reasoning_budget": bad})
                self.assertIsNone(switches.ambient_reasoning_budget())

    def test_pausing_interjections(self):
        self.assertFalse(switches.ambient_paused(switches.Switches()), "預設照常插話")
        self.write({"ambient_reply_mode": "off"})
        self.assertTrue(switches.ambient_paused(), "沒給就讀目前的開關")
        with self.assertLogs("sys_settings.switches", "WARNING"):
            self.write({"ambient_reply_mode": "dry_run"})
            self.assertFalse(switches.ambient_paused())

    def test_defaults_are_safe(self):
        self.assertEqual(switches.Switches().telegram_filter_mode, "off")
        self.assertEqual(switches.Switches().ambient_search_mode, "off")
        self.assertEqual(switches.Switches().knowledge_local_draft_mode, "off")
        self.assertEqual(switches.Switches().knowledge_local_compare_mode, "off")

    def test_comparison_can_run_without_enabling_draft_writes(self):
        self.write({"knowledge_local_compare_mode": "on"})
        self.assertEqual(switches.current().knowledge_local_compare_mode, "on")
        self.assertEqual(switches.current().knowledge_local_draft_mode, "off")
        with self.assertLogs("sys_settings.switches", "WARNING"):
            self.write({"knowledge_local_compare_mode": "invalid"})
            self.assertEqual(switches.current().knowledge_local_compare_mode, "off")

    def test_local_drafts_switch_on_and_a_bad_value_falls_back_to_off(self):
        self.write({"knowledge_local_draft_mode": "on"})
        self.assertEqual(switches.current().knowledge_local_draft_mode, "on")
        # 這個開關只有 off／on：別的開關收的 dry_run 在這裡算寫錯
        with self.assertLogs("sys_settings.switches", "WARNING"):
            self.write({"knowledge_local_draft_mode": "dry_run"})
            self.assertEqual(switches.current().knowledge_local_draft_mode, "off")


if __name__ == "__main__":
    unittest.main()
