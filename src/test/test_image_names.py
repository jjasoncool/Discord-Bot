"""照官網公告校正圖上讀出來的名稱（`llm.retrievers.images.names`）。

守的底線：
  - 只差一個字、補回的字很罕見、官網用括號標過的名稱才改；改完回報改了哪些
  - 意思不同的常用詞不能被改掉（補回的字是常用字就不改）
  - 公告裡出現過的詞、被數字切開的片段、候選不只一個的都不動
  - 讀不到官網公告時原文照回，不往外丟
  - 官網公告沒變就不重讀；隔一段時間才再看一次
  - 圖上寫滿幾千個詞也不會每個詞都掃一遍公告全文（只掃最後剩下的候選）

執行：
    cd src && python -m unittest test.test_image_names -v
"""
import os
import sqlite3
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.retrievers.images.names import OfficialNames  # noqa: E402

# 「鷺、銜、傀、煞」各只出現一兩次（罕見）；「深、攻、擊、傷、害、加、成」用一長段一般敘述墊成常用字
COMMON = "攻擊提升傷害加深，傷害加成，攻擊與傷害都加深加成。" * 400
CORPUS = (
    "新聲骸「無常凶鷺」與「鳴鐘之龜」登場，套裝「銜夢照世之心」同步開放。\n"
    "武器「掣傀之手」「千傀重樓」，聲骸「解形煞」。效果【共鳴技能傷害加深】與【攻擊提升】。\n"
    "活動期間可在「常態挑戰」中取得。\n" + COMMON
)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(corpus=CORPUS, **kwargs):
    calls = []

    def load(previous):
        calls.append(previous)
        return None if previous == "v1" else ("v1", corpus)

    clock = FakeClock()
    names = OfficialNames(load=load, clock=clock, refresh_seconds=900, rare_per_million=2000, **kwargs)
    return names, calls, clock


class CorrectionTest(unittest.TestCase):
    def test_misread_rare_character_is_restored(self):
        names, _, _ = make()
        text, fixes = names.correct("主聲骸：無常凶鷲/鳴鐘之鼆\n套裝：衛夢照世之心*5-43311")
        self.assertEqual(text, "主聲骸：無常凶鷺/鳴鐘之龜\n套裝：銜夢照世之心*5-43311")
        self.assertEqual(sorted(fixes), [("無常凶鷲", "無常凶鷺"), ("衛夢照世之心", "銜夢照世之心"), ("鳴鐘之鼆", "鳴鐘之龜")])

    def test_three_character_name_is_restored(self):
        names, _, _ = make()
        self.assertEqual(names.correct("聲骸：解形蝶")[0], "聲骸：解形煞")

    def test_common_word_is_not_turned_into_a_different_one(self):
        """「加成」和官網的「加深」只差一個字，但「深」是常用字：這是另一個詞，不是認錯。"""
        names, _, _ = make()
        for phrase in ("共鳴技能傷害加成", "重擊提升"):
            text, fixes = names.correct(f"副詞條：{phrase}")
            self.assertEqual(text, f"副詞條：{phrase}")
            self.assertEqual(fixes, [])

    def test_word_already_in_the_announcements_is_left_alone(self):
        names, _, _ = make()
        self.assertEqual(names.correct("千傀重樓、掣傀之手、傷害加成")[1], [])

    def test_spelling_that_appears_in_the_announcements_is_not_a_misreading(self):
        """公告內文自己就用過的寫法（就算和括號裡的名稱只差一個字）不是認錯，不改。"""
        names, _, _ = make("聲骸「無常凶鷺」上線，另有無常凶鷲的別稱。" + COMMON)
        self.assertEqual(names.correct("無常凶鷲"), ("無常凶鷲", []))

    def test_fragment_after_a_digit_is_not_a_word(self):
        """「3常凶鷲」的「常凶鷲」是被數字切開的片段，不拿去比。"""
        names, _, _ = make("聲骸「常凶鷺」上線。" + COMMON)
        self.assertEqual(names.correct("共3常凶鷲")[1], [])
        self.assertEqual(names.correct("共 常凶鷲")[1], [("常凶鷲", "常凶鷺")])

    def test_two_candidates_means_no_guess(self):
        names, _, _ = make("聲骸「無常凶鷺」與「無常凶鶴」。" + COMMON)
        self.assertEqual(names.correct("無常凶鷲")[1], [])

    def test_only_bracketed_terms_are_names(self):
        """公告內文裡沒用括號標的詞不當成名稱的準據。"""
        names, _, _ = make("這次的無常凶鷺很強。" + COMMON)
        self.assertEqual(names.correct("無常凶鷲")[1], [])

    def test_short_and_long_runs_are_skipped(self):
        names, _, _ = make()
        self.assertEqual(names.correct("凶鷲")[1], [])
        self.assertEqual(names.correct("莉莉起手打滿協奏之後鎖暝變奏入場")[1], [])

    def test_length_limits_hold_even_when_the_announcements_have_such_a_name(self):
        """太短的詞一個字就佔一半，太長的多半是一整句：官網就算用括號標過同樣長度的名稱也不拿來改。"""
        corpus = "聲骸「凶鷺」與稱號「千傀重樓之上無常凶鷺」登場。" + COMMON
        names, _, _ = make(corpus)
        self.assertEqual(names.correct("凶鷲")[1], [])
        self.assertEqual(names.correct("千傀重樓之上無常凶鷲")[1], [])
        wider, _, _ = make(corpus, min_chars=2, max_chars=10)
        self.assertEqual(wider.correct("凶鷲")[1], [("凶鷲", "凶鷺")])
        self.assertEqual(wider.correct("千傀重樓之上無常凶鷲")[1], [("千傀重樓之上無常凶鷲", "千傀重樓之上無常凶鷺")])


class CostTest(unittest.TestCase):
    """每題都會校正，圖上的字也可能是人刻意寫滿幾千個詞：公告全文只為了最後剩下的候選掃，不是每個詞都掃。"""

    def test_announcements_are_scanned_only_for_real_candidates(self):
        class CountingText(str):
            scans = 0

            def __contains__(self, item):
                CountingText.scans += 1
                return str.__contains__(self, item)

        names, _, _ = make(CountingText(CORPUS))
        filler = "、".join(chr(0x4E00 + 7 * n) + chr(0x4E01 + 7 * n) + chr(0x4E02 + 7 * n) for n in range(3000))
        CountingText.scans = 0
        text, fixes = names.correct(filler + "、無常凶鷲")
        self.assertEqual(fixes, [("無常凶鷲", "無常凶鷺")])
        self.assertEqual(CountingText.scans, 1)                    # 3000 個隨便的詞一個都沒去掃公告


class LoadingTest(unittest.TestCase):
    def test_unreadable_announcements_leave_the_text_as_is(self):
        def broken(previous):
            raise sqlite3.OperationalError("database is locked")

        names = OfficialNames(load=broken)
        self.assertEqual(names.correct("無常凶鷲"), ("無常凶鷲", []))

    def test_missing_database_leaves_the_text_as_is(self):
        def missing(previous):
            raise FileNotFoundError("找不到 scraper 的資料庫")

        self.assertEqual(OfficialNames(load=missing).correct("無常凶鷲"), ("無常凶鷲", []))

    def test_announcements_are_checked_again_only_after_the_refresh_interval(self):
        names, calls, clock = make()
        names.correct("無常凶鷲")
        names.correct("無常凶鷲")
        self.assertEqual(calls, [None])                 # 第二次在間隔內，不看
        clock.now += 901
        self.assertEqual(names.correct("無常凶鷲")[0], "無常凶鷺")
        self.assertEqual(calls, [None, "v1"])           # 看了一次，版本沒變所以沿用原本的名稱表

    def test_empty_text(self):
        names, _, _ = make()
        self.assertEqual(names.correct(""), ("", []))


if __name__ == "__main__":
    unittest.main()
