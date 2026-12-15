"""搜尋結果的重新排序（`services/search/rerank.py` 與 `SearchIndex._rerank`）：reranker 把前幾十篇重排過。

守的底線：
  - reranker 壞掉、等 GPU 太久、回傳筆數不對、開關關著：都照重排前的名次，搜尋不能失敗
  - 問「這次、最新、現在」時分數差不多的新文在前（歷年的兌換碼文章分數都在 0.99 以上）；問過去的事不偏向新文
  - 重排在「每種來源最多幾筆」之前：先決定誰最相關，再套上限
  - 問句向量與重排共用一次搜尋的等 GPU 額度：向量那步等不到或用完，重排就不再等（不然插話要白等兩次）
  - reranker 讀使用者的原句（它是拿自然語言問句訓練的）加上查詢字裡原句沒有的詞，挑段落還是看查詢字

同檔另有只重排前 N 篇、送的段落（標題＋最相關的一段）、拿到閘門才讀模型名、分數放回原位幾組。
reranker、向量庫、GPU 閘門、後端 HTTP 都是假的。
"""

import os
import sys
import unittest
from datetime import date
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.client.http_client import LlmHttpClient  # noqa: E402
from services.search.rerank import HttpReranker, best_passage  # noqa: E402
from services.search.text import normalize  # noqa: E402
from llm.client.gpu_gate import GpuBusy  # noqa: E402
from test.test_search_index import SearchIndexTestBase, StubVectorStore  # noqa: E402


class StubReranker:
    """依段落裡有沒有指定的字給分；`error` 給了就丟出來；記下收到的問題與段落。"""

    def __init__(self, favourite="", error=None, wrong_count=False):
        self.favourite, self.error, self.wrong_count, self.calls = favourite, error, wrong_count, []
        self.queries, self.waits = [], []

    def rerank(self, query, passages, max_wait_seconds=None):
        self.queries.append(query)
        self.waits.append(max_wait_seconds)
        self.calls.append(list(passages))
        if self.error:
            raise self.error
        scores = [1.0 if self.favourite and self.favourite in p else 0.0 for p in passages]
        return scores[:-1] if self.wrong_count else scores


class RerankInSearchTests(SearchIndexTestBase):
    def setUp(self):
        super().setUp()
        # 關鍵字排名：001（標題、內文都有，最多次）> 002 > 003；只有 003 真的回答了「每兩週」
        self.db.ptt("M.1.A.001", "[鳴潮] 深塔海墟", "深塔海墟深塔海墟深塔海墟，閒聊")
        self.db.ptt("M.1.A.002", "[鳴潮] 心得", "深塔海墟好難打")
        self.db.ptt("M.1.A.003", "[鳴潮] 整理", "深塔海墟每兩週重置一次")

    def test_reranker_moves_the_real_answer_up(self):
        plain = self.ids(self.make_index().search("深塔海墟"))
        reranked = self.ids(self.make_index(reranker=StubReranker("每兩週")).search("深塔海墟"))

        self.assertNotEqual(plain[0], "ptt:M.1.A.003")
        self.assertEqual(reranked[0], "ptt:M.1.A.003")
        self.assertEqual(reranked[1:], [d for d in plain if d != "ptt:M.1.A.003"])   # 同分照原本的名次

    def test_only_the_first_candidates_are_reranked(self):
        index = self.make_index(reranker=StubReranker("每兩週"))
        index.rerank_candidates = 2

        ids = self.ids(index.search("深塔海墟"))

        self.assertEqual(len(index.reranker.calls[0]), 2)
        self.assertEqual(ids[-1], "ptt:M.1.A.003")   # 在前 2 篇之外，不參加重排

    def test_failures_and_switch_off_keep_the_original_order(self):
        plain = self.ids(self.make_index().search("深塔海墟"))
        for name, kwargs in (
            ("出錯", {"reranker": StubReranker("每兩週", error=TimeoutError("GPU 等太久"))}),
            ("筆數不對", {"reranker": StubReranker("每兩週", wrong_count=True)}),
        ):
            with self.subTest(name), self.assertLogs("services.search.index", level="WARNING"):
                self.assertEqual(self.ids(self.make_index(**kwargs).search("深塔海墟")), plain)
        off = StubReranker("每兩週")
        self.assertEqual(self.ids(self.make_index(reranker=off, rerank_enabled=lambda: False).search("深塔海墟")), plain)
        self.assertEqual(off.calls, [])

    def test_rerank_happens_before_the_per_source_cap(self):
        index = self.make_index(reranker=StubReranker("每兩週"), per_source_limit=1)

        self.assertEqual(self.ids(index.search("深塔海墟")), ["ptt:M.1.A.003"])

    def test_passages_are_title_plus_the_most_relevant_part(self):
        long_body = "\n".join(["版本更新的其他說明。" * 30, "深塔海墟每兩週重置一次", "其他無關內容。" * 30])
        self.db.article(1, "3.7 版本說明", f"<p>{long_body}</p>")
        stub = StubReranker()
        self.make_index(reranker=stub).search("深塔海墟 重置")

        passage = next(p for p in stub.calls[0] if p.startswith("3.7 版本說明"))
        self.assertIn("深塔海墟每兩週重置一次", passage)
        # 段落上限 500 字（設定 rerank_passage_chars 的預設），再加上標題那一行
        self.assertLessEqual(len(passage), 500 + len("3.7 版本說明\n"))


    def test_reranker_reads_the_original_question_but_passages_follow_the_query(self):
        # 切成兩段：第一段全是「版本更新的其他說明」，第二段才有答案
        long_body = "\n".join(["版本更新的其他說明。" * 49, "深塔海墟每兩週重置一次。" + "其他無關內容。" * 30])
        self.db.article(1, "3.7 版本說明", f"<p>{long_body}</p>")
        stub = StubReranker()
        # 原句和第一段重疊的兩字組比較多：挑段落若改看原句，會把沒有答案的那段送去重排
        question = "請問多久一次？版本更新的其他說明裡有寫嗎"
        self.make_index(reranker=stub).search("深塔海墟 重置", question=question)

        self.assertEqual(stub.queries, [normalize(question) + " 深塔海墟 重置"])
        passage = next(p for p in stub.calls[0] if p.startswith("3.7 版本說明"))
        self.assertIn("深塔海墟每兩週重置一次", passage)

    def test_reranker_also_reads_query_words_the_question_lacks(self):
        # 原句沒提到要找的那隻，只讀原句時 reranker 不知道這次在找誰
        self.db.ptt("M.1.A.004", "[情報] 穗穗", "穗穗 屬性 衍射")
        self.db.ptt("M.1.A.005", "[閒聊] 今汐", "今汐 屬性 跟穗穗一樣嗎")
        question = "現在開著的角色活動喚取裡，有哪一隻跟今汐同屬性？"
        for query, tail in (("穗穗 屬性", " 穗穗"),           # 「屬性」原句有了，不再接一次
                            ("穗穗、屬性 穗穗", " 穗穗"),     # 標點也切開、重複的只接一次
                            ("今汐 屬性", ""),                # 都在原句裡：跟只讀原句一樣
                            (question, "")):                  # 查詢字就是原句（考卷的原句模式）
            with self.subTest(query):
                stub = StubReranker()
                self.make_index(reranker=stub).search(query, question=question)
                self.assertEqual(stub.queries, [normalize(question) + tail])

    def test_case_is_ignored_when_matching_but_kept_when_adding(self):
        # 沒有原句時 reranker 讀的是查詢字原本的寫法，接上去的詞也照原本的寫法
        for query, question, tail in (("up 深塔海墟", "這期 UP 是誰？", " 深塔海墟"),
                                      ("UP 深塔海墟 up", "這期是誰？", " UP 深塔海墟")):
            with self.subTest(query):
                stub = StubReranker()
                self.make_index(reranker=stub).search(query, question=question)
                self.assertEqual(stub.queries, [normalize(question) + tail])

    def test_blank_question_falls_back_to_the_query(self):
        stub = StubReranker()
        self.make_index(reranker=stub).search("深塔海墟", question="  ")

        self.assertEqual(stub.queries, [normalize("深塔海墟")])


class ScoreTable:
    """段落裡有表上的字就給那個分數，沒有給 0。"""

    def __init__(self, table):
        self.table = table

    def rerank(self, query, passages, max_wait_seconds=None):
        return [next((score for word, score in self.table.items() if word in p), 0.0) for p in passages]


class RerankRecencyTests(SearchIndexTestBase):
    def setUp(self):
        super().setUp()
        # 關鍵字排名：舊的 2.8 那篇關鍵字比較密，排第一
        self.db.ptt("M.1.A.001", "[鳴潮] 2.8 前瞻兌換碼", "前瞻兌換碼前瞻兌換碼：ENDLESSSUMMER",
                    published="2025-11-07 18:00:00.000000")
        self.db.ptt("M.1.A.002", "[鳴潮] 3.8 前瞻特別通訊", "本次前瞻兌換碼：TRAINOFSOULS",
                    published="2026-11-06 20:46:41.000000")

    def search(self, table, question="這次前瞻兌換碼是什麼", **options):
        index = self.make_index(reranker=ScoreTable(table), today=lambda: date(2026, 11, 9), **options)
        return self.ids(index.search("前瞻 兌換碼", question=question))

    def test_nearly_equal_scores_put_the_newer_post_first(self):
        table = {"ENDLESSSUMMER": 0.9994, "TRAINOFSOULS": 0.9992}

        self.assertEqual(self.search(table, rerank_recency_per_year=0)[0], "ptt:M.1.A.001")   # 只看分數：舊的在前
        self.assertEqual(self.search(table), ["ptt:M.1.A.002", "ptt:M.1.A.001"])
        self.assertEqual(self.search(table, question="現在的前瞻兌換碼")[0], "ptt:M.1.A.002")

    def test_question_about_a_past_event_is_not_tilted_toward_newer_posts(self):
        # 問「2.8 那次」：正確答案就是舊文，提到同一件事的新文分數只差一點點，不能因為比較新就排到前面
        table = {"ENDLESSSUMMER": 0.9994, "TRAINOFSOULS": 0.9992}

        self.assertEqual(self.search(table, question="2.8 前瞻的兌換碼是什麼")[0], "ptt:M.1.A.001")

    def test_clearly_more_relevant_older_post_stays_first(self):
        self.assertEqual(self.search({"ENDLESSSUMMER": 0.999, "TRAINOFSOULS": 0.95}),
                         ["ptt:M.1.A.001", "ptt:M.1.A.002"])

    def add_denser_old_posts(self):
        # 舊文的關鍵字比較密，把候選與重排範圍佔滿；最新那篇（3.8）只能靠近期名單進重排
        for i in range(2, 8):
            self.db.ptt(f"M.2.A.{i:03d}", f"[鳴潮] 2.{i} 前瞻兌換碼", "前瞻兌換碼前瞻兌換碼前瞻兌換碼",
                        published=f"2025-0{i}-10 20:00:00.000000")

    def ids_with_three_reranked(self, table, question, **options):
        index = self.make_index(reranker=ScoreTable(table), today=lambda: date(2026, 11, 9), candidate_pool=3,
                                **options)
        index.rerank_candidates = 3
        return self.ids(index.search("前瞻 兌換碼", question=question))

    def test_latest_post_outside_the_candidates_still_comes_first(self):
        self.add_denser_old_posts()
        table = {"TRAINOFSOULS": 0.9992, "前瞻兌換碼": 0.9994}

        self.assertNotEqual(self.ids_with_three_reranked(table, "這次前瞻兌換碼是什麼", recent_days=0)[0],
                            "ptt:M.1.A.002")
        self.assertEqual(self.ids_with_three_reranked(table, "這次前瞻兌換碼是什麼")[0], "ptt:M.1.A.002")

    def test_recent_post_does_not_push_a_candidate_out_of_the_rerank_range(self):
        # 排在重排範圍最後一格的舊文才是答案：近期那篇要另外多讀一篇，不能占它的位置讓 reranker 讀不到它
        self.add_denser_old_posts()
        plain = self.ids_with_three_reranked({}, "前瞻兌換碼是什麼", recent_days=0)
        last = plain[2]
        version = "2.8" if last == "ptt:M.1.A.001" else f"2.{int(last[-3:])}"

        self.assertEqual(self.ids_with_three_reranked({f"{version} 前瞻": 0.99}, "前瞻兌換碼是什麼")[0], last)


class GpuBudgetTests(SearchIndexTestBase):
    """問句向量與重排共用一次搜尋的等 GPU 額度（不共用的話，bot 插話時兩步各等 10 秒，白等 20 秒）。"""

    def setUp(self):
        super().setUp()
        self.db.ptt("M.1.A.001", "[鳴潮] 深塔海墟", "深塔海墟深塔海墟，閒聊")
        self.db.ptt("M.1.A.002", "[鳴潮] 整理", "深塔海墟每兩週重置一次")

    def test_gpu_busy_for_vectors_skips_rerank_without_waiting_again(self):
        stub = StubReranker("每兩週")
        index = self.make_index(vector_store=StubVectorStore(error=GpuBusy("GPU 被別的工作佔著")), reranker=stub)
        plain = self.ids(self.make_index().search("深塔海墟"))

        with self.assertLogs("services.search.index", level="INFO"):
            self.assertEqual(self.ids(index.search("深塔海墟")), plain)
        self.assertEqual(stub.calls, [])

    def test_time_spent_on_vectors_comes_out_of_the_rerank_budget(self):
        stub = StubReranker("每兩週")
        index = self.make_index(vector_store=StubVectorStore(delay=0.3), reranker=stub, gpu_wait_seconds=1.0)

        index.search("深塔海墟")

        self.assertEqual(index.vector_store.calls[0]["max_wait_seconds"], 1.0)
        self.assertGreater(stub.waits[0], 0)
        self.assertLess(stub.waits[0], 0.75)   # 額度 1 秒、向量花了 0.3 秒：重排最多等剩下的 0.7 秒

    def test_budget_used_up_by_vectors_skips_rerank(self):
        stub = StubReranker("每兩週")
        index = self.make_index(vector_store=StubVectorStore(delay=0.3), reranker=stub, gpu_wait_seconds=0.2)

        index.search("深塔海墟")

        self.assertEqual(stub.calls, [])

    def test_other_vector_failures_leave_the_budget_for_rerank(self):
        stub = StubReranker("每兩週")
        index = self.make_index(vector_store=StubVectorStore(error=ConnectionError("pgvector 連不上")),
                                reranker=stub, gpu_wait_seconds=1.0)

        with self.assertLogs("services.search.index", level="WARNING"):
            ids = self.ids(index.search("深塔海墟"))

        self.assertEqual(ids[0], "ptt:M.1.A.002")
        self.assertGreater(stub.waits[0], 0.9)


class BestPassageTests(unittest.TestCase):
    def test_short_document_is_sent_whole_and_long_one_sends_the_overlapping_chunk(self):
        self.assertEqual(best_passage("深塔", "標題\n深塔每兩週重置", 500), "標題\n深塔每兩週重置")
        text = "標題\n" + "\n".join(["無關的段落內容。" * 40, "卜靈是夢州方士、黑海岸客卿", "另一段無關內容。" * 40])
        self.assertIn("卜靈是夢州方士", best_passage("卜靈是什麼身分", text, 200))


class HttpRerankerTests(unittest.TestCase):
    def test_goes_through_the_gpu_gate_with_a_wait_limit(self):
        waits, client = [], mock.Mock()
        client.rerank.return_value = [0.9, 0.1]

        class Gate:
            def __init__(self, max_wait_seconds=None):
                waits.append(max_wait_seconds)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        reranker = HttpReranker(client=client, gate=Gate, max_wait_seconds=7, model="reranker-x")

        self.assertEqual(reranker.rerank("問題", ["甲", "乙"]), [0.9, 0.1])
        reranker.rerank("問題", ["甲", "乙"], max_wait_seconds=3)   # 這次搜尋剩下的額度
        self.assertEqual(waits, [7, 3])
        self.assertEqual(client.rerank.call_count, 2)
        client.rerank.assert_called_with(model="reranker-x", query="問題", documents=["甲", "乙"])

    def test_without_a_model_it_refuses_instead_of_calling_the_backend(self):
        client = mock.Mock()
        reranker = HttpReranker(client=client, gate=mock.MagicMock())
        runtime = mock.Mock(rerank_model=None, backend="lemonade", backends={})
        with mock.patch.object(HttpReranker, "_settings", return_value=(mock.Mock(), runtime)):
            with self.assertRaises(RuntimeError):
                reranker.rerank("問題", ["甲"])
        client.rerank.assert_not_called()


class RerankModelReadInsideTheGateTests(unittest.TestCase):
    def test_the_model_name_is_read_after_getting_the_gate(self):
        """等閘門的期間主控台換了重排模型：拿到閘門才讀名字，送的是新的那顆。"""
        events, client = [], mock.Mock(admin=None)
        client.rerank.return_value = [0.5]

        class Gate:
            def __init__(self, max_wait_seconds=None):
                pass

            def __enter__(self):
                events.append("gate")
                return self

            def __exit__(self, *exc):
                return False

        def settings():
            events.append("read")
            return mock.Mock(), mock.Mock(rerank_model="rr-new", backend="lemonade", backends={})

        reranker = HttpReranker(client=client, gate=Gate)
        with mock.patch.object(HttpReranker, "_settings", side_effect=settings):
            reranker.rerank("問題", ["甲"])
        self.assertEqual(["gate", "read"], events)
        client.rerank.assert_called_once_with(model="rr-new", query="問題", documents=["甲"])


class HttpClientRerankTests(unittest.TestCase):
    def test_scores_are_put_back_in_document_order(self):
        client = LlmHttpClient(base_url="http://example.invalid", timeout=1)
        # 後端依分數排好回傳；漏掉的文件給負無限大
        response = {"results": [{"index": 2, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.3}]}
        with mock.patch.object(client, "_post_json", return_value=response) as post:
            scores = client.rerank(model="m", query="q", documents=["a", "b", "c"])

        self.assertEqual(scores[0], 0.3)
        self.assertEqual(scores[2], 0.9)
        self.assertEqual(scores[1], float("-inf"))
        self.assertEqual(post.call_args[0][0], "/rerank")
        self.assertEqual(post.call_args[0][1]["top_n"], 3)   # 要每篇文件的分數，不是只要前幾名
        client.close()


if __name__ == "__main__":
    unittest.main()
