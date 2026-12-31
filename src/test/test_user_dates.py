"""使用者在視窗打的日期與時間（utils.user_dates）。

守的底線：
  1. 寫法寬鬆：`/` `-` `.`、年月日、八碼數字、全形字、一位數的月日時都讀得懂。
  2. 年份一定要四位數；不存在的日期（2/30）與時間（25:00）讀不懂。
  3. 只要日期的欄位多寫了時間算讀不懂（免得使用者以為時間有作用）；日期＋時間的欄位只寫日期時，
     用呼叫端給的預設時間，沒給就讀不懂。
  4. 句子裡的時間詞（夜間資料庫的時間軸、交辦研究的題目共用）：「上周」「本週」這類寫法認成同一個詞、具體的詞優先；
     一週從週一算起、「這週」到今天為止（週一、週日兩頭也對）；「最近」幾天照呼叫端給的；不認得的詞丟 ValueError。
"""

import os
import sys
import unittest
from datetime import date, datetime, time, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from utils.user_dates import parse_user_date, parse_user_datetime, time_words, word_range  # noqa: E402

DAY = date(2026, 10, 20)


class ParseUserDateTests(unittest.TestCase):

    def test_accepted_spellings(self):
        for text in ("2026-10-20", "2026/10/20", "2026.10.20", "2026年10月20日", "20261020",
                     " 2026/10/20 ", "２０２６／１０／２０", "2026 / 10 / 20"):
            with self.subTest(text):
                self.assertEqual(parse_user_date(text), DAY)
        self.assertEqual(parse_user_date("2026/1/5"), date(2026, 1, 5))

    def test_rejected(self):
        for text in ("", "10/20", "26/10/20", "2026/02/30", "2026/13/01", "明天", "2026/10/20 23:59", None):
            with self.subTest(text):
                self.assertIsNone(parse_user_date(text))


class ParseUserDatetimeTests(unittest.TestCase):

    def test_date_and_time(self):
        expected = datetime(2026, 10, 20, 23, 59)
        for text in ("2026/10/20 23:59", "2026-10-20 23:59", "２０２６／１０／２０　２３：５９", "2026年10月20日 23:59"):
            with self.subTest(text):
                self.assertEqual(parse_user_datetime(text), expected)
        self.assertEqual(parse_user_datetime("2026/10/20 9:05"), datetime(2026, 10, 20, 9, 5))

    def test_date_only_uses_the_default_time(self):
        self.assertEqual(parse_user_datetime("2026/10/20", default_time=time(23, 59)), datetime(2026, 10, 20, 23, 59))
        self.assertIsNone(parse_user_datetime("2026/10/20"))  # 沒給預設就一定要寫時間

    def test_rejected(self):
        for text in ("2026/10/20 25:00", "2026/10/20 23:60", "2026/02/30 12:00", "10/20 23:59", "2026/10/2023:59"):
            with self.subTest(text):
                self.assertIsNone(parse_user_datetime(text, default_time=time(23, 59)))


class TimeWordTests(unittest.TestCase):
    THURSDAY = date(2026, 11, 26)

    def test_spellings_and_priority(self):
        self.assertEqual(["上週", "最近"], time_words("最近和上周的卡池"), "照優先序、上周也算上週")
        self.assertEqual(["上週", "這週", "前幾天", "最近", "昨天", "今天"], time_words("今天昨天最近前幾天這週上週"),
                         "具體的在前")
        self.assertEqual(["去年", "最近"], time_words("最近大家講的跟去年不一樣"), "整年的比最近具體")
        self.assertEqual(["這週"], time_words("本週的活動"))
        self.assertEqual(["這週"], time_words("這周呢"))
        self.assertEqual(["這週"], time_words("這一週每天的均溫"))
        self.assertEqual(["上週"], time_words("上一週的氣溫變化"))
        self.assertEqual(["最近七天"], time_words("近7天的實測"))
        self.assertEqual([], time_words("卡池"))
        self.assertEqual([], time_words(None))

    def test_ranges(self):
        today = self.THURSDAY
        self.assertEqual((date(2026, 11, 16), date(2026, 11, 22)), word_range("上週", today, recent_days=14))
        self.assertEqual((date(2026, 11, 23), today), word_range("這週", today, recent_days=14))
        self.assertEqual((date(2026, 11, 20), today), word_range("最近七天", today, recent_days=14))
        # 前幾天固定 7 天，不看 recent_days
        self.assertEqual((date(2026, 11, 19), today), word_range("前幾天", today, recent_days=14))
        self.assertEqual((date(2026, 11, 12), today), word_range("最近", today, recent_days=14))
        self.assertEqual((date(2026, 10, 27), today), word_range("最近", today, recent_days=30), "最近幾天照呼叫端給的")
        self.assertEqual((date(2026, 11, 25), date(2026, 11, 25)), word_range("昨天", today, recent_days=14))
        self.assertEqual((today, today), word_range("今天", today, recent_days=14))
        self.assertEqual((date(2025, 1, 1), date(2025, 12, 31)), word_range("去年", today, recent_days=14), "整個日曆年")
        self.assertEqual((date(2024, 1, 1), date(2024, 12, 31)), word_range("前年", today, recent_days=14))
        with self.assertRaises(ValueError):
            word_range("明年", today, recent_days=14)

    def test_week_edges(self):
        monday, sunday = date(2026, 11, 23), date(2026, 11, 29)
        self.assertEqual((monday, monday), word_range("這週", monday, recent_days=14), "週一：這週只有今天")
        self.assertEqual((date(2026, 11, 16), date(2026, 11, 22)), word_range("上週", monday, recent_days=14))
        self.assertEqual((monday, sunday), word_range("這週", sunday, recent_days=14), "週日還是同一週")
        self.assertEqual((date(2026, 11, 16), monday - timedelta(days=1)), word_range("上週", sunday, recent_days=14))


if __name__ == "__main__":
    unittest.main()
