"""夜間資料庫（`llm/ambient/ambient_knowledge.py`）：白天比對與收候選，晚上、早上交給 Hermes 查再由程式驗證。

守的底線：
  - 群友名字不會變成詞：比對、收候選、寫進去的字、早上事件的人物都擋（含暱稱）
  - 排除的頻道、私人討論串不收；送出前重讀原文，已刪的、別的伺服器的不送，也不帶提及與 Discord id
  - 可不可信只看程式驗證（佐證還在、引文對得上）；公開名詞要兩個網站、群內用語要兩個人才升級
  - 取得鎖後照當下的供應商與模型跑完整輪，向同一家查預算和記帳。今天的錢用完，沒查的詞留到下一晚
  - 照跑不寫做完 3 晚才開寫入，之前只記執行紀錄；手寫的詞不動，群主退回馬上生效
  - 夜間的搜尋（重搜摘要、早上的新聞、本地補寫）請 search-mcp 查、不帶號碼牌；這次沒查成（search-mcp 沒回，或它回了
    但 SearXNG 壞了）不能當成查過了、沒有：那一項不寫、不標查過。只有一部分引擎沒回應、或正常查到 0 筆算查過

同檔另有白天比對的字界、帶條目的預算與排序、時間軸、JSON 取法、早上那輪、排程、本地補寫與同題試跑。
資料庫、Hermes、用量帳、網頁都是替身，工作說明讀 repo 裡那份。
"""
import asyncio
import json
import logging
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.ambient import ambient_knowledge as ak  # noqa: E402
from llm.client.gpu_gate import Priority, current_priority, gpu_priority  # noqa: E402
from llm.storage.knowledge_store import Event, KnowledgeStoreError, Published  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402
from test import assert_only_in_debug  # noqa: E402

NOW = datetime(2026, 11, 26, 15, 0, tzinfo=APP_TZ)
TODAY = NOW.date()


def entry(term_id, term, *, aliases=(), full_match=False, sense_id=None, meaning="原意", usage="", category="meme",
          first_seen=None, event_date=None, active_from=None, active_to=None):
    return Published(term_id=term_id, term=term, full_match=full_match, aliases=tuple(aliases),
                     sense_id=sense_id or term_id * 10, meaning=meaning, group_usage=usage, category=category,
                     first_seen=first_seen, event_date=event_date, active_from=active_from, active_to=active_to)


class MatchTests(unittest.TestCase):
    """白天比對：群友這句提到哪幾個詞、每個詞帶哪一條詞義、那一行怎麼寫。"""

    def test_long_chinese_terms_match_anywhere(self):
        index = ak.KnowledgeIndex([entry(1, "何意味兒")])
        self.assertEqual(["何意味兒"], [m.term for m in index.match("這波是標準的何意味兒吧", on=TODAY)])

    def test_short_chinese_terms_need_boundaries_or_another_spelling(self):
        index = ak.KnowledgeIndex([entry(1, "老黃", aliases=("黃仁勳",))])
        self.assertEqual([], index.match("我老黃牛一頭", on=TODAY), "兩個字夾在中文裡不算")
        self.assertEqual(["老黃"], [m.term for m in index.match("你看，老黃！又漲了", on=TODAY)])
        self.assertEqual([], index.match("老黃又來了", on=TODAY), "前後都要是字界：句首是、後面接中文不是")
        self.assertEqual(["老黃"], [m.term for m in index.match("老黃！又來了", on=TODAY)], "句首加標點")
        self.assertEqual(["老黃"], [m.term for m in index.match("黃仁勳說的老黃牛", on=TODAY)], "長的寫法自己就算")
        short_pair = ak.KnowledgeIndex([entry(2, "老黃", aliases=("黃董",))])
        self.assertEqual([], short_pair.match("老黃牛跑了", on=TODAY))
        self.assertEqual(["老黃"], [m.term for m in short_pair.match("老黃跟黃董都說", on=TODAY)],
                         "兩個短的寫法都在這句：算")

    def test_ascii_terms_need_whole_words_and_full_match_is_strict(self):
        index = ak.KnowledgeIndex([entry(1, "AI"), entry(2, "大模型時代", full_match=True)])
        self.assertEqual([], index.match("pain killer", on=TODAY))
        long_ascii = ak.KnowledgeIndex([entry(3, "Jensen")])
        self.assertEqual([], long_ascii.match("Jensenism 是什麼", on=TODAY), "英數的詞不管多長都要整個字")
        self.assertEqual(["Jensen"], [m.term for m in long_ascii.match("Jensen 又上台", on=TODAY)])
        self.assertEqual(["AI"], [m.term for m in index.match("這個 ai 好強", on=TODAY)], "不分大小寫")
        self.assertEqual([], index.match("新的大模型時代來了", on=TODAY), "設了完整比對：前後要是字界")
        self.assertEqual(["大模型時代"], [m.term for m in index.match("「大模型時代」來了", on=TODAY)])

    def test_spellings_that_differ_only_in_case_count_as_one(self):
        """比對不分大小寫：只差大小寫的別名會一起中，不能當成「別的寫法也出現」來放寬字界。"""
        index = ak.KnowledgeIndex([entry(1, "PY", aliases=("py", "Py"))])
        self.assertEqual([], index.match("我最近在學 python", on=TODAY), "python 不算提到 py")
        self.assertEqual([], index.match("PYTHON 好難", on=TODAY))
        self.assertEqual(["PY"], [m.term for m in index.match("這個 py 交易很怪", on=TODAY)])

    def test_member_names_are_not_terms(self):
        index = ak.KnowledgeIndex([entry(1, "老黃", aliases=("黃仁勳",))])
        self.assertEqual([], index.match("老黃，你今天上線嗎", on=TODAY, member_parts=["老黃"]),
                         "群友叫老黃：那個寫法不算")
        self.assertEqual(["老黃"], [m.term for m in index.match("黃仁勳又漲", on=TODAY, member_parts=["老黃"])])

    def test_a_one_character_spelling_does_not_count_on_its_own(self):
        """別名只有一個字（諧音數字裡的一個數字）到處都會碰到：自己不算，詞本身或別的寫法也在這句才算。"""
        index = ak.KnowledgeIndex([entry(1, "484", aliases=("4",))])
        for text in ("現在4點", "抽到4星", "我抽了 4 次", "1/4"):
            self.assertEqual([], index.match(text, on=TODAY), text)
        self.assertEqual([], index.match("我花了 14840 元", on=TODAY),
                         "「4」包在「484」裡：長的出現時它一定跟著出現，不算兩種寫法都在")
        self.assertEqual(["484"], [m.term for m in index.match("484 啦", on=TODAY)], "詞本身照舊")
        pair = ak.KnowledgeIndex([entry(2, "老黃", aliases=("黃", "仁勳"))])
        self.assertEqual([], pair.match("老黃牛跟黃", on=TODAY), "「黃」包在「老黃」裡")
        self.assertEqual(["老黃"], [m.term for m in pair.match("仁勳哥也叫黃", on=TODAY)],
                         "不相干的兩種寫法都在這句：照舊算")

    def test_the_spelling_being_asked_about_needs_no_boundary(self):
        """`asked` 是這句在問的詞：寫法正好是它就算碰到；只是開頭一樣的不算，群友名字的寫法照舊先濾掉。"""
        index = ak.KnowledgeIndex([entry(1, "翻模"), entry(2, "老黃", aliases=("黃仁勳",)),
                                   entry(3, "MyGO大全", full_match=True)])
        self.assertEqual([], index.match("翻模是什麼", on=TODAY), "沒說在問它：兩個字照字界")
        self.assertEqual(["翻模"], [m.term for m in index.match("翻模是什麼", on=TODAY, asked=["翻模"])])
        self.assertEqual([], index.match("mygo大全是什麼", on=TODAY), "要完整比對的詞後面緊接別的字")
        self.assertEqual(["MyGO大全"], [m.term for m in index.match("mygo大全是什麼", on=TODAY, asked=["MYGO大全"])],
                         "不分大小寫；要完整比對的詞被問到也算")
        self.assertEqual([], index.match("老黃牛是什麼", on=TODAY, asked=["老黃牛"]), "問的是別的詞")
        self.assertEqual([], index.match("老黃是誰", on=TODAY, asked=["老黃"], member_parts=["老黃"]),
                         "群友叫老黃：被問到也不算")

    def test_one_match_per_term_in_order_of_appearance(self):
        # 不限條數：帶幾條由 `knowledge_lines` 的總字數決定
        index = ak.KnowledgeIndex([entry(i, f"梗詞{i}號") for i in range(1, 8)])
        text = "".join(f"梗詞{i}號 " for i in (7, 3, 1, 5, 2, 6, 4)) + "梗詞3號"
        self.assertEqual([f"梗詞{i}號" for i in (7, 3, 1, 5, 2, 6, 4)], [m.term for m in index.match(text, on=TODAY)])

    def test_the_sense_is_picked_by_date(self):
        old = entry(1, "深塔", sense_id=11, meaning="舊版", active_from=date(2026, 1, 1), active_to=date(2026, 6, 30))
        new = entry(1, "深塔", sense_id=12, meaning="新版", active_from=date(2026, 7, 1))
        index = ak.KnowledgeIndex([old, new])
        self.assertEqual("新版", index.match("「深塔」怎麼打", on=TODAY)[0].entry.meaning)
        self.assertEqual("舊版", index.match("「深塔」怎麼打", on=date(2026, 3, 1))[0].entry.meaning)
        gone = ak.KnowledgeIndex([entry(1, "深塔", sense_id=11, meaning="去年", event_date=date(2025, 5, 1),
                                        active_to=date(2025, 6, 1)),
                                  entry(1, "深塔", sense_id=12, meaning="今年", event_date=date(2026, 5, 1),
                                        active_to=date(2026, 6, 1))])
        self.assertEqual("今年", gone.match("深塔", on=TODAY)[0].entry.meaning, "都不在活躍期：用最近的")

    def test_lines_have_the_category_date_and_are_cut_with_the_head_counted(self):
        news = ak.Match("輝達財報", "輝達財報", entry(1, "輝達財報", category="news", event_date=date(2026, 11, 25),
                                                     meaning="說" * 300))
        head = "輝達財報（新聞，2026-11-25）："
        line = ak.line_for(news, today=TODAY, limit=40)
        self.assertEqual(head + "說" * (40 - len(head) - 1) + "…", line)
        self.assertEqual(40, len(line), "上限連開頭一起算")
        self.assertEqual(ak._base_settings().inject_line_chars, len(ak.line_for(news, today=TODAY)), "沒給照設定")

    def test_the_meaning_comes_first_and_the_group_usage_follows(self):
        """用法寫歪（某一次聊天的事）時解釋也不會被蓋掉；字數不夠時截的是後面的用法。"""
        meme = ak.Match("何意味", "何意味", entry(1, "何意味", category="meme", first_seen=date(2026, 11, 20),
                                               usage="拿來吐槽看不懂的操作", meaning="網路用語，表示看不懂"))
        self.assertEqual("何意味（梗，群裡 2026-11 起）：網路用語，表示看不懂。群裡的用法：拿來吐槽看不懂的操作",
                         ak.line_for(meme, today=TODAY))
        short = ak.line_for(meme, today=TODAY, limit=33)
        self.assertTrue(short.startswith("何意味（梗，群裡 2026-11 起）：網路用語，表示看不懂"), short)
        self.assertNotIn("吐槽", short)
        only_usage = ak.Match("何意味", "何意味", entry(1, "何意味", usage="拿來吐槽", meaning=""))
        self.assertEqual("何意味（梗）：群裡的用法：拿來吐槽", ak.line_for(only_usage, today=TODAY))
        # 解釋自己有收尾的標點就不再補句號
        self.assertEqual("沒有句號。群裡的用法：用法", ak.gist("沒有句號", "用法"))
        self.assertEqual("meaning ends.群裡的用法：usage", ak.gist("meaning ends.", "usage"))
        self.assertEqual("結尾…群裡的用法：用法", ak.gist("結尾…", " 用法\n"))
        self.assertEqual("只有解釋", ak.gist("只有解釋", ""))


class _Store:
    """假的 KnowledgeStore：fail 時讀發布清單、讀那段日期的事件都丟錯；asked 記下時間軸查了哪段日期、哪些人物。"""

    def __init__(self):
        self.published = [entry(1, "何意味兒", meaning="吐槽")]
        self.entity_list = [(5, "黃仁勳", ("Jensen",))]
        self.reads = 0
        self.fail = False
        self.span_events = []
        self.person_events = []
        self.asked = []

    def trusted_published(self):
        self.reads += 1
        if self.fail:
            raise KnowledgeStoreError("down")
        return list(self.published)

    def entities(self):
        return list(self.entity_list)

    def events_between(self, start, end):
        self.asked.append(("between", start, end))
        if self.fail:
            raise KnowledgeStoreError("down")
        return list(self.span_events)

    def events_for_entities(self, ids, limit=5):
        self.asked.append(("people", tuple(ids)))
        return list(self.person_events)


class CacheAndSwitchTests(unittest.IsolatedAsyncioTestCase):
    """發布清單的快取（過期重讀、讀不到留舊的、退回馬上生效）、開關，以及時間軸與時間詞。"""

    def setUp(self):
        self.now = [0.0]
        self.store = _Store()
        self.cache = ak.KnowledgeCache(self.store, ttl_seconds=900, clock=lambda: self.now[0])
        self.switch = SimpleNamespace(knowledge_inject_mode="on", knowledge_mode="off")
        self.enterContext(mock.patch.object(ak, "switches", SimpleNamespace(current=lambda: self.switch)))

    async def test_lines_come_from_the_cached_index(self):
        self.assertEqual(["何意味兒（梗）：吐槽"], await ak.knowledge_lines("真的何意味兒", now=NOW, cache=self.cache))
        await ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache)
        self.assertEqual(1, self.store.reads, "沒過期不重讀")
        self.now[0] = 1000
        self.store.fail = True
        with self.assertLogs(ak.logger, "WARNING"):
            self.assertEqual(["何意味兒（梗）：吐槽"], await ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache),
                             "讀不到留著舊的")
        self.assertIsNone(await ak.knowledge_lines("沒有的詞", now=NOW, cache=self.cache))

    async def test_the_shared_cache_reloads_after_a_revert_and_reports_its_size(self):
        """主控台退回後叫 `invalidate`：沒過期也要在下一則重讀；狀態面板讀 `snapshot`、不碰資料庫。"""
        self.now[0] = 5.0
        with mock.patch.object(ak, "_CACHE", None):
            self.assertEqual(ak.CacheState(0, None), ak.snapshot())
            ak.invalidate([10])                               # 還沒建也不出錯
            with mock.patch.object(ak, "_CACHE", self.cache):
                await ak.knowledge_lines("何意味兒", now=NOW)
                self.assertEqual(ak.CacheState(1, 5.0), ak.snapshot())
                self.store.published = []
                await ak.knowledge_lines("何意味兒", now=NOW)
                self.assertEqual(1, self.store.reads)
                ak.invalidate()
                self.assertEqual(ak.CacheState(1, 5.0), ak.snapshot(), "等重讀時照樣報上次讀到的")
                self.now[0] = 6.0
                self.assertIsNone(await ak.knowledge_lines("何意味兒", now=NOW), "下一則就重讀")
                self.assertEqual(2, self.store.reads)
                self.assertEqual(ak.CacheState(0, 6.0), ak.snapshot())

    async def test_a_revert_takes_effect_at_once_even_while_a_read_is_in_flight(self):
        """退回時剛好有一次在讀（讀到的是退回前的資料）：讀完也不能把它帶回來，之後 15 分鐘的快取裡也沒有。"""
        import threading
        await ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache)
        release, reading = threading.Event(), threading.Event()   # 讀在執行緒裡跑，要用執行緒的事件
        before_revert = list(self.store.published)
        self.store.published = []                           # 資料庫裡已經退回

        def slow_read():
            self.store.reads += 1
            reading.set()
            release.wait(5)
            return before_revert                             # 這次讀在退回前就讀到了

        self.store.trusted_published = slow_read
        self.now[0] = 1000                                   # 過期，下一則要重讀
        pending = asyncio.ensure_future(ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache))
        for _ in range(500):
            if reading.is_set():
                break
            await asyncio.sleep(0.01)
        self.assertTrue(reading.is_set(), "重讀有開始")
        self.cache.drop([10])                                # 10 是「何意味兒」那條詞義（entry 預設 term_id×10）
        release.set()
        self.assertIsNone(await pending, "讀到一半退回的也不帶")
        self.assertIsNone(await ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache), "快取裡也沒有")

    async def test_a_failed_reload_after_a_revert_keeps_it_out_and_a_later_read_follows_the_database(self):
        await ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache)
        self.store.fail = True
        self.cache.drop([10])
        with self.assertLogs(ak.logger, "WARNING"):
            self.assertIsNone(await ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache), "重讀失敗也不帶")
        state = self.cache.state()
        self.assertEqual((0, 0.0, "down", 0.0), tuple(state), "讀不到記下原因，上次讀成功的時刻不變")
        self.store.fail = False
        self.now[0] = 1000
        self.assertEqual(["何意味兒（梗）：吐槽"], await ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache),
                         "退回之後才開始讀、讀成功的，照資料庫（群主改回可信就再出現）")
        self.assertIsNone(self.cache.state().error, "讀成功就清掉錯誤")

    def test_switched_off_means_both_switches_are_off(self):
        self.switch.knowledge_inject_mode = "off"
        self.assertTrue(ak.switched_off())
        self.switch.knowledge_mode = "dry_run"
        self.assertFalse(ak.switched_off(), "收集在跑（照跑不寫也會寫候選）就不算關著")
        self.switch.knowledge_mode, self.switch.knowledge_inject_mode = "off", "on"
        self.assertFalse(ak.switched_off())

    async def test_concurrent_reads_load_the_list_once(self):
        await asyncio.gather(ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache),
                             ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache))
        self.assertEqual(1, self.store.reads, "等鎖的那個看到已經讀好就不再讀")

    async def test_a_person_named_like_a_member_is_not_looked_up(self):
        await ak.timeline_lines("Jensen 呢", now=NOW, cache=self.cache, member_parts=["Jensen"])
        self.assertEqual([], self.store.asked, "撞到群友名字的人物不查")

    async def test_nothing_is_matched_while_the_switch_is_off(self):
        self.switch.knowledge_inject_mode = "off"
        self.assertIsNone(await ak.knowledge_lines("何意味兒", now=NOW, cache=self.cache))
        self.assertIsNone(await ak.timeline_lines("上週發生什麼事", now=NOW, cache=self.cache))
        self.assertEqual(0, self.store.reads)

    async def test_the_timeline_brings_the_span_and_the_people_mentioned(self):
        e1 = Event(id=1, event_date=date(2026, 11, 18), title="輝達財報", summary="摘要一", category="tech")
        e2 = Event(id=2, event_date=date(2026, 11, 10), title="新卡發表", summary="摘要二" * 40, category="tech")
        self.store.span_events, self.store.person_events = [e1], [e1, e2]
        lines = await ak.timeline_lines("上週 Jensen 說了什麼", now=NOW, cache=self.cache)
        self.assertEqual(("between", date(2026, 11, 16), date(2026, 11, 22)), self.store.asked[0])
        self.assertEqual(("people", (5,)), self.store.asked[1])
        self.assertEqual("[2026-11-10] 新卡發表：" + ("摘要二" * 40)[:ak.EVENT_CHARS] + "…", lines[0])
        self.assertEqual(["[2026-11-18] 輝達財報：摘要一"], lines[1:], "去重、照日期排")
        self.store.fail = True
        with self.assertLogs(ak.logger, "WARNING"):
            self.assertIsNone(await ak.timeline_lines("上週呢", now=NOW, cache=self.cache))
        self.assertIsNone(await ak.timeline_lines("沒有時間詞也沒有人", now=NOW, cache=ak.KnowledgeCache(_Store())))

    def test_time_words_become_date_ranges(self):
        # NOW 是週四；一週從週一算，「前幾天」往回 7 天、「最近」往回 _RECENT_DAYS（14）天
        self.assertEqual((date(2026, 11, 16), date(2026, 11, 22)), ak.date_range("上週的卡池", NOW))
        self.assertEqual((date(2026, 11, 23), TODAY), ak.date_range("這週", NOW))
        self.assertEqual((date(2026, 11, 19), TODAY), ak.date_range("前幾天", NOW))
        self.assertEqual((date(2026, 11, 12), TODAY), ak.date_range("最近", NOW))
        self.assertEqual((date(2026, 11, 25), date(2026, 11, 25)), ak.date_range("昨天", NOW))
        self.assertEqual((TODAY, TODAY), ak.date_range("今天", NOW))
        self.assertIsNone(ak.date_range("卡池", NOW))

    def test_the_most_specific_time_word_wins_and_other_spellings_count(self):
        self.assertEqual((date(2026, 11, 16), date(2026, 11, 22)), ak.date_range("最近上周的卡池", NOW),
                         "一句裡有好幾個時間詞：上週比最近具體")
        self.assertEqual((date(2026, 11, 23), TODAY), ak.date_range("本週", NOW))


class WiringTests(unittest.TestCase):
    """<knowledge> 那幾行放進 prompt 的 user 段，插話、/askai、乾爹串都有交給 generate_reply。"""

    def test_the_snippet_search_asks_search_mcp_without_a_ticket(self):
        result = _found()
        with mock.patch("llm.retrievers.intel.client.remote_search_web", mock.AsyncMock(return_value=result)) as remote:
            self.assertIs(result, asyncio.run(ak._search_web("何意味")))
        remote.assert_awaited_once_with("何意味")      # 沒帶號碼牌，也沒說不走瀏覽器備援：SearXNG 查不到時由它接手

    def test_the_knowledge_block_sits_in_the_user_part_with_its_rule(self):
        from llm.prompt.prompt_builder import build_prompt_bundle
        bundle = build_prompt_bundle(safety_rules=SimpleNamespace(system_safety_prompt="安全", untrusted_context_intro="引言"),
                                     latest_open_tag="<q>", latest_close_tag="</q>", system="人設", user_query_text="嗨",
                                     knowledge_context=["何意味（梗）：吐槽"])
        system, user = bundle.messages[0]["content"], bundle.messages[1]["content"]
        self.assertNotIn("何意味", system, "固定的人設部分不動")
        self.assertIn("<knowledge>", user)
        self.assertIn("對不上", user)
        self.assertIn("詞的意思與群裡的用法以這裡為準", user, "跟搜尋、工具查到的不一樣時怎麼取捨，三個場合共用這一句")
        self.assertIn("現在的事實（版本、活動日期、數字）以這次搜尋或工具查到的為準", user)
        self.assertIn("何意味（梗）：吐槽", user)
        plain = build_prompt_bundle(safety_rules=SimpleNamespace(system_safety_prompt="安全", untrusted_context_intro="引言"),
                                    latest_open_tag="<q>", latest_close_tag="</q>", system="人設", user_query_text="嗨")
        self.assertNotIn("<knowledge>", plain.messages[1]["content"])

    def test_callers_pass_the_lines_on(self):
        import inspect
        from commands import llm_commands
        from llm.ambient import ambient_reply
        from llm.sponsor import thread_chat
        self.assertIn("knowledge_context=inputs.knowledge,", inspect.getsource(ambient_reply._call_model))
        self.assertIn("knowledge = await _knowledge_for(message, stripped, replied_msg, newest)",
                      inspect.getsource(ambient_reply._gather_inputs))
        self.assertIn("knowledge_context=inputs.knowledge,", inspect.getsource(llm_commands.LLMCommands._askai_generate))
        self.assertIn("knowledge = await _askai_knowledge(resolved_question, guild, member_names, raw=question)",
                      inspect.getsource(llm_commands.LLMCommands._askai_gather), "換 @ 之前的問題也交進去")
        self.assertIn("knowledge_context=knowledge,", inspect.getsource(thread_chat.ThreadChat._reply))
        self.assertIn("knowledge=knowledge", inspect.getsource(thread_chat.ThreadChat._round))

    def test_only_askai_asks_for_the_old_meanings(self):
        """/askai 附舊的意思、照問題的時間挑；插話與乾爹串只帶現在有效的那句，不多帶舊的。"""
        import inspect
        from commands import llm_commands
        from llm.ambient import ambient_reply
        from llm.sponsor import thread_chat
        self.assertIn("with_history=True", inspect.getsource(llm_commands._askai_knowledge))
        self.assertNotIn("with_history", inspect.getsource(ambient_reply._knowledge_for))
        self.assertNotIn("with_history", inspect.getsource(thread_chat.ThreadChat._knowledge))


class SenseHistoryTests(unittest.IsolatedAsyncioTestCase):
    """意思變過的詞：舊的那條記到哪天結束、還是可信。白天帶今天有效的；只剩舊的要標期間；/askai 附另一條、照問題的時間挑。"""

    OLD = entry(1, "翻模", sense_id=11, meaning="照著別人的作品做", active_to=date(2026, 11, 25))
    NEW = entry(1, "翻模", sense_id=12, meaning="抄襲別人的設計", active_from=date(2026, 11, 26))

    def setUp(self):
        self.store = _Store()
        self.store.published = [self.OLD, self.NEW]
        self.cache = ak.KnowledgeCache(self.store, ttl_seconds=900, clock=lambda: 0.0)
        switch = SimpleNamespace(knowledge_inject_mode="on", knowledge_mode="off")
        self.enterContext(mock.patch.object(ak, "switches", SimpleNamespace(current=lambda: switch)))

    async def lines(self, text, **kwargs):
        return await ak.knowledge_lines(text, now=NOW, cache=self.cache, **kwargs)

    async def test_ambient_and_sponsor_carry_only_the_meaning_of_today(self):
        self.assertEqual(["翻模（梗）：抄襲別人的設計"], await self.lines("翻模，笑死"))
        self.assertEqual(["翻模（梗）：抄襲別人的設計"], await self.lines("去年的「翻模」"), "沒要歷史就不看問題的時間")

    async def test_an_ended_meaning_alone_is_labelled_with_its_period(self):
        self.store.published = [self.OLD]
        self.assertEqual(["翻模（梗，～2026-11）以前指：照著別人的作品做"], await self.lines("翻模，笑死"))
        since = entry(1, "翻模", sense_id=11, meaning="照著別人的作品做", first_seen=date(2025, 3, 2),
                      active_to=date(2026, 11, 25))
        self.assertEqual("翻模（梗，2025-03～2026-11）以前指：照著別人的作品做",
                         ak.line_for(ak.Match("翻模", "翻模", since), today=TODAY), "知道從哪時開始就寫起訖")

    async def test_the_group_usage_of_an_ended_meaning_is_marked_as_of_then(self):
        """結束了的那條後面接的用法也是當時的：不標的話句號後面那句會被讀成現在群裡的用法。"""
        from dataclasses import replace
        old = replace(self.OLD, group_usage="拿來稱讚手工好")
        new = replace(self.NEW, group_usage="拿來笑人抄襲")
        self.store.published = [old]
        self.assertEqual(["翻模（梗，～2026-11）以前指：照著別人的作品做。當時群裡的用法：拿來稱讚手工好"],
                         await self.lines("翻模，笑死"))
        self.store.published = [old, new]
        self.cache = ak.KnowledgeCache(self.store, ttl_seconds=900, clock=lambda: 0.0)
        self.assertEqual(["翻模（梗）：抄襲別人的設計。群裡的用法：拿來笑人抄襲",
                          "翻模 以前（～2026-11）：照著別人的作品做。當時群裡的用法：拿來稱讚手工好"],
                         await self.lines("翻模，是什麼意思", with_history=True))
        self.assertEqual(["翻模（梗，～2026-11）以前指：照著別人的作品做。當時群裡的用法：拿來稱讚手工好",
                          "翻模 現在：抄襲別人的設計。群裡的用法：拿來笑人抄襲"],
                         await self.lines("「翻模」以前是什麼意思", with_history=True), "現在的那條照舊")

    async def test_askai_adds_the_old_meaning_after_the_current_one(self):
        self.assertEqual(["翻模（梗）：抄襲別人的設計", "翻模 以前（～2026-11）：照著別人的作品做"],
                         await self.lines("翻模，是什麼意思", with_history=True))
        self.store.published = [self.NEW]
        self.cache = ak.KnowledgeCache(self.store, ttl_seconds=900, clock=lambda: 0.0)
        self.assertEqual(["翻模（梗）：抄襲別人的設計"], await self.lines("翻模，是什麼意思", with_history=True),
                         "沒有舊的就只有一行")

    async def test_askai_about_the_past_leads_with_the_meaning_of_then(self):
        expected = ["翻模（梗，～2026-11）以前指：照著別人的作品做", "翻模 現在：抄襲別人的設計"]
        self.assertEqual(expected, await self.lines("去年大家講「翻模」是什麼意思", with_history=True), "去年那時有效的")
        self.assertEqual(expected, await self.lines("「翻模」以前是什麼意思", with_history=True), "泛指以前：最晚結束的那條")
        self.assertEqual((date(2025, 12, 31), False), ak.asked_when("去年的翻模", NOW))
        self.assertEqual((TODAY, True), ak.asked_when("以前的翻模", NOW))
        self.assertEqual((TODAY, False), ak.asked_when("最近的翻模", NOW), "範圍包含今天的不算以前")


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    """一則訊息的條目照總字數放：照 P0～P3 排好的順序一條條試，放不下的跳過、接著試後面的；每則記一行每個詞的去留
    （不記訊息原文）。插話另外比回覆的那則與之前兩則，同一個詞只帶一次、算在最前面那處。"""

    def setUp(self):
        self.store = _Store()
        # 每條「梗詞N號（梗）：」8 個字＋解釋 10 個字＝18 個字
        self.store.published = [entry(i, f"梗詞{i}號", meaning="意" * 10) for i in range(1, 6)]
        self.cache = ak.KnowledgeCache(self.store, ttl_seconds=900, clock=lambda: 0.0)
        switch = SimpleNamespace(knowledge_inject_mode="on", knowledge_mode="off")
        self.enterContext(mock.patch.object(ak, "switches", SimpleNamespace(current=lambda: switch)))

    @staticmethod
    def settings(budget, line=None):
        # 每條上限沒給就用總數的一半：設定檔驗證要求兩條一定放得下
        from sys_settings.llm_settings import KnowledgeJobSettings
        return KnowledgeJobSettings(inject_budget_chars=budget, inject_line_chars=line or budget // 2)

    async def lines(self, text, budget, **kwargs):
        return await ak.knowledge_lines(text, now=NOW, cache=self.cache, settings=self.settings(budget), **kwargs)

    async def test_a_line_that_does_not_fit_is_skipped_and_shorter_ones_still_go_in(self):
        self.store.published[2] = entry(3, "梗詞3號", meaning="長" * 30)        # 超過每條上限，截到 22 個字
        self.store.published[3] = entry(4, "梗詞4號", meaning="短")             # 9 個字
        with self.assertLogs(ak.logger, "INFO") as logs:
            got = await self.lines("梗詞1號 梗詞2號 不能進 log 的話 梗詞3號 梗詞4號", 45, feature="插話")
        self.assertEqual(["梗詞1號（梗）：" + "意" * 10, "梗詞2號（梗）：" + "意" * 10, "梗詞4號（梗）：短"], got,
                         "第三條放不下就跳過，後面較短的照樣放")
        (line,) = logs.output
        self.assertIn("（插話）：預算 45 字用了 45 字", line)
        self.assertIn("梗詞1號（P1，問題，帶了，18 字）", line)
        self.assertIn("梗詞3號（P1，問題，沒帶：預算，22 字）", line)
        self.assertIn("梗詞4號（P1，問題，帶了，9 字）", line)
        self.assertNotIn("不能進 log 的話", line, "不記訊息原文")

    async def test_every_message_with_a_term_logs_one_line_and_others_none(self):
        with self.assertLogs(ak.logger, "INFO") as logs:
            self.assertEqual(2, len(await self.lines("梗詞1號 梗詞2號", 36)))
        self.assertEqual(1, len(logs.output), "全部放得下也記")
        with self.assertNoLogs(ak.logger, "INFO"):
            self.assertIsNone(await self.lines("沒有詞的一句話", 36))

    async def test_the_term_being_asked_about_comes_first(self):
        """P0：觸發那則（問題）在問的那個詞，別名對得上也算；預算放不下全部時先留它。"""
        self.store.published[2] = entry(3, "梗詞3號", aliases=("三號詞",), meaning="意" * 10)
        first, second, third = (f"梗詞{i}號（梗）：" + "意" * 10 for i in (1, 2, 3))
        with self.assertLogs(ak.logger, "INFO") as logs:
            got = await self.lines("梗詞1號好笑，梗詞2號也是，梗詞3號是什麼", 36)
        self.assertEqual([third, first], got, "只放得下兩條：在問的排最前面")
        self.assertIn("梗詞3號（P0，問題，帶了", logs.output[0])
        self.assertIn("梗詞2號（P1，問題，沒帶：預算", logs.output[0])
        got = await self.lines("梗詞1號好笑，梗詞2號也是，三號詞是什麼", 36)
        self.assertEqual([third, first], got, "問的是別名")
        scans = [ak.Scan(ak.FROM_TRIGGER, "觸發那則 10", "梗詞1號 梗詞2號 梗詞3號好笑"),
                 ak.Scan(ak.FROM_REPLIED, "回覆的那則 20", "梗詞3號是什麼")]
        self.assertEqual([first, second], await self.lines(scans, 36), "回覆的那則在問的不算 P0：只看觸發那則")
        scans = [ak.Scan(ak.FROM_TRIGGER, "觸發那則 10", "梗詞3號是什麼"), ak.Scan(ak.FROM_REPLIED, "回覆的那則 20", "梗詞3號")]
        with self.assertLogs(ak.logger, "INFO") as logs:
            await self.lines(scans, 36)
        self.assertIn("梗詞3號（P2，回覆的那則 20，沒帶：重複）", logs.output[0], "別處碰到同一個詞照它自己的來源分層")

    async def test_the_defaults_are_the_starting_budget(self):
        s = ak._base_settings()
        self.assertEqual((600, 160), (s.inject_budget_chars, s.inject_line_chars))
        self.store.published = [entry(i, f"梗詞{i}號", meaning="意" * 200) for i in range(1, 6)]
        got = await ak.knowledge_lines("梗詞1號 梗詞2號 梗詞3號 梗詞4號 梗詞5號", now=NOW, cache=self.cache)
        self.assertEqual([160] * 3, [len(line) for line in got], "每條截到 160 字，600 字放得下 3 條")

    async def test_the_askai_history_line_counts_with_its_main_line(self):
        self.store.published = [SenseHistoryTests.OLD, SenseHistoryTests.NEW, entry(2, "梗詞2號", meaning="意" * 10),
                                entry(3, "梗詞3號", meaning="意" * 10)]
        second, third = (f"梗詞{i}號（梗）：" + "意" * 10 for i in (2, 3))
        both = ["翻模（梗）：抄襲別人的設計", "翻模 以前（～2026-11）：照著別人的作品做"]
        budget = len(second) + sum(len(line) for line in both)
        self.assertEqual([second, *both], await self.lines("梗詞2號 翻模 梗詞3號", budget, with_history=True))
        self.assertEqual([second, third], await self.lines("梗詞2號 翻模 梗詞3號", budget - 1, with_history=True),
                         "主行與附的那行一起帶或一起不帶：放不下就整組跳過、試下一個")

    def test_a_line_limit_the_budget_cannot_hold_twice_is_refused(self):
        """每條上限的兩倍不超過總數才建得出設定：/askai 一個詞最多帶兩條，總數調小之後連在問的那個詞都會帶不到。"""
        from pydantic import ValidationError
        from sys_settings.llm_settings import KnowledgeJobSettings

        for budget, line in ((319, 160), (160, 160), (600, 0), (600, -5)):
            with self.subTest(budget=budget, line=line), self.assertRaises(ValidationError):
                KnowledgeJobSettings(inject_budget_chars=budget, inject_line_chars=line)
        self.assertEqual(160, KnowledgeJobSettings(inject_budget_chars=320, inject_line_chars=160).inject_line_chars)

    async def test_the_asked_term_fits_even_with_its_other_meaning_at_the_tightest_budget(self):
        from dataclasses import replace
        self.store.published = [entry(2, "梗詞2號", meaning="意" * 300),
                                replace(SenseHistoryTests.OLD, meaning="舊" * 300),
                                replace(SenseHistoryTests.NEW, meaning="新" * 300)]
        got = await ak.knowledge_lines("梗詞2號好笑，翻模是什麼", now=NOW, cache=self.cache, with_history=True,
                                       settings=self.settings(320, 160))
        self.assertEqual([160, 160], [len(line) for line in got], "兩條都寫滿也放得下")
        self.assertTrue(got[0].startswith("翻模（梗）：新") and got[1].startswith("翻模 以前"), got)

    async def test_the_trigger_comes_first_then_the_replied_message_then_earlier_ones(self):
        scans = [ak.Scan(ak.FROM_EARLIER, "前 1 則 30", "梗詞1號"),
                 ak.Scan(ak.FROM_REPLIED, "回覆的那則 20", "梗詞4號 梗詞3號"),
                 ak.Scan(ak.FROM_TRIGGER, "觸發那則 10", "梗詞3號 梗詞2號")]
        with self.assertLogs(ak.logger, "INFO") as logs:
            got = await self.lines(scans, 18 * 3)
        self.assertEqual(["梗詞3號", "梗詞2號", "梗詞4號"], [line.split("（")[0] for line in got])
        self.assertIn("梗詞3號（P1，觸發那則 10，帶了", logs.output[0], "兩處都有的詞算在排前面的那處")
        self.assertIn("梗詞3號（P2，回覆的那則 20，沒帶：重複）", logs.output[0])
        self.assertIn("梗詞1號（P3，前 1 則 30，沒帶：預算", logs.output[0])

    def test_within_a_source_the_order_follows_the_scans_and_the_text(self):
        from dataclasses import replace

        def hit(term, origin, order, at):
            return ak.Hit(ak.Match(term, term, entry(1, term)), order, ak.Scan(origin, "", ""), at)

        hits = [hit("d", ak.FROM_EARLIER, 3, 0), hit("c", ak.FROM_EARLIER, 2, 9), hit("b", ak.FROM_TRIGGER, 0, 5),
                hit("a", ak.FROM_TRIGGER, 0, 1), replace(hit("問", ak.FROM_TRIGGER, 0, 30), asked=True)]
        self.assertEqual(["問", "a", "b", "c", "d"], [h.match.term for h in ak.rank_matches(hits)])
        self.assertEqual([0, 1, 1, 3, 3], [ak.hit_layer(h) for h in ak.rank_matches(hits)])


class AskedTermInjectTests(unittest.IsolatedAsyncioTestCase):
    """群友直接問「X 是什麼」的那個詞：兩個字的也帶得到；在問哪個詞照 Discord 原文認，問的是群友名字不算。"""

    def setUp(self):
        self.store = _Store()
        self.store.published = [entry(1, "翻模", meaning="意"), entry(2, "夢野", meaning="意"),
                                entry(3, "黃仁勳", aliases=("老黃",), meaning="意")]
        self.cache = ak.KnowledgeCache(self.store, ttl_seconds=900, clock=lambda: 0.0)
        switch = SimpleNamespace(knowledge_inject_mode="on", knowledge_mode="off")
        self.enterContext(mock.patch.object(ak, "switches", SimpleNamespace(current=lambda: switch)))

    async def layer(self, text, **kwargs):
        """帶了哪幾個詞、各在哪一層（照那行 log）；沒碰到詞回空的。"""
        import re
        with self.assertLogs(ak.logger, "INFO") as logs:
            ak.logger.info("（墊一行：沒碰到詞時不記 log）")
            got = await ak.knowledge_lines(text, now=NOW, cache=self.cache, **kwargs)
        layers = dict(re.findall(r"([^\s；：（]+)（(P\d)，[^）]*帶了", logs.output[-1]))
        self.assertEqual(len(got or []), len(layers))
        return layers

    async def test_a_two_character_term_asked_about_directly_is_carried(self):
        for question, term in (("翻模是什麼", "翻模"), ("什麼是翻模", "翻模"), ("請問夢野是啥", "夢野"),
                               ("翻模是什麼意思", "翻模"), ("欸翻模是什麼梗啊", "翻模")):
            with self.subTest(question):
                self.assertEqual({term: "P0"}, await self.layer(question))
        self.assertEqual({}, await self.layer("我翻模型翻了一晚"), "只是夾在別的字裡：照舊不算")
        self.assertEqual({}, await self.layer("翻模型是什麼"), "問的是別的詞")

    async def test_the_question_is_read_from_the_discord_original(self):
        """給模型看的寫法把 @ 換成名字與尾碼、貼圖接 (圖)、表情換成描述：照它抽不出在問哪個詞，要照原文。"""
        cases = [("@琇紫#4455 翻模是什麼", "<@999> 翻模是什麼"),
                 ("翻模是什麼 (圖)", "翻模是什麼"),
                 ("翻模是什麼 :笑臉:", "翻模是什麼 <:smile:123456>")]
        for shown, original in cases:
            with self.subTest(shown):
                self.assertEqual({}, await self.layer(shown), "只照給模型看的寫法：認不出在問它")
                self.assertEqual({"翻模": "P0"}, await self.layer(shown, raw=original))
                scans = [ak.Scan(ak.FROM_TRIGGER, "觸發那則 10", shown, original)]
                self.assertEqual({"翻模": "P0"}, await self.layer(scans), "插話把原文放在那一段上")

    async def test_each_line_is_read_on_its_own(self):
        """幾則接成一段：一行太長（複製文）只是那一行不看，別行的問句照認。"""
        pasted = "複" * (ak.ASK_MAX_CHARS + 1)
        self.assertEqual({"翻模": "P0"}, await self.layer(f"{pasted}\n翻模是什麼"))
        self.assertEqual({"翻模": "P0"}, await self.layer("第一句 (圖)\n翻模是什麼 (圖)", raw=f"{pasted}\n翻模是什麼"))
        self.assertEqual({}, await self.layer(f"{pasted}翻模是什麼"), "同一行太長：照舊不看")

    async def test_asking_about_a_members_name_is_not_asking_about_the_term(self):
        """別名是群友的名字、群友問的正是那個名字：靠別的寫法碰到的那個詞不算被問到。"""
        self.assertEqual({"黃仁勳": "P1"}, await self.layer("黃仁勳又漲，老黃是誰", member_parts=["老黃"]))
        self.assertEqual({"黃仁勳": "P0"}, await self.layer("黃仁勳又漲，老黃是誰"), "沒有叫老黃的群友：就是在問它")


class AmbientKnowledgeScanTests(unittest.IsolatedAsyncioTestCase):
    """插話比對哪幾則：觸發那則、它回覆的那則、之前兩則（她自己的不算），都用手上已經讀到的訊息。"""

    BOT = 999

    def setUp(self):
        from llm.ambient import ambient_reply
        self.ar = ambient_reply
        self.guild = SimpleNamespace(me=SimpleNamespace(id=self.BOT), members=[
            SimpleNamespace(id=7, bot=False, display_name="老黃", nick=None, global_name=None)])
        self.store = _Store()
        self.store.published = [entry(i, f"梗詞{i}號", meaning="意") for i in range(1, 7)]
        self.store.published.append(entry(9, "老黃", aliases=("黃仁勳",), meaning="意"))
        cache = ak.KnowledgeCache(self.store, ttl_seconds=900, clock=lambda: 0.0)
        switch = SimpleNamespace(knowledge_inject_mode="on", knowledge_mode="off")
        self.enterContext(mock.patch.object(ak, "switches", SimpleNamespace(current=lambda: switch)))
        self.enterContext(mock.patch.object(ak, "_CACHE", cache))

    def msg(self, mid, content, author=7):
        # 沒有頻道物件：要是為了比對去讀 Discord 就會壞
        return SimpleNamespace(id=mid, content=content, stickers=[], mentions=[], guild=self.guild,
                               author=SimpleNamespace(id=author))

    async def test_trigger_replied_and_two_earlier_messages_without_her_own(self):
        trigger = self.msg(10, "梗詞1號")
        replied = self.msg(5, "梗詞2號 老黃，好帥")
        earlier = [self.msg(9, "梗詞3號", author=self.BOT), self.msg(8, "梗詞4號 梗詞1號"), replied,
                   self.msg(4, "梗詞6號")]
        scans = self.ar._knowledge_scans(trigger, "梗詞1號", replied, earlier)
        self.assertEqual([(ak.FROM_TRIGGER, 10), (ak.FROM_REPLIED, 5), (ak.FROM_EARLIER, 8)],
                         [(scan.origin, int(scan.label.rsplit(" ", 1)[1])) for scan in scans],
                         "她自己那則不算；之前兩則裡回覆的那則已經比過；再往前的不比")
        got = await self.ar._knowledge_for(trigger, "梗詞1號", replied, earlier)
        self.assertEqual(["梗詞1號", "梗詞2號", "梗詞4號"], [line.split("（")[0] for line in got],
                         "同一個詞只帶一次；群友的名字不算詞")

    async def test_a_trigger_without_words_still_checks_the_others(self):
        replied = self.msg(5, "梗詞2號")
        got = await self.ar._knowledge_for(self.msg(10, ""), "", replied, [])
        self.assertEqual(["梗詞2號"], [line.split("（")[0] for line in got])

    async def test_the_ambient_log_names_the_feature(self):
        with mock.patch.object(ak, "knowledge_lines", mock.AsyncMock(return_value=None)) as lines:
            await self.ar._knowledge_for(self.msg(10, "x"), "x", None, [])
        self.assertEqual("插話", lines.call_args.kwargs["feature"])

    async def test_a_question_that_tags_her_still_counts_as_asking_about_the_term(self):
        """被 @ 時觸發那則給模型看的寫法是「@名字#尾碼 …」：在問哪個詞照訊息原文認，被問的那個詞排最前面（P0）。"""
        trigger = self.msg(10, f"<@{self.BOT}> 梗詞1號是什麼")
        shown = "@琇紫#4455 梗詞1號是什麼"
        (scan,) = self.ar._knowledge_scans(trigger, shown, None, [])
        self.assertEqual((shown, trigger.content), (scan.text, scan.raw))
        with self.assertLogs(ak.logger, "INFO") as logs:
            await self.ar._knowledge_for(trigger, shown, None, [])
        self.assertIn("梗詞1號（P0，觸發那則 10，帶了", logs.output[0])


class AskaiKnowledgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_terms_then_the_timeline(self):
        from commands import llm_commands as lc

        async def timeline(text, **kwargs):
            return ["[2026-11-18] 輝達財報：摘要"]

        seen = {}

        async def lines(text, **kwargs):
            seen.update(text=text, raw=kwargs.get("raw"))
            return ["何意味（梗）：吐槽"]

        with mock.patch.object(lc.ambient_knowledge, "knowledge_lines", lines), \
                mock.patch.object(lc.ambient_knowledge, "timeline_lines", timeline):
            got = await lc._askai_knowledge("@乙#2222 何意味 上週", None, {"1": ["甲"]}, raw="<@2222> 何意味 上週")
        self.assertEqual(["何意味（梗）：吐槽", "時間軸：", "[2026-11-18] 輝達財報：摘要"], got)
        self.assertEqual({"text": "@乙#2222 何意味 上週", "raw": "<@2222> 何意味 上週"}, seen,
                         "比對照換過 @ 的問題，在問哪個詞照他打的原樣認")

        async def broken(text, **kwargs):
            raise KnowledgeStoreError("down")

        with mock.patch.object(lc.ambient_knowledge, "knowledge_lines", broken), \
                self.assertLogs(lc.logger, "WARNING"):
            self.assertIsNone(await lc._askai_knowledge("何意味", None, {}), "資料庫的事不擋回答")



class AskedTermTests(unittest.TestCase):
    """群友問「X 是什麼」：抽得保守，寧可漏（同一個詞還會從插話查詢、群內流行語再收到）。"""

    KEEP = {
        "MBTI 是什麼": [("MBTI", "what", False)],
        "mygo是啥": [("mygo", "what", False)],
        "躺平是什麼意思": [("躺平", "meaning", False)],
        "請問 鳴潮 是什麼遊戲": [("鳴潮", "what", False)],
        "有人知道寶可夢是什麼嗎": [("寶可夢", "what", False)],
        "什麼是 MBTI 啊": [("MBTI", "define", False)],
        "那維萊特是誰": [("那維萊特", "who", False)],
        "雪豹閉嘴這個梗是什麼": [("雪豹閉嘴", "meme", False)],
        "何意味是什麼梗": [("何意味", "meme", False)],
        "你說的「躺平」是什麼意思": [("躺平", "meaning", True)],
        "「進擊的巨人」是什麼": [("進擊的巨人", "what", True)],
        "欸，割韭菜是三小": [("割韭菜", "what", False)],
        "yyds 是指什麼": [("yyds", "meaning", False)],
        "MBTI 是什麼？INFP 又是什麼": [("MBTI", "what", False), ("INFP", "what", False)],
        "Blue Archive 是什麼遊戲": [("Blue Archive", "what", False)],
        "那 MBTI 是什麼": [("MBTI", "what", False)],
        "||雷|| MBTI 是什麼": [("MBTI", "what", False)],
        "MBTI是什麼？mbti 是什麼意思": [("MBTI", "what", False)],
    }
    DROP = ("你是什麼意思", "這是什麼", "那是什麼東西", "這張圖是什麼", "這遊戲是什麼", "你說的是什麼", "剛剛那個是什麼",
            "那個人是誰", "地圖上那個點是什麼", "下一個活動是什麼", "兌換碼是什麼", "鳴潮的抽卡機制是什麼", "今天是什麼日子",
            "抽卡是什麼時候", "為什麼是我", "什麼是你最喜歡的", "你以為你是什麼", "琇紫是誰", "<@123456789012345678> 是誰",
            "樓上是什麼意思", "這什麼意思", "哈哈是什麼意思", "請問一下 這個 是什麼", "他是誰", "> MBTI 是什麼\n好喔",
            "今天好累", "", "MBTI 是什麼" + "啊" * 200)

    def test_terms_are_taken_from_the_question(self):
        for text, expected in self.KEEP.items():
            with self.subTest(text=text):
                self.assertEqual([tuple(t) for t in ak.asked_terms(text)], expected)

    def test_questions_about_this_that_you_or_attributes_are_not_terms(self):
        for text in self.DROP:
            with self.subTest(text=text):
                self.assertEqual(ak.asked_terms(text), [])



class CollectSightingsTests(unittest.TestCase):
    """白天收候選的條件；寫資料庫丟到背景，這裡只看收到什麼。"""

    def setUp(self):
        import discord

        self.discord = discord
        self.switch = SimpleNamespace(knowledge_mode="dry_run", knowledge_inject_mode="off")
        self.enterContext(mock.patch.object(ak, "switches", SimpleNamespace(current=lambda: self.switch)))
        self.excluded = {500}
        self.enterContext(mock.patch("settings.channel_registry.knowledge_excluded_ids", lambda: self.excluded))
        self.aliases = []
        self.enterContext(mock.patch.object(ak, "exported_name_parts", lambda: self.aliases))
        members = [SimpleNamespace(id=7, bot=False, display_name="小明 Ming", nick=None, global_name=None)]
        self.channels = {
            100: SimpleNamespace(id=100, type=discord.ChannelType.text, category_id=None),
            500: SimpleNamespace(id=500, type=discord.ChannelType.text, category_id=None),
        }
        self.threads = {
            201: self._thread(201, discord.ChannelType.public_thread, 100),
            202: self._thread(202, discord.ChannelType.private_thread, 100),
        }
        self.guild = SimpleNamespace(id=1, members=members, get_channel=self.channels.get,
                                     get_channel_or_thread=lambda cid: self.channels.get(cid) or self.threads.get(cid))

    def _thread(self, cid, kind, parent):
        thread = mock.MagicMock(spec=self.discord.Thread)
        thread.id, thread.type, thread.parent_id, thread.category_id = cid, kind, parent, None
        return thread

    def message(self, text, channel=100, *, bot=False, webhook=None):
        target = self.channels.get(channel) or self.threads.get(channel)
        return SimpleNamespace(guild=self.guild, author=SimpleNamespace(id=7, bot=bot), webhook_id=webhook, content=text,
                               channel=target, id=9001, created_at=datetime(2026, 11, 26, 16, 30, tzinfo=APP_TZ))

    def test_a_question_in_a_readable_channel_is_collected(self):
        (row,) = ak.asked_sightings_in_message(self.message("MBTI 是什麼"))
        self.assertEqual((row.term, row.origin, row.guild_id, row.channel_id, row.thread_id, row.message_id, row.author_id),
                         ("MBTI", "asked", 1, 100, None, 9001, 7))
        self.assertEqual(row.seen_on, date(2026, 11, 26))
        self.assertEqual(row.quote, "MBTI 是什麼")
        (in_thread,) = ak.asked_sightings_in_message(self.message("MBTI 是什麼", channel=201))
        self.assertEqual((in_thread.channel_id, in_thread.thread_id), (100, 201), "討論串存上層頻道與串本身")

    def test_nothing_is_collected_when_it_should_not_be(self):
        cases = {
            "清單裡的頻道": self.message("MBTI 是什麼", channel=500),
            "私人討論串": self.message("MBTI 是什麼", channel=202),
            "bot": self.message("MBTI 是什麼", bot=True),
            "webhook": self.message("MBTI 是什麼", webhook=55),
            "不是問句": self.message("今天好累"),
            "群友的名字": self.message("小明是誰"),
            "群友的名字加別的字": self.message("小明哥是誰"),
        }
        for label, message in cases.items():
            with self.subTest(label):
                self.assertEqual(ak.asked_sightings_in_message(message), [])
        self.switch.knowledge_mode = "off"
        self.assertEqual(ak.asked_sightings_in_message(self.message("MBTI 是什麼")), [], "開關關著")
        self.switch.knowledge_mode = "on"
        self.excluded = None
        self.assertEqual(ak.asked_sightings_in_message(self.message("MBTI 是什麼")), [], "清單還沒設就一個都不收")
        self.excluded = set()
        self.assertEqual(len(ak.asked_sightings_in_message(self.message("MBTI 是什麼"))), 1, "設了空清單：全部都讀")
        self.aliases = ["阿喵"]
        self.assertEqual(ak.asked_sightings_in_message(self.message("阿喵是誰")), [], "自介、印象裡的暱稱也算群友名字")

    def test_askai_questions_keep_the_interaction_id(self):
        (row,) = ak.asked_sightings_in_askai("yyds 是指什麼", guild=self.guild, channel=self.channels[100],
                                             interaction_id=4242, user_id=7, at=NOW)
        self.assertEqual((row.term, row.origin, row.message_id, row.author_id, row.seen_on), ("yyds", "askai", 4242, 7, TODAY))
        self.assertEqual(ak.asked_sightings_in_askai("yyds 是指什麼", guild=None, channel=None, interaction_id=1, user_id=7,
                                                     at=NOW), [], "私訊裡的 /askai 不收")

    def test_collect_writes_in_the_background_and_never_raises(self):
        spawned = []
        with mock.patch.object(ak, "spawn", lambda coro, name: (spawned.append(name), coro.close())):
            ak.collect_asked(self.message("MBTI 是什麼"))
            ak.collect_asked(self.message("今天好累"))
        self.assertEqual(spawned, ["收夜間候選"], "沒有候選就不開背景工作")
        with mock.patch.object(ak, "asked_sightings_in_message", side_effect=RuntimeError("壞了")), \
                self.assertLogs(ak.logger, "WARNING"):
            ak.collect_asked(self.message("MBTI 是什麼"))

    def test_an_odd_interaction_never_stops_askai(self):
        with self.assertLogs(ak.logger, "WARNING"):
            ak.collect_askai("MBTI 是什麼", SimpleNamespace(guild=self.guild, channel=self.channels[100]))

    def test_a_failed_write_is_only_a_warning(self):
        store = SimpleNamespace(add_sightings=mock.Mock(side_effect=KnowledgeStoreError("down")))
        with mock.patch.object(ak, "KnowledgeStore", lambda: store), self.assertLogs(ak.logger, "WARNING"):
            ak._write_sightings(ak.asked_sightings_in_message(self.message("MBTI 是什麼")))

    def test_wired_into_on_message_and_askai(self):
        import inspect

        with open(os.path.join(SRC_DIR, "discord_bot.py"), encoding="utf-8") as f:
            bot_source = f.read()
        self.assertIn("collect_asked(message)", bot_source)
        self.assertLess(bot_source.index("hand_to_sponsor"), bot_source.index("collect_asked(message)"),
                        "乾爹串在前面就交出去了")
        from commands import llm_commands as lc
        self.assertIn("ambient_knowledge.collect_askai(question, interaction)",
                      inspect.getsource(lc.LLMCommands._handle_askai_request))



class LookupSightingsTests(CollectSightingsTests):
    """插話時琇紫查過的詞（沿用上面那組頻道、開關、清單）。"""

    def test_the_term_is_the_part_of_the_query_that_was_said(self):
        cases = {
            ("何意味 梗 意思", ("何意味是什麼梗啊",)): [("何意味", 0)],
            ("MyGO 是什麼", ("今天好累", "樓上 mygo 好看")): [("MyGO", 1)],
            ("何意味是什麼梗", ("何意味 好好笑",)): [("何意味", 0)],
            ("484 意思", ("這也 484",)): [("484", 0)],
            ("鎖暝 意思", ("3.7 的鎖暝好強",)): [("鎖暝", 0)],
            ("the rizz meaning", ("the rizz is real",)): [("rizz", 0)],
            ("Blue Archive 是什麼", ("blue archive 好玩嗎",)): [("Blue Archive", 0)],
            # 對話裡沒有原樣出現
            ("割韭菜 意思", ("又在割 韭菜",)): [],
            # 版本號不是詞
            ("3.7 意思", ("3.7 更新了",)): [],
        }
        for (query, texts), expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(ak.lookup_terms(query, list(texts)), expected)

    def test_a_fact_lookup_collects_the_unknown_word_not_what_she_already_knows(self):
        cases = {
            # 沒有記號的查事實也收；遊戲本身的名字不算詞，也不跟後面的字連成一段
            ("鳴潮 白銀", ("但白銀要回本應該要一段時間",)): [("白銀", 0)],
            ("鳴潮 白銀", ("鳴潮好玩", "鳴潮白銀都在抽")): [("白銀", 1)],
            ("WUTHERING WAVES Lucielle", ("wuthering waves 的 lucielle 好看",)): [("Lucielle", 0)],
            ("WuWa 庫洛 白銀", ("wuwa 庫洛 白銀",)): [("白銀", 0)],
            # 泛用字拿掉，挑剩下的詞，不收整串
            ("白銀 角色 卡池 攻略", ("白銀角色卡池攻略在哪",)): [("白銀", 0)],
            ("鎖暝 強不強", ("鎖暝強不強啊",)): [("鎖暝", 0)],
            # 只剩她本來就知道的字：不收
            ("鳴潮 攻略 版本", ("鳴潮攻略 版本更新了",)): [],
            ("Wuthering Waves", ("wuthering waves 好玩",)): [],
            ("RTX 5090 規格", ("5090 規格多少",)): [],
            ("AI 新聞", ("AI 又上新聞",)): [],
            ("12月11日 TGA", ("TGA 12月11日 頒獎",)): [("TGA", 0)],
            # 天氣、匯率：剩下的是地名、幣別
            ("台北 天氣", ("台北今天好熱",)): [],
            ("USD TWD 匯率", ("美金 匯率 多少",)): [],
            # 只在網址裡出現的不算群友講的
            ("Drunken Goddess", ("https://klipy.com/gifs/drunken-goddess-reflux",)): [],
            ("Drunken Goddess", ("drunken goddess 好好笑 https://klipy.com/gifs/x",)): [("Drunken Goddess", 0)],
        }
        for (query, texts), expected in cases.items():
            with self.subTest(query=query, texts=texts):
                self.assertEqual(ak.lookup_terms(query, list(texts)), expected)

    def test_every_part_of_one_query_that_was_said_is_collected(self):
        cases = {
            # 長的先、同長從左到右；各自的出處是第一則對上的訊息
            ("新聯邦 婭婭", ("婭婭好可愛", "新聯邦那邊的劇情")): [("新聯邦", 1), ("婭婭", 0)],
            ("奇波 自動搬運 作物", ("奇波會自動搬運作物嗎",)): [("自動搬運作物", 0), ("奇波", 0)],
            # 收了長的那段，它用到的查詢字不再拿去組別段
            ("白銀 之城", ("白銀之城開了",)): [("白銀之城", 0)],
            # 只差大小寫的只收一次
            ("MyGO mygo", ("樓上 mygo 好看",)): [("MyGO", 0)],
        }
        for (query, texts), expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(ak.lookup_terms(query, list(texts)), expected)

    def test_one_query_collects_at_most_the_cap(self):
        words = ["奇波", "磨坊", "耕田", "茶壺", "骰子", "路障"][:ak.LOOKUP_MAX_TERMS + 1]
        self.assertEqual(ak.lookup_terms(" ".join(words), ["、".join(words)]),
                         [(w, 0) for w in words[:ak.LOOKUP_MAX_TERMS]], "長度一樣時留左邊的")

    def test_a_lookup_found_in_the_chat_is_collected_with_its_results(self):
        top = ({"title": "何意味", "url": "https://a.example", "snippet": "網路用語"},)
        said = self.message("何意味是什麼梗啊")
        bot_line = SimpleNamespace(**{**vars(self.message("何意味")), "author": SimpleNamespace(id=99, bot=True)})
        (row,) = ak.lookup_sightings([("何意味 梗 意思", top)], [bot_line, said], guild=self.guild)
        self.assertEqual((row.term, row.origin, row.query, row.results, row.message_id, row.author_id),
                         ("何意味", "lookup", "何意味 梗 意思", top, 9001, 7))

    def test_lookups_that_should_not_be_collected(self):
        said = self.message("小明 又來了 何意味")
        self.assertEqual(ak.lookup_sightings([("小明 是誰", ())], [said], guild=self.guild), [], "群友的名字")
        self.assertEqual(ak.lookup_sightings([("小明 鳴潮 角色", ())], [said], guild=self.guild), [], "查事實的也擋群友的名字")
        self.assertEqual(ak.lookup_sightings([("小明哥 意思", ())], [self.message("小明哥好帥")], guild=self.guild), [],
                         "群友的名字加別的字")
        self.assertEqual(ak.lookup_sightings([("何意味 意思", ())], [self.message("何意味", channel=500)], guild=self.guild),
                         [], "清單裡的頻道")
        self.assertEqual(ak.lookup_sightings([("何意味 意思", ())], [self.message("何意味", bot=True)], guild=self.guild), [],
                         "bot 的訊息不算出處")
        self.assertEqual(len(ak.lookup_sightings([("何意味 意思", ())], [said], guild=self.guild)), 1)
        self.switch.knowledge_mode = "off"
        self.assertEqual(ak.lookup_sightings([("何意味 意思", ())], [said], guild=self.guild), [], "開關關著")

    def test_each_term_of_one_query_is_its_own_sighting_and_checked_on_its_own(self):
        top = ({"url": "https://a.example"},)
        cute = SimpleNamespace(**{**vars(self.message("婭婭好可愛")), "id": 9002})
        rows = ak.lookup_sightings([("新聯邦 婭婭", top)], [cute, self.message("新聯邦那邊的劇情")], guild=self.guild)
        self.assertEqual([(r.term, r.message_id, r.quote, r.query, r.results) for r in rows],
                         [("新聯邦", 9001, "新聯邦那邊的劇情", "新聯邦 婭婭", top), ("婭婭", 9002, "婭婭好可愛", "新聯邦 婭婭", top)])
        said = self.message("小明 又來了 何意味")
        self.assertEqual([r.term for r in ak.lookup_sightings([("小明 何意味 意思", ())], [said], guild=self.guild)],
                         ["何意味"], "群友的名字只擋那個詞，同一次查詢的別的詞照收")
        hidden = self.message("婭婭好可愛", channel=500)
        self.assertEqual([r.term for r in ak.lookup_sightings([("新聯邦 婭婭", ())],
                                                              [hidden, self.message("新聯邦那邊的劇情")], guild=self.guild)],
                         ["新聯邦"], "出處在清單裡的頻道的那個詞不收")

    def test_only_real_web_and_intel_lookups_count(self):
        from llm.ambient import ambient_search

        records = [
            {"tool": "web_search", "query": "何意味 意思", "verdict": "ok", "kind": "general", "top": [{"url": "u"}]},
            {"tool": "search", "query": "鎖暝 一圖流", "verdict": "recorded"},
            {"tool": "web_search", "query": "Taipei", "verdict": "ok", "kind": "weather"},
            {"tool": "chat_search", "query": "誰說過", "verdict": "ok"},
            {"tool": "web_search", "query": "小明", "verdict": "blocked:名字"},
            {"tool": "web_search", "query": "第二次", "verdict": "second_call"},
        ]
        self.assertEqual(ambient_search.looked_up(records), [("何意味 意思", ({"url": "u"},)), ("鎖暝 一圖流", ())])
        self.assertEqual(ambient_search.looked_up(None), [])

    def test_wired_after_ambient_generation(self):
        import inspect
        from llm.ambient import ambient_reply

        source = inspect.getsource(ambient_reply)
        self.assertIn("ambient_knowledge.collect_lookups(ambient_search.looked_up(", source)
        self.assertLess(source.index("await _generate(inputs"), source.index("collect_lookups("))
        self.assertLess(source.index("collect_lookups("), source.index('if outcome == "insult"'), "不管有沒有開口都收")



class AskaiLookupSightingsTests(CollectSightingsTests):
    """/askai 這題查過的詞（沿用上面那組頻道、開關、清單）：詞在問句裡原樣出現才收，問意思與查事實都算。"""

    def sightings(self, looked, question, channel=100):
        return ak.askai_lookup_sightings(looked, question, guild=self.guild,
                                         channel=self.channels.get(channel) or self.threads.get(channel),
                                         interaction_id=4242, user_id=7, at=NOW)

    def test_a_meaning_lookup_said_in_the_question_is_collected(self):
        top = ({"url": "https://a.example"},)
        (row,) = self.sightings([("何意味 梗 意思", top)], "群組裡一直有人講何意味，那是什麼")
        self.assertEqual((row.term, row.origin, row.query, row.results, row.message_id, row.author_id, row.seen_on),
                         ("何意味", "askai", "何意味 梗 意思", top, 4242, 7, TODAY))
        self.assertEqual(row.quote, "群組裡一直有人講何意味，那是什麼")

    def test_a_fact_lookup_said_in_the_question_is_collected_too(self):
        (row,) = self.sightings([("鳴潮 白銀 評價", ())], "白銀好玩嗎")
        self.assertEqual((row.term, row.origin, row.query), ("白銀", "askai", "鳴潮 白銀 評價"))

    def test_every_term_of_a_query_said_in_the_question_is_collected(self):
        rows = self.sightings([("新聯邦 婭婭 劇情", ()), ("婭婭 意思", ())], "新聯邦的婭婭是誰")
        self.assertEqual([(r.term, r.query, r.message_id) for r in rows],
                         [("新聯邦", "新聯邦 婭婭 劇情", 4242), ("婭婭", "新聯邦 婭婭 劇情", 4242), ("婭婭", "婭婭 意思", 4242)],
                         "每個詞一筆；兩次查詢收到同一個詞由寫入那邊去重")

    def test_askai_lookups_that_should_not_be_collected(self):
        cases = {
            "只剩遊戲名字與泛用字": ([("鳴潮 攻略 版本", ())], "鳴潮攻略版本"),
            "查事實的群友名字": ([("小明 鳴潮", ())], "小明玩鳴潮嗎"),
            "問句裡沒有這個詞": ([("割韭菜 意思", ())], "最近大家在講什麼梗"),
            "群友的名字": ([("小明 是誰", ())], "小明是誰啊"),
            "群友的名字加別的字": ([("小明哥 意思", ())], "小明哥是什麼意思"),
            "查詢字裡有群友的名字（走 Hermes 的紀錄沒有名字檢查的結果）": ([("何意味 小明 意思", ())], "何意味是啥"),
        }
        for label, (looked, question) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.sightings(looked, question), [])
        self.assertEqual(self.sightings([("何意味 意思", ())], "何意味是啥", channel=500), [], "清單裡的頻道")
        self.assertEqual(self.sightings([("何意味 意思", ())], "何意味是啥", channel=202), [], "私人討論串")
        self.assertEqual(ak.askai_lookup_sightings([("何意味 意思", ())], "何意味是啥", guild=None, channel=None,
                                                   interaction_id=1, user_id=7, at=NOW), [], "私訊裡的 /askai")
        self.switch.knowledge_mode = "off"
        self.assertEqual(self.sightings([("何意味 意思", ())], "何意味是啥"), [], "開關關著")

    def test_only_real_web_and_intel_searches_count(self):
        web = [
            {"tool": "web_search", "query": "何意味 意思", "kind": "general", "result_urls": ["https://a", "https://b"]},
            {"tool": "web_search", "query": "Taipei", "kind": "weather"},
            {"tool": "web_search", "query": "1 USD to TWD", "kind": "currency"},
            {"tool": "web_search", "query": "小明 意思", "kind": "general", "name_check": "名字"},
            {"tool": "web_search", "arguments": "{}", "error": "query 不能是空的"},
        ]
        intel = [{"tool": "search", "query": "鎖暝 意思", "result_ids": ["ptt:1"]}, {"tool": "fetch", "result_ids": ["ptt:1"]},
                 {"tool": "search", "query": ""}]
        self.assertEqual(ak.askai_looked_up(web, intel),
                         [("何意味 意思", ({"url": "https://a"}, {"url": "https://b"})), ("鎖暝 意思", ())])
        self.assertEqual(ak.askai_looked_up((), ()), [])

    def test_an_odd_interaction_never_stops_askai(self):
        with self.assertLogs(ak.logger, "WARNING"):
            ak.collect_askai_lookups("何意味是啥", SimpleNamespace(guild=self.guild, channel=self.channels[100]),
                                     web_calls=[{"tool": "web_search", "query": "何意味 意思", "kind": "general"}],
                                     intel_calls=())

    def test_what_a_hermes_chat_looked_up_is_collected_too(self):
        from commands import llm_commands as lc
        hermes = [{"tool": "web_search", "query": "何意味 是什麼意思", "kind": "general"}, {"tool": "search", "query": "何意味"}]
        mine = {"tool": "web_search", "query": "本地查的", "kind": "general"}
        with mock.patch.object(lc.ambient_knowledge, "collect_askai_lookups") as collect:
            lc._collect_lookups("何意味是啥", object(), {"calls": [{"tool": "search", "query": "情報"}]},
                                SimpleNamespace(calls=[mine]), SimpleNamespace(lookups=hermes))
        kwargs = collect.call_args.kwargs
        self.assertEqual([mine, *hermes], kwargs["web_calls"])
        self.assertEqual([{"tool": "search", "query": "情報"}, *hermes], kwargs["intel_calls"])

    def test_wired_after_each_askai_generation(self):
        import inspect
        from commands import llm_commands as lc

        source = inspect.getsource(lc.LLMCommands._handle_askai_request)
        self.assertEqual(2, source.count("_collect_lookups(question, interaction, intel_meta, web_tools"),
                         "高階沒答改用本地時，兩次查過的都收")
        self.assertIn("_collect_lookups(question, interaction, intel_meta, web_tools, inputs.claude)", source,
                      "交給 Hermes 的那題查過什麼由轉送端點記在 claude.lookups")
        self.assertIn("ambient_knowledge.collect_askai_lookups(", inspect.getsource(lc._collect_lookups))


class SlangSightingsTests(CollectSightingsTests):
    """群內流行語：人格 agent 寫的佐證要一則一則核對。"""

    def row(self, mid, author, content, channel=100, *, thread=None, deleted=False):
        return {"message_id": str(mid), "guild_id": "1", "channel_id": str(channel), "thread_id": str(thread) if thread else None,
                "author_id": str(author), "content": content, "created_at": datetime(2026, 11, 20, 23, 0, tzinfo=APP_TZ),
                "is_deleted": deleted}

    def test_checked_evidence_from_two_people_becomes_sightings(self):
        evidence = {"484": {"7": ["1", "2"], "8": ["3"]}}
        rows = {"1": self.row(1, 7, "這也 484"), "2": self.row(2, 7, "沒講到"), "3": self.row(3, 8, "484 喔", thread=201)}
        found = ak.slang_sightings(evidence, rows, guild=self.guild)
        self.assertEqual([(s.term, s.origin, s.message_id, s.author_id, s.channel_id, s.thread_id) for s in found],
                         [("484", "slang", 1, 7, 100, None), ("484", "slang", 3, 8, 100, 201)])
        self.assertEqual(found[0].seen_on, date(2026, 11, 20), "日期是那則訊息的，不是這一輪的")

    def test_evidence_that_does_not_check_out_is_dropped(self):
        rows = {"1": self.row(1, 7, "這也 484"),
                "2": self.row(2, 9, "484", ),                      # 不是那個人講的
                "3": self.row(3, 8, "484", deleted=True),           # 被刪了
                "4": self.row(4, 8, "484", channel=500),            # 排除的頻道
                "5": self.row(5, 8, "484", thread=202),             # 私人討論串
                "6": self.row(6, 8, "完全沒提")}                      # 原文沒有這個詞
        evidence = {"484": {"7": ["1"], "8": ["2", "3", "4", "5", "6", "missing"]}}
        self.assertEqual(ak.slang_sightings(evidence, rows, guild=self.guild), [], "核對完只剩一個人：不收")

    def test_nothing_is_collected_when_switched_off_or_unset(self):
        evidence = {"484": {"7": ["1"], "8": ["3"]}}
        rows = {"1": self.row(1, 7, "484"), "3": self.row(3, 8, "484")}
        self.switch.knowledge_mode = "off"
        self.assertEqual(ak.slang_sightings(evidence, rows, guild=self.guild), [])
        self.assertEqual(ak.collect_slang(self.guild, {}), 0)
        self.switch.knowledge_mode = "dry_run"
        self.excluded = None
        self.assertEqual(ak.slang_sightings(evidence, rows, guild=self.guild), [])

    def test_maintenance_reuses_even_an_empty_slang_result(self):
        from llm.persona.agent import publish
        from llm.storage import raw_message_store

        rows = {"1": self.row(1, 7, "484"), "3": self.row(3, 8, "484")}
        with mock.patch.object(publish, "guild_group_slang_evidence") as compute, \
                mock.patch.object(raw_message_store, "messages_by_id", return_value=rows) as read, \
                mock.patch.object(ak, "KnowledgeStore") as store:
            store.return_value.add_sightings.return_value = 2
            self.assertEqual(0, ak.collect_slang(self.guild, {}, {}))
            read.assert_not_called()
            self.assertEqual(2, ak.collect_slang(self.guild, {}, {"484": {"7": ["1"], "8": ["3"]}}))
            read.assert_called_once_with({"1", "3"})
            compute.assert_not_called()

    def test_collect_reads_the_evidence_and_writes(self):
        from llm.persona.agent import publish
        from llm.storage import raw_message_store

        store = SimpleNamespace(add_sightings=mock.Mock(return_value=2))
        rows = {"1": self.row(1, 7, "484"), "3": self.row(3, 8, "484")}
        with mock.patch.object(publish, "guild_group_slang_evidence", lambda gid, names: {"484": {"7": ["1"], "8": ["3"]}}), \
                mock.patch.object(raw_message_store, "messages_by_id", lambda ids: {k: v for k, v in rows.items() if k in ids}), \
                mock.patch.object(ak, "KnowledgeStore", lambda: store):
            self.assertEqual(ak.collect_slang(self.guild, {"7": ["甲"]}), 2)
        (written,) = store.add_sightings.call_args.args
        self.assertEqual([s.message_id for s in written], [1, 3])


class JsonValueTests(unittest.TestCase):
    """`llm.prompt.answer_line.json_value`：晚上、早上收 Hermes 的結果與幾個抽取器共用的取法。"""

    def test_shapes_models_write(self):
        from llm.prompt.answer_line import json_value

        self.assertEqual({"a": 1}, json_value('{"a": 1}'))
        self.assertEqual({"a": {"b": [1]}}, json_value('```json\n{"a": {"b": [1]}}\n```'))
        self.assertEqual({"a": 1}, json_value('好的，結果如下：\n{"a": 1}\n以上。'))
        self.assertEqual([{"x": 1}], json_value('<think>想一下 [1, 2]</think>\n[{"x": 1}]', list))
        self.assertEqual([1], json_value("說明 [1] 結尾", list))
        self.assertIsNone(json_value("<think>{\"a\": 1}", dict), "沒收尾的思考區塊整段都是思考")
        self.assertIsNone(json_value('{"a": 1', dict))
        quoted = '[{"quote": "一直吐 <think> 停不下來"}, {"quote": "後面才寫 </think>"}, {"quote": "第三項"}]'
        self.assertEqual(3, len(json_value(quoted, list)), "字串值裡照抄的 <think> 不能當成思考拿掉")
        self.assertEqual([{"q": "<think>"}], json_value('<think>先想</think>\n[{"q": "<think>"}]', list))
        self.assertIsNone(json_value("[1, 2]", dict), "要 dict 給 list 回 None")
        self.assertIsNone(json_value("", list))
        with self.assertRaises(ValueError):
            json_value("{}", str)



class NightJsonTests(unittest.TestCase):
    """晚上、早上交回來的 JSON 一項一項驗，壞的那項丟掉、其他照收；三份工作說明寫了每個欄位。"""

    ITEM = {"ref": "c1", "decision": "write", "kind": "public", "category": "meme", "meaning": "原意",
            "web_evidence": [{"url": "https://a.example/1", "quote": "照抄的原文", "page_date": "2026-11-20"}],
            "message_evidence": [{"ref": "m1", "quote": "群友說的"}]}

    def test_a_broken_item_drops_only_that_item(self):
        import json

        broken = dict(self.ITEM, ref="c2", category="sports")              # 類別不認得
        unknown = dict(self.ITEM, ref="c9")                                # 不在這一批
        bad_date = dict(self.ITEM, ref="c3", event_date="昨天")
        runaway = dict(self.ITEM, ref="c4", meaning="字" * 5000)           # 寫不停
        twice = dict(self.ITEM, meaning="重複的第二項")
        text = "好的，結果如下：\n```json\n" + json.dumps({"items": [self.ITEM, broken, unknown, bad_date, runaway, twice,
                                                                     "not a dict"]}, ensure_ascii=False) + "\n```\n以上。"
        parsed = ak.parse_night_items(text, {"c1", "c2", "c3", "c4"})
        self.assertTrue(parsed.readable)
        self.assertEqual(["c1"], [item.ref for item in parsed.items])
        self.assertEqual("原意", parsed.items[0].meaning, "同一個代號只收第一項")
        self.assertEqual(6, parsed.dropped)
        self.assertEqual(date(2026, 11, 20), parsed.items[0].web_evidence[0].page_date)
        self.assertFalse(ak.parse_night_items("查不到，抱歉", {"c1"}).readable)
        self.assertFalse(ak.parse_night_items('{"result": []}', {"c1"}).readable)

    def test_skip_items_need_only_the_reason_and_refs_have_a_shape(self):
        parsed = ak.parse_night_items('{"items": [{"ref": "d1", "decision": "skip", "skip_reason": "查不到"},'
                                      ' {"ref": "x1", "decision": "skip"}, {"ref": "v1", "decision": "maybe"}]}',
                                      {"d1", "x1", "v1"})
        self.assertEqual(["d1"], [item.ref for item in parsed.items])
        bad_ref = dict(self.ITEM, message_evidence=[{"ref": "q1", "quote": "x"}])
        self.assertEqual([], ak.parse_night_items(json.dumps({"items": [bad_ref]}), {"c1"}).items,
                         "訊息佐證只能指 m 代號")

    def test_morning_events_need_sources_from_this_pack(self):
        import json

        good = {"date": "2026-11-28", "title": "新卡池", "summary": "摘要", "category": "game", "sources": ["s1", "s2"],
                "entities": [{"name": "某公司", "aliases": ["某司"]}], "same_as": "e1"}
        stray = dict(good, sources=["s1", "s9"])
        political = dict(good, category="politics")
        nowhere = dict(good, sources=[])
        unknown_event = dict(good, same_as="e7")
        parsed = ak.parse_morning_events(json.dumps({"events": [good, stray, political, nowhere, unknown_event]}),
                                         {"s1", "s2"}, {"e1"})
        self.assertEqual(1, len(parsed.items))
        self.assertEqual(date(2026, 11, 28), parsed.items[0].event_date)
        self.assertEqual(4, parsed.dropped)

    def test_the_job_instructions_name_every_field_and_say_tags_are_data(self):
        def names(model):
            return {field.alias or name for name, field in model.model_fields.items()}

        night = names(ak.NightItem) | names(ak.WebEvidenceItem) | names(ak.MessageEvidenceItem)
        morning = names(ak.MorningEvent) | names(ak.MorningEntity)
        for path, fields in ((ak.NIGHT_JOB_PATH, night), (ak.LOCAL_DRAFT_PATH, night), (ak.MORNING_JOB_PATH, morning)):
            text = path.read_text(encoding="utf-8")
            self.assertIn("標籤裡是資料", text, path.name)
            missing = [name for name in fields if f'"{name}"' not in text]
            self.assertEqual([], missing, f"{path.name} 沒寫到這些欄位")
        self.assertEqual(set(ak._CATEGORY_LABELS), set(ak.Category.__args__), "類別跟中文對照同一組")

    def test_every_kind_keeps_its_group_usage(self):
        # 公開的詞群裡也常有自己的用法（語氣、放在句子哪裡），要不要寫由工作說明管，讀進來不清
        usage = "群裡多半拿來自嘲"
        items = [dict(self.ITEM, ref=f"c{i}", kind=kind, group_usage=usage)
                 for i, kind in enumerate(("public", "group", "both"), start=1)]
        items.append({"ref": "c4", "decision": "write", "category": "meme", "meaning": "原意", "group_usage": usage})
        parsed = ak.parse_night_items(json.dumps({"items": items}, ensure_ascii=False), {"c1", "c2", "c3", "c4"})
        self.assertEqual({"c1": usage, "c2": usage, "c3": usage, "c4": usage},
                         {item.ref: item.group_usage for item in parsed.items}, "沒寫 kind 的（當 public）也照收")

    def test_the_work_packages_say_how_long_a_daytime_line_is(self):
        """工作說明叫它把最重要的放在解釋開頭；字數寫在工作包開頭，跟白天截的是同一個設定。"""
        from sys_settings.llm_settings import KnowledgeJobSettings

        s = KnowledgeJobSettings(inject_line_chars=123)
        night = ak.night_package([], now=NOW, quality=ak.quality_for(0.0, s), settings=s, events=[])
        term = ak.PackTerm(ref="c1", key="何意味", term="何意味", spellings=("何意味",))
        local = ak.local_package(term, now=NOW, settings=s, results=[], pages={})
        for package in (night, local):
            head = package.split("\n\n", 1)[0]
            self.assertIn("最多 123 字", head)
            # 一行實際的樣子：開頭有日期、解釋與用法之間有接句，這些字也算在上限裡
            self.assertIn("「詞（類別，日期）：解釋。群裡的用法：用法」", head)
            self.assertIn(f"約佔 {ak._DAY_HEAD_CHARS} 字", head)
            self.assertIn(f"大約 {123 - ak._DAY_HEAD_CHARS} 字以內", head)

    def test_an_entry_written_to_the_stated_room_is_not_cut(self):
        """開頭講的「解釋加用法大約幾個字以內」照著排，白天那一行不會被截：開頭與接句佔的字沒有少算。"""
        from sys_settings.llm_settings import KnowledgeJobSettings

        room = KnowledgeJobSettings().inject_line_chars - ak._DAY_HEAD_CHARS
        term = "深塔挑戰聲骸系統"           # 中文的候選詞最長八個字，類別挑字最多的
        full = entry(1, term, category="name", first_seen=date(2026, 11, 20), meaning="解" * (room // 2),
                     usage="用" * (room - room // 2))
        line = ak.line_for(ak.Match(term, term, full), today=TODAY)
        self.assertTrue(line.endswith("用" * 5), line[-12:])

    def test_the_work_packages_cap_the_web_evidence_per_term(self):
        """程式每項只核對前幾則網頁佐證：這個數寫在兩種工作包的開頭，晚上的工作說明列舉開頭有什麼時也提到。"""
        from sys_settings.llm_settings import KnowledgeJobSettings

        s = KnowledgeJobSettings()
        night = ak.night_package([], now=NOW, quality=ak.quality_for(0.0, s), settings=s, events=[])
        term = ak.PackTerm(ref="c1", key="何意味", term="何意味", spellings=("何意味",))
        local = ak.local_package(term, now=NOW, settings=s, results=[], pages={})
        for package in (night, local):
            head = package.split("\n\n", 1)[0]
            self.assertIn(f"每個詞最多交 {ak._WEB_PER_ITEM} 則網頁佐證", head)
            self.assertIn("最有把握的放前面", head)
        opening = next(line for line in ak.NIGHT_JOB_PATH.read_text(encoding="utf-8").splitlines()
                       if line.startswith("- 開頭："))
        self.assertIn("最多交幾則網頁佐證", opening)

    def test_a_name_already_written_side_by_side_is_not_changed_again(self):
        """專有名詞的重查：<current> 已經並列寫了同名的、這次沒查到別的，要它填 same（不然每次重查都再取代一次）。"""
        rule = next(line for line in ak.NIGHT_JOB_PATH.read_text(encoding="utf-8").splitlines()
                    if line.startswith("- v 開頭、類別是 name 的"))
        self.assertIn("<current> 已經把同名的並列寫進去", rule)
        self.assertTrue(rule.endswith('算意思沒變，changed 填 "same"。'), rule[-40:])

    def test_one_character_aliases_are_dropped_and_the_item_kept(self):
        """一個字的別名白天不單獨算、留著只會撞到別的詞：丟掉那個別名，這一項照樣收。"""
        item = dict(self.ITEM, aliases=["4", " ", "四八四", " A ", "何意味？"])
        parsed = ak.parse_night_items(json.dumps({"items": [item]}, ensure_ascii=False), {"c1"})
        self.assertEqual([["四八四", "何意味？"]], [i.aliases for i in parsed.items])
        self.assertEqual(0, parsed.dropped)

    def test_proper_nouns_are_a_category_rechecked_yearly(self):
        from sys_settings.llm_settings import KnowledgeJobSettings

        s = KnowledgeJobSettings()
        self.assertIn("name", ak.Category.__args__)
        self.assertEqual("專有名詞", ak.category_label("name"))
        self.assertIn("name", ak.LOCAL_DRAFT_FORMAT["json_schema"]["schema"]["properties"]["items"]["items"]
                      ["properties"]["category"]["enum"], "本地模型的輸出格式也收")
        self.assertEqual(365, s.ttl_days_by_category["name"])
        self.assertLessEqual(set(s.proper_noun_categories), set(ak.Category.__args__))
        self.assertLessEqual(set(s.ttl_days_by_category), set(ak.Category.__args__), "設定裡的類別都是認得的")
        for path in (ak.NIGHT_JOB_PATH, ak.LOCAL_DRAFT_PATH):
            text = path.read_text(encoding="utf-8")
            listed = text.split("category 只能填其中一個：", 1)[1].split("\n", 1)[0]
            self.assertEqual([], [c for c in ak.Category.__args__ if c not in listed], f"{path.name} 的類別清單少了")



def _night_item(**fields):
    base = {"ref": "c1", "decision": "write", "kind": "public", "category": "meme", "meaning": "原意"}
    return ak.NightItem.model_validate({**base, **fields})


class VerifyTests(unittest.TestCase):
    """程式核對夜間交回的東西：訊息與網頁佐證、寫進去的字、時間對不對、夠不夠升級。"""

    def setUp(self):
        from sys_settings.llm_settings import KnowledgeJobSettings
        self.settings = KnowledgeJobSettings()
        self.own = {"m1": ak.PackMessage("m1", 101, 7, 1, TODAY, "何意味啦這個太好笑", frozenset()),
                    "m2": ak.PackMessage("m2", 102, 8, 1, TODAY, "x", frozenset())}
        # 資料庫裡的原文帶提及、送出去的那份沒有：核對時提及當雜訊拿掉，照送出去那份寫的引文也對得上
        self.rows = {"101": {"guild_id": "1", "content": "何意味啦 <@123> 這個太好笑", "is_deleted": False},
                     "102": {"guild_id": "1", "content": "何意味", "is_deleted": False}}

    def check(self, evidence, rows=None, guild=1):
        item = _night_item(kind="group", message_evidence=evidence)
        return ak.check_messages(item, needles=["何意味"], own=self.own, rows=self.rows if rows is None else rows,
                                 main_guild_id=guild, min_chars=8)

    def test_message_evidence(self):
        (ok,) = self.check([{"ref": "m1", "quote": "何意味啦這個太好笑"}])
        self.assertTrue(ok.ok, ok.note)
        self.assertEqual((101, 7), (ok.message_id, ok.author_id))
        (short,) = self.check([{"ref": "m2", "quote": "何意味"}])
        self.assertTrue(short.ok, "訊息本來就比下限短：整則照抄也算")
        cases = {
            "代號不是這個詞的訊息": self.check([{"ref": "m9", "quote": "何意味啦這個太好笑"}]),
            "訊息不在了或被刪了": self.check([{"ref": "m1", "quote": "何意味啦這個太好笑"}],
                                    rows={"101": dict(self.rows["101"], is_deleted=True)}),
            "不是主伺服器的訊息": self.check([{"ref": "m1", "quote": "何意味啦這個太好笑"}], guild=2),
            "訊息裡沒有這個詞": self.check([{"ref": "m1", "quote": "這個太好笑了啦啦啦"}],
                                   rows={"101": {"guild_id": "1", "content": "這個太好笑了啦啦啦"}}),
            "引文對不上訊息原文": self.check([{"ref": "m1", "quote": "何意味是新的梗喔喔喔"}]),
        }
        for note, (result,) in cases.items():
            self.assertFalse(result.ok, note)
            self.assertEqual(note, result.note)

    def test_a_space_after_an_at_in_what_comes_back_does_not_change_the_checks(self):
        original = "何意味啦 @someone 這個太好笑"
        own = {"m1": ak.PackMessage("m1", 101, 7, 1, TODAY, original, frozenset())}
        rows = {"101": {"guild_id": "1", "content": original, "is_deleted": False}}
        item = _night_item(kind="group", message_evidence=[{"ref": "m1", "quote": "何意味啦 @ someone 這個太好笑"}])
        (check,) = ak.check_messages(item, needles=["何意味"], own=own, rows=rows, main_guild_id=1, min_chars=8)
        self.assertTrue(check.ok, check.note)
        self.assertTrue(ak.copies_messages("他說@ someone 這個太好笑", [original], 12), "多一個空白不算換句話說")

    @staticmethod
    def fetch_page(got):
        from services.search import text as text_module

        async def run():
            with mock.patch.object(text_module, "fetch", mock.AsyncMock(return_value=got)) as fetch:
                page = await ak.fetch_page(object(), "https://a.example/x")
            return page, fetch.await_args.kwargs
        return asyncio.run(run())

    def test_pages_are_read_the_same_way_as_the_read_webpage_tool(self):
        from sys_settings.search_settings import SEARCH_SETTINGS
        from utils import safe_fetch

        html = '<html><head><meta charset="big5"><title>網路用語</title></head><body><nav>首頁 選單</nav>' \
               '<p>何意味是網路用語，</p><p>意思是「什麼意思」。</p>' + "<p>補充說明。" * 10 + "</p></body></html>"
        page, kwargs = self.fetch_page(safe_fetch.Fetched(html.encode("big5"), status=200, content_type="text/html",
                                                          final_url="https://a.example/y"))
        self.assertIn("何意味是網路用語", page.text, "照網頁寫的編碼解碼")
        self.assertIn("網路用語", page.text.split("何意味")[0], "標題也算在比對的全文裡")
        self.assertNotIn("選單", page.text, "導覽列跟讀網頁工具一樣拿掉")
        self.assertEqual(("", "https://a.example/y"), (page.note, page.final_url))
        self.assertEqual((SEARCH_SETTINGS.webpage_max_bytes, SEARCH_SETTINGS.webpage_timeout_seconds,
                          SEARCH_SETTINGS.webpage_read_timeout_seconds, True),
                         (kwargs["max_bytes"], kwargs["timeout"], kwargs["read_timeout"], kwargs["truncate"]),
                         "上限與時限跟讀網頁工具同一份")
        self.assertEqual(safe_fetch.PAGE_ACCEPT, kwargs["headers"]["Accept"])

    def test_the_page_is_normalized_off_the_event_loop(self):
        import threading
        from utils import safe_fetch

        threads, real = [], ak.page_from_web

        def record(page):
            threads.append(threading.get_ident())
            return real(page)
        with mock.patch.object(ak, "page_from_web", record):
            page, _ = self.fetch_page(safe_fetch.Fetched(("<p>" + "何意味是網路用語" * 10 + "</p>").encode(), status=200,
                                                         content_type="text/html; charset=utf-8"))
        self.assertIn("何意味是網路用語", page.text)
        self.assertNotEqual(threading.main_thread().ident, threads[0], "整頁正規化吃 CPU，不在 event loop 上算")

    def test_pages_that_cannot_be_used_become_notes(self):
        from utils import safe_fetch

        cases = {"refused": safe_fetch.Fetched(None, "內部位址", "refused"),
                 "too_big": safe_fetch.Fetched(None, "太大", "too_big"),
                 "不是網頁": safe_fetch.Fetched(b"%PDF", status=200, content_type="application/pdf"),
                 "沒有內文": safe_fetch.Fetched(b"<html><script>x()</script></html>", status=200, content_type="text/html")}
        for note, got in cases.items():
            with self.subTest(note):
                page, _ = self.fetch_page(got)
                self.assertEqual("", page.text)
                self.assertIn(note, page.note)

    def test_a_stored_copy_is_compared_however_short_it_is(self):
        """scraper 存的那份是完整的文件：只有圖的公告（內文空的、只剩標題）、一兩句的樓層也拿來比，引文在裡面就過；
        上網讀到的短頁照舊當成沒有內文。"""
        from services.search.text import WebPage

        floor_text = "何意味就是看不懂的意思啦，最近大家都在講"
        self.assertLess(len(ak._squash(floor_text)), ak._MIN_PAGE_CHARS)
        read = {"https://o.example/news/1": WebPage("https://o.example/news/1", "何意味聯動活動開跑公告", "", stored=True),
                "https://f.example/Co.php?sn=2": WebPage("https://f.example/Co.php?sn=2", "", floor_text, stored=True),
                "https://w.example/short": WebPage("https://w.example/short", "何意味聯動活動開跑公告", floor_text)}
        pages = {url: ak.page_from_web(page) for url, page in read.items()}
        item = _night_item(web_evidence=[{"url": "https://o.example/news/1", "quote": "何意味聯動活動開跑"},
                                         {"url": "https://f.example/Co.php?sn=2", "quote": "何意味就是看不懂的意思啦"},
                                         {"url": "https://w.example/short", "quote": "何意味就是看不懂的意思啦"}])
        notice, floor, online = ak.check_web(item, needles=["何意味"], pages=pages, member_urls=set(), min_chars=8)
        self.assertTrue(notice.ok, notice.note)
        self.assertTrue(floor.ok, floor.note)
        self.assertEqual((False, "頁面沒有內文（可能要跑程式才看得到）"), (online.ok, online.note))
        self.assertTrue(pages["https://w.example/short"].unreadable, "上網讀到的空殼照舊可以改用搜尋摘要")
        self.assertIn("何意味聯動活動開跑公告", pages["https://o.example/news/1"].readable)
        empty = ak.page_from_web(WebPage("https://o.example/news/2", "", " \n", stored=True))
        self.assertEqual(("", "存的那份沒有文字"), (empty.text, empty.note))

    def test_web_evidence(self):
        text = ak._squash("何意味是網路用語，意思是「什麼意思」，最早出自某部動畫的台詞，後來變成迷因。")
        pages = {"https://a.example/1": ak.Page(text, "", "https://a.example/1"),
                 "https://b.example/2": ak.Page("", "抓不到（gone：HTTP 404）", "https://b.example/2"),
                 "https://www.c.example/3": ak.Page(ak._squash("跟這個詞無關的頁面內容"), "", "https://www.c.example/3")}

        def check(url, quote, members=()):
            item = _night_item(web_evidence=[{"url": url, "quote": quote}])
            (result,) = ak.check_web(item, needles=["何意味"], pages=pages, member_urls=set(members), min_chars=8)
            return result

        self.assertTrue(check("https://a.example/1", "何意味是網路用語…最早出自某部動畫的台詞").ok, "被截斷的引文分段比對")
        self.assertFalse(check("https://a.example/1", "何意味是網路用語…這段頁面裡根本沒有").ok)
        self.assertFalse(check("https://a.example/1", "網路用語").ok, "太短的引文不算證據")
        self.assertEqual("抓不到（gone：HTTP 404）", check("https://b.example/2", "何意味是網路用語").note)
        self.assertEqual("頁面裡沒有這個詞", check("https://www.c.example/3", "跟這個詞無關的頁面").note)
        self.assertEqual("c.example", check("https://www.c.example/3", "x").site)
        mine = check("https://a.example/1", "何意味是網路用語，意思是", members=[ak.url_key("https://A.example/1/")])
        self.assertTrue(mine.ok and mine.member_link, "群友自己貼的照樣核對、標出來")
        shared = check("https://a.example/1", "何意味是網路用語，意思是",
                       members=ak.message_urls("看這個 http://www.a.example/1?utm_source=line 。"))
        self.assertTrue(shared.member_link, "群友貼的是 http、帶追蹤參數的寫法也算同一頁")

    def test_pages_that_cannot_be_read_are_checked_against_the_search_snippet(self):
        """打不開的頁（被擋、要跑程式才看得到）改用搜尋結果裡同一頁的摘要核對；讀到了卻對不上的不改用摘要。"""
        from dataclasses import replace

        from llm.retrievers.web.searxng import WebResult
        snippet = "笑死是網路用語，表示某件事好笑到極點，常見於社群留言"
        pages = {"https://zh.wikipedia.org/wiki/笑死": ak.Page("", "抓不到（retry：HTTP 429）", "", unreadable=True),
                 "https://short.example/r": ak.Page("", "抓不到（refused：HTTP 403）", "https://moved.example/real",
                                                    unreadable=True),
                 "https://empty.example/a": ak.Page("", "頁面沒有內文（可能要跑程式才看得到）", "https://empty.example/a",
                                                    unreadable=True),
                 "https://read.example/b": ak.Page(ak._squash("這頁讀到了，笑死是一種感嘆詞"), "", "https://read.example/b"),
                 "https://named.example/c": ak.Page("", "網址裡有群友的名字或帳號（名字），不抓", "https://named.example/c")}
        results = [WebResult("笑死 - 維基百科", "http://zh.wikipedia.org/wiki/笑死/?utm_source=x", snippet, "bing"),
                   WebResult("笑死", "https://empty.example/a", "跟引文無關的摘要：笑死", "bing"),
                   WebResult("笑死", "https://read.example/b", snippet, "bing"),
                   WebResult("笑死", "https://named.example/c", snippet, "bing"),
                   WebResult("笑死", "https://moved.example/real", snippet, "bing")]

        def check(url, quote):
            item = _night_item(web_evidence=[{"url": url, "quote": quote}])
            web = ak.check_web(item, needles=["笑死"], pages=pages, member_urls=set(), min_chars=8)
            (result,) = ak.check_snippets(web, needles=["笑死"], pages=pages, results=results, min_chars=8, today=TODAY)
            return result

        passed = check("https://zh.wikipedia.org/wiki/笑死", "表示某件事好笑到極點")
        self.assertTrue(passed.ok, "網址照 url_key 比：http、結尾斜線、追蹤參數不同的也是同一頁")
        self.assertEqual(("snippet", "照搜尋摘要核對（2026-11-26）"), (passed.via, passed.note))
        self.assertIn(snippet, passed.snippet, "存下當時那段摘要")
        evidence = passed.evidence(9)
        self.assertEqual(("snippet", True), (evidence.checked_via, evidence.verified))
        self.assertIn(snippet, evidence.snippet)
        self.assertEqual("snippet", passed.summary()["via"], "執行紀錄也看得出是照摘要核對的")
        self.assertNotIn(snippet, json.dumps(passed.summary(), ensure_ascii=False), "紀錄不存摘要原文")
        self.assertTrue(check("https://short.example/r", "表示某件事好笑到極點").ok, "轉址後的網址對上也算同一頁")
        self.assertFalse(check("https://empty.example/a", "表示某件事好笑到極點").ok, "摘要裡沒有這段引文")
        self.assertIn("引文對不上搜尋摘要", check("https://empty.example/a", "表示某件事好笑到極點").note)
        read = check("https://read.example/b", "表示某件事好笑到極點")
        self.assertEqual((False, "引文對不上頁面", "page"), (read.ok, read.note, read.via), "讀到了卻對不上：不改用摘要")
        self.assertFalse(check("https://named.example/c", "表示某件事好笑到極點").ok, "自己決定不抓的不改用摘要")
        pages["https://zh.wikipedia.org/wiki/別的頁"] = ak.Page("", "抓不到（retry：HTTP 429）", "", unreadable=True)
        self.assertIn("搜尋結果裡也沒有這一頁", check("https://zh.wikipedia.org/wiki/別的頁", "表示某件事好笑到極點").note)
        two = [passed, replace(passed, url="https://zh.m.wikipedia.org/wiki/笑死", site="wikipedia.org")]
        self.assertFalse(ak.promotable("public", two, [], problems=[], mismatch=False, settings=self.settings)[0],
                         "照摘要通過的同一個網站兩頁也只算一個")

    def test_evidence_urls_with_member_names_are_screened_like_the_read_webpage_tool(self):
        from sys_settings.search_settings import SearchSettings

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        async def run(mode):
            fetched, cache = [], {}

            async def fake_fetch(session, url):
                fetched.append(url)
                return ak.Page("x" * 50, "", url)
            with mock.patch.object(ak, "fetch_page", fake_fetch), \
                    mock.patch("sys_settings.search_settings.SEARCH_SETTINGS", SearchSettings(webpage_name_check=mode)), \
                    self.assertLogs(ak.logger, "INFO"):
                await ak._fetch_pages(ak.NightDeps(session_factory=Session),
                                      ["https://x.example/q?name=%E7%B3%AF%E7%B3%AF", "https://y.example/ok"], cache,
                                      member_parts=["糯糯"])
            return fetched, cache

        fetched, _ = asyncio.run(run("record"))
        self.assertEqual(2, len(fetched), "預設只記一行、照抓")
        fetched, cache = asyncio.run(run("block"))
        self.assertEqual(["https://y.example/ok"], fetched, "擋的模式下網址有群友名字的不抓")
        self.assertIn("群友的名字", cache["https://x.example/q?name=%E7%B3%AF%E7%B3%AF"].note)

    def test_one_page_that_raises_only_costs_that_page(self):
        """網址是模型寫的：讀其中一頁時丟例外，只有那頁算讀不到（可以改用搜尋摘要），同一批別的頁照樣拿得到。
        往外丟的話，這一批已經付錢查好的結論都不會寫。"""
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        bad, good = "https://bad.example/secret-path", "https://good.example/ok"

        async def fake_fetch(session, url):
            if url == bad:
                raise OverflowError("Python int too large")
            return ak.Page("x" * 50, "", url)

        async def run():
            cache = {}
            with mock.patch.object(ak, "fetch_page", fake_fetch), self.assertLogs(ak.logger, "DEBUG") as logs:
                await ak._fetch_pages(ak.NightDeps(session_factory=Session), [bad, good], cache, member_parts=[])
            return cache, logs.records

        cache, records = asyncio.run(run())
        self.assertEqual("x" * 50, cache[good].text, "別的頁照樣讀到")
        self.assertEqual("", cache[bad].text)
        self.assertTrue(cache[bad].unreadable, "算去抓了但讀不到：晚上那輪可以改用搜尋摘要")
        self.assertIn("OverflowError", cache[bad].note)
        self.assertEqual(1, len([r for r in records if r.levelno == logging.WARNING]))
        assert_only_in_debug(self, records, [bad, "bad.example"], summary="當成讀不到")

    def test_evidence_urls_with_member_names_stay_out_of_info_logs(self):
        from sys_settings.search_settings import SearchSettings

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        async def fake_fetch(session, url):
            return ak.Page("x" * 50, "", url)

        url = "https://x.example/q?name=%E7%B3%AF%E7%B3%AF"

        async def run():
            with mock.patch.object(ak, "fetch_page", fake_fetch), \
                    mock.patch("sys_settings.search_settings.SEARCH_SETTINGS", SearchSettings(webpage_name_check="block")), \
                    self.assertLogs(ak.logger, "DEBUG") as logs:
                await ak._fetch_pages(ak.NightDeps(session_factory=Session), [url], {}, member_parts=["糯糯"])
            return logs.records

        records = asyncio.run(run())
        self.assertEqual(1, len([r for r in records if r.levelno >= logging.INFO]), "INFO 留一行：找到什麼、抓不抓")
        # 網址裡有群友的名字：主機名也不進 INFO
        assert_only_in_debug(self, records, [url, "x.example"], summary="不抓")

    def test_time_mismatch_edges(self):
        """時間對不上＝群裡 fresh_days 天內才開始講，有日期的網頁佐證卻都超過 stale_days 天：多半是撞名的舊東西。"""
        old, recent = TODAY.replace(year=TODAY.year - 3), TODAY.replace(month=1)
        kw = dict(fresh_days=7, stale_days=730)
        self.assertTrue(ak.time_mismatch(TODAY, TODAY, [old], **kw))
        self.assertFalse(ak.time_mismatch(TODAY, TODAY, [old, recent], **kw), "有一個近的就不擋")
        self.assertFalse(ak.time_mismatch(date(2026, 10, 1), TODAY, [old], **kw), "群裡講很久了：不擋")
        self.assertFalse(ak.time_mismatch(TODAY, TODAY, [None], **kw), "沒有日期的不算")
        self.assertTrue(ak.time_mismatch(TODAY - timedelta(days=7), TODAY, [TODAY - timedelta(days=731)], **kw),
                        "剛好 7 天、剛好過 730 天")
        self.assertFalse(ak.time_mismatch(TODAY, TODAY, [TODAY - timedelta(days=730)], **kw))

    def test_content_checks(self):
        parts = ["糯糯"]

        def problems(**fields):
            return ak.content_problems(_night_item(**fields), settings=self.settings, member_parts=parts,
                                       package_texts=["今天又是何意味的一天大家都在說這個梗真的很好笑耶"])

        self.assertEqual([], problems(meaning="網路用語，意思是什麼意思。"))
        self.assertTrue(any("網址" in p for p in problems(meaning="看 https://a.example")))
        self.assertTrue(any("網址" in p for p in problems(meaning="問 <@123> 就知道")))
        self.assertTrue(any("網址" in p for p in problems(meaning="寫成 `code`")))
        self.assertTrue(any("名字" in p for p in problems(meaning="糯糯常說的話")))
        self.assertTrue(any("照抄" in p for p in problems(kind="group",
                                                        group_usage="群裡常說今天又是何意味的一天大家都在說這個梗真的很好笑")))
        self.assertTrue(any("超過" in p for p in problems(meaning="字" * (self.settings.meaning_max_chars + 1))))
        self.assertTrue(any("沒有解釋" in p for p in problems(meaning="")))
        clash = ak.content_problems(_night_item(aliases=["老黃"]), settings=self.settings, member_parts=parts,
                                    package_texts=[], colliding=["老黃"])
        self.assertTrue(any("撞到別的詞" in p for p in clash))

    def test_promotion_rules(self):
        web = lambda site, ok=True, member=False: ak.Check(ok, url=f"https://{site}/x", site=site, member_link=member)
        msg = lambda author, ok=True: ak.Check(ok, message_id=1, author_id=author)

        def judge(kind, webs=(), msgs=(), problems=(), mismatch=False):
            return ak.promotable(kind, list(webs), list(msgs), problems=problems, mismatch=mismatch,
                                 settings=self.settings)[0]

        self.assertTrue(judge("public", [web("a.example"), web("b.example")]))
        self.assertFalse(judge("public", [web("a.example"), web("a.example")]), "同一個網站兩頁只算一個")
        self.assertFalse(judge("public", [web("a.example"), web("b.example", member=True)]), "群友自己貼的不算")
        self.assertFalse(judge("public", [web("a.example"), web("b.example", ok=False)]))
        self.assertTrue(judge("group", msgs=[msg(1), msg(2)]))
        self.assertFalse(judge("group", msgs=[msg(1), msg(1)]), "同一個人講兩次不夠")
        self.assertFalse(judge("group", msgs=[msg(1), msg(2, ok=False)]))
        self.assertFalse(judge("both", [web("a.example"), web("b.example")], [msg(1)]), "兩者都有的兩樣都要")
        self.assertTrue(judge("both", [web("a.example"), web("b.example")], [msg(1), msg(2)]))
        self.assertFalse(judge("public", [web("a.example"), web("b.example")], mismatch=True))
        self.assertFalse(judge("public", [web("a.example"), web("b.example")], problems=["解釋有群友的名字"]))

    def test_subdomains_and_mobile_sites_are_one_site(self):
        """「兩個不同網站」照網域數：同一個網站的子網域、手機版只算一個，一個來源湊不出兩個網站。"""
        same = [("https://zh.wikipedia.org/wiki/X", "https://zh.m.wikipedia.org/wiki/X"),
                ("https://zh.moegirl.org.cn/X", "https://mzh.moegirl.org.cn/X"),
                ("https://forum.gamer.com.tw/C.php?bsn=1", "https://home.gamer.com.tw/artwork.php?sn=2"),
                ("https://www.example.co.jp/a", "https://news.example.co.jp/b"),
                ("https://WWW.Example.com./a", "https://example.com/b")]
        for first, second in same:
            self.assertEqual(ak.site_of(first), ak.site_of(second), (first, second))
        self.assertEqual("gamer.com.tw", ak.site_of("https://forum.gamer.com.tw/x"))
        self.assertEqual("wikipedia.org", ak.site_of("https://zh.m.wikipedia.org/wiki/X"))
        self.assertNotEqual(ak.site_of("https://a.example/1"), ak.site_of("https://b.example/2"))
        self.assertNotEqual(ak.site_of("https://a.com.tw/1"), ak.site_of("https://b.com.tw/2"))
        self.assertEqual("203.0.113.5", ak.site_of("http://203.0.113.5/x"), "IP 照原樣")
        self.assertEqual("", ak.site_of("not a url"))
        pages = {url: ak.Page(ak._squash(PAGE), "", url) for url in ("https://zh.wikipedia.org/wiki/X",
                                                                      "https://zh.m.wikipedia.org/wiki/X")}
        item = _night_item(web_evidence=[{"url": url, "quote": "何意味是網路用語，意思是"} for url in pages])
        web = ak.check_web(item, needles=["何意味"], pages=pages, member_urls=set(), min_chars=8)
        self.assertTrue(all(c.ok for c in web))
        self.assertFalse(ak.promotable("public", web, [], problems=[], mismatch=False, settings=self.settings)[0],
                         "同一個網站的電腦版與手機版不算兩個網站")



class RecheckChoiceTests(unittest.TestCase):
    """今晚重查哪幾條（`senses_to_recheck`）：群友問過的專有名詞在前、到期的接著，同一條只排一次，總數照每晚的上限。"""

    @staticmethod
    def due(sense_id, term="某角色", questions=(), category="name"):
        from llm.storage.knowledge_store import DueSense
        return DueSense(sense_id=sense_id, term_id=sense_id, term=term, kind="public", meaning="某遊戲的角色",
                        group_usage="", category=category, questions=tuple(questions))

    def test_only_questions_about_the_term_itself_count(self):
        self.assertTrue(ak.asked_about(self.due(1, questions=[("asked", "某角色", "某角色是誰")])))
        self.assertTrue(ak.asked_about(self.due(1, questions=[("askai", "某角色", "請問某角色是什麼")])))
        # /askai 同一個來源也記這題查過、問句裡有的詞：問的是別的事就不算
        self.assertFalse(ak.asked_about(self.due(1, questions=[("askai", "某角色", "某角色強不強，要不要抽")])))
        self.assertFalse(ak.asked_about(self.due(1, questions=[("askai", "某角色", "某武器是什麼")])))
        self.assertTrue(ak.asked_about(self.due(1, questions=[("askai", "某角色", "某角色強不強"),
                                                              ("asked", "某角色", "某角色是誰")])))
        self.assertFalse(ak.asked_about(self.due(1)))
        # /askai 的問句常用空白接別的要求：切開的每一段也各看一次
        self.assertTrue(ak.asked_about(self.due(1, questions=[("askai", "某角色", "某角色是誰 列出他的事蹟 拍過什麼影片")])))
        self.assertTrue(ak.asked_about(self.due(1, questions=[("askai", "某角色", "幫我查一下 某角色是誰")])))
        self.assertFalse(ak.asked_about(self.due(1, questions=[("askai", "某角色", "某角色強不強 某武器是什麼")])),
                         "切開的那段問的是別的詞")

    def test_asked_ones_first_then_due_ones_up_to_the_nightly_limit(self):
        from sys_settings.llm_settings import KnowledgeJobSettings

        s = KnowledgeJobSettings()
        asked = self.due(1, questions=[("asked", "某角色", "某角色是誰")])
        lookup_only = self.due(2, questions=[("askai", "某角色", "某角色強不強")])
        due = [self.due(10 + i, category="meme") for i in range(s.recheck_per_night)]
        store = _NightStore(due=[*due[:2], asked, *due[2:]], asked=[lookup_only, asked])
        picked = ak.senses_to_recheck(store, s, NOW)
        self.assertEqual([1, *[d.sense_id for d in due]][:s.recheck_per_night], [d.sense_id for d in picked],
                         "問過的在前、兩邊都有的只排一次、只查過沒問的不排")
        (call,) = [k for n, _a, k in store.calls if n == "senses_due"]
        self.assertEqual(s.recheck_per_night, call["limit"])


class _NightStore:
    """記下呼叫的夜間資料庫：候選、草稿、到期重查照設定回，寫的方法只記下來。"""

    WRITES = ("upsert_term", "add_alias", "write_sense", "confirm_draft", "set_sense_status", "add_evidence", "add_event",
              "upsert_entity", "add_event_sources", "refresh_heat", "supersede_sense", "mark_rechecked", "retire_draft", "refresh_sense")

    def __init__(self, *, candidates=(), drafts=(), due=(), asked=(), dry_runs=5, empty_dry_runs=0, manual=()):
        self.calls = []
        self.candidates, self.drafts, self.due, self.asked = list(candidates), list(drafts), list(due), list(asked)
        # 照跑不寫做完的晚上那輪各核對了幾項：dry_runs 晚各一項、empty_dry_runs 晚什麼都沒送
        self.dry_nights = [1] * dry_runs + [0] * empty_dry_runs
        self.manual = set(manual)
        self.finished = {}
        self.progress = []
        self.marked = []
        self.outcomes = []

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return {"upsert_term": 50, "write_sense": 60, "confirm_draft": True, "set_sense_status": True,
                    "refresh_heat": (1, 0), "add_event": 70, "upsert_entity": 80, "supersede_sense": 61,
                    "mark_rechecked": True, "refresh_sense": True, "retire_draft": True}.get(name)
        return record

    def names(self):
        return [name for name, _a, _k in self.calls]

    def count_runs(self, kind, *, mode, status="done", min_checked=0):
        return sum(checked >= min_checked for checked in self.dry_nights)

    def start_run(self, kind, *, mode):
        self.calls.append(("start_run", (kind,), {"mode": mode}))
        return 9

    def candidate_keys(self, **kwargs):
        self.calls.append(("candidate_keys", (), kwargs))
        return list(self.candidates)

    def pending_drafts(self, *, limit):
        return list(self.drafts)

    def senses_due(self, *args, **kwargs):
        self.calls.append(("senses_due", args, kwargs))
        return list(self.due)

    def senses_asked_about(self, *args, **kwargs):
        self.calls.append(("senses_asked_about", args, kwargs))
        return list(self.asked)

    def samples_for(self, keys, *, limit):
        return {}

    def mark_checked(self, keys, run_id, *, up_to_id, outcome):
        self.marked.append((tuple(keys), up_to_id))
        self.outcomes.append(outcome)

    def progress_run(self, run_id, **fields):
        self.progress.append(fields)

    def finish_run(self, run_id, **fields):
        self.finished = fields

    def events_between(self, start, end):
        return []

    def runs_since(self, since, **kwargs):
        return []

    def find_term(self, text):
        if text in self.manual:
            from llm.storage.knowledge_store import Term
            return Term(5, text, "public", False, "manual")
        return None


class _Jobs:
    def __init__(self):
        self.rows = {}
        self.updates = []

    def add(self, job):
        self.rows[job.job_id] = job

    def update(self, job_id, expect=None, **fields):
        self.updates.append((job_id, expect, fields))
        return True


class _Runner:
    """假的 HermesJobs：run 照順序交回排好的結果，排的是例外就丟出來。"""

    def __init__(self, *results):
        self.results = list(results)
        self.specs = []
        self.cleaned = []

    async def run(self, spec, on_started=None):
        self.specs.append(spec)
        if on_started:
            await on_started("run-1")
        result = self.results.pop(0) if self.results else None
        if isinstance(result, Exception):
            raise result
        result.job_id = spec.job_id
        return result

    async def cleanup(self, job_id, run_id=None, profile=None):
        self.cleaned.append((job_id, run_id))


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


GUILD_ID, OWNER = 1, 999
PAGE = ("何意味是網路用語，意思是「這是什麼意思」，常見於社群平台的留言區，用來表示看不懂對方在說什麼。" * 2)


def _found(results=(), *, error=None, engines="yahoo,duckduckgo", silent=(), down=False, top_up=...):
    """搜尋回的結果（真的 `WebRetrievalOutcome`，沒查成的判定要看它的 meta）。`silent` 是沒回應的引擎（名稱, 原因）；
    `down` 是 search-mcp 那一趟沒走完；`top_up` 是補查那一趟自己壞了沒（原因或 None，給了才有補查的紀錄）。"""
    from llm.retrievers.web.searxng import WebRetrievalOutcome
    meta = {"error": error, "engines": engines, "unresponsive_engines": [list(item) for item in silent]}
    if down:
        meta.update(error="搜尋服務連不上或逾時（ConnectError）", not_searched=True)
    if top_up is not ...:
        meta["fallback"] = {"attempted": True, "result_count": 0, "error": None, "broken": top_up}
    return WebRetrievalOutcome(results=list(results), answers=[], meta=meta)


_ALL_SILENT = [("yahoo", "timeout"), ("duckduckgo", "CAPTCHA")]
#: 這次沒查成的幾種樣子（search-mcp 不通、SearXNG 逾時、回 5xx、要用的引擎全沒回應、主搜與補查都沒查成）
NOT_SEARCHED_CASES = {
    "search-mcp 不通": dict(down=True),
    "SearXNG 逾時": dict(error="timeout"),
    "SearXNG 回 5xx": dict(error="http_502"),
    "要用的引擎全沒回應": dict(silent=_ALL_SILENT),
    "主搜的引擎全沒回應、補查也逾時": dict(silent=_ALL_SILENT, top_up="timeout"),
}
#: 查過了、沒有結果的幾種樣子（引擎都回了；一個回 0 筆、另一個被擋；主搜的引擎全沒回應但補查正常回 0 筆）
SEARCHED_EMPTY_CASES = {
    "引擎都回了、0 筆": dict(),
    "一個引擎回 0 筆、另一個被擋": dict(silent=[("duckduckgo", "CAPTCHA")]),
    "主搜的引擎全沒回應、補查正常回 0 筆": dict(silent=_ALL_SILENT, top_up=None),
}


def _sample(sid, mid, *, origin="asked", channel=10, thread=None, guild=GUILD_ID, author=7, quote="", query="", results=()):
    from llm.storage.knowledge_store import CandidateSample
    return CandidateSample(id=sid, term="何意味", origin=origin, seen_on=TODAY, guild_id=guild, channel_id=channel,
                           thread_id=thread, message_id=mid, author_id=author, quote=quote, query=query, results=results)


def _candidate(key="何意味", samples=(), last_id=20):
    from llm.storage.knowledge_store import Candidate
    return Candidate(term_key=key, spellings=(key,), origins=("asked",), people=3, times=5, first_seen=TODAY,
                     last_seen=TODAY, last_id=last_id, samples=tuple(samples))


def _result(output="", *, status="completed", failure=None, error=None, spent=0.3):
    from services.hermes_jobs import JobResult
    return JobResult(job_id="", status=status, output=output, spent_usd=spent, failure=failure, error=error)


def _answer(*items):
    return json.dumps({"items": list(items)}, ensure_ascii=False)


GOOD_ITEM = {"ref": "c1", "decision": "write", "kind": "public", "category": "meme", "meaning": "網路用語，表示看不懂。",
             "web_evidence": [{"url": "https://a.example/1", "quote": "何意味是網路用語，意思是"},
                              {"url": "https://b.example/2", "quote": "常見於社群平台的留言區"}]}


class EveningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from llm.storage.knowledge_store import KnowledgeStore  # noqa: F401
        from sys_settings.llm_settings import KnowledgeJobSettings

        self.settings = KnowledgeJobSettings()
        channels = {10: SimpleNamespace(id=10, type="text", parent_id=None, category_id=None),
                    11: SimpleNamespace(id=11, type="text", parent_id=None, category_id=None)}
        guild = SimpleNamespace(id=GUILD_ID, owner_id=OWNER, get_channel_or_thread=channels.get, get_channel=channels.get,
                                channels=list(channels.values()), threads=[])
        other = SimpleNamespace(id=2, owner_id=5, get_channel_or_thread=channels.get, get_channel=channels.get)
        self.bot = SimpleNamespace(guilds=[other, guild])
        self.rows = {"101": {"guild_id": "1", "content": "何意味 <@555> 這是改過的內容", "author_id": "7", "is_deleted": False},
                     "102": {"guild_id": "1", "content": "笑死何意味啦這梗也太好笑", "author_id": "8", "is_deleted": False},
                     "103": {"guild_id": "1", "content": "何意味被刪掉的", "author_id": "9", "is_deleted": True},
                     "104": {"guild_id": "1", "content": "何意味在排除的頻道", "author_id": "9", "is_deleted": False}}
        # 103 被刪、104 在排除的頻道、105 在快取裡找不到的討論串、106 在別的伺服器：送出前都要濾掉
        self.samples = [_sample(1, 101), _sample(2, 102, origin="lookup", author=8, query="何意味 是什麼意思",
                                                   results=({"title": "何意味", "url": "https://x.example", "snippet": "摘要"},)),
                        _sample(3, 103), _sample(4, 104, channel=11), _sample(5, 105, channel=10, thread=12),
                        _sample(6, 106, guild=2)]
        self.alerts = []
        self.spendable = [1.6]
        self.pool_spent, self.promised = 0.0, 0.0
        patches = [
            mock.patch.object(ak, "collecting", return_value={11}),
            mock.patch.object(ak, "_not_ready", return_value=None),
            mock.patch.object(ak, "_budget_today", side_effect=self._budget),
            mock.patch.object(ak, "_research_promised", side_effect=self._promised),
            mock.patch.object(ak, "_job_usage", mock.AsyncMock(return_value=None)),
            mock.patch.object(ak, "_messages_by_id", side_effect=lambda ids: {i: r for i, r in self.rows.items() if i in ids}),
            mock.patch.object(ak, "_earliest_mention", return_value={}),
            mock.patch.object(ak, "_member_parts", return_value=["糯糯"]),
            mock.patch.object(ak, "fetch_page", side_effect=self._page),
            mock.patch("utils.discord_members.bot_owner_id", return_value=OWNER),
            mock.patch.object(ak.owner_alerts, "emit", side_effect=lambda *a, **k: self.alerts.append(a) or True),
            mock.patch.object(ak.owner_alerts, "inform"),
            mock.patch.object(ak.owner_alerts, "resolve"),
            mock.patch.object(ak.owner_alerts, "active", return_value=[]),
            mock.patch.object(ak, "invalidate"),
            mock.patch.object(ak.switches, "current", side_effect=lambda: SimpleNamespace(knowledge_mode=self.mode)),
            mock.patch("llm.retrievers.intel.client.remote_search_web", side_effect=self._search),
            mock.patch.object(ak, "_sleep", new_callable=mock.AsyncMock),
        ]
        self.mode = "dry_run"
        self.searched = []
        self.search_results = []
        self.search_reply = None        # 給了就照這組參數回（`_found` 的參數），沒給回 `self.search_results`
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        ak._OUTCOMES.clear()

    async def _budget(self, provider="claude"):
        # 每問一次用量帳拿掉一個，剩最後一個就一直回它
        value = self.spendable.pop(0) if len(self.spendable) > 1 else self.spendable[0]
        return SimpleNamespace(nightly_usd=value, total_usd=200.0, spent_usd=self.pool_spent)

    async def _promised(self):
        return self.promised

    async def _page(self, session, url, **kwargs):
        if "a.example" in url or "b.example" in url:
            return ak.Page(ak._squash(PAGE), "", url)
        if "blocked.example" in url:
            return ak.Page("", "抓不到（refused：HTTP 403）", url, unreadable=True)
        return ak.Page("", "抓不到（gone：HTTP 404）", url)

    async def _search(self, query):
        self.searched.append(query)
        if self.search_reply is not None:
            return _found(**self.search_reply)
        return _found(self.search_results)

    def deps(self, store, runner):
        return ak.NightDeps(store=store, jobs=_Jobs(), runner=runner, settings=self.settings, now=lambda: NOW,
                            session_factory=_Session)

    async def run_evening(self, store, runner, **kw):
        deps = self.deps(store, runner, **kw)
        outcome = await ak.run_evening(self.bot, deps=deps, deadline=NOW + timedelta(hours=1))
        return outcome, deps

    async def test_switched_off_or_no_exclusion_list_never_touches_the_store(self):
        store = mock.MagicMock()
        with mock.patch.object(ak, "collecting", return_value=None):
            outcome = await ak.run_evening(self.bot, deps=self.deps(store, _Runner()), deadline=NOW)
        self.assertEqual("skipped", outcome.status)
        self.assertEqual([], store.mock_calls)

    async def test_claude_switched_off_by_the_owner_writes_no_run(self):
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        with mock.patch.object(ak, "_not_ready", return_value="provider_off"):
            outcome, _ = await self.run_evening(store, _Runner())
        self.assertEqual("skipped", outcome.status)
        self.assertNotIn("start_run", store.names())

    async def test_missing_keys_fail_the_run_and_tell_the_owner(self):
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        with mock.patch.object(ak, "_not_ready", return_value="no_nightly_key"):
            outcome, _ = await self.run_evening(store, _Runner())
        self.assertEqual(("failed", "no_nightly_key"), (outcome.status, outcome.failure))
        self.assertEqual("failed", store.finished["status"])
        self.assertEqual("no_nightly_key", store.finished["detail"]["failure"])
        self.assertEqual([("knowledge", "evening")], [a[:2] for a in self.alerts])
        self.assertEqual("failed", ak.last_outcomes()["evening"].status, "面板不用按重測就看得到")

    async def test_only_readable_live_messages_go_out_and_without_discord_ids(self):
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        runner = _Runner(_result(_answer({"ref": "c1", "decision": "skip", "skip_reason": "查不到"})))
        await self.run_evening(store, runner)
        (spec,) = runner.specs
        text = spec.input
        self.assertIn("這是改過的內容", text, "改過的用現在的內容")
        self.assertNotIn("被刪掉的", text)
        self.assertNotIn("排除的頻道", text)
        self.assertNotIn("555", text, "提及的 id 拿掉")
        for raw_id in ("101", "102", "999", str(GUILD_ID * 1000)):
            self.assertNotIn(f"={raw_id}", text)
        self.assertNotIn("author", text)
        self.assertIn('<lookup query="何意味 是什麼意思">', text)
        self.assertIn("標籤裡的群友訊息", text)
        drops = store.finished["detail"]["drops"]
        self.assertEqual({"deleted": 1, "excluded": 1, "missing_channel": 1, "other_guild": 1}, drops)
        self.assertEqual(spec.instructions, ak.NIGHT_JOB_PATH.read_text(encoding="utf-8").strip(),
                         "工作說明是說明檔；工作包只在 input")
        self.assertEqual(("nightly", "knowledge_evening", spec.job_id), (spec.charge.workspace, spec.charge.feature,
                                                                         spec.charge.ref))
        from sys_settings import tool_access
        self.assertEqual(tool_access.wire_names(tool_access.allowed_tools("nightly", "system")), spec.allowed_tools,
                         "放行的工具照授權表的夜間那列登記給轉送端點")
        # 用量帳靠 job- 開頭認出夜間工作叫的網搜備援，才算進夜間的次數與錢；也要能當 Hermes 的 session id
        self.assertEqual("job-nightly-r9-b1", spec.job_id)
        from services.hermes_jobs import check_job_id
        check_job_id(spec.job_id)
        from services.claude_usage import NIGHTLY, Charge, is_nightly_job
        self.assertTrue(is_nightly_job(spec.charge), "用量帳要認得晚上這件，才照夜間今天的額度擋")
        self.assertTrue(is_nightly_job(Charge(NIGHTLY, "web_fallback", ref=spec.job_id)), "它叫的網搜備援也算夜間")
        self.assertEqual([(("何意味",), 20)], store.marked, "skip 的也算查過")

    async def test_candidates_whose_samples_all_drop_are_not_sent_or_marked(self):
        gone = _candidate(key="消失詞", samples=[_sample(7, 103)], last_id=30)
        store = _NightStore(candidates=[gone])
        runner = _Runner()
        outcome, _ = await self.run_evening(store, runner)
        self.assertEqual([], runner.specs)
        self.assertEqual([], store.marked)
        self.assertEqual("done", outcome.status)
        self.assertEqual(1, store.finished["detail"]["emptied"])

    async def test_dry_run_writes_nothing_but_records_what_would_be_promoted(self):
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        runner = _Runner(_result(_answer(GOOD_ITEM)))
        outcome, deps = await self.run_evening(store, runner)
        self.assertEqual("done", outcome.status)
        self.assertEqual([], [n for n in store.names() if n in _NightStore.WRITES])
        (item,) = store.finished["detail"]["items"]
        self.assertTrue(item["promote"], item["reasons"])
        self.assertEqual("網路用語，表示看不懂。", item["meaning"])
        ak.invalidate.assert_not_called()
        (job_id, expect, fields) = deps.jobs.updates[-1]
        self.assertEqual(("running", "done", None), (expect, fields["status"], fields["topic"]),
                         "工作表那一列從跑中到做完、題目清掉")

    async def test_same_question_after_online_write_is_blind_and_only_records_the_pair(self):
        """線上已查完的詞也能比。重讀當時的樣本，保留原核對結果，另一份解釋不進正式詞庫。"""
        settings = SimpleNamespace(knowledge_mode="on", knowledge_local_compare_mode="on",
                                   knowledge_local_draft_mode="on", claude_mode="on")
        runner = _Runner(_result(_answer(GOOD_ITEM)))
        online = _NightStore(candidates=[_candidate(samples=self.samples)])
        with mock.patch.object(ak.switches, "current", return_value=settings), \
                mock.patch("llm.client.gpu_gate.yield_to_foreground", new_callable=mock.AsyncMock):
            result, deps = await self.run_evening(online, runner)
            self.assertEqual(result.written, 1)
            snapshot = json.loads(json.dumps(online.finished["detail"]))
            self.assertNotIn("改過的內容", str(snapshot))
            store = deps.store = _NightStore()
            store.runs_since = lambda *a, **kw: [{"kind": "evening", "status": "done", "id": 42, "detail": snapshot}]
            store.comparison_runs = mock.Mock(return_value=[])
            store.samples_by_ids = mock.Mock(return_value={"何意味": self.samples[:2]})
            self.search_results = [_web("何意味", f"https://{site}.example/1", "摘要") for site in ("a", "b")]
            local = SimpleNamespace(chat_with_tools=mock.AsyncMock(return_value=SimpleNamespace(
                content=_answer(dict(GOOD_ITEM, meaning="表示疑惑的網路用語。")))))

            async def compare():
                await ak.local_drafts(self.bot.guilds[-1], deadline=NOW + timedelta(hours=1),
                                      model="本地", deps=deps, llm=local, search=self._search)

            await compare()
            local.chat_with_tools.assert_awaited_once()
            prompt = local.chat_with_tools.await_args.kwargs["messages"][1]["content"]
            self.assertIn("改過的內容", prompt)
            self.assertNotIn(GOOD_ITEM["meaning"], prompt)
            self.assertEqual(1, len(runner.specs))
            self.assertNotIn("candidate_keys", store.names())
            self.assertEqual([], store.marked)
            self.assertFalse(set(store.names()) & set(store.WRITES))
            self.assertIn(("start_run", ("local",), {"mode": "dry_run"}), store.calls)
            self.assertEqual("compare", store.finished["detail"]["reason"])
            self.assertEqual((1, 0), (store.finished["checked"], store.finished["written"]))
            store.comparison_runs.return_value = [store.finished]
            pair, = await ak.comparison_pairs(store)
            self.assertEqual(("本地", "表示疑惑的網路用語。"), (pair["model"], pair["meaning"]))
            self.assertEqual((42, "claude", GOOD_ITEM["meaning"]), (pair["online"]["run_id"],
                             pair["online"]["provider"], pair["online"]["meaning"]))
            self.assertTrue(pair["promote"])
            self.assertGreaterEqual(pair["elapsed_seconds"], 0)
            # 達標後即使另有新詞也不再跑。修改過的上下文也不能拿來充當同一題。
            deps.settings = self.settings.model_copy(update={"local_compare_target": 1})
            await compare()
            store.comparison_runs.return_value = []
            self.rows["101"]["content"] = "何意味 改成完全不同的問題"
            await compare()
            local.chat_with_tools.assert_awaited_once()

    async def test_write_mode_promotes_through_the_store_and_skips_hand_written_terms(self):
        self.mode = "on"
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        await self.run_evening(store, _Runner(_result(_answer(GOOD_ITEM))))
        (write,) = [c for c in store.calls if c[0] == "write_sense"]
        sense, evidence = write[1]
        self.assertTrue(write[2]["promote"])
        self.assertEqual((50, "nightly"), (sense.term_id, sense.source))
        self.assertEqual(2, sum(e.verified for e in evidence))
        ak.invalidate.assert_called()
        self.assertIn("refresh_heat", store.names())
        manual = _NightStore(candidates=[_candidate(samples=self.samples)], manual={"何意味"})
        await self.run_evening(manual, _Runner(_result(_answer(GOOD_ITEM))))
        self.assertNotIn("write_sense", manual.names())
        self.assertEqual("manual", manual.finished["detail"]["items"][0]["written"])

    async def test_on_waits_for_three_dry_run_nights_and_not_for_backups(self):
        """備份不排程、手動跑：照跑不寫做完 3 晚就寫入，不看備份有沒有成功、也不為備份發警告。"""
        self.mode = "on"
        store = _NightStore(candidates=[_candidate(samples=self.samples)], dry_runs=2)
        outcome, _ = await self.run_evening(store, _Runner(_result(_answer(GOOD_ITEM))))
        self.assertEqual("dry_run", outcome.mode)
        self.assertNotIn("write_sense", store.names())
        self.assertIn("2 晚", store.finished["detail"]["mode_note"])
        store = _NightStore(candidates=[_candidate(samples=self.samples)], dry_runs=3)
        outcome, _ = await self.run_evening(store, _Runner(_result(_answer(GOOD_ITEM))))
        self.assertEqual("on", outcome.mode)
        self.assertIn("write_sense", store.names())
        self.assertIsNone(store.finished["detail"]["mode_note"])
        self.assertNotIn(("knowledge", "backup"), [a[:2] for a in self.alerts])

    async def test_dry_run_nights_that_sent_nothing_do_not_count(self):
        """沒有要查的詞、樣本都濾掉、錢不夠一批的晚上什麼結果都沒看到：不算在「照跑不寫做完幾晚」裡。"""
        self.mode = "on"
        store = _NightStore(candidates=[_candidate(samples=self.samples)], dry_runs=2, empty_dry_runs=5)
        outcome, _ = await self.run_evening(store, _Runner(_result(_answer(GOOD_ITEM))))
        self.assertEqual("dry_run", outcome.mode)
        self.assertNotIn("write_sense", store.names())
        self.assertIn("2 晚", store.finished["detail"]["mode_note"])

    async def test_drafts_are_confirmed_when_they_pass_and_retired_when_not(self):
        from llm.storage.knowledge_store import Draft
        self.mode = "on"
        draft = Draft(sense_id=33, term_id=3, term="何意味", kind="public", meaning="本地寫的", group_usage="",
                      category="meme", last_id=40)
        store = _NightStore(drafts=[draft])
        store.samples_for = lambda keys, limit: {"何意味": self.samples[:2]}
        await self.run_evening(store, _Runner(_result(_answer(dict(GOOD_ITEM, ref="d1")))))
        (confirm,) = [c for c in store.calls if c[0] == "confirm_draft"]
        self.assertEqual((33, 3), (confirm[1][0], confirm[1][1].term_id))
        self.assertEqual([(("何意味",), 40)], store.marked)
        store = _NightStore(drafts=[draft])
        await self.run_evening(store, _Runner(_result(_answer({"ref": "d1", "decision": "skip", "skip_reason": "錯的"}))))
        self.assertIn(("retire_draft", (33,), {}), store.calls)

    async def test_words_left_unchecked_at_the_wrap_up_come_back_the_next_night(self):
        """收尾時還沒查完的寫 unchecked：跟沒交回來一樣，不標查過、草稿不退役；skip 才是查過、決定不寫。"""
        from llm.storage.knowledge_store import Draft
        self.mode = "on"
        draft = Draft(sense_id=33, term_id=3, term="何意味", kind="public", meaning="本地寫的", group_usage="",
                      category="meme", last_id=40)
        store = _NightStore(drafts=[draft], candidates=[_candidate(key="笑死", samples=[_sample(2, 102)], last_id=21)])
        store.samples_for = lambda keys, limit: {"何意味": self.samples[:1]}
        self.rows["102"]["content"] += " 笑死"
        runner = _Runner(_result(_answer({"ref": "d1", "decision": "unchecked"}, {"ref": "c1", "decision": "unchecked"})))
        await self.run_evening(store, runner)
        self.assertEqual([], store.marked)
        self.assertNotIn("retire_draft", store.names(), "草稿留著等下一晚")
        self.assertEqual([], store.finished["detail"]["items"])
        self.assertEqual(2, store.finished["detail"]["batches"][0]["unchecked"])
        self.assertIn("unchecked", ak.NIGHT_WRAP_UP)
        self.assertNotIn("寫 skip", ak.NIGHT_WRAP_UP.replace("不要寫 skip", ""), "收尾的話不能叫它把沒查完的寫成 skip")
        self.assertIn('"decision": "unchecked"', ak.NIGHT_JOB_PATH.read_text(encoding="utf-8"))

    async def test_money_comes_from_the_ledger_and_each_batch_gets_its_share(self):
        many = [_candidate(key=f"詞{i}", samples=[_sample(100 + i, 101)], last_id=i) for i in range(10)]
        for c in many:
            self.rows["101"]["content"] += f" {c.term_key}"
        store = _NightStore(candidates=many)
        self.spendable = [2.0, 1.4, 0.5]          # 開頭、第一批前、第二批前（第一批之後用量帳上剩的）
        runner = _Runner(_result(_answer()), _result(_answer()))
        outcome, _ = await self.run_evening(store, runner)
        self.assertEqual(1, len(runner.specs), "第二批的錢不到門檻就停")
        first = runner.specs[0]
        # 8 是一批的詞數（terms_per_batch），10 個詞分兩批
        self.assertAlmostEqual((1.4 - self.settings.morning_usd) * 8 / 10, first.budget_usd, places=3,
                               msg="照用量帳現在剩的（先替早上留一份）照詞數分")
        self.assertEqual("money", outcome.failure)
        self.assertEqual(2, outcome.left_over)
        self.assertIn(("knowledge", "budget"), [a[:2] for a in self.alerts])

    async def test_many_words_and_modest_money_still_send_the_batches_the_money_covers(self):
        """照詞數分到的不到一批的下限、但剩的還夠一批：給下限照送，剩的不夠一批才停。"""
        s = self.settings
        many = [_candidate(key=f"詞{i}", samples=[_sample(100 + i, 101)], last_id=i) for i in range(20)]
        for c in many:
            self.rows["101"]["content"] += f" {c.term_key}"
        store = _NightStore(candidates=many)
        # 開頭、第一批前、第二批前、第三批前：(1.2 − 早上那份) × 8 ÷ 20 不到一批的下限
        self.spendable = [1.2, 1.2, 0.85, 0.5]
        self.assertLess((1.2 - s.morning_usd) * s.terms_per_batch / 20, s.min_batch_usd)
        runner = _Runner(_result(_answer()), _result(_answer()), _result(_answer()))
        outcome, _ = await self.run_evening(store, runner)
        self.assertEqual([s.min_batch_usd, s.min_batch_usd], [spec.budget_usd for spec in runner.specs])
        self.assertEqual(("money", 4), (outcome.failure, outcome.left_over), "剩的不到一批才停")

    async def test_a_failed_batch_is_not_marked_and_quota_stops_the_run(self):
        many = [_candidate(key=f"詞{i}", samples=[_sample(100 + i, 101)], last_id=i) for i in range(10)]
        for c in many:
            self.rows["101"]["content"] += f" {c.term_key}"
        store = _NightStore(candidates=many)
        self.spendable = [5.0]
        runner = _Runner(_result("", status="failed", failure=("claude_quota", "pool")), _result(_answer()))
        outcome, _ = await self.run_evening(store, runner)
        self.assertEqual(1, len(runner.specs), "這期總額滿了整輪停")
        self.assertEqual([], store.marked)
        self.assertEqual(("failed", "quota"), (outcome.status, outcome.failure))
        self.assertIn(("knowledge", "evening"), [a[:2] for a in self.alerts])

    async def test_switching_during_a_round_keeps_both_batches_on_the_original_budget_and_model(self):
        many = [_candidate(key=f"詞{i}", samples=[_sample(100 + i, 101)], last_id=i) for i in range(10)]
        for c in many:
            self.rows["101"]["content"] += f" {c.term_key}"
        runner = _Runner(_result(_answer()), _result(_answer()))
        deps = ak.NightDeps(store=_NightStore(candidates=many), jobs=_Jobs(), runner=runner,
                            now=lambda: NOW, session_factory=_Session)
        switch = SimpleNamespace(knowledge_mode="dry_run", knowledge_provider="openai")
        models = {"openai": ("g1", "g2"), "claude": ("c1", "c2")}

        async def budget(provider):
            switch.knowledge_provider = "claude"
            models["openai"] = ("g3", "g4")
            return await self._budget(provider)

        with mock.patch.object(ak.switches, "current", return_value=switch), \
                mock.patch.object(ak, "nightly_models", side_effect=lambda provider, **kw: models[provider]), \
                mock.patch.object(ak, "_budget_today", side_effect=budget) as read:
            await ak.run_evening(self.bot, deps=deps)
        self.assertEqual([mock.call("openai")] * 3, read.await_args_list)
        self.assertEqual([("openai", "g1")] * 2, [(spec.charge.provider, spec.model) for spec in runner.specs])

    async def test_money_promised_to_research_is_not_spent_by_the_night(self):
        # 這期總額剩 1.5，乾爹確認過的研究還要 1.2：夜間只剩 0.3，不到一批
        self.spendable, self.pool_spent, self.promised = [1.6], 198.5, 1.2
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        runner = _Runner(_result(_answer(GOOD_ITEM)))
        outcome, _ = await self.run_evening(store, runner)
        self.assertEqual([], runner.specs, "研究答應出去的錢夜間不能用")
        self.assertEqual("money", outcome.failure)
        self.promised = 0.0
        self.assertEqual(1.6, await ak._spendable(), "沒有研究在排時照用量帳的今天夜間能花的")

    async def test_todays_nightly_money_running_out_mid_batch_leaves_the_rest_for_the_next_night(self):
        many = [_candidate(key=f"詞{i}", samples=[_sample(100 + i, 101)], last_id=i) for i in range(10)]
        for c in many:
            self.rows["101"]["content"] += f" {c.term_key}"
        store = _NightStore(candidates=many)
        self.spendable = [5.0]
        runner = _Runner(_result("", status="failed", failure=("claude_quota", "nightly")), _result(_answer()))
        outcome, _ = await self.run_evening(store, runner)
        self.assertEqual(1, len(runner.specs), "今天的錢用完就不送下一批")
        self.assertEqual([], store.marked, "沒核對到的不標查過")
        self.assertEqual(("done", "money", 10), (outcome.status, outcome.failure, outcome.left_over),
                         "跟開頭就不夠一樣：做完、錢不夠、詞全部留到下一晚")
        self.assertIn(("knowledge", "budget"), [a[:2] for a in self.alerts])
        self.assertNotIn(("knowledge", "evening"), [a[:2] for a in self.alerts], "不當成這一輪失敗")

    async def test_a_completed_job_with_a_relay_failure_is_still_checked_but_counts_as_failed(self):
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        runner = _Runner(_result(_answer(GOOD_ITEM), failure=("claude_unavailable", "job_budget")))
        outcome, _ = await self.run_evening(store, runner)
        self.assertEqual(1, len(store.finished["detail"]["items"]), "交回來的照樣核對")
        self.assertEqual("job_budget", store.finished["detail"]["batches"][0]["failure"])
        self.assertEqual("failed", outcome.status, "唯一的一批失敗：這一輪記失敗")
        self.assertEqual([(("何意味",), 20)], store.marked, "核對過的照樣標查過")

    async def test_the_quality_ladder_opens_in_order(self):
        s = self.settings
        low = ak.quality_for(0.01, s)
        self.assertEqual((0, False, s.searches_per_term, s.model), (low.level, low.read_pages, low.searches, low.model))
        mid = ak.quality_for(s.ladder_effort_usd, s)
        self.assertEqual((4, True, s.rich_samples_per_term, s.rich_reasoning_effort, s.max_terms_per_night),
                         (mid.level, mid.read_pages, mid.samples, mid.effort, mid.max_terms))
        top = ak.quality_for(10, s)
        self.assertEqual((7, s.larger_model, s.rich_candidate_days, True), (top.level, top.model, top.candidate_days,
                                                                             top.recheck_due))
        thresholds = [s.ladder_read_page_usd, s.ladder_more_searches_usd, s.ladder_more_messages_usd, s.ladder_effort_usd,
                      s.ladder_more_terms_usd, s.ladder_more_candidates_usd, s.ladder_larger_model_usd]
        self.assertEqual(sorted(thresholds), thresholds, "門檻由便宜到貴")
        from sys_settings.llm_settings import LLM_RUNTIME_CONFIG_PATH, load_llm_runtime_config
        priced = load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.models
        self.assertTrue({s.model, s.larger_model} <= set(priced), "夜間用的模型要在價目表上")

    def test_failure_kinds(self):
        self.assertEqual("hermes_busy", ak.failure_kind(_result(status="start_failed", error="Hermes 回 429（busy）")))
        self.assertEqual("hermes_down", ak.failure_kind(_result(status="start_failed", error="ClientConnectorError")))
        self.assertEqual("hermes_down", ak.failure_kind(_result(status="lost")))
        self.assertEqual("claude_down", ak.failure_kind(_result("x", failure=("claude_unavailable", "connection"))))
        self.assertEqual("quota", ak.failure_kind(_result("x", failure=("claude_unavailable", "org_limit"))))
        self.assertEqual("quota", ak.failure_kind(_result("x", failure=("claude_quota", "pool"))))
        self.assertEqual("money", ak.failure_kind(_result("x", failure=("claude_quota", "nightly"))),
                         "用量帳的 nightly 是今天夜間能花的：跟自己算到錢不夠同一件事")
        self.assertEqual("empty", ak.failure_kind(_result("  ")))
        self.assertIsNone(ak.failure_kind(_result("{}")))
        self.assertTrue({"claude_down", "hermes_down", "quota", "money"} == ak.LOCAL_TRIGGERS)

    async def test_due_senses_are_refreshed_only_when_they_pass_and_only_on_rich_nights(self):
        from llm.storage.knowledge_store import DueSense
        self.mode = "on"
        due = DueSense(sense_id=44, term_id=4, term="何意味", kind="public", meaning="舊的解釋", group_usage="",
                       category="meme")
        store = _NightStore(due=[due])
        self.spendable = [0.5]
        await self.run_evening(store, _Runner())
        self.assertNotIn("senses_due", store.names(), "錢不夠：不排到期重查")
        store = _NightStore(due=[due])
        self.spendable = [10.0]
        runner = _Runner(_result(_answer(dict(GOOD_ITEM, ref="v1"))))
        await self.run_evening(store, runner)
        self.assertIn("<current>原意：舊的解釋", runner.specs[0].input)
        (refresh,) = [args for name, args, _ in store.calls if name == "refresh_sense"]
        self.assertEqual(44, refresh[0])
        self.assertEqual([True, True], [e.verified for e in refresh[1]], "通過的佐證接在原本那條")
        self.assertNotIn("supersede_sense", store.names(), "舊格式沒有 changed：當成意思沒變")
        store = _NightStore(due=[due])
        await self.run_evening(store, _Runner(_result(_answer({"ref": "v1", "decision": "skip", "skip_reason": "查不到"}))))
        self.assertNotIn("refresh_sense", store.names(), "沒過：狀態先不動")
        self.assertIn(("mark_rechecked", (44,), {}), store.calls, "記下重查過了，隔幾天才再排")
        self.assertEqual([], store.marked, "到期重查不是候選，不標")
        store = _NightStore(due=[due])
        await self.run_evening(store, _Runner(_result(_answer(dict(GOOD_ITEM, ref="v1", web_evidence=[])))))
        self.assertIn(("mark_rechecked", (44,), {}), store.calls, "想寫但佐證沒過也一樣")
        self.assertNotIn("refresh_sense", store.names())

    async def test_a_reverted_sense_is_not_restored_or_counted_by_a_late_recheck(self):
        from llm.storage.knowledge_store import DueSense

        self.mode, self.spendable = "on", [10.0]
        due = DueSense(sense_id=44, term_id=4, term="何意味", kind="public", meaning="舊的解釋", group_usage="",
                       category="meme")
        store = _NightStore(due=[due])
        store.refresh_sense = mock.Mock(return_value=False)
        await self.run_evening(store, _Runner(_result(_answer(dict(GOOD_ITEM, ref="v1")))))
        store.refresh_sense.assert_called_once()
        self.assertEqual("gone", store.finished["detail"]["items"][0]["written"])
        self.assertEqual(0, store.finished["written"])
        self.assertNotIn("set_sense_status", store.names())
        self.assertNotIn("add_evidence", store.names())

    async def test_a_changed_meaning_is_written_as_a_new_sense_and_the_old_one_kept_as_history(self):
        from llm.storage.knowledge_store import DueSense
        self.mode = "on"
        self.spendable = [10.0]
        due = DueSense(sense_id=44, term_id=4, term="何意味", kind="public", meaning="舊的解釋", group_usage="",
                       category="meme")
        store = _NightStore(due=[due])
        changed = dict(GOOD_ITEM, ref="v1", changed="changed", meaning="現在的意思", aliases=["何意味？"])
        await self.run_evening(store, _Runner(_result(_answer(changed))))
        (call,) = [c for c in store.calls if c[0] == "supersede_sense"]
        (old_id, sense, evidence), kwargs = call[1], call[2]
        self.assertEqual((44, 4, "現在的意思", TODAY, "nightly", "pending"),
                         (old_id, sense.term_id, sense.meaning, sense.active_from, sense.source, sense.status))
        self.assertEqual(TODAY - timedelta(days=1), kwargs["ends_on"], "舊的記到昨天：同一天只有一條有效")
        self.assertEqual(2, sum(e.verified for e in evidence))
        self.assertNotIn("set_sense_status", store.names(), "舊的不退役、不改狀態")
        self.assertNotIn("mark_rechecked", store.names())
        self.assertIn(("add_alias", (4, "何意味？"), {}), store.calls)
        self.assertEqual("changed", store.finished["detail"]["items"][0]["written"])
        self.assertEqual(1, store.finished["written"])
        ak.invalidate.assert_called()
        manual = _NightStore(due=[due], manual={"何意味"})
        await self.run_evening(manual, _Runner(_result(_answer(changed))))
        self.assertNotIn("supersede_sense", manual.names(), "手寫的詞不動")
        self.assertEqual("manual", manual.finished["detail"]["items"][0]["written"])

    async def test_what_each_check_found_is_recorded_on_the_candidate(self):
        """查過的候選記結果：判定不用寫、查不到（沒寫 skip_kind 的舊格式也算）、想寫但沒過、寫了、寫法是群友名字。"""
        cases = [({"ref": "c1", "decision": "skip", "skip_reason": "一般詞", "skip_kind": "not_worth"}, "not_worth"),
                 ({"ref": "c1", "decision": "skip", "skip_reason": "查不到"}, "not_found"),
                 (dict(GOOD_ITEM, web_evidence=[]), "not_found"),
                 (GOOD_ITEM, "written")]
        for item, expected in cases:
            with self.subTest(expected=expected, item=item.get("skip_kind")):
                store = _NightStore(candidates=[_candidate(samples=self.samples)])
                await self.run_evening(store, _Runner(_result(_answer(item))))
                self.assertEqual([expected], store.outcomes)
                self.assertEqual(expected, store.finished["detail"]["items"][0]["outcome"])
        named = _NightStore(candidates=[_candidate(key="糯糯", samples=self.samples)])
        await self.run_evening(named, _Runner())
        self.assertEqual(["not_worth"], named.outcomes, "寫法是群友名字：跟指某位群友一樣算不用寫")

    async def test_a_blocked_page_is_checked_against_the_search_snippet_and_recorded_as_such(self):
        from llm.retrievers.web.searxng import WebResult
        self.mode = "on"
        blocked = {"url": "https://blocked.example/p", "quote": "何意味是網路用語，表示看不懂"}
        item = dict(GOOD_ITEM, web_evidence=[GOOD_ITEM["web_evidence"][0], blocked])
        self.search_results = [WebResult("何意味", "https://blocked.example/p/", "何意味是網路用語，表示看不懂對方在說什麼",
                                         "bing")]
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        await self.run_evening(store, _Runner(_result(_answer(item))))
        self.assertEqual(["何意味"], self.searched, "搜到那一頁就不再搜")
        (write,) = [c for c in store.calls if c[0] == "write_sense"]
        evidence = {e.url: e for e in write[1][1]}
        snippet = evidence["https://blocked.example/p"]
        self.assertEqual((True, "snippet"), (snippet.verified, snippet.checked_via), "被擋的那頁照摘要過了，兩個網站夠升")
        self.assertIn("表示看不懂對方在說什麼", snippet.snippet)
        self.assertIn("照搜尋摘要核對", snippet.verify_note)
        self.assertEqual("page", evidence["https://a.example/1"].checked_via)
        webs = store.finished["detail"]["items"][0]["web"]
        self.assertEqual(["page", "snippet"], [w["via"] for w in webs])

    async def _two_blocked_terms(self):
        """兩個詞各只有一則讀不到的網頁佐證（要重搜摘要才過得了）：跑一輪，回假資料庫。"""
        many = [_candidate(key=f"詞{i}", samples=[_sample(100 + i, 101)], last_id=i) for i in range(2)]
        for c in many:
            self.rows["101"]["content"] += f" {c.term_key}"
        items = [dict(GOOD_ITEM, ref=f"c{i + 1}", web_evidence=[{"url": "https://blocked.example/q", "quote": "引文" * 5}])
                 for i in range(2)]
        store = _NightStore(candidates=many)
        await self.run_evening(store, _Runner(_result(_answer(*items))))
        return store

    async def test_a_snippet_search_that_was_not_done_leaves_the_terms_for_the_next_night(self):
        self.mode = "on"
        for label, reply in NOT_SEARCHED_CASES.items():
            self.searched.clear()
            self.search_reply = reply
            with self.subTest(label), self.assertLogs(ak.logger, "WARNING"):
                store = await self._two_blocked_terms()
                self.assertEqual(["何意味"], self.searched, "沒查成之後，這一批後面的詞不再搜")
                self.assertEqual(([], []), (store.outcomes, store.marked), "沒有結論：不標查過，下一晚再送")
                self.assertEqual([], [n for n in store.names() if n in _NightStore.WRITES and n != "refresh_heat"], "也不寫")
                done = store.finished["detail"]["items"]
                self.assertEqual(["重搜摘要沒查成"] * 2, [item.get("unchecked") for item in done])
                self.assertEqual(0, store.progress[-1]["checked"], "沒查成的不算核對過（開寫入前數的是真的核對過的晚上）")

    async def test_a_snippet_search_that_found_nothing_is_a_term_that_was_checked(self):
        self.mode = "on"
        other_page = [_web("別的頁", "https://other.example/1", "何意味")]
        cases = dict(SEARCHED_EMPTY_CASES, **{"一部分引擎沒回應、其他的有結果（但沒有那一頁）":
                                             dict(results=other_page, silent=[("duckduckgo", "CAPTCHA")])})
        for label, reply in cases.items():
            self.searched.clear()
            self.search_reply = reply
            with self.subTest(label):
                store = await self._two_blocked_terms()
                self.assertEqual(["何意味", "何意味 意思"] * 2, self.searched, "照常搜到每個詞的上限")
                self.assertEqual(["not_found"] * 2, store.outcomes, "查過了、佐證沒過：標查過")
                self.assertTrue(all("unchecked" not in item for item in store.finished["detail"]["items"]))
                self.assertEqual(2, store.progress[-1]["checked"])

    async def test_a_term_with_enough_other_evidence_is_written_even_when_the_snippet_search_was_not_done(self):
        self.mode = "on"
        self.search_reply = NOT_SEARCHED_CASES["search-mcp 不通"]
        blocked = {"url": "https://blocked.example/p", "quote": "何意味是網路用語，表示看不懂"}
        item = dict(GOOD_ITEM, web_evidence=[*GOOD_ITEM["web_evidence"], blocked])
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        with self.assertLogs(ak.logger, "WARNING"):
            await self.run_evening(store, _Runner(_result(_answer(item))))
        self.assertEqual(1, len([c for c in store.calls if c[0] == "write_sense"]), "另外兩個網站就夠升，照寫")
        self.assertEqual(["written"], store.outcomes)
        self.assertNotIn("unchecked", store.finished["detail"]["items"][0])

    async def test_snippet_searches_are_capped_per_term_and_spaced(self):
        many = [_candidate(key=f"詞{i}", samples=[_sample(100 + i, 101)], last_id=i) for i in range(2)]
        for c in many:
            self.rows["101"]["content"] += f" {c.term_key}"
        items = [dict(GOOD_ITEM, ref=f"c{i + 1}", web_evidence=[{"url": "https://blocked.example/q", "quote": "引文" * 5}])
                 for i in range(2)]
        store = _NightStore(candidates=many)
        await self.run_evening(store, _Runner(_result(_answer(*items))))
        # 兩個詞最近一筆紀錄的寫法都是「何意味」（樣本照共用的那份）：搜的是這個詞的寫法
        self.assertEqual(["何意味", "何意味 意思"] * 2, self.searched,
                         f"一個詞最多 {self.settings.snippet_searches_per_term} 次，搜不到那一頁就到上限為止")
        self.assertEqual([mock.call(self.settings.news_query_gap_seconds)] * 3, ak._sleep.await_args_list,
                         "搜尋之間都隔開")
        self.assertTrue(all("搜尋結果裡也沒有這一頁" in w["note"] for i in store.finished["detail"]["items"] for w in i["web"]))

    async def test_the_package_states_how_much_evidence_is_needed(self):
        s = self.settings
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        runner = _Runner(_result(_answer()))
        await self.run_evening(store, runner)
        head = runner.specs[0].input.split("\n\n")[0]
        self.assertIn(f"要 {s.web_min_sites} 個不同網站", head)
        self.assertIn("同一個網站的不同頁只算一個", head)
        self.assertIn(f"{s.group_min_messages} 則群友訊息、來自 {s.group_min_people} 個", head)
        self.assertIn(f"每個詞最多交 {ak._WEB_PER_ITEM} 則網頁佐證", head)

    async def test_heat_counts_readable_channels_and_a_failure_does_not_fail_the_round(self):
        self.mode = "on"
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        await self.run_evening(store, _Runner(_result(_answer(GOOD_ITEM))))
        (call,) = [k for n, _a, k in store.calls if n == "refresh_heat"]
        self.assertEqual((TODAY - timedelta(days=self.settings.heat_days), GUILD_ID, self.settings.heat_timeout_seconds),
                         (call["since"], call["guild_id"], call["timeout_seconds"]))
        self.assertEqual([10], call["readable"], "排除的頻道（11）不算")

        class Broken(_NightStore):
            def refresh_heat(self, **kwargs):
                raise KnowledgeStoreError("canceling statement due to statement timeout")

        broken = Broken(candidates=[_candidate(samples=self.samples)])
        with self.assertLogs(ak.logger, "WARNING"):
            outcome, _ = await self.run_evening(broken, _Runner(_result(_answer(GOOD_ITEM))))
        self.assertEqual("done", outcome.status, "熱度算不成不讓這一輪失敗")
        self.assertIn("失敗", broken.finished["detail"]["heat"])

    async def test_rich_nights_look_back_longer_and_recheck_due_senses(self):
        s = self.settings
        self.mode = "on"
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        self.spendable = [10.0]
        await self.run_evening(store, _Runner(_result(_answer())))
        calls = [k for n, _a, k in store.calls if n == "candidate_keys"]
        self.assertEqual([TODAY - timedelta(days=s.candidate_days), TODAY - timedelta(days=s.rich_candidate_days)],
                         [c["since"] for c in calls])
        for call in calls:
            self.assertEqual((NOW, s.skip_not_worth_days, s.skip_not_found_days),
                             (call["now"], call["not_worth_days"], call["not_found_days"]), "查過沒寫的間隔照設定")
        (due,) = [k for n, _a, k in store.calls if n == "senses_due"]
        self.assertEqual((s.recheck_skipped_days, s.hot_people, s.hot_ttl_days, s.proper_noun_categories),
                         (due["retry_days"], due["hot_people"], due["hot_days"], due["steady"]),
                         "專有名詞不照熱度提早")

    async def test_a_public_terms_group_usage_is_written_and_recorded(self):
        self.mode = "on"
        store = _NightStore(candidates=[_candidate(samples=self.samples)])
        await self.run_evening(store, _Runner(_result(_answer(dict(GOOD_ITEM, group_usage="群裡多半拿來自嘲")))))
        (write,) = [c for c in store.calls if c[0] == "write_sense"]
        self.assertEqual("群裡多半拿來自嘲", write[1][0].group_usage)
        self.assertEqual("群裡多半拿來自嘲", store.finished["detail"]["items"][0]["usage"], "執行紀錄記的跟寫進去的一樣")

    async def test_a_proper_noun_someone_asked_about_is_rechecked_on_a_rich_night(self):
        from llm.storage.knowledge_store import DueSense
        self.mode = "on"
        self.spendable = [10.0]
        asked = DueSense(sense_id=45, term_id=5, term="某角色", kind="public", meaning="某遊戲的角色", group_usage="",
                         category="name", questions=(("asked", "某角色", "某角色是誰"),))
        store = _NightStore(asked=[asked])
        runner = _Runner(_result(_answer({"ref": "v1", "decision": "skip", "skip_reason": "查不到"})))
        await self.run_evening(store, runner)
        self.assertIn("<current>原意：某遊戲的角色", runner.specs[0].input)
        self.assertIn("類別：name", runner.specs[0].input, "工作說明照類別決定要不要查同名的")
        (call,) = [c for c in store.calls if c[0] == "senses_asked_about"]
        s = self.settings
        self.assertEqual(((s.proper_noun_categories,), s.recheck_skipped_days, s.asked_recheck_after_days),
                         (call[1], call[2]["retry_days"], call[2]["after_days"]))

    async def test_a_dry_run_night_never_rechecks_trusted_senses_however_rich(self):
        """照跑不寫不重查可信詞義：不寫就記不到驗證與重查的時間，同一批每晚原樣再送、每晚花錢。"""
        from llm.storage.knowledge_store import DueSense
        due = DueSense(sense_id=44, term_id=4, term="何意味", kind="public", meaning="舊的解釋", group_usage="",
                       category="meme")
        asked = DueSense(sense_id=45, term_id=5, term="某角色", kind="public", meaning="某遊戲的角色", group_usage="",
                         category="name", questions=(("asked", "某角色", "某角色是誰"),))
        store = _NightStore(candidates=[_candidate(samples=self.samples)], due=[due], asked=[asked])
        self.spendable = [10.0]
        runner = _Runner(_result(_answer()))
        outcome, _ = await self.run_evening(store, runner)
        self.assertEqual("dry_run", outcome.mode)
        self.assertTrue(store.finished["detail"]["quality"]["recheck_due"], "錢夠到排重查的那一級")
        self.assertNotIn("senses_due", store.names())
        self.assertNotIn("senses_asked_about", store.names())
        (spec,) = runner.specs
        self.assertIn('<candidate ref="c1">', spec.input)
        self.assertNotIn('ref="v', spec.input, "工作包沒有重查項")
        self.assertNotIn("<current>", spec.input)

    async def test_a_one_character_alias_is_left_out_and_the_term_is_still_written(self):
        """一個字的別名撞到別的詞也不讓整項不過：那個別名不寫，其他照寫。"""
        from llm.storage.knowledge_store import Term
        self.mode = "on"

        class Clash(_NightStore):
            def find_term(self, text):
                return Term(77, "484", "public", False, "nightly") if text == "4" else None

        store = Clash(candidates=[_candidate(samples=self.samples)])
        await self.run_evening(store, _Runner(_result(_answer(dict(GOOD_ITEM, aliases=["4", "何意味？"])))))
        self.assertIn("write_sense", store.names())
        self.assertEqual([("add_alias", (50, "何意味？"), {})], [c for c in store.calls if c[0] == "add_alias"])
        self.assertEqual(["何意味？"], store.finished["detail"]["items"][0]["aliases"], "執行紀錄記的跟寫進去的一樣")



def _Outcome(results):
    """網路搜尋回的結果（查成了的）。"""
    return _found(results)


def _web(title, url, snippet="摘要", published=None):
    from llm.retrievers.web.searxng import WebResult
    return WebResult(title=title, url=url, snippet=snippet, engine="yahoo", published_date=published)


class MorningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from sys_settings.llm_settings import KnowledgeJobSettings

        self.settings = KnowledgeJobSettings()
        self.mode = "dry_run"
        self.alerts = []
        self.slept = []
        guild = SimpleNamespace(id=GUILD_ID, owner_id=OWNER, get_channel_or_thread=lambda i: None, get_channel=lambda i: None)
        self.bot = SimpleNamespace(guilds=[guild])
        patches = [
            mock.patch.object(ak, "_not_ready", return_value=None),
            mock.patch.object(ak, "_budget_today", mock.AsyncMock(return_value=SimpleNamespace(nightly_usd=1.6))),
            mock.patch.object(ak, "_research_promised", mock.AsyncMock(return_value=0.0)),
            mock.patch.object(ak, "_job_usage", mock.AsyncMock(return_value=None)),
            mock.patch.object(ak, "_member_parts", return_value=["糯糯"]),
            mock.patch.object(ak, "_sleep", side_effect=self._sleep),
            mock.patch("utils.discord_members.bot_owner_id", return_value=OWNER),
            mock.patch.object(ak.owner_alerts, "emit", side_effect=lambda *a, **k: self.alerts.append(a) or True),
            mock.patch.object(ak.owner_alerts, "inform"),
            mock.patch.object(ak.owner_alerts, "active", return_value=[]),
            mock.patch.object(ak.switches, "current", side_effect=lambda: SimpleNamespace(knowledge_mode=self.mode)),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.searched = []

    async def _sleep(self, seconds):
        self.slept.append(seconds)

    async def search(self, query, **kwargs):
        self.searched.append((query, kwargs))
        if query == self.settings.news_queries[0]:
            # 第二筆是同一頁換個寫法（www、結尾斜線），要被當成同一個網址
            return _Outcome([_web("新顯卡發表", "https://n.example/gpu", "某公司發表新顯卡", "2026-11-26T08:00:00+08:00"),
                             _web("新顯卡發表（轉載）", "https://www.n.example/gpu/")])
        return _Outcome([])

    def crawlers(self):
        async def it():
            return [{"title": "IT 新聞", "url": "https://hk.example/1", "introduction": "摘要", "published_at": "2026-11-26T00:00:00"}]

        async def official():
            return [{"article_id": "5827", "article_title": "桌布分享", "article_desc": "", "article_content": "<p>公告</p>",
                     "create_time": "2026-11-26T10:00:00"}]

        async def broken():
            return [{"url": "None", "text": ""}]

        return [("IT 快訊", it), ("鳴潮官網", official), ("鳴潮 FB", broken)]

    def deps(self, store, runner):
        return ak.NightDeps(store=store, jobs=_Jobs(), runner=runner, settings=self.settings, now=lambda: NOW,
                            session_factory=_Session)

    async def run_morning(self, store, runner, crawlers=None):
        return await ak.run_morning(self.bot, deps=self.deps(store, runner), deadline=NOW + timedelta(hours=1),
                                    search=self.search, crawlers=self.crawlers() if crawlers is None else crawlers)

    def answer(self, *events):
        return _result(json.dumps({"events": list(events)}, ensure_ascii=False))

    async def test_the_news_search_asks_search_mcp_and_stops_when_it_was_not_done(self):
        asked = []
        reply = {}

        async def remote(query, **kwargs):
            asked.append((query, {k: v for k, v in kwargs.items() if k != "settings"}))
            return _found(**reply)

        queries = self.settings.news_queries
        for label, case in NOT_SEARCHED_CASES.items():
            asked.clear()
            reply.clear()
            reply.update(case)
            with self.subTest(label), mock.patch("llm.retrievers.intel.client.remote_search_web", remote), \
                    self.assertLogs(ak.logger, "WARNING"):
                items, counts = await ak.collect_news(self.bot, settings=self.settings, crawlers=[])
                self.assertEqual(asked, [(queries[0], {"categories": "news", "time_range": "day"})],
                                 "不帶號碼牌（不接 Claude 網搜備援）、沒說不走瀏覽器備援；沒查成就不再查剩下的")
                self.assertEqual((items, counts), ([], {ak.NEWS_NOT_SEARCHED: len(queries)}))
        store = _NightStore()
        with mock.patch("llm.retrievers.intel.client.remote_search_web", remote), self.assertLogs(ak.logger, "WARNING"):
            outcome = await ak.run_morning(self.bot, deps=self.deps(store, _Runner()),
                                           deadline=NOW + timedelta(hours=1), crawlers=[])
        self.assertIn("新聞搜尋沒查成", outcome.note, "不寫成單純的今天沒新聞")

    async def test_a_news_search_that_found_nothing_goes_on_to_the_next_query(self):
        asked = []
        reply = {}

        async def remote(query, **kwargs):
            asked.append(query)
            return _found(**reply)

        queries = self.settings.news_queries
        news = [_web("新顯卡發表", "https://n.example/gpu", "某公司發表新顯卡")]
        cases = dict(SEARCHED_EMPTY_CASES, **{"一部分引擎沒回應、其他的有結果":
                                             dict(results=news, silent=[("duckduckgo news", "access denied")],
                                                  engines="duckduckgo news,yahoo")})
        for label, case in cases.items():
            asked.clear()
            reply.clear()
            reply.update(case)
            with self.subTest(label), mock.patch("llm.retrievers.intel.client.remote_search_web", remote):
                items, counts = await ak.collect_news(self.bot, settings=self.settings, crawlers=[])
                self.assertEqual(asked, list(queries), "查過了：每一條都照查")
                self.assertNotIn(ak.NEWS_NOT_SEARCHED, counts)
                self.assertEqual(len(items), 1 if case.get("results") else 0, "同一個網址只留一則")

    async def test_news_queries_are_spaced_and_duplicates_dropped(self):
        store = _NightStore()
        runner = _Runner(self.answer())
        await self.run_morning(store, runner)
        self.assertEqual([self.settings.news_query_gap_seconds] * (len(self.settings.news_queries) - 1), self.slept)
        self.assertEqual({"categories": "news", "time_range": "day"},
                         {k: v for k, v in self.searched[0][1].items() if k != "settings"})
        (spec,) = runner.specs
        self.assertEqual(1, spec.input.count("新顯卡發表"), "同一個網址只留一則")
        self.assertIn('<news ref="s1"', spec.input)
        self.assertIn("桌布分享", spec.input, "官網公告的網址照文章編號組")
        self.assertEqual(("nightly", "knowledge_morning"), (spec.charge.workspace, spec.charge.feature))
        self.assertEqual(spec.instructions, ak.MORNING_JOB_PATH.read_text(encoding="utf-8").strip())
        self.assertEqual(("job-morning-r9", "job-morning-r9"), (spec.job_id, spec.charge.ref),
                         "job- 開頭：用量帳照這個認出夜間工作的網搜備援")
        from services.claude_usage import NIGHTLY, Charge, is_nightly_job
        self.assertTrue(is_nightly_job(spec.charge))
        self.assertTrue(is_nightly_job(Charge(NIGHTLY, "web_fallback", ref=spec.job_id)))

    async def test_bad_events_are_dropped_and_member_names_leave_the_entities(self):
        good = {"date": "2026-11-26", "title": "新顯卡發表", "summary": "某公司發表了新的顯示卡。", "category": "tech",
                "sources": ["s1"], "entities": [{"name": "某公司", "aliases": ["糯糯"]}, {"name": "另一家", "aliases": []}]}
        cases = [good, dict(good, sources=["s9"]), dict(good, category="politics"), dict(good, summary="看 https://x.example"),
                 dict(good, date="2026-10-01"), dict(good, title="糯糯的新聞")]
        store = _NightStore()
        await self.run_morning(store, _Runner(self.answer(*cases)))
        detail = store.finished["detail"]
        self.assertEqual(["新顯卡發表"], [e["title"] for e in detail["events"]])
        self.assertEqual(["另一家"], detail["events"][0]["entities"], "別名撞到群友名字的人物拿掉")
        self.assertEqual(3, len(detail["rejected"]), "內容與日期不過的記下來")
        self.assertEqual(2, detail["batch"]["dropped"], "代號與類別不對的整項丟掉")
        self.assertEqual([], [n for n in store.names() if n in _NightStore.WRITES], "照跑不寫：事件與人物一列都不寫")

    async def test_write_mode_merges_the_same_story_by_link(self):
        from llm.storage.knowledge_store import Event
        self.mode = "on"
        good = {"date": "2026-11-26", "title": "新顯卡發表", "summary": "某公司發表了新的顯示卡。", "category": "tech",
                "sources": ["s1"], "entities": [{"name": "某公司", "aliases": []}]}
        store = _NightStore()
        old = Event(event_date=TODAY, title="舊的", summary="舊", category="tech", id=42)
        store.find_events_by_sources = lambda urls, since: [old] if "https://n.example/gpu" in urls else []
        await self.run_morning(store, _Runner(self.answer(good)))
        self.assertIn(("add_event_sources", (42, ["https://n.example/gpu"]), {"entity_ids": (80,)}), store.calls)
        self.assertNotIn("add_event", store.names())
        fresh = _NightStore()
        fresh.find_events_by_sources = lambda urls, since: []
        await self.run_morning(fresh, _Runner(self.answer(good)))
        self.assertIn("add_event", fresh.names())

    async def test_dry_run_brings_earlier_morning_events_into_the_pack(self):
        store = _NightStore()
        store.runs_since = lambda since, **kw: [{"detail": {"events": [{"date": "2026-11-25", "title": "昨天記下的事",
                                                                        "summary": "摘要"}]}}]
        runner = _Runner(self.answer())
        await self.run_morning(store, runner)
        self.assertIn('<event ref="e1" date="2026-11-25">昨天記下的事', runner.specs[0].input)

    async def test_both_rounds_keep_event_references_aligned_after_trimming(self):
        store = _NightStore()
        deps = self.deps(store, _Runner())
        events = [SimpleNamespace(id=n, event_date=TODAY, title=str(n), summary="摘要") for n in range(35)]
        store.events_between = mock.Mock(return_value=events)
        for days in (self.settings.morning_event_days, self.settings.evening_event_days):
            refs, ids = await ak._recent_events(deps, "on", TODAY, days=days)
            store.events_between.assert_called_with(TODAY - timedelta(days=days), TODAY)
            self.assertEqual([(f"e{n}", n + 4, str(n + 4)) for n in range(1, 31)],
                             [(ref, ids[ref], event["title"]) for ref, event in refs])
        store.runs_since = lambda *args, **kw: [{"detail": {"events": [{"title": "測試"}, None, {}]}}]
        refs, ids = await ak._recent_events(deps, "dry_run", TODAY, days=3)
        self.assertEqual(([("e1", {"title": "測試"})], {"e1": None}), (refs, ids))

    async def test_news_that_took_the_whole_window_does_not_start_a_paid_job(self):
        store, runner = _NightStore(), _Runner(self.answer())
        deps = self.deps(store, runner)
        deadline = NOW + timedelta(hours=1)

        async def slow(query, **kwargs):
            deps.now = lambda: deadline
            return await self.search(query, **kwargs)

        outcome = await ak.run_morning(self.bot, deps=deps, deadline=deadline, search=slow, crawlers=[])
        self.assertEqual([], runner.specs)
        self.assertIn("時段", outcome.note)
        self.assertEqual("done", store.finished["status"])

    async def test_money_running_out_mid_morning_is_done_and_tells_the_owner(self):
        store = _NightStore()
        runner = _Runner(_result("", status="failed", failure=("claude_quota", "nightly")))
        outcome = await self.run_morning(store, runner)
        self.assertEqual(("done", "money"), (outcome.status, outcome.failure), "跟開頭就不夠一樣：做完、錢不夠")
        self.assertIn(("knowledge", "budget"), [a[:2] for a in self.alerts], "私訊一次，面板標黃")
        self.assertNotIn(("knowledge", "morning"), [a[:2] for a in self.alerts], "不當成這一輪失敗")

    async def test_no_sources_means_no_hermes_job(self):
        store = _NightStore()
        runner = _Runner()
        self.search = lambda query, **kw: asyncio.sleep(0, _Outcome([]))
        outcome = await self.run_morning(store, runner, crawlers=[])
        self.assertEqual([], runner.specs)
        self.assertEqual(("done", 0), (outcome.status, store.finished["candidates"]))



class ScheduleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from sys_settings.llm_settings import KnowledgeJobSettings

        self.settings = KnowledgeJobSettings()
        self.mode = "dry_run"
        self.ran = []
        for patcher in (mock.patch.object(ak.switches, "current", side_effect=lambda: SimpleNamespace(knowledge_mode=self.mode)),
                        mock.patch.object(ak, "_evening", side_effect=self._run("evening")),
                        mock.patch.object(ak, "_morning", side_effect=self._run("morning")),
                        mock.patch.object(ak, "_job_usage", mock.AsyncMock(return_value=SimpleNamespace(usd=0.42))),
                        mock.patch.object(ak, "_STALE_CLEARED", False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, kind):
        async def run(bot, *, deps, deadline):
            self.ran.append((kind, deadline))
        return run

    def deps(self, store, now):
        return ak.NightDeps(store=store, jobs=_Jobs(), runner=_Runner(), settings=self.settings, now=lambda: now)

    async def test_restart_recovery_interrupts_nightly_jobs_even_when_switched_off(self):
        self.mode = "off"
        jobs = _Jobs()
        jobs.with_status = lambda status: [SimpleNamespace(job_id="job-nightly-r1-b1", kind="nightly", run_id="run-9",
                                                           spent_usd=0),
                                           SimpleNamespace(job_id="job-x", kind="research", run_id="run-8", spent_usd=0)]
        runner = _Runner()
        deps = ak.NightDeps(store=mock.MagicMock(), jobs=jobs, runner=runner, settings=self.settings, now=lambda: NOW)
        self.assertEqual(1, await ak.recover_jobs(deps))
        self.assertEqual([("job-nightly-r1-b1", "run-9")], runner.cleaned, "交辦研究的不碰")
        (job_id, expect, fields) = jobs.updates[0]
        self.assertEqual(("job-nightly-r1-b1", "running", "interrupted", 0.42, None),
                         (job_id, expect, fields["status"], fields["spent_usd"], fields["topic"]))

    async def test_switched_off_ticks_do_not_touch_the_store(self):
        self.mode = "off"
        store = mock.MagicMock()
        at = NOW.replace(hour=1, minute=10)
        wake = await ak.tick(SimpleNamespace(), at, deps=self.deps(store, at))
        self.assertEqual([], store.mock_calls)
        self.assertEqual([], self.ran)
        self.assertEqual(at.replace(hour=8, minute=0), wake, "下一個時段的開始")

    async def test_runs_once_per_window_and_resumes_once_after_a_restart(self):
        at = NOW.replace(hour=1, minute=10)
        store = _NightStore()
        store.fail_stale_runs = mock.Mock(return_value=[3])
        store.runs_since = lambda since, kinds: []
        await ak.tick(SimpleNamespace(), at, deps=self.deps(store, at))
        self.assertEqual([("evening", at.replace(hour=2, minute=20))], self.ran)
        # 行程第一次 tick 把上次跑到一半的紀錄標成被重啟打斷；之後的 tick 不再標
        store.fail_stale_runs.assert_called_once_with(ak.RESTART_NOTE)
        await ak.tick(SimpleNamespace(), at, deps=self.deps(store, at))
        store.fail_stale_runs.assert_called_once()
        self.ran.clear()
        store.runs_since = lambda since, kinds: [{"status": "done", "note": ""}]
        await ak.tick(SimpleNamespace(), at, deps=self.deps(store, at))
        self.assertEqual([], self.ran, "跑過的不再跑")
        store.runs_since = lambda since, kinds: [{"status": "failed", "note": ak.RESTART_NOTE}]
        await ak.tick(SimpleNamespace(), at, deps=self.deps(store, at))
        self.assertEqual(["evening"], [k for k, _ in self.ran], "被重啟打斷的接一次")
        self.ran.clear()
        store.runs_since = lambda since, kinds: [{"status": "failed", "note": ak.RESTART_NOTE}] * 2
        await ak.tick(SimpleNamespace(), at, deps=self.deps(store, at))
        self.assertEqual([], self.ran, "第二次不接")
        store.runs_since = lambda since, kinds: [{"status": "failed", "note": "線上模型或 Hermes 用不了"}]
        await ak.tick(SimpleNamespace(), at, deps=self.deps(store, at))
        self.assertEqual([], self.ran, "別的原因失敗的不重跑")

    async def test_scheduled_work_checks_fresh_results_and_time_after_waiting_for_manual_work(self):
        for expired in (False, True):
            store = _NightStore()
            store.fail_stale_runs = mock.Mock(return_value=[])
            store.runs_since = mock.Mock(return_value=[])
            at = NOW.replace(hour=1, minute=10)
            deps = self.deps(store, at)
            with self.subTest(expired=expired), mock.patch.object(ak, "_ROUND_LOCK", asyncio.Lock()), \
                    mock.patch.object(ak, "_STALE_CLEARED", False):
                async with ak._ROUND_LOCK:
                    waiting = asyncio.create_task(ak.tick(None, at, deps=deps))
                    await asyncio.sleep(0)
                    if expired:
                        deps.now = lambda: at.replace(hour=2, minute=20)
                    else:
                        store.runs_since.return_value = [{"status": "done"}]
                    cleared_early = store.fail_stale_runs.called
                await waiting
                self.assertFalse(cleared_early)
                store.fail_stale_runs.assert_called_once()
                self.assertEqual([], self.ran)
                self.assertEqual(not expired, store.runs_since.called)

    async def test_outside_or_near_the_end_of_a_window_nothing_runs(self):
        store = _NightStore()
        store.runs_since = lambda since, kinds: []
        # 時段：晚上 01:00～02:20、早上 08:00～09:30；02:18 離結束不到 window_tail_seconds（5 分鐘），不開新的一批
        for at in (NOW.replace(hour=3, minute=0), NOW.replace(hour=2, minute=18), NOW.replace(hour=7, minute=59)):
            await ak.tick(SimpleNamespace(), at, deps=self.deps(store, at))
        self.assertEqual([], self.ran)
        morning = NOW.replace(hour=8, minute=30)
        await ak.tick(SimpleNamespace(), morning, deps=self.deps(store, morning))
        self.assertEqual(["morning"], [k for k, _ in self.ran])

    def test_windows_avoid_the_diary_reembed_maintenance_and_sunday_reboot(self):
        from sys_settings.time_settings import MAINTENANCE_END

        (es, ee), (ms, me) = self.settings.evening_window, self.settings.morning_window
        self.assertTrue((0, 0) < es and ee < (2, 30), "日記 00:00 之後、週日 02:30 重開機之前（也在 03:00 補算向量之前）")
        self.assertTrue((MAINTENANCE_END.hour, MAINTENANCE_END.minute) < ms and ms < me, "04:00～07:30 維護之後")

    def test_wired_into_the_bot(self):
        with open(os.path.join(SRC_DIR, "discord_bot.py"), encoding="utf-8") as f:
            source = f.read()
        self.assertIn("ambient_knowledge.schedule_loop(bot)", source)


class WriteModeTests(unittest.IsolatedAsyncioTestCase):
    """開寫入的守門只數照跑不寫做完幾晚：做滿了寫入、少一晚照跑不寫並說差幾晚，開關是 dry_run 照原樣，不發警告。
    04:00 維護叫本地補寫時不帶替身的那條路在 `LocalDraftTests.test_from_maintenance_without_deps_writes_once_enough_nights`。"""

    def setUp(self):
        from sys_settings.llm_settings import KnowledgeJobSettings

        ak.owner_alerts.reset()
        self.addCleanup(ak.owner_alerts.reset)
        self.settings = KnowledgeJobSettings()

    def deps(self, dry_runs: int):
        return ak.NightDeps(store=_NightStore(dry_runs=dry_runs), jobs=_Jobs(), runner=_Runner(), settings=self.settings,
                            now=lambda: NOW)

    async def test_on_writes_once_enough_dry_run_nights_are_done(self):
        enough = self.settings.dry_run_nights_before_on
        self.assertEqual(("on", None), await ak.write_mode(self.deps(enough), "on"))
        mode, note = await ak.write_mode(self.deps(enough - 1), "on")
        self.assertEqual("dry_run", mode)
        self.assertIn(f"{enough - 1} 晚", note)
        self.assertEqual(("dry_run", None), await ak.write_mode(self.deps(enough), "dry_run"))
        self.assertEqual([], ak.owner_alerts.active())


class RoundSelectionTests(unittest.IsolatedAsyncioTestCase):
    """用同一個排程跑過好幾個時段。共用存放與工作佇列，每輪要重選供應商與已核價模型。"""

    def setUp(self):
        self.switch = SimpleNamespace(knowledge_mode="dry_run", knowledge_local_draft_mode="on",
                                      knowledge_provider="claude", claude_mode="on", openai_mode="on")
        self.models = {"claude": ("c1", "c2"), "openai": ("g1", "g2")}
        self.store = _NightStore()
        self.clock = NOW
        self.resources = ak.NightDeps(store=self.store, jobs=_Jobs(), runner=_Runner(), session_factory=_Session,
                                      now=lambda: self.clock)
        self.enterContext(mock.patch.object(ak, "NightDeps", return_value=self.resources))
        self.enterContext(mock.patch.object(ak, "_ROUND_LOCK", asyncio.Lock()))
        self.enterContext(mock.patch.object(ak.switches, "current", return_value=self.switch))
        self.choose = self.enterContext(mock.patch.object(
            ak, "nightly_models", side_effect=lambda provider, **kw: self.models.get(provider)))

    async def test_the_same_scheduler_picks_up_provider_and_model_changes_between_windows(self):
        self.enterContext(mock.patch.object(ak, "_STALE_CLEARED", False))
        recover = self.enterContext(mock.patch.object(ak, "recover_jobs", new_callable=mock.AsyncMock))
        rounds = []

        async def capture(bot, deps, deadline, **kwargs):
            rounds.append(deps)
            self.assertIs(self.resources.store, deps.store)
            self.assertIs(self.resources.runner, deps.runner)

        async def windows(label, tick, **kwargs):
            recover.assert_awaited_once()
            self.choose.assert_not_called()
            self.clock = NOW.replace(hour=1, minute=10)
            await tick(self.clock)
            self.switch.knowledge_provider = "openai"
            self.clock = self.clock.replace(hour=8, minute=10)
            await tick(self.clock)
            self.models["openai"] = ("g3", "g4")
            self.clock = self.clock.replace(hour=1) + timedelta(days=1)
            await tick(self.clock)

        with mock.patch("utils.due_loop.run_due_loop", windows), mock.patch.object(ak, "_evening", capture), \
                mock.patch.object(ak, "_morning", capture):
            await ak.schedule_loop(None)
        self.assertEqual([("claude", "c1", "c2"), ("openai", "g1", "g2"), ("openai", "g3", "g4")],
                         [(d.provider, d.settings.model, d.settings.larger_model) for d in rounds])
        self.assertEqual(3, self.choose.call_count, "早晚每一輪只決定一次，不覆寫上一輪的選擇")

    async def test_waiting_manual_evening_morning_and_local_drafts_select_after_the_lock(self):
        seen = []

        async def capture(target, deps, deadline, **kwargs):
            seen.append((target, deps.provider, deps.settings.model, deadline, kwargs.get("model")))

        with mock.patch.object(ak, "_evening", capture), mock.patch.object(ak, "_morning", capture), \
                mock.patch.object(ak, "_local", capture):
            async with ak._ROUND_LOCK:
                tasks = [asyncio.create_task(ak.run_evening("manual")),
                         asyncio.create_task(ak.run_morning("morning")),
                         asyncio.create_task(ak.local_drafts("draft", deadline=NOW, model="本地模型"))]
                await asyncio.sleep(0)
                self.switch.knowledge_provider = "openai"
                self.models["openai"] = ("g3", "g4")
            await asyncio.gather(*tasks)
        self.assertCountEqual([("manual", "openai", "g3", NOW + timedelta(hours=2), None),
                               ("morning", "openai", "g3", NOW + timedelta(hours=1), None),
                               ("draft", "openai", "g3", NOW, "本地模型")], seen)

    async def test_a_disabled_provider_or_missing_basic_model_cannot_charge_the_other_provider(self):
        self.enterContext(mock.patch.dict(ak._OUTCOMES, clear=True))
        self.enterContext(mock.patch.object(ak, "_report"))
        collecting = self.enterContext(mock.patch.object(ak, "collecting", return_value=set()))
        self.switch.knowledge_provider = "openai"
        self.switch.openai_mode = "off"
        self.assertEqual("skipped", (await ak.run_evening(None)).status)
        self.assertEqual("skipped", (await ak.run_morning(None)).status)
        collecting.reset_mock()
        self.assertEqual(0, await ak.local_drafts(None, deadline=NOW + timedelta(hours=1), model="本地模型"))
        collecting.assert_not_called()
        self.assertEqual([], self.store.names())
        self.switch.openai_mode = "on"
        self.models.clear()
        keys = SimpleNamespace(nightly_api_key="test")
        with mock.patch("sys_settings.llm_settings.OpenAISettings", return_value=keys), \
                mock.patch("sys_settings.llm_settings.ClaudeSettings", return_value=keys):
            for provider in ("openai", "claude"):
                self.switch.knowledge_provider = provider
                self.assertEqual("no_nightly_model", (await ak.run_evening(None)).failure)
                self.assertEqual("no_nightly_model", (await ak.run_morning(None)).failure)
        self.assertEqual([], self.resources.runner.specs)
        self.assertEqual(7, self.choose.call_count, "不能在檢查時換成另一份型號清單")


class RoundLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_morning_and_evening_never_run_together(self):
        release = asyncio.Event()
        order = []

        async def evening(bot, deps, deadline):
            order.append("evening start")
            await release.wait()
            order.append("evening end")

        async def morning(bot, deps, deadline, **kw):
            order.append("morning")

        deps = ak.NightDeps(store=object(), jobs=object(), runner=object(), settings=object(), session_factory=object)
        # 這把鎖在等的時候會綁在當下的事件迴圈上：換一把新的，別的測試的迴圈才不會撞到
        with mock.patch.object(ak, "_evening", evening), mock.patch.object(ak, "_morning", morning), \
                mock.patch.object(ak, "_ROUND_LOCK", asyncio.Lock()):
            first = asyncio.create_task(ak.run_evening(None, deps=deps, deadline=NOW))
            await asyncio.sleep(0)
            second = asyncio.create_task(ak.run_morning(None, deps=deps, deadline=NOW))
            await asyncio.sleep(0)
            self.assertEqual(["evening start"], order)
            release.set()
            await asyncio.gather(first, second)
        self.assertEqual(["evening start", "evening end", "morning"], order)



class LocalDraftTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from sys_settings.llm_settings import KnowledgeJobSettings

        self.settings = KnowledgeJobSettings()
        self.switch = SimpleNamespace(knowledge_local_draft_mode="on", knowledge_mode="on", claude_mode="on")
        channels = {10: SimpleNamespace(type="text", parent_id=None, category_id=None)}
        self.guild = SimpleNamespace(id=GUILD_ID, owner_id=OWNER, get_channel_or_thread=channels.get,
                                     get_channel=channels.get)
        self.rows = {"101": {"guild_id": "1", "content": "何意味這個詞是什麼", "author_id": "7", "is_deleted": False},
                     "103": {"guild_id": "1", "content": "何意味被刪掉的", "author_id": "9", "is_deleted": True}}
        self.yielded = []
        self.searched = []
        self.search_reply = None        # 給了就照這組參數回（`_found` 的參數），沒給回兩筆找得到的
        self.clock = [NOW.replace(hour=6, minute=0)]
        patches = [
            mock.patch.object(ak, "collecting", return_value=set()),
            mock.patch.object(ak, "_messages_by_id", side_effect=lambda ids: {i: r for i, r in self.rows.items() if i in ids}),
            mock.patch.object(ak, "_earliest_mention", return_value={}),
            mock.patch.object(ak, "_member_parts", return_value=["糯糯"]),
            mock.patch.object(ak, "_sleep", mock.AsyncMock()),
            mock.patch.object(ak, "fetch_page", side_effect=self._page),
            mock.patch("utils.discord_members.bot_owner_id", return_value=OWNER),
            mock.patch("llm.client.gpu_gate.yield_to_foreground", side_effect=self._yield),
            mock.patch.object(ak.owner_alerts, "emit"),
            mock.patch.object(ak.owner_alerts, "active", return_value=[]),
            mock.patch.object(ak.switches, "current", side_effect=lambda: self.switch),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _yield(self, label, **kwargs):
        self.yielded.append(label)
        return 0.0

    async def _page(self, session, url, **kwargs):
        plain = PAGE
        return ak.Page(ak._squash(plain), "", url, plain)

    async def search(self, query, **kwargs):
        self.searched.append(query)
        if self.search_reply is not None:
            return _found(**self.search_reply)
        return _found([_web("何意味", "https://a.example/1", "何意味是網路用語"),
                       _web("何意味２", "https://b.example/2", "常見於社群")])

    def store(self, *, evening_failure="claude_down", candidates=None):
        store = _NightStore(candidates=candidates if candidates is not None else [
            _candidate(samples=[_sample(1, 101), _sample(3, 103)])])
        self.runs = [] if evening_failure == "none" else [
            {"kind": "evening", "status": "failed", "detail": {"failure": evening_failure}}]
        store.runs_since = lambda since, **kw: [r for r in self.runs if r["kind"] in kw.get("kinds", (r["kind"],))]
        return store

    def llm(self, *items):
        return SimpleNamespace(chat_with_tools=mock.AsyncMock(
            return_value=SimpleNamespace(content=_answer(*items), tool_calls=[], finish_reason="stop")))

    async def draft(self, store, llm, deadline=None):
        deps = ak.NightDeps(store=store, jobs=_Jobs(), runner=_Runner(), settings=self.settings,
                            now=lambda: self.clock[0], session_factory=_Session)
        return await ak.local_drafts(self.guild, deadline=deadline or NOW.replace(hour=7, minute=20), model="本地模型",
                                     deps=deps, llm=llm, search=self.search)

    async def test_an_outage_uses_the_draft_path_even_when_comparison_is_enabled(self):
        self.switch.knowledge_local_compare_mode = "on"
        store = self.store(evening_failure="money")
        self.assertEqual(1, await self.draft(store, self.llm(GOOD_ITEM)))
        self.assertEqual("money", store.finished["detail"]["reason"])
        self.assertNotIn("comparison_runs", store.names())
        self.assertIn("write_sense", store.names())

    async def test_comparison_samples_all_three_decisions_and_stops_at_thirty_across_restarts(self):
        """不能只挑兩邊都答得出來的詞。從已完成的配對扣名額，重跑也不能多算。"""
        def item(number, decision, promote=False):
            return {"comparison_input": {"key": str(number)}, "ref": f"c{number}",
                    "decision": decision, "promote": promote}

        items = [item(i, "skip") for i in range(1, 7)] + [item(7, "write"), item(8, "write", True)]
        items.extend([{"ref": "d1"}, {"ref": "v1"}, {"ref": "c9", "unchecked": "搜尋失敗"}])
        store = self.store(evening_failure=None)
        self.runs = [{"kind": "evening", "id": 42, "status": "done",
                      "detail": {"items": items, "provider": "openai"}}]
        deps = ak.NightDeps(store=store, settings=self.settings)
        history = [{"decision": "skip", "online": items[0]}, {"error": "search"}]
        store.comparison_runs = lambda: [{"model": "本地", "detail": {"items": history}}]

        async def plan():
            return await ak._local_plan(deps, NOW, draft=False, compare=True)

        reason, chosen = await plan()
        self.assertEqual("compare", reason)
        self.assertEqual(["c8", "c7", "c1", "c2", "c3"], [entry["ref"] for entry in chosen])
        self.assertTrue(all(entry["provider"] == "openai" for entry in chosen))
        history.extend([history[0]] * 28)
        self.assertEqual(1, len((await plan())[1]))
        history.append(history[0])
        self.assertIsNone(await plan())
        history.clear()
        self.runs.append({"kind": "local", "status": "done"})
        self.assertIsNone(await plan())

    async def test_comparison_off_or_owner_disabled_never_calls_the_model(self):
        store, llm = self.store(evening_failure=None), self.llm(GOOD_ITEM)
        store.comparison_runs = mock.Mock(return_value=[])
        self.runs[0]["status"] = "done"
        self.assertEqual(0, await self.draft(store, llm))
        self.switch.knowledge_local_compare_mode = "on"
        self.switch.claude_mode = "off"
        self.assertEqual(0, await self.draft(store, llm))
        store.comparison_runs.assert_not_called()
        llm.chat_with_tools.assert_not_awaited()

    async def test_drafts_are_written_as_pending_local_senses(self):
        store, llm = self.store(), self.llm(GOOD_ITEM)
        priorities = []
        llm.chat_with_tools.side_effect = lambda **kwargs: priorities.append(current_priority()) or mock.DEFAULT
        with gpu_priority(Priority.DIRECT):
            self.assertEqual(1, await self.draft(store, llm))
            self.assertEqual(current_priority(), Priority.DIRECT)
        self.assertEqual(priorities, [Priority.BACKGROUND])
        (write,) = [c for c in store.calls if c[0] == "write_sense"]
        sense, evidence = write[1]
        self.assertEqual(("local", "pending", False), (sense.source, sense.status, write[2]["promote"]))
        self.assertIn(("upsert_term", ("何意味",), {"kind": "public", "source": "local"}), store.calls)
        self.assertEqual(2, sum(e.verified for e in evidence), "佐證照晚上那套核對、連結果一起寫")
        (call,) = llm.chat_with_tools.await_args_list
        sent = call.kwargs["messages"][1]["content"]
        self.assertNotIn("被刪掉的", sent, "被刪的樣本不交給本地模型")
        self.assertIn('<page url="https://a.example/1">', sent)
        self.assertIs(ak.LOCAL_DRAFT_FORMAT, call.kwargs["response_format"])
        self.assertEqual("本地模型", call.kwargs["model"])
        self.assertEqual("local", store.calls[[n for n, *_ in store.calls].index("start_run")][1][0])
        self.assertEqual([], store.marked, "本地補寫不標查過：晚上照樣要交給線上模型")

    async def test_a_search_that_was_not_done_writes_no_draft_and_stops_the_round(self):
        two = [_candidate(key=f"詞{i}", samples=[_sample(100 + i, 101)], last_id=i) for i in range(2)]
        self.rows["101"]["content"] += " 詞0 詞1"
        for label, reply in NOT_SEARCHED_CASES.items():
            self.searched.clear()
            self.search_reply = reply
            store, llm = self.store(candidates=two), self.llm(GOOD_ITEM)
            with self.subTest(label), self.assertLogs(ak.logger, "WARNING"):
                self.assertEqual(0, await self.draft(store, llm))
                llm.chat_with_tools.assert_not_awaited()
                self.assertEqual(1, len(self.searched), "第一個詞沒查成，後面的詞這一輪不再搜")
                self.assertEqual([], [n for n in store.names() if n in _NightStore.WRITES], "不寫草稿")
                self.assertEqual([], store.marked, "也不標查過：下一輪照樣是候選")
                (item,) = store.finished["detail"]["items"]
                self.assertEqual("search", item["error"])
                self.assertTrue(item["reason"], "執行紀錄裡有沒查成的原因")
                self.assertIn("搜尋沒查成，2 個詞沒寫", store.finished["note"])

    async def test_a_search_that_found_nothing_still_lets_the_model_draft(self):
        for label, reply in SEARCHED_EMPTY_CASES.items():
            self.searched.clear()
            self.search_reply = reply
            store, llm = self.store(), self.llm(GOOD_ITEM)
            with self.subTest(label):
                await self.draft(store, llm)
                llm.chat_with_tools.assert_awaited_once()
                self.assertTrue(all(item.get("error") != "search" for item in store.finished["detail"]["items"]))

    async def test_without_a_search_handed_in_the_draft_asks_search_mcp(self):
        asked = []

        async def remote(query, **kwargs):
            asked.append((query, {k: v for k, v in kwargs.items() if k != "settings"}))
            return await self.search(query)

        store = self.store()
        deps = ak.NightDeps(store=store, jobs=_Jobs(), runner=_Runner(), settings=self.settings,
                            now=lambda: self.clock[0], session_factory=_Session)
        with mock.patch("llm.retrievers.intel.client.remote_search_web", remote):
            await ak.local_drafts(self.guild, deadline=NOW.replace(hour=7, minute=20), model="本地模型", deps=deps,
                                  llm=self.llm(GOOD_ITEM))
        self.assertEqual(asked, [("何意味 是什麼意思", {})], "不帶號碼牌：不接 Claude 網搜備援；沒說不走瀏覽器備援")

    async def test_from_maintenance_without_deps_writes_once_enough_nights(self):
        """04:00 維護叫本地補寫時不帶 deps（正式的存放、設定由 `_deps` 補上）：照跑不寫做滿了一樣寫入。開寫入的守門
        不能看只有介面層交得進來的東西，不然這條路永遠只記不寫。"""
        store, real = self.store(), ak.NightDeps
        with mock.patch.object(ak, "NightDeps", lambda: real(now=lambda: self.clock[0])), \
                mock.patch.object(ak, "KnowledgeStore", return_value=store), \
                mock.patch("services.hermes_jobs.HermesJobStore", _Jobs), mock.patch.object(ak, "_RUNNER", _Runner()), \
                mock.patch("utils.safe_fetch.public_only_session", _Session):
            written = await ak.local_drafts(self.guild, deadline=NOW.replace(hour=7, minute=20), model="本地模型",
                                            llm=self.llm(GOOD_ITEM), search=self.search)
        self.assertEqual(1, written)
        self.assertEqual("on", store.calls[[n for n, *_ in store.calls].index("start_run")][2]["mode"])
        self.assertEqual(1, len([c for c in store.calls if c[0] == "write_sense"]))

    async def test_a_public_draft_keeps_its_group_usage(self):
        store = self.store()
        self.assertEqual(1, await self.draft(store, self.llm(dict(GOOD_ITEM, group_usage="群裡多半拿來自嘲"))))
        (write,) = [c for c in store.calls if c[0] == "write_sense"]
        self.assertEqual("群裡多半拿來自嘲", write[1][0].group_usage)
        self.assertEqual("群裡多半拿來自嘲", store.finished["detail"]["items"][0]["usage"])

    async def test_dry_run_writes_no_draft(self):
        self.switch.knowledge_mode = "dry_run"
        store = self.store()
        self.assertEqual(1, await self.draft(store, self.llm(GOOD_ITEM)))
        self.assertEqual([], [n for n in store.names() if n in _NightStore.WRITES])
        self.assertTrue(store.finished["detail"]["items"][0]["drafted"])

    async def test_when_it_does_not_run(self):
        cases = {
            "開關關著": dict(knowledge_local_draft_mode="off"),
            "夜間資料庫關著": dict(knowledge_mode="off"),
            "線上模型是群主關的": dict(claude_mode="off"),
        }
        for label, change in cases.items():
            self.switch = SimpleNamespace(**{**dict(knowledge_local_draft_mode="on", knowledge_mode="on", claude_mode="on"),
                                             **change})
            store = mock.MagicMock()
            self.assertEqual(0, await self.draft(store, self.llm(GOOD_ITEM)), label)
            self.assertEqual([], store.mock_calls, label)
        self.switch = SimpleNamespace(knowledge_local_draft_mode="on", knowledge_mode="on", claude_mode="on")
        # 只有晚上那輪因連不上、額度或錢不夠沒做完才補寫；"none"＝晚上那輪沒跑過
        for failure in ("none", None, "hermes_busy", "no_nightly_key"):
            store, llm = self.store(evening_failure=failure), self.llm(GOOD_ITEM)
            self.assertEqual(0, await self.draft(store, llm), failure)
            llm.chat_with_tools.assert_not_awaited()
        for failure in ("claude_down", "hermes_down", "quota", "money"):
            self.assertEqual(1, await self.draft(self.store(evening_failure=failure), self.llm(GOOD_ITEM)), failure)
        late = self.store()
        self.assertEqual(0, await self.draft(late, self.llm(GOOD_ITEM), deadline=self.clock[0]), "過了截止：啟動補跑時直接跳過")
        self.assertNotIn("start_run", late.names())
        self.guild.owner_id = 5
        with self.assertLogs(ak.logger, "INFO") as logs:
            self.assertEqual(0, await self.draft(self.store(), self.llm(GOOD_ITEM)), "不是主伺服器")
        self.assertIn("不是主伺服器", "\n".join(logs.output), "跳過要留一行，不然停了也沒人知道")

    async def test_one_word_failing_does_not_stop_the_rest(self):
        """本地模型對一個詞逾時、回錯，或一個詞的網頁轉不成文字：只記那個詞，下一個照做；整個連不上才停。"""
        from llm.client.http_client import LlmAPIError, LlmConnectionError, LlmTimeoutError

        many = [_candidate(key=f"詞{i}", samples=[_sample(10 + i, 101)], last_id=i) for i in range(4)]
        self.rows["101"]["content"] += " 詞0 詞1 詞2 詞3"
        good = SimpleNamespace(content=_answer(dict(GOOD_ITEM, ref="c4")), tool_calls=[], finish_reason="stop")
        llm = SimpleNamespace(chat_with_tools=mock.AsyncMock(side_effect=[
            LlmTimeoutError("等太久", waited_for_reply=True), LlmAPIError("壞了", status=500), RuntimeError("意外"), good]))
        store = self.store(candidates=many)
        with self.assertLogs(ak.logger, "WARNING"):
            await self.draft(store, llm)
        self.assertEqual(4, llm.chat_with_tools.await_count, "前面三個壞了，第四個照做")
        items = store.finished["detail"]["items"]
        self.assertEqual(["LlmTimeoutError", "LlmAPIError", "RuntimeError"], [i.get("error") for i in items[:3]])
        self.assertEqual("done", store.finished["status"])
        llm = SimpleNamespace(chat_with_tools=mock.AsyncMock(side_effect=LlmConnectionError("連不上")))
        store = self.store(candidates=many)
        with self.assertLogs(ak.logger, "WARNING"):
            await self.draft(store, llm)
        self.assertEqual(1, llm.chat_with_tools.await_count, "整個連不上：剩下的也一樣，停")
        self.assertIn("3 個詞沒寫", store.finished["note"])

    async def test_one_round_a_day_even_when_maintenance_is_run_again(self):
        """群主按「補跑 04:00 維護」時第 ⑥ 步會再跑：今天已經補寫完一輪就不再寫（一晚才不會超過 local_draft_max 個），
        做壞的那輪不算。"""
        store = self.store()
        self.assertEqual(1, await self.draft(store, self.llm(GOOD_ITEM)))
        again, llm = self.store(), self.llm(GOOD_ITEM)
        self.runs.append({"kind": "local", "status": "done", "detail": {}})
        self.assertEqual(0, await self.draft(again, llm))
        llm.chat_with_tools.assert_not_awaited()
        self.assertNotIn("start_run", again.names())
        failed, llm = self.store(), self.llm(GOOD_ITEM)
        self.runs.append({"kind": "local", "status": "failed", "detail": {}})
        self.assertEqual(1, await self.draft(failed, llm), "做壞的那輪不算補寫過")

    async def test_the_local_model_is_not_started_after_waiting_or_reading_past_the_deadline(self):
        deadline = NOW.replace(hour=7, minute=20)
        for wait in (True, False):
            self.clock[0] = deadline - timedelta(minutes=1)
            self.searched.clear()
            store, llm = self.store(), self.llm(GOOD_ITEM)

            async def slow(*args, **kwargs):
                self.clock[0] = deadline
                return ak.Page("", "讀不到")

            target = "llm.client.gpu_gate.yield_to_foreground" if wait else "llm.ambient.ambient_knowledge.fetch_page"
            with self.subTest(wait=wait), mock.patch(target, side_effect=slow):
                self.assertEqual(0, await self.draft(store, llm, deadline))
                llm.chat_with_tools.assert_not_awaited()
                self.assertEqual(0 if wait else 1, len(self.searched))
                self.assertEqual(1, store.finished["detail"]["left_over"])

    async def test_yields_between_words_and_stops_at_the_deadline(self):
        many = [_candidate(key=f"詞{i}", samples=[_sample(10 + i, 101)], last_id=i) for i in range(3)]
        self.rows["101"]["content"] += " 詞0 詞1 詞2"
        store = self.store(candidates=many)
        llm = self.llm()
        deadline = NOW.replace(hour=7, minute=20)

        async def slow(*args, **kwargs):
            self.clock[0] = deadline           # 第一個詞寫完就到截止
            return SimpleNamespace(content=_answer(), tool_calls=[], finish_reason="stop")

        llm.chat_with_tools.side_effect = slow
        await self.draft(store, llm, deadline=deadline)
        self.assertEqual(1, llm.chat_with_tools.await_count)
        self.assertEqual(1, len(self.yielded), "每個詞開始前讓路給前景")
        self.assertIn("2 個詞沒寫", store.finished["note"])

    def test_the_local_format_has_the_same_fields_as_the_night_items(self):
        schema = ak.LOCAL_DRAFT_FORMAT["json_schema"]["schema"]["properties"]["items"]["items"]
        self.assertEqual(set(ak.NightItem.model_fields), set(schema["properties"]))
        self.assertEqual(set(ak.WebEvidenceItem.model_fields), set(schema["properties"]["web_evidence"]["items"]["properties"]))


if __name__ == "__main__":
    unittest.main()
