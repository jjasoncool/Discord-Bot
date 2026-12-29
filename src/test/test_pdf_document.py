"""驗證 utils.pdf_document 的純文字規則、缺少套件的處理與 PDF 輸出。

- 排版只保留文字，不把使用者給的網址交給排版套件。
- 空白、過長、含 HTML 或圖片的稿件拒收，例外不能帶出原文。
- 缺少套件與字型用替身模擬。兩者齊備時另外並行輸出，檢查嵌字與分頁。
"""
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import test  # noqa: F401
from utils import pdf_document as pdf


class PdfDocumentTests(unittest.TestCase):
    def test_markdown_structure_and_text_only_links(self):
        draft = "# **繁中標題**\n\n## 要點\n段落 [網頁](https://example.invalid)\n- 清單\n1. 第一項"
        self.assertEqual(pdf._blocks(draft), [
            ("#", "繁中標題"), ("##", "要點"), ("", "段落 網頁"), ("-", "清單"), ("1.", "第一項")])
        self.assertEqual(pdf._blocks("文" * pdf.MAX_CHARS), [("", "文" * pdf.MAX_CHARS)])

    def test_reject_unsafe_or_oversized_input_before_drawing(self):
        with mock.patch.object(pdf, "_draw") as draw:
            for draft in ("", "  \t\n ", "**", "私密" + "文" * pdf.MAX_CHARS, "私密\x00", "私密\ud800",
                          '<img src="file:///私密"/>', "<b>私密</b>", "![私密](https://example.invalid)"):
                with self.subTest(length=len(draft)):
                    with self.assertRaises(ValueError) as caught:
                        pdf.render(draft)
                    self.assertNotIn("私密", str(caught.exception))
            draw.assert_not_called()

    def test_missing_dependencies_disable_render(self):
        with mock.patch.object(pdf, "FONT_PATH", Path(__file__) / "missing"):
            self.assertFalse(pdf.ready())
            with self.assertRaises(RuntimeError):
                pdf.render("正常稿件")
        with mock.patch.object(pdf, "FONT_PATH", Path(__file__)), \
                mock.patch.dict(sys.modules, {"reportlab.pdfbase.pdfmetrics": None}):
            self.assertFalse(pdf.ready())

    def test_renderer_errors_stay_private(self):
        with mock.patch.object(pdf, "_font_ready", return_value=True), \
                mock.patch.object(pdf, "_draw", side_effect=ValueError("私密")):
            with self.assertRaises(RuntimeError) as caught:
                pdf.render("私密")
            self.assertNotIn("私密", str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)

    def test_real_font_and_multipage(self):
        if not pdf.ready():
            self.skipTest("本機沒有 PDF 排版套件或字型")
        with ThreadPoolExecutor(max_workers=2) as pool:
            short, long = pool.map(pdf.render, ("# 標題\n- 一\n2. 二", "繁體字" * 4000))
        for data in (short, long):
            self.assertTrue(data.startswith(b"%PDF-"))
            self.assertTrue(data.rstrip().endswith(b"%%EOF"))
            self.assertIn(b"/FontFile2", data)
            self.assertNotIn(b"/URI", data)
        self.assertEqual(short.count(b"/Type /Page\n"), 1)
        self.assertGreater(long.count(b"/Type /Page\n"), 1)
