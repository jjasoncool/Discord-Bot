"""全站時區設定裡問時段的函式（`sys_settings/time_settings.py` 的 `busy_hours`）。只算時間，不碰任何服務。

守的底線：
  - 時段：在夜間工作兩輪、每日維護裡回那個時段的名字（時間照設定寫），之外回 None；給了 `lead_seconds` 時
    那麼多秒內就到的也算（沒給只看現在）、剛結束的不算
  - 夜間工作的兩個時段照它的設定（`KnowledgeJobSettings`），每日維護問共用的 `in_maintenance`
  - 給的時間先換成本機時區再比

主機的 Hermes 升版腳本進 bot 容器照這個函式名、`lead_seconds` 與回的時段名稱判斷要不要等：
改了要等 bot 重啟後在主機跑 `scripts/test`。
"""
import os
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from sys_settings import llm_settings, time_settings  # noqa: E402
from sys_settings.time_settings import APP_TZ, busy_hours  # noqa: E402


class BusyHoursTests(unittest.TestCase):
    def at(self, hour, minute, second=0):
        return datetime(2026, 12, 4, hour, minute, second, tzinfo=APP_TZ)

    def test_the_busy_hours_are_named_inside_each_window_and_nothing_outside(self):
        for moment, word in (((1, 0), "晚上那輪 01:00～02:20"), ((1, 30), "晚上那輪"), ((2, 19), "晚上那輪"),
                             ((4, 0), "每日維護（04:00～07:30）"), ((5, 0), "每日維護"), ((7, 29), "每日維護"),
                             ((8, 0), "早上那輪 08:00～09:30"), ((8, 30), "早上那輪"), ((9, 29), "早上那輪")):
            with self.subTest(moment=moment):
                self.assertIn(word, busy_hours(self.at(*moment)))
        for moment in ((0, 59), (2, 20), (3, 0), (3, 59), (7, 30), (7, 59), (9, 30), (12, 0), (23, 59)):
            with self.subTest(moment=moment):
                self.assertIsNone(busy_hours(self.at(*moment)))

    def test_a_window_about_to_start_counts_when_a_lead_is_given(self):
        self.assertIn("晚上那輪", busy_hours(self.at(0, 52), lead_seconds=600))
        self.assertIn("晚上那輪", busy_hours(self.at(0, 50), lead_seconds=600))
        self.assertIsNone(busy_hours(self.at(0, 49, 59), lead_seconds=600))
        self.assertIn("每日維護", busy_hours(self.at(3, 55), lead_seconds=600))
        self.assertIn("早上那輪", busy_hours(self.at(7, 55), lead_seconds=600))
        self.assertIsNone(busy_hours(self.at(0, 52)), "沒給提前量就只看現在")
        self.assertIsNone(busy_hours(self.at(2, 30), lead_seconds=600), "剛結束的時段不算快到")

    def test_the_windows_come_from_the_settings(self):
        moved = SimpleNamespace(evening_window=((22, 0), (22, 40)), morning_window=((11, 15), (11, 45)))
        with mock.patch.object(llm_settings, "KnowledgeJobSettings", lambda: moved):
            self.assertIn("晚上那輪 22:00～22:40", busy_hours(self.at(22, 10)))
            self.assertIn("早上那輪 11:15～11:45", busy_hours(self.at(11, 20)))
            self.assertIsNone(busy_hours(self.at(1, 30)))
            self.assertIsNone(busy_hours(self.at(8, 30)))
        with mock.patch.object(time_settings, "in_maintenance", lambda now: True):
            self.assertIn("每日維護", busy_hours(self.at(12, 0)), "維護時段問共用的那一份")

    def test_the_time_is_read_in_the_local_zone(self):
        # UTC 17:30＝本機（UTC+8）隔天 01:30
        self.assertIn("晚上那輪", busy_hours(datetime(2026, 12, 3, 17, 30, tzinfo=timezone.utc)))


if __name__ == "__main__":
    unittest.main()
