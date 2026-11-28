"""功能開關（sys_settings/switches.py 與 settings/switches.json）。

守的底線：
- 值從 switches.json 讀，改了下一次用到就生效、不用重啟
- 沒有檔案、讀不到時全部用預設（預設是關掉也安全的那邊）
- 某一項的值寫錯：那一項用預設並記 warning，其他項照用；不認得的名稱記 warning；`_` 開頭的說明不算開關
- 檔案不見或整份 JSON 寫壞：全部用預設、只記一次 warning，不會讓 bot 起不來（啟動測試刻意不驗線上手改的那份檔）
- 夜間資料庫的本地補寫預設關、寫錯退回關；版控裡那份開關檔每個開關都有「可以填」的說明、值是合法的

執行：
    cd src && python -m unittest test.test_switches -v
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
        # 寫錯的值不能送到後端：模板遇到不認得的強度會直接丟例外，所有插話一起失敗
        self.write({"ambient_reasoning_effort": "medium"})
        self.assertEqual(switches.current().ambient_reasoning_effort, "medium")
        with self.assertLogs("sys_settings.switches", "WARNING"):
            self.write({"ambient_reasoning_effort": "max"})
            self.assertEqual(switches.current().ambient_reasoning_effort, "default")

    def test_defaults_are_safe(self):
        self.assertEqual(switches.Switches().telegram_filter_mode, "off")
        self.assertEqual(switches.Switches().ambient_search_mode, "off")
        self.assertEqual(switches.Switches().knowledge_local_draft_mode, "off")

    def test_local_drafts_switch_on_and_a_bad_value_falls_back_to_off(self):
        self.write({"knowledge_local_draft_mode": "on"})
        self.assertEqual(switches.current().knowledge_local_draft_mode, "on")
        with self.assertLogs("sys_settings.switches", "WARNING"):
            self.write({"knowledge_local_draft_mode": "dry_run"})
            self.assertEqual(switches.current().knowledge_local_draft_mode, "off")

    def test_the_shipped_file_explains_every_switch_and_holds_valid_values(self):
        shipped = json.loads((Path(SRC_DIR) / "settings" / "switches.json").read_text(encoding="utf-8"))
        for name in switches.Switches.model_fields:
            if name in shipped:
                self.assertIn(f"_{name} 可以填", shipped, f"{name} 上面要有可以填的說明")
        self.write(shipped)
        with mock.patch.object(switches.logger, "warning") as warned:
            switches.current()
        warned.assert_not_called()


if __name__ == "__main__":
    unittest.main()
