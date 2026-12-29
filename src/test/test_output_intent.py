"""測試 utils.output_intent.output_intent 對付費附件的判斷。

- 明確指定內容和格式才可以繼續，缺資料、得用前文或要多個附件先追問。
- 指定參考圖或改圖時保留需要附圖的標記，沒說要畫什麼也要追問。
- 單純詢問做法、引用要求、說不要檔案時，連製作提示都不該出現。
- 用本人原文對照解析結果，不叫模型或讀取對話。
"""
import unittest

import test  # noqa: F401
from utils.output_intent import OutputIntent, output_intent


class OutputIntentTests(unittest.TestCase):
    def test_reference_or_edit_needs_the_image_in_this_message(self):
        for text, fmt in (
                ("請你參考這張圖，畫一張晚霞海景", "image"),
                ("請以這張圖片為參考，做一張雪地風格的插畫", "image"),
                ("把這張圖改成水彩風格", "image"), ("幫我把背景換成海邊", "image"),
                ("參考這張，幫我畫一張紅色幾何圖，存成 JPG", "jpeg"),
                ("幫我改圖，把天空改成藍色", "image"),
                ("參考這張圖產出一張藍色的月亮 WebP", "webp"),
                ("請用這張照片當參考，幫我畫一張冬天的街景，輸出 .JPEG", "jpeg"),
                ("把這張照片的背景改為藍色，輸出 PNG", "image"),
                ("照著附圖畫一張黑白的山景", "image"),
                ("參考這張，幫我產生藍天與大海的圖片", "image"),
                ("幫我畫一張星空，以附圖為參考", "image"),
                ("幫我把這張圖的天空改成藍色", "image"),
                ("請把這張圖重繪成水彩版", "image"),
                ("請重繪這張，改成粉彩風格", "image")):
            with self.subTest(text=text):
                self.assertEqual(OutputIntent(fmt, needs_reference=True), output_intent(text))

    def test_image_reference_alone_does_not_describe_the_new_image(self):
        for text in ("參考這張", "參考這張圖產出別張圖", "重繪這張", "幫我改圖",
                     "參考這張照片，再畫一張", "以這張圖片為參考，製作一張新的圖片",
                     "幫我畫一張，參考這張圖", "參考這張圖，幫我重繪一次",
                     "重繪這張圖片，請存成 JPG", "參考這張圖產一張不同版本",
                     "幫我把這張圖改成 JPG", "參考這張圖幫我產一張不同的圖，存成 WebP"):
            with self.subTest(text=text):
                intent = output_intent(text)
                self.assertIsNotNone(intent)
                self.assertTrue(intent.needs_reference)
                self.assertTrue(intent.ambiguous)
                self.assertTrue(intent.issue)

    def test_an_edit_never_uses_a_previous_picture_or_description(self):
        for text in ("參考上一張圖畫一張雪景", "把剛才的照片改成插畫風格", "請把前一張圖改成水彩",
                     "參考剛剛那張圖，畫一張水彩風格的風景",
                     "參考這張圖，幫我畫上面說的場景", "請以附圖為參考，重繪之前的海報"):
            with self.subTest(text=text):
                intent = output_intent(text)
                self.assertIsNotNone(intent)
                self.assertTrue(intent.use_context)
                self.assertTrue(intent.ambiguous)
                self.assertTrue(intent.issue)

    def test_a_reference_preserves_format_and_quantity_limits(self):
        for text in ("參考這張圖，畫兩張雪景", "把這張圖改成水彩，存成 JPG 和 WebP"):
            with self.subTest(text=text):
                intent = output_intent(text)
                self.assertTrue(intent.needs_reference)
                self.assertTrue(intent.ambiguous)
                self.assertIn("一次", intent.issue)
        intent = output_intent("參考這張圖，畫一張藍天，存成 PSD")
        self.assertTrue(intent.needs_reference)
        self.assertTrue(intent.unsupported)
        self.assertEqual("psd", intent.fmt)

    def test_viewing_discussing_or_quoting_an_edit_is_not_an_order(self):
        for text in ("這張圖片畫了什麼？", "幫我看一下這張圖", "分析這張照片的背景",
                     "參考這張圖，幫我寫一首詩", "參考這張圖片，寫一段介紹圖片的文字",
                     "參考這張圖，幫我描述一下畫面", "參考這張圖產生一段描述圖片的文字",
                     "幫我把背景換成海邊的提示詞寫出來", "怎麼把這張圖改成水彩？",
                     "教我怎麼改圖", "你能參考這張圖重繪嗎？", "把這張圖改成水彩會扣多少錢？",
                     "不要把背景換成海邊", "幫我把背景換成海邊，但別改圖",
                     "參考這張圖，不要重繪", "「幫我改圖，把天空改成藍色」",
                     "> 參考這張圖畫一張雪景", "參考這張圖，『幫我畫貓』", "參考這張圖，請用文字回答",
                     "把這張圖轉成文字檔", "幫我把背景換成海邊，但不要改原圖",
                     "把這張圖改成水彩這句話翻成英文", "改圖，請先問我",
                     "請把這張圖改成水彩風格的要求翻譯成英文", "幫我畫一張貓，但不要參考這張圖"):
            with self.subTest(text=text):
                self.assertIsNone(output_intent(text))

    def test_clear_request(self):
        for expected, prompts in {
            OutputIntent("image"): ["幫我畫一張星空下的城市", "可以幫我畫一隻貓嗎？", "請生成一張山城夜景圖",
                      "幫我產生一張夕陽照在海上", "請幫我畫鹽田，不要加文字", "幫我做一張春節海報"],
            OutputIntent("docx"): ["幫我做一份活動企劃書，格式用 Word",
                      "請將這次活動流程表轉成 .docx"],
            OutputIntent("pdf"): ["幫我整理一份觀星清單 PDF", "幫我製作一份 ＰＤＦ 檔，介紹太陽系",
                      "把如下內容整理成 PDF：開場、抽獎、閉幕",
                    "請製作一頁繁體中文 PDF，標題「海邊觀星清單」，列出三項並用短句解釋：紅光手電筒、保暖外套、星圖。白底深藍字。不要加連結。",
                    "做一份「Excel 入門」的 PDF", "幫我把行程整理成 PDF：早上去台北，下午去基隆"],
            OutputIntent("pptx"): ["幫我做五頁介紹太陽系的簡報", "製作 PPT 介紹木星", "請做三頁夏季活動投影片"],
            OutputIntent("xlsx"): ["幫我製作月收支 Excel 表格", "請把早餐 50 元、午餐 100 元製成試算表"],
        }.items():
            for text in prompts:
                with self.subTest(text=text):
                    self.assertEqual(expected, output_intent(text))

    def test_no_attachment_for_discussion(self):
        for text in ("你會畫圖嗎？", "如何把資料做成 PDF", "你能做一份太陽系簡報嗎？", "教我怎麼製作 PDF",
                     "幫我產生畫星空圖的提示詞", "生成一段畫圖 prompt", "幫我寫一個製作 PDF 的程式碼",
                     "製作 PDF 多少錢？", "做一份 Excel 的步驟", "做個純文字表格", "幫我整理一份活動表格",
                     "幫我看一下圖片", "幫我找一張貓的照片", "看圖說明", "整理這份 PDF 的內容",
                     "幫我分析這份 PDF", "請給我這張圖片的評價", "做一份太陽系簡報的大綱",
                     "不要幫我畫星空", "做一份活動簡報，不用產檔", "幫我做企劃書，但不要文件或附件",
                     "畫面上有幾張圖片？", "如果請你畫一隻貓，你會畫嗎？", "你覺得這個企劃書怎樣？",
                     "幫我畫一隻貓要多少額度", "給我這篇 PDF 的摘要", "我想做一份太陽系簡報",
                     "幫我做年度活動 PDF，但不要真的出檔", "幫我畫一隻貓，別扣錢"):
            with self.subTest(text=text):
                self.assertIsNone(output_intent(text))

    def test_explicit_image_encoding(self):
        for text, fmt in (
                ("幫我畫一張 JPG 的貓咪圖片", "jpeg"), ("請產生一張貓咪，格式為 WEBP", "webp"),
                ("畫一張星空，格式用「JPG」", "jpeg"), ('畫一張 "JPEG" 格式的海景照片', "jpeg"),
                ("幫我畫一張圖片，內容是黃昏海景，另存成 .JPG", "jpeg"),
                ("請用 Ｊｐｅｇ 格式畫一隻狗", "jpeg"), ("請畫一張山水畫，存成 `.WebP`", "webp"),
                ("請生成一張星空的靜態 WebP 圖片", "webp"), ("幫我輸出星空海報 .PNG", "image"),
                ("把 JPG 轉成一張月亮的 WebP 圖片", "webp"), ("畫一隻貓，格式 JPG/JPEG", "jpeg")):
            with self.subTest(text=text):
                self.assertEqual(OutputIntent(fmt), output_intent(text))

    def test_unsupported_attachment_keeps_the_requested_format(self):
        for text, fmt in (
                ("幫我製作一份 CSV", "csv"), ("請匯出活動資料為 .ods", "ods"),
                ("幫我畫一張 PSD 的貓咪圖片", "psd"), ("請產生一張貓咪，格式為 SVG", "svg"),
                ("畫一張星空，格式用「GIF」", "gif"), ("做一張 WebP 動圖", "動圖"),
                ("請生成一張貓咪動畫 WebP", "動畫"),
                ("製作一張海報，標題是春季活動。請輸出成 PSD", "psd"),
                ("幫我生成一段 MP4 影片", "mp4"), ("幫我做一段影片", "影片"),
                ("請把這段文字存成 Markdown 檔案", "markdown"), ("幫我轉成 .doc", "doc"),
                ("請製作一份簡報，存成 .ppt", "ppt"), ("請做一份名單 Excel，格式用 .xls", "xls"),
                ("請將活動整理成一份 FooBar 格式的檔案", "foobar"), ("請製作活動.something", "something"),
                ("請輸出成 ＸＹＺ", "xyz"), ("請做一份 PDF 及 EPUB", "epub"),
                ("請幫我把表格存成 `.csv`", "csv"), ("請用 SVG 格式幫我畫貓", "svg"),
                ("幫我輸出成 `.xyzabc`", "xyzabc"),
                ("幫我把清單存成 TXT 純文字檔", "txt"), ("畫一張燈塔，存成 .image", "image")):
            with self.subTest(text=text):
                result = output_intent(text)
                self.assertIsNotNone(result)
                self.assertEqual(fmt, result.fmt)
                self.assertTrue(result.unsupported)

    def test_discussion_source_and_topic_are_not_requested_file_types(self):
        for text in ("能不能輸出 CSV？", "支援 EPUB 嗎", "jpg 真的不支援嗎", "教我如何做一份 CSV", "不要製作 JPG",
                     "「幫我做一份 PSD」", "幫我寫一段 JSON", "請用 Markdown 回答", "幫我畫圖的提示詞",
                     "幫我畫一張圖但不要輸出 JPG", "畫一張貓，不要 JPG", "請畫海景，請勿用 WebP"):
            with self.subTest(text=text):
                self.assertIsNone(output_intent(text))
        for text, fmt, _ in (("幫我把 CSV 名單轉成 Excel", "xlsx", False),
                                ("請做一份 PDF 介紹 CSV 格式", "pdf", True), ("請幫我做一份「EPUB 入門」的簡報", "pptx", False),
                                ("幫我畫一張標題是「JPG」的海報", "image", False), ("請製作一份 PDF，內容是 JPEG 格式", "pdf", False),
                                ("幫我做一張影片宣傳海報", "image", False), ("幫我畫一張貓，存成 .png", "image", False),
                                ("幫我製作一份關於 CSV 與 JSON 的 PPT", "pptx", True)):
            with self.subTest(text=text):
                self.assertEqual(OutputIntent(fmt), output_intent(text))

    def test_converting_an_existing_image_is_not_permission_to_generate_one(self):
        for text, fmt in (("把 .jpg 圖片轉成 PNG", "image"), ("幫我把 WebP 轉換成 .JPEG 檔", "jpeg"),
                          ("請將照片另存成 WebP", "webp"), ("把這張圖轉成 JPG", "jpeg"),
                          ("幫我把 JPEG 檔案輸出成 PNG 圖片", "image")):
            with self.subTest(text=text):
                intent = output_intent(text)
                self.assertEqual(fmt, intent.fmt)
                self.assertTrue(intent.ambiguous)
                self.assertTrue(intent.issue, "只要求改副檔名，不自動開單生新圖")

    def test_quoted_request_cannot_authorize_a_purchase(self):
        for text in ("「幫我畫一張星空」", "『做一份太陽系簡報』", '"做一份星空簡報"', "> 畫一張星空",
                     ">>> 引文\n幫我畫一張藍天", "`做一份太陽系簡報`", "```text\n畫一隻貓\n```",
                     "請翻譯：幫我做一張春節海報", "甲說：幫我畫貓", "範例\n幫我製作年度計畫 PDF",
                     "請寫一篇關於「如何製作 PDF」的短文", "幫我寫一篇「PDF 的歷史」讀後感"):
            with self.subTest(text=text):
                self.assertIsNone(output_intent(text))

    def test_ask_for_missing_subject_or_format(self):
        for text in ("幫我做份文件", "幫我做一份活動企劃書", "製作檔案", "做五頁簡報", "請做 3 頁 PPT",
                     "請做一張 JPG 圖片", "把上面的內容做成 WebP", "幫我畫一張 JPEG",
                     '畫一張 "JPEG" 格式的照片', "幫我畫一張圖，存成 JPG", "畫一張圖，格式用 JPEG",
                     "做一張靜態 WebP 圖片", "幫我畫一張圖，輸出成 .png",
                     "幫我做一份 PDF 文件", "請製作一頁繁體中文 PDF", "幫我把「」輸出成簡報", "請用 PDF 格式製作",
                     "請畫一張圖", "幫我做一張圖片", "產圖", "製作一份試算表"):
            with self.subTest(text=text):
                result = output_intent(text)
                self.assertIsNotNone(result)
                self.assertTrue(result.ambiguous)
                self.assertTrue(result.issue)

    def test_context_never_authorizes_reusing_the_previous_answer(self):
        for text in ("整理成 PDF", "幫我整理成 Excel 表格", "把上面的內容做成簡報", "將剛剛的對話輸出成 PDF",
                     "請幫我把你寫的故事畫成一張圖", "請把上一份企劃書做成 Word"):
            with self.subTest(text=text):
                result = output_intent(text)
                self.assertIsNotNone(result)
                self.assertTrue(result.use_context)
                self.assertTrue(result.ambiguous)
                self.assertTrue(result.issue)

    def test_multiple_requests_do_not_silently_use_the_first(self):
        for text in ("做一份太陽系簡報和 PDF", "請幫我畫一張貓、再做一份簡報", "做成 Word 或 Excel",
                     "畫一張貓的 PNG 和 JPG", "做一份海景 JPEG 或 WebP", "請畫一張星空圖，做成 WebP 和 PDF",
                     "幫我畫兩張貓圖", "畫一張貓，再畫一張狗", "幫我製作 3 份交通指南 PDF"):
            with self.subTest(text=text):
                result = output_intent(text)
                self.assertIsNotNone(result)
                self.assertTrue(result.ambiguous)
                self.assertIn("一次", result.issue)
