"""Agent 評估的算分（`services/search/eval/agent_eval.py`）：正式模型跑完 /askai 工具輪之後，從每題的經過算分數；
跑題目那支腳本（`test/integration/it_askai_agent_eval.py`）印的摘要也在這裡看。

守的底線：
  - 工具呼叫從模型實際收到的對話整理：第幾輪、名稱、模型自己寫的參數、對上的那一份結果；參數壞掉也留著
  - 名次看模型實際看到的結果；「第一次 search」與「任一次 search 裡最好的」分開算
  - 該查卻沒查的題目算沒找到（分母是全部題目）；只查網路不算查了遊戲情報
  - Hit／MRR 的算法和搜尋評估（`evaluate.py`）是同一份
  - 回答的連結：附到正確答案那一篇才算；工具結果的網址欄位與內文都沒出現過的連結要列出來（內文裡有的不算
    模型自己生的）；`<…>`、Markdown 括號只取網址本身
  - 用 fetch 讀到正確答案的全文要記到
  - 工具回錯誤的呼叫每題都記下來，照呼叫順序、同一個工具失敗兩次記兩次；算不算錯誤只看結果是不是物件而且有
    `error` 這個 key（值是空的、旁邊有別的欄位都算；讀不懂的結果、內文提到 error 的結果不算）
  - 工具回錯誤不改計分：回錯誤的那次 search 算有查、沒找到，查詢字照記；同一題別次 search 查到的照算
  - 報告與印出來的摘要要講出幾題、哪幾題有工具呼叫失敗；有任何一次 search 回錯誤的題另外列（別的工具先失敗的
    也算），題號照傳進來的順序；印出來那一行，兩邊的題數與題號不能印到對方那邊
  - 不該查的閒聊叫了工具要被數到
  - 報告裡的 `queries` 可以直接當搜尋評估的關鍵字檔（沒查的題目是空字串）；報告不含回答全文
  - 沒有經過紀錄的題目不算進題數與分數，但報告與印出來的摘要要講應測幾題、缺哪幾題（照考卷順序）、完不完整；
    一題紀錄都沒有也要講；完不完整看考卷上每一題有沒有紀錄，不是比筆數；印出來先講應測、再講有結果
  - 試跑只測考卷前幾題（`--limit`）要記在報告的設定裡，沒給是空的；從命令列一路到寫出來的報告檔都要對

執行：
    cd src && python -m unittest test.test_search_agent_eval -v
"""

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.client.tool_calls import assistant_message, tool_message  # noqa: E402
from services.search.eval.agent_eval import (  # noqa: E402
    build_report,
    score_question,
    summarize_agent,
    summarize_controls,
    tool_calls_from_messages,
    urls_in,
)
from services.search.eval.evaluate import load_keyword_queries  # noqa: E402
from test.integration import it_askai_agent_eval as eval_script  # noqa: E402

QUESTION = {"qid": "q01", "question": "深塔多久重置？", "category": "情報", "origin": "ptt", "type": "字面",
            "relevant": ["ptt:9", "article:7"], "partial": ["bahamut:5"]}


def hit(doc_id):
    return {"id": doc_id, "title": doc_id, "url": f"https://example.com/{doc_id.replace(':', '/')}"}


def search(*doc_ids, query="深塔 重置", round_no=1):
    return {"round": round_no, "name": "search", "arguments": {"query": query},
            "output": {"results": [hit(d) for d in doc_ids]}}


def failed_call(name, round_no=1):
    return {"round": round_no, "name": name, "arguments": {"query": "深塔"}, "output": {"error": "這次查不到"}}


def record(*calls, reply="", **extra):
    return {"qid": "q01", "question": QUESTION["question"], "reply": reply, "error_kind": None, "elapsed_s": 12.5,
            "tool_calls": list(calls), **extra}


def call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


def printed(report):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        eval_script._print_summary(report)
    return out.getvalue()


class ToolCallsFromMessagesTests(unittest.TestCase):
    def test_rounds_names_arguments_and_matching_outputs(self):
        first, second, third = (call("c1", "search", '{"query": "深塔 重置"}'),
                                call("c2", "web_search", '{"query": "tower", "kind": "general"}'),
                                call("c3", "fetch", {"id": "ptt:9"}))
        messages = [
            {"role": "system", "content": "你是 bot"}, {"role": "user", "content": "深塔多久重置？"},
            assistant_message("", [first, second]),
            # 回覆的順序和呼叫的順序相反：要靠 tool_call_id 對上，不能靠位置
            tool_message(second, json.dumps({"results": [{"url": "https://web.example/a"}]})),
            tool_message(first, json.dumps({"results": [hit("ptt:9")]})),
            assistant_message("我再看全文", [third]),
            tool_message(third, json.dumps({"id": "ptt:9", "url": "https://example.com/ptt/9", "text": "全文"})),
        ]

        calls = tool_calls_from_messages(messages)

        self.assertEqual([(c["round"], c["name"]) for c in calls], [(1, "search"), (1, "web_search"), (2, "fetch")])
        self.assertEqual(calls[0]["arguments"], {"query": "深塔 重置"})
        self.assertEqual(calls[0]["output"]["results"][0]["id"], "ptt:9")
        self.assertEqual(calls[1]["output"]["results"][0]["url"], "https://web.example/a")
        self.assertEqual(calls[2]["arguments"], {"id": "ptt:9"})

    def test_broken_arguments_and_missing_output_are_kept_not_dropped(self):
        broken = call("c1", "search", '{"query": ')
        calls = tool_calls_from_messages([assistant_message("", [broken])])

        self.assertEqual(len(calls), 1)
        self.assertIn("_raw", calls[0]["arguments"])
        self.assertEqual(calls[0]["output"], {})

    def test_no_tool_calls_means_an_empty_list(self):
        self.assertEqual(tool_calls_from_messages([{"role": "user", "content": "晚安"}]), [])


class ScoreQuestionTests(unittest.TestCase):
    def test_first_and_best_rank_are_separate(self):
        r = score_question(QUESTION, record(search("fb:1", "fb:2", "ptt:9"),
                                            search("article:7", "fb:3", query="深淵 重置 時間", round_no=2)))

        self.assertTrue(r.searched)
        self.assertEqual(r.queries, ["深塔 重置", "深淵 重置 時間"])
        self.assertEqual((r.first_rank, r.first_returned), (3, ["fb:1", "fb:2", "ptt:9"]))
        self.assertEqual((r.best_rank, r.best_returned), (1, ["article:7", "fb:3"]))
        self.assertEqual(r.tool_rounds, 2)

    def test_partial_answers_do_not_count(self):
        r = score_question(QUESTION, record(search("bahamut:5", "fb:1")))

        self.assertIsNone(r.first_rank)
        self.assertIsNone(r.best_rank)
        self.assertEqual(r.best_returned, ["bahamut:5", "fb:1"])

    def test_web_only_is_not_an_intel_search(self):
        web = {"round": 1, "name": "web_search", "arguments": {"query": "深塔"},
               "output": {"results": [{"url": "https://web.example/a"}]}}
        r = score_question(QUESTION, record(web))

        self.assertFalse(r.searched)
        self.assertEqual(r.tools_used, ["web_search"])
        self.assertIsNone(r.first_rank)
        self.assertEqual(r.queries, [])

    def test_failed_search_counts_as_searched_but_not_found(self):
        failed = {"round": 1, "name": "search", "arguments": {"query": "深塔"}, "output": {"error": "這次查不到"}}
        r = score_question(QUESTION, record(failed))

        self.assertTrue(r.searched)
        self.assertEqual(r.first_returned, [])
        self.assertIsNone(r.first_rank)

    def test_failed_calls_are_listed_in_call_order(self):
        web = {"round": 1, "name": "web_search", "arguments": {"query": "深塔"},
               "output": {"results": [{"url": "https://web.example/a"}]}}
        r = score_question(QUESTION, record(failed_call("search"), web, failed_call("fetch", 2), failed_call("search", 2)))

        self.assertEqual(r.failed_tools, ["search", "fetch", "search"])
        # 不影響計分：有查、沒找到
        self.assertTrue(r.searched)
        self.assertIsNone(r.first_rank)

    def test_a_failed_search_does_not_change_how_a_later_search_scores(self):
        # 先失敗、後來查到：第一次算沒找到、任一次算找到，失敗那次的查詢字照記
        r = score_question(QUESTION, record(failed_call("search"),
                                            search("ptt:9", query="深塔 重置 時間", round_no=2)))

        self.assertEqual(r.failed_tools, ["search"])
        self.assertEqual((r.first_rank, r.first_returned), (None, []))
        self.assertEqual((r.best_rank, r.best_returned), (1, ["ptt:9"]))
        self.assertEqual(r.queries, ["深塔", "深塔 重置 時間"])

    def test_a_search_that_fails_after_a_hit_keeps_the_hit(self):
        r = score_question(QUESTION, record(search("ptt:9"), failed_call("search", 2)))

        self.assertEqual(r.failed_tools, ["search"])
        self.assertEqual((r.first_rank, r.best_rank), (1, 1))

    def test_only_an_error_reply_counts_as_a_failed_call(self):
        # 內文裡有 error 這個字的結果、沒對上結果的呼叫、不是物件的結果、讀不懂的結果、空的結果都不算失敗
        mentions = search("fb:1")
        mentions["output"]["results"][0]["snippet"] = '回了 {"error": "404"} 怎麼辦'
        no_output = {"round": 1, "name": "search", "arguments": {"query": "深塔"}, "output": {}}
        not_a_dict = {"round": 1, "name": "web_search", "arguments": {"query": "深塔"}, "output": "error"}
        unreadable = {"round": 1, "name": "search", "arguments": {"query": "深塔"}, "output": {"_raw": "不是 JSON"}}
        r = score_question(QUESTION, record(mentions, no_output, not_a_dict, unreadable, search()))

        self.assertEqual(r.failed_tools, [])

    def test_an_error_reply_is_told_by_the_key_alone(self):
        # 兩個客戶端自己也只看有沒有 error 這個 key：值是空的、旁邊還有別的欄位都算失敗
        empty = {"round": 1, "name": "search", "arguments": {"query": "深塔"}, "output": {"error": ""}}
        with_more = {"round": 1, "name": "web_search", "arguments": {"query": "深塔"},
                     "output": {"error": "這次查不到", "results": []}}
        r = score_question(QUESTION, record(empty, with_more))

        self.assertEqual(r.failed_tools, ["search", "web_search"])

    def test_citing_the_relevant_document(self):
        reply = "深塔每兩週重置。\n來源：<https://example.com/ptt/9>"
        r = score_question(QUESTION, record(search("fb:1", "ptt:9"), reply=reply))

        self.assertEqual(r.reply_urls, ["https://example.com/ptt/9"])
        self.assertTrue(r.cited_relevant)
        self.assertEqual(r.unseen_urls, [])

    def test_citing_only_other_results_is_not_citing_the_answer(self):
        r = score_question(QUESTION, record(search("fb:1", "ptt:9"), reply="見 https://example.com/fb/1"))

        self.assertFalse(r.cited_relevant)
        self.assertEqual(r.unseen_urls, [])

    def test_links_that_were_never_in_a_tool_result_are_listed(self):
        reply = "見 https://example.com/fb/1 和 https://made-up.example/post/123"
        r = score_question(QUESTION, record(search("fb:1"), reply=reply))

        self.assertEqual(r.unseen_urls, ["https://made-up.example/post/123"])

    def test_links_copied_from_the_text_of_a_result_are_not_made_up(self):
        found = search("fb:1")
        found["output"]["results"][0]["snippet"] = "直播連結 https://youtu.be/abc123 當天放送"
        r = score_question(QUESTION, record(found, reply="直播在 <https://youtu.be/abc123>"))

        self.assertEqual(r.reply_urls, ["https://youtu.be/abc123"])
        self.assertEqual(r.unseen_urls, [])
        self.assertFalse(r.cited_relevant)

    def test_fetching_the_relevant_document(self):
        fetch = {"round": 2, "name": "fetch", "arguments": {"id": "article:7"},
                 "output": {"id": "article:7", "url": "https://example.com/article/7", "text": "全文"}}
        other = {"round": 2, "name": "fetch", "arguments": {"id": "fb:1"},
                 "output": {"id": "fb:1", "url": "https://example.com/fb/1", "text": "全文"}}

        self.assertTrue(score_question(QUESTION, record(search("fb:1"), fetch)).fetched_relevant)
        self.assertFalse(score_question(QUESTION, record(search("fb:1"), other)).fetched_relevant)
        # fetch 讀到的全文也算「模型看過的網址」，附了它就是附到正確答案
        cited = score_question(QUESTION, record(search("fb:1"), fetch, reply="見 https://example.com/article/7"))
        self.assertTrue(cited.cited_relevant)


class UrlTests(unittest.TestCase):
    def test_only_the_url_itself_is_taken(self):
        text = ("官方公告 <https://a.example/x?id=1&p=2>，另見 [巴哈](https://b.example/C.php?bsn=1&snA=2)。"
                "還有 https://c.example/post。再貼一次 https://a.example/x?id=1&p=2")

        self.assertEqual(urls_in(text), ["https://a.example/x?id=1&p=2", "https://b.example/C.php?bsn=1&snA=2",
                                         "https://c.example/post"])

    def test_no_urls(self):
        self.assertEqual(urls_in(""), [])
        self.assertEqual(urls_in("查不到相關資料"), [])


class SummaryTests(unittest.TestCase):
    def setUp(self):
        self.questions = [dict(QUESTION, qid=f"q{i:02d}") for i in range(1, 5)]
        self.records = [
            # q01：第一次就排第 1，附了正確答案
            dict(record(search("ptt:9"), reply="見 https://example.com/ptt/9"), qid="q01"),
            # q02：第一次沒找到，第二次排第 2
            dict(record(search("fb:1"), search("fb:2", "article:7", query="換個說法", round_no=2)), qid="q02"),
            # q03：只查網路
            dict(record({"round": 1, "name": "web_search", "arguments": {"query": "x"},
                         "output": {"results": [{"url": "https://web.example/a"}]}},
                        reply="見 https://nowhere.example/z"), qid="q03"),
            # q04：完全沒查
            dict(record(reply="我記得是兩週"), qid="q04"),
        ]

    def test_unsearched_questions_count_as_misses(self):
        s = summarize_agent([score_question(q, r) for q, r in zip(self.questions, self.records)])

        self.assertEqual((s["n"], s["searched"], s["web_only"], s["no_tool"]), (4, 2, 1, 1))
        # 和搜尋評估同一份算法：第一次 search 名次是 1、沒找到、沒查、沒查
        self.assertAlmostEqual(s["first_search"]["hit@5"], 1 / 4)
        self.assertAlmostEqual(s["first_search"]["mrr@10"], 1 / 4)
        # 任一次 search：名次 1、2
        self.assertAlmostEqual(s["any_search"]["hit@5"], 2 / 4)
        self.assertAlmostEqual(s["any_search"]["mrr@10"], (1 + 1 / 2) / 4)
        # 只算有查的兩題
        self.assertEqual(s["first_search_when_searched"]["n"], 2)
        self.assertAlmostEqual(s["first_search_when_searched"]["hit@5"], 1 / 2)

    def test_citation_counts(self):
        s = summarize_agent([score_question(q, r) for q, r in zip(self.questions, self.records)])

        self.assertEqual(s["cited_any"], 2)                     # q01、q03 有附連結
        self.assertEqual(s["cited_relevant"], 1)                # 只有 q01 附到正確答案
        self.assertEqual(s["replies_with_unseen_urls"], 1)      # q03 的連結不在任何工具結果裡
        self.assertEqual(s["tool_rounds"], {"0": 1, "1": 2, "2": 1})

    def test_errors_are_counted(self):
        failed = dict(record(), qid="q01", error_kind="timeout")
        s = summarize_agent([score_question(self.questions[0], failed)])

        self.assertEqual(s["errors"], 1)

    def test_questions_with_failed_tool_calls_are_reported(self):
        records = [
            # q01：查到了，沒有失敗
            dict(record(search("ptt:9")), qid="q01"),
            # q02：search 失敗兩次
            dict(record(failed_call("search"), failed_call("search", 2)), qid="q02"),
            # q03：只有 web_search 失敗
            dict(record(failed_call("web_search")), qid="q03"),
            # q04：search 排第 2，接著 fetch 失敗
            dict(record(search("fb:1", "ptt:9"), failed_call("fetch", 2)), qid="q04"),
        ]
        results = [score_question(q, r) for q, r in zip(self.questions, records)]
        s = summarize_agent(results)

        self.assertEqual((s["questions_with_failed_tools"], s["failed_tool_qids"]), (3, ["q02", "q03", "q04"]))
        self.assertEqual((s["questions_with_failed_search"], s["failed_search_qids"]), (1, ["q02"]))
        # 不影響計分：搜尋失敗的 q02 算有查、沒找到；工具失敗不算進 errors（那是整題沒答出來）
        self.assertEqual((s["searched"], s["errors"]), (3, 0))
        self.assertAlmostEqual(s["first_search"]["hit@5"], 2 / 4)
        self.assertEqual(s["first_search_when_searched"]["n"], 3)
        # 題號照傳進來的順序，不另外排
        self.assertEqual(summarize_agent(results[::-1])["failed_tool_qids"], ["q04", "q03", "q02"])

    def test_failed_search_questions_keep_the_given_order_whichever_tool_failed_first(self):
        records = [
            # q01：search 失敗
            dict(record(failed_call("search")), qid="q01"),
            # q02：查到了，沒有失敗
            dict(record(search("ptt:9")), qid="q02"),
            # q03：web_search 先失敗，後面 search 才失敗
            dict(record(failed_call("web_search"), failed_call("search", 2)), qid="q03"),
            # q04：完全沒查
            dict(record(), qid="q04"),
        ]
        results = [score_question(q, r) for q, r in zip(self.questions, records)]
        s = summarize_agent([results[2], results[1], results[0], results[3]])      # 傳進去：q03、q02、q01、q04

        self.assertEqual((s["questions_with_failed_search"], s["failed_search_qids"]), (2, ["q03", "q01"]))

    def test_a_question_another_search_found_is_listed_and_still_counts_as_found(self):
        # q01 第一次就排第 1、後面那次 search 才失敗：照樣列進搜尋失敗，名次照算
        records = [dict(record(search("ptt:9"), failed_call("search", 2)), qid="q01"), *self.records[1:]]
        s = summarize_agent([score_question(q, r) for q, r in zip(self.questions, records)])

        self.assertEqual(s["failed_search_qids"], ["q01"])
        # 第一次 search：只有 q01 找到；任一次：q01、q02
        self.assertAlmostEqual(s["first_search"]["hit@5"], 1 / 4)
        self.assertAlmostEqual(s["any_search"]["hit@5"], 2 / 4)

    def test_no_failed_tool_calls_is_reported_as_zero(self):
        s = summarize_agent([score_question(q, r) for q, r in zip(self.questions, self.records)])

        self.assertEqual((s["questions_with_failed_tools"], s["failed_tool_qids"]), (0, []))
        self.assertEqual((s["questions_with_failed_search"], s["failed_search_qids"]), (0, []))

    def test_no_questions_gives_only_the_count(self):
        self.assertEqual(summarize_agent([]), {"n": 0})

    def test_report_keeps_the_failed_calls_of_each_question(self):
        records = [dict(record(failed_call("search"), failed_call("web_search")), qid="q01"), *self.records[1:]]
        report = build_report(self.questions, records, [])

        self.assertEqual([r["failed_tools"] for r in report["results"]], [["search", "web_search"], [], [], []])
        self.assertEqual(report["summary"]["failed_search_qids"], ["q01"])

    def test_controls_that_used_tools_are_reported(self):
        quiet = {"qid": "c01", "question": "晚安", "tool_calls": []}
        noisy = {"qid": "c02", "question": "講個笑話", "tool_calls": [
            {"round": 1, "name": "web_search", "arguments": {"query": "笑話"}, "output": {"results": []}}]}

        c = summarize_controls([quiet, noisy])

        self.assertEqual((c["n"], c["used_tools"]), (2, 1))
        self.assertEqual(c["which"], [{"question": "講個笑話", "tools": ["web_search"]}])

    def test_report_queries_replay_through_the_search_evaluation(self):
        report = build_report(self.questions, self.records, [])

        self.assertEqual(report["queries"], {"q01": "深塔 重置", "q02": "深塔 重置", "q03": "", "q04": ""})
        self.assertEqual(report["by_category"]["情報"]["n"], 4)
        self.assertNotIn("攻略", report["by_category"])
        # 報告要能公開：不含回答全文
        self.assertNotIn("我記得是兩週", json.dumps(report, ensure_ascii=False))

    def test_report_file_is_accepted_as_a_keyword_file(self):
        import tempfile
        from pathlib import Path

        report = build_report(self.questions, self.records, [])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(load_keyword_queries(path)["q02"], "深塔 重置")

    def test_questions_without_a_record_are_left_out(self):
        report = build_report(self.questions, self.records[:1], [])

        self.assertEqual(report["summary"]["n"], 1)
        self.assertEqual([r["qid"] for r in report["results"]], ["q01"])

    def test_report_says_how_many_were_expected_and_which_are_missing(self):
        # 考卷 4 題、紀錄 3 筆（q02 那筆整題出錯），缺 q03
        records = [self.records[0], dict(self.records[1], error_kind="timeout"), self.records[3]]
        s = build_report(self.questions, records, [])["summary"]

        self.assertEqual((s["n"], s["expected"], s["missing"], s["complete"]), (3, 4, ["q03"], False))
        self.assertEqual(s["errors"], 1)

    def test_report_with_every_question_is_complete(self):
        s = build_report(self.questions, self.records, [])["summary"]

        self.assertEqual((s["n"], s["expected"], s["missing"], s["complete"]), (4, 4, [], True))

    def test_missing_questions_follow_the_order_of_the_paper(self):
        paper = [self.questions[i] for i in (2, 0, 3, 1)]       # q03、q01、q04、q02
        s = build_report(paper, [self.records[0]], [])["summary"]

        self.assertEqual((s["n"], s["expected"], s["missing"]), (1, 4, ["q03", "q04", "q02"]))

    def test_a_shortened_paper_expects_only_its_own_questions(self):
        # 考卷只取前 2 題、經過檔有 4 筆：應測 2 題，多的紀錄不算
        s = build_report(self.questions[:2], self.records, [])["summary"]

        self.assertEqual((s["n"], s["expected"], s["missing"], s["complete"]), (2, 2, [], True))

    def test_enough_records_do_not_make_up_for_a_missing_question(self):
        # 考卷只取前 2 題、紀錄有 3 筆，但 q02 沒紀錄：筆數夠也不算完整
        records = [dict(record(search("ptt:9")), qid=qid) for qid in ("q01", "q03", "q04")]
        s = build_report(self.questions[:2], records, [])["summary"]

        self.assertEqual((s["n"], s["expected"], s["missing"], s["complete"]), (1, 2, ["q02"], False))

    def test_report_without_any_record_still_says_what_is_missing(self):
        s = build_report(self.questions, [], [])["summary"]

        self.assertEqual(s, {"n": 0, "expected": 4, "missing": ["q01", "q02", "q03", "q04"], "complete": False})


class PrintedSummaryTests(unittest.TestCase):
    """跑題目那支腳本印的摘要：只比對題數、題號這些關鍵資訊。"""

    def setUp(self):
        self.questions = [dict(QUESTION, qid=f"q{i:02d}") for i in range(1, 5)]

    def failure_line(self, records):
        out = printed(build_report(self.questions, records, []))
        lines = [line for line in out.splitlines() if "工具呼叫失敗" in line]
        self.assertEqual(len(lines), 1, out)
        return lines[0]

    def failure_parts(self, records):
        """那一行從「搜尋失敗」切成兩段：前段講有工具呼叫失敗的題，後段講其中搜尋失敗的題。"""
        line = self.failure_line(records)
        tools, found, searches = line.partition("搜尋失敗")
        self.assertTrue(found, line)
        return tools, searches

    def test_failed_search_is_named_and_said_to_be_scored_as_not_found(self):
        tools, searches = self.failure_parts([
            dict(record(search("ptt:9")), qid="q01"),
            dict(record(failed_call("search")), qid="q02"),
            dict(record(failed_call("web_search")), qid="q03"),
            dict(record(search("ptt:9"), failed_call("fetch", 2)), qid="q04"),
        ])

        self.assertIn("3 題", tools)
        for qid in ("q02", "q03", "q04"):
            self.assertIn(qid, tools)
        self.assertIn("1 題", searches)
        self.assertIn("q02", searches)
        for qid in ("q03", "q04"):
            self.assertNotIn(qid, searches)
        self.assertNotIn("q01", tools + searches)
        self.assertIn("沒找到", searches)

    def test_failures_without_a_failed_search_do_not_claim_a_miss(self):
        tools, searches = self.failure_parts([
            dict(record(search("ptt:9"), failed_call("fetch", 2)), qid="q01"),
            *(dict(record(search("ptt:9")), qid=qid) for qid in ("q02", "q03", "q04")),
        ])

        self.assertIn("1 題", tools)
        self.assertIn("q01", tools)
        self.assertIn("0 題", searches)
        self.assertNotIn("q01", searches)
        self.assertNotIn("沒找到", tools + searches)

    def test_no_failed_tool_calls_is_said_too(self):
        line = self.failure_line([dict(record(search("ptt:9")), qid=q["qid"]) for q in self.questions])

        self.assertIn("0 題", line)
        self.assertNotIn("沒找到", line)

    def coverage_line(self, out):
        lines = [line for line in out.splitlines() if "應測" in line]
        self.assertEqual(len(lines), 1, out)
        return lines[0]

    def test_missing_questions_are_named_and_the_report_called_incomplete(self):
        records = [dict(record(search("ptt:9")), qid=qid) for qid in ("q01", "q02", "q04")]
        out = printed(build_report(self.questions, records, []))

        # 先應測、再有結果：兩個數字不能對調
        self.assertEqual(re.findall(r"\d+", self.coverage_line(out)), ["4", "3"])
        incomplete = [line for line in out.splitlines() if "不完整" in line]
        self.assertEqual(len(incomplete), 1, out)
        self.assertIn("q03", incomplete[0])
        for qid in ("q01", "q02", "q04"):
            self.assertNotIn(qid, incomplete[0])

    def test_a_complete_report_is_not_called_incomplete(self):
        records = [dict(record(search("ptt:9")), qid=q["qid"]) for q in self.questions]
        out = printed(build_report(self.questions, records, []))

        self.assertEqual(self.coverage_line(out).count("4 題"), 2)
        self.assertNotIn("不完整", out)

    def test_nothing_scored_still_names_the_missing_questions(self):
        out = printed(build_report(self.questions, [], []))

        self.assertEqual(re.findall(r"\d+", self.coverage_line(out)), ["4", "0"])
        incomplete = [line for line in out.splitlines() if "不完整" in line]
        self.assertEqual(len(incomplete), 1, out)
        for qid in ("q01", "q02", "q03", "q04"):
            self.assertIn(qid, incomplete[0])


class ReportSettingsTests(unittest.TestCase):
    def test_limit_is_recorded_and_empty_when_not_given(self):
        self.assertEqual(eval_script._settings(limit=2, extra_rules="")["limit"], 2)
        self.assertIsNone(eval_script._settings(limit=None, extra_rules="")["limit"])
        # 沒給也要有這一欄：報告裡是 null，不是少一欄
        self.assertIn('"limit": null', json.dumps(eval_script._settings(limit=None, extra_rules="")))

    def test_extra_rules_are_still_recorded(self):
        self.assertEqual(eval_script._settings(limit=None, extra_rules="多接一段")["extra_rules"], "多接一段")


class ReportFileTests(unittest.TestCase):
    """從命令列到寫出來的報告檔：只重算分數、不跑模型，報告寫進暫存資料夾。"""

    def write_report(self, *extra_args):
        # 考卷 4 題，經過檔只有 q01、q03 兩筆
        questions = [dict(QUESTION, qid=f"q{i:02d}", reviewed=True) for i in range(1, 5)]
        records = [dict(record(search("ptt:9")), qid=qid, kind="考卷") for qid in ("q01", "q03")]
        with tempfile.TemporaryDirectory() as tmp:
            paper = Path(tmp) / "questions.json"
            paper.write_text(json.dumps({"questions": questions}, ensure_ascii=False), encoding="utf-8")
            trail = Path(tmp) / "試跑-經過.jsonl"
            trail.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
            with mock.patch.object(eval_script, "REPORT_DIR", Path(tmp) / "reports"), \
                    contextlib.redirect_stdout(io.StringIO()):
                path = eval_script.main(["--score-only", str(trail), "--questions", str(paper), *extra_args])
            return json.loads(path.read_text(encoding="utf-8"))

    def test_limit_from_the_command_line_reaches_the_report_file(self):
        report = self.write_report("--limit", "3")
        s = report["summary"]

        self.assertEqual(report["settings"]["limit"], 3)
        # 考卷取前 3 題：q02 沒紀錄
        self.assertEqual((s["n"], s["expected"], s["missing"], s["complete"]), (2, 3, ["q02"], False))

    def test_without_limit_the_report_file_expects_the_whole_paper(self):
        report = self.write_report()
        s = report["summary"]

        self.assertIsNone(report["settings"]["limit"])
        self.assertEqual((s["n"], s["expected"], s["missing"], s["complete"]), (2, 4, ["q02", "q04"], False))


if __name__ == "__main__":
    unittest.main()
