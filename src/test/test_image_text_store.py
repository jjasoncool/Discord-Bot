"""圖上讀出來的文字的存放（`llm.storage.image_text_store`）。全程用假的資料庫連線，不碰真的 Postgres。

守的底線：
  - 鍵是圖片網址：同一個網址換了文件、重讀一次，都還是同一列
  - 寫入要包在會 commit 的交易裡（沒有 commit 的寫入連線一關就不見了）
  - 表只在第一次用到時建一次；沒有網址要查就不連資料庫
  - 讀回來的細節不管資料庫給的是物件還是字串都還原成 dict
  - 同一個檔案貼在別的網址：用內容雜湊查得到；沒有雜湊不查
  - 記一次抓不到：已經有那一列（含讀好的字）只改失敗紀錄，字、狀態、讀法都不動；沒有就新增一列狀態 failed
  - 之後讀到了、照常存一筆：失敗紀錄跟著清掉
  - 連不上、SQL 出錯換成 ImageStoreError（只留第一行），上層不必認得資料庫套件的例外
  - 試寫一列（群主重測存放）借的是不提交的連線：真的送一個寫入，表裡不留下那一列

執行：
    cd src && python -m unittest test.test_image_text_store -v
"""
import json
import os
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import psycopg2  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.storage.image_text_store import ImageStoreError, ImageText, ImageTextStore, image_key  # noqa: E402


class FakeDb:
    """記下每次借連線有沒有要求 commit、執行了哪些 SQL；用一個 dict 模擬那張表。"""

    def __init__(self):
        self.rows: dict[str, tuple] = {}
        self.opened: list[bool] = []
        self.statements: list[str] = []

    @contextmanager
    def pgvector_cursor(self, *, commit: bool = False):
        self.opened.append(commit)
        yield _Cursor(self, commit)


class _Cursor:
    def __init__(self, db: FakeDb, commit: bool):
        self.db, self.commit, self._result = db, commit, []

    def execute(self, sql, params=()):
        self.db.statements.append(" ".join(sql.split()))
        if sql.lstrip().startswith("SELECT") and "content_hash = %s" in sql:
            self._result = [row for row in self.db.rows.values() if row[7] == params[0]][:1]
        elif sql.lstrip().startswith("SELECT"):
            self._result = [self.db.rows[key] for key in params[0] if key in self.db.rows]
        elif sql.lstrip().startswith("INSERT") and self.commit:      # 沒有 commit 的寫入等於沒寫
            if "'failed'" in sql:                                     # 記失敗：已經有那一列只改失敗紀錄
                key, url, doc_id, count, kind, reason, retry_at = params
                old = self.db.rows.get(key)
                self.db.rows[key] = ((old[:10] if old else (url, doc_id, "", "none", "", "failed", "{}", "", "", ""))
                                     + (count, kind, reason, retry_at))
            else:
                key, *values = params
                self.db.rows[key] = tuple(values)

    def fetchall(self):
        return self._result


URL = "https://truth.bahamut.com.tw/s01/a.JPG"


class ImageTextStoreTest(unittest.TestCase):
    def setUp(self):
        self.db = FakeDb()
        self.store = ImageTextStore(self.db)

    def item(self, **over):
        fields = dict(image_url=URL, doc_id="bahamut:149044", text="武器：安魂", engine="ocr", model="讀字模型",
                      status="ok", detail={"pieces": 4}, content_hash="ab" * 32, method="ocr:讀字模型:v1",
                      organized="武器\n安魂")
        fields.update(over)
        return ImageText(**fields)

    def test_put_then_get_round_trips(self):
        self.store.put(self.item())
        found = self.store.get_many([URL, "https://truth.bahamut.com.tw/s01/other.JPG"])
        self.assertEqual(list(found), [URL])
        self.assertEqual(found[URL], self.item())

    def test_writes_ask_for_a_committing_transaction(self):
        self.store.put(self.item())
        self.assertTrue(all(self.db.opened), self.db.opened)          # 建表與寫入都要 commit
        self.assertEqual(len(self.db.rows), 1)

    def test_same_url_is_one_row_whatever_the_document(self):
        self.store.put(self.item())
        self.store.put(self.item(doc_id="bahamut:200000", text="重讀的結果", engine="vision"))
        self.assertEqual(len(self.db.rows), 1)
        self.assertEqual(self.store.get_many([URL])[URL].text, "重讀的結果")
        self.assertIn("ON CONFLICT (image_key) DO UPDATE", self.db.statements[-2])

    def test_table_is_created_once(self):
        self.store.get_many([URL])
        self.store.put(self.item())
        self.store.get_many([URL])
        created = [s for s in self.db.statements if s.startswith("CREATE TABLE IF NOT EXISTS image_texts")]
        self.assertEqual(len(created), 1)

    def test_nothing_to_look_up_means_no_connection(self):
        self.assertEqual(self.store.get_many([]), {})
        self.assertEqual(self.db.opened, [])

    def test_detail_comes_back_as_a_dict_from_text_or_object(self):
        self.db.rows[image_key(URL)] = (URL, "bahamut:1", "字", "ocr", "m", "ok", {"pieces": 2}, "", "", "", 0, "", "", None)
        self.assertEqual(self.store.get_many([URL])[URL].detail, {"pieces": 2})
        self.db.rows[image_key(URL)] = (URL, "bahamut:1", "字", "ocr", "m", "ok", json.dumps({"pieces": 3}), None, None, None,
                                        None, None, None, None)
        found = self.store.get_many([URL])[URL]
        self.assertEqual((found.detail, found.content_hash, found.method, found.organized), ({"pieces": 3}, "", "", ""))
        self.assertEqual((found.fail_count, found.fail_kind, found.fail_reason, found.retry_at), (0, "", "", None))

    def test_same_file_at_another_url_is_found_by_its_content_hash(self):
        self.store.put(self.item())
        found = self.store.get_by_hash("ab" * 32)
        self.assertEqual((found.image_url, found.text), (URL, "武器：安魂"))
        self.assertIsNone(self.store.get_by_hash("cd" * 32))

    def test_no_hash_means_no_lookup(self):
        self.assertIsNone(self.store.get_by_hash(""))
        self.assertEqual(self.db.opened, [])

    def test_failure_on_a_row_with_text_keeps_the_text(self):
        later = datetime(2026, 11, 24, tzinfo=timezone.utc)
        self.store.put(self.item())
        self.store.record_failure(URL, "bahamut:200000", fail_count=1, fail_kind="suspect", fail_reason="HTTP 404",
                                  retry_at=later)
        found = self.store.get_many([URL])[URL]
        self.assertEqual((found.text, found.status, found.method, found.doc_id, found.organized),
                         ("武器：安魂", "ok", "ocr:讀字模型:v1", "bahamut:149044", "武器\n安魂"))
        self.assertEqual((found.fail_count, found.fail_kind, found.fail_reason, found.retry_at),
                         (1, "suspect", "HTTP 404", later))
        (sql,) = [statement for statement in self.db.statements if "'failed'" in statement]
        self.assertIn("DO UPDATE SET fail_count = EXCLUDED.fail_count", sql)
        self.assertNotIn("text = EXCLUDED.text", sql)                 # 記失敗的寫入碰不到字

    def test_failure_without_a_row_adds_a_failed_row(self):
        later = datetime(2026, 11, 24, tzinfo=timezone.utc)
        self.store.record_failure(URL, "bahamut:1", fail_count=1, fail_kind="retry", fail_reason="TimeoutError",
                                  retry_at=later)
        self.assertTrue(all(self.db.opened))                          # 建表與寫入都要 commit
        found = self.store.get_many([URL])[URL]
        self.assertEqual((found.status, found.text, found.fail_kind, found.retry_at), ("failed", "", "retry", later))

    def test_reading_it_later_clears_the_failure(self):
        self.store.record_failure(URL, "bahamut:1", fail_count=2, fail_kind="retry", fail_reason="HTTP 503",
                                  retry_at=datetime(2026, 11, 24, tzinfo=timezone.utc))
        self.store.put(self.item())
        found = self.store.get_many([URL])[URL]
        self.assertEqual((found.status, found.fail_count, found.fail_kind, found.retry_at), ("ok", 0, "", None))
        (put_sql,) = [statement for statement in self.db.statements
                      if statement.startswith("INSERT") and "'failed'" not in statement]
        for column in ("fail_count", "fail_kind", "fail_reason", "retry_at"):   # 已經有那一列時也要蓋掉失敗紀錄
            self.assertIn(f"{column} = EXCLUDED.{column}", put_sql)

    def test_table_has_the_failure_columns_and_no_unused_doc_index(self):
        self.store.get_many([URL])
        ddl = self.db.statements[0]
        for column in ("fail_count", "fail_kind", "fail_reason", "retry_at"):
            self.assertIn(column, ddl)
        self.assertNotIn("doc_id_idx", ddl)

    def test_write_check_really_writes_and_leaves_nothing(self):
        self.store.check_writable()
        self.assertEqual(self.db.opened[-1], False)                         # 不提交：連線一關，寫入跟著撤回
        self.assertTrue(self.db.statements[-1].startswith("INSERT INTO image_texts"))
        self.assertEqual(self.db.rows, {})

    def test_database_errors_become_store_errors(self):
        class Broken:
            @contextmanager
            def pgvector_cursor(self, *, commit: bool = False):
                raise psycopg2.OperationalError('relation "image_texts" does not exist\nLINE 1: SELECT ...')
                yield

        store = ImageTextStore(Broken())
        for call in (lambda: store.get_many(["u"]), lambda: store.get_by_hash("h"), store.check_writable,
                     lambda: store.put(ImageText("u", "d", "", "none", "", "failed")),
                     lambda: store.record_failure("u", "d", fail_count=1, fail_kind="retry", fail_reason="", retry_at=None)):
            with self.assertRaises(ImageStoreError) as caught:
                call()
            self.assertNotIn("LINE 1", str(caught.exception))
            self.assertIsInstance(caught.exception.__cause__, psycopg2.Error)

    def test_key_depends_only_on_the_url(self):
        self.assertEqual(image_key(URL), image_key(URL))
        self.assertNotEqual(image_key(URL), image_key(URL + "?v=2"))
        self.assertEqual(len(image_key(URL)), 40)


if __name__ == "__main__":
    unittest.main()
