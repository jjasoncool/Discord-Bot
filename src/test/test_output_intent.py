"""用模擬的本地與備援回覆驗證 utils.output_intent.classify 的分流。

- 只送本題原文與附件種類；只有待補地點的原題能接續。
- 普通聊天、查詢、缺件與未支援的要求不複核。製作時兩輪需逐欄相同。
- 缺件或判斷不一致時，保留能追問的原因，清除製作與搜尋選項。
- 只有本地暫時不可用才走已授權的備援。拒答、錯誤格式或取消不能再付費嘗試。
- 評估要保留單輪誤判，舊題庫只計原本有標答案的欄位。
"""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

import test  # noqa: F401
from scripts.askai_eval import intent as evaluation
from utils import output_intent as intent
from utils.output_intent import OutputIntent, is_location_reply, output_intent


def _answer(task, *, search=False, auto_search=False, **fields):
    return dict({"task": task, "identify": False, "encoding": "none", "check": "ok",
                 "lookup": "required" if search else "optional" if auto_search else "none"}, **fields)


def _reply(data, **fields):
    if isinstance(data, dict):
        data = json.dumps(data)
    return SimpleNamespace(**dict({"content": data, "finish_reason": "stop", "tool_calls": [], "usage": {}}, **fields))


class OutputIntentTests(unittest.IsolatedAsyncioTestCase):
    """文字只當輸入樣本，分類由替身指定。斷言模型收到的訊息、呼叫次數與正式分流結果。"""

    def setUp(self):
        self.local = mock.AsyncMock()
        self.llm = SimpleNamespace(chat_with_tools=self.local)
        self.fallback = mock.AsyncMock()

    async def decide(self, *steps, text="請製作一份觀星清單 PDF", attachments=(), prior=None):
        self.local.reset_mock()
        self.local.side_effect = [_reply(step) if isinstance(step, dict) else step for step in steps]
        return await intent.classify(self.llm, "local", text, list(attachments), prior=prior, fallback=self.fallback)

    def assert_clarify(self, result, check="details"):
        self.assertEqual(_answer("clarify", check=check), result.model_dump())
        self.assertFalse(result.resume)
        self.fallback.assert_not_awaited()

    async def test_only_orders_need_a_second_opinion(self):
        for text, answer in (
                ("「幫我畫一張星空」", _answer("chat")), ("教我怎麼製作 PDF", _answer("chat")),
                ("幫我畫一隻貓，別扣錢", _answer("chat")), ("製作 PDF 多少錢？", _answer("chat")),
                ("請搜尋天氣，不要做成 Excel", _answer("research", search=True)),
                ("抓今天天氣變化做成 Excel，加入公式", _answer("unsupported")),
                ("畫一張星空，格式用「GIF」", _answer("unsupported")),
                ("抓今天天氣變化做成 Excel", _answer("clarify", check="place")),
                ("參考上一張圖畫一張雪景", _answer("clarify", check="source")),
                ("把 .jpg 圖片轉成 PNG", _answer("clarify", check="change")),
                ("畫一張貓的 PNG 和 JPG", _answer("clarify", check="multiple"))):
            with self.subTest(text=text):
                result = await self.decide(answer, text=text)
                self.assertIsInstance(result, intent.CheckedDecision)
                self.assertEqual(answer, result.model_dump())
                self.assertFalse(result.resume)
                self.local.assert_awaited_once()
        self.fallback.assert_not_awaited()

    async def test_edit_review_only_sees_the_original_input(self):
        text = "請先辨認角色，再以我上傳的圖片為基底，畫一張雪地插畫，輸出 .JPEG"
        answer = _answer("edit", encoding="jpeg", identify=True)
        result = await self.decide(answer, answer, text=text, attachments=["webp"])
        self.assertEqual(answer, result.model_dump())
        self.assertEqual(2, self.local.await_count)
        for call, schema in zip(self.local.await_args_list, [intent.Decision, intent.CheckedDecision], strict=True):
            args = call.kwargs
            self.assertEqual("local", args["model"])
            self.assertTrue(args["loaded_only"])
            self.assertEqual(6, args["timeout"])
            self.assertFalse(args["think"])
            self.assertIsNone(args.get("tools"))
            system, user = args["messages"]
            self.assertEqual("system", system["role"])
            self.assertEqual("user", user["role"])
            self.assertEqual({"question": text, "attachments": ["webp"]}, json.loads(user["content"]))
            response = args["response_format"]["json_schema"]
            self.assertTrue(response["strict"])
            self.assertEqual(schema.model_json_schema(), response["schema"])
            fields = response["schema"]["properties"]
            self.assertFalse(response["schema"]["additionalProperties"])
            self.assertEqual(list(fields), response["schema"]["required"])
            self.assertEqual("check", list(fields)[0 if schema is intent.CheckedDecision else -1])
            self.assertNotIn("resume", fields)
            self.assertTrue(all("default" not in value for value in fields.values()))
        self.assertNotEqual(*(c.kwargs["messages"][0] for c in self.local.await_args_list))
        self.fallback.assert_not_awaited()

    async def test_agreement_preserves_format_and_search_permissions(self):
        for text, answer in (
                ("可以幫我畫一隻貓嗎？", _answer("image", encoding="png")),
                ("請產生一張貓咪，格式為 WebP", _answer("image", encoding="webp")),
                ("請把今日台北市氣溫 14°C、降雨 30% 做成 Excel", _answer("xlsx")),
                ("請將這次活動流程表轉成 .docx", _answer("docx")),
                ("請把今天的國際新聞做成 Word", _answer("docx", search=True)),
                ("幫我做一份最新美元匯率 PDF", _answer("pdf", search=True)),
                ("做一份介紹太陽系的簡報", _answer("pptx", auto_search=True)),
                ("做一份太陽系簡報，不要上網", _answer("pptx"))):
            with self.subTest(text=text):
                result = await self.decide(answer, answer, text=text)
                self.assertEqual(answer, result.model_dump())
                self.assertEqual(2, self.local.await_count)
        self.fallback.assert_not_awaited()

    async def test_disagreement_in_any_field_clears_the_order(self):
        edit = _answer("edit", encoding="png")
        document = _answer("xlsx")
        for first, changes in (
                (document, {"task": "chat"}), (document, {"task": "docx"}),
                (document, {"lookup": "required"}), (document, {"lookup": "optional"}),
                (edit, {"encoding": "jpeg"}), (edit, {"identify": True})):
            with self.subTest(changes=changes):
                self.assert_clarify(await self.decide(first, dict(first, **changes)))

    async def test_missing_information_overrides_even_the_same_order(self):
        order = _answer("pdf", search=True)
        for check in ("place", "source", "multiple", "change", "details"):
            for second in (dict(order, check=check), _answer("clarify", check=check)):
                with self.subTest(check=check, second=second):
                    self.assert_clarify(await self.decide(order, second), check)
        self.assert_clarify(await self.decide(dict(order, check="place")), "place")
        self.assert_clarify(await self.decide(_answer("clarify")))

    async def test_contradictions_cannot_authorize_an_order_or_search(self):
        for answer in (_answer("edit"), _answer("image", encoding="png", identify=True),
                       _answer("edit", encoding="png", auto_search=True), _answer("pdf", encoding="webp"),
                       _answer("image", encoding="png", search=True), _answer("chat", search=True),
                       _answer("research"), _answer("research", auto_search=True)):
            with self.subTest(answer=answer):
                self.assert_clarify(await self.decide(answer, answer))
                self.local.assert_awaited_once()

    async def test_pending_weather_order_needs_two_votes_to_resume(self):
        prior = "抓今天天氣變化做成 Excel"
        answer = _answer("xlsx", search=True, resume=True)
        result = await self.decide(answer, answer, text="臺北市", prior=prior)
        self.assertTrue(result.resume)
        self.assertEqual(answer, result.model_dump())
        for call in self.local.await_args_list:
            user = call.kwargs["messages"][1]
            self.assertEqual({"question": "臺北市", "attachments": [], "pending_place_request": prior},
                             json.loads(user["content"]))
            self.assertIn("resume", call.kwargs["response_format"]["json_schema"]["schema"]["required"])
        self.assert_clarify(await self.decide(answer, dict(answer, resume=False), text="臺北市", prior=prior))
        self.assert_clarify(await self.decide(dict(answer, lookup="none"), text="臺北市", prior=prior))
        result = await self.decide(_answer("chat", resume=False), text="取消", prior=prior)
        self.assertFalse(result.resume)
        self.assertEqual("chat", result.task)
        self.local.assert_awaited_once()
        self.fallback.assert_not_awaited()

    async def test_unavailable_model_only_uses_explicit_fallback(self):
        for failure in (TimeoutError(), ConnectionError()):
            self.local.side_effect = failure
            with self.subTest(failure=failure), self.assertRaises(intent.IntentUnavailable):
                await intent.classify(self.llm, "local", "畫一張貓", [])
        self.local.reset_mock()
        self.fallback.return_value = json.dumps(_answer("chat"))
        result = await intent.classify(self.llm, "", "請描述這兩張圖", ["png", "私人檔名.jpg"], fallback=self.fallback)
        self.assertEqual("chat", result.task)
        self.local.assert_not_awaited()
        messages, schema = self.fallback.await_args.args
        self.assertIs(intent.Decision, schema)
        self.assertEqual({"question": "請描述這兩張圖", "attachments": ["png", "other"]},
                         json.loads(messages[1]["content"]))

    async def test_queue_wait_is_also_bounded(self):
        """把等待上限設為零，閘門沒放行就須取消本地請求。"""
        async def wait_for_gate(**kwargs):
            await asyncio.sleep(0)
            return _reply(_answer("chat"))

        self.local.side_effect = wait_for_gate
        self.fallback.return_value = json.dumps(_answer("chat"))
        with mock.patch.object(intent, "_LOCAL_SECONDS", 0):
            result = await intent.classify(self.llm, "local", "你會畫圖嗎？", [], fallback=self.fallback)
        self.assertEqual("chat", result.task)
        self.fallback.assert_awaited_once()

    async def test_fallback_receives_the_same_round_and_no_tools(self):
        answer = _answer("pdf", search=True, resume=True)
        self.fallback.return_value = json.dumps(answer)
        result = await self.decide(ConnectionError(), TimeoutError(), text="香港", prior="查明天天氣做成 PDF")
        self.assertTrue(result.resume)
        self.assertEqual(2, self.local.await_count)
        for local, remote, schema in zip(self.local.await_args_list, self.fallback.await_args_list,
                                         [intent.PlaceDecision, intent.CheckedPlaceDecision], strict=True):
            self.assertEqual((local.kwargs["messages"], schema), remote.args)
            self.assertEqual({}, remote.kwargs)

    async def test_refusal_bad_json_and_incomplete_replies_never_retry(self):
        answer = _answer("edit", encoding="png")
        for reply in (_reply(answer, finish_reason="length"), _reply(answer, finish_reason="content_filter"),
                      _reply(answer, refusal="拒答"), _reply(answer, tool_calls=[{"name": "draw"}]),
                      _reply(None), _reply("{}"), _reply("我不能回答"), _reply('{"task":"chat",' + json.dumps(answer)[1:]),
                      _reply(dict(answer, resume=False)), _reply(dict(answer, identify="false")),
                      _reply(dict(answer, search=1)), _reply(dict(answer, task="gif")), ValueError("拒答")):
            with self.subTest(reply=reply), self.assertRaises(intent.IntentUnavailable):
                await self.decide(reply)
            self.local.assert_awaited_once()
        with self.assertRaises(intent.IntentUnavailable):
            await self.decide(answer, {k: v for k, v in answer.items() if k != "check"})
        self.fallback.assert_not_awaited()

    async def test_invalid_or_failed_fallback_does_not_restart(self):
        for bad in ("{}", ConnectionError(), TimeoutError()):
            self.fallback.reset_mock()
            self.fallback.side_effect = [bad]
            with self.subTest(bad=bad), self.assertRaises(intent.IntentUnavailable):
                await self.decide(_answer("pdf"), TimeoutError())
            self.fallback.assert_awaited_once()
            self.assertIs(intent.CheckedDecision, self.fallback.await_args.args[1])
            self.assertEqual(2, self.local.await_count)

    async def test_cancel_does_not_start_a_paid_job(self):
        with self.assertRaises(asyncio.CancelledError):
            await self.decide(asyncio.CancelledError())
        self.fallback.assert_not_awaited()

    async def test_cascade_scoring_keeps_both_predictions_and_old_labels(self):
        old = dict(task="clarify", identify=False, search=False, encoding="none")
        case = evaluation.Case(id="weather", group="天氣", question="抓今天天氣變化做成 Excel", attachments=[], expected=old)
        first = _answer("xlsx", search=True)
        second = _answer("clarify", check="place")
        self.local.side_effect = [_reply(first, usage={"total_tokens": 20}), _reply(second, usage={"total_tokens": 30})]
        row = await evaluation.evaluate(self.llm, "local", case, cascade=True)
        self.assertEqual(old, row["expected"])
        self.assertEqual("place", row["check"])
        self.assertEqual([first, second], [item["decision"] for item in row["rounds"]])
        self.assertEqual([20, 30], [item["usage"]["total_tokens"] for item in row["rounds"]])
        self.assertEqual(1, evaluation.metrics([row])["exact"])
        for label in ({"check": "source"}, {"lookup": "optional"}):
            self.assertEqual(0, evaluation.metrics([dict(row, expected=dict(old, **label))])["exact"])

    def test_reference_extension_is_only_a_format_filter(self):
        for name, fmt in (("參考.JpG", "jpeg"), ("圖.jpeg", "jpeg"), ("圖.webp", "webp"), ("圖.PNG", "png"),
                          ("圖.gif", None), ("jpg", None), ("圖.jpg.exe", None)):
            with self.subTest(name=name):
                self.assertEqual(fmt, intent.reference_encoding(name))



class SearchDocumentTests(unittest.TestCase):
    """只判斷這則文字是否要求查資料再做檔，實際搜尋和補答期限由入口控管。"""

    def test_weather_search_requires_a_place_before_work_starts(self):
        for text, fmt in (("抓今天天氣變化做成excel", "xlsx"), ("把今天天氣變化做成 Excel", "xlsx"),
                          ("查詢明天逐時降雨機率，並做成簡報", "pptx"), ("幫我做一份本週的天氣預報 PDF", "pdf"),
                          ("請先搜尋今天的氣溫，再整理成 Word", "docx")):
            with self.subTest(text=text):
                result = output_intent(text)
                self.assertEqual(fmt, result.fmt)
                self.assertTrue(result.needs_search)
                self.assertFalse(result.auto_search)
                self.assertTrue(result.needs_location)
                self.assertTrue(result.ambiguous)
                self.assertFalse(result.use_context)
                self.assertIn("地點", result.issue)
                self.assertEqual(OutputIntent(fmt, needs_search=True), output_intent(text + "\n地點：臺北市"))

    def test_lookup_and_file_request_in_one_message(self):
        for fmt, prompts in {
            "xlsx": ("幫我抓台北市今天的逐時天氣變化做成 Excel", "查詢台北市今天天氣，並製作成 Excel",
                     "幫我把今天台北市 08:00 到 12:00 的氣溫做成 Excel",
                     "幫我製作 Excel，請上網搜尋台北市氣象資料",
                     "請先搜尋台北市今天逐時天氣，再整理成 Excel", "做一份台北市今天逐時氣溫變化 Excel",
                     "請查一下美元兌日圓的匯率並做成試算表", "請做一份近期台積電股價變化 Excel"),
            "docx": ("請上網查詢阿里山的登山規定，整理成 Word", "請把今天的國際新聞做成 Word",
                     "做一份阿里山現行入園規定 Word"),
            "pdf": ("請搜尋博物館開館時間，再幫我製作 PDF", "幫我做一份最新美元匯率 PDF",
                    "請做一份海生館交通 PDF，請上網查詢班次", "幫我做一份鳴潮最新版本公告 PDF"),
            "pptx": ("幫我蒐集月球探測的資料，做五頁簡報", "把本週科技新聞整理成簡報",
                     "幫我做一份鳴潮最新版本簡報", "幫我把鳴潮最新版本做成簡報"),
        }.items():
            for text in prompts:
                with self.subTest(text=text):
                    self.assertEqual(OutputIntent(fmt, needs_search=True), output_intent(text))

    def test_general_topics_let_the_model_decide_without_requiring_a_search(self):
        for text, fmt in (
                ("幫我做一份鳴潮版本更新簡報", "pptx"), ("做一份介紹太陽系的簡報", "pptx"),
                ("幫我把鳴潮版本更新做成簡報", "pptx"), ("幫我做一份鳴潮 3.1 版本的 8 頁簡報", "pptx"),
                ("做一份 2026 年世界盃賽程 PDF", "pdf"),
                ("做一份介紹天氣的簡報", "pptx"), ("做一份今天的活動企劃書，存成 Word", "docx"),
                ("幫我做一份本週新聞稿 PDF", "pdf"), ("製作候鳥棲地比較 Excel", "xlsx"),
                ("製作一份關於再生能源的 Word", "docx"), ("做一份冷門樂器 PDF", "pdf")):
            with self.subTest(text=text):
                self.assertEqual(OutputIntent(fmt, auto_search=True), output_intent(text))

    def test_supplied_material_and_templates_grant_no_optional_search(self):
        for text in ("幫我製作 PDF，只用我提供的資料", "製作鳴潮版本簡報，只能依據原文",
                     "做一份鳴潮最新版本簡報，僅參考我的筆記", "做一份會議紀錄 Word", "製作一份履歷 PDF",
                     "幫我做一份客戶聯絡名單 PDF", "做一份公司內部規章 Word", "做一份家人病歷 PDF",
                     "做一份月收支 Excel", "製作餐費與住宿費明細 Excel",
                     "做一份私人行程表 Word", "幫我做一份含姓名和電話的試算表",
                     "請把內部簡訊做成 PDF", "幫我把 2026 年薪資明細做成簡報", "把 35 與 42 做成 Excel",
                     "幫我做一份支出 Excel，早餐五十元", "做一份試算表，甲 45、乙 88",
                     "製作 PDF，原文是大家午安", "請製作 Word，內容如下：只給朋友看", "製作 PDF，資料是甲和乙",
                     "製作 Word，照我貼的素材排版", "幫我做機密商務簡報", "幫我做一份僅供離線使用的 PDF",
                     "做一份 PDF，聯絡人 somebody@example.org", "製作 PDF，網址 https://example.org/",
                     "做一份 PDF\n第一行文字\n第二行文字", "做一份名片 Word 範本",
                     "做一份「鳴潮最新版本」簡報", "幫我把清單轉成 PDF", "把材料整理成 Word"):
            with self.subTest(text=text):
                intent = output_intent(text)
                self.assertIsNotNone(intent)
                self.assertFalse(intent.auto_search)
                self.assertFalse(intent.needs_search)

    def test_no_automatic_lookup_for_supplied_data_or_images(self):
        for text, fmt in (
                ("幫我把早餐 50 元、午餐 100 元做成 Excel", "xlsx"),
                ("請把今日台北市氣溫 14°C、降雨 30% 做成 Excel", "xlsx"),
                ("把我提供的數字做成 Excel：今日台積電股價 1200 元", "xlsx"),
                ("把今天的匯率 1:32.2 做成 Excel", "xlsx"),
                ("將今天天氣變化 20、24、25 做成 Excel", "xlsx"),
                ("幫我把今日台積電股價 1234 做成 PDF", "pdf"),
                ("幫我做一份天氣紀錄空白 Excel 表格", "xlsx"),
                ("畫一張今天台北下雨的插圖", "image"), ("幫我畫一張最新新聞的海報，輸出 JPG", "jpeg")):
            with self.subTest(text=text):
                self.assertEqual(OutputIntent(fmt), output_intent(text))

    def test_no_search_permission_for_discussion_or_ambiguous_orders(self):
        for text in ("教我怎麼抓今天的氣溫做成 Excel", "請搜尋台北市的天氣", "幫我搜尋 Excel 檔案",
                     "查詢今天新聞做成 PDF 會扣多少錢？", "請搜尋一張下雨的圖片", "搜尋貓咪，畫一張海報",
                     "請搜尋天氣，不要做成 Excel", "「查詢台北市天氣，整理成 Excel」",
                     "幫我做今天的天氣 Excel，不要上網查", "不用搜尋，幫我做一份今天新聞 PDF",
                     "請做一份今天的新聞 PDF，不聯網", "做一份太陽系簡報，不要上網",
                     "請製作鳴潮版本簡報，不要去網路上搜尋"):
            with self.subTest(text=text):
                self.assertIsNone(output_intent(text))
        for text in ("把剛剛查到的台北市天氣做成 Excel", "請搜尋上面提到的地點，整理成 Excel",
                     "查今天天氣做成 Excel 和 PDF", "抓今天天氣做成 Excel，加入公式", "請搜尋資料做成 Word"):
            with self.subTest(text=text):
                intent = output_intent(text)
                self.assertTrue(intent.ambiguous)
                self.assertFalse(intent.needs_location)
                self.assertFalse(intent.needs_search)
                self.assertFalse(intent.auto_search)

    def test_only_short_place_names_can_answer_the_location_question(self):
        for place in ("台北", "臺北市", "新北市板橋區", "桃園市中壢區", "高雄", "屏東縣恆春鎮", "台中市。",
                      "香港", "日本東京", "Taipei", "New Taipei City", " Tokyo "):
            with self.subTest(place=place):
                self.assertTrue(is_location_reply(place))
                self.assertEqual(OutputIntent("xlsx", needs_search=True),
                                 output_intent("抓今天天氣變化做成excel\n地點：" + place))
        for text in ("", "好的", "好啊", "謝謝", "不要了", "不用", "都可以", "取消", "喔", "明天", "我這裡", "附近",
                     "我在台北", "要哪個城市", "我想去台北市", "台北嗎？", "台北市可以嗎", "台北市，順便做 PDF",
                     "台北哪一區", "台北市新北市", "台北市有哪些區",
                     "天氣", "股市", "測試區", "台北\n幫我查", "台北<script>", "hi", "OK", "hello", "yes", "123"):
            with self.subTest(text=text):
                self.assertFalse(is_location_reply(text))


class LegacyIntentTests(unittest.TestCase):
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
            OutputIntent("docx", auto_search=True): ["幫我做一份活動企劃書，格式用 Word"],
            OutputIntent("docx"): ["請將這次活動流程表轉成 .docx"],
            OutputIntent("pdf", auto_search=True): ["幫我整理一份觀星清單 PDF", "幫我製作一份 ＰＤＦ 檔，介紹太陽系"],
            OutputIntent("pdf"): ["把如下內容整理成 PDF：開場、抽獎、閉幕",
                    "請製作一頁繁體中文 PDF，標題「海邊觀星清單」，列出三項並用短句解釋：紅光手電筒、保暖外套、星圖。白底深藍字。不要加連結。",
                    "做一份「Excel 入門」的 PDF", "幫我把行程整理成 PDF：早上去台北，下午去基隆"],
            OutputIntent("pptx", auto_search=True): ["幫我做五頁介紹太陽系的簡報", "製作 PPT 介紹木星", "請做三頁夏季活動投影片"],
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
        for text, fmt, auto in (("幫我把 CSV 名單轉成 Excel", "xlsx", False),
                                ("請做一份 PDF 介紹 CSV 格式", "pdf", True), ("請幫我做一份「EPUB 入門」的簡報", "pptx", False),
                                ("幫我畫一張標題是「JPG」的海報", "image", False), ("請製作一份 PDF，內容是 JPEG 格式", "pdf", False),
                                ("幫我做一張影片宣傳海報", "image", False), ("幫我畫一張貓，存成 .png", "image", False),
                                ("幫我製作一份關於 CSV 與 JSON 的 PPT", "pptx", True)):
            with self.subTest(text=text):
                self.assertEqual(OutputIntent(fmt, auto_search=auto), output_intent(text))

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
