"""乾爹串的登記與判斷（`llm/storage/sponsor_store.py`）。

守的底線：
  - 是不是乾爹串：id 在記憶體的集合裡，或上層頻道是 config.json 綁的乾爹頻道；乾爹頻道沒綁（缺 key 或佔位符）時
    只看集合；頻道 id 不是數字當成不是
  - 啟動時從資料庫載回集合；讀不到記一筆警告、回 False、集合不動
  - 登記一串（`add`）、刪一串（`delete`）同時更新集合；資料庫的例外換成 SponsorStoreError，表在第一次用到時才建
  - 查一串、更新最後活動時間與模型；擁有者的串照最後活動時間新到舊、可分頁，另有總數（別人的不算）
  - 乾爹可選的模型都在 Claude 清單上、第一個是 Sonnet；閒置封存時間是 Discord 收的值
  - 入口接線（訊息、編輯、刪除、表情、關鍵字監控一開頭就問）由 test_shared_conventions 的守衛看
  - 測試模式：沒注入資料庫的登記表直接丟錯（啟動時的載入也一樣，記警告、不碰正式的表）

執行：
    cd src && python -m unittest test.test_sponsor -v
"""
import contextlib
import os
import sys
import unittest
from datetime import datetime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import psycopg2  # noqa: E402

from llm.storage import sponsor_store as ss  # noqa: E402
from sys_settings.llm_settings import is_claude_model  # noqa: E402
from sys_settings.sponsor_settings import SPONSOR_MODELS, SponsorSettings  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402

NOW = datetime(2026, 11, 26, 16, 0, tzinfo=APP_TZ)


class FakeDb:
    def __init__(self):
        self.rows: dict[int, tuple] = {}
        self.statements: list[str] = []
        self.fail = False

    @contextlib.contextmanager
    def pgvector_cursor(self, *, commit: bool = False):
        if self.fail:
            raise psycopg2.OperationalError("could not connect\nmore")
        yield _Cursor(self)


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.out = []
        self.one = None

    def execute(self, sql, params=()):
        self.db.statements.append(sql)
        if sql == ss._DDL:
            return
        if sql == ss._SQL_ADD:
            self.db.rows.setdefault(params[0], params)
        elif sql == ss._SQL_DELETE:
            self.db.rows.pop(params[0], None)
        elif sql == ss._SQL_ALL_IDS:
            self.out = [(tid,) for tid in self.db.rows]
        elif sql == ss._SQL_GET:
            self.one = self.db.rows.get(params[0])
        elif sql == ss._SQL_TOUCH:
            at, tid = params
            if tid in self.db.rows:
                self.db.rows[tid] = (*self.db.rows[tid][:5], at)
        elif sql == ss._SQL_SET_MODEL:
            model, tid = params
            if tid in self.db.rows:
                row = self.db.rows[tid]
                self.db.rows[tid] = (*row[:3], model, *row[4:])
        elif sql == ss._SQL_OWNER:
            owner, limit, offset = params
            mine = sorted((r for r in self.db.rows.values() if r[2] == owner), key=lambda r: (r[5], r[0]), reverse=True)
            self.out = mine[offset:offset + limit]
        elif sql == ss._SQL_OWNER_COUNT:
            self.one = (sum(1 for r in self.db.rows.values() if r[2] == params[0]),)
        else:
            raise AssertionError(f"假表不認得這條語句：{sql[:60]}")

    def fetchall(self):
        return list(self.out)

    def fetchone(self):
        return self.one


class SponsorThreadTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.config = {}
        self.enterContext(mock.patch.object(ss.ChannelConfig, "load_config", lambda *args, **kwargs: dict(self.config)))
        self.db = FakeDb()
        self.store = ss.SponsorStore(db=self.db)

    def thread(self, tid=501, owner=7):
        return ss.SponsorThread(thread_id=tid, guild_id=1, owner_id=owner, model="claude-sonnet-5-5",
                                created_at=NOW, last_active_at=NOW)

    def test_a_thread_is_known_by_id_or_by_its_parent_channel(self):
        self.assertFalse(ss.is_sponsor_thread(501))
        ss.remember_thread(501)
        self.assertTrue(ss.is_sponsor_thread(501))
        self.assertTrue(ss.is_sponsor_thread("501"))
        self.assertFalse(ss.is_sponsor_thread(502, parent_id=900), "乾爹頻道沒綁就只看集合")
        self.config[ss.SPONSOR_CHANNEL_KEY] = ss.ChannelConfig.DEFAULT_ID
        self.assertFalse(ss.is_sponsor_thread(502, parent_id=ss.ChannelConfig.DEFAULT_ID), "佔位符不算綁了")
        self.config[ss.SPONSOR_CHANNEL_KEY] = 900
        self.assertTrue(ss.is_sponsor_thread(502, parent_id=900), "開在乾爹頻道底下的串（還沒登記也算）")
        self.assertFalse(ss.is_sponsor_thread(503, parent_id=901))
        self.assertFalse(ss.is_sponsor_thread(None))
        self.assertFalse(ss.is_sponsor_thread("not-a-number", parent_id=900))
        ss.forget_thread(501)
        self.assertFalse(ss.is_sponsor_thread(501))

    def test_add_and_delete_keep_the_set_in_step_with_the_table(self):
        self.store.add(self.thread(501))
        self.assertTrue(ss.is_sponsor_thread(501))
        self.assertEqual(self.store.all_ids(), {501})
        self.store.delete(501)
        self.assertFalse(ss.is_sponsor_thread(501))
        self.assertEqual(self.store.all_ids(), set())
        self.assertEqual(self.db.statements.count(ss._DDL), 1, "表只在第一次用到時建一次")

    def test_loading_at_startup_fills_the_set_and_a_failure_leaves_it_alone(self):
        self.db.rows = {601: (), 602: ()}
        with self.assertLogs(ss.logger, "INFO"):
            self.assertTrue(ss.load_thread_ids(self.store))
        self.assertTrue(ss.is_sponsor_thread(601) and ss.is_sponsor_thread(602))
        broken = FakeDb()
        broken.fail = True
        with self.assertLogs(ss.logger, "WARNING"):
            self.assertFalse(ss.load_thread_ids(ss.SponsorStore(db=broken)))
        self.assertTrue(ss.is_sponsor_thread(601), "讀不到時集合不動")

    def test_one_thread_its_activity_and_its_model(self):
        self.assertIsNone(self.store.get(501))
        self.store.add(self.thread(501))
        later = NOW.replace(hour=18)
        self.store.touch(501, later)
        self.store.set_model(501, "claude-opus-5-5")
        got = self.store.get(501)
        self.assertEqual((501, 7, "claude-opus-5-5", NOW, later),
                         (got.thread_id, got.owner_id, got.model, got.created_at, got.last_active_at))

    def test_an_owners_threads_newest_activity_first_with_paging(self):
        for tid, hour in ((501, 10), (502, 12), (503, 11)):
            self.store.add(self.thread(tid))
            self.store.touch(tid, NOW.replace(hour=hour))
        self.store.add(self.thread(601, owner=8))
        self.assertEqual([502, 503, 501], [t.thread_id for t in self.store.owner_threads(7, limit=10)])
        self.assertEqual([503], [t.thread_id for t in self.store.owner_threads(7, limit=1, offset=1)])
        self.assertEqual((3, 1, 0), (self.store.owner_count(7), self.store.owner_count(8), self.store.owner_count(9)))

    def test_the_models_and_settings_sponsors_get(self):
        self.assertEqual("claude-sonnet-5-5", next(iter(SPONSOR_MODELS)), "第一個是預設")
        for model in SPONSOR_MODELS:
            self.assertTrue(is_claude_model(model), f"{model} 不在 Claude 清單上，會被送到本地後端")
        settings = SponsorSettings()
        self.assertIn(settings.idle_archive_minutes, (60, 1440, 4320, 10080), "Discord 只收這幾個值")
        self.assertGreaterEqual(settings.max_tokens, 16000, "Claude 的上限連思考一起算")

    def test_without_a_fake_db_the_real_table_is_never_touched(self):
        with self.assertRaises(RuntimeError):
            ss.SponsorStore().all_ids()

    def test_database_errors_become_store_errors(self):
        self.db.fail = True
        with self.assertRaises(ss.SponsorStoreError) as ctx:
            self.store.add(self.thread())
        self.assertEqual(str(ctx.exception), "OperationalError: could not connect")
        self.assertFalse(ss.is_sponsor_thread(501), "沒寫進表就不記進集合")


if __name__ == "__main__":
    unittest.main()
