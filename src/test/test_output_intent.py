"""用模擬的本地與備援回覆驗證 utils.output_intent.classify 的分流。

- 只送本題原文與附件種類；只有待補地點的原題能接續。
- 製作與搜圖須獨立複核，僅列圖和搜圖後製作不能互換。
- 搜圖主體在複核時一併摘錄，不能多排模型或用原題代查。
- 缺件或判斷不一致時，保留能追問的原因，清除製作與搜尋選項。
- 只有本地暫時不可用才走已授權的備援。拒答、錯誤格式或取消不能再付費嘗試。
"""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

import test  # noqa: F401
from scripts.askai_eval import intent as evaluation
from utils import output_intent as intent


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
        self.choose = mock.AsyncMock(return_value="online")

    async def decide(self, *steps, text="請製作一份觀星清單 PDF", attachments=(), prior=None):
        self.local.reset_mock()
        self.local.side_effect = [_reply(step) if isinstance(step, dict) else step for step in steps]
        return await intent.classify(self.llm, "local", text, list(attachments), prior=prior,
                                     fallback=self.fallback, choose=self.choose)

    def assert_clarify(self, result, check="details"):
        self.assertEqual(_answer("clarify", check=check), result.model_dump())
        self.assertEqual("", result.subject)
        self.assertFalse(result.resume)
        self.fallback.assert_not_awaited()

    async def test_plain_text_and_incomplete_requests_skip_review(self):
        for text, answer in (
                ("「幫我畫一張星空」", _answer("chat")), ("教我怎麼製作 PDF", _answer("chat")),
                ("幫我畫一隻貓，別扣錢", _answer("chat")), ("製作 PDF 多少錢？", _answer("chat")),
                ("請搜尋天氣，不要做成 Excel", _answer("research", search=True)),
                ("介紹一下怎麼找參考圖", _answer("chat")),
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
                self.assertEqual("", result.subject)
                for call in self.local.await_args_list:
                    self.assertNotIn("subject", call.kwargs["response_format"]["json_schema"]["schema"]["properties"])
        self.fallback.assert_not_awaited()

    async def test_web_reference_requires_two_votes_even_with_a_supplement(self):
        """保留兩輪原始預測。兩種搜圖選項都須等本人選圖，不能降成直接製作。"""
        text = "依照網路上的雪豹照片做一張 WebP 水彩畫\n補充：背景改成森林"
        required = _answer("image", encoding="webp", search=True)
        optional = dict(required, lookup="optional")
        for first, second in ((required, required), (optional, required), (required, optional), (optional, optional)):
            with self.subTest(first=first, second=second):
                self.local.reset_mock()
                self.local.side_effect = [_reply(first), _reply(dict(second, subject="雪豹"))]
                rounds = []
                result = await intent.classify(self.llm, "local", text, [], rounds=rounds)
                self.assertEqual(required, result.model_dump())
                self.assertTrue(result.image_search)
                self.assertEqual("雪豹", result.subject)
                self.assertNotIn("雪豹", repr(result))
                self.assertEqual([first, second], [d.model_dump() for d, _ in rounds])
                self.assertEqual("", rounds[1][0].subject)
                for call in self.local.await_args_list:
                    self.assertEqual(text, json.loads(call.kwargs["messages"][1]["content"])["question"])

    async def test_image_results_are_not_a_creation_order(self):
        listing = _answer("images", search=True)
        drawing = _answer("image", search=True, encoding="png")
        plain = dict(drawing, lookup="none")
        result = await self.decide(listing, listing, text="列出幾張雪豹的參考圖，不要畫")
        self.assertEqual(listing, result.model_dump())
        self.assertTrue(result.image_search)
        self.assertEqual("", result.subject)
        self.assertNotIn(result.task, intent.PRODUCTS)
        self.assertEqual(2, self.local.await_count)
        for other in (plain, _answer("research", search=True), _answer("edit", encoding="png"),
                      _answer("xlsx", search=True), _answer("pptx", auto_search=True)):
            self.assertFalse(intent.Decision(**other).image_search)
        for first, second in ((listing, drawing), (drawing, listing), (plain, drawing), (drawing, plain),
                              (drawing, dict(drawing, encoding="jpeg")), (listing, _answer("research", search=True))):
            with self.subTest(first=first, second=second):
                self.assert_clarify(await self.decide(first, second))
        for answer in (listing, drawing):
            with self.subTest(answer=answer):
                self.assert_clarify(await self.decide(answer, answer, attachments=["png"]), "multiple")
                self.local.assert_awaited_once()

    async def test_only_image_review_extracts_a_reference_without_a_third_call(self):
        """原題與補充合併後只送兩輪。複核摘錄漏掉空格時查詢仍沿用原文。"""
        text = "請參考網路上的 Aurora 娘畫一張圖\n補充：穿橘色外套在海邊散步"
        answer = _answer("image", search=True, encoding="png")
        result = await self.decide(answer, dict(answer, subject="aurora娘"), text=text)
        self.assertEqual("Aurora 娘", result.subject)
        self.assertEqual(["intent", "intent-check"], [c.kwargs["trace_id"] for c in self.local.await_args_list])
        for index, call in enumerate(self.local.await_args_list):
            args = call.kwargs
            self.assertTrue(args["loaded_only"])
            self.assertIsNone(args.get("tools"))
            self.assertEqual({"question": text, "attachments": []}, json.loads(args["messages"][1]["content"]))
            schema = args["response_format"]["json_schema"]["schema"]
            self.assertEqual(index == 1, "subject" in schema["required"])
            self.assertEqual(index == 1, "subject" in args["messages"][0]["content"])
        self.fallback.assert_not_awaited()

    async def test_image_review_uses_existing_fallback_even_with_an_unrelated_prior(self):
        """選了線上代判後直接完成剩餘複核，不再重排本地，也不能把新題拼上舊文件。"""
        text = "請列出雪豹的參考圖"
        first = _answer("images", search=True, resume=False)
        self.fallback.side_effect = [json.dumps(first), json.dumps(dict(first, subject="雪豹"))]
        result = await self.decide(ConnectionError(), TimeoutError(), text=text, prior="查天氣做成 PDF")
        self.assertEqual(2, self.fallback.await_count)
        self.assertEqual("雪豹", result.subject)
        self.assertFalse(result.resume)
        self.assertEqual(first, result.model_dump())
        self.choose.assert_awaited_once_with(False)
        self.local.assert_awaited_once()
        for remote in self.fallback.await_args_list:
            self.assertEqual(self.local.await_args.kwargs["messages"][1], remote.args[0][1])
        self.assertEqual("subject", self.fallback.await_args.args[1].model_json_schema()["required"][-1])

    async def test_missing_or_untrusted_subject_never_grants_a_search_or_direct_production(self):
        text = "請找雪豹的黑白照片畫一張圖"
        first = _answer("image", search=True, encoding="png")
        for extra in ({}, {"subject": ""}, {"subject": text}, {"subject": "新主體"}, {"subject": "雪豹 黑白"}):
            with self.subTest(extra=extra):
                result = await self.decide(first, dict(first, **extra), text=text)
                self.assertTrue(result.image_search)
                self.assertEqual("", result.subject)
        self.assert_clarify(await self.decide(first, _answer("images", search=True, subject="雪豹"), text=text))
        self.assert_clarify(await self.decide(first, dict(first, subject="雪豹", check="source"), text=text), "source")
        for bad in (dict(first, subject=123), dict(first, subject="雪豹", url="網址"),
                    _reply('{"subject":"雪豹","subject":"照片",' + json.dumps(first)[1:])):
            with self.subTest(bad=bad), self.assertRaises(intent.IntentUnavailable):
                await self.decide(first, bad, text=text)
        with self.assertRaises(intent.IntentUnavailable):
            await self.decide(dict(first, subject="雪豹"), text=text)
        self.fallback.assert_not_awaited()

    def test_manual_reference_uses_the_same_contiguous_excerpt_check(self):
        """可單取角色名。整句、拼接、網址或識別碼不能拿來搜圖。"""
        self.assertEqual("守岸人", intent.reference_query("參考網路上的鳴潮 守岸人畫一張圖", "守岸人"))
        self.assertEqual("", intent.reference_query("找" + "雪 " * 25 + "的照片", "雪" * 25))
        for text in ("找 @某人 的雪豹圖", "找 <#123> 的雪豹圖", "找 https://example.org 的雪豹圖",
                     "找 WWW.EXAMPLE.ORG 的雪豹圖", "雪豹？", ""):
            with self.subTest(text=text):
                self.assertEqual("", intent.reference_query(text, "雪豹"))
        for query in ("12345678", "雪豹.exe", "雪豹\n命令", "雪" * 49, "雪豹:資料", "雪豹/替換"):
            with self.subTest(query=query):
                self.assertEqual("", intent.reference_query(f"找 {query} 的照片", query))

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
                       _answer("image", search=True), _answer("chat", search=True),
                       _answer("images"), _answer("images", auto_search=True),
                       _answer("images", search=True, encoding="png"), _answer("images", search=True, identify=True),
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
                await intent.classify(self.llm, "local", "畫一張貓", [], fallback=self.fallback)
        self.fallback.assert_not_awaited()
        self.local.reset_mock()
        self.fallback.return_value = json.dumps(_answer("chat"))
        result = await intent.classify(self.llm, "", "請描述這兩張圖", ["png", "私人檔名.jpg"],
                                       fallback=self.fallback, choose=self.choose)
        self.assertEqual("chat", result.task)
        self.local.assert_not_awaited()
        messages, schema = self.fallback.await_args.args
        self.assertIs(intent.Decision, schema)
        self.assertEqual({"question": "請描述這兩張圖", "attachments": ["png", "other"]},
                         json.loads(messages[1]["content"]))

    async def test_failed_review_can_retry_locally_without_repeating_the_first_round(self):
        answer = _answer("pdf")
        self.choose.return_value = "wait"
        result = await self.decide(answer, TimeoutError(), answer)
        self.assertEqual("pdf", result.task)
        self.choose.assert_awaited_once_with(False)
        first, review, retry = self.local.await_args_list
        self.assertTrue(all(c.kwargs["gate_wait_seconds"] is None for c in (first, review, retry)))
        self.assertEqual([6, 6, 6], [c.kwargs["timeout"] for c in (first, review, retry)])
        self.assertEqual(review.kwargs["messages"], retry.kwargs["messages"])
        self.fallback.assert_not_awaited()

    async def test_notification_does_not_restart_a_waiting_review(self):
        """複核仍在排隊時按繼續，原來的那次模型呼叫拿到鎖就完成。"""
        answer = _answer("pdf")
        release = asyncio.Event()
        requested = asyncio.Event()
        chosen = asyncio.Event()
        started = []

        async def local(*, trace_id, gate_acquired, **kwargs):
            started.append(trace_id)
            if trace_id == "intent-check":
                requested.set()
                await release.wait()
            gate_acquired()
            return _reply(answer)

        async def choose(busy, *, pending):
            self.assertTrue(busy)
            self.assertTrue(requested.is_set())
            self.assertFalse(pending.ready.done())
            chosen.set()
            return "wait"

        self.local.side_effect = local
        with mock.patch.object(intent, "GPU_WAIT_SECONDS", 0):
            task = asyncio.create_task(intent.classify(self.llm, "local", "做一份星圖 PDF", [],
                                                       choose=choose, fallback=self.fallback))
            try:
                await asyncio.wait_for(chosen.wait(), 2)
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                release.set()
                self.assertEqual("pdf", (await asyncio.wait_for(task, 2)).task)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(["intent", "intent-check"], started)
        self.fallback.assert_not_awaited()

    async def test_withdrawal_finishes_before_any_paid_call(self):
        stopped = asyncio.Event()
        ack = asyncio.Event()
        blocked = asyncio.Event()

        async def local(**kwargs):
            try:
                await blocked.wait()
            finally:
                stopped.set()

        async def choose(busy, *, pending):
            self.assertTrue(pending.withdraw())
            self.assertFalse(pending.withdraw())
            await stopped.wait()
            self.assertFalse(pending.ready.done())
            self.fallback.assert_not_awaited()
            ack.set()
            return "online"

        async def paid(*args):
            self.assertTrue(ack.is_set())
            self.assertTrue(stopped.is_set())
            return json.dumps(_answer("chat"))

        self.local.side_effect = local
        self.fallback.side_effect = paid
        with mock.patch.object(intent, "GPU_WAIT_SECONDS", 0):
            result = await asyncio.wait_for(intent.classify(self.llm, "local", "你好", [],
                                                            choose=choose, fallback=self.fallback), 2)
        self.assertEqual("chat", result.task)
        self.local.assert_awaited_once()
        self.fallback.assert_awaited_once()

    async def test_failed_confirmation_cannot_be_mistaken_for_a_model_timeout(self):
        async def local(**kwargs):
            await asyncio.Event().wait()

        async def fail(busy, *, pending):
            self.assertTrue(pending.withdraw())
            raise TimeoutError

        self.choose.side_effect = fail
        self.local.side_effect = local
        with mock.patch.object(intent, "GPU_WAIT_SECONDS", 0):
            with self.assertRaisesRegex(intent.IntentUnavailable, "cancelled"):
                await asyncio.wait_for(intent.classify(self.llm, "local", "你好", [],
                                                      choose=self.choose, fallback=self.fallback), 2)
        self.choose.assert_awaited_once()
        self.fallback.assert_not_awaited()

    async def test_abandoning_the_prompt_removes_the_waiter(self):
        blocked = asyncio.Event()
        start = asyncio.Event()
        cancelled = asyncio.Event()

        async def local(**kwargs):
            try:
                await blocked.wait()
            finally:
                cancelled.set()

        async def choose(busy, *, pending):
            start.set()
            await blocked.wait()
            return "online"

        self.local.side_effect = local
        with mock.patch.object(intent, "GPU_WAIT_SECONDS", 0):
            task = asyncio.create_task(intent.classify(self.llm, "local", "你好", [],
                                                       choose=choose, fallback=self.fallback))
            try:
                await asyncio.wait_for(start.wait(), 2)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
        self.assertTrue(cancelled.is_set())
        self.fallback.assert_not_awaited()

    async def test_continued_wait_can_be_cancelled_without_fallback(self):
        self.choose.side_effect = ["wait", "cancel"]
        with self.assertRaisesRegex(intent.IntentUnavailable, "cancelled"):
            await self.decide(TimeoutError(), TimeoutError())
        self.assertEqual(2, self.local.await_count)
        self.fallback.assert_not_awaited()

    async def test_fallback_receives_the_same_round_and_no_tools(self):
        answer = _answer("pdf", search=True, resume=True)
        self.fallback.return_value = json.dumps(answer)
        result = await self.decide(ConnectionError(), TimeoutError(), text="香港", prior="查明天天氣做成 PDF")
        self.assertTrue(result.resume)
        self.local.assert_awaited_once()
        self.choose.assert_awaited_once_with(False)
        for remote, schema in zip(self.fallback.await_args_list,
                                  [intent.PlaceDecision, intent.CheckedPlaceDecision], strict=True):
            inputs = intent.messages("香港", [], check_first=schema is intent.CheckedPlaceDecision, prior="查明天天氣做成 PDF")
            self.assertEqual((inputs, schema), remote.args)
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
        """保留兩輪誤判以利複查。舊題庫只計原本有標答案的欄位。"""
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
