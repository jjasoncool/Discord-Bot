"""簡繁字形（`utils.chinese_text`）。

守的底線：
  - 只換錯的字形：簡體與日文字形換成繁體（装→裝、撃→擊）
  - 繁體裡本來就有的字一個都不動，就算另一種寫法也是繁體（回路不變迴路、凶不變兇、里、么、着）
  - 有假名的行整行不動；不是漢字的字不動
  - 沒裝 opencc 時原文照回；同一個設定的轉換器只載入一次

執行：
    cd src && python -m unittest test.test_chinese_text -v
"""
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from utils import chinese_text  # noqa: E402
from utils.chinese_text import opencc_converter, traditional_glyphs  # noqa: E402

HAS_OPENCC = opencc_converter("s2t.json") is not None


@unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
class GlyphTest(unittest.TestCase):
    def test_simplified_and_japanese_forms_become_traditional(self):
        self.assertEqual(traditional_glyphs("装備5件套装效果，反撃；全新全像戦略挑戦"), "裝備5件套裝效果，反擊；全新全像戰略挑戰")
        self.assertEqual(traditional_glyphs("邮件领取有效期；夢魇·嗚咔咔；最多叠加2層"), "郵件領取有效期；夢魘·嗚咔咔；最多疊加2層")

    def test_traditional_text_is_left_exactly_as_it_is(self):
        text = "共鳴回路10 > 共鳴解放10；無常凶鷺；三公里；什么；穿着；瑝瓏；綴星紡宙之綞；台北"
        self.assertEqual(traditional_glyphs(text), text)

    def test_lines_with_kana_and_non_han_text_are_untouched(self):
        text = "気になる戦い\nLv.90 ATK 2200+\n装備"
        self.assertEqual(traditional_glyphs(text), "気になる戦い\nLv.90 ATK 2200+\n裝備")

    def test_empty_text(self):
        self.assertEqual(traditional_glyphs(""), "")


class MissingOpenCCTest(unittest.TestCase):
    def setUp(self):
        chinese_text._traditional.cache_clear()
        self.addCleanup(chinese_text._traditional.cache_clear)

    def test_without_opencc_the_text_comes_back_unchanged(self):
        with mock.patch.object(chinese_text, "opencc_converter", lambda config: None):
            self.assertEqual(traditional_glyphs("装備反撃"), "装備反撃")

    @unittest.skipUnless(HAS_OPENCC, "容器裡沒有 opencc")
    def test_each_config_is_loaded_once(self):
        self.assertIs(opencc_converter("s2t.json"), opencc_converter("s2t.json"))


if __name__ == "__main__":
    unittest.main()
