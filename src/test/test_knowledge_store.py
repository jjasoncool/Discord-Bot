"""夜間資料庫的存取（`llm/storage/knowledge_store.py`）：程式這一層的檢查。

守的底線：
  - 不認得的來源、狀態不寫；本地補寫的草稿不能直接可信；執行紀錄只收認得的欄位
  - 資料庫的例外換成 KnowledgeStoreError；表在第一次用到時才建（一次）
  - 測試模式：沒注入資料庫的直接丟錯，碰不到正式的表

語句本身（手寫的不覆蓋、升級與退回、發布清單、候選、事件、人物、執行紀錄）在真的 Postgres 暫存表上跑：
    docker exec -w /app discord-bot python -m test.integration.it_knowledge_sql

執行：
    cd src && python -m unittest test.test_knowledge_store -v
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

from llm.storage import knowledge_store as ks  # noqa: E402


class FakeDb:
    def __init__(self):
        self.statements = []
        self.fail = False

    @contextlib.contextmanager
    def pgvector_cursor(self, *, commit=False):
        if self.fail:
            raise psycopg2.OperationalError("could not connect\nmore")
        yield self

    def execute(self, sql, params=()):
        self.statements.append(sql)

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
        self.assertEqual([], self.db.statements, "擋下的都沒有碰資料庫")

    def test_tables_are_created_once_and_ids_come_back(self):
        self.assertEqual(7, self.store.upsert_term("詞"))
        self.assertEqual(7, self.store.add_sense(ks.Sense(term_id=7, category="meme", source="local")),
                         "本地草稿可以寫，只是待確認")
        self.assertEqual(1, self.db.statements.count(ks._DDL))

    def test_database_errors_become_store_errors(self):
        self.db.fail = True
        with self.assertRaises(ks.KnowledgeStoreError) as ctx:
            self.store.candidate_terms()
        self.assertEqual("OperationalError: could not connect", str(ctx.exception))

    def test_without_a_fake_db_the_real_tables_are_never_touched(self):
        with self.assertRaises(RuntimeError):
            ks.KnowledgeStore().candidate_terms()


if __name__ == "__main__":
    unittest.main()
