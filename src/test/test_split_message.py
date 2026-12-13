"""Discord 長訊息切段（`utils.discord_content.split_message`）：Telegram 轉發的長貼文、/askai 的長回答共用。

守的底線：
  - 內容一個字都不丟（只去掉切點兩側的空白），放得下就不切
  - 每段不超過上限；暴雷跨切點補標記時一段最多多 4 個字，呼叫端要留餘裕
  - 暴雷 `||` 跨切點時前段補收尾、下段補開頭；程式碼裡的 `||`（「或」）不算暴雷，不補成對把程式改壞
  - 程式碼區塊跨切點時前段補 ``` 收尾、下段照開頭那一行（含語言）重開

同檔另有切點的偏好（先找換行、再找空白）與擋別處自己寫切段函式的守衛。
"""

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from test.test_shared_conventions import _find_message_splitters  # noqa: E402
from utils.discord_content import DISCORD_MESSAGE_LIMIT, split_message  # noqa: E402


# 切點兩側的空白會被去掉：比內容有沒有少時不看換行與空白
def joined(chunks):
    return "".join(chunks).replace("\n", "").replace(" ", "")


class SplitMessageTests(unittest.TestCase):
    def test_short_text_is_left_alone(self):
        self.assertEqual(split_message("短短一句"), ["短短一句"])
        self.assertEqual(DISCORD_MESSAGE_LIMIT, 2000)

    def test_long_text_is_split_without_losing_anything(self):
        text = "\n".join(f"第{i}行：" + "內容" * 20 for i in range(40))
        chunks = split_message(text, 300)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 300 for c in chunks))
        self.assertEqual(joined(chunks), joined([text]))

    def test_prefers_line_breaks_then_spaces(self):
        by_line = split_message("甲" * 150 + "\n" + "乙" * 150, 200)
        self.assertEqual(by_line, ["甲" * 150, "乙" * 150])
        by_space = split_message("甲" * 150 + " " + "乙" * 150, 200)
        self.assertEqual(by_space, ["甲" * 150, "乙" * 150])
        hard = split_message("甲" * 450, 200)
        self.assertEqual([len(c) for c in hard], [200, 200, 50])

    def test_spoiler_marks_are_rebalanced_across_the_cut(self):
        chunks = split_message("前言\n||" + "雷" * 150 + "\n" + "雷" * 150 + "||", 200)

        self.assertEqual(len(chunks), 2)
        for chunk in chunks:
            self.assertEqual(chunk.count("||") % 2, 0, chunk)
        self.assertTrue(chunks[1].startswith("||"))

    def test_or_operators_in_a_code_block_are_not_spoiler_marks(self):
        code = "if (a || b) { go(); }\n" * 3 + "x = 1;\n" * 60 + "if (c || d) { stop(); }\n" + "y = 2;\n" * 20
        text = "照這樣：\n```js\n" + code + "```\n好了"
        chunks = split_message(text, 400)
        self.assertGreater(len(chunks), 1)
        self.assertEqual(text.count("||"), sum(chunk.count("||") for chunk in chunks), "程式碼裡沒有多補 ||")
        restored = "\n".join(chunks).replace("\n```\n```js\n", "\n")
        self.assertEqual(joined([text]), joined([restored]), "去掉補上的框就是原文")

    def test_or_operators_in_inline_code_are_not_spoiler_marks(self):
        text = "判斷寫成 `a || b` 就好\n" + "說明" * 150 + "\n" + "後面" * 150
        chunks = split_message(text, 400)
        self.assertEqual(2, len(chunks))
        self.assertEqual(text.count("||"), sum(chunk.count("||") for chunk in chunks))
        self.assertFalse(chunks[1].startswith("||"), "下一段不會整段被藏成暴雷")

    def test_a_spoiler_around_a_code_block_is_closed_and_reopened_outside_the_block(self):
        code = "\n".join(f"print({i})" for i in range(80))
        chunks = split_message("||答案：\n```python\n" + code + "\n```||", 400)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(chunks[0].endswith("\n```||"), chunks[0][-20:])
        for chunk in chunks[1:]:
            self.assertTrue(chunk.startswith("||```python\n"), chunk[:20])
            self.assertTrue(chunk.endswith("\n```||"), chunk[-20:])
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 400 + 4)
            self.assertNotIn("||", "".join(re.findall(r"```.*?```", chunk, re.DOTALL)), "補的標記不在程式碼裡")


class GuardTests(unittest.TestCase):
    """程式碼區塊跨切點時的補框，與擋別處自己寫切段函式的守衛。"""

    def test_code_blocks_are_closed_and_reopened_across_the_cut(self):
        code = "\n".join(f"print({i})  # 第 {i} 行" for i in range(60))
        text = "前言一句\n```python\n" + code + "\n```\n結尾一句"
        chunks = split_message(text, 400)
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 400 + 4, "補上的 ``` 也要放得下（暴雷的 4 字餘裕照舊）")
            fences = [line for line in chunk.split("\n") if line.startswith("```")]
            self.assertEqual(0, len(fences) % 2, f"每段的區塊都要成對：{chunk[:40]!r}")
        self.assertTrue(chunks[0].endswith("\n```"))
        self.assertTrue(chunks[1].startswith("```python\n"), "下段照原本的語言重開")
        restored = "\n".join(chunks).replace("\n```\n```python\n", "\n")
        self.assertEqual(joined([text]), joined([restored]), "去掉補上的部分就是原文")

    def test_text_without_code_blocks_is_cut_as_before(self):
        self.assertEqual([300, 300, 100], [len(c) for c in split_message("字" * 700, 300)], "沒有區塊就不少切")

    def test_handwritten_splitters_are_caught(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.py"
            path.write_text("def _split_text(t, n):\n    pass\n\ndef split_reply_message(t):\n    pass\n\n"
                            "def splitter():\n    pass\n", encoding="utf-8")
            # 照函式名認（開頭是 split 或 _split，後面帶 text／content／message）：第 1、4 行算，splitter 不算
            self.assertEqual(_find_message_splitters(path), [1, 4])


if __name__ == "__main__":
    unittest.main()
