"""網路搜尋的評估程式（`llm/retrievers/web/eval/evaluate.py`）與它用來比對網址的 `searxng.url_key`。

守的底線：
  - 考卷每題要有工具認得的題目類型、查詢字、對題條件（hosts、terms 或 expect_answer），缺了讀考卷時就報錯
  - 對題：網域落在 hosts（子網域也算、別的網域結尾剛好一樣不算），或標題加摘要含 terms 的每一個詞（全形半形、大小寫不分）；
    名次從 1 開始；新的只算日期在 fresh_days 內而且對題的；同一頁（url_key 相同）第二次出現算一筆重複
  - 每題走 `WebSearchTools`（和 /askai、插話、search-mcp 同一條路），不接 Claude 備援；題與題之間至少停 3 秒，
    給更小的也照 3 秒；第一題前不停
  - 總表是題數：對題@k 只算看網頁的題、網站@5 只算給了 hosts 的題、答案只算天氣匯率、有新的只算給了 fresh_days 的題
  - url_key：http／https、www.、結尾斜線、錨點、追蹤參數、百分比編碼不算不同；論壇文章編號這類查詢參數算不同

hermetic：假的網路搜尋，不打 SearXNG。

執行：
    cd src && python -m unittest test.test_web_search_exam -v
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.retrievers.web.eval import evaluate as ev  # noqa: E402
from llm.retrievers.web.searxng import url_key  # noqa: E402
from sys_settings.llm_settings import AskAIWebSettings  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=APP_TZ)


def item(url, title="t", snippet="s", date=""):
    return {"url": url, "title": title, "snippet": snippet, "published_date": date}


class UrlKeyTests(unittest.TestCase):
    def test_the_same_page_written_differently_gets_one_key(self):
        same = ["https://www.example.com/a/b/", "http://example.com/a/b", "https://EXAMPLE.com/a/b#top",
                "https://example.com/a/b?utm_source=x&fbclid=y"]
        self.assertEqual(len({url_key(u) for u in same}), 1, [url_key(u) for u in same])
        self.assertEqual(url_key("https://zh.wikipedia.org/wiki/%E9%B3%B4%E6%BD%AE"),
                         url_key("https://zh.wikipedia.org/wiki/鳴潮"))

    def test_article_ids_in_the_query_still_tell_pages_apart(self):
        self.assertNotEqual(url_key("https://forum.gamer.com.tw/C.php?bsn=74934&snA=1"),
                            url_key("https://forum.gamer.com.tw/C.php?bsn=74934&snA=2"))
        self.assertNotEqual(url_key("https://example.com:8443/a"), url_key("https://example.com/a"))
        self.assertEqual(url_key("https://[bad"), "https://[bad", "拆不開的原樣當鍵")


class QuestionFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _load(self, questions):
        path = self.tmp / "q.json"
        path.write_text(json.dumps({"questions": questions}, ensure_ascii=False), encoding="utf-8")
        return ev.load_questions(path)

    def test_a_question_needs_a_known_kind_a_query_and_a_way_to_judge_it(self):
        ok = self._load([{"qid": "g01", "kind": "general", "query": "a", "terms": ["a"]},
                         {"qid": "w01", "kind": "weather", "query": "Taipei", "expect_answer": True}])
        self.assertEqual([q["qid"] for q in ok], ["g01", "w01"])
        for bad in ({"qid": "b", "kind": "video", "query": "a", "terms": ["a"]},
                    {"qid": "b", "kind": "general", "query": " ", "terms": ["a"]},
                    {"qid": "b", "kind": "general", "query": "a"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self._load([bad])


class JudgeTests(unittest.TestCase):
    def test_relevance_by_host_or_by_every_term(self):
        question = {"qid": "g01", "kind": "general", "query": "q", "hosts": ["gamer.com.tw"], "terms": ["莉莉", "配隊"]}
        payload = {"results": [item("https://notgamer.com.tw/1", title="莉莉"),             # 網域結尾一樣但不是
                               item("https://x.example/2", title="ＬＩＬＩ 莉莉", snippet="配隊推薦"),
                               item("https://forum.gamer.com.tw/3")]}
        result = ev.judge(question, payload, now=NOW, elapsed_ms=12.0)
        self.assertEqual((result.rank, result.host_rank, result.host_checked), (2, 3, True))
        self.assertEqual([r["relevant"] for r in result.returned], [False, True, True])

    def test_terms_ignore_width_and_case(self):
        question = {"qid": "x", "kind": "general", "query": "q", "terms": ["hdmi"]}
        result = ev.judge(question, {"results": [item("https://a.example", title="ＨＤＭＩ 1.4")]}, now=NOW, elapsed_ms=1)
        self.assertEqual(result.rank, 1)

    def test_fresh_counts_only_recent_relevant_results_and_duplicates_are_counted(self):
        question = {"qid": "n01", "kind": "news", "query": "q", "terms": ["台積電"], "fresh_days": 30}
        payload = {"results": [item("https://a.example/1", title="台積電", date="2026-11-20"),
                               item("https://a.example/2", title="台積電", date="2026-09-01"),   # 太舊
                               item("https://b.example/3", title="別的", date="2026-11-27"),      # 不對題
                               item("http://www.a.example/1/", title="台積電")]}                  # 同一頁
        result = ev.judge(question, payload, now=NOW, elapsed_ms=1)
        self.assertEqual((result.fresh, result.dated, result.duplicates, result.results), (1, 3, 1, 4))

    def test_answer_questions_look_at_the_answers(self):
        question = {"qid": "w01", "kind": "weather", "query": "Taipei", "expect_answer": True}
        self.assertTrue(ev.judge(question, {"answers": ["Taipei 天氣"], "results": []}, now=NOW, elapsed_ms=1).answered)
        missed = ev.judge(question, {"error": "天氣服務這次沒回應"}, now=NOW, elapsed_ms=1)
        self.assertEqual((missed.answered, missed.error, missed.fresh), (False, "天氣服務這次沒回應", None))
        page = ev.judge({"qid": "g", "kind": "general", "query": "q", "terms": ["a"]}, {"results": []}, now=NOW,
                        elapsed_ms=1)
        self.assertIsNone(page.answered)


class RunExamTests(unittest.IsolatedAsyncioTestCase):
    QUESTIONS = [{"qid": "g01", "category": "game", "kind": "general", "query": "鳴潮 兌換碼", "terms": ["兌換碼"]},
                 {"qid": "n01", "category": "news", "kind": "news", "query": "台積電", "terms": ["台積電"], "fresh_days": 30},
                 {"qid": "w01", "category": "weather", "kind": "weather", "query": "Taipei", "expect_answer": True}]

    async def test_every_question_goes_through_the_shared_tool_with_a_pause_between(self):
        built, asked, slept = [], [], []

        class FakeTools:
            def __init__(self, **kwargs):
                built.append(kwargs)

            async def execute(self, name, arguments):
                asked.append((name, arguments))
                return json.dumps({"results": [item("https://a.example", title="兌換碼 台積電", date="2026-11-27")],
                                   "answers": ["Taipei 天氣"] if arguments["kind"] == "weather" else []})

        async def sleep(seconds):
            slept.append(seconds)

        with mock.patch.object(ev, "WebSearchTools", FakeTools):
            results = await ev.run_exam(self.QUESTIONS, settings=AskAIWebSettings(), pause_seconds=0.5,
                                        now=lambda: NOW, sleep=sleep)
        self.assertEqual([a for _, a in asked], [{"query": "鳴潮 兌換碼", "kind": "general"},
                                                 {"query": "台積電", "kind": "news"},
                                                 {"query": "Taipei", "kind": "weather"}])
        self.assertTrue(all(name == "web_search" for name, _ in asked))
        self.assertTrue(all(b.get("fallback") is None and b.get("screen") is None for b in built), "不接備援、不檢查名字")
        self.assertEqual(slept, [ev.MIN_PAUSE_SECONDS] * 2, "第一題前不停；給太小照最少的秒數")
        self.assertEqual([(r.rank, r.fresh, r.answered) for r in results], [(1, None, None), (1, 1, None), (None, None, True)])

    def test_summary_counts_each_kind_of_question_on_its_own(self):
        def result(qid, category, *, rank=None, host=None, hosts=False, answered=None, fresh=None, dated=0, n=0, dup=0,
                   error=""):
            return ev.QuestionResult(qid=qid, category=category, kind="general", query="q", rank=rank,
                                     host_checked=hosts, host_rank=host, answered=answered, results=n, dated=dated,
                                     fresh=fresh, duplicates=dup, error=error, elapsed_ms=10.0)

        results = [result("g1", "game", rank=1, host=5, hosts=True, n=5, dated=1),
                   result("g2", "game", rank=6, host=None, hosts=True, n=5, dup=2),
                   result("n1", "news", rank=2, fresh=0, n=5, dated=5),
                   result("w1", "weather", answered=True),
                   result("c1", "currency", answered=False, error="沒回應")]
        s = ev.summarize(results)
        self.assertEqual((s["n"], s["pages_n"], s["hit@1"], s["hit@5"]), (5, 3, 1, 2))
        self.assertEqual((s["hosts_n"], s["host@5"], s["answers_n"], s["answered"]), (2, 1, 2, 1))
        self.assertEqual((s["fresh_n"], s["fresh"], s["dated_share"], s["duplicates"], s["errors"]), (1, 0, 0.4, 2, 1))
        self.assertEqual(ev.by_category(results)["game"]["hit@5"], 1)
        self.assertIn("all", ev.format_table(results).splitlines()[-1])
        self.assertIsNone(ev.summarize([])["dated_share"])

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        with mock.patch.object(ev, "REPORTS_DIR", tmp / "reports"):
            path = ev.write_report(results, label="改動前", settings={"top_k": 5})
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(path.name.endswith("-改動前.json"))
        self.assertEqual((payload["settings"], payload["summary"]["hit@5"], payload["questions"][0]["qid"]),
                         ({"top_k": 5}, 2, "g1"))


if __name__ == "__main__":
    unittest.main()
