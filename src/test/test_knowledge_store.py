"""夜間資料庫的存取（`llm/storage/knowledge_store.py`）：程式這一層的檢查。

守的底線：
  - 只有群主手寫的能直接寫成可信；夜間的詞義先寫待確認與佐證，再照升級那條改，升級時間才記得上
  - 本地補寫的草稿不能直接可信、也不能升；重查時還是草稿才改寫，已經不是草稿就什麼都不寫
  - 不認得的來源、狀態、種類、模式，在碰資料庫之前就擋下
  - 重查時先確認詞義仍可信且非手寫，驗證時間與佐證一起寫。資料庫的例外換成 KnowledgeStoreError
  - 沒注入假資料庫的直接丟錯，測試碰不到正式的表

這裡用假游標記錄參數與交易範圍。實際的 Postgres 語句測試另見 `integration/it_knowledge_sql.py`。
"""
import contextlib
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import psycopg2  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.storage import knowledge_store as ks  # noqa: E402


class FakeDb:
    """替身：記下送出的 SQL 與參數；fetchone 一律回 7（新列的 id、計數都是它）、預設改到 1 列，fail 時一連就丟錯。"""

    def __init__(self):
        self.statements = []
        self.params = []
        self.commits = []
        self.fail = False
        self.fail_on = None

    @contextlib.contextmanager
    def pgvector_cursor(self, *, commit=False):
        if self.fail:
            raise psycopg2.OperationalError("could not connect\nmore")
        start = len(self.statements)
        yield self
        if commit:
            self.commits.append(self.statements[start:])

    def execute(self, sql, params=()):
        self.statements.append(sql)
        self.params.append(params)
        if sql == self.fail_on:
            raise psycopg2.OperationalError("write failed")

    def fetchone(self):
        return (7,)

    def fetchall(self):
        return []

    rowcount = 1


class KnowledgeStoreTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb()
        self.store = ks.KnowledgeStore(db=self.db)

    def test_unknown_sources_and_statuses_are_refused_before_writing(self):
        with self.assertRaises(ValueError):
            self.store.upsert_term("詞", source="someone")
        with self.assertRaises(ValueError):
            self.store.add_sense(ks.Sense(term_id=1, category="meme", status="maybe"))
        with self.assertRaises(ValueError):
            self.store.add_sense(ks.Sense(term_id=1, category="meme", source="local", status="trusted"))
        with self.assertRaises(ValueError):
            self.store.set_sense_status(1, "trusted", actor="someone")
        with self.assertRaises(ValueError):
            self.store.finish_run(1, bogus=1)
        with self.assertRaises(ValueError):
            self.store.finish_run(1, status="half")
        with self.assertRaises(ValueError):
            self.store.progress_run(1, finished_at="now")
        with self.assertRaises(ValueError):
            self.store.upsert_term("詞", kind="secret")
        with self.assertRaises(ValueError):
            self.store.add_sense(ks.Sense(term_id=1, category="meme", status="trusted"))
        with self.assertRaises(ValueError):
            self.store.set_sense_status(1, "trusted", actor="local")
        with self.assertRaises(ValueError):
            self.store.write_sense(ks.Sense(term_id=1, category="meme", source="local"), [], promote=True)
        with self.assertRaises(ValueError):
            self.store.write_sense(ks.Sense(term_id=1, category="meme", status="trusted"), [], promote=False)
        for kind, mode in (("noon", "on"), ("evening", "off"), ("evening", "maybe")):
            with self.assertRaises(ValueError):
                self.store.start_run(kind, mode=mode)
        with self.assertRaises(ValueError):
            self.store.candidate_keys(since=ks.date(2026, 11, 1), mode="off", limit=5, now=ks.datetime(2026, 11, 20),
                                      not_worth_days=90, not_found_days=30)
        with self.assertRaises(ValueError):
            self.store.mark_checked(["詞"], 3, up_to_id=9, outcome="maybe")
        with self.assertRaises(ValueError):
            self.store.supersede_sense(1, ks.Sense(term_id=1, category="meme", source="local"), [],
                                       ends_on=ks.date(2026, 11, 25))
        self.assertEqual([], self.db.statements, "擋下的都沒有碰資料庫")

    def test_only_the_owner_writes_trusted_directly_and_the_night_promotes_through_the_status_update(self):
        self.assertEqual(7, self.store.add_sense(ks.Sense(term_id=1, category="meme", status="trusted", source="manual")))
        self.db.statements.clear()
        self.db.params = []
        self.store.write_sense(ks.Sense(term_id=1, category="meme"), [ks.Evidence(sense_id=0, quote="引文", url="https://a.example")],
                               promote=True)
        self.assertEqual([ks._SQL_ADD_SENSE, ks._SQL_ADD_EVIDENCE, ks._SQL_SENSE_STATUS], self.db.statements,
                         "先寫待確認、寫佐證，再照升級那條改（升級時間才記得上）")
        self.assertEqual(("trusted", "trusted", "trusted", 7, "nightly"), self.db.params[-1])
        self.assertEqual(7, self.db.params[1][0], "佐證接在剛寫的詞義上")

    def test_standalone_evidence_keeps_its_sense_and_status_changes_keep_the_actor(self):
        self.assertEqual(7, self.store.add_evidence(ks.Evidence(sense_id=13, quote="引文")))
        self.assertEqual((ks._SQL_ADD_EVIDENCE, 13), (self.db.statements[-1], self.db.params[-1][0]))
        self.assertTrue(self.store.set_sense_status(13, "reverted", actor="manual"))
        self.assertEqual(("reverted", "reverted", "reverted", 13, "manual"), self.db.params[-1])
        self.db.rowcount = 0
        self.assertFalse(self.store.set_sense_status(13, "retired"))
        self.assertEqual(("retired", "retired", "retired", 13, "nightly"), self.db.params[-1])

    def test_run_progress_and_finish(self):
        self.store.progress_run(3, checked=4, detail={"terms": ["何意味"]})
        self.store.finish_run(3, usd=0.2)
        progress, finish = self.db.statements[-2:]
        self.assertNotIn("finished_at", progress, "做完一批只記進度")
        self.assertIn("detail = %s::jsonb", progress)
        self.assertIn('"何意味"', self.db.params[-2][1], "detail 存成 JSON，中文不跳脫")
        self.assertIn("finished_at = now()", finish)
        self.assertEqual(("done", 0.2, 3), self.db.params[-1], "沒給狀態就是做完")

    def test_tables_are_created_once_and_ids_come_back(self):
        self.assertEqual(7, self.store.upsert_term("詞"))
        self.assertEqual(7, self.store.add_sense(ks.Sense(term_id=7, category="meme", source="local")),
                         "本地草稿可以寫，只是待確認")
        self.assertEqual(1, self.db.statements.count(ks._DDL))

    def test_sightings_are_normalised_and_unknown_origins_refused(self):
        with self.assertRaises(ValueError):
            self.store.add_sightings([ks.Sighting(term="X", origin="guess", seen_on=ks.date(2026, 11, 27))])
        self.assertEqual([], self.db.statements, "擋下的都沒有碰資料庫")
        rows = [ks.Sighting(term=" MyGO ", origin="asked", seen_on=ks.date(2026, 11, 27), guild_id=1, channel_id=2,
                            message_id=3, author_id=4, quote="q" * 500, query="查" * 500,
                            results=({"title": "標題", "url": "https://a.example", "snippet": "摘要"},)),
                ks.Sighting(term="   ", origin="asked", seen_on=ks.date(2026, 11, 27))]
        self.assertEqual(1, self.store.add_sightings(rows), "空的詞略過")
        insert = [p for sql, p in zip(self.db.statements, self.db.params) if "INSERT INTO knowledge.sightings" in sql]
        (params,) = insert
        self.assertEqual(("MyGO", "mygo", "asked"), params[:3])   # term_key 存小寫：同一個詞不同大小寫歸在一起
        self.assertEqual((ks.SIGHTING_TEXT_CHARS, ks.SIGHTING_TEXT_CHARS), (len(params[3]), len(params[5])))
        self.assertIn('"url": "https://a.example"', params[4])
        self.assertIn("標題", params[4], "JSON 不轉成 \\u 跳脫，人讀得懂")
        self.assertEqual(0, self.store.add_sightings([]))

    def test_a_draft_is_rewritten_and_promoted_only_while_it_is_still_a_draft(self):
        sense = ks.Sense(term_id=1, category="tech", meaning="線上重寫的")
        evidence = [ks.Evidence(sense_id=0, quote="引文", url="https://a.example", verified=True)]
        self.assertTrue(self.store.confirm_draft(9, sense, evidence, promote=True))
        self.assertEqual([ks._SQL_CONFIRM_DRAFT, ks._SQL_ADD_EVIDENCE, ks._SQL_SENSE_STATUS], self.db.commits[-1])
        self.assertEqual(9, self.db.params[-2][0], "沿用草稿的詞義編號")
        self.assertEqual(("trusted", "trusted", "trusted", 9, "nightly"), self.db.params[-1])
        self.db.statements.clear()
        self.db.rowcount = 0   # 改寫沒改到任何一列：這筆已經不是草稿
        self.assertFalse(self.store.confirm_draft(9, sense, evidence, promote=True))
        self.assertEqual([ks._SQL_CONFIRM_DRAFT], self.db.statements, "已經不是草稿：佐證與升級都不寫")

    def test_retire_only_a_still_pending_local_draft(self):
        self.assertTrue(self.store.retire_draft(9))
        self.assertEqual([ks._SQL_RETIRE_DRAFT], self.db.commits[-1])
        self.assertEqual((9,), self.db.params[-1])
        update, _, guard = self.db.statements[-1].partition(" WHERE ")
        self.assertIn("status = 'retired'", update)
        self.assertEqual("id = %s AND status = 'pending' AND source = 'local'", guard)
        self.db.rowcount = 0
        self.assertFalse(self.store.retire_draft(9), "群主處理過的草稿不再退役")

    def test_candidates_runs_and_counts(self):
        when = ks.datetime(2026, 11, 20, 1, 0)
        # 查過沒寫的：判定不用寫、查不到各自隔幾天才再當候選
        self.store.candidate_keys(since=ks.date(2026, 11, 1), mode="on", limit=5, now=when, not_worth_days=90,
                                  not_found_days=30)
        self.assertEqual((when, 90, 30), tuple(self.db.params[-1][k] for k in ("now", "not_worth_days", "not_found_days")))
        self.store.mark_checked(["詞"], 3, up_to_id=9, outcome="not_worth")
        self.assertEqual((3, "not_worth", ["詞"], 9), self.db.params[-1], "結果跟查過的那一輪記在同一列")
        self.assertEqual(7, self.store.start_run("local", mode="dry_run"), "本地補寫也記一輪")
        self.store.runs_since(when, kinds=("evening",), detail=True)
        self.assertIn(", detail FROM knowledge.runs", self.db.statements[-1])
        self.store.runs_since(when)
        self.assertNotIn("detail", self.db.statements[-1])
        # count_runs：開寫入前要數照跑不寫做完幾晚
        self.assertEqual(7, self.store.count_runs("evening", mode="dry_run"))
        self.assertEqual(("evening", "dry_run", "done", 0), self.db.params[-1])
        self.store.count_runs("evening", mode="dry_run", min_checked=1)
        self.assertIn("checked >= %s", self.db.statements[-1])
        self.assertEqual(("evening", "dry_run", "done", 1), self.db.params[-1], "沒核對過任何一項的不算")
        for kind, mode, status in (("noon", "dry_run", "done"), ("evening", "off", "done"), ("evening", "on", "half")):
            with self.assertRaises(ValueError):
                self.store.count_runs(kind, mode=mode, status=status)
        self.assertEqual({}, self.store.samples_for([]))
        self.store.senses_due({"news": 14}, default_days=90, now=when, limit=3, retry_days=7, hot_people=5, hot_days=14,
                              steady=("name",))
        self.assertEqual(('{"news": 14}', 7, 5, 14, when.date(), ["name"]),
                         tuple(self.db.params[-1][k] for k in ("ttl", "retry_days", "hot_people", "hot_days", "today",
                                                               "steady")),
                         "結束日照本機的日期比，不交給資料庫的時區換")

    def test_comparison_uses_exact_sighting_ids_and_the_same_sample_fields(self):
        """同題比對不能混入後來的對話。檢查查詢用的編號、排序及假游標回傳的樣本分組。"""
        self.assertEqual({}, self.store.samples_by_ids([]))
        self.assertEqual([], self.db.statements)
        day = ks.date(2026, 11, 20)
        results = [{"title": "標題"}]
        self.db.fetchall = lambda: [
            ("abc", 8, "ABC", "asked", "查詢", results, 1, 2, 3, 4, 5, day, "原文"),
            ("abc", 5, "abc", "asked", None, None, 1, 2, None, 6, 7, day, None),
            ("梗", 2, "梗", "askai", None, [], 1, 2, None, 8, 9, day, "問句"),
        ]
        found = self.store.samples_by_ids([5, 2, 8])
        sql = self.db.statements[-1]
        self.assertIn("FROM knowledge.sightings WHERE id = ANY(%s)", sql)
        self.assertIn("ORDER BY term_key, id DESC", sql)
        self.assertEqual(([5, 2, 8],), self.db.params[-1])
        self.assertEqual({"abc": [8, 5], "梗": [2]}, {key: [s.id for s in rows] for key, rows in found.items()})
        self.assertEqual(ks.CandidateSample(8, "ABC", "asked", day, 1, 2, 3, 4, 5, "查詢", tuple(results), "原文"),
                         found["abc"][0])
        self.assertEqual(found, self.store.samples_for(["abc", "梗"]))

    def test_comparison_runs_only_reads_completed_local_comparisons_in_order(self):
        """故障補寫和中斷的試跑不算進比對數，查詢只取完成的試跑並附上模型和結果。"""
        detail = {"reason": "compare", "items": [{"term": "詞"}]}
        self.db.fetchall = lambda: [(7, "local", "dry_run", "done", None, None, 1, 1, 0, 0, "", detail, "本地模型")]
        (run,) = self.store.comparison_runs()
        sql = self.db.statements[-1]
        for condition in ("kind = 'local'", "mode = 'dry_run'", "status = 'done'", "detail->>'reason' = 'compare'"):
            self.assertIn(condition, sql)
        self.assertTrue(sql.strip().endswith("ORDER BY id"))
        self.assertIn(", detail, model FROM knowledge.runs", sql)
        self.assertEqual((7, "本地模型", detail), (run["id"], run["model"], run["detail"]))
        self.assertEqual(set(ks._RUN_COLUMNS) | {"model", "detail"}, set(run))

    def test_senses_asked_about_come_back_with_the_questions(self):
        when = ks.datetime(2026, 11, 20, 1, 0)
        self.db.fetchall = lambda: [(5, 2, "某角色", "public", "原意", "", "name", None, ["別名"],
                                     [["asked", "某角色", "某角色是誰"], ["askai", "某角色", None]])]
        (due,) = self.store.senses_asked_about(("name",), now=when, retry_days=7, after_days=3)
        self.assertEqual((5, "name", ("別名",), (("asked", "某角色", "某角色是誰"), ("askai", "某角色", ""))),
                         (due.sense_id, due.category, due.aliases, due.questions))
        params = self.db.params[-1]
        self.assertEqual((["name"], list(ks.ASKED_ORIGINS), 7, 3, when.date()),
                         tuple(params[k] for k in ("categories", "origins", "retry_days", "after_days", "today")))
        self.assertIn(ks._SQL_SENSES_ASKED, self.db.statements)
        # 只排還有效的可信夜間詞義：結束了的（被新意思取代的舊意思）還是可信、驗證時間沒動，少了結束日那條每晚都再排、
        # 每排一次就可能再取代一次
        for condition in ("s.status = 'trusted'", "s.source <> 'manual'",
                          "(s.active_to IS NULL OR s.active_to >= %(today)s)"):
            self.assertIn(condition, ks._SQL_SENSES_ASKED)
        self.assertIn("ORDER BY (si.origin = 'asked') DESC, si.id DESC LIMIT %(rows)s", ks._SQL_SENSES_ASKED,
                      "只留幾筆時一般訊息的問句先留：/askai 查詢型的紀錄不會把它擠掉")

    def test_a_changed_meaning_ends_the_old_sense_and_writes_the_new_one_in_one_go(self):
        sense = ks.Sense(term_id=1, category="meme", meaning="現在的意思", active_from=ks.date(2026, 11, 26))
        evidence = [ks.Evidence(sense_id=0, quote="引文", url="https://a.example", verified=True)]
        self.assertEqual(7, self.store.supersede_sense(4, sense, evidence, ends_on=ks.date(2026, 11, 25)))
        self.assertEqual([ks._SQL_END_SENSE, ks._SQL_ADD_SENSE, ks._SQL_ADD_EVIDENCE, ks._SQL_SENSE_STATUS],
                         self.db.commits[-1], "舊的記結束日、新的照升級那條寫，同一個交易")
        self.assertEqual((ks.date(2026, 11, 25), 4), self.db.params[-4])
        self.assertIn("status = 'trusted'", ks._SQL_END_SENSE, "舊的不退役，只記結束日；已經不是可信的不動")
        self.assertIn("source <> 'manual'", ks._SQL_END_SENSE, "手寫的不動")
        self.db.statements.clear()
        self.db.rowcount = 0   # 舊的那條已經被群主退回、或是手寫的
        self.assertIsNone(self.store.supersede_sense(4, sense, evidence, ends_on=ks.date(2026, 11, 25)))
        self.assertEqual([ks._SQL_END_SENSE], self.db.statements, "舊的沒改到：新的也不寫")
        self.assertFalse(self.store.mark_rechecked(4))
        self.assertIn("source <> 'manual'", ks._SQL_MARK_RECHECKED)

    def test_refresh_only_updates_dates_and_saves_all_evidence_in_one_transaction(self):
        evidence = [ks.Evidence(sense_id=0, quote="網頁", verified=True), ks.Evidence(sense_id=99, quote="訊息", verified=True)]
        self.assertTrue(self.store.refresh_sense(13, evidence))
        self.assertEqual([ks._SQL_REFRESH_SENSE, ks._SQL_ADD_EVIDENCE, ks._SQL_ADD_EVIDENCE], self.db.commits[-1])
        self.assertEqual((13,), self.db.params[-3])
        self.assertEqual([(13, "網頁"), (13, "訊息")], [(p[0], p[3]) for p in self.db.params[-2:]])
        update, _, guard = self.db.statements[-3].partition(" WHERE ")
        self.assertEqual("UPDATE knowledge.senses SET verified_at = now(), updated_at = now()", update,
                         "只更新驗證時間，不改狀態和升級時間")
        self.assertEqual("id = %s AND status = 'trusted' AND source <> 'manual'", guard)

    def test_refresh_does_not_attach_evidence_to_a_reverted_or_manual_sense(self):
        self.db.rowcount = 0
        self.assertFalse(self.store.refresh_sense(13, [ks.Evidence(sense_id=0, quote="引文", verified=True)]))
        self.assertEqual([ks._SQL_REFRESH_SENSE], self.db.commits[-1], "重查途中被退回就停止，不再加佐證")

    def test_failed_evidence_insert_does_not_commit_the_refresh(self):
        self.db.fail_on = ks._SQL_ADD_EVIDENCE
        with self.assertRaises(ks.KnowledgeStoreError):
            self.store.refresh_sense(13, [ks.Evidence(sense_id=0, quote="引文", verified=True)])
        self.assertEqual([ks._SQL_REFRESH_SENSE, ks._SQL_ADD_EVIDENCE], self.db.statements[-2:])
        self.assertFalse(any(ks._SQL_REFRESH_SENSE in batch for batch in self.db.commits))

    def test_evidence_keeps_how_it_was_checked_and_the_snippet(self):
        item = ks.Evidence(sense_id=0, quote="引文", url="https://a.example", verified=True,
                           verify_note="照搜尋摘要核對（2026-11-26）", checked_via="snippet", snippet="當時的摘要")
        self.store.write_sense(ks.Sense(term_id=1, category="meme"), [item], promote=False)
        params = dict(zip(ks._EVIDENCE_COLUMNS, self.db.params[-1]))
        self.assertEqual((7, "snippet", "當時的摘要", "照搜尋摘要核對（2026-11-26）"),
                         (params["sense_id"], params["checked_via"], params["snippet"], params["verify_note"]))
        self.assertIn("checked_via", ks._SQL_ADD_EVIDENCE)

    def test_heat_reads_the_chat_with_a_time_limit(self):
        self.store.refresh_heat(since=ks.date(2026, 11, 12), events_since=ks.date(2026, 9, 1), guild_id=1,
                                readable=[10, 12], timeout_seconds=2.5)
        statements = self.db.statements[-3:]
        self.assertEqual(["SET LOCAL statement_timeout = %s", ks._SQL_SENSE_HEAT, ks._SQL_EVENT_HEAT], statements)
        self.assertEqual((2500,), self.db.params[-3])
        self.assertEqual({"since": ks.date(2026, 11, 12), "guild_id": "1", "readable": ["10", "12"]}, self.db.params[-2],
                         "原始訊息表的 id 是字串")

    def test_database_errors_become_store_errors(self):
        self.db.fail = True
        with self.assertRaises(ks.KnowledgeStoreError) as ctx:
            self.store.last_runs()
        self.assertEqual("OperationalError: could not connect", str(ctx.exception))

    def test_without_a_fake_db_the_real_tables_are_never_touched(self):
        with self.assertRaises(RuntimeError):
            ks.KnowledgeStore().last_runs()


if __name__ == "__main__":
    unittest.main()
