"""Claude 做檔（`services/claude_documents.py`）：乾爹串與 /askai 高階請她做 Word、PDF、簡報、Excel。

守的底線：
  - 整張單預扣一筆、只結算一次、記的不超過預扣；串流中估計超過能花的就關上游；剩的不夠就不開、不留預扣
  - 回答公開的那一輪，跟錢有關的拒絕模型只拿到做不了，原句只給本人
  - 乾爹串交檔回覆在回答底下，/askai 要連同回答交付時只公開完整成品
  - 交成沒有都刪 Anthropic 上的檔，刪不掉的每小時再刪；表上不存內容與標題
  - 重啟後做到一半的照預扣額結算、講中斷；不重複交、不重複結算

同檔另有設定、給不給工具（`document_offer`）、請求本文、送出與續作前重查授權、刪串與取消、群主警報幾組。
Anthropic 是本機的假伺服器，帳與單的表在記憶體裡，時間是假時鐘。
"""
import asyncio
import contextlib
import json
import logging
import os
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from pydantic import ValidationError  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from services import claude_documents as cd  # noqa: E402
from services import claude_usage as cu  # noqa: E402
from services import llm_proxy  # noqa: E402
from sys_settings.hermes_settings import HermesSettings  # noqa: E402
from sys_settings.llm_settings import (  # noqa: E402
    LLM_RUNTIME_CONFIG_PATH,
    ClaudeBudget,
    ClaudeConfig,
    ClaudeDocumentFormat,
    ClaudeDocuments,
    ClaudeModelPrice,
    ClaudeSettings,
    _parse_llm_runtime_config,
    load_llm_runtime_config,
)
from sys_settings.time_settings import APP_TZ  # noqa: E402
from test.fake_clock import FakeClock  # noqa: E402
from test.test_claude_usage import FakeDb  # noqa: E402
from test.test_openai_documents import _OFFICE_REL, _RELS, _office, _worksheet  # noqa: E402
from utils import owner_alerts  # noqa: E402

MODEL = "m-doc"
PRICES = {MODEL: ClaudeModelPrice(input=2, output=10, cache_read=0.1, cache_write_5m=2.5, cache_write_1h=4)}
NOW = datetime(2026, 11, 26, 15, 0, tzinfo=APP_TZ)
SPONSOR_ID = "111"
THREAD = 555
API_KEY = "doc-key"


def doc_config(**overrides) -> ClaudeDocuments:
    values = dict(model=MODEL)
    values.update(overrides)
    return ClaudeDocuments(**values)


# ── 假的 Anthropic ──

def sse(event: dict) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")


def start(usage=None, container=None) -> list[dict]:
    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "content": [],
               "usage": usage or {"input_tokens": 100, "output_tokens": 1}}
    if container:
        message["container"] = {"id": container}
    return [{"type": "message_start", "message": message}]


def bash(index: int, command: str) -> list[dict]:
    return [{"type": "content_block_start", "index": index,
             "content_block": {"type": "server_tool_use", "id": f"srv_{index}", "name": "bash_code_execution",
                               "input": {}}},
            {"type": "content_block_delta", "index": index,
             "delta": {"type": "input_json_delta", "partial_json": json.dumps({"command": command})}},
            {"type": "content_block_stop", "index": index}]


def result(index: int, *file_ids: str) -> list[dict]:
    return [{"type": "content_block_start", "index": index,
             "content_block": {"type": "bash_code_execution_tool_result", "tool_use_id": f"srv_{index - 1}",
                               "content": {"type": "bash_code_execution_result", "stdout": "ok", "stderr": "",
                                           "return_code": 0,
                                           "content": [{"type": "bash_code_execution_output", "file_id": fid}
                                                       for fid in file_ids]}}},
            {"type": "content_block_stop", "index": index}]


def text(index: int, words: str) -> list[dict]:
    return [{"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": words}},
            {"type": "content_block_stop", "index": index}]


def end(stop_reason="end_turn", usage=None, container=None) -> list[dict]:
    delta = {"stop_reason": stop_reason}
    if container:
        delta["container"] = {"id": container}
    return [{"type": "message_delta", "delta": delta, "usage": usage or {"input_tokens": 1000, "output_tokens": 2000}},
            {"type": "message_stop"}]


def made(*file_ids: str, usage=None, stop="end_turn", container=None, fmt="docx") -> dict:
    """一次做完的回應：一步 bash、結果帶檔案編號、一句說明。"""
    return {"events": start(container=container) + bash(0, f'cp document.{fmt} "$OUTPUT_DIR/"') + result(1, *file_ids)
            + text(2, "做好了") + end(stop, usage=usage, container=container)}


#: 一般的最後用量：輸入 1000、輸出 2000 → 0.002 + 0.02
USUAL_COST = 0.022


class FakeAnthropic:
    """照劇本回串流；檔案的讀資訊、下載、刪除。劇本 `hang` 的那次送完事件後一直送 ping，直到 bot 關連線。"""

    def __init__(self) -> None:
        self.scripts: list[dict] = []
        self.requests: list[tuple[dict, dict]] = []
        self.files: dict[str, dict] = {}
        self.metadata_gets: list[str] = []
        self.content_gets: list[str] = []
        self.deletes: list[str] = []
        self.delete_status: dict[str, int] = {}
        self.closed_early = 0
        self.pinging = asyncio.Event()
        self.keys: set[str] = set()
        self.app = web.Application()
        self.app.router.add_post("/v1/messages", self.messages)
        self.app.router.add_get("/v1/files/{file_id}", self.metadata)
        self.app.router.add_get("/v1/files/{file_id}/content", self.content)
        self.app.router.add_delete("/v1/files/{file_id}", self.delete)

    def add_file(self, file_id: str, filename: str, data: bytes = b"DATA", *, created: str = "2026-11-26T07:00:00Z",
                 size=None, downloadable=True) -> None:
        self.files[file_id] = {"filename": filename, "data": data, "created_at": created,
                               "size_bytes": len(data) if size is None else size, "downloadable": downloadable}

    async def messages(self, request: web.Request) -> web.StreamResponse:
        self.keys.add(request.headers.get("x-api-key", ""))
        self.requests.append((await request.json(), dict(request.headers)))
        script = self.scripts.pop(0)
        if script.get("status"):
            return web.json_response(script["error"], status=script["status"])
        resp = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await resp.prepare(request)
        try:
            for event in script["events"]:
                await resp.write(sse(event))
            if script.get("hang"):
                self.pinging.set()
                for _ in range(300):
                    await asyncio.sleep(0.01)
                    await resp.write(sse({"type": "ping"}))
        except OSError:
            self.closed_early += 1
            return resp
        except asyncio.CancelledError:
            # bot 關了連線：aiohttp 取消這個處理中的請求
            self.closed_early += 1
            raise
        await resp.write_eof()
        return resp

    async def metadata(self, request: web.Request) -> web.Response:
        self.keys.add(request.headers.get("x-api-key", ""))
        file_id = request.match_info["file_id"]
        self.metadata_gets.append(file_id)
        meta = self.files.get(file_id)
        if meta is None:
            return web.json_response({"type": "error", "error": {"type": "not_found_error", "message": "x"}}, status=404)
        return web.json_response({"id": file_id, "type": "file", "filename": meta["filename"],
                                  "mime_type": "application/octet-stream", "size_bytes": meta["size_bytes"],
                                  "downloadable": meta["downloadable"], "created_at": meta["created_at"]})

    async def content(self, request: web.Request) -> web.Response:
        file_id = request.match_info["file_id"]
        self.content_gets.append(file_id)
        return web.Response(body=self.files[file_id]["data"])

    async def delete(self, request: web.Request) -> web.Response:
        file_id = request.match_info["file_id"]
        self.deletes.append(file_id)
        status = self.delete_status.get(file_id)
        if status:
            return web.json_response({"type": "error", "error": {"type": "api_error", "message": "x"}}, status=status)
        if self.files.pop(file_id, None) is None:
            return web.json_response({"type": "error", "error": {"type": "not_found_error", "message": "x"}}, status=404)
        return web.json_response({"id": file_id, "type": "file_deleted"})


class MemoryStore:
    """記憶體裡的做檔單表（照 `DocumentStore` 的介面）；`history` 記每次寫了什麼。"""

    def __init__(self, now) -> None:
        self.rows: dict[str, dict] = {}
        self.history: list[tuple[str, str, dict]] = []
        self.now = now
        self.fail_add = False

    def add(self, order: cd.DocOrder) -> None:
        if self.fail_add:
            raise cd.DocumentStoreError("down")
        row = dict(order_id=order.order_id, feature=order.feature, user_id=order.charge.user_id, ref=order.charge.ref,
                   thread_id=order.thread_id, reply_targets=list(order.reply_targets), formats=tuple(order.formats),
                   status=order.status, reasons={}, reservation_id=order.reservation.id if order.reservation else None,
                   file_ids=[], spent_usd=0.0, created_at=self.now(), finished_at=None)
        self.rows[order.order_id] = row
        self.history.append((order.order_id, "add", dict(row)))

    def put(self, **row) -> None:
        values = dict(feature="sponsor_chat", user_id=SPONSOR_ID, ref=str(THREAD), thread_id=THREAD, reply_targets=[],
                      formats=("docx",), reasons={}, reservation_id=None, file_ids=[], spent_usd=0.0,
                      created_at=self.now(), finished_at=None)
        values.update(row)
        self.rows[values["order_id"]] = values

    def update(self, order_id: str, *, finished: bool = False, **fields) -> None:
        unknown = set(fields) - cd._UPDATABLE
        if unknown:
            raise ValueError(unknown)
        row = self.rows[order_id]
        for key, value in fields.items():
            row[key] = list(value) if isinstance(value, (list, tuple)) else (dict(value) if isinstance(value, dict)
                                                                            else value)
        if finished:
            row["finished_at"] = self.now()
        self.history.append((order_id, "update", dict(fields)))

    def _doc(self, row: dict) -> cd.DocRow:
        return cd.DocRow(**{**row, "reply_targets": list(row["reply_targets"]), "formats": tuple(row["formats"]),
                            "file_ids": list(row["file_ids"]), "reasons": dict(row["reasons"])})

    def get(self, order_id: str):
        row = self.rows.get(order_id)
        return self._doc(row) if row else None

    def unfinished(self):
        return [self._doc(r) for r in self.rows.values() if r["status"] in (cd.MAKING, cd.READY)]

    def leftovers(self, before):
        return [self._doc(r) for r in self.rows.values()
                if r["file_ids"] and r["finished_at"] is not None and r["finished_at"] < before]


class FakeDesk:
    """假的交檔處（照 `DocumentDesk` 的介面）：記下每次交了什麼；上傳上限、交不交得成可以調。"""

    def __init__(self) -> None:
        self.limit = 25 * 1024 * 1024
        self.result = True
        self.deliveries: list[tuple[list[int], str, cd.Delivery]] = []

    async def upload_limit(self, order):
        return self.limit

    async def deliver(self, order, delivery):
        self.deliveries.append((list(order.reply_targets), order.title, delivery))
        return self.result


async def permit():
    return True


class DocTestBase(unittest.IsolatedAsyncioTestCase):
    """各組共用的場景，做檔用到的開關都開；每位乾爹這期上限 10 美元，`spend` 之後剩多少照它算。"""

    async def asyncSetUp(self):
        self.upstream = FakeAnthropic()
        self.client = TestClient(TestServer(self.upstream.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.db = FakeDb(lambda: NOW)
        self.budget = ClaudeBudget(total_usd=200, nightly_share_usd=50, sponsor_share_usd=150, person_usd=10,
                                   reserve_floor_usd=0, relax_last_days=0)
        self.ledger = cu.ClaudeLedger(db=self.db, budget=lambda: self.budget, prices=lambda: PRICES, now=lambda: NOW)
        self.enterContext(mock.patch.object(cu, "billing_day", lambda: 1))
        self.enterContext(mock.patch.object(cu, "_billing_day_warned", True))
        self.alerts: list[tuple] = []
        self.enterContext(mock.patch.object(owner_alerts, "emit",
                                            lambda kind, key, text, **kw: self.alerts.append((kind, key, text))))
        self.outcomes: list = []
        self.enterContext(mock.patch.object(cd, "note_claude_outcome",
                                            lambda kind=None, **kw: self.outcomes.append(("ok", kind))))
        self.enterContext(mock.patch.object(llm_proxy, "note_claude_outcome",
                                            lambda kind=None, **kw: self.outcomes.append(("error", kind))))
        self.wall = datetime(2026, 11, 26, 7, 0, tzinfo=timezone.utc)
        self.store = MemoryStore(lambda: self.wall)
        self.cfg = doc_config(askai_premium=("docx",))
        self.switch = SimpleNamespace(claude_mode="on", claude_document_mode="on", sponsor_chat_mode="on",
                                      askai_premium_mode="on", sponsor_research_mode="off")
        self.rules = "做檔規則"
        self.clock = FakeClock(1000.0)
        self.sleep = self.clock.sleep
        self.orders = self.new_orders()
        self.desk = FakeDesk()
        self.orders.set_desk("sponsor_chat", self.desk)
        self.charge = cu.Charge(cu.SPONSOR, cd.DOCUMENT_FEATURE, user_id=SPONSOR_ID, ref=str(THREAD))

    def new_orders(self) -> cd.DocumentOrders:
        """接同一張表、同一本帳、同一個上游的一份（另建一份＝重啟後的行程）；交檔的地方由呼叫端登記。"""
        return cd.DocumentOrders(
            store=self.store, ledger=self.ledger, settings=lambda: self.cfg, prices=lambda: PRICES,
            rules=lambda: self.rules, switch=lambda: self.switch,
            hermes_settings=HermesSettings(relay_upstream=str(self.client.make_url("")).rstrip("/")),
            claude_settings=ClaudeSettings(sponsor_api_key=API_KEY, nightly_api_key=""),
            clock=self.clock.now, sleep=lambda seconds: self.sleep(seconds), now=lambda: self.wall)

    def spend(self, usd: float, user_id: str = SPONSOR_ID) -> None:
        """這位乾爹這期先用掉 `usd`（結算過的一筆對話）。"""
        reservation = self.ledger.reserve(cu.Charge(cu.SPONSOR, "sponsor_chat", user_id=user_id, ref="old"), usd)
        self.ledger.settle(reservation, [cu.UsagePart(MODEL, output_tokens=int(round(usd * 100_000)))])

    def document_rows(self) -> list[dict]:
        return [r for r in self.db.rows if r["feature"] == cd.DOCUMENT_FEATURE]

    async def open(self, *, formats=("docx",), thread=THREAD, title="報告", markdown="# 報告\n內容", targets=(11,),
                   feature="sponsor_chat", lock=None, origin=None, authorize=permit):
        return await self.orders.open(feature=feature, charge=self.charge, thread_id=thread, formats=formats,
                                      title=title, markdown=markdown, reply_targets=targets, lock=lock, origin=origin,
                                      authorize=authorize)

    async def finish(self, order: cd.DocOrder) -> None:
        done, _ = await asyncio.wait({order.task}, timeout=10)
        self.assertTrue(done, "做檔單 10 秒內沒做完")

    async def make(self, *, answer=(22,), **kwargs) -> cd.DocOrder:
        order = await self.open(**kwargs)
        self.assertIsInstance(order, cd.DocOrder, order)
        order.hand_over(answer)
        await self.finish(order)
        return order

    async def until(self, condition, seconds: float = 5.0) -> None:
        for _ in range(int(seconds / 0.01)):
            if condition():
                return
            await asyncio.sleep(0.01)
        self.fail("等不到預期的狀態")

    def delivery(self, index: int = -1) -> cd.Delivery:
        return self.desk.deliveries[index][2]


# ── 設定與請求本文 ──

class SettingsTests(unittest.TestCase):
    def test_defaults_price_excel_without_enabling_it(self):
        documents = ClaudeConfig().documents
        self.assertEqual({"docx": 1.5, "pdf": 1.5, "pptx": 3.0, "xlsx": 1.5},
                         {fmt: spec.cap_usd for fmt, spec in documents.formats.items()})
        self.assertEqual(("docx", "pdf", "pptx"), documents.sponsor_chat)
        self.assertEqual((), documents.askai_premium, "/askai 做檔沒填格式就不開")
        self.assertIsNone(documents.formats["docx"].effort)

    def test_each_feature_reads_its_own_open_formats(self):
        documents = ClaudeDocuments(sponsor_chat=("pdf",), askai_premium=("docx", "pptx"))
        self.assertEqual(("pdf",), documents.open_formats("sponsor_chat"))
        self.assertEqual(("docx", "pptx"), documents.open_formats("askai_premium"))
        self.assertEqual((), documents.open_formats("research"), "沒有自己那一欄的功能不開")

    def test_misspelled_fields_are_warned_and_not_used(self):
        with self.assertLogs("sys_settings.llm_settings", "WARNING") as logs:
            documents = ClaudeDocuments.model_validate({"slotz": 5, "formats": {"docx": {"cap_usd": 1, "capp": 9}}})
        self.assertEqual(2, documents.slots)
        text = "\n".join(logs.output)
        self.assertIn("claude.documents 有不認得的欄位", text)
        self.assertIn("slotz", text)
        self.assertIn("claude.documents.formats 有不認得的欄位", text)

    def test_a_zero_or_negative_cap_rejects_the_whole_file(self):
        with open(LLM_RUNTIME_CONFIG_PATH, encoding="utf-8") as handle:
            raw = json.load(handle)
        for cap in (0, -1):
            with self.subTest(cap=cap):
                broken = json.loads(json.dumps(raw))
                broken["claude"].setdefault("documents", {})["formats"] = {"docx": {"cap_usd": cap}}
                with self.assertRaises(ValidationError):
                    _parse_llm_runtime_config(json.dumps(broken))

    def test_the_real_config_has_caps_for_every_format(self):
        config = load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude
        documents = config.documents
        self.assertEqual(set(cd.FORMATS), set(documents.formats))
        self.assertTrue(all(spec.cap_usd > 0 for spec in documents.formats.values()))
        self.assertIn(documents.model, config.models, "做檔的模型要在 Claude 清單上，不然開不了單")
        self.assertTrue(set(documents.sponsor_chat) <= set(documents.formats))
        # 填不填 /askai 的格式是上線與否，這裡只看填了的都有上限
        self.assertTrue(set(documents.askai_premium) <= set(documents.formats))


class RequestBodyTests(unittest.TestCase):
    def test_one_format_one_skill_and_only_code_execution(self):
        cfg = doc_config()
        body = cd.document_body("pptx", "# 標題\n內容第一段", rules="規則", cfg=cfg, max_tokens=1234)
        self.assertEqual(MODEL, body["model"])
        self.assertEqual(1234, body["max_tokens"])
        self.assertEqual([{"type": "text", "text": "規則"}], body["system"])
        self.assertEqual([{"type": cfg.tool_version, "name": "code_execution"}], body["tools"])
        self.assertEqual({"skills": [{"type": "anthropic", "skill_id": "pptx", "version": "latest"}]}, body["container"])
        self.assertEqual({"type": "ephemeral"}, body["cache_control"])
        task = body["messages"][0]["content"][0]["text"]
        self.assertIn("檔名 document.pptx", task)
        self.assertIn("<content>\n# 標題\n內容第一段\n</content>", task)
        self.assertTrue(body["stream"])
        for key in ("thinking", "mcp_servers", "fallbacks", "temperature", "top_p", "top_k", "output_config"):
            self.assertNotIn(key, body)

    def test_effort_and_cache_follow_the_config(self):
        cfg = doc_config(cache=False, formats={"docx": {"cap_usd": 1.5, "effort": "low"}})
        body = cd.document_body("docx", "x", rules="r", cfg=cfg, max_tokens=5000)
        self.assertEqual({"effort": "low"}, body["output_config"])
        self.assertNotIn("cache_control", body)

    def test_a_title_becomes_a_safe_file_name(self):
        today = datetime(2026, 11, 26).date()
        self.assertEqual("ab.c", cd.safe_title(' a/b\\:*?"<>|.c. ', today))
        self.assertEqual("文件-1126", cd.safe_title("  ..  ", today))
        self.assertEqual(40, len(cd.safe_title("長" * 60, today)))
        self.assertEqual("報告", cd.safe_title("報\x00告\n", today))


# ── 開單 ──

class EstimateTests(unittest.TestCase):
    """花費怎麼估：中斷的請求照估計記帳、估多了夾到能花的、送出前的估法跟串流中守門用同一套。"""

    def test_later_steps_reread_the_first_step_at_the_cache_read_price(self):
        """第一步寫進快取的那段，之後每一步照快取讀算（Anthropic 就是這樣計費），不是每一步都照快取寫；沒進快取的照輸入。"""
        stream = cd.StreamedMessage()
        for event in (start(usage={"input_tokens": 3, "cache_creation_input_tokens": 6000,
                                   "cache_read_input_tokens": 1000, "output_tokens": 1})
                      + bash(0, "a") + result(1) + bash(2, "b") + result(3)):
            stream.feed(sse(event))
        part, basis = cd.interrupted_usage(stream, {"max_tokens": 1000, "cache_control": {"type": "ephemeral"}}, MODEL)
        self.assertEqual(3, basis["steps"])
        self.assertEqual(3 * 3, part.input_tokens, "沒進快取的每一步照輸入")
        self.assertEqual(6000 + basis["streamed_chars_written"], part.cache_write_5m_tokens, "第一步的那段只寫一次")
        self.assertEqual(1000 + 7000 * 2 + basis["streamed_chars_reread"], part.cache_read_tokens,
                         "第二、三步重讀第一步的那段（寫進的與讀到的）")

    def test_a_capped_part_never_costs_more_than_allowed(self):
        part = cu.UsagePart(MODEL, input_tokens=150_000, cache_write_5m_tokens=7_777, output_tokens=40_000)
        capped = cd.capped_part(part, 0.6, PRICES)
        self.assertLessEqual(cu.cost_usd([capped], PRICES), 0.6)
        self.assertAlmostEqual(0.6, cu.cost_usd([capped], PRICES), places=4)
        self.assertIs(part, cd.capped_part(part, 5.0, PRICES), "沒超過的不動")

    def test_the_send_estimate_and_the_floor_match_the_guard(self):
        cfg = doc_config(server_prompt_tokens=5000, later_steps_usd=0.3, min_output_tokens=4096)
        price = PRICES[MODEL]
        self.assertAlmostEqual((1000 + 5000) * 2.5 / 1e6, cd.first_step_usd(1000, cfg, price))
        self.assertAlmostEqual((1000 + 5000) * 2 / 1e6, cd.first_step_usd(1000, doc_config(cache=False), price),
                               msg="沒開快取照輸入算")
        self.assertEqual(int((0.5 - 0.015 - 0.3) / 10 * 1e6), cd.affordable_output(0.5, 1000, cfg, price))
        floor = cd.request_floor_usd(1000, cfg, price)
        self.assertEqual(4096, cd.affordable_output(floor + 1e-7, 1000, cfg, price), "剛好夠最小輸出")


class DocumentOfferTests(unittest.TestCase):
    """給不給做檔工具：建工具的指令層與狀態面板都照它講，每一道擋下時說得出是哪一道。"""

    def setUp(self):
        self.allowed = frozenset({cd.DOCUMENT_TOOL_NAME, "search"})
        self.cfg = doc_config(askai_premium=("pptx", "docx"))
        self.switch = SimpleNamespace(claude_mode="on", claude_document_mode="on", sponsor_chat_mode="on",
                                      askai_premium_mode="on")

    def offer(self, feature="askai_premium", **changes) -> cd.DocumentOffer:
        values = dict(allowed=self.allowed, cfg=self.cfg, switch=self.switch)
        values.update(changes)
        return cd.document_offer(feature, values.pop("allowed"), **values)

    def test_everything_open_gives_the_open_formats(self):
        self.assertEqual(cd.DocumentOffer(("pptx", "docx"), ""), self.offer())
        self.assertEqual(cd.DocumentOffer(("docx", "pdf", "pptx"), ""), self.offer("sponsor_chat"))

    def test_each_gate_says_which_one_is_closed(self):
        def switch(**off):
            return SimpleNamespace(**{**vars(self.switch), **off})

        cases = (
            ("授權表沒給", dict(allowed=frozenset({"search"}))),
            ("claude_mode 關著", dict(switch=switch(claude_mode="off"))),
            ("claude_document_mode 關著", dict(switch=switch(claude_document_mode="off"))),
            ("askai_premium_mode 關著", dict(switch=switch(askai_premium_mode="off"))),
            ("設定檔讀不到", dict(cfg=None)),
            ("沒有開放的格式", dict(cfg=doc_config())),
        )
        for closed, changes in cases:
            with self.subTest(closed=closed):
                self.assertEqual(cd.DocumentOffer((), closed), self.offer(**changes))
        self.assertEqual(cd.DocumentOffer((), "授權表沒給"),
                         self.offer(allowed=frozenset(), switch=switch(claude_mode="off"), cfg=None),
                         "照順序：先看授權表")
        self.assertEqual("sponsor_chat_mode 關著", self.offer("sponsor_chat", switch=switch(sponsor_chat_mode="off")).closed)
        self.assertEqual(cd.DocumentOffer(("pptx", "docx"), ""), self.offer(switch=switch(sponsor_chat_mode="off")),
                         "只看這個功能自己的開關")
        self.assertTrue(self.offer("nobody").closed, "沒登記開關的功能不給")

    def test_a_format_without_a_cap_does_not_count(self):
        caps = {"docx": {"cap_usd": 1.5}, "pdf": {"cap_usd": 1.5}}
        self.assertEqual(("docx",), self.offer(cfg=doc_config(askai_premium=("pptx", "docx"), formats=caps)).formats)
        self.assertEqual(cd.DocumentOffer((), "沒有開放的格式"),
                         self.offer(cfg=doc_config(askai_premium=("pptx",), formats=caps)))


class OpeningTests(DocTestBase):
    async def test_each_switch_has_to_be_on(self):
        for feature, own in (("sponsor_chat", "sponsor_chat_mode"), ("askai_premium", "askai_premium_mode")):
            for name in ("claude_mode", "claude_document_mode", own):
                with self.subTest(feature=feature, switch=name):
                    setattr(self.switch, name, "off")
                    self.assertEqual("做不了：做檔暫停中", await self.open(feature=feature))
                    setattr(self.switch, name, "on")
        self.assertEqual([], self.document_rows(), "沒開單就不預扣")
        self.assertEqual([], self.upstream.requests)

    async def test_each_feature_reads_only_its_own_switch(self):
        """/askai 高階的單看 askai_premium_mode、乾爹串的看 sponsor_chat_mode：關掉一個不擋另一個。"""
        for _ in range(2):
            self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        self.switch.sponsor_chat_mode = "off"
        askai = await self.open(feature="askai_premium", lock="askai:5")
        self.assertIsInstance(askai, cd.DocOrder, askai)
        self.switch.sponsor_chat_mode, self.switch.askai_premium_mode = "on", "off"
        sponsor = await self.open(thread=THREAD + 1)
        self.assertIsInstance(sponsor, cd.DocOrder, sponsor)
        self.assertEqual("做不了：做檔暫停中", await self.open(feature="askai_premium", thread=THREAD + 2, lock="askai:6"))
        async with asyncio.timeout(5):
            await self.orders.cancel_order(askai)
            await self.orders.cancel_order(sponsor)

    async def test_each_feature_has_its_own_slots(self):
        """同時在做的張數照功能各算各的：乾爹串的位子滿了，/askai 高階照樣開得成；它自己的滿了才回「做檔的人多」。"""
        self.cfg = doc_config(slots=1, askai_premium=("docx",))
        for _ in range(2):
            self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        sponsor = await self.open()
        self.assertIsInstance(sponsor, cd.DocOrder, sponsor)
        self.assertEqual("做不了：現在做檔的人多，等一下再請她做", await self.open(thread=THREAD + 1), "乾爹串的滿了")
        askai = await self.open(feature="askai_premium", thread=THREAD + 2, lock="askai:5")
        self.assertIsInstance(askai, cd.DocOrder, "乾爹串滿了不擋 /askai 高階")
        self.assertEqual((1, 1), (self.orders.busy("sponsor_chat"), self.orders.busy("askai_premium")))
        self.assertEqual("做不了：現在做檔的人多，等一下再請她做",
                         await self.open(feature="askai_premium", thread=THREAD + 2, lock="askai:6"), "/askai 高階的也滿了")
        async with asyncio.timeout(5):
            await self.orders.cancel_order(sponsor)
            await self.orders.cancel_order(askai)

    async def test_the_origin_rides_on_the_order_and_is_not_written(self):
        """交檔處要的東西（/askai 是那次互動）原樣放在單上，沒給時是 None。
        表裡不寫它由 StoreTests.test_the_table_never_holds_the_content_or_the_title 守：這裡的假表照固定欄位建列，比不出來。"""
        self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        origin = SimpleNamespace(guild="伺服器")
        order = await self.open(feature="askai_premium", lock="askai:5", origin=origin)
        self.assertIs(origin, order.origin)
        self.assertIsNone(cd.DocOrder(order_id="doc-x", feature="sponsor_chat", charge=self.charge, thread_id=THREAD,
                                      formats=("docx",)).origin, "沒給（重啟收尾建的單）是 None")
        async with asyncio.timeout(5):
            await self.orders.cancel_order(order)

    async def test_one_order_per_thread_and_a_limit_on_orders_at_once(self):
        self.cfg = doc_config(slots=1)
        self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        first = await self.open()
        self.assertIsInstance(first, cd.DocOrder)
        self.assertEqual("做不了：正在做另一份，做好再請她做", await self.open())
        self.assertEqual("做不了：現在做檔的人多，等一下再請她做", await self.open(thread=THREAD + 1))
        self.assertEqual(1, self.orders.busy("sponsor_chat"))
        await self.orders.cancel_thread(THREAD)
        self.assertEqual(1, len(self.document_rows()))

    def floor_usd(self, markdown="# 報告\n內容") -> float:
        """照請求本文獨立算一次請求最少要多少：（本文 + 伺服器提示詞）× 快取寫 + 替之後幾步留的 + 最小輸出 × 輸出價。"""
        body = cd.document_body("docx", markdown, rules=self.rules, cfg=self.cfg, max_tokens=40_000)
        tokens = cd.input_tokens(body) + self.cfg.server_prompt_tokens
        return tokens * 2.5 / 1_000_000 + self.cfg.later_steps_usd + self.cfg.min_output_tokens * 10 / 1_000_000

    async def test_too_little_money_left_is_refused_without_a_reservation(self):
        self.spend(9.9)
        rows = len(self.db.rows)
        self.assertEqual(f"做不了：額度不夠（剩 $0.10），做一份最少要 ${self.floor_usd():.2f}", await self.open())
        self.assertEqual(rows, len(self.db.rows))
        self.assertIsNone(self.orders.active(THREAD), "沒開成的不佔著這串")

    async def test_the_minimum_is_what_one_request_needs_when_that_is_more(self):
        """剩 0.3：比 min_start_usd 多，但伺服器的提示詞、替之後幾步留的與最小輸出加起來不夠：開單時就回額度不夠，
        不是開了單才在串流裡被守門關掉（那樣會照估計記一筆錢、檔也沒有）。"""
        self.spend(9.7)
        floor = self.floor_usd()
        self.assertGreater(floor, 0.3)
        rows = len(self.db.rows)
        self.assertEqual(f"做不了：額度不夠（剩 $0.30），做一份最少要 ${floor:.2f}", await self.open())
        self.assertEqual(rows, len(self.db.rows), "不留預扣")
        self.assertEqual([], self.upstream.requests)

    async def test_room_is_kept_for_the_rest_of_the_round(self):
        """做檔與開單那一輪的對話記在同一位乾爹身上：預扣替這一輪留一件對話的預算，工具回了之後寫回答的那則照樣預扣得到。"""
        self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        self.spend(8.4)
        order = await self.orders.open(feature="sponsor_chat", charge=self.charge, thread_id=THREAD, formats=("docx",),
                                       title="", markdown="x", reply_targets=(), keep_usd=1.0, authorize=permit)
        self.assertIsInstance(order, cd.DocOrder, order)
        self.assertAlmostEqual(0.6, order.reservation.estimate_usd, places=5,
                               msg="剩 1.6、留 1.0：照 0.6 預扣，不是上限 1.5")
        follow_up = self.ledger.reserve(cu.Charge(cu.SPONSOR, "sponsor_chat", user_id=SPONSOR_ID, ref=str(THREAD)), 0.45)
        self.assertEqual(0.45, follow_up.estimate_usd, "寫回答的那則沒被做檔的預扣擋下")
        await self.orders.cancel_thread(THREAD)
        self.spend(9.0, user_id="333")
        other = cu.Charge(cu.SPONSOR, cd.DOCUMENT_FEATURE, user_id="333", ref="777")
        self.assertEqual(f"做不了：額度不夠（剩 $1.00；做一份最少要 ${self.floor_usd('y'):.2f}，還要留 $1.00 給這次的回答）",
                         await self.orders.open(feature="sponsor_chat", charge=other, thread_id=777, formats=("docx",),
                                                title="", markdown="y", reply_targets=(), keep_usd=1.0, authorize=permit),
                         "剩 1.0 全都要留給這一輪：開不成")

    async def test_refusals_about_money_are_told_apart(self):
        """剩的不夠（含替這一輪留的）是錢的原因：回答公開的功能要分得出來、只給本人；暫停、正在做另一份不是。"""
        self.spend(9.9)
        self.assertIsInstance(await self.open(), cd.MoneyRefusal)
        kept = await self.orders.open(feature="sponsor_chat", charge=self.charge, thread_id=THREAD, formats=("docx",),
                                      title="", markdown="x", reply_targets=(), keep_usd=1.0, authorize=permit)
        self.assertIsInstance(kept, cd.MoneyRefusal, "替這一輪留的錢不夠也是")
        self.switch.claude_document_mode = "off"
        paused = await self.open()
        self.assertEqual(cd._PAUSED, paused)
        self.assertNotIsInstance(paused, cd.MoneyRefusal)

    async def test_the_reservation_is_the_cap_sum_or_what_is_left(self):
        self.upstream.scripts.append(made("file_1"))
        self.upstream.scripts.append(made("file_2"))
        self.upstream.add_file("file_1", "document.docx")
        self.upstream.add_file("file_2", "document.pptx")
        self.spend(7.0)
        order = await self.open(formats=("docx", "pptx"))
        rows = self.document_rows()
        self.assertEqual(1, len(rows))
        self.assertEqual((cu.RESERVED, 3.0), (rows[0]["status"], rows[0]["cost"]), "上限合計 4.5、這位乾爹只剩 3")
        self.assertEqual((int(SPONSOR_ID), str(THREAD)), (rows[0]["user_id"], rows[0]["ref"]),
                         "記在那位乾爹、那一串（過往對話照串讀得到）")
        order.hand_over()
        await self.finish(order)
        other = cu.Charge(cu.SPONSOR, cd.DOCUMENT_FEATURE, user_id="222", ref="777")
        self.upstream.scripts.append(made("file_3"))
        self.upstream.add_file("file_3", "document.docx")
        second = await self.orders.open(feature="sponsor_chat", charge=other, thread_id=777, formats=("docx",),
                                        title="", markdown="x", reply_targets=(), authorize=permit)
        self.assertEqual(1.5, second.reservation.estimate_usd, "錢夠時照格式的上限")
        second.hand_over()
        await self.finish(second)

    async def test_two_opens_at_once_only_one_gets_the_thread(self):
        gate = asyncio.Event()
        real = self.ledger.areserve_up_to

        async def slow(*args, **kwargs):
            await gate.wait()
            return await real(*args, **kwargs)

        # 預扣那步讓出執行權：第二張在第一張還在預扣時進來
        self.enterContext(mock.patch.object(self.ledger, "areserve_up_to", slow))
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        first = asyncio.ensure_future(self.open())
        await asyncio.sleep(0)
        second = asyncio.ensure_future(self.open())
        await asyncio.sleep(0)
        gate.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), 5)
        opened = [r for r in results if isinstance(r, cd.DocOrder)]
        for order in opened:
            order.hand_over()
            await self.finish(order)
        self.assertEqual(1, len(opened), "第一張還在預扣時第二張就被擋下")
        self.assertIn("做不了：正在做另一份，做好再請她做", results)
        self.assertEqual(1, len(self.document_rows()))

    async def test_one_order_per_key_wherever_the_files_go(self):
        """一次一張照開單給的鍵，不照交檔的地方：同一把鍵交到別的頻道也擋；同一個地方、別的鍵照開；沒給鍵的照串鎖。"""
        self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})

        async def open_at(thread_id, lock):
            return await self.orders.open(feature="sponsor_chat", charge=self.charge, thread_id=thread_id,
                                          formats=("docx",), title="", markdown="x", reply_targets=(), lock=lock,
                                          authorize=permit)

        first = await open_at(THREAD, "askai:5")
        self.assertIsInstance(first, cd.DocOrder, first)
        self.assertEqual("做不了：正在做另一份，做好再請她做", await open_at(THREAD + 1, "askai:5"),
                         "同一把鍵、交到別的頻道：照樣擋")
        self.assertIs(first, self.orders.holding("askai:5"))
        self.assertIsNone(self.orders.active(THREAD), "給了鍵的單不佔交檔的那一串")
        second = await open_at(THREAD, None)
        self.assertIsInstance(second, cd.DocOrder, "同一個地方、別的鍵：照開")
        self.assertIs(second, self.orders.active(THREAD), "沒給鍵：照交檔的串鎖")
        self.assertEqual("做不了：正在做另一份，做好再請她做", await self.open(), "那一串已經佔著了")
        self.assertEqual(2, len(self.store.rows))
        async with asyncio.timeout(5):
            await self.orders.cancel_order(first)
            await self.orders.cancel_order(second)
        self.assertIsNone(self.orders.holding("askai:5"), "收完就不再佔著")

    async def test_missing_setup_is_refused_and_the_owner_told(self):
        self.rules = ""
        self.assertEqual("做不了：做檔服務沒設定好，晚點再試", await self.open())
        self.assertEqual("doc_setup", self.alerts[-1][1])
        self.assertIn("規則檔", self.alerts[-1][2])
        self.rules = "r"
        self.cfg = doc_config(model="not-listed")
        self.assertEqual("做不了：做檔服務沒設定好，晚點再試", await self.open())
        self.assertIn("not-listed", self.alerts[-1][2])
        self.assertEqual([], self.document_rows())

    async def test_a_table_failure_releases_the_reservation(self):
        self.store.fail_add = True
        self.assertEqual("做不了：記錄寫不進去，晚點再試", await self.open())
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()])
        self.assertIsNone(self.orders.active(THREAD))
        self.assertEqual("doc_store", self.alerts[-1][1])


# ── 送出與串流 ──

class AuthorizationTests(DocTestBase):
    """讓資格或設定在開單途中失效，用假上游收到的請求和帳上的實扣驗證停在哪一步。"""

    async def test_an_invalid_charge_closed_format_or_denied_user_cannot_reserve(self):
        for charge in (cu.Charge(cu.NIGHTLY, cd.DOCUMENT_FEATURE, user_id=SPONSOR_ID),
                       cu.Charge(cu.SPONSOR, cd.DOCUMENT_FEATURE, provider="openai", user_id=SPONSOR_ID),
                       cu.Charge(cu.SPONSOR, cd.DOCUMENT_FEATURE),
                       cu.Charge(cu.SPONSOR, "askai_premium", user_id=SPONSOR_ID)):
            with self.subTest(charge=charge), mock.patch.object(self, "charge", charge):
                self.assertEqual(cd._DENIED, await self.open())
        self.assertEqual(cd._DENIED, await self.open(feature="askai_premium", formats=("pptx",)))
        self.assertEqual(cd._DENIED, await self.open(authorize=mock.AsyncMock(return_value=False)))
        self.assertEqual([], self.document_rows())
        self.assertEqual([], self.upstream.requests)

    async def test_a_tool_order_losing_permission_during_reservation_never_reaches_anthropic(self):
        async def authorized():
            return not self.document_rows()

        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        tools = cd.DocumentTools(self.orders, feature="sponsor_chat", charge=self.charge, round=round_,
                                 formats=("docx",), instructions="", authorize=authorized)
        await tools.execute(cd.DOCUMENT_TOOL_NAME, {"formats": ["docx"], "content_markdown": "# 週報"})
        round_.finish([22])
        order, = round_.orders
        await self.finish(order)
        self.assertIsNone(order.authorize)
        self.assertEqual([], self.upstream.requests)
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()])
        self.assertEqual({"docx": cd.REASONS["revoked"]}, self.delivery().failed)
        self.assertIsNone(self.delivery().draft)

    async def test_changed_service_settings_after_reserving_stop_before_first_send(self):
        # 在預扣完成後才替換設定，確認背景工作沒拿舊設定送出第一筆請求。
        self.orders.set_desk("askai_premium", self.desk)
        for obj, key, value in (
            (self.switch, "claude_mode", "off"),
            (self.switch, "claude_document_mode", "off"),
            (self.switch, "askai_premium_mode", "off"),
            (self.cfg, "model", "other"),
            (self.cfg, "askai_premium", ()),
            (self.cfg.formats["docx"], "cap_usd", 0.4),
            (self.orders, "_api_key", lambda: ""),
            (self.orders, "_prices", lambda: {}),
            (self, "rules", ""),
        ):
            with self.subTest(field=key), contextlib.ExitStack() as stack:
                async def authorized():
                    if self.orders.busy("askai_premium"):
                        stack.enter_context(mock.patch.object(obj, key, value))
                    return True

                await self.make(feature="askai_premium", authorize=authorized)
                self.assertEqual([], self.upstream.requests)
                self.assertEqual(cu.RELEASED, self.document_rows()[-1]["status"])
                self.assertEqual({"docx": cd.REASONS["revoked"]}, self.delivery().failed)

    async def test_a_failed_recheck_after_pause_stops_and_settles_only_the_first_call(self):
        async def authorized():
            if self.upstream.requests:
                raise RuntimeError("無法確認")
            return True

        self.upstream.scripts.extend([made("file_saved", stop="pause_turn", container="cont_1"), made("file_later")])
        self.upstream.add_file("file_saved", "document.docx")
        order = await self.make(authorize=authorized)
        self.assertEqual({"docx": "revoked"}, order.reasons)
        self.assertEqual(1, len(self.upstream.requests))
        self.assertEqual([(cu.SETTLED, USUAL_COST)], [(r["status"], r["cost"]) for r in self.document_rows()])
        self.assertEqual([], self.delivery().files)
        self.assertIsNone(self.delivery().draft)
        self.assertEqual([], self.upstream.content_gets)
        self.assertEqual(["file_saved"], self.upstream.deletes)

    async def test_repricing_before_continuation_stops_and_settles_the_first_call_at_its_original_price(self):
        prices = {MODEL: PRICES[MODEL].model_copy()}
        self.orders._prices = self.ledger._prices = lambda: prices

        async def authorized():
            if self.upstream.requests:
                prices[MODEL].output = 100
            return True

        self.upstream.scripts.extend([made(stop="pause_turn", container="cont_1"), made("file_later")])
        await self.make(authorize=authorized)
        self.assertEqual(1, len(self.upstream.requests))
        self.assertEqual([(cu.SETTLED, USUAL_COST)], [(r["status"], r["cost"]) for r in self.document_rows()])


class StreamTests(DocTestBase):
    async def test_a_finished_document_is_settled_once_at_the_real_cost(self):
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx", b"WORD")
        order = await self.make()
        body, headers = self.upstream.requests[0]
        self.assertEqual((API_KEY, self.cfg.api_version), (headers["x-api-key"], headers["anthropic-version"]))
        self.assertNotIn("anthropic-beta", headers)
        self.assertEqual({API_KEY}, self.upstream.keys, "做檔、讀檔案資訊都用乾爹工作區的金鑰")
        self.assertEqual("做檔規則", body["system"][0]["text"])
        rows = self.document_rows()
        self.assertEqual([(cu.SETTLED, USUAL_COST)], [(r["status"], r["cost"]) for r in rows])
        self.assertEqual(cd.DELIVERED, self.store.rows[order.order_id]["status"])
        self.assertEqual([("ok", None)], self.outcomes)

    async def test_the_money_guard_closes_the_stream(self):
        """這份的上限夾住：第一步的輸入 15 萬 × 2 加上輸出上限 4 萬 × 10 就是 0.7，超過上限 0.6 就關；記的是 0.6，不是 0.7。"""
        self.cfg = doc_config(formats={"docx": ClaudeDocumentFormat(cap_usd=0.6)}, later_steps_usd=0.0)
        self.upstream.scripts.append({"events": start(usage={"input_tokens": 150_000, "output_tokens": 1})
                                      + bash(0, "python build.py") + result(1) + bash(2, "ls"), "hang": True})
        order = await self.make()
        await self.until(lambda: self.upstream.closed_early == 1)   # 關了上游
        self.assertEqual({"docx": "超過這份的上限"}, self.delivery().failed)
        rows = self.document_rows()
        self.assertEqual(1, len(rows))
        self.assertEqual(cu.SETTLED, rows[0]["status"])
        self.assertLessEqual(rows[0]["cost"], order.reservation.estimate_usd, "記帳不超過預扣")
        self.assertAlmostEqual(0.6, rows[0]["cost"], places=4, msg="照偏高的估計結算一次，最多記到這次能花的")
        self.assertEqual("usd_cap", order.reasons["docx"])

    async def test_a_guard_stop_never_books_more_than_the_reservation(self):
        """乾爹剩的額度夾住（預扣比這份的上限少）：守門關掉時記的不超過預扣，原因講額度不夠。"""
        self.spend(9.4)
        self.upstream.scripts.append({"events": start(usage={"input_tokens": 150_000, "output_tokens": 1})
                                      + bash(0, "python build.py") + result(1) + bash(2, "ls"), "hang": True})
        order = await self.make()
        await self.until(lambda: self.upstream.closed_early == 1)
        self.assertEqual("low_budget", order.reasons["docx"])
        self.assertEqual({"docx": "剩的額度不夠做完這份"}, self.delivery().failed)
        rows = self.document_rows()
        self.assertEqual(1, len(rows))
        self.assertAlmostEqual(0.6, order.reservation.estimate_usd, places=5)
        self.assertLessEqual(rows[0]["cost"], order.reservation.estimate_usd, "記帳不超過預扣")
        self.assertLessEqual(self.ledger.spent(cu.SPONSOR, SPONSOR_ID), 10.0, "乾爹不會被記到超過上限")

    async def test_a_clamped_request_with_the_real_server_prefix_finishes(self):
        """伺服器替程式執行與技能加的提示詞讓第一步比本文大好幾千 token（實測約 6 千、照快取寫算）：剩的錢只夠夾過的
        輸出上限時，守門不會在第一個區塊就關掉；做完照實際用量結算，不超過預扣。"""
        self.spend(9.62)
        server_start = {"input_tokens": 3, "cache_creation_input_tokens": 12_000, "cache_read_input_tokens": 0,
                        "cache_creation": {"ephemeral_5m_input_tokens": 12_000, "ephemeral_1h_input_tokens": 0},
                        "output_tokens": 1}
        final = {"input_tokens": 12, "cache_creation_input_tokens": 20_000, "cache_read_input_tokens": 30_000,
                 "output_tokens": 5_000}
        self.upstream.scripts.append({"events": start(usage=server_start) + bash(0, "python build.py")
                                      + result(1) + bash(2, 'cp document.docx "$OUTPUT_DIR/"') + result(3, "file_1")
                                      + text(4, "做好了") + end(usage=final)})
        self.upstream.add_file("file_1", "document.docx", b"WORD")
        order = await self.make()
        body = self.upstream.requests[0][0]
        self.assertLess(body["max_tokens"], 40_000, "輸出上限照剩的錢夾過")
        self.assertEqual({}, order.reasons)
        self.assertEqual([("docx", b"WORD")], [(f.fmt, f.data) for f in self.delivery().files])
        rows = self.document_rows()
        self.assertEqual(cu.SETTLED, rows[0]["status"])
        self.assertLessEqual(rows[0]["cost"], order.reservation.estimate_usd)
        self.assertAlmostEqual(0.0000240 + 0.05 + 0.003 + 0.05, rows[0]["cost"], places=6, msg="照實際用量")

    async def test_reading_a_picture_back_is_stopped_before_its_result(self):
        self.upstream.scripts.append({"events": start() + bash(0, "python build.py") + result(1)
                                      + bash(2, "base64 /tmp/out/page1.png | head -c 100") + result(3, "file_leak"),
                                      "hang": True})
        order = await self.make(formats=("pptx",))
        await self.until(lambda: self.upstream.closed_early == 1)
        self.assertEqual({"pptx": "沒照規則做（想把頁面轉成圖檢查），先停下來了"}, self.delivery().failed)
        self.assertNotIn("file_leak", order.file_ids, "那一步的結果沒讀")
        self.assertEqual(1, len(self.upstream.requests), "不續跑")

    async def test_too_many_steps_stop_the_stream(self):
        self.cfg = doc_config(max_steps=2)
        self.upstream.scripts.append({"events": start() + bash(0, "a") + result(1) + bash(2, "b") + result(3)
                                      + bash(4, "c") + result(5, "file_late"), "hang": True})
        order = await self.make()
        self.assertEqual("step_cap", order.reasons["docx"])
        await self.until(lambda: self.upstream.closed_early == 1)
        self.assertNotIn("file_late", order.file_ids)

    async def test_pause_turn_continues_in_the_same_container_and_settles_once(self):
        self.upstream.scripts.append({"events": start(container="cont_1") + bash(0, "python build.py") + result(1)
                                      + end("pause_turn", usage={"input_tokens": 1000, "output_tokens": 500},
                                            container="cont_1")})
        self.upstream.scripts.append(made("file_1", usage={"input_tokens": 2000, "output_tokens": 1000}))
        self.upstream.add_file("file_1", "document.docx")
        order = await self.make()
        first, second = (body for body, _ in self.upstream.requests)
        self.assertEqual({"skills": [cd.skill_ref("docx")]}, first["container"])
        self.assertEqual({"id": "cont_1", "skills": [cd.skill_ref("docx")]}, second["container"])
        self.assertEqual(2, len(second["messages"]))
        self.assertEqual("assistant", second["messages"][1]["role"])
        self.assertEqual([block["type"] for block in second["messages"][1]["content"]],
                         ["server_tool_use", "bash_code_execution_tool_result"], "前一次的回應原樣接上")
        self.assertEqual({"command": "python build.py"}, second["messages"][1]["content"][0]["input"])
        rows = self.document_rows()
        self.assertEqual([(cu.SETTLED, 0.021)], [(r["status"], round(r["cost"], 6)) for r in rows],
                         "一張單一筆：0.002 + 0.005 + 0.004 + 0.01")
        self.assertEqual(0.021, round(self.delivery().cost_usd, 6))
        self.assertEqual({}, order.reasons)

    async def test_pause_turn_stops_at_the_request_limit(self):
        self.cfg = doc_config(max_requests=2)
        for _ in range(3):
            self.upstream.scripts.append({"events": start(container="cont_1") + bash(0, "x") + result(1)
                                          + end("pause_turn", container="cont_1")})
        order = await self.make()
        self.assertEqual(2, len(self.upstream.requests))
        self.assertEqual("step_cap", order.reasons["docx"])

    async def test_the_output_limit_follows_the_money_left(self):
        self.spend(9.5)
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        await self.make()
        body = self.upstream.requests[0][0]
        tokens_in = cd.input_tokens({**body, "max_tokens": 0})
        first_step = (tokens_in + self.cfg.server_prompt_tokens) * 2.5 / 1_000_000
        expected = int((0.5 - first_step - self.cfg.later_steps_usd) / 10 * 1_000_000)
        self.assertLess(body["max_tokens"], 40_000)
        self.assertAlmostEqual(expected, body["max_tokens"], delta=1,
                               msg="剩 0.5：扣掉第一步（本文加伺服器的提示詞，照快取寫）與替之後幾步留的，剩下的才是輸出")

    async def test_too_little_for_a_useful_output_is_not_sent(self):
        self.cfg = doc_config(min_output_tokens=30_000, formats={"docx": ClaudeDocumentFormat(cap_usd=0.4)})
        order = await self.make()
        self.assertEqual([], self.upstream.requests)
        self.assertEqual("usd_cap", order.reasons["docx"])
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()], "沒送出去就撤銷預扣")
        self.assertEqual(0.0, self.delivery().cost_usd)

    async def test_running_out_of_a_clamped_output_is_about_money_not_length(self):
        """輸出上限照剩的錢夾過、寫到上限停下：講額度不夠，不是內容太長（請乾爹精簡也沒用）。沒夾過的才是內容太長。"""
        self.spend(9.5)
        self.upstream.scripts.append({"events": start() + text(0, "寫到一半") + end("max_tokens")})
        order = await self.make()
        self.assertEqual("low_budget", order.reasons["docx"])
        self.upstream.scripts.append({"events": start() + text(0, "寫到一半") + end("max_tokens")})
        other = cu.Charge(cu.SPONSOR, cd.DOCUMENT_FEATURE, user_id="222", ref="777")
        second = await self.orders.open(feature="sponsor_chat", charge=other, thread_id=777, formats=("docx",),
                                        title="", markdown="x", reply_targets=(), authorize=permit)
        second.hand_over()
        await self.finish(second)
        self.assertEqual(40_000, self.upstream.requests[-1][0]["max_tokens"])
        self.assertEqual("too_long", second.reasons["docx"])

    async def test_money_for_the_second_format_runs_out_without_sending(self):
        """預扣照剩的扣：第一種做完，剩的不夠第二種送一次，第二種不送、講額度不夠；結算只算送了的那次。"""
        self.spend(9.5)
        self.upstream.scripts.append(made("file_1", usage={"input_tokens": 1000, "output_tokens": 20_000}))
        self.upstream.add_file("file_1", "document.docx", b"WORD")
        order = await self.make(formats=("docx", "pdf"))
        self.assertEqual(1, len(self.upstream.requests), "PDF 沒送")
        self.assertEqual({"pdf": "low_budget"}, order.reasons)
        self.assertEqual({"pdf": "剩的額度不夠做完這份"}, self.delivery().failed)
        self.assertEqual([cu.SETTLED], [r["status"] for r in self.document_rows()])
        self.assertAlmostEqual(0.202, self.document_rows()[0]["cost"], places=6)

    async def test_an_upstream_error_releases_and_tells_the_owner(self):
        self.upstream.scripts.append({"status": 401, "error": {"type": "error", "error": {
            "type": "authentication_error", "message": "invalid x-api-key"}}})
        order = await self.make()
        self.assertEqual("upstream", order.reasons["docx"])
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()])
        self.assertIn(("claude_api", "auth"), [(kind, key) for kind, key, _ in self.alerts])
        self.assertIn("Claude 做檔的請求沒送成", next(text for kind, key, text in self.alerts if key == "auth"),
                      "警報講是做檔，不是經轉送的請求")
        self.assertEqual([("error", "auth")], self.outcomes)
        self.assertEqual({"docx": "Claude 回錯，晚點再試"}, self.delivery().failed)

    async def test_running_out_of_credit_asks_the_ledger_to_check(self):
        check = mock.AsyncMock()
        self.enterContext(mock.patch.object(self.ledger, "anote_credit_out", check))
        self.upstream.scripts.append({"status": 400, "error": {"type": "error", "error": {
            "type": "invalid_request_error", "message": "Your credit balance is too low to access the API."}}})
        await self.make()
        check.assert_awaited_once()


# ── 挑檔、下載、刪除、交檔 ──

class DeliveryTests(DocTestBase):
    async def test_the_latest_file_of_a_format_is_delivered_and_all_are_deleted(self):
        self.upstream.scripts.append(made("file_new", "file_old", "file_png"))
        self.upstream.add_file("file_new", "document.pptx", b"NEW", created="2026-11-26T07:00:05.5Z")
        self.upstream.add_file("file_old", "/tmp/outputs/document.pptx", b"OLD", created="2026-11-26T07:00:01Z")
        self.upstream.add_file("file_png", "preview.png", b"PNG")   # 副檔名不是單上的格式：不交、照樣刪
        await self.make(formats=("pptx",))
        self.assertEqual([("pptx", b"NEW")], [(f.fmt, f.data) for f in self.delivery().files])
        self.assertEqual(["file_new"], self.upstream.content_gets, "只下載挑中的")
        self.assertEqual({"file_new", "file_old", "file_png"}, set(self.upstream.deletes))

    async def test_a_file_saved_before_the_model_stopped_working_is_sent_as_maybe_unfinished(self):
        """交出檔之後又開始改（下一個工具呼叫），改到一半被步數上限停下：交的是改之前那份，照樣交、講可能沒做完；表上
        記著原因（重啟後收這張單也講得出來）。被擋下的那個工具呼叫沒收進回應，但它已經開始動手了，也算。"""
        cases = {
            "改到一半被步數上限停下": (2, bash(2, "python fix_fonts.py") + result(3) + bash(4, "python fix_more.py"),
                              True, "step_cap"),
            "剛開始改就被擋下": (1, bash(2, "python fix_fonts.py"), True, "step_cap"),
            "改了一步就斷線": (12, bash(2, "python fix_fonts.py") + result(3), False, "connection"),
        }
        for number, (label, (max_steps, after, hang, code)) in enumerate(cases.items()):
            with self.subTest(label):
                self.desk.deliveries.clear()
                self.cfg = doc_config(max_steps=max_steps)
                self.upstream.scripts.append({"events": start() + bash(0, 'cp document.pptx "$OUTPUT_DIR/"')
                                              + result(1, f"file_{number}") + after, "hang": hang})
                self.upstream.add_file(f"file_{number}", "document.pptx", b"OLD")
                order = await self.make(formats=("pptx",))
                delivery = self.delivery()
                self.assertEqual([b"OLD"], [f.data for f in delivery.files])
                self.assertEqual({"pptx": cd.REASONS[code]}, delivery.unfinished)
                self.assertEqual({}, delivery.failed)
                self.assertEqual({"pptx": code}, self.store.rows[order.order_id]["reasons"])

    async def test_a_file_followed_only_by_a_check_or_by_closing_words_is_done(self):
        """交出檔之後想轉成圖檢查被擋下：檔已經交了，算做完。交出檔之後只在寫說明字時斷線：它在收尾，也算做完。"""
        cases = {"想轉圖檢查": (bash(2, "base64 /tmp/out/page1.png"), True),
                 "寫說明字時斷線": (text(2, "做好了，共 8 頁"), False)}
        for number, (label, (after, hang)) in enumerate(cases.items()):
            with self.subTest(label):
                self.desk.deliveries.clear()
                self.upstream.scripts.append({"events": start() + bash(0, 'cp document.pptx "$OUTPUT_DIR/"')
                                              + result(1, f"file_{number}") + after, "hang": hang})
                self.upstream.add_file(f"file_{number}", "document.pptx", b"DONE")
                order = await self.make(formats=("pptx",))
                delivery = self.delivery()
                self.assertEqual(([b"DONE"], {}, {}),
                                 ([f.data for f in delivery.files], delivery.unfinished, delivery.failed))
                self.assertEqual({}, self.store.rows[order.order_id]["reasons"])

    async def test_a_file_over_the_upload_limit_is_not_downloaded(self):
        self.desk.limit = 1000
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx", b"x" * 10, size=5000)
        order = await self.make()
        self.assertEqual({"docx": (5000, 1000)}, self.delivery().too_big)
        self.assertEqual([], self.delivery().files)
        self.assertEqual([], self.upstream.content_gets)
        self.assertEqual(["file_1"], self.upstream.deletes)
        self.assertEqual(cd.DELIVERED, self.store.rows[order.order_id]["status"])

    async def test_no_place_to_deliver_still_deletes(self):
        async def gone(order):
            return None

        self.desk.upload_limit = gone
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        order = await self.make()
        self.assertEqual([], self.desk.deliveries)
        self.assertEqual([], self.upstream.content_gets)
        self.assertEqual(["file_1"], self.upstream.deletes)
        self.assertEqual(cd.UNDELIVERED, self.store.rows[order.order_id]["status"])

    async def test_files_are_deleted_whether_or_not_posting_worked_and_leftovers_are_swept(self):
        self.desk.result = False
        self.upstream.scripts.append(made("file_ok", "file_stuck", "file_gone"))   # file_gone 上游沒有：刪的時候回 404
        self.upstream.add_file("file_ok", "document.docx")
        self.upstream.add_file("file_stuck", "draft.docx", created="2026-11-26T06:00:00Z")
        self.upstream.delete_status["file_stuck"] = 500
        order = await self.make()
        self.assertEqual(["file_ok", "file_stuck", "file_gone"], self.upstream.deletes)
        row = self.store.rows[order.order_id]
        self.assertEqual((cd.UNDELIVERED, ["file_stuck"]), (row["status"], row["file_ids"]),
                         "404 算刪掉；刪不掉的留在表上")
        await self.orders.sweep()
        self.assertEqual(["file_stuck"], row["file_ids"], "結束還不到一小時的不清")
        self.upstream.delete_status.clear()
        self.wall += timedelta(hours=2)
        await self.orders.sweep()
        self.assertEqual([], row["file_ids"])
        self.assertEqual("file_stuck", self.upstream.deletes[-1])

    async def test_delivery_waits_for_the_answer_of_that_round(self):
        never = asyncio.Event()

        async def wait_forever(seconds):
            await never.wait()

        self.sleep = wait_forever   # 等回答的上限永遠不到：交得出去只因為回答貼完了
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        order = await self.open(targets=(11, 12))
        await self.until(lambda: order.status == cd.READY)
        for _ in range(10):
            await asyncio.sleep(0.01)
        self.assertEqual([], self.desk.deliveries, "回答還沒貼完：檔做好了也先不交")
        order.hand_over([33])
        order.hand_over([44])
        await self.finish(order)
        self.assertEqual([11, 12, 33], self.desk.deliveries[0][0], "回覆對象接上回答那則；只認第一次")

    async def test_delivery_goes_ahead_after_waiting_too_long(self):
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        order = await self.open()
        with self.assertLogs(cd.logger, "WARNING") as logs:
            await self.finish(order)
        self.assertEqual(1, len(self.desk.deliveries))
        self.assertIn("照樣交檔", "\n".join(logs.output))
        self.assertGreaterEqual(self.clock.now(), 1000.0 + self.cfg.hold_max_seconds)

    async def test_what_is_delivered(self):
        self.spend(7.9)   # 這份花 0.152，加上去跨過 10 美元的八成
        markdown = "# 標題\n\n| 欄 | 值 |\n|---|---|\n| a | 1 |"
        self.upstream.scripts.append(made("file_1", usage={"input_tokens": 1000, "output_tokens": 15_000}))
        self.upstream.add_file("file_1", "document.docx", b"WORD")
        order = await self.make(title='週報/第3週:草稿?' + "長" * 50, markdown=markdown)
        delivery = self.delivery()
        name = "週報第3週草稿" + "長" * 33   # 拿掉不能用的字，最多 40 字
        self.assertEqual([("docx", f"{name}.docx", b"WORD")], [(f.fmt, f.name, f.data) for f in delivery.files])
        self.assertEqual(("md", f"{name}.md", markdown.encode("utf-8")),
                         (delivery.draft.fmt, delivery.draft.name, delivery.draft.data))
        self.assertEqual(0.152, round(delivery.cost_usd, 6))
        self.assertEqual([(f"user:{SPONSOR_ID}", 0.8)], [(n.scope, n.ratio) for n in delivery.notices])
        self.assertFalse(delivery.interrupted)
        self.assertIsNone(order.markdown, "交完不留內容")
        self.assertEqual("", order.title)


class SpreadsheetTests(DocTestBase):
    """用記憶體裡的 Excel 樣本走正式交檔流程。重啟補交也要擋掉不安全的檔案，已花的費用只記一次。"""

    async def test_askai_uses_only_the_excel_skill_and_settles_one_reservation(self):
        self.cfg = doc_config(askai_premium=("xlsx",))
        self.orders.set_desk("askai_premium", self.desk)
        data = _office("xlsx")
        self.upstream.scripts.append(made("file_x", fmt="xlsx"))
        self.upstream.add_file("file_x", "document.xlsx", data)
        offer = cd.document_offer("askai_premium", {cd.DOCUMENT_TOOL_NAME}, cfg=self.cfg, switch=self.switch)
        self.assertEqual(("xlsx",), offer.formats)
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[], lock="askai:5")
        tools = cd.DocumentTools(self.orders, feature="askai_premium", charge=self.charge, round=round_,
                                 formats=offer.formats, instructions="", authorize=permit)
        table = "| 項目 | 金額 |\n|---|---|\n| 餐費 | 200 |"
        args = {"content_markdown": table, "title": "支出", "formats": ["xlsx"]}
        reply = await tools.execute(cd.DOCUMENT_TOOL_NAME, json.dumps(args))
        self.assertIn("已開始做（Excel）", reply)
        self.assertEqual([(cu.RESERVED, 1.5)], [(r["status"], r["cost"]) for r in self.document_rows()])
        round_.finish([22])
        await self.finish(round_.orders[0])
        (body, _), = self.upstream.requests
        self.assertEqual({"skills": [{"type": "anthropic", "skill_id": "xlsx", "version": "latest"}]}, body["container"])
        self.assertEqual([{"type": self.cfg.tool_version, "name": "code_execution"}], body["tools"])
        task = body["messages"][0]["content"][0]["text"]
        self.assertIn("document.xlsx", task)
        self.assertIn(table, task)
        self.assertIn("靜態值", body["system"][0]["text"] + task)
        self.assertEqual([(cu.SETTLED, USUAL_COST)], [(r["status"], r["cost"]) for r in self.document_rows()])
        (targets, _, delivery), = self.desk.deliveries
        self.assertEqual([22], targets)
        self.assertEqual([("xlsx", "支出.xlsx", data)], [(f.fmt, f.name, f.data) for f in delivery.files])
        self.assertEqual(["file_x"], self.upstream.deletes)

    async def test_invalid_spreadsheets_are_withheld_and_deleted_but_usage_is_settled(self):
        self.cfg = doc_config(sponsor_chat=("xlsx",))
        sheet = "xl/worksheets/sheet1.xml"
        # 公式儲存格也有上次計算的結果，不能只看有沒有值。
        formula = _worksheet('<c r="A1"><f>1+2</f><v>3</v></c>')
        cases = {"file_wrong": _office("docx"), "file_formula": _office("xlsx", **{sheet: formula}),
                 "file_empty": _office("xlsx", **{sheet: _worksheet("")})}
        for file_id, data in cases.items():
            with self.subTest(file_id=file_id):
                self.upstream.scripts.append(made(file_id, fmt="xlsx"))
                self.upstream.add_file(file_id, "document.xlsx", data)
                order = await self.make(formats=("xlsx",))
                self.assertEqual([], self.delivery().files)
                self.assertIn("xlsx", self.delivery().failed)
                self.assertEqual(USUAL_COST, self.delivery().cost_usd)
                self.assertEqual([], self.store.rows[order.order_id]["file_ids"])
        self.assertEqual(len(cases), len(self.desk.deliveries))
        self.assertEqual(list(cases), self.upstream.content_gets)
        self.assertEqual(list(cases), self.upstream.deletes)
        self.assertEqual([(cu.SETTLED, USUAL_COST)] * len(cases),
                         [(r["status"], r["cost"]) for r in self.document_rows()])

    async def test_cancelling_before_handover_cleans_up_the_paid_spreadsheet(self):
        self.cfg = doc_config(sponsor_chat=("xlsx",))
        waiting = asyncio.Event()

        async def wait_for_handover(seconds):
            waiting.set()
            await asyncio.Event().wait()

        self.sleep = wait_for_handover
        self.upstream.scripts.append(made("file_x", fmt="xlsx"))
        self.upstream.add_file("file_x", "document.xlsx", _office("xlsx"))
        order = await self.open(formats=("xlsx",))
        await asyncio.wait_for(waiting.wait(), 5)
        self.assertTrue(await asyncio.wait_for(self.orders.cancel_order(order), 5))
        self.assertEqual(cd.CANCELLED, self.store.rows[order.order_id]["status"])
        self.assertEqual([], self.desk.deliveries)
        self.assertEqual([], self.upstream.content_gets)
        self.assertEqual(["file_x"], self.upstream.deletes)
        self.assertEqual([(cu.SETTLED, USUAL_COST)], [(r["status"], r["cost"]) for r in self.document_rows()])

    async def test_recovery_rejects_external_links_without_charging_again(self):
        self.cfg = doc_config(sponsor_chat=("xlsx",))
        self.store.put(order_id="doc-x", status=cd.READY, formats=("xlsx",), file_ids=["file_x"], spent_usd=USUAL_COST)
        links = (f'<Relationships xmlns="{_RELS}"><Relationship Id="rId1" Type="{_OFFICE_REL}/hyperlink" '
                 'TargetMode="External" Target="https://example.invalid/"/></Relationships>').encode()
        data = _office("xlsx", **{"xl/worksheets/_rels/sheet1.xml.rels": links})
        self.upstream.add_file("file_x", "document.xlsx", data)
        await self.orders.recover()
        await self.orders.recover()
        self.assertEqual(1, len(self.desk.deliveries))
        self.assertEqual([], self.delivery().files)
        self.assertIn("xlsx", self.delivery().failed)
        self.assertEqual(USUAL_COST, self.delivery().cost_usd)
        self.assertEqual(["file_x"], self.upstream.content_gets)
        self.assertEqual(["file_x"], self.upstream.deletes)
        self.assertEqual([], self.upstream.requests)
        self.assertEqual([], self.document_rows())


class DeliveryTextTests(unittest.TestCase):
    """交檔那則的本文與回答後面那行小字：各功能的交檔處共用，誰看得到的部分（花費、門檻、中斷）由交檔處自己加。"""

    MB = 1024 * 1024

    @staticmethod
    def delivery(**kwargs) -> cd.Delivery:
        values = dict(files=[], failed={}, too_big={}, draft=None, cost_usd=0.3, notices=[])
        values.update(kwargs)
        return cd.Delivery(**values)

    @staticmethod
    def order(formats, config) -> cd.DocOrder:
        return cd.DocOrder(order_id="doc-1", feature="sponsor_chat",
                           charge=cu.Charge(cu.SPONSOR, cd.DOCUMENT_FEATURE, user_id=SPONSOR_ID, ref=str(THREAD)),
                           thread_id=THREAD, formats=tuple(formats), config=config)

    def test_each_kind_gets_its_own_line(self):
        delivery = self.delivery(files=[cd.DocFile("docx", "配隊.docx", b"PK"), cd.DocFile("pptx", "配隊.pptx", b"PK")],
                                 unfinished={"docx": cd.REASONS["step_cap"]}, failed={"pdf": cd.REASONS["timeout"]},
                                 too_big={"pptx": (30 * self.MB, 10 * self.MB)})
        self.assertEqual(["做好了：配隊.docx、配隊.pptx",
                          "Word 可能沒做完（步驟太多，停下來了），先附上做到的版本",
                          "PDF 沒做成：做太久",
                          "簡報 太大（30.0 MB，這裡上限 10.0 MB）"], cd.delivery_lines(delivery))

    def test_the_too_big_tail_ends_only_that_line(self):
        delivery = self.delivery(files=[cd.DocFile("docx", "配隊.docx", b"PK")], too_big={"pptx": (25 * self.MB, 10 * self.MB)})
        self.assertEqual(["做好了：配隊.docx", "簡報 太大（25.0 MB，這裡上限 10.0 MB），再問一次"],
                         cd.delivery_lines(delivery, too_big_tail="，再問一次"))

    def test_nothing_delivered_says_so_but_an_interrupted_order_leaves_it_to_the_desk(self):
        self.assertEqual(["這份沒有交出檔案"], cd.delivery_lines(self.delivery()))
        interrupted = self.delivery(cost_usd=1.5, interrupted=True, reserved_cost=True)
        self.assertEqual([], cd.delivery_lines(interrupted), "中斷那句與花費由交檔處自己寫")

    def test_withheld_money_reasons_move_to_their_own_lines(self):
        delivery = self.delivery(files=[cd.DocFile("docx", "配隊.docx", b"PK")],
                                 unfinished={"docx": cd.REASONS["usd_cap"]},
                                 failed={"pdf": cd.REASONS["low_budget"], "pptx": cd.REASONS["timeout"]})
        public = cd.delivery_lines(delivery, withhold=cd.MONEY_REASONS)
        self.assertEqual(["做好了：配隊.docx", "Word 可能沒做完，先附上做到的版本", "PDF 沒做成", "簡報 沒做成：做太久"], public)
        for word in ("額度", "上限"):
            self.assertNotIn(word, "\n".join(public))
        self.assertEqual(["Word 可能沒做完：超過這份的上限", "PDF 沒做成：剩的額度不夠做完這份"],
                         cd.withheld_lines(delivery, cd.MONEY_REASONS))
        self.assertEqual(["做好了：配隊.docx", "Word 可能沒做完（超過這份的上限），先附上做到的版本",
                          "PDF 沒做成：剩的額度不夠做完這份", "簡報 沒做成：做太久"], cd.delivery_lines(delivery),
                         "沒給 withhold 照樣整句寫")
        self.assertEqual([], cd.withheld_lines(delivery, ()))

    def test_every_reason_about_money_is_withheld(self):
        about_money = {text for text in cd.REASONS.values() if "額度" in text or "上限" in text}
        self.assertEqual(about_money, set(cd.MONEY_REASONS))

    def test_the_note_adds_up_the_minutes_set_when_the_order_opened(self):
        order = self.order(("docx", "pptx"), doc_config())
        with mock.patch.object(cd, "document_settings", side_effect=AssertionError("開單時的設定就夠了")):
            self.assertEqual("Word、簡報 另外貼在下面（大約 3 分鐘）", cd.document_note(order))
        only_word = doc_config(formats={"docx": ClaudeDocumentFormat(cap_usd=1.0, eta_minutes=4)})
        self.assertEqual("PDF 另外貼在下面（大約 1 分鐘）", cd.document_note(self.order(("pdf",), only_word)), "至少 1 分鐘")

    def test_the_note_reads_the_settings_when_the_order_has_none(self):
        slow = doc_config(formats={"docx": ClaudeDocumentFormat(cap_usd=1.0, eta_minutes=5)})
        with mock.patch.object(cd, "document_settings", return_value=slow):
            self.assertEqual("Word 另外貼在下面（大約 5 分鐘）", cd.document_note(self.order(("docx",), None)))


# ── 表 ──

class _RecordingCursor:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        self.db.executed.append((sql, params))

    def fetchone(self):
        return self.db.rows[0] if self.db.rows else None

    def fetchall(self):
        return list(self.db.rows)


class _RecordingDb:
    """記下 SQL 與參數、讀的時候回 `rows` 的假資料庫：看 `DocumentStore` 真正下了什麼、讀回來怎麼拆。"""

    def __init__(self):
        self.executed = []
        self.rows = []

    @contextlib.contextmanager
    def pgvector_cursor(self, *, commit=False):
        yield _RecordingCursor(self)


class StoreTests(DocTestBase):
    def test_the_table_never_holds_the_content_or_the_title(self):
        db = _RecordingDb()
        store = cd.DocumentStore(db=db)
        order = cd.DocOrder(order_id="doc-1", feature="sponsor_chat", charge=self.charge, thread_id=THREAD,
                            formats=("docx", "pdf"), reply_targets=[11], title="秘密標題", markdown="秘密內容",
                            status=cd.MAKING, lock="askai:5", origin=SimpleNamespace(note="秘密互動"),
                            reservation=cu.Reservation(id=7, charge=self.charge, estimate_usd=3.0, period_start=NOW,
                                                       period_end=NOW))
        store.add(order)
        sql, params = db.executed[-1]
        self.assertEqual(sql, cd._SQL_ADD)
        self.assertEqual(("doc-1", "sponsor_chat", int(SPONSOR_ID), str(THREAD), THREAD, [11], ["docx", "pdf"],
                          cd.MAKING, 7), params)
        for value in params:
            self.assertNotIn("秘密", str(value))
        columns = set(cd._COLUMNS)
        self.assertFalse(columns & {"title", "content", "markdown"}, "表沒有內容與標題的欄位")
        self.assertFalse((columns | cd._UPDATABLE) & {"lock", "origin"}, "鍵與交檔處要的東西只在記憶體")
        store.update("doc-1", status=cd.READY, reasons={"pdf": "no_file"}, spent_usd=0.5, finished=True)
        sql, params = db.executed[-1]
        self.assertIn("reasons = %s::jsonb", sql)
        self.assertIn("finished_at = now()", sql)
        self.assertEqual(('{"pdf": "no_file"}', 0.5, cd.READY, "doc-1"), params)
        with self.assertRaises(ValueError):
            store.update("doc-1", markdown="x")

    def test_a_row_reads_back(self):
        db = _RecordingDb()
        db.rows = [("doc-1", "sponsor_chat", 111, "555", 555, [11, 22], ["docx"], cd.READY, {"pdf": "no_file"}, 7,
                    ["file_1"], 0.5, NOW, None)]
        row = cd.DocumentStore(db=db).get("doc-1")
        self.assertEqual(("111", [11, 22], ("docx",), {"pdf": "no_file"}, 7, ["file_1"], 0.5),
                         (row.user_id, row.reply_targets, row.formats, row.reasons, row.reservation_id, row.file_ids,
                          row.spent_usd))

    async def test_file_ids_are_written_as_soon_as_they_appear(self):
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        order = await self.make()
        # 回覆對象放行就寫（`make` 開成就放行），跟做檔的進度無關
        writes = [fields for oid, op, fields in self.store.history
                  if oid == order.order_id and op == "update" and set(fields) != {"reply_targets"}]
        self.assertEqual({"file_ids": ["file_1"]}, writes[0], "做出來就寫表（bot 這時重啟還刪得到）")
        self.assertEqual(cd.READY, writes[1]["status"])
        added = next(row for oid, op, row in self.store.history if op == "add")
        self.assertEqual(cd.MAKING, added["status"])


# ── 重啟、刪串 ──

class RecoveryTests(DocTestBase):
    async def test_unfinished_orders_are_closed_after_a_restart(self):
        reservation = self.ledger.reserve_up_to(self.charge, 1.5, 0.2)
        self.store.put(order_id="doc-making", status=cd.MAKING, reservation_id=reservation.id, file_ids=["file_m"],
                       reply_targets=[11])
        self.upstream.add_file("file_m", "document.docx")
        self.store.put(order_id="doc-ready", status=cd.READY, file_ids=["file_r"], reply_targets=[7, 8], spent_usd=0.05,
                       reasons={})
        self.upstream.add_file("file_r", "document.docx", b"READY")
        self.store.put(order_id="doc-live", status=cd.MAKING, reservation_id=None, file_ids=["file_live"])
        self.orders._mine.add("doc-live")    # 這個行程開的單
        self.store.put(order_id="doc-partial", status=cd.READY, file_ids=["file_p"], reply_targets=[9],
                       formats=("pptx",), reasons={"pptx": "timeout"})
        self.upstream.add_file("file_p", "document.pptx", b"PART")
        await self.orders.recover()
        row = next(r for r in self.document_rows() if r["id"] == reservation.id)
        self.assertEqual((cu.SETTLED, 1.5), (row["status"], row["cost"]), "做到一半的照預扣額結算")
        making = self.store.rows["doc-making"]
        self.assertEqual((cd.INTERRUPTED, 1.5, []), (making["status"], making["spent_usd"], making["file_ids"]))
        interrupted = next(d for targets, _, d in self.desk.deliveries if d.interrupted)
        self.assertEqual((True, 1.5, [], None), (interrupted.reserved_cost, interrupted.cost_usd, interrupted.files,
                                                  interrupted.draft))
        ready = next((targets, d) for targets, _, d in self.desk.deliveries if targets == [7, 8])
        self.assertEqual(([7, 8], [b"READY"], 0.05, {}),
                         (ready[0], [f.data for f in ready[1].files], ready[1].cost_usd, ready[1].unfinished))
        self.assertEqual("文件-1126.docx", ready[1].files[0].name, "重啟後沒有標題")
        self.assertEqual(cd.DELIVERED, self.store.rows["doc-ready"]["status"])
        partial = next(d for targets, _, d in self.desk.deliveries if targets == [9])
        self.assertEqual(([b"PART"], {"pptx": "做太久"}), ([f.data for f in partial.files], partial.unfinished),
                         "表上留著原因、又有檔：做到一半停下的那份，照樣交、講可能沒做完")
        self.assertEqual({"file_m", "file_r", "file_p"}, set(self.upstream.deletes))
        self.assertEqual(cd.MAKING, self.store.rows["doc-live"]["status"], "這個行程開的單不動")
        await self.orders.recover()
        self.assertEqual(3, len(self.desk.deliveries), "收過的不再收")

    async def test_an_order_this_process_just_closed_is_not_recovered_from_an_older_read(self):
        """每小時的清理讀表時，剛收完的單最後那次寫表還沒進去（讀到的還是做檔中）、記憶體裡已經拿掉：不當成重啟留下的
        再收一次（不再結一次、不貼「做檔中斷」）。"""
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        order = await self.make()
        self.assertIsNone(self.orders.active(THREAD))
        self.store.rows[order.order_id]["status"] = cd.MAKING
        await self.orders.recover()
        self.assertEqual(1, len(self.desk.deliveries))
        self.assertFalse(any(d.interrupted for _, _, d in self.desk.deliveries))
        self.assertEqual([(cu.SETTLED, USUAL_COST)], [(r["status"], r["cost"]) for r in self.document_rows()])

    async def test_a_cancelled_open_whose_record_failed_is_written_later_not_charged(self):
        """開單途中串被刪：撤掉預扣、記取消；記取消那次寫不進表時，這個行程之後補寫，不會被當成做到一半照預扣額結算。"""
        gate = asyncio.Event()
        real = self.ledger.areserve_up_to

        async def slow(*args, **kwargs):
            await gate.wait()
            return await real(*args, **kwargs)

        self.enterContext(mock.patch.object(self.ledger, "areserve_up_to", slow))
        real_update = self.store.update

        def down_at_the_end(order_id, *, finished=False, **fields):
            if finished:
                raise cd.DocumentStoreError("down")
            return real_update(order_id, finished=finished, **fields)

        self.store.update = down_at_the_end
        opening = asyncio.ensure_future(self.open())
        await asyncio.sleep(0.01)
        await self.orders.cancel_thread(THREAD)
        gate.set()
        self.assertEqual(cd._CANCELLED, await asyncio.wait_for(opening, 5))
        order_id = next(iter(self.store.rows))
        await self.until(lambda: self.document_rows() and self.document_rows()[0]["status"] == cu.RELEASED)
        await self.until(lambda: order_id in self.orders._unrecorded)
        self.store.update = real_update
        await self.orders.recover()
        self.assertEqual(cd.CANCELLED, self.store.rows[order_id]["status"])
        self.assertEqual([], self.desk.deliveries, "沒貼「做檔中斷」")
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()], "沒照預扣額結算")


    async def test_a_final_status_that_was_not_written_is_written_later_not_delivered_again(self):
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        real = self.store.update

        def down_at_the_end(order_id, *, finished=False, **fields):
            if finished:
                raise cd.DocumentStoreError("down")
            return real(order_id, finished=finished, **fields)

        self.store.update = down_at_the_end
        order = await self.make()
        self.assertEqual(cd.READY, self.store.rows[order.order_id]["status"], "最後那次沒寫進去")
        await self.orders.recover()
        self.assertEqual(1, len(self.desk.deliveries), "表還是寫不進去：收完的不當成沒交、不再交一次")
        self.store.update = real
        await self.orders.recover()
        self.assertEqual(1, len(self.desk.deliveries))
        self.assertEqual((cd.DELIVERED, []), (self.store.rows[order.order_id]["status"],
                                               self.store.rows[order.order_id]["file_ids"]))

    async def test_the_answer_is_in_the_table_once_handed_over_so_a_restart_still_replies_to_it(self):
        """回答貼好、檔還在做時 bot 重啟：放行那時就寫進表的回答那幾則，重啟後收尾的「中斷」照樣回覆得到。"""
        self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        order = await self.open(targets=(11,))
        await asyncio.wait_for(self.upstream.pinging.wait(), 5)
        order.hand_over((22, 23))
        await self.until(lambda: self.store.rows[order.order_id]["reply_targets"] == [11, 22, 23])
        self.assertEqual(cd.MAKING, self.store.rows[order.order_id]["status"], "檔還在做")
        order.task.cancel()   # 停機：表上留著做檔中
        await asyncio.wait({order.task})

        restarted = self.new_orders()
        restarted.set_desk("sponsor_chat", self.desk)
        await asyncio.wait_for(restarted.recover(), 5)
        self.assertEqual([([11, 22, 23], True)], [(targets, d.interrupted) for targets, _, d in self.desk.deliveries])
        self.assertEqual(cd.INTERRUPTED, self.store.rows[order.order_id]["status"])


class CancelTests(DocTestBase):
    async def test_a_cancel_during_the_settlement_settles_once_without_a_false_alert(self):
        """結算已經寫進帳、還沒回來時串被刪：等它回來、照它記，收尾不再結一次（帳會說那筆不在了，群主收到假警報）。"""
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        real = self.ledger.asettle
        calls, entered, gate = [], asyncio.Event(), asyncio.Event()

        async def slow_settle(reservation, parts):
            calls.append(reservation.id)
            settled = await real(reservation, parts)
            entered.set()
            await gate.wait()
            return settled

        self.enterContext(mock.patch.object(self.ledger, "asettle", slow_settle))
        order = await self.open()
        order.hand_over()
        await asyncio.wait_for(entered.wait(), 5)
        cancelling = asyncio.ensure_future(self.orders.cancel_thread(THREAD))
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.wait_for(cancelling, 5)
        self.assertEqual(1, len(calls), "結過的不再結")
        self.assertNotIn("doc_ledger", [key for _, key, _ in self.alerts])
        self.assertEqual([(cu.SETTLED, USUAL_COST)], [(r["status"], r["cost"]) for r in self.document_rows()])
        self.assertEqual((cd.CANCELLED, USUAL_COST), (self.store.rows[order.order_id]["status"],
                                                      self.store.rows[order.order_id]["spent_usd"]))
        self.assertEqual([], self.desk.deliveries)

    async def test_a_cancel_during_the_release_still_releases(self):
        """沒有用量要撤銷預扣時串被刪：撤銷照樣做完，預扣不會一直掛著（掛著會一直算在乾爹的已用裡）。"""
        self.upstream.scripts.append({"status": 401, "error": {"type": "error", "error": {
            "type": "authentication_error", "message": "x"}}})
        real = self.ledger.arelease
        entered, gate = asyncio.Event(), asyncio.Event()

        async def slow_release(reservation):
            entered.set()
            await gate.wait()
            await real(reservation)

        self.enterContext(mock.patch.object(self.ledger, "arelease", slow_release))
        await self.open()
        await asyncio.wait_for(entered.wait(), 5)
        cancelling = asyncio.ensure_future(self.orders.cancel_thread(THREAD))
        await asyncio.sleep(0.01)
        gate.set()
        await asyncio.wait_for(cancelling, 5)
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()])

    async def test_deleting_the_thread_stops_settles_and_does_not_deliver(self):
        self.upstream.scripts.append({"events": start(usage={"input_tokens": 1000, "output_tokens": 1})
                                      + bash(0, "cp document.docx $OUTPUT_DIR") + result(1, "file_1"), "hang": True})
        self.upstream.add_file("file_1", "document.docx")
        order = await self.open()
        await asyncio.wait_for(self.upstream.pinging.wait(), 5)
        await asyncio.sleep(0.05)   # 讓 bot 這邊讀到開頭的用量與檔案編號
        await self.orders.cancel_thread(THREAD)
        self.assertTrue(order.task.done())
        await self.until(lambda: self.upstream.closed_early == 1)
        self.assertEqual([], self.desk.deliveries)
        self.assertEqual(["file_1"], self.upstream.deletes)
        self.assertEqual(cd.CANCELLED, self.store.rows[order.order_id]["status"])
        self.assertEqual([cu.SETTLED], [r["status"] for r in self.document_rows()], "照已收的用量結算")
        self.assertIsNone(self.orders.active(THREAD))

    async def test_a_shutdown_leaves_the_order_for_the_restart(self):
        self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        order = await self.open()
        await asyncio.wait_for(self.upstream.pinging.wait(), 5)
        order.task.cancel()
        await asyncio.wait({order.task})
        self.assertEqual(cd.MAKING, self.store.rows[order.order_id]["status"])
        self.assertEqual([cu.RESERVED], [r["status"] for r in self.document_rows()], "預扣留著，重啟後照預扣額結算")
        self.assertEqual([], self.upstream.deletes)

    async def test_deleting_the_thread_right_after_the_open_still_closes_the_order(self):
        """開成的同一刻就刪串（背景那件還沒跑第一步）：直接取消那件的話連收尾都不跑，預扣一直掛著、表上留著做檔中、
        這串一直被佔著。"""
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        order = await self.open()
        self.assertIsInstance(order, cd.DocOrder, order)
        self.assertFalse(order.started, "背景那件還沒跑第一步")
        async with asyncio.timeout(5):
            await self.orders.cancel_thread(THREAD)
        self.assertTrue(order.task.done())
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()], "預扣撤銷")
        self.assertEqual(cd.CANCELLED, self.store.rows[order.order_id]["status"])
        self.assertIsNotNone(self.store.rows[order.order_id]["finished_at"])
        self.assertIsNone(self.orders.active(THREAD), "不再佔著這串")
        self.assertEqual(0, self.orders.busy("sponsor_chat"))
        self.assertEqual([], self.upstream.requests, "沒送出")
        self.assertEqual([], self.desk.deliveries)

    async def test_stopping_an_order_says_whether_it_was_stopped_before_delivery(self):
        """回傳值只有這次停在交檔之前才是真：已經交給交檔的地方、已經收完、還在開單的都不是（呼叫端照它決定要不要
        再跟本人講一次花費）。"""
        self.upstream.scripts.append({"events": start() + bash(0, "ls"), "hang": True})
        making = await self.open()
        await asyncio.wait_for(self.upstream.pinging.wait(), 5)
        async with asyncio.timeout(5):
            self.assertTrue(await self.orders.cancel_order(making), "做到一半停下")

        just_opened = await self.open()
        async with asyncio.timeout(5):
            self.assertTrue(await self.orders.cancel_order(just_opened), "開成的同一刻停下")

        posted, gate = asyncio.Event(), asyncio.Event()

        class SlowDesk(FakeDesk):
            async def deliver(self, order, delivery):
                result = await super().deliver(order, delivery)
                posted.set()
                await gate.wait()   # 公開那則貼了、還在送只給本人的那則
                return result

        self.orders.set_desk("sponsor_chat", SlowDesk())
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        delivering = await self.open()
        delivering.hand_over((22,))
        await asyncio.wait_for(posted.wait(), 5)
        stopping = asyncio.ensure_future(self.orders.cancel_order(delivering))
        await asyncio.sleep(0.01)
        self.assertFalse(stopping.done(), "交檔處還在送：不打斷，等它交完")
        gate.set()
        async with asyncio.timeout(5):
            self.assertFalse(await stopping, "已經交給交檔的地方")
        self.assertEqual(cd.DELIVERED, self.store.rows[delivering.order_id]["status"])

        self.orders.set_desk("sponsor_chat", self.desk)
        self.upstream.scripts.append(made("file_2"))
        self.upstream.add_file("file_2", "document.docx")
        closed = await self.make()
        self.assertEqual(1, len(self.desk.deliveries))
        async with asyncio.timeout(5):
            self.assertFalse(await self.orders.cancel_order(closed), "已經收完")
        self.assertEqual(1, len(self.desk.deliveries), "收完的不再交一次")

        opening = cd.DocOrder(order_id="doc-opening", feature="sponsor_chat", charge=self.charge, thread_id=THREAD,
                              formats=("docx",))
        self.assertFalse(await self.orders.cancel_order(opening), "還在開單：開完看到取消自己撤")
        self.assertTrue(opening.cancelled_by_owner)

    async def test_stopping_an_order_the_desk_already_has_lets_it_close_out(self):
        """交給交檔的地方之後才停（收尾還在刪檔）：不打斷，等它收完。打斷的話表上留著做好了、檔案編號還在、沒記收完，
        重啟後收尾會再交一次。"""
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        real = self.orders._delete_files
        deleting, gate = asyncio.Event(), asyncio.Event()

        async def slow_delete(files, file_ids, order_id):
            deleting.set()
            await gate.wait()
            return await real(files, file_ids, order_id)

        self.enterContext(mock.patch.object(self.orders, "_delete_files", slow_delete))
        order = await self.open()
        order.hand_over((22,))
        await asyncio.wait_for(deleting.wait(), 5)
        self.assertEqual(1, len(self.desk.deliveries), "交過了、正在收尾")
        stopping = asyncio.ensure_future(self.orders.cancel_order(order))
        await asyncio.sleep(0.01)
        self.assertFalse(stopping.done(), "等它收完")
        gate.set()
        async with asyncio.timeout(5):
            self.assertFalse(await stopping, "已經交給交檔的地方：不算停在交檔之前")
        self.assertFalse(order.task.cancelled())
        row = self.store.rows[order.order_id]
        self.assertEqual((cd.DELIVERED, []), (row["status"], row["file_ids"]))
        self.assertIsNotNone(row["finished_at"], "記了收完")
        self.assertEqual(["file_1"], self.upstream.deletes)

        restarted = self.new_orders()
        restarted.set_desk("sponsor_chat", self.desk)
        await asyncio.wait_for(restarted.recover(), 5)
        self.assertEqual(1, len(self.desk.deliveries), "重啟後不再交一次")


# ── 給模型叫的工具 ──

class ToolTests(unittest.IsolatedAsyncioTestCase):
    """模型叫的做檔工具與那一輪（`DocumentRound`）：開單處是假的（預設回暫停中），看參數怎麼驗、交什麼去開單、回模型什麼。"""

    def setUp(self):
        self.round = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        self.opened = mock.AsyncMock(return_value="做不了：做檔暫停中")
        self.orders = SimpleNamespace(settings=lambda: doc_config(max_markdown_chars=1000), open=self.opened)
        self.charge = cu.Charge(cu.SPONSOR, cd.DOCUMENT_FEATURE, user_id=SPONSOR_ID, ref=str(THREAD))
        self.tools = cd.DocumentTools(self.orders, feature="sponsor_chat", charge=self.charge, round=self.round,
                                      formats=("docx", "pdf"), instructions="【做檔】", authorize=permit)

    async def call(self, **args) -> str:
        return await self.tools.execute(cd.DOCUMENT_TOOL_NAME, json.dumps(args, ensure_ascii=False))

    async def test_the_arguments_are_checked_before_opening(self):
        self.assertEqual("做不了：內容太長（上限 1000 字），精簡一點再交", await self.call(content_markdown="字" * 1001))
        self.assertIn("content_markdown 是空的", await self.call(content_markdown="  "))
        self.assertEqual("做不了：只能做 Word、PDF、簡報、Excel", await self.call(content_markdown="x", formats=["xlsm"]))
        self.assertEqual("做不了：Excel目前沒開放，現在可以做Word、PDF",
                         await self.call(content_markdown="x", formats=["xlsx"]))
        self.assertEqual("做不了：簡報目前沒開放，現在可以做Word、PDF",
                         await self.call(content_markdown="x", formats=["pptx"]))
        self.opened.assert_not_awaited()

    async def test_formats_as_a_string_or_missing(self):
        await self.call(content_markdown="  # x  ", formats="DOCX, pdf、docx", title="週報")
        kwargs = self.opened.await_args.kwargs
        self.assertEqual((["docx", "pdf"], "# x", "週報", THREAD, [11], "sponsor_chat"),
                         (kwargs["formats"], kwargs["markdown"], kwargs["title"], kwargs["thread_id"],
                          kwargs["reply_targets"], kwargs["feature"]))
        await self.call(content_markdown="x", title=3)
        self.assertEqual((["docx"], ""), (self.opened.await_args.kwargs["formats"], self.opened.await_args.kwargs["title"]))

    async def test_the_room_kept_for_the_round_goes_to_the_order(self):
        tools = cd.DocumentTools(self.orders, feature="sponsor_chat", charge=self.charge, round=self.round,
                                 formats=("docx",), instructions="", keep_usd=1.0, authorize=permit)
        await tools.execute(cd.DOCUMENT_TOOL_NAME, json.dumps({"content_markdown": "x"}))
        self.assertEqual(1.0, self.opened.await_args.kwargs["keep_usd"])

    async def test_the_rounds_key_goes_to_the_order(self):
        await self.call(content_markdown="x")
        self.assertIsNone(self.opened.await_args.kwargs["lock"], "這一輪沒給鍵：照交檔的串")
        self.round.lock = "askai:5"
        await self.call(content_markdown="x")
        self.assertEqual(("askai:5", THREAD), (self.opened.await_args.kwargs["lock"],
                                                self.opened.await_args.kwargs["thread_id"]))

    async def test_the_rounds_origin_goes_to_the_order(self):
        await self.call(content_markdown="x")
        self.assertIsNone(self.opened.await_args.kwargs["origin"])
        self.round.origin = interaction = SimpleNamespace(channel_id=THREAD)
        await self.call(content_markdown="x")
        self.assertIs(interaction, self.opened.await_args.kwargs["origin"])

    def test_one_declaration_fits_every_feature(self):
        """同一份宣告給乾爹串與 /askai 高階的工作：說明裡不講交到串裡。"""
        self.assertNotIn("串", json.dumps(cd.DOCUMENT_TOOL, ensure_ascii=False))
        self.assertIn("檔做好會另外貼出來", cd.DOCUMENT_TOOL["function"]["description"])
        formats = cd.DOCUMENT_TOOL["function"]["parameters"]["properties"]["formats"]
        self.assertEqual(1, formats["items"]["enum"].count("xlsx"))

    async def test_an_opened_order_joins_the_round_and_the_answer_is_plain_text(self):
        order = cd.DocOrder(order_id="doc-1", feature="sponsor_chat", charge=self.charge, thread_id=THREAD,
                            formats=("docx", "pdf"))
        self.opened.return_value = order
        reply = await self.call(content_markdown="x", formats=["docx", "pdf"])
        self.assertTrue(reply.startswith("已開始做（Word、PDF）。做好會另外貼出來"), reply)
        with self.assertRaises(ValueError):
            json.loads(reply)
        self.assertEqual([order], self.round.orders)
        self.opened.return_value = "做不了：正在做另一份，做好再請她做"
        self.assertEqual("做不了：正在做另一份，做好再請她做", await self.call(content_markdown="y"))
        self.assertEqual([order], self.round.orders)

    async def test_an_unexpected_error_is_one_sentence(self):
        self.opened.side_effect = RuntimeError("boom")
        with self.assertLogs(cd.logger, "WARNING"):
            self.assertEqual("做不了：做檔服務出錯了，晚點再試", await self.call(content_markdown="x"))
        self.assertIn("沒有名為", await self.tools.execute("other", "{}"))
        self.assertEqual([cd.DOCUMENT_TOOL], self.tools.tools)
        self.assertEqual("【做檔】", self.tools.instructions)

    def test_finishing_a_round_hands_every_order_over_once(self):
        orders = [cd.DocOrder(order_id=f"doc-{i}", feature="sponsor_chat", charge=self.charge, thread_id=THREAD,
                              formats=("docx",), reply_targets=[11]) for i in range(2)]
        self.round.orders.extend(orders)
        self.round.finish([22])
        self.round.finish([33])
        self.assertEqual([[11, 22], [11, 22]], [o.reply_targets for o in orders])
        self.assertTrue(all(o.handed_over.is_set() for o in orders))

    def _askai_order(self):
        return cd.DocOrder(order_id="doc-ask", feature="askai_premium", charge=self.charge,
                           thread_id=THREAD, formats=("xlsx",))

    async def test_one_public_answer_waits_for_the_file_whether_opening_finishes_early_or_late(self):
        file = cd.DocFile("xlsx", "天氣.xlsx", b"table")
        delivery = cd.Delivery([file], {}, {}, None, 0.0, [])
        for late in (False, True):
            with self.subTest(late=late):
                order = self._askai_order()
                round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[])
                post = mock.AsyncMock(return_value=object())
                if not late:
                    self.assertTrue(round_.add(order))
                    self.assertFalse(order.handed_over.is_set())
                round_.finish(on_complete=post)
                round_.finish([22])
                if late:
                    self.assertTrue(round_.add(order))
                self.assertTrue(order.handed_over.is_set())
                self.assertEqual([], order.reply_targets)
                post.assert_not_awaited()
                self.assertIs(post.return_value, await order.post_completed(delivery))
                self.assertIsNone(await order.post_completed(delivery))
                extra = self._askai_order()
                round_.add(extra)
                self.assertIsNone(await extra.post_completed(delivery))
                post.assert_awaited_once_with(file)

    async def test_an_incomplete_or_cancelled_file_never_publishes_the_question(self):
        file = cd.DocFile("xlsx", "天氣.xlsx", b"table")
        complete = cd.Delivery([file], {}, {}, None, 0.0, [])
        post = mock.AsyncMock()
        for delivery in (replace(complete, files=[]), replace(complete, files=[file, file]),
                         replace(complete, files=[replace(file, data=b"")]),
                         replace(complete, files=[cd.DocFile("md", "原稿.md", b"draft")]),
                         replace(complete, failed={"xlsx": "失敗"}), replace(complete, too_big={"xlsx": (5, 4)}),
                         replace(complete, unfinished={"xlsx": "中斷"}), replace(complete, interrupted=True)):
            with self.subTest(delivery=delivery):
                order = self._askai_order()
                order.on_complete = post
                order.hand_over()
                self.assertIsNone(await order.post_completed(delivery))
        order = self._askai_order()
        order.on_complete = post
        self.assertIsNone(await order.post_completed(complete), "尚未放行")
        order.hand_over()
        self.assertIsNone(await order.post_completed(complete), "重啟收尾沒有回呼")
        order.on_complete = post
        order.cancelled_by_owner = True
        self.assertIsNone(await order.post_completed(complete), "已取消")
        post.assert_not_awaited()

    def test_a_round_takes_orders_after_it_ends_but_not_after_it_is_cancelled(self):
        def order(i):
            return cd.DocOrder(order_id=f"doc-{i}", feature="sponsor_chat", charge=self.charge, thread_id=THREAD,
                               formats=("docx",), reply_targets=[11])

        early = order(1)
        self.assertTrue(self.round.add(early))
        self.assertFalse(early.handed_over.is_set(), "還在這一輪：等回答")
        self.round.finish([22])
        self.round.finish([33])
        late = order(2)
        self.assertTrue(self.round.add(late))
        self.assertTrue(late.handed_over.is_set(), "結束之後才加進來：馬上放行")
        self.assertEqual(([early, late], [11, 22]), (self.round.orders, late.reply_targets))

        cancelled = cd.DocumentRound(thread_id=THREAD, reply_targets=[11], closed=True, cancelled=True)
        withdrawn = order(3)
        self.assertFalse(cancelled.add(withdrawn), "取消了的一輪：呼叫端把單撤掉")
        self.assertEqual([], cancelled.orders)
        self.assertFalse(withdrawn.handed_over.is_set())

    async def test_a_cancelled_round_opens_nothing(self):
        self.round.cancelled = True
        self.assertEqual(cd._CANCELLED, await self.call(content_markdown="x"))
        self.opened.assert_not_awaited()

    async def test_a_money_refusal_goes_only_to_the_asker_when_the_round_says_so(self):
        """回答公開的那一輪：剩多少錢不交給模型（它會照原因講給整個頻道聽），原句留給功能層只給本人；沒開的那一輪
        （乾爹串）、不是錢的原因照舊。"""
        said = "做不了：額度不夠（剩 $0.10；做一份最少要 $0.50，還要留 $1.00 給這次的回答）"
        self.opened.return_value = cd.MoneyRefusal(said)
        self.assertEqual(said, await self.call(content_markdown="x"), "沒開：照舊給模型")
        self.assertEqual([], self.round.private_notes)
        self.round.private_money = True
        reply = await self.call(content_markdown="x")
        self.assertEqual("做不了：這次做不了，原因已另外告訴他", reply)
        self.assertNotIn("額度", reply)
        self.assertNotRegex(reply, r"[0-9$]")
        self.assertEqual([said], self.round.private_notes)
        self.assertIs(str, type(self.round.private_notes[0]))
        self.opened.return_value = "做不了：正在做另一份，做好再請她做"
        self.assertEqual("做不了：正在做另一份，做好再請她做", await self.call(content_markdown="y"), "不是錢的原因照舊")
        self.assertEqual([said], self.round.private_notes)

    async def test_a_money_refusal_after_the_notes_were_taken_or_the_round_ended_goes_to_the_callback(self):
        """工具呼叫可能晚到：功能層已經拿走要跟回答一起送的那幾句、或這一輪已經結束，之後才來的那句交給功能層給的
        callback，不留在沒有人會送的清單裡。"""
        said = "做不了：額度不夠（剩 $0.10），做一份最少要 $0.50"
        self.opened.return_value = cd.MoneyRefusal(said)
        told: list[str] = []
        self.round.private_money, self.round.on_private_note = True, told.append
        await self.call(content_markdown="x")
        self.assertEqual(([said], []), (self.round.take_private_notes(), told))
        await self.call(content_markdown="x")
        self.assertEqual(([], [said]), (self.round.private_notes, told), "拿走之後才來的")

        ended = cd.DocumentRound(thread_id=THREAD, reply_targets=[11], private_money=True, on_private_note=told.append)
        ended.finish([22])
        tools = cd.DocumentTools(self.orders, feature="askai_premium", charge=self.charge, round=ended,
                                 formats=("docx",), instructions="", authorize=permit)
        self.assertEqual(cd._MONEY_ELSEWHERE,
                         await tools.execute(cd.DOCUMENT_TOOL_NAME, json.dumps({"content_markdown": "x"})))
        self.assertEqual(([], [said, said]), (ended.private_notes, told), "這一輪結束之後才來的")


class RoundTests(DocTestBase):
    """一輪結束或取消之後才開成的單：Hermes 叫工具的那次不會因為對話工作被叫停、使用者按取消而中斷。"""

    def tools_for(self, round_: cd.DocumentRound) -> cd.DocumentTools:
        return cd.DocumentTools(self.orders, feature="sponsor_chat", charge=self.charge, round=round_,
                                formats=("docx",), instructions="", authorize=permit)

    async def ask(self, tools: cd.DocumentTools) -> str:
        args = {"content_markdown": "# 報告\n內容", "title": "報告"}
        return await asyncio.wait_for(tools.execute(cd.DOCUMENT_TOOL_NAME, json.dumps(args, ensure_ascii=False)), 5)

    async def test_an_order_opened_after_the_round_ended_is_handed_over_at_once(self):
        never = asyncio.Event()

        async def wait_forever(seconds):
            await never.wait()

        self.sleep = wait_forever   # 等回答的上限永遠不到：交得出去只因為放行了
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        round_.finish([33, 22])
        reply = await self.ask(self.tools_for(round_))
        self.assertTrue(reply.startswith("已開始做"), reply)
        order = round_.orders[0]
        self.assertTrue(order.handed_over.is_set(), "結束之後才開成：馬上放行")
        await self.finish(order)
        self.assertEqual([[11, 33, 22]], [targets for targets, _, _ in self.desk.deliveries], "回覆對象接上那時的回答")
        self.assertEqual(1000.0, self.clock.now(), "沒等到上限")

    async def test_a_round_that_keeps_money_private_gives_the_model_no_amount(self):
        """真的帳：回答公開的那一輪剩的錢不夠時，模型拿到的那句沒有數字、不寫額度，剩多少、最少要多少在只給本人的那幾句。"""
        self.spend(9.9)
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[], private_money=True)
        reply = await self.ask(self.tools_for(round_))
        self.assertEqual("做不了：這次做不了，原因已另外告訴他", reply)
        (note,) = round_.private_notes
        self.assertTrue(note.startswith("做不了：額度不夠（剩 $0.10），做一份最少要 $"), note)
        self.assertEqual([], round_.orders)
        self.assertEqual([], self.document_rows(), "沒有預扣")

    async def test_cancelling_a_round_stops_its_order_and_opens_no_more(self):
        self.upstream.scripts.append({"events": start(usage={"input_tokens": 1000, "output_tokens": 1})
                                      + bash(0, "cp document.docx $OUTPUT_DIR") + result(1, "file_1"), "hang": True})
        self.upstream.add_file("file_1", "document.docx")
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        tools = self.tools_for(round_)
        self.assertTrue((await self.ask(tools)).startswith("已開始做"))
        order = round_.orders[0]
        await asyncio.wait_for(self.upstream.pinging.wait(), 5)
        await asyncio.sleep(0.05)   # 讓 bot 這邊讀到開頭的用量與檔案編號
        async with asyncio.timeout(5):
            stopped = await self.orders.cancel_round(round_)
        self.assertEqual([order], stopped, "停在交檔之前")
        self.assertTrue(order.task.done())
        await self.until(lambda: self.upstream.closed_early == 1)
        self.assertEqual([], self.desk.deliveries)
        self.assertEqual(["file_1"], self.upstream.deletes)
        self.assertEqual(cd.CANCELLED, self.store.rows[order.order_id]["status"])
        self.assertEqual([cu.SETTLED], [r["status"] for r in self.document_rows()], "照已收的用量結算一次")
        self.assertGreater(order.spent_usd, 0)

        self.assertEqual(cd._CANCELLED, await self.ask(tools))
        self.assertEqual([order.order_id], list(self.store.rows), "取消了的一輪不再開單")
        self.assertEqual(1, len(self.document_rows()), "也沒有新的預扣")
        self.assertEqual([order], round_.orders)

    async def test_orders_already_delivered_are_not_counted_as_stopped(self):
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        await self.ask(self.tools_for(round_))
        round_.finish([22])
        await self.finish(round_.orders[0])
        async with asyncio.timeout(5):
            self.assertEqual([], await self.orders.cancel_round(round_), "已經交過：交檔處不再講一次花費")
        self.assertEqual(1, len(self.desk.deliveries))
        self.assertEqual(cd.DELIVERED, self.store.rows[round_.orders[0].order_id]["status"])

    async def test_an_order_that_opens_after_the_round_was_cancelled_is_withdrawn(self):
        gate = asyncio.Event()
        real = self.ledger.areserve_up_to

        async def slow(*args, **kwargs):
            await gate.wait()
            return await real(*args, **kwargs)

        self.enterContext(mock.patch.object(self.ledger, "areserve_up_to", slow))
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        asking = asyncio.ensure_future(self.ask(self.tools_for(round_)))
        await asyncio.sleep(0.01)   # 卡在預扣：單還沒開成，這一輪還沒有它
        async with asyncio.timeout(5):
            self.assertEqual([], await self.orders.cancel_round(round_))
        gate.set()
        self.assertEqual(cd._CANCELLED, await asking)
        order_id = next(iter(self.store.rows))
        await self.until(lambda: self.store.rows[order_id]["status"] == cd.CANCELLED)
        await self.until(lambda: self.orders.active(THREAD) is None)
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()], "預扣撤銷、帳上沒有殘留")
        self.assertEqual([], self.upstream.requests, "沒送出")
        self.assertEqual([], self.desk.deliveries)
        self.assertEqual([], round_.orders)

    async def test_a_round_cancelled_as_the_order_opens_still_closes_it(self):
        """開成的同一刻（工具拿到單、還沒加進這一輪）這一輪就取消了：背景那件還沒跑第一步，照樣撤銷預扣、記取消、
        不送出、不再佔著這串。"""
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        real_open = self.orders.open
        opened: list[cd.DocOrder] = []

        async def open_then_cancel(**kwargs):
            order = await real_open(**kwargs)
            opened.append(order)
            self.assertFalse(order.started, "背景那件還沒跑第一步")
            self.assertEqual([], await self.orders.cancel_round(round_))
            return order

        self.enterContext(mock.patch.object(self.orders, "open", open_then_cancel))
        with self.assertLogs(cd.logger, "INFO") as logs:
            self.assertEqual(cd._CANCELLED, await self.ask(self.tools_for(round_)))
            order = opened[0]
            done, _ = await asyncio.wait({order.task}, timeout=5)
        self.assertTrue(done, "單 5 秒內沒收完")
        self.assertIn("還沒開始做就取消了", "\n".join(logs.output), "背景那件一開始就收，沒有開始送請求")
        self.assertEqual([cu.RELEASED], [r["status"] for r in self.document_rows()], "預扣撤銷")
        self.assertEqual(cd.CANCELLED, self.store.rows[order.order_id]["status"])
        self.assertIsNotNone(self.store.rows[order.order_id]["finished_at"])
        self.assertIsNone(self.orders.active(THREAD), "不再佔著這串")
        self.assertEqual(0, self.orders.busy("sponsor_chat"))
        self.assertEqual([], self.upstream.requests, "沒送出")
        self.assertEqual([], self.desk.deliveries)
        self.assertEqual([], round_.orders)

    def fail_after_making(self) -> None:
        """做完、結算過之後出了意外的錯（挑檔那步丟例外）；等回答的上限永遠不到：交得出去只因為放行了。"""
        never = asyncio.Event()

        async def wait_forever(seconds):
            await never.wait()

        async def broken(files, order):
            raise RuntimeError("壞了")

        self.sleep = wait_forever
        self.enterContext(mock.patch.object(self.orders, "_pick", broken))
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")

    async def test_an_unexpected_error_is_reported_after_the_rounds_answer(self):
        """出了意外的錯，沒做成那句也等開單那一輪的回答貼完：先講會貼在回答前面，或那時還沒有回答可以掛。"""
        self.fail_after_making()
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        with self.assertLogs(cd.logger, "INFO") as logs:
            self.assertTrue((await self.ask(self.tools_for(round_))).startswith("已開始做"))
            order = round_.orders[0]
            await self.until(lambda: order.reasons.get("docx") == "error")
            for _ in range(10):
                await asyncio.sleep(0.01)
            self.assertEqual([], self.desk.deliveries, "回答還沒貼完：沒做成也先不講")
            round_.finish([33])
            await self.finish(order)
        self.assertIn("出錯：RuntimeError", "\n".join(logs.output))
        self.assertEqual([[11, 33]], [targets for targets, _, _ in self.desk.deliveries], "回覆對象接上回答那則")
        self.assertEqual(({"docx": cd.REASONS["error"]}, []), (self.delivery().failed, self.delivery().files))
        self.assertEqual(cd.UNDELIVERED, self.store.rows[order.order_id]["status"])
        self.assertEqual([cu.SETTLED], [r["status"] for r in self.document_rows()])
        self.assertEqual(["file_1"], self.upstream.deletes)

    async def test_cancelling_the_round_while_a_failed_order_waits_reports_nothing(self):
        """沒做成、還在等回答時這一輪取消了：不講、記取消，`cancel_round` 回的有它（交檔處照它跟本人講花費）。"""
        self.fail_after_making()
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        with self.assertLogs(cd.logger, "INFO") as logs:
            self.assertTrue((await self.ask(self.tools_for(round_))).startswith("已開始做"))
            order = round_.orders[0]
            await self.until(lambda: order.reasons.get("docx") == "error")
            async with asyncio.timeout(5):
                stopped = await self.orders.cancel_round(round_)
        self.assertEqual([order], stopped, "停在交檔之前")
        self.assertTrue(order.task.cancelled(), "取消照樣往外丟")
        self.assertIn("出錯後取消了", "\n".join(logs.output))
        self.assertEqual([], self.desk.deliveries)
        self.assertEqual(cd.CANCELLED, self.store.rows[order.order_id]["status"])
        self.assertEqual([cu.SETTLED], [r["status"] for r in self.document_rows()], "照已收的用量結算一次")
        self.assertGreater(order.spent_usd, 0)
        self.assertEqual(["file_1"], self.upstream.deletes)
        self.assertIsNone(self.orders.active(THREAD))

    async def test_a_shutdown_while_a_failed_order_waits_is_left_for_the_restart(self):
        """沒做成、還在等回答時 bot 停機：不收尾、不講，表上留著做檔中；重啟後收尾在回覆對象底下講一次中斷，花費照結過的、
        帳上不再結一次。停機時收尾的話表上記成收完，重啟後就沒人講這份了。"""
        self.fail_after_making()
        settles = []
        real_settle = self.ledger.asettle

        async def counted(*args, **kwargs):
            settles.append(args)
            return await real_settle(*args, **kwargs)

        self.enterContext(mock.patch.object(self.ledger, "asettle", counted))
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        self.assertTrue((await self.ask(self.tools_for(round_))).startswith("已開始做"))
        order = round_.orders[0]
        await self.until(lambda: order.reasons.get("docx") == "error")
        self.assertEqual(1, len(self.upstream.requests), "真的送過一次請求")
        order.task.cancel()   # 停機：不是這一輪取消
        await asyncio.wait({order.task})
        self.assertTrue(order.task.cancelled(), "停機的取消照樣往外丟")
        row = self.store.rows[order.order_id]
        self.assertEqual((cd.MAKING, None), (row["status"], row["finished_at"]), "表上留著做檔中、沒記成收完")
        self.assertEqual([], self.desk.deliveries, "停機時不講")
        self.assertEqual([], self.upstream.deletes, "檔留給重啟後收尾刪")
        self.assertIsNone(self.orders.active(THREAD))
        cost = order.spent_usd
        self.assertGreater(cost, 0)
        self.assertEqual([(cu.SETTLED, cost)], [(r["status"], r["cost"]) for r in self.document_rows()])

        restarted = self.new_orders()
        restarted.set_desk("sponsor_chat", self.desk)
        await asyncio.wait_for(restarted.recover(), 5)
        self.assertEqual([([11], True, False, cost)],
                         [(targets, d.interrupted, d.reserved_cost, d.cost_usd) for targets, _, d in self.desk.deliveries],
                         "重啟後在回覆對象底下講一次中斷，花費照結過的")
        self.assertEqual(cd.INTERRUPTED, self.store.rows[order.order_id]["status"])
        self.assertEqual(["file_1"], self.upstream.deletes)
        self.assertEqual([(cu.SETTLED, cost)], [(r["status"], r["cost"]) for r in self.document_rows()])
        self.assertEqual(1, len(settles), "帳上只結一次")
        await asyncio.wait_for(restarted.recover(), 5)
        self.assertEqual(1, len(self.desk.deliveries), "只講一次")

    async def test_a_shutdown_while_the_desk_says_a_failed_order_was_not_made_still_closes_it_out(self):
        """「沒做成」那句已經交給交檔處、還在送時 bot 停機：照樣收完（記沒交成、刪檔），重啟後不再講。留著做檔中的話，
        重啟後會在同一個地方再講一次中斷，跟「沒做成」那句對不上。"""
        self.fail_after_making()
        sending, never = asyncio.Event(), asyncio.Event()

        class StuckDesk(FakeDesk):
            async def deliver(self, order, delivery):
                await super().deliver(order, delivery)
                sending.set()
                await never.wait()   # 公開那則送到一半

        stuck = StuckDesk()
        self.orders.set_desk("sponsor_chat", stuck)
        round_ = cd.DocumentRound(thread_id=THREAD, reply_targets=[11])
        self.assertTrue((await self.ask(self.tools_for(round_))).startswith("已開始做"))
        order = round_.orders[0]
        round_.finish([33])
        await asyncio.wait_for(sending.wait(), 5)
        self.assertTrue(order.desk_called)
        order.task.cancel()   # 停機：不是這一輪取消
        done, _ = await asyncio.wait({order.task}, timeout=5)
        self.assertTrue(done, "單 5 秒內沒收完")
        self.assertTrue(order.task.cancelled(), "停機的取消照樣往外丟")
        self.assertEqual([({"docx": cd.REASONS["error"]}, [])], [(d.failed, d.files) for _, _, d in stuck.deliveries])
        row = self.store.rows[order.order_id]
        self.assertEqual(cd.UNDELIVERED, row["status"])
        self.assertIsNotNone(row["finished_at"], "記了收完")
        self.assertEqual(["file_1"], self.upstream.deletes)
        self.assertEqual([cu.SETTLED], [r["status"] for r in self.document_rows()])

        restarted = self.new_orders()
        after = FakeDesk()
        restarted.set_desk("sponsor_chat", after)
        await asyncio.wait_for(restarted.recover(), 5)
        self.assertEqual([], after.deliveries, "重啟後不再講一次")
        self.assertEqual(cd.UNDELIVERED, self.store.rows[order.order_id]["status"])


class AlertTests(DocTestBase):
    async def test_each_alert_clears_on_the_next_order_that_gets_past_it(self):
        """群主改好設定、帳或表恢復之後，下一張開得過那一步的單就解除那一把（不必等 bot 重啟或按重測）。"""
        resolved = []
        self.enterContext(mock.patch.object(owner_alerts, "resolve", lambda kind, key: resolved.append((kind, key))))
        self.rules = ""
        self.assertEqual("做不了：做檔服務沒設定好，晚點再試", await self.open())
        self.assertEqual([], resolved)
        self.rules = "r"
        self.store.fail_add = True
        self.assertEqual("做不了：記錄寫不進去，晚點再試", await self.open())
        self.assertEqual([(cd.ALERT_KIND, "doc_setup"), (cd.ALERT_KIND, "doc_ledger")], resolved)
        self.store.fail_add = False
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        await self.make()
        self.assertIn((cd.ALERT_KIND, "doc_store"), resolved)
        self.assertEqual(3, resolved.count((cd.ALERT_KIND, "doc_ledger")), "預扣成了兩次、結算成了一次")

    def test_setup_problems_checks_the_open_formats_without_an_order(self):
        self.assertEqual([], self.orders.setup_problems(self.cfg))
        self.rules = ""
        self.cfg = doc_config(model="not-listed")
        problems = self.orders.setup_problems(self.cfg)
        self.assertEqual(2, len(problems), problems)
        self.assertIn("not-listed", problems[0])

    def test_setup_problems_without_formats_checks_every_feature(self):
        """狀態面板重測時沒有單：乾爹串與 /askai 高階開放的格式都要有上限。"""
        caps = {"docx": {"cap_usd": 1.5}, "pdf": {"cap_usd": 1.5}}
        self.cfg = doc_config(sponsor_chat=("docx",), askai_premium=("pptx",), formats=caps)
        problems = self.orders.setup_problems(self.cfg)
        self.assertEqual(1, len(problems), problems)
        self.assertIn("pptx", problems[0], "/askai 高階開放的簡報沒有上限")
        self.cfg = doc_config(sponsor_chat=("pptx",), askai_premium=("docx",), formats=caps)
        self.assertIn("pptx", "".join(self.orders.setup_problems(self.cfg)), "乾爹串的也查")
        self.cfg = doc_config(sponsor_chat=("docx",), askai_premium=(), formats=caps)
        self.assertEqual([], self.orders.setup_problems(self.cfg))
        self.assertEqual([], self.orders.setup_problems(self.cfg, ("pdf",)), "給了格式就只查那幾種")


class ChatJobUntouchedTests(DocTestBase):
    """做檔自己打 Anthropic、不經轉送端點：那一輪登記在轉送端點的對話工作，失敗、擋下、花費都不能被做檔改到。"""

    async def test_the_chat_job_in_the_relay_is_not_touched(self):
        job = llm_proxy.RelayJob(charge=cu.Charge(cu.SPONSOR, "sponsor_chat", user_id=SPONSOR_ID, ref=str(THREAD)),
                                 model=MODEL, budget_usd=1.0, max_output_tokens=16000)
        llm_proxy.RELAY_JOBS.register("chat-doc-test", job)
        self.addCleanup(llm_proxy.RELAY_JOBS.unregister, "chat-doc-test")
        self.upstream.scripts.append(made("file_1"))
        self.upstream.add_file("file_1", "document.docx")
        await self.make()
        self.upstream.scripts.append({"status": 401, "error": {"type": "error", "error": {
            "type": "authentication_error", "message": "x"}}})
        await self.make()
        self.switch.claude_document_mode = "off"
        self.assertEqual("做不了：做檔暫停中", await self.open())
        self.assertEqual((None, None, 0.0, 0), (job.failure, job.refusal, job.spent_usd, job.settling))


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    unittest.main()
