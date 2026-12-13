"""apply_message_entities 自訂表情替換單元測試（純函式，不需 DB / Discord 連線）。
後半 `RelayTablesTests` 測轉發的建表（`ensure_relay_tables`，用假的連線池）。

執行：
    cd src && python -m unittest test.test_telegram_custom_emoji -v
"""

import os
import sys
import unittest

# 讓 import 路徑指到 src/
HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from services.relay.telegram_relay_service import apply_message_entities


def _fixed_resolver(mapping):
    """回傳一個依 document_id 對照表回傳 Discord 標記的 resolver。"""
    return lambda doc_id: mapping.get(int(doc_id))


class ApplyMessageEntitiesCustomEmojiTests(unittest.TestCase):

    def test_custom_emoji_replaced_with_markup(self):
        # "AB😀CD"：😀 在 UTF-16 offset 2、length 2
        text = "AB😀CD"
        entities = [{"type": "MessageEntityCustomEmoji", "offset": 2, "length": 2, "document_id": 1}]
        out = apply_message_entities(text, entities, resolve_emoji=_fixed_resolver({1: "<:tg_1:100>"}))
        self.assertEqual(out, "AB<:tg_1:100>CD")

    def test_surrogate_pair_emoji_offset(self):
        # 🐉 (U+1F409) 為 surrogate pair，佔 2 個 UTF-16 unit，在 offset 0
        text = "🐉X"
        entities = [{"type": "MessageEntityCustomEmoji", "offset": 0, "length": 2, "document_id": 5}]
        out = apply_message_entities(text, entities, resolve_emoji=_fixed_resolver({5: "<:d:9>"}))
        self.assertEqual(out, "<:d:9>X")

    def test_resolver_returns_none_keeps_fallback(self):
        text = "AB😀CD"
        entities = [{"type": "MessageEntityCustomEmoji", "offset": 2, "length": 2, "document_id": 1}]
        out = apply_message_entities(text, entities, resolve_emoji=_fixed_resolver({}))
        self.assertEqual(out, "AB😀CD")

    def test_missing_document_id_keeps_fallback(self):
        text = "AB😀CD"
        entities = [{"type": "MessageEntityCustomEmoji", "offset": 2, "length": 2}]
        out = apply_message_entities(text, entities, resolve_emoji=_fixed_resolver({1: "<:tg_1:100>"}))
        self.assertEqual(out, "AB😀CD")

    def test_no_resolver_keeps_fallback(self):
        text = "AB😀CD"
        entities = [{"type": "MessageEntityCustomEmoji", "offset": 2, "length": 2, "document_id": 1}]
        # resolve_emoji=None → 不替換自訂表情
        self.assertEqual(apply_message_entities(text, entities), "AB😀CD")

    def test_spoiler_and_custom_emoji_combined(self):
        # spoiler 蓋 "AB"(offset 0,len 2)、自訂表情在 😀(offset 2,len 2)，兩者 disjoint
        text = "AB😀CD"
        entities = [
            {"type": "MessageEntitySpoiler", "offset": 0, "length": 2},
            {"type": "MessageEntityCustomEmoji", "offset": 2, "length": 2, "document_id": 1},
        ]
        out = apply_message_entities(text, entities, resolve_emoji=_fixed_resolver({1: "<:tg_1:100>"}))
        self.assertEqual(out, "||AB||<:tg_1:100>CD")

    def test_multiple_custom_emoji_unsorted(self):
        # 兩個自訂表情：😀(offset 2)、😭(offset 5)；輸入順序刻意顛倒
        text = "AB😀C😭D"
        entities = [
            {"type": "MessageEntityCustomEmoji", "offset": 5, "length": 2, "document_id": 2},
            {"type": "MessageEntityCustomEmoji", "offset": 2, "length": 2, "document_id": 1},
        ]
        out = apply_message_entities(
            text, entities, resolve_emoji=_fixed_resolver({1: "<:a:1>", 2: "<:b:2>"})
        )
        self.assertEqual(out, "AB<:a:1>C<:b:2>D")

    def test_out_of_range_entity_skipped(self):
        text = "AB😀CD"
        entities = [{"type": "MessageEntityCustomEmoji", "offset": 99, "length": 2, "document_id": 1}]
        out = apply_message_entities(text, entities, resolve_emoji=_fixed_resolver({1: "<:tg_1:100>"}))
        self.assertEqual(out, "AB😀CD")


class RelayTablesTests(unittest.IsolatedAsyncioTestCase):
    """轉發的建表：補判、欠圖欄位已經在就不送 ALTER（它要整張表的排他鎖，每日備份匯出時會卡住後面的讀寫）；
    真的要補時每一欄都等鎖最多 5 秒。"""

    class _Conn:
        """只記下送了哪些 SQL；`fetchval` 是查欄位在不在的那句，照 has_column 回有或沒有。"""

        def __init__(self, has_column):
            self.sql, self.has_column = [], has_column

        async def execute(self, sql):
            self.sql.append(" ".join(sql.split()))

        async def fetchval(self, sql, *args):
            self.sql.append(" ".join(sql.split()))
            return 1 if self.has_column else None

        def transaction(self):
            conn = self

            class _Tx:
                async def __aenter__(self):
                    conn.sql.append("BEGIN")

                async def __aexit__(self, *exc):
                    conn.sql.append("COMMIT")
                    return False
            return _Tx()

    class _Pool:
        def __init__(self, conn):
            self.conn = conn

        def acquire(self):
            pool = self

            class _Acquire:
                async def __aenter__(self):
                    return pool.conn

                async def __aexit__(self, *exc):
                    return False
            return _Acquire()

    async def _tables(self, has_column):
        from services.relay.telegram_relay_service import TelegramMessageRepository

        repo = TelegramMessageRepository("postgresql://unused")
        repo.pool = self._Pool(self._Conn(has_column))
        await repo.ensure_relay_tables()
        return repo.pool.conn.sql

    async def test_an_existing_column_is_not_altered(self):
        sql = await self._tables(True)
        self.assertFalse([s for s in sql if s.startswith("ALTER TABLE")])
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS telegram_relay_runtime_state" in s for s in sql))

    async def test_a_missing_column_is_added_with_a_lock_limit(self):
        sql = await self._tables(False)
        alters = [i for i, s in enumerate(sql) if s.startswith("ALTER TABLE telegram_relay_delivery_state")]
        self.assertEqual(len(alters), 2)
        self.assertTrue(any("needs_recheck" in sql[i] for i in alters))
        self.assertTrue(any("awaiting_media" in sql[i] for i in alters))
        for alter in alters:
            self.assertEqual(sql[alter - 2:alter], ["BEGIN", "SET LOCAL lock_timeout = '5s'"])
            self.assertEqual(sql[alter + 1], "COMMIT")


if __name__ == "__main__":
    unittest.main()
