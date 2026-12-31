"""聊天訊息寫進 pgvector 時，後端出問題不能讓訊息消失（`llm/storage/store_chat.py`）。
聊天表是 /askai、插話回憶、人格萃取共用的資料，漏寫的訊息這些地方全都看不到。

守的底線：
  - 後端連不上或回 5xx：沒寫成的放回 buffer、照原順序下一輪補寫，不略過任何一則
  - 遇到第一則連不上就停、不逐則硬試；拿著 GPU 閘門有時間上限，剩的放回 buffer：不然插話與 /askai 全卡
  - 跟連線無關的錯誤（那則訊息本身壞了）照舊略過，不讓一則壞訊息永遠重試
  - buffer 有上限，超過丟最舊的並記 log；失敗後只靠定期 flush 重試，不每來一則就再開一次
  - 編輯過的訊息先刪了舊向量才連不上的也要補寫，不能從聊天表消失

同檔另有一則訊息一個節點、新節點帶 guild_id、聊天索引的逾時幾組。向量庫與 embedding 是假的。
"""

import asyncio
import os
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from sqlalchemy.exc import OperationalError

from test import timing_sensitive
from llm.client.gpu_gate import Priority, current_priority, gpu_priority
from llm.client.http_client import LlmAPIError, LlmConnectionError, LlmTimeoutError
from llm.storage import store_chat


def _msg(mid: int, text: str = "今天的深塔好難") -> SimpleNamespace:
    """最小的 discord.Message 替身：只帶 store_chat 會讀的欄位。"""
    return SimpleNamespace(
        id=mid,
        content=text,
        stickers=[],
        embeds=[],
        author=SimpleNamespace(bot=False, id=7),
        channel=SimpleNamespace(id=10),
        guild=SimpleNamespace(id=100),
        created_at=datetime(2026, 10, 1, tzinfo=timezone.utc) + timedelta(seconds=mid),
    )


class FakeIndex:
    """假的 VectorStoreIndex：記錄寫了哪些、依設定對特定訊息或全部丟錯。"""

    def __init__(self) -> None:
        self.inserted: list[tuple[str, str]] = []
        self.deleted: list[str] = []
        self.insert_calls = 0
        self.down: Exception | None = None       # 設了就每次 insert / delete 都丟這個
        self.fail: dict[str, Exception] = {}     # 只對特定 message_id 丟錯
        self.on_insert = None                    # 測試用掛勾：insert 開始時呼叫
        self.on_delete = None

    def insert(self, doc) -> None:
        raise AssertionError("寫聊天向量庫要用 insert_nodes（一則一段），insert(Document) 會經過切段器")

    def insert_nodes(self, nodes) -> None:
        self.insert_calls += 1
        if len(nodes) != 1:
            raise AssertionError(f"一則訊息只能有一個節點，收到 {len(nodes)} 個")
        node = nodes[0]
        if self.on_insert:
            self.on_insert(node)
        if self.down:
            raise self.down
        if node.node_id in self.fail:
            raise self.fail[node.node_id]
        self.inserted.append((node.node_id, node.text))

    def delete_ref_doc(self, mid: str) -> None:
        if self.on_delete:
            self.on_delete(mid)
        self.deleted.append(mid)

    def ids(self) -> list[str]:
        return [mid for mid, _ in self.inserted]


class ChatPersistRetryTests(unittest.IsolatedAsyncioTestCase):
    """一次 flush 寫失敗時：哪些放回 buffer 下一輪補、哪些略過，以及失敗不拖垮插話與 /askai。"""

    def setUp(self) -> None:
        store_chat._buffer.clear()
        store_chat._edit_buffer.clear()
        store_chat._flush_running = False
        store_chat._threshold_paused_until = 0.0
        store_chat._dropped_overflow = 0
        self.persisted: set[str] = set()
        self.index = FakeIndex()
        for target, value in (
            ("_check_flush_deps", lambda: True),
            ("_get_chat_index", lambda: self.index),
            ("_get_persisted_ids", lambda: self.persisted),
            ("_buffer_lock", asyncio.Lock()),
        ):
            p = patch.object(store_chat, target, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self) -> None:
        store_chat._buffer.clear()
        store_chat._edit_buffer.clear()

    @staticmethod
    def buffer_ids() -> list[str]:
        return [item["message_id"] for item in store_chat._buffer]

    # ---- 1. 連不上：放回、維持順序、恢復後補寫 ----

    async def test_batch_waits_at_background_priority_before_the_worker_starts(self):
        store_chat.enqueue_message(_msg(1))
        gate = store_chat.stream_exclusive
        observed = []
        self.index.on_insert = lambda node: observed.append(current_priority())
        with gpu_priority(Priority.DIRECT), patch.object(
                store_chat, "stream_exclusive", side_effect=lambda: observed.append(current_priority()) or gate()):
            self.assertEqual(await store_chat.flush_buffer(), 1)
            self.assertEqual(current_priority(), Priority.DIRECT)
        self.assertEqual(observed, [Priority.BACKGROUND, Priority.BACKGROUND])

    async def test_backend_5xx_keeps_messages_and_logs_an_error(self):
        from llm.client.http_client import LlmAPIError

        for mid in range(1, 6):
            store_chat.enqueue_message(_msg(mid))
        self.index.fail = {"3": LlmAPIError("HTTP 500", status=500, detail="decode() failed: vk::Queue::submit: ErrorDeviceLost")}
        with self.assertLogs(store_chat.logger, "ERROR") as logs:
            written = await store_chat.flush_buffer()
        self.assertEqual(written, 2)
        self.assertEqual(self.buffer_ids(), ["3", "4", "5"], "5xx 不是那則訊息的問題：放回、不略過")
        self.assertEqual(self.index.insert_calls, 3, "停在第一則 5xx，沒有逐則硬試")
        self.assertEqual(len([l for l in logs.output if "ERROR" in l]), 1)
        self.index.fail = {}
        await store_chat.flush_buffer()
        self.assertEqual(self.index.ids(), ["1", "2", "3", "4", "5"])


    async def test_unreachable_backend_keeps_messages_until_it_recovers(self):
        for exc in (
            LlmConnectionError("connection refused"),
            LlmTimeoutError("timed out"),
            OperationalError("INSERT", {}, Exception("pgvector down")),
        ):
            with self.subTest(error=type(exc).__name__):
                self.setUp()   # 每種錯誤從空的 buffer 與新的假向量庫開始
                for mid in range(1, 6):
                    store_chat.enqueue_message(_msg(mid))
                self.index.fail = {"3": exc}

                with self.assertLogs(store_chat.logger, "WARNING"):
                    written = await store_chat.flush_buffer()

                self.assertEqual(written, 2)
                self.assertEqual(self.index.ids(), ["1", "2"])
                self.assertEqual(self.buffer_ids(), ["3", "4", "5"])
                # 停在第一則連不上的，沒有繼續硬試後面幾則
                self.assertEqual(self.index.insert_calls, 3)

                # 斷線期間的新訊息排在放回的後面；恢復後全部依序補上
                store_chat.enqueue_message(_msg(6))
                self.index.fail = {}
                await store_chat.flush_buffer()
                self.assertEqual(self.index.ids(), ["1", "2", "3", "4", "5", "6"])
                self.assertEqual(store_chat._buffer, [])

    async def test_index_unavailable_requeues_whole_batch(self):
        for mid in (1, 2):
            store_chat.enqueue_message(_msg(mid))

        def broken():
            raise OperationalError("connect", {}, Exception("pgvector down"))

        with patch.object(store_chat, "_get_chat_index", broken):
            with self.assertLogs(store_chat.logger, "WARNING"):
                await store_chat.flush_buffer()
        self.assertEqual(self.buffer_ids(), ["1", "2"])

    # ---- 2. 壞訊息不永遠重試 ----

    async def test_message_specific_error_is_skipped_not_retried(self):
        for mid in (1, 2, 3):
            store_chat.enqueue_message(_msg(mid))
        self.index.fail = {"2": LlmAPIError("HTTP 400", status=400)}

        with self.assertLogs(store_chat.logger, "WARNING"):
            await store_chat.flush_buffer()

        self.assertEqual(self.index.ids(), ["1", "3"])
        self.assertEqual(store_chat._buffer, [])
        self.assertEqual(store_chat._threshold_paused_until, 0.0)   # 壞的是那則訊息、不是後端：不暫停滿門檻觸發

    # ---- 3. 上限：丟最舊、留最新、記 log ----

    async def test_buffer_cap_drops_oldest_and_reports_it(self):
        with patch.object(store_chat, "MAX_BUFFER_SIZE", 5):
            for mid in range(1, 9):
                store_chat.enqueue_message(_msg(mid))
            self.assertEqual(self.buffer_ids(), ["4", "5", "6", "7", "8"])

            with self.assertLogs(store_chat.logger, "WARNING") as logs:
                await store_chat.flush_buffer()
            self.assertTrue(any("丟棄最舊的 3 則" in line for line in logs.output))

    async def test_requeue_respects_cap_and_keeps_newest(self):
        with patch.object(store_chat, "MAX_BUFFER_SIZE", 5):
            for mid in range(1, 6):
                store_chat.enqueue_message(_msg(mid))
            self.index.down = LlmConnectionError("connection refused")

            # flush 進行中又來了 3 則新訊息
            def arrive(_doc):
                if self.index.insert_calls == 1:
                    for mid in (6, 7, 8):
                        store_chat.enqueue_message(_msg(mid))
            self.index.on_insert = arrive

            with self.assertLogs(store_chat.logger, "WARNING"):
                await store_chat.flush_buffer()
            self.assertEqual(self.buffer_ids(), ["4", "5", "6", "7", "8"])

    # ---- 4. 不會變成 flush 風暴 ----

    async def test_failure_pauses_threshold_trigger_but_not_periodic_flush(self):
        for mid in range(1, store_chat.FLUSH_THRESHOLD + 1):
            store_chat.enqueue_message(_msg(mid))
        self.assertTrue(store_chat.should_flush_now())

        self.index.down = LlmConnectionError("connection refused")
        with self.assertLogs(store_chat.logger, "WARNING"):
            await store_chat.flush_buffer()
        store_chat.enqueue_message(_msg(999))
        self.assertGreater(len(store_chat._buffer), store_chat.FLUSH_THRESHOLD)
        self.assertFalse(store_chat.should_flush_now())

        # 定期 flush 仍照常重試；成功後滿門檻觸發恢復
        self.index.down = None
        await store_chat.flush_buffer()
        self.assertEqual(len(self.index.inserted), store_chat.FLUSH_THRESHOLD + 1)
        for mid in range(1001, 1001 + store_chat.FLUSH_THRESHOLD):
            store_chat.enqueue_message(_msg(mid))
        self.assertTrue(store_chat.should_flush_now())

    async def test_only_one_flush_runs_at_a_time(self):
        store_chat.enqueue_message(_msg(1))
        entered, release = threading.Event(), threading.Event()

        def block(_doc):   # 寫入在執行緒裡跑：讓第一個 flush 卡在寫入中，等第二個試完才放行
            entered.set()
            release.wait(5)
        self.index.on_insert = block

        first = asyncio.create_task(store_chat.flush_buffer())
        await asyncio.to_thread(entered.wait, 5)

        store_chat.enqueue_message(_msg(2))
        with patch.object(store_chat, "FLUSH_THRESHOLD", 1):
            self.assertFalse(store_chat.should_flush_now())
        self.assertEqual(await store_chat.flush_buffer(), 0)
        self.assertEqual(self.buffer_ids(), ["2"])   # 第二個 flush 沒有把它拿走

        release.set()
        await first
        self.index.on_insert = None
        await store_chat.flush_buffer()
        self.assertEqual(self.index.ids(), ["1", "2"])

    # ---- 5. 編輯 ----

    async def test_edit_deleted_then_unreachable_is_rewritten_later(self):
        self.persisted.update({"1", "2"})
        store_chat.enqueue_message_edit(_msg(1, "改過的第一則"))
        store_chat.enqueue_message_edit(_msg(2, "改過的第二則"))
        self.index.down = LlmConnectionError("connection refused")

        with self.assertLogs(store_chat.logger, "WARNING"):
            await store_chat.flush_buffer()
        # 舊向量已經刪了，但這則要留著等補寫
        self.assertEqual(self.index.deleted, ["1"])
        self.assertEqual([i["message_id"] for i in store_chat._edit_buffer], ["1", "2"])

        self.index.down = None
        await store_chat.flush_buffer()
        self.assertEqual(self.index.inserted, [("1", "改過的第一則"), ("2", "改過的第二則")])
        self.assertEqual(store_chat._edit_buffer, [])

    async def test_edit_during_failed_flush_keeps_newer_text(self):
        self.persisted.add("1")
        store_chat.enqueue_message_edit(_msg(1, "第一版"))

        def edited_again(_mid):
            store_chat.enqueue_message_edit(_msg(1, "第二版"))
            raise LlmConnectionError("connection refused")
        self.index.on_delete = edited_again

        with self.assertLogs(store_chat.logger, "WARNING"):
            await store_chat.flush_buffer()
        self.assertEqual([i["text"] for i in store_chat._edit_buffer], ["第二版"])

    async def test_insert_failure_skips_edit_attempt(self):
        self.persisted.add("9")
        store_chat.enqueue_message(_msg(1))
        store_chat.enqueue_message_edit(_msg(9, "改過"))
        self.index.down = LlmConnectionError("connection refused")

        with self.assertLogs(store_chat.logger, "WARNING"):
            await store_chat.flush_buffer()
        self.assertEqual(self.index.deleted, [])     # 沒有去刪舊向量
        self.assertEqual(self.buffer_ids(), ["1"])
        self.assertEqual([i["message_id"] for i in store_chat._edit_buffer], ["9"])


    # ---- 6. 佔用 GPU 閘門的時間有上限 ----

    @timing_sensitive
    async def test_flush_stops_when_its_gpu_time_is_up(self):
        for mid in range(1, 6):
            store_chat.enqueue_message(_msg(mid))
        self.index.on_insert = lambda _doc: time.sleep(0.25)      # 後端很慢，但沒有逾時

        with patch.object(store_chat, "FLUSH_GPU_BUDGET_SECONDS", 0.2):
            with self.assertLogs(store_chat.logger, "WARNING") as logs:
                written = await store_chat.flush_buffer()

        self.assertEqual(written, 1)                                        # 第一則寫完就超過 0.2 秒的預算
        self.assertEqual(self.buffer_ids(), ["2", "3", "4", "5"])           # 剩下的照順序放回
        self.assertTrue(any("先停" in line for line in logs.output))

        self.index.on_insert = None
        await store_chat.flush_buffer()                                     # 下一輪補寫，一則都沒丟
        self.assertEqual(self.index.ids(), ["1", "2", "3", "4", "5"])

    async def test_edits_wait_when_the_time_is_already_up(self):
        self.persisted.add("9")
        store_chat.enqueue_message(_msg(1))
        store_chat.enqueue_message_edit(_msg(9, "改過"))

        with patch.object(store_chat, "FLUSH_GPU_BUDGET_SECONDS", 0):
            with self.assertLogs(store_chat.logger, "WARNING"):
                await store_chat.flush_buffer()

        self.assertEqual((self.index.insert_calls, self.index.deleted), (0, []))
        self.assertEqual(self.buffer_ids(), ["1"])
        self.assertEqual([i["message_id"] for i in store_chat._edit_buffer], ["9"])

    def test_edit_batch_has_its_own_time_check(self):
        batch = [{"message_id": "9", "text": "改過", "author_id": "7", "channel_id": "10", "timestamp": "t"}]

        with self.assertLogs(store_chat.logger, "WARNING"):
            updated, left = store_chat._sync_update_batch(batch, deadline=time.monotonic() - 1)

        self.assertEqual((updated, left, self.index.deleted), (0, batch, []))


class SingleNodeTests(unittest.TestCase):
    """一則訊息一個節點：經切段器的長訊息會被切成兩段、第二段撞 message_id 唯一索引整則回滾，卻被當成已存在而漏掉。"""

    def setUp(self) -> None:
        self.index = FakeIndex()
        for target, value in (("_get_chat_index", lambda: self.index), ("_get_persisted_ids", set)):
            p = patch.object(store_chat, target, value)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def item(mid: str, text: str) -> dict:
        return {"message_id": mid, "text": text, "author_id": "7", "channel_id": "10",
                "timestamp": "2026-10-01T00:00:00+00:00"}

    def test_long_message_is_written_whole_as_one_node(self):
        text = "深塔" * 3000   # 6,000 字，遠超過切段長度
        written, left = store_chat._sync_write_batch([self.item("1", text)])
        self.assertEqual((1, []), (written, left))
        self.assertEqual([("1", text)], self.index.inserted)

    def test_edit_rewrites_the_message_as_one_node(self):
        text = "海墟" * 3000
        updated, left = store_chat._sync_update_batch([self.item("2", text)])
        self.assertEqual((1, []), (updated, left))
        self.assertEqual(["2"], self.index.deleted)
        self.assertEqual([("2", text)], self.index.inserted)

    def test_node_can_be_deleted_by_message_id(self):
        node = store_chat._chat_node(self.item("9", "hi"))
        self.assertEqual("9", node.ref_doc_id, "delete_ref_doc(message_id) 靠來源 id 找到它")
        self.assertEqual("9", node.node_id)
        self.assertEqual("discord_chat", node.metadata["doc_type"])

    def test_only_the_text_goes_into_the_embedding(self):
        from llama_index.core.schema import MetadataMode

        node = store_chat._chat_node(self.item("9", "維護到幾點"))
        self.assertEqual("維護到幾點", node.get_content(metadata_mode=MetadataMode.EMBED))   # 不帶 message_id 那串
        self.assertEqual("discord_chat", node.metadata["doc_type"])                          # metadata 仍在，查詢過濾要用

    def test_new_nodes_carry_guild_id_but_it_stays_out_of_the_embedding(self):
        """之後有第二個伺服器時靠它分；舊列沒有這個鍵、不回填，所以沒給的也要能寫（空白＝目前唯一的伺服器）。"""
        from llama_index.core.schema import MetadataMode

        node = store_chat._chat_node({**self.item("9", "維護到幾點"), "guild_id": "g1"})
        self.assertEqual("g1", node.metadata["guild_id"])
        self.assertEqual("維護到幾點", node.get_content(metadata_mode=MetadataMode.EMBED))
        self.assertEqual("", store_chat._chat_node(self.item("10", "hi")).metadata["guild_id"])


class ChatIndexTimeoutTests(unittest.TestCase):
    """聊天向量庫怎麼建：embedding 用拿著閘門的模式，連線借出前先確認還活著。"""

    def test_chat_memory_embeds_in_gpu_gate_mode(self):
        """寫入時拿著 GPU 閘門：embedding 要短逾時、不重試，不然後端卡住時插話與 /askai 全卡。"""
        saved = store_chat._chat_index_cache
        store_chat._chat_index_cache = None
        self.addCleanup(setattr, store_chat, "_chat_index_cache", saved)
        with patch("llm.client.embedding_client.make_safe_llm_embedding") as make, \
                patch("llama_index.vector_stores.postgres.PGVectorStore.from_params"), \
                patch("llama_index.core.VectorStoreIndex.from_vector_store", return_value=MagicMock()), \
                self.assertLogs(store_chat.logger, "INFO"):
            store_chat._get_chat_index()

        self.assertIs(make.call_args.kwargs["holding_gpu_gate"], True)

    def test_chat_vector_store_checks_the_connection_before_using_it(self):
        saved = store_chat._chat_index_cache
        store_chat._chat_index_cache = None
        self.addCleanup(setattr, store_chat, "_chat_index_cache", saved)
        with patch("llm.client.embedding_client.make_safe_llm_embedding"), \
                patch("llama_index.vector_stores.postgres.PGVectorStore.from_params") as from_params, \
                patch("llama_index.core.VectorStoreIndex.from_vector_store", return_value=MagicMock()), \
                self.assertLogs(store_chat.logger, "INFO"):
            store_chat._get_chat_index()

        # 資料庫關掉閒置連線後，池子裡那條還在；借出前不先確認，下一次寫入必定失敗
        self.assertEqual({"pool_pre_ping": True}, from_params.call_args.kwargs.get("create_engine_kwargs"))


if __name__ == "__main__":
    unittest.main()
