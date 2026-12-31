"""AI 日記的排程判斷（llm/ambient/ambient_diary._tick）與發出去的日記文字。

守的底線：
  - 排定時刻沒到不寫，回傳今天的時刻
  - 時刻到了（10 分鐘內）寫一篇、同一天不再寫、回傳明天的時刻
  - 醒來已超過那 10 分鐘（例如重啟錯過）就當錯過、等明天，不補寫、也不會一天兩篇
  - 發出去的日記：模型照抄逐字稿裡的「名字#尾碼」（含 bot 自己的）只留名字；先換字形才拿錨點

不連 Discord、不叫模型：排程那邊寫日記的函式換成計數器；日記文字那邊模型與頻道都是假的。
"""
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.ambient import ambient_diary as diary  # noqa: E402
from llm.client.gpu_gate import Priority, current_priority, gpu_priority  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402


class DiaryTickTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.written = 0

        async def fake_reflection(bot):
            self.written += 1

        for target, value in (("run_daily_reflection", fake_reflection),
                              ("_SETTINGS", SimpleNamespace(schedule_hour=23, schedule_minute=30))):
            p = mock.patch.object(diary, target, value)
            p.start()
            self.addCleanup(p.stop)
        diary._ran_on = None
        self.addCleanup(setattr, diary, "_ran_on", None)
        self.bot = object()

    @staticmethod
    def at(hour, minute=0, second=0, day=14):
        return datetime(2026, 10, day, hour, minute, second, tzinfo=APP_TZ)

    async def test_writes_once_when_the_time_arrives(self):
        self.assertEqual(self.at(23, 30), await diary._tick(self.bot, self.at(22)))
        self.assertEqual(0, self.written)
        self.assertEqual(self.at(23, 30, day=15), await diary._tick(self.bot, self.at(23, 30, 5)))
        self.assertEqual(1, self.written)
        await diary._tick(self.bot, self.at(23, 35))
        self.assertEqual(1, self.written, "同一天不寫第二篇")
        await diary._tick(self.bot, self.at(23, 30, 1, day=15))
        self.assertEqual(2, self.written)

    async def test_waking_up_too_late_waits_for_tomorrow(self):
        self.assertEqual(self.at(23, 30, day=15), await diary._tick(self.bot, self.at(23, 50)))
        self.assertEqual(0, self.written, "重啟錯過排定時刻就不補寫")

    async def test_scheduled_diary_does_not_inherit_interactive_priority(self):
        with gpu_priority(Priority.DIRECT), mock.patch.object(diary, "run_daily_reflection") as write:
            write.side_effect = lambda bot: self.assertEqual(current_priority(), Priority.BACKGROUND)
            await diary._tick(self.bot, self.at(23, 30))
            write.assert_awaited_once()
            self.assertEqual(current_priority(), Priority.DIRECT)


class DiaryTextTests(unittest.IsolatedAsyncioTestCase):
    async def test_copied_anchors_keep_only_the_name(self):
        from llm.preprocess import person_anchor
        self.enterContext(mock.patch.object(person_anchor, "_extended", {}))   # 別的測試的撞號名單不帶進來
        posted = []

        async def send(content, **kwargs):
            posted.append(content)

        guild = SimpleNamespace(members=[SimpleNamespace(id=12341111, display_name="阿明", name="ming"),
                                         SimpleNamespace(id=12343333, display_name="這位", name="zw")],
                                me=SimpleNamespace(id=12345848, display_name="琇紫", name="Violette"))
        channel = SimpleNamespace(guild=guild, send=send)
        llm = SimpleNamespace(
            resolve_request_model=lambda model: "主模型", resolve_ambient_model=lambda: None,
            generate_reply=mock.AsyncMock(return_value=SimpleNamespace(
                reply="今天阿明#1111 一直講話，琇紫#5848 只好陪他，这位#3333 跟工單 #2222 沒人管", error_kind=None,
                prompt_record_log="")))
        settings = SimpleNamespace(enabled=True, diary_channel_config_key="diary", source_channel_config_key="source",
                                   model=None, think=None, debug_log=False, max_diary_chars=2000)
        for target, value in (("_SETTINGS", settings),
                              ("ChannelConfig", SimpleNamespace(DEFAULT_ID=0, load_config=lambda caller=None: {"diary": 123})),
                              ("_get_llm", lambda: llm), ("_load_diary_prompt", lambda model: "system"),
                              # 換字形只換「这」：模型把繁體名字寫成簡體再照抄尾碼，先換字形才對得上名單裡的原名
                              ("model_text", lambda text, *, feature: text.replace("这", "這"))):
            self.enterContext(mock.patch.object(diary, target, value))
        bot = SimpleNamespace(user=None, get_channel=lambda cid: channel if cid == 123 else None)
        # 尾碼是 id 的末四碼；「工單 #2222」對不到任何人，要原樣留著
        result = await diary.run_daily_reflection(bot)
        self.assertEqual(["今天阿明 一直講話，琇紫 只好陪他，這位 跟工單 #2222 沒人管"], posted)
        self.assertEqual(posted[0], result, "回傳的是發出去的那份")
