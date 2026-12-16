"""簡繁字形（`utils.chinese_text`）。

守的底線：
  - 只把簡體與日文字形換成繁體；繁體裡本來就有的字一個都不動（回路不變迴路、凶不變兇）
  - 簡轉繁、日文字形都給不出 Big5 字時才照台灣用字換（为众启伪着 → 為眾啟偽著），`model_text` 也一樣
  - 有假名的行整行不動；片假名中點「・」不算假名（秧秧・玄翎那行照換）
  - `model_text` 把當「麼」用的「么」換掉；當「最小的」用的不動（老么、么妹）
  - `model_text` 把 Big5 裡也有的簡體字照詞換（这种、几乎、之后、蘿卜、坏）；單字另有用法的不動（茶几、皇后、占卜、种姓）
  - `model_glyphs` 換的字跟 `model_text` 一樣：送出前認群友名字要照換過的寫法比
  - 統計寫不進去照樣回換好的字；沒裝 opencc 時字形不換，「么」照換

同檔另有統計的保留天數、字界判斷幾組。統計檔是暫存檔。
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from utils import chinese_text  # noqa: E402
from utils.chinese_text import model_glyphs, model_text, model_text_stats, opencc_converter, traditional_glyphs  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402

HAS_OPENCC = opencc_converter("s2t.json") is not None


@unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
class GlyphTest(unittest.TestCase):
    def test_simplified_and_japanese_forms_become_traditional(self):
        self.assertEqual(traditional_glyphs("装備5件套装效果，反撃；全新全像戦略挑戦"), "裝備5件套裝效果，反擊；全新全像戰略挑戰")
        self.assertEqual(traditional_glyphs("邮件领取有效期；夢魇·嗚咔咔；最多叠加2層"), "郵件領取有效期；夢魘·嗚咔咔；最多疊加2層")

    def test_traditional_text_is_left_exactly_as_it_is(self):
        """繁體照樣在用的寫法（回路、凶、里）、Big5 裡有的簡體字（么、种）與名詞裡的罕用字都不動：只換編不進 Big5、又轉得出一個 Big5 字的字。"""
        text = "共鳴回路10 > 共鳴解放10；無常凶鷺；三公里；什么；种子；瑝瓏；綴星紡宙之綞；台北"
        self.assertEqual(traditional_glyphs(text), text)

    def test_simplified_forms_outside_big5_after_s2t_use_taiwan_forms(self):
        """簡轉繁給「爲衆啓僞着」，都不在 Big5：改用台灣用字。簡轉繁、日文字形給得出 Big5 字的照它們，
        台灣用字會改用字（腭→齶不是顎；相容區的「里」→里不是裡）。"""
        self.assertEqual(traditional_glyphs("为众启伪着"), "為眾啟偽著")
        self.assertEqual(traditional_glyphs("大家为了这个穿着"), "大家為了這個穿著")
        self.assertEqual(traditional_glyphs("上腭"), "上齶")
        self.assertEqual(traditional_glyphs("三公\uf9e9"), "三公里")

    def test_lines_with_kana_and_non_han_text_are_untouched(self):
        """日文的漢字很多也編不進 Big5，有假名的那行換了會把日文改壞。"""
        text = "気になる戦い\nLv.90 ATK 2200+\n装備"
        self.assertEqual(traditional_glyphs(text), "気になる戦い\nLv.90 ATK 2200+\n裝備")

    def test_katakana_middle_dot_is_not_kana(self):
        """官方角色名用「・」分隔，那行的簡體字照換；真的有假名的行照舊不動。"""
        self.assertEqual(traditional_glyphs("下半：秧秧・玄翎，我这边"), "下半：秧秧・玄翎，我這邊")
        self.assertEqual(traditional_glyphs("「ジョン・ドウ」这边"), "「ジョン・ドウ」这边")

    def test_empty_text(self):
        self.assertEqual(traditional_glyphs(""), "")


class ModelTextTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(chinese_text, "MODEL_TEXT_STATS_PATH", os.path.join(tmp.name, "stats.json"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def today(self):
        return datetime.now(APP_TZ).date().isoformat()

    @unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
    def test_fixes_the_text_and_counts_replies_and_replaced_characters(self):
        self.assertEqual(model_text("装備反撃 OK", feature="askai"), "裝備反擊 OK")
        self.assertEqual(model_text("沒問題", feature="askai"), "沒問題")
        model_text("戦略", feature="ambient")
        day = model_text_stats(1)[self.today()]
        self.assertEqual(day["askai"], {"replies": 2, "fixed": 1, "chars": 2}, "装、撃兩個字；第二則沒換字只算回答數")
        self.assertEqual(day["ambient"], {"replies": 1, "fixed": 1, "chars": 1})

    def test_yao_used_as_mo_becomes_mo_and_is_counted(self):
        self.assertEqual(model_text("那么強，這么快，什么都有，怎么辦", feature="askai"), "那麼強，這麼快，什麼都有，怎麼辦")
        self.assertEqual(model_text("多么好；要么打要么跑；甚么", feature="askai"), "多麼好；要麼打要麼跑；甚麼")
        day = model_text_stats(1)[self.today()]
        self.assertEqual(day["askai"], {"replies": 2, "fixed": 2, "chars": 8}, "兩則各 4 個么")
        self.assertEqual(traditional_glyphs("那么"), "那么", "讀圖那條路不換么")

    def test_question_yao_and_gan_yao_become_mo(self):
        self.assertEqual(model_text("是么？好么，對么；什么人那么多", feature="askai"), "是麼？好麼，對麼；什麼人那麼多")
        self.assertEqual(model_text("你干么啦", feature="askai"), "你幹麼啦")
        self.assertEqual(model_text("幹么這樣", feature="askai"), "幹麼這樣", "已經是繁體的幹，只換么")
        self.assertEqual(model_text_stats(1)[self.today()]["askai"], {"replies": 3, "fixed": 3, "chars": 8},
                         "第一則 5 個么；干么的干與么各算一個；幹么只算么")

    @unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
    def test_taiwan_forms_are_used_and_counted(self):
        self.assertEqual(model_text("为众启伪着", feature="askai"), "為眾啟偽著")
        self.assertEqual(model_text_stats(1)[self.today()]["askai"], {"replies": 1, "fixed": 1, "chars": 5})

    @unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
    def test_simplified_zhe_and_dui_before_yao(self):
        self.assertEqual(model_text("这么多", feature="ambient"), "這麼多")
        self.assertEqual(model_text("对么？他是么儿", feature="ambient"), "對麼？他是么儿", "儿在 Big5 裡，不換字形")
        self.assertEqual(model_text_stats(1)[self.today()]["ambient"], {"replies": 2, "fixed": 2, "chars": 4},
                         "这么、对么各兩個字；儿前面的么不換")

    def test_simplified_words_also_in_big5_are_fixed_and_counted(self):
        """這幾個簡體字 Big5 裡也有，字形轉換不換，只認整個詞。"""
        self.assertEqual(model_text("那种事几乎赶上，之后蘿卜糕坏了", feature="askai"), "那種事幾乎趕上，之後蘿蔔糕壞了")
        self.assertEqual(model_text_stats(1)[self.today()]["askai"], {"replies": 1, "fixed": 1, "chars": 6},
                         "种、几、赶、后、卜、坏各一個字")
        self.assertEqual(model_glyphs("那种"), "那種", "送出前認群友名字照同一份換法")

    @unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
    def test_words_are_fixed_whether_the_rest_was_simplified_or_not(self):
        """查表在換字形之後：这种、這种都換得到，后来的来也換成來。"""
        for text, want in (("这种", "這種"), ("這种", "這種"), ("几个", "幾個"), ("赶紧", "趕緊"),
                           ("然后来看", "然後來看"), ("萝卜", "蘿蔔"), ("秧秧・玄翎我这种", "秧秧・玄翎我這種")):
            self.assertEqual(model_text(text, feature="askai"), want, text)

    def test_single_characters_with_their_own_meaning_are_left_alone(self):
        """茶几、皇后先認，跟它重疊的「几位」「后來」不換；占卜、种姓、只不在詞表。"""
        text = "茶几位置；皇后來了；占卜；种姓；只是"
        self.assertEqual(model_text(text, feature="diary"), text)
        self.assertEqual(model_text_stats(1)[self.today()]["diary"], {"replies": 1, "fixed": 0, "chars": 0})

    def test_yao_meaning_youngest_is_left_alone(self):
        text = "她是家裡的么妹，我是老么，么兒最小；他是么兒，是么妹，這么女，若干么妹"
        self.assertEqual(model_text(text, feature="diary"), text)
        self.assertEqual(model_text_stats(1)[self.today()]["diary"], {"replies": 1, "fixed": 0, "chars": 0})

    def test_days_older_than_the_keep_window_are_dropped(self):
        old = datetime(2026, 1, 1, 12, tzinfo=APP_TZ)
        chinese_text._record_model_text("askai", 0, now=old)
        later = datetime(2026, 1, 1 + chinese_text.MODEL_TEXT_STATS_DAYS, 12, tzinfo=APP_TZ)
        chinese_text._record_model_text("askai", 0, now=later)
        self.assertEqual(list(model_text_stats(400, now=later)), ["2026-01-31"])
        just_inside = datetime(2026, 1, 30, 12, tzinfo=APP_TZ)
        chinese_text._record_model_text("askai", 0, now=just_inside)
        chinese_text._record_model_text("askai", 0, now=later)
        self.assertEqual(list(model_text_stats(400, now=later)), ["2026-01-30", "2026-01-31"])

    def test_stats_only_return_the_days_asked_for(self):
        for day in (20, 22, 26):
            chinese_text._record_model_text("diary", 1, now=datetime(2026, 11, day, 9, tzinfo=APP_TZ))
        now = datetime(2026, 11, 26, 9, tzinfo=APP_TZ)
        self.assertEqual(list(model_text_stats(5, now=now)), ["2026-11-22", "2026-11-26"])
        self.assertEqual(model_text_stats(1, now=now)["2026-11-26"]["diary"], {"replies": 1, "fixed": 1, "chars": 1})

    def test_model_glyphs_changes_the_same_characters_without_counting(self):
        texts = ["那么強，你干么啦", "他是么兒", "沒問題", "那种几乎之后"] + (["装備反撃", "小鸟", "这种"] if HAS_OPENCC else [])
        with mock.patch.object(chinese_text, "_record_model_text") as record:
            glyphs = [model_glyphs(text) for text in texts]
            record.assert_not_called()
        self.assertEqual([model_text(text, feature="askai") for text in texts], glyphs)
        self.assertEqual("", model_glyphs(""))

    def test_a_stats_file_that_cannot_be_written_still_returns_the_fixed_text(self):
        with mock.patch.object(chinese_text.runtime_file, "save", side_effect=OSError("disk full")), \
                self.assertLogs(chinese_text.logger, "WARNING"):
            self.assertEqual(model_text("abc", feature="askai"), "abc")


class MissingOpenCCTest(unittest.TestCase):
    def setUp(self):
        # 每個字的換法有快取：清掉，換成沒有 opencc 的情況才算數
        chinese_text._traditional.cache_clear()
        self.addCleanup(chinese_text._traditional.cache_clear)

    def test_without_opencc_the_text_comes_back_unchanged(self):
        with mock.patch.object(chinese_text, "opencc_converter", lambda config: None):
            self.assertEqual(traditional_glyphs("装備反撃"), "装備反撃")

    def test_without_opencc_model_text_still_fixes_yao(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(chinese_text, "MODEL_TEXT_STATS_PATH", os.path.join(tmp, "stats.json")), \
                mock.patch.object(chinese_text, "opencc_converter", lambda config: None):
            self.assertEqual(model_text("这么多，那么少", feature="askai"), "这麼多，那麼少", "这沒換成這，後面的么照換")
            self.assertEqual(model_text("对么？是么儿", feature="askai"), "对麼？是么儿", "对沒換成對，照樣認得")

    @unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
    def test_each_config_is_loaded_once(self):
        self.assertIs(opencc_converter("s2t.json"), opencc_converter("s2t.json"))



class BoundaryTests(unittest.TestCase):
    """字界判斷（群友名字比對與夜間資料庫的詞比對共用）。"""

    def test_scripts(self):
        self.assertEqual(["cjk", "cjk", "word", "word", "other", "other"],
                         [chinese_text.script_of(c) for c in ("何", "ア", "a", "7", " ", "！")])

    def test_boundaries(self):
        text = "說何意味！abc何"
        self.assertTrue(chinese_text.is_boundary(text, 0), "頭")
        self.assertTrue(chinese_text.is_boundary(text, len(text)), "尾")
        self.assertFalse(chinese_text.is_boundary(text, 2), "兩個漢字中間不是")
        self.assertTrue(chinese_text.is_boundary(text, 4), "旁邊是符號")
        self.assertTrue(chinese_text.is_boundary(text, 8), "換了一類文字（英文接漢字）")
        self.assertFalse(chinese_text.is_boundary(text, 6), "兩個英文字中間不是")


if __name__ == "__main__":
    unittest.main()
