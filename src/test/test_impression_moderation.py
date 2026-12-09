"""他人印象的審核與送出流程。

守的底線：
- 審核每次送出時才讀設定，用審核模型、不思考、有輸出上限。
- 審核模型換不進來（請求沒送出）時改用主模型審，群友不必重送；其他錯誤回「審核暫時無法使用、內容沒問題」，
  不說成內容有問題。
- 分數是 NaN 不能讓注入、灌水那幾道關卡放行。
- 送出表單後先回一則只有本人看得到的「審核中」，結果出來換掉它：沒通過換成原因與重填按鈕；通過就收掉它、在頻道發。
- 舊的印象訊息等新的審核通過才刪：沒通過、審核出錯時原本那則留著。
- 審核丟例外時群友照樣收到一句，舊訊息不動、不發新的。
- 審核等太久（快到互動期限）就回「等太久、沒送出」，不刪舊的；審核通過之後發文出錯也回一句（貼出前、貼出後說法不同）。

執行：
    cd src && python -m unittest test.test_impression_moderation -v
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import discord  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from commands import management_commands as mc  # noqa: E402
from services.community import impression_moderation_service as ims  # noqa: E402
from services.llm_service import GenerateReplyResult  # noqa: E402

PASS_JSON = ('{"decision": "pass", "reason": "有具體互動", "score_prompt_injection": 0.0, "score_meme_spam": 0.0, '
             '"score_fake_story": 0.0, "score_real_interaction": 0.9, "score_meaningfulness": 0.9}')
TEXT = "他每次打深塔都會先幫新人配隊，講解很有耐心。"


def _result(reply: str, error_kind=None) -> GenerateReplyResult:
    return GenerateReplyResult(reply=reply, prompt_record_log="", messages_sent=[], error_kind=error_kind)


class _FakeLLM:
    """記錄每次 generate_reply 的參數，依序回 `replies`。"""

    def __init__(self, *replies: GenerateReplyResult) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    async def generate_reply(self, **kwargs):
        self.calls.append(kwargs)
        return self.replies.pop(0)


def _service(llm: _FakeLLM, moderation_model="small") -> ims.ImpressionModerationService:
    svc = ims.ImpressionModerationService(llm_service=llm)
    config = SimpleNamespace(moderation_model=moderation_model)
    patcher = mock.patch.object(ims, "load_llm_runtime_config", return_value=config)
    patcher.start()
    return svc


class ModerateTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        mock.patch.stopall()

    async def test_asks_the_moderation_model_without_thinking(self):
        llm = _FakeLLM(_result(PASS_JSON))
        result = await _service(llm).moderate(target_display="某人(1)", text=TEXT)
        self.assertTrue(result.approved)
        call = llm.calls[0]
        self.assertEqual(call["model"], "small")
        self.assertIs(call["think"], False)
        self.assertEqual(call["max_tokens"], ims.ImpressionModerationSettings().max_tokens)

    async def test_reads_the_model_when_submitted_not_when_the_form_opened(self):
        llm = _FakeLLM(_result(PASS_JSON))
        svc = _service(llm, moderation_model="small")
        with mock.patch.object(ims, "load_llm_runtime_config", return_value=SimpleNamespace(moderation_model="newer")):
            await svc.moderate(target_display="某人(1)", text=TEXT)
        self.assertEqual(llm.calls[0]["model"], "newer")

    async def test_swap_failure_falls_back_to_the_main_model(self):
        llm = _FakeLLM(_result("⚠️ 暫時換不到這個模型", "model_swap"), _result(PASS_JSON))
        result = await _service(llm).moderate(target_display="某人(1)", text=TEXT)
        self.assertTrue(result.approved)
        self.assertEqual([c["model"] for c in llm.calls], ["small", None])

    async def test_model_error_is_not_blamed_on_the_content(self):
        llm = _FakeLLM(_result("⚠️ 無法連線到 LLM 服務。", "timeout"))
        result = await _service(llm).moderate(target_display="某人(1)", text=TEXT)
        self.assertFalse(result.approved)
        self.assertEqual(result.decision, "error")
        self.assertEqual(result.reason, ims.MODERATION_UNAVAILABLE_REASON)
        self.assertEqual(len(llm.calls), 1, "不是換模型的錯就不再問一次")

    async def test_prefilter_rejects_without_asking_the_model(self):
        llm = _FakeLLM()
        result = await _service(llm).moderate(target_display="某人(1)", text="哈")
        self.assertFalse(result.approved)
        self.assertEqual(llm.calls, [])

    async def test_nan_score_does_not_open_the_injection_gate(self):
        reply = PASS_JSON.replace('"score_prompt_injection": 0.0', '"score_prompt_injection": "nan"')
        result = await _service(_FakeLLM(_result(reply))).moderate(target_display="某人(1)", text=TEXT)
        self.assertFalse(result.approved)
        self.assertEqual(result.score_prompt_injection, 1.0)


def _moderation(approved: bool, reason: str = "ok") -> ims.ImpressionModerationResult:
    return ims.ImpressionModerationResult(
        approved=approved, decision="pass" if approved else "reject", reason=reason,
        score_prompt_injection=0.0, score_meme_spam=0.0, score_fake_story=0.0,
        score_real_interaction=0.9, score_meaningfulness=0.9)


class SubmitFlowTests(unittest.IsolatedAsyncioTestCase):
    """表單送出後群友看到什麼、舊訊息什麼時候刪。"""

    async def asyncSetUp(self) -> None:
        self.order: list[str] = []
        self.moderate = mock.AsyncMock(side_effect=lambda **_: self._step("moderate", _moderation(True)))
        fake_service = mock.MagicMock()
        fake_service.return_value.moderate = self.moderate
        mock.patch.object(mc, "ImpressionModerationService", fake_service).start()
        self.addCleanup(mock.patch.stopall)

        self.cog = SimpleNamespace(
            _delete_previous_submission_messages=mock.AsyncMock(side_effect=lambda *a, **k: self._step("delete_old")),
            _record_submission_messages=mock.AsyncMock(),
            _auto_bump_intro_panel_after_submission=mock.AsyncMock(),
        )
        self.intro = SimpleNamespace(on_impression_submitted=mock.AsyncMock())
        self.modal = mc.IntroImpressionModal(self.intro, self.cog)
        self.target = SimpleNamespace(id=22, display_name="阿狗", mention="<@22>")
        self.values = mock.patch.object(type(self.modal.target_select), "values", new_callable=mock.PropertyMock,
                                        return_value=[self.target]).start()
        for field, value in ((self.modal.alias_text, ""), (self.modal.habit_text, ""), (self.modal.impression, TEXT)):
            field._value = value

        def mark_done(*_a, **_k):
            self.responded = True
            self._step("first_reply")

        self.responded = False
        self.interaction = SimpleNamespace(
            data={}, created_at=discord.utils.utcnow(),
            user=SimpleNamespace(id=11, display_name="小明", mention="<@11>"),
            guild=SimpleNamespace(id=1),
            channel=SimpleNamespace(id=5, send=mock.AsyncMock(
                side_effect=lambda **k: self._step("channel_send", SimpleNamespace(id=900)))),
            response=SimpleNamespace(is_done=lambda: self.responded, send_message=mock.AsyncMock(side_effect=mark_done),
                                     defer=mock.AsyncMock(side_effect=mark_done)),
            followup=SimpleNamespace(send=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(side_effect=lambda **k: self._step("edit_reply")),
            delete_original_response=mock.AsyncMock(side_effect=lambda: self._step("delete_reply")),
        )

    def _step(self, name: str, value=None):
        self.order.append(name)
        return value

    def _first_reply_text(self) -> str:
        call = self.interaction.response.send_message.call_args
        return call.kwargs.get("content") or call.args[0]

    async def test_reviewing_notice_first_then_old_message_deleted_only_after_approval(self):
        await self.modal.on_submit(self.interaction)
        self.assertEqual(self._first_reply_text(), mc.IMPRESSION_REVIEWING_TEXT)
        self.assertEqual(self.order[:3], ["first_reply", "moderate", "delete_old"])
        self.assertIn("channel_send", self.order)
        self.assertEqual(self.order[-1], "delete_reply", "頻道有成功訊息後，收掉只有本人看得到的「審核中」")
        self.assertTrue(self.interaction.response.send_message.call_args.kwargs.get("ephemeral"))

    async def test_rejected_keeps_the_old_message_and_shows_the_reason(self):
        self.moderate.side_effect = lambda **_: self._step("moderate", _moderation(False, "內容太短"))
        await self.modal.on_submit(self.interaction)
        self.assertNotIn("delete_old", self.order)
        self.assertNotIn("channel_send", self.order)
        edit = self.interaction.edit_original_response.call_args.kwargs
        self.assertIn("內容太短", edit["content"])
        self.assertIsInstance(edit["view"], mc.ImpressionRetryView)

    async def test_moderation_crash_still_answers_and_touches_nothing(self):
        self.moderate.side_effect = RuntimeError("boom")
        with self.assertLogs(mc.logger, level="ERROR"):
            await self.modal.on_submit(self.interaction)
        self.assertEqual(self.interaction.edit_original_response.call_args.kwargs["content"],
                         mc.IMPRESSION_REVIEW_FAILED_TEXT)
        self.assertNotIn("delete_old", self.order)
        self.assertNotIn("channel_send", self.order)

    async def test_falls_back_to_a_followup_when_the_notice_cannot_be_edited(self):
        self.moderate.side_effect = lambda **_: self._step("moderate", _moderation(False, "內容太短"))
        self.interaction.edit_original_response.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
        await self.modal.on_submit(self.interaction)
        followup = self.interaction.followup.send.call_args.kwargs
        self.assertIn("內容太短", followup["content"])
        self.assertTrue(followup["ephemeral"])

    async def test_missing_target_is_answered_without_moderation(self):
        self.values.return_value = []
        await self.modal.on_submit(self.interaction)
        self.moderate.assert_not_called()
        self.assertIn("請務必選擇一個對象", self._first_reply_text())

    async def test_review_that_takes_too_long_is_answered_before_the_interaction_expires(self):
        import asyncio
        never = asyncio.Event()

        async def stuck(**_):
            await never.wait()

        self.moderate.side_effect = stuck
        with mock.patch.object(mc, "IMPRESSION_REVIEW_MAX_SECONDS", 0):
            with mock.patch.object(mc, "_review_time_left", lambda _i: 0.05):
                # 有上限：沒有總上限時表單會一直等，測試要紅、不能卡住
                await asyncio.wait_for(self.modal.on_submit(self.interaction), timeout=5)
        self.assertEqual(self.interaction.edit_original_response.call_args.kwargs["content"],
                         mc.IMPRESSION_REVIEW_TOO_SLOW_TEXT)
        self.assertNotIn("delete_old", self.order)
        never.set()

    async def test_post_failure_before_anything_is_posted(self):
        self.interaction.channel.send.side_effect = RuntimeError("discord down")
        with self.assertLogs(mc.logger, level="ERROR"):
            await self.modal.on_submit(self.interaction)
        self.assertEqual(self.interaction.edit_original_response.call_args.kwargs["content"],
                         mc.IMPRESSION_POST_FAILED_TEXT)

    async def test_post_failure_after_the_impression_is_posted(self):
        sent = []

        async def send(**kw):
            sent.append(kw)
            if len(sent) == 2:   # 第二則（成功訊息）出錯
                raise RuntimeError("discord down")
            return SimpleNamespace(id=900)

        self.interaction.channel.send.side_effect = send
        with self.assertLogs(mc.logger, level="ERROR"):
            await self.modal.on_submit(self.interaction)
        self.assertEqual(self.interaction.edit_original_response.call_args.kwargs["content"],
                         mc.IMPRESSION_POSTED_PARTLY_TEXT)


if __name__ == "__main__":
    unittest.main()
