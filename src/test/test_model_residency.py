"""模型常駐與換角色（`services/model_residency.py`）：群主勾的模型一直載著、不見了自己載回；
換角色先驗證再寫設定檔。

守的底線：
  - 勾著的模型不在滿兩分鐘才載回；維護時段、後端最近壞過、外面剛清空時只等
  - 載入失敗、別顆被清空、上次做到一半都整個停用（重啟也一樣），群主解除才恢復：載入失敗會清空全部模型
  - 確認算得出來、重讀設定檔還在清單上才釘；bot 釘過而設定檔不要的解除，群主自己釘的不碰
  - 換角色任一題驗證不過就退回：卸新的、載回舊的，設定檔一字不動
  - 收拾時主模型最後載回：卡快滿時先載的會被擠到共用記憶體，後端不回錯、只是變慢

同檔另有格子與顯示卡、主控台勾選與取消、主模型速度、盯換下來的那顆幾組。
後端是假的；`held_backend` 與 GPU 閘門是真的，設定檔用暫存檔。
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.client import gpu_gate  # noqa: E402
from llm.client.http_client import (  # noqa: E402
    AvailableModel, BackendInventory, GpuMemory, LlmAPIError, LoadedModel,
)
from services import llm_service, model_residency  # noqa: E402
from services.llm_service import LLMService  # noqa: E402
from services.model_residency import ModelResidency  # noqa: E402
from sys_settings import llm_settings  # noqa: E402
from sys_settings.llm_settings import ModelResidencySettings, load_llm_runtime_config  # noqa: E402
from sys_settings.paths import runtime_path  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402
from utils import hot_files, owner_alerts, runtime_file  # noqa: E402

CARDS = ("amd:A", "amd:B")
NOON = datetime(2026, 12, 7, 12, 0, tzinfo=APP_TZ)

#: 照正式設定檔的樣子：主模型（三個欄位一樣）、讀字、向量、重排、換入的審核
BASE_CONFIG = {
    "backend": "lemonade", "model": "Main", "ambient_model": "Main", "personality_model": "Main",
    "moderation_model": "user.Small", "embed_model": "Emb", "rerank_model": "RR", "ocr_model": "OCR",
    "think": True, "reasoning_efforts": {"Main": ["xhigh", "low"]},
    "backends": {"lemonade": {
        "model_load_options": {"Main": {"ctx_size": 65536}, "user.Small": {"ctx_size": 4096},
                               "RR1": {"llamacpp_args": "-sm none -mg 0"}},
        "swap_in_models": ["user.Small"],
        "resident_models": [],
        "ocr_load_options": {"OCR": {"ctx_size": 8192, "llamacpp_device": "vulkan1", "merge_args": False}},
    }},
}

#: 後端清單：名稱 → (類型, 檔案大小 GB, 每張卡實際佔多少 GiB)
CATALOG = {
    "Main": ("llm", 32.5, (7.0, 7.0)),
    "OCR": ("llm", 2.1, (0.0, 2.4)),
    "Emb": ("embedding", 0.6, (0.4, 0.4)),
    "RR": ("reranking", 0.6, (0.4, 0.4)),
    "RR1": ("reranking", 0.6, (0.4, 0.0)),
    "Small": ("llm", 4.4, (2.5, 2.5)),
    "Gemma": ("llm", 14.4, (7.5, 7.5)),
    "Tiny": ("llm", 1.0, (0.6, 0.6)),
    "RRsmall": ("reranking", 0.3, (0.2, 0.2)),
    "RRother": ("reranking", 0.3, (0.2, 0.2)),
    "OCR2": ("llm", 1.5, (0.0, 1.8)),
    "Small2": ("llm", 4.0, (2.0, 2.0)),
}
#: 標了看圖的
VISION = {"Gemma", "OCR", "OCR2", "Main"}


class FakeLemonade:
    """假的 Lemonade admin：載著哪些、每張卡用了多少都在記憶體；記下每個管理動作與當下閘門誰拿著。"""

    alert_kind = "lemonade-test"

    def __init__(self, test):
        self.test = test
        self.loaded: dict[str, dict] = {}
        self.events: list[tuple] = []
        self.base = 1.0            # 每張卡沒載模型時已經用掉的量（GiB）；測試調它來改卡上還剩多少
        self.total = 15.87         # 每張卡的總量（GiB）
        self.pid = 100
        self.fail_load: set[str] = set()
        self.wipe_on: set[str] = set()
        self.fail_pin: set[str] = set()
        self.trouble = None
        self.cards = CARDS
        self.version = "2026.50.7"
        self.on_load = None
        self.on_busy = None
        self.fail_verify: set[str] = set()

    def add(self, name, *, pinned=False):
        self.pid += 1
        self.loaded[name] = {"pid": self.pid, "pinned": pinned, "options": {}}

    def used(self):
        totals = [self.base, self.base]
        for name in self.loaded:
            for i, gb in enumerate(CATALOG[name][2]):
                totals[i] += gb
        return totals

    def inventory(self, *, available=False):
        loaded = {n: LoadedModel(n, CATALOG[n][0], e["pid"], e["pinned"], True, True, dict(e["options"]),
                                 {"model_name": n, "pid": e["pid"], "pinned": e["pinned"], "type": CATALOG[n][0]})
                  for n, e in self.loaded.items()}
        gpus = tuple(GpuMemory(card, "card", used, self.total) for card, used in zip(self.cards, self.used()))
        listed = {n: AvailableModel(n, t, (("chat", "vision") if n in VISION else ("chat",)) if t == "llm" else (t,), size, {})
                  for n, (t, size, _) in CATALOG.items()} if available else None
        return BackendInventory(loaded=loaded, max_models={"llm": 2, "embedding": 2, "reranking": 2}, gpus=gpus,
                                available=listed, version=self.version)

    def loaded_models(self):
        return {n: {"pid": e["pid"], "pinned": e["pinned"]} for n, e in self.loaded.items()}

    def is_loaded(self, model):
        return model.removeprefix("user.") in self.loaded

    def load(self, *, model_name, recipe_options, timeout, save_options=True):
        name = model_name.removeprefix("user.")
        self.events.append(("load", name, dict(recipe_options), save_options, gpu_gate.current_owner()))
        if self.on_load:
            self.on_load(name)
        if name in self.fail_load:
            raise LlmAPIError("HTTP 500", status=500, detail='{"error": {"message": "llama-server failed"}}')
        if name in self.wipe_on:
            self.loaded.clear()
        self.add(name)
        self.loaded[name]["options"] = dict(recipe_options)

    def unload(self, *, model, timeout=60.0):
        name = model.removeprefix("user.")
        self.events.append(("unload", name, gpu_gate.current_owner()))
        if name not in self.loaded:
            raise LlmAPIError("HTTP 404", status=404)
        del self.loaded[name]

    def pin(self, *, model, pinned=True, timeout=30.0):
        self.events.append(("pin", model, pinned))
        if model in self.fail_pin or model not in self.loaded:
            raise LlmAPIError("HTTP 400", status=400)
        self.loaded[model]["pinned"] = pinned

    def verify(self, *, model, kind):
        self.events.append(("verify", model, kind))
        if model in self.fail_verify:
            raise LlmAPIError("HTTP 500", status=500)

    def busy(self):
        if self.on_busy:         # 拿到閘門那一刻（held_backend 進門時先問後端忙不忙）
            self.on_busy()
        return False

    def recent_trouble(self, window_seconds):
        return self.trouble

    def of(self, kind):
        return [e for e in self.events if e[0] == kind]


class ResidencyTestBase(unittest.IsolatedAsyncioTestCase):
    """每個測試自己的 GPU 鎖檔、暫存設定檔與狀態檔；`self.t`（計時的時鐘）與 `self.now`（判斷維護時段的時刻）由測試直接撥。"""

    def setUp(self):
        gpu_gate._GPU_LOCK = asyncio.Lock()
        gpu_gate._holder = None
        tmp = tempfile.mkdtemp()
        self.tmp = Path(tmp)
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        for target, name, value in ((gpu_gate, "CROSS_PROCESS_LOCK_PATH", os.path.join(tmp, "gpu.lock")),):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        self.alerts: list[owner_alerts.Alert] = []
        owner_alerts.set_listener(self.alerts.append)
        llm_settings._reset_replacements()
        self.addCleanup(llm_settings._reset_replacements)
        self.config_path = self.tmp / "llm_runtime_config.json"
        self.state_path = str(self.tmp / "model_residency.json")
        self.stamp = time.time()
        self.write_config(BASE_CONFIG)
        self.backend = FakeLemonade(self)
        self.replies: list[tuple] = []
        self.reply_hook = None
        self.svc = self.service()
        self.t = 1000.0
        self.now = NOON
        self.residency = self.make()

    def make(self, **kwargs) -> ModelResidency:
        settings = kwargs.pop("settings", ModelResidencySettings())
        return ModelResidency(self.svc, path=self.state_path, settings=settings, clock=lambda: self.t,
                              now=lambda: self.now, **kwargs)

    def service(self) -> LLMService:
        svc = LLMService.__new__(LLMService)
        svc.settings = llm_service.LLM_SERVICE_SETTINGS.model_copy(update={"llm_runtime_model_path": str(self.config_path)})
        svc._load_runtime_config_cached = lambda: load_llm_runtime_config(self.config_path)  # type: ignore[method-assign]
        svc._client = SimpleNamespace(admin=self.backend)
        svc.base_url = "http://backend.test"

        # 驗證與量速度送的對話請求都到這裡：預設回 ok、每秒 40 tok，reply_hook 換掉回應
        async def probe_chat(target, **kwargs):
            self.replies.append((target, kwargs))
            self.backend.events.append(("reply", target))
            if self.reply_hook is not None:
                return self.reply_hook(target, kwargs)
            return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "timings": {"predicted_per_second": 40.0}}
        svc._probe_chat = probe_chat  # type: ignore[method-assign]
        return svc

    def write_config(self, data):
        self.config_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.stamp += 2       # 每次寫入都讓 mtime 往後走：熱讀照 mtime 認檔案換了沒
        os.utime(self.config_path, (self.stamp, self.stamp))
        hot_files.forget(self.config_path)
        self.addCleanup(hot_files.forget, self.config_path)

    def resident(self, *names):
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["backends"]["lemonade"]["resident_models"] = list(names)
        self.write_config(data)

    def state(self):
        return runtime_file.load(self.state_path)

    def sent(self, severity=None, key=None):
        return [a for a in self.alerts if a.kind == model_residency.ALERT_KIND
                and (severity is None or a.severity == severity) and (key is None or a.key == key)]


class NothingCheckedTests(ResidencyTestBase):
    async def test_nothing_checked_loads_nothing_and_says_nothing(self):
        self.backend.add("Main")
        await self.residency.tick()
        self.assertEqual([], [e for e in self.backend.events if e[0] in ("load", "pin")])
        self.assertEqual([], self.alerts)
        self.assertEqual("ok", self.residency.status().level)

    def test_the_test_process_uses_a_temporary_state_file(self):
        self.assertNotEqual(model_residency.RESIDENCY_FILE, runtime_path("model_residency.json"))


class PinTests(ResidencyTestBase):
    async def test_present_but_unpinned_is_pinned_and_recorded(self):
        self.resident("OCR")
        self.backend.add("OCR")
        await self.residency.tick()
        self.assertTrue(self.backend.loaded["OCR"]["pinned"])
        self.assertEqual(["OCR"], self.state()["pinned_by_bot"])

    async def test_a_failed_pin_is_not_retried_for_the_same_process_but_is_for_a_new_one(self):
        self.resident("OCR")
        self.backend.add("OCR")
        self.backend.fail_pin.add("OCR")
        await self.residency.tick()
        await self.residency.tick()
        self.assertEqual(1, len(self.backend.of("pin")))
        self.backend.fail_pin.clear()
        self.backend.add("OCR")      # 行程換了
        await self.residency.tick()
        self.assertTrue(self.backend.loaded["OCR"]["pinned"])

    async def test_the_stopped_model_is_not_pinned_while_stopped(self):
        self.resident("OCR")
        self.backend.add("OCR")
        runtime_file.save(self.state_path, {"stopped": {"kind": "verify", "model": "OCR", "reason": "算不出來"}})
        await self.make().tick()
        self.assertEqual([], self.backend.of("pin"))


class ReloadTests(ResidencyTestBase):
    async def test_absent_less_than_two_minutes_waits_then_loads_without_saving_then_pins(self):
        self.resident("OCR")
        self.backend.add("Main")
        self.backend.add("Emb")
        await self.residency.tick()
        self.assertEqual([], self.backend.of("load"), "剛不見：躲換模型那幾十秒")
        self.t += 130
        seen_attempt = []
        self.backend.on_load = lambda name: seen_attempt.append(runtime_file.load(self.state_path).get("attempt"))
        await self.residency.tick()
        [load] = self.backend.of("load")
        self.assertEqual(("OCR", False, "models:residency"), (load[1], load[3], load[4]), "不存進後端、拿著閘門")
        self.assertNotIn("pinned", load[2], "載入不帶釘選")
        self.assertEqual("vulkan1", load[2]["llamacpp_device"], "讀字模型照 ocr_load_options 載")
        self.assertEqual("OCR", seen_attempt[0]["model"], "送出前檔裡已經記了正在載")
        self.assertTrue(self.backend.loaded["OCR"]["pinned"], "重讀設定檔、還在清單上才釘")
        state = self.state()
        self.assertIsNone(state.get("attempt"))
        self.assertIn("OCR", state["footprints"])
        self.assertEqual({"amd:A": 0.0, "amd:B": 2.4}, state["footprints"]["OCR"]["gpus"])
        self.assertEqual("bot", state["footprints"]["OCR"]["how"])
        self.assertTrue(any("已自己載回" in a.text for a in self.sent("info")))

    async def test_waits_without_dm_in_maintenance_or_after_backend_trouble(self):
        self.resident("OCR")
        self.backend.add("Main")
        await self.residency.tick()
        self.t += 600
        self.now = datetime(2026, 12, 7, 5, 0, tzinfo=APP_TZ)
        await self.residency.tick()
        self.now = NOON
        self.backend.trouble = "2 分鐘前有請求回報後端壞了"
        await self.residency.tick()
        self.assertEqual([], self.backend.of("load"))
        self.assertEqual([], self.alerts)

    async def test_one_load_per_tick_smallest_first(self):
        self.resident("RR", "RRsmall")
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        self.assertEqual(["RRsmall"], [e[1] for e in self.backend.of("load")])

    async def test_a_failed_load_stops_everything_and_survives_a_restart(self):
        self.resident("RRsmall")
        self.backend.add("Main")
        self.backend.fail_load.add("RRsmall")
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        [stop] = self.sent("error", model_residency.STOPPED_KEY)
        self.assertIn("RRsmall", stop.text)
        self.assertEqual("load", self.state()["stopped"]["kind"])
        self.t += 600
        await self.residency.tick()
        self.assertEqual(1, len(self.backend.of("load")), "停用後不再載")
        owner_alerts.reset()
        owner_alerts.set_listener(self.alerts.append)
        self.alerts.clear()
        again = self.make()
        await again.tick()
        await again.tick()
        self.assertEqual(1, len(self.sent("error", model_residency.STOPPED_KEY)), "重啟後還在停用：發一次")
        self.assertEqual(1, len(self.backend.of("load")))

    async def test_a_load_that_wipes_the_others_counts_as_failure_and_reloads_them(self):
        self.resident("RRsmall")
        self.backend.add("Main")
        self.backend.add("Emb")
        self.backend.wipe_on.add("RRsmall")
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        self.assertEqual("wiped", self.state()["stopped"]["kind"])
        self.assertEqual(sorted(["Emb", "Main"]), sorted(self.state()["stopped"]["vanished"]))
        self.assertIn("Main", self.backend.loaded, "跟著不見的載回來")
        self.assertIn("Emb", self.backend.loaded)
        self.assertNotIn("RRsmall", self.backend.loaded, "這次載的卸掉")
        self.assertNotIn("RRsmall", self.state().get("footprints") or {}, "清空那次不記佔用")

    async def test_an_attempt_left_behind_stops_the_next_instance(self):
        self.resident("OCR")
        runtime_file.save(self.state_path, {"attempt": {"op": "load", "model": "OCR", "phase": "load", "at": "x"}})
        residency = self.make()
        await residency.tick()
        self.assertEqual("interrupted", self.state()["stopped"]["kind"])
        self.assertIsNone(self.state().get("attempt"))
        self.assertEqual(1, len(self.sent("error", model_residency.STOPPED_KEY)))


class SlotAndVramTests(ResidencyTestBase):
    async def test_a_non_role_model_does_not_take_the_slot_the_absent_main_model_needs(self):
        self.resident("Gemma")
        self.backend.add("OCR")
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        self.assertEqual([], self.backend.of("load"))
        [warn] = self.sent("warning", "Gemma")
        self.assertIn("Main", warn.text)
        self.t += 60
        await self.residency.tick()
        self.assertEqual(1, len(self.sent("warning", "Gemma")), "原因沒變不再私訊")

    def test_slot_rules(self):
        cfg = load_llm_runtime_config(self.config_path)
        self.backend.add("Main")
        inv = self.backend.inventory(available=True)
        self.assertIsNone(model_residency.slot_block("OCR", "llm", inv, cfg))
        self.backend.add("OCR", pinned=True)
        self.backend.loaded["Main"]["pinned"] = False
        inv = self.backend.inventory(available=True)
        # 對話模型兩格：讀字模型釘著、主模型沒釘，再載一顆會把主模型擠掉
        self.assertIn("擠掉", model_residency.slot_block("Gemma", "llm", inv, cfg))
        del self.backend.loaded["Main"]
        inv = self.backend.inventory(available=True)
        self.assertIn("佔掉 Main", model_residency.slot_block("Gemma", "llm", inv, cfg), "設定檔要用的不在也佔一格")
        unlimited = BackendInventory(loaded=inv.loaded, max_models={"llm": -1}, available=inv.available)
        self.assertIsNone(model_residency.slot_block("Gemma", "llm", unlimited, cfg))
        only_rr = dict(BASE_CONFIG, model="OCR", ambient_model=None, personality_model=None, ocr_model=None,
                       backends={"lemonade": dict(BASE_CONFIG["backends"]["lemonade"], ocr_load_options={})})
        cfg2 = llm_settings.LLMRuntimeConfig.model_validate(only_rr)
        self.assertIn("全被釘住", model_residency.slot_block("Gemma", "llm", inv, cfg2), "不是角色的不能把一類釘滿")

    def test_vram_measured_versus_file_size(self):
        self.backend.add("Main")
        inv = self.backend.inventory(available=True)     # 兩張卡各剩 7.87
        valid = {"gpus": {"amd:A": 1.0, "amd:B": 1.0}, "gpu_set": list(CARDS), "options": "fp", "version": "2026.50.7"}
        ok = model_residency.vram_check("Gemma", inv, footprint=valid, fingerprint="fp", options=None, size_gb=14.4,
                                        recalled=False, margin=0.5)
        self.assertIsNone(ok.block, "量過的照量到的")
        self.assertTrue(ok.measured)
        moved = dict(valid, gpu_set=["amd:C", "amd:D"])
        stale = model_residency.vram_check("Big", inv, footprint=dict(moved, gpus={"amd:A": 1.0, "amd:B": 1.0}),
                                           fingerprint="fp", options=None, size_gb=20.0, recalled=False, margin=0.5)
        self.assertIn("沒量過", stale.block, "卡號對不上：當沒量過、照檔案大小擋下")
        self.assertFalse(stale.wait)
        one = model_residency.vram_check("OCR", inv, footprint=None, fingerprint="fp",
                                         options={"llamacpp_device": "vulkan1"}, size_gb=8.0, recalled=False, margin=0.0)
        self.assertIn("只放一張卡", one.block)
        both = model_residency.vram_check("OCR", inv, footprint=None, fingerprint="fp", options=None, size_gb=8.0,
                                          recalled=False, margin=0.0)
        self.assertIsNone(both.block, "兩張合計放得下")
        role = model_residency.vram_check("Main", inv, footprint=None, fingerprint="fp", options=None, size_gb=32.5,
                                          recalled=True, margin=0.0)
        self.assertTrue(role.wait, "請求會叫回來的角色沒量過：只等")
        unknown = BackendInventory(loaded=inv.loaded, gpus_supported=False, available=inv.available)
        self.assertFalse(model_residency.vram_check("OCR", unknown, footprint=None, fingerprint="fp", options=None,
                                                    size_gb=2.1, recalled=False, margin=0.0).tight(1.0),
                         "剩多少算不出來不算快滿")

    def test_only_the_cards_a_model_uses_count(self):
        """照線上的擺法。重排：第一張卡剩 2.48、第二張剩 0.08，量過只佔第一張的重排放得下；讀字模型不在時第一張剩 0.9、
        第二張剩 2.57，量過要 2.47 的讀字模型放得下（剩約 0.1，快滿）；沒量過、只放一張卡的照檔案大小也放得下
        （不知道是哪一張，有一張放得下就算）。"""
        def inventory(free_a, free_b):
            gpus = (GpuMemory("amd:A", "card", 15.87 - free_a, 15.87), GpuMemory("amd:B", "card", 15.87 - free_b, 15.87))
            return BackendInventory(loaded={}, gpus=gpus, version="2026.50.7")

        def measured(a, b):
            return {"gpus": {"amd:A": a, "amd:B": b}, "gpu_set": list(CARDS), "options": "fp", "version": "2026.50.7"}
        crowded = inventory(2.48, 0.08)
        rerank = model_residency.vram_check("RR", crowded, footprint=measured(0.4, 0.0), fingerprint="fp", options=None,
                                           size_gb=0.6, recalled=True, margin=0.5)
        self.assertIsNone(rerank.block, "第二張卡快滿不擋只用第一張的")
        self.assertAlmostEqual(2.08, rerank.left_gb, places=2)
        ocr_gone = inventory(0.90, 2.57)
        ocr = model_residency.vram_check("OCR", ocr_gone, footprint=measured(0.0, 2.47), fingerprint="fp", options=None,
                                        size_gb=2.11, recalled=False, margin=0.0)
        self.assertIsNone(ocr.block)
        self.assertTrue(ocr.tight(1.0))
        by_size = model_residency.vram_check("OCR", ocr_gone, footprint=None, fingerprint="fp",
                                            options={"llamacpp_device": "vulkan1"}, size_gb=2.11, recalled=False,
                                            margin=0.0)
        self.assertIsNone(by_size.block, "沒量過：剩最多的那張放得下就算")
        self.assertAlmostEqual(0.46, by_size.left_gb, places=2)
        blocked = model_residency.vram_check("RR", crowded, footprint=measured(0.4, 0.0), fingerprint="fp", options=None,
                                            size_gb=0.6, recalled=True, margin=2.5)
        self.assertIn("放不下", blocked.block)
        self.assertTrue(blocked.wait, "量過的放不下也照角色：請求會叫回來的只等、不私訊")

    async def test_the_ocr_model_comes_back_with_the_live_layout(self):
        """主模型、向量、重排都在，讀字模型不見：第二張卡剩約 2.6，照檔案大小載回；量過之後再不見照量到的也載回；都不私訊。"""
        self.resident("OCR")
        for name in ("Main", "Emb", "RR"):
            self.backend.add(name)
        self.backend.base = 5.5
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        self.assertEqual(["OCR"], [e[1] for e in self.backend.of("load")])
        self.assertEqual({"amd:A": 0.0, "amd:B": 2.4}, self.state()["footprints"]["OCR"]["gpus"])
        del self.backend.loaded["OCR"]
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        self.assertEqual(["OCR", "OCR"], [e[1] for e in self.backend.of("load")], "照量到的也放得下")
        self.assertEqual([], self.sent("warning"))
        self.assertTrue(any("快滿了" in a.text for a in self.sent("info")), "快滿了照樣標出來")

    async def test_a_full_second_card_does_not_block_a_model_on_the_first(self):
        """讀字模型在、第二張卡剩約 0.1：只放第一張卡的重排照檔案大小、照量到的都載得回來，不私訊。"""
        self.resident("RR1")
        for name in ("Main", "Emb", "OCR"):
            self.backend.add(name)
        self.backend.base = 5.97
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        self.assertEqual({"amd:A": 0.4, "amd:B": 0.0}, self.state()["footprints"]["RR1"]["gpus"])
        del self.backend.loaded["RR1"]
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        self.assertEqual(["RR1", "RR1"], [e[1] for e in self.backend.of("load")])
        self.assertEqual([], self.sent("warning"))

    async def test_a_recalled_role_that_does_not_fit_by_file_size_only_waits(self):
        self.resident("Main")
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()
        self.assertEqual([], self.backend.of("load"))
        self.assertEqual([], self.sent("warning"), "請求會叫回來：不私訊")


class SeenAndWipeTests(ResidencyTestBase):
    """不是 bot 動的變化：別人載進來的照前後差記下佔用；兩顆同時不見當成外面清空，等十分鐘再載。"""

    async def test_a_model_that_appears_is_measured_and_a_vanishing_one_is_not(self):
        self.resident("OCR")
        self.backend.add("OCR")
        await self.residency.tick()
        self.backend.add("Emb")
        await self.residency.tick()
        self.assertEqual({"amd:A": 0.4, "amd:B": 0.4}, {k: round(v, 3) for k, v in self.state()["footprints"]["Emb"]["gpus"].items()})
        self.assertEqual("seen", self.state()["footprints"]["Emb"]["how"])
        del self.backend.loaded["Emb"]
        self.backend.base += 3.0          # 別的東西佔了卡
        await self.residency.tick()
        self.assertEqual(["Emb"], list(self.state()["footprints"]), "消失的方向不量")

    async def test_two_models_vanishing_together_means_wait_ten_minutes(self):
        self.resident("RRsmall")
        self.backend.add("Main")
        self.backend.add("Emb")
        self.backend.add("RRsmall")
        await self.residency.tick()
        self.backend.loaded.clear()
        await self.residency.tick()
        self.t += 300
        await self.residency.tick()
        self.assertEqual([], self.backend.of("load"), "十分鐘內不載")
        self.t += 400
        await self.residency.tick()
        self.assertEqual(["RRsmall"], [e[1] for e in self.backend.of("load")])
        self.assertTrue(any("同時不見" in a.text for a in self.sent("info")))


class OwnershipTests(ResidencyTestBase):
    """誰動的：bot 只解除自己釘過的；設定檔的角色或常駐清單不是 bot 寫的那樣，私訊一次。"""

    async def test_bot_pins_the_config_no_longer_wants_are_released_owner_pins_untouched(self):
        self.backend.add("Gemma", pinned=True)
        self.backend.add("Tiny", pinned=True)
        runtime_file.save(self.state_path, {"pinned_by_bot": ["Gemma"]})
        await self.residency.tick()
        self.assertFalse(self.backend.loaded["Gemma"]["pinned"])
        self.assertTrue(self.backend.loaded["Tiny"]["pinned"], "群主自己釘的不碰")
        self.assertEqual([], self.state()["pinned_by_bot"])
        self.assertEqual(1, len([a for a in self.sent("info") if "解除釘選" in a.text]))

    async def test_a_hand_edit_of_roles_is_told_once(self):
        cfg = load_llm_runtime_config(self.config_path)
        runtime_file.save(self.state_path, {"written": {**ModelResidency.written_now(cfg), "at": "2026-12-07T11:00:00+08:00"}})
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["model"] = "Gemma"
        self.write_config(data)
        self.backend.add("Main")
        await self.residency.tick()
        await self.residency.tick()
        edits = [a for a in self.sent("info") if "不是從主控台改的" in a.text]
        self.assertEqual(1, len(edits))
        self.assertIn("主模型從 Main 變成 Gemma", edits[0].text)


class LookAndResumeTests(ResidencyTestBase):
    async def test_look_keeps_the_stop_and_resume_clears_it(self):
        self.resident("OCR")
        runtime_file.save(self.state_path, {"stopped": {"kind": "load", "model": "OCR", "reason": "載不進來"}})
        residency = self.make()
        owner_alerts.emit(model_residency.ALERT_KIND, model_residency.STOPPED_KEY, "停用")
        looked = await residency.look()
        self.assertFalse(looked.ok)
        self.assertIn("停用中", looked.text)
        self.assertIsNotNone(self.state().get("stopped"))
        self.assertEqual([], self.backend.events, "只看：不載、不釘")
        resumed = await residency.resume()
        self.assertIsNone(self.state().get("stopped"))
        self.assertEqual([], owner_alerts.active(kind=model_residency.ALERT_KIND))
        self.assertTrue(resumed.untested, "還不在：寫「沒測到」不寫成壞")
        await residency.tick()
        self.assertEqual(["OCR"], [e[1] for e in self.backend.of("load")], "解除後不用再等兩分鐘")


class ConsoleCheckTests(ResidencyTestBase):
    def config_text(self):
        return self.config_path.read_text(encoding="utf-8")

    async def test_check_loads_writes_only_the_list_then_pins(self):
        self.backend.add("Main")
        before = self.config_text()
        line = await self.residency.check("RRsmall")
        self.assertIn("✅ RRsmall 已常駐、釘選", line)
        [load] = self.backend.of("load")
        self.assertEqual(("RRsmall", "models:check"), (load[1], load[4]))
        after = self.config_text()
        changed = [l for l in after.splitlines() if l not in before.splitlines()]
        self.assertEqual(['      "resident_models": [', '        "RRsmall"'], [l for l in changed if l.strip() not in ("],", "]")],
                         "只動常駐清單那幾行")
        self.assertEqual(["RRsmall"], load_llm_runtime_config(self.config_path).resident_models())
        self.assertTrue(self.backend.loaded["RRsmall"]["pinned"])
        self.assertEqual(["RRsmall"], self.state()["pinned_by_bot"])
        self.assertEqual(["RRsmall"], self.state()["written"]["resident_models"])

    async def test_a_model_that_does_not_fit_is_not_written_unless_it_is_a_role(self):
        self.backend.add("OCR")
        line = await self.residency.check("Gemma")
        self.assertIn("沒勾 Gemma", line)
        self.assertEqual([], load_llm_runtime_config(self.config_path).resident_models())
        self.backend.loaded.clear()
        self.backend.base = 15.0
        line = await self.residency.check("Main")
        self.assertIn("先記下了", line)
        self.assertEqual(["Main"], load_llm_runtime_config(self.config_path).resident_models())
        self.assertEqual([], self.backend.of("load"))

    async def test_loaded_with_other_options_is_reloaded_by_the_config(self):
        self.backend.add("Main")
        self.backend.add("OCR")
        self.backend.loaded["OCR"]["options"] = {"ctx_size": 4096}
        line = await self.residency.check("OCR")
        self.assertIn("照設定檔重載", line)
        self.assertEqual([("unload", "OCR"), ("load", "OCR")], [(e[0], e[1]) for e in self.backend.events if e[0] in ("unload", "load")])

    async def test_a_failed_load_leaves_the_config_and_reloads_what_vanished(self):
        self.backend.add("Main")
        self.backend.add("Emb")
        self.backend.wipe_on.add("RRsmall")
        before = self.config_text()
        line = await self.residency.check("RRsmall")
        self.assertIn("❌ 沒勾 RRsmall", line)
        self.assertEqual(before, self.config_text(), "設定檔一字不動")
        self.assertIn("Main", self.backend.loaded)
        self.assertIn("Emb", self.backend.loaded)
        self.assertNotIn("RRsmall", self.backend.loaded)
        self.assertIsNone(self.state().get("stopped"), "收拾好了：群主在看結果，不停用")

    async def test_a_failure_it_cannot_clean_up_stops_and_the_result_line_keeps_the_stop_alert(self):
        self.backend.add("Main")
        self.backend.wipe_on.add("RRsmall")
        self.backend.fail_load.add("Main")
        # 照主控台（owner_alert_commands）的接法：拿操作鎖跑，結果那一行用 inform 私訊
        cog_line = await self.residency.run_op("改常駐模型", lambda: self.residency.check("RRsmall")) \
            if self.residency.try_start("改常駐模型") else None
        owner_alerts.inform(model_residency.ALERT_KIND, model_residency.CONSOLE_KEY, cog_line)
        self.assertIn("自動載入已停用", cog_line)
        self.assertEqual("console", self.state()["stopped"]["kind"])
        self.assertTrue(owner_alerts.is_active(model_residency.ALERT_KIND, model_residency.STOPPED_KEY),
                        "結果那一行用別的 key，不會把停用警報解除")

    async def test_a_role_that_does_not_fit_is_recorded_as_written_by_the_bot(self):
        """讀字模型放不下：照樣寫進常駐清單、記下是 bot 寫的（下一輪不私訊「不是從主控台改的」）；它不是請求叫得回來的，講每分鐘的檢查。"""
        self.backend.add("Main")
        self.assertIn("✅", await self.residency.check("RRsmall"))     # 先有一次 bot 寫的紀錄
        self.backend.base = 13.0
        line = await self.residency.check("OCR")
        self.assertIn("📝 OCR 先記下了", line)
        self.assertIn("每分鐘的檢查放得下時會載回", line)
        self.assertNotIn("請求叫回來", line)
        self.assertEqual(["RRsmall", "OCR"], self.state()["written"]["resident_models"])
        await self.residency.tick()
        self.assertFalse([a for a in self.sent("info") if "不是從主控台改的" in a.text])

    async def test_a_gate_reached_in_maintenance_checks_nothing(self):
        """按下時 03:59:50、拿到閘門時已過 04:00：閘門裡再看一次維護時段，不載也不寫設定檔。"""
        self.backend.on_busy = lambda: setattr(self, "now", datetime(2026, 12, 7, 4, 0, 30, tzinfo=APP_TZ))
        self.now = datetime(2026, 12, 7, 3, 59, 50, tzinfo=APP_TZ)
        line = await self.residency.check("RRsmall")
        self.assertIn("維護時段", line)
        self.assertEqual([], self.backend.of("load"))
        self.assertEqual([], load_llm_runtime_config(self.config_path).resident_models())

    async def test_a_reload_for_other_options_that_fails_says_so(self):
        self.backend.add("Main")
        self.backend.add("OCR")
        self.backend.loaded["OCR"]["options"] = {"ctx_size": 4096}
        self.backend.fail_load.add("OCR")
        line = await self.residency.check("OCR")
        self.assertIn("❌ 沒勾 OCR", line)
        self.assertIn("沒有照原本的參數載回", line)

    async def test_maintenance_refuses_check_but_uncheck_still_works(self):
        self.now = datetime(2026, 12, 7, 5, 0, tzinfo=APP_TZ)
        self.assertIn("維護時段", await self.residency.check("RRsmall"))
        self.resident("RRsmall")
        self.backend.add("RRsmall", pinned=True)
        self.assertIn("已從常駐拿掉", await self.residency.uncheck("RRsmall"))

    async def test_stopped_does_not_block_and_success_does_not_resume(self):
        runtime_file.save(self.state_path, {"stopped": {"kind": "load", "model": "X", "reason": "載不進來"}})
        residency = self.make()
        line = await residency.check("RRsmall")
        self.assertIn("✅", line)
        self.assertIn("自動載入停用中", line)
        self.assertIsNotNone(self.state().get("stopped"))


class ConsoleUncheckTests(ResidencyTestBase):
    async def test_uncheck_writes_first_then_unpins_and_unloads(self):
        self.resident("RRsmall")
        self.backend.add("RRsmall", pinned=True)
        runtime_file.save(self.state_path, {"pinned_by_bot": ["RRsmall"]})
        order = []
        self.backend.on_load = None
        real_unload = self.backend.unload

        def unload(**kwargs):
            order.append(("unload", load_llm_runtime_config(self.config_path).resident_models()))
            return real_unload(**kwargs)
        self.backend.unload = unload
        line = await self.residency.uncheck("RRsmall")
        self.assertIn("已從常駐拿掉", line)
        self.assertEqual([("unload", [])], order, "先寫設定檔、再卸")
        self.assertEqual([("pin", "RRsmall", False)], self.backend.of("pin"))
        self.assertNotIn("RRsmall", self.backend.loaded)
        self.assertEqual([], self.state()["pinned_by_bot"])

    async def test_a_config_that_cannot_be_written_unloads_nothing(self):
        self.resident("RRsmall")
        self.backend.add("RRsmall", pinned=True)
        broken = self.config_path.read_text(encoding="utf-8").replace('"think": true', '"think": tru')
        self.config_path.write_text(broken, encoding="utf-8")
        line = await self.residency.uncheck("RRsmall")
        self.assertIn("沒取消", line)
        self.assertEqual([], self.backend.of("unload"))
        self.assertEqual([], self.backend.of("pin"))

    async def test_a_role_model_is_refused_with_its_role(self):
        self.resident("Main")
        self.backend.add("Main", pinned=True)
        line = await self.residency.uncheck("Main")
        self.assertIn("主模型", line)
        self.assertIn("換角色", line)
        self.assertEqual(["Main"], load_llm_runtime_config(self.config_path).resident_models())
        self.assertEqual([], [e for e in self.backend.events if e[0] in ("pin", "unload")])

    async def test_unchecking_the_ocr_model_clears_it_in_the_same_write(self):
        self.resident("OCR")
        self.backend.add("OCR", pinned=True)
        writes = []
        real = llm_settings.update_llm_runtime_config

        def spy(changes, **kwargs):
            writes.append([c.path for c in changes])
            return real(changes, **kwargs)
        with mock.patch.object(llm_service, "update_llm_runtime_config", spy):
            line = await self.residency.uncheck("OCR")
        self.assertIn("讀字模型已清空", line)
        self.assertEqual([[("backends", "lemonade", "resident_models"), ("ocr_model",)]], writes)
        cfg = load_llm_runtime_config(self.config_path)
        self.assertIsNone(cfg.ocr_model)
        self.assertIn("OCR", cfg.backends["lemonade"].ocr_load_options, "載入參數照留")
        self.assertNotIn("OCR", self.backend.loaded)

    async def test_checking_the_ocr_model_again_after_clearing_it_checks_a_picture(self):
        """取消讀字模型（ocr_model 清空）之後再勾它：照 ocr_load_options 認得它，照樣讀小白圖確認。"""
        self.resident("OCR")
        self.backend.add("OCR", pinned=True)
        await self.residency.uncheck("OCR")
        self.assertIsNone(load_llm_runtime_config(self.config_path).ocr_model)
        picture = [{"role": "user", "content": [{"type": "text", "text": "小白圖"}]}]

        async def ocr_probe():
            return picture
        line = await self.make(ocr_probe=ocr_probe).check("OCR")
        self.assertIn("✅ OCR 已常駐", line)
        self.assertEqual([picture], [kwargs["messages"] for target, kwargs in self.replies if target == "OCR"])


class ConsolePageAndLockTests(ResidencyTestBase):
    async def test_only_the_models_on_the_submitted_page_change(self):
        self.resident("RRother", "Tiny")
        self.backend.add("Main")
        self.backend.add("RRother", pinned=True)
        line = await self.residency.apply_page(["RRother", "RRsmall"], ["RRsmall"])
        self.assertIn("RRother 已從常駐拿掉", line)
        self.assertIn("RRsmall 已常駐", line)
        self.assertEqual(["Tiny", "RRsmall"], load_llm_runtime_config(self.config_path).resident_models(),
                         "不在這一頁的 Tiny 不被當成取消")

    async def test_after_an_operation_the_next_round_does_not_see_an_outside_wipe(self):
        """主控台一次取消兩顆：下一輪不拿操作前的現況比，不會當成後端剛被清空、十分鐘內不載。"""
        self.resident("RRsmall", "RRother", "OCR")
        self.backend.add("RRsmall", pinned=True)
        self.backend.add("RRother", pinned=True)
        await self.residency.tick()
        self.assertTrue(self.residency.try_start("改常駐模型"))
        line = await self.residency.run_op("改常駐模型",
                                           lambda: self.residency.apply_page(["RRsmall", "RRother"], []))
        self.assertIn("RRsmall 已從常駐拿掉", line)
        self.t += 130
        with self.assertNoLogs("services.model_residency", "WARNING"):
            await self.residency.tick()
        self.assertEqual(["OCR"], [e[1] for e in self.backend.of("load")])

    async def test_the_minute_check_skips_while_an_operation_runs(self):
        self.assertTrue(self.residency.try_start("改常駐模型"))
        self.assertIsNone(await self.residency.tick())
        self.assertFalse(self.residency.try_start("再按一次"))
        self.residency.done()

    async def test_a_program_error_stops_and_alerts_and_still_raises(self):
        self.assertTrue(self.residency.try_start("改常駐模型"))

        async def broken():
            raise KeyError("boom")
        with self.assertRaises(KeyError):
            await self.residency.run_op("改常駐模型", broken)
        self.assertEqual("error", self.state()["stopped"]["kind"])
        self.assertTrue(owner_alerts.is_active(model_residency.ALERT_KIND, model_residency.STOPPED_KEY))
        self.assertIsNone(self.residency.busy_with)


def reply(content="ok", *, speed=40.0, think_leak=False, tool_text=False, tool_calls=None):
    text = ("<think>嗯</think>" if think_leak else "") + content + ("<tool_call>{}</tool_call>" if tool_text else "")
    message = {"content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message, "finish_reason": "stop"}], "timings": {"predicted_per_second": speed}}


class SwitchMainTests(ResidencyTestBase):
    def setUp(self):
        super().setUp()
        self.resident("Main")
        self.backend.add("Main", pinned=True)
        self.backend.add("Emb")
        runtime_file.save(self.state_path, {"pinned_by_bot": ["Main"]})
        self.residency = self.make()
        self.backend.base = 0.0

    def cfg(self):
        return load_llm_runtime_config(self.config_path)

    async def switch(self, new="Gemma", old="Main"):
        return await self.residency.switch_role("main", new, expect_old=old)

    async def test_a_switch_writes_the_three_fields_and_carries_residency_then_pins(self):
        line = await self.switch()
        self.assertTrue(line.startswith("✅ 主模型換成 Gemma"), line)
        cfg = self.cfg()
        self.assertEqual(("Gemma", "Gemma", "Gemma"), (cfg.model, cfg.ambient_model, cfg.personality_model))
        self.assertEqual(["Gemma"], cfg.resident_models())
        self.assertNotIn("Main", self.backend.loaded)
        self.assertTrue(self.backend.loaded["Gemma"]["pinned"])
        self.assertEqual(["Gemma"], self.state()["pinned_by_bot"])
        self.assertEqual("Main", self.replies[0][0], "卸舊之前先量舊的速度")
        self.assertIsNone(self.state().get("attempt"))
        pinned = {n for n, e in self.backend.loaded.items() if e["pinned"]}
        self.assertLessEqual(pinned, {n for n in cfg.resident_models()}, "沒有釘著卻不在常駐清單上的")

    async def test_an_empty_chime_in_stays_off(self):
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["ambient_model"] = None
        self.write_config(data)
        await self.switch()
        self.assertIsNone(self.cfg().ambient_model, "插話關著不能被換主模型打開")

    async def test_a_main_model_that_changed_before_the_press_moves_nothing(self):
        line = await self.switch(old="Tiny")
        self.assertIn("變了", line)
        self.assertEqual([], self.backend.of("load"))
        self.assertEqual("Main", self.cfg().model)

    async def check_rolled_back(self, before_text):
        self.assertEqual(before_text, self.config_path.read_text(encoding="utf-8"), "設定檔一字不動")
        self.assertIn("Main", self.backend.loaded)
        self.assertNotIn("Gemma", self.backend.loaded)
        self.assertTrue(self.backend.loaded["Main"]["pinned"], "照設定檔釘回")

    async def test_each_failed_check_rolls_back_and_stops_asking(self):
        # hook 收（模型, 請求參數, 第幾個請求）。每一題照參數認：思考那題 think 是 None、工具題帶 tools、
        # 看圖題 content 是清單、量速度那題 max_tokens=128
        cases = {
            "短題空的": lambda n, k, i: reply("") if n == "Gemma" else reply(),
            "思考漏出": lambda n, k, i: reply(think_leak=True) if n == "Gemma" and k.get("think") is None else reply(),
            "強度回錯": lambda n, k, i: (_raise(LlmAPIError("HTTP 500", status=500)) if n == "Gemma" and k.get("think") is None
                                      else reply()),
            "工具漏成文字": lambda n, k, i: reply(tool_text=True) if n == "Gemma" and k.get("tools") else reply(),
            "看圖失敗": lambda n, k, i: reply("") if n == "Gemma" and isinstance(k["messages"][0]["content"], list) else reply(),
            "速度兩次都不到一半": lambda n, k, i: reply(speed=10.0) if n == "Gemma" and k.get("max_tokens") == 128 else reply(),
        }
        for label, hook in cases.items():
            with self.subTest(label):
                self.setUp()          # 每種情況從頭來：新的後端、設定檔與狀態檔
                before = self.config_path.read_text(encoding="utf-8")
                counter = {"n": 0}

                def run(target, kwargs, hook=hook):
                    counter["n"] += 1
                    return hook(target, kwargs, counter["n"])
                self.reply_hook = run
                line = await self.switch()
                self.assertTrue(line.startswith("❌ 沒換"), (label, line))
                self.assertIn("已載回 Main", line)
                await self.check_rolled_back(before)

    async def test_a_failed_short_question_sends_nothing_after_it(self):
        self.reply_hook = lambda n, k: reply("") if n == "Gemma" else reply()
        await self.switch()
        self.assertEqual(1, len([t for t, _ in self.replies if t == "Gemma"]), "一題不過就停")

    async def test_speed_slow_once_then_fine_passes(self):
        calls = {"n": 0}

        def hook(n, k):
            if n == "Gemma" and k.get("max_tokens") == 128:
                calls["n"] += 1
                return reply(speed=10.0 if calls["n"] == 1 else 38.0)
            return reply()
        self.reply_hook = hook
        line = await self.switch()
        self.assertIn("✅", line)
        self.assertIn("產生 38 tok/s，原本 40", line)

    async def test_without_the_old_model_loaded_speed_is_not_compared(self):
        del self.backend.loaded["Main"]
        self.reply_hook = lambda n, k: reply(speed=5.0)
        line = await self.switch()
        self.assertIn("✅", line)
        self.assertNotIn("原本", line)

    async def test_a_load_that_wipes_others_rolls_back_and_reloads_them(self):
        before = self.config_path.read_text(encoding="utf-8")
        self.backend.wipe_on.add("Gemma")
        line = await self.switch()
        self.assertIn("跟著不見", line)
        await self.check_rolled_back(before)
        self.assertIn("Emb", self.backend.loaded)

    async def test_an_already_loaded_new_model_is_verified_before_the_old_one_is_unloaded(self):
        self.backend.add("Gemma")
        await self.switch()
        order = [(e[0], e[1]) for e in self.backend.events if e[0] in ("load", "unload", "reply")]
        self.assertNotIn(("load", "Gemma"), order, "選項一樣：不重載")
        self.assertLess(max(i for i, e in enumerate(order) if e == ("reply", "Gemma")), order.index(("unload", "Main")))

    async def test_a_config_write_that_fails_rolls_the_models_back(self):
        before = self.config_path.read_text(encoding="utf-8")

        def refuse(**kwargs):
            raise llm_settings.RuntimeConfigInvalid("驗證不過")
        with mock.patch.object(llm_service, "update_llm_runtime_config", refuse):
            line = await self.switch()
        self.assertIn("設定檔沒寫成", line)
        await self.check_rolled_back(before)

    async def test_an_error_after_the_rename_keeps_the_new_model(self):
        real = llm_settings.update_llm_runtime_config

        def write_then_fail(**kwargs):
            real(**kwargs)
            raise RuntimeError("寫完才出事")
        self.assertTrue(self.residency.try_start("換主模型"))
        with mock.patch.object(llm_service, "update_llm_runtime_config", write_then_fail):
            with self.assertRaises(RuntimeError):
                await self.residency.run_op("換主模型", lambda: self.switch())
        self.assertEqual("Gemma", self.cfg().model)
        self.assertIn("Gemma", self.backend.loaded, "設定檔是新的：不退回")
        self.assertTrue(self.backend.loaded["Gemma"]["pinned"])
        self.assertEqual("error", self.state()["stopped"]["kind"])

    async def test_a_cancel_while_writing_finishes_the_write_and_leaves_the_attempt(self):
        import threading
        started, release = threading.Event(), threading.Event()
        real = llm_settings.update_llm_runtime_config

        def slow(**kwargs):
            started.set()
            release.wait(5)
            return real(**kwargs)
        with mock.patch.object(llm_service, "update_llm_runtime_config", slow):
            task = asyncio.create_task(self.switch())
            await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=10)
            self.assertTrue(started.is_set(), "寫入的執行緒沒有開始")
            task.cancel()
            await asyncio.sleep(0.05)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual("Gemma", self.cfg().model, "等它寫完")
        self.assertFalse(self.backend.loaded["Gemma"]["pinned"], "停機時不再動後端：新的還沒釘")
        self.assertEqual("write", self.state()["attempt"]["phase"])
        await self.make().tick()
        self.assertEqual("interrupted", self.state()["stopped"]["kind"])

    async def test_a_third_value_pins_nothing_and_stops(self):
        def move_main(name):
            if name == "Gemma":
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                data["model"] = data["ambient_model"] = data["personality_model"] = "Small2"
                self.write_config(data)
        self.backend.on_load = move_main
        line = await self.switch()
        self.assertIn("bot 不動模型", line)
        self.assertEqual("conflict", self.state()["stopped"]["kind"])
        self.assertFalse(self.backend.loaded.get("Gemma", {}).get("pinned"))

    async def test_the_maintenance_window_and_the_minutes_before_it(self):
        self.now = datetime(2026, 12, 7, 3, 50, tzinfo=APP_TZ)
        line = await self.switch()
        self.assertIn("維護時段", line)
        self.assertEqual([], self.backend.of("load"))
        self.now = datetime(2026, 12, 7, 3, 40, tzinfo=APP_TZ)
        before = self.config_path.read_text(encoding="utf-8")

        def into_maintenance(name):
            self.now = datetime(2026, 12, 7, 4, 0, tzinfo=APP_TZ)
        self.backend.on_load = into_maintenance
        line = await self.switch()
        self.assertIn("維護時段", line)
        await self.check_rolled_back(before)


class RetiredWatchTests(ResidencyTestBase):
    """換角色之後盯換下來的那顆幾分鐘：它不是角色、沒勾常駐，被請求叫回來就卸掉並私訊。"""

    def setUp(self):
        super().setUp()
        self.resident("Main")
        self.backend.add("Main", pinned=True)
        self.backend.add("Emb")
        self.backend.base = 0.0
        self.polls = 0
        self.on_poll = None

        # 盯的每一輪之間的等待換成假的：時鐘往前撥，第幾輪由 on_poll 改後端
        async def sleep(seconds):
            self.polls += 1
            self.t += seconds
            if self.on_poll:
                self.on_poll(self.polls)
            await asyncio.sleep(0)
        self.residency = self.make(sleep=sleep)

    async def switched(self):
        line = await self.residency.switch_role("main", "Gemma", expect_old="Main")
        self.assertIn("✅", line)
        return self.residency._watch_task

    async def test_the_old_model_called_back_is_unloaded_once_and_told(self):
        self.on_poll = lambda n: self.backend.add("Main") if n == 2 else None
        await (await self.switched())
        self.assertEqual(1, len([e for e in self.backend.of("unload") if e[1] == "Main" and e[2] == "models:watch"]))
        self.assertNotIn("Main", self.backend.loaded)
        self.assertTrue(any("又被叫回來" in a.text for a in self.sent("info")))

    async def test_switched_back_while_watching_is_left_alone(self):
        def poll(n):
            if n == 2:
                self.backend.add("Main")
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                data["model"] = data["ambient_model"] = data["personality_model"] = "Main"
                self.write_config(data)
        self.on_poll = poll
        await (await self.switched())
        self.assertIn("Main", self.backend.loaded, "閘門裡重讀設定檔：又是主模型了，不卸")
        self.assertFalse([e for e in self.backend.of("unload") if e[2] == "models:watch"])

    async def test_a_round_with_the_operation_lock_taken_is_skipped(self):
        seen = {}

        def poll(n):
            if n == 1:
                self.backend.add("Main")
                self.residency.try_start("別的操作")
            if n == 2:
                seen["kept"] = "Main" in self.backend.loaded
                seen["lock"] = self.residency.busy_with
                self.residency.done()
        self.on_poll = poll
        await (await self.switched())
        self.assertTrue(seen["kept"], "鎖被拿著那一輪不動手")
        self.assertEqual("別的操作", seen["lock"][0], "也不能把別人的鎖放掉")
        unloads = [e for e in self.backend.of("unload") if e[2] == "models:watch"]
        self.assertEqual(1, len(unloads), "鎖放掉之後那一輪才卸")

    async def test_a_new_switch_cancels_the_previous_watch(self):
        task = await self.switched()
        self.residency.on_switch_start()
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled() or task.done())

    async def test_a_second_appearance_is_only_logged(self):
        def poll(n):
            if n in (1, 3):
                self.backend.add("Main")
        self.on_poll = poll
        with self.assertLogs("services.model_residency", "ERROR"):
            await (await self.switched())
        self.assertEqual(1, len([e for e in self.backend.of("unload") if e[2] == "models:watch"]))


def _raise(exc):
    raise exc


class HasThinkingTests(unittest.TestCase):
    """`llm.prompt.answer_line.has_thinking`：換主模型驗「關著思考、回答裡卻有思考標記」用。"""

    def test_a_think_block_open_or_closing_tag_counts(self):
        from llm.prompt.answer_line import has_thinking
        for text in ("<think>想</think>答", "<think>還在想", "想完了</think>答案"):
            self.assertTrue(has_thinking(text), text)
        for text in ("答案是 2", "", None):
            self.assertFalse(has_thinking(text), text)


class SwitchOtherRolesTests(ResidencyTestBase):
    async def test_ocr_switch_uses_its_own_load_options_and_the_picture_check(self):
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["backends"]["lemonade"]["ocr_load_options"]["OCR2"] = {"ctx_size": 4096, "llamacpp_device": "vulkan0",
                                                                    "merge_args": False}
        self.write_config(data)
        self.backend.add("Main")
        self.backend.add("OCR")
        picture = [{"role": "user", "content": [{"type": "text", "text": "小白圖"}]}]

        async def ocr_probe():
            return picture
        residency = self.make(ocr_probe=ocr_probe)
        line = await residency.switch_role("ocr", "OCR2", expect_old="OCR")
        self.assertIn("✅ 讀字模型換成 OCR2", line)
        load = [e for e in self.backend.of("load") if e[1] == "OCR2"][0]
        self.assertEqual("vulkan0", load[2]["llamacpp_device"])
        self.assertEqual([picture], [kwargs["messages"] for target, kwargs in self.replies if target == "OCR2"],
                         "驗的時候設定檔的 ocr_model 還是 OCR：照 ocr_load_options 認得 OCR2 是讀字模型")
        self.assertEqual("OCR2", load_llm_runtime_config(self.config_path).ocr_model)

    async def test_the_plan_counts_the_unmeasured_old_model_as_freed(self):
        """舊的讀字模型群主自己載的、bot 沒量過：確認畫面照它的檔案大小把空間算回來，第二張卡剩不多也不擋。"""
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["backends"]["lemonade"]["ocr_load_options"]["OCR2"] = {"ctx_size": 4096, "llamacpp_device": "vulkan1",
                                                                    "merge_args": False}
        self.write_config(data)
        self.backend.add("Main")
        self.backend.add("OCR")
        self.backend.base = 7.5           # 兩張卡都放不下新的，要把舊的那顆算回來
        plan = await self.residency.role_plan("ocr", "OCR2")
        self.assertEqual([], plan.blocks)

    async def test_a_full_second_card_does_not_block_a_rerank_switch(self):
        for name in ("Main", "Emb", "OCR", "RR"):
            self.backend.add(name)
        self.backend.base = 6.0
        plan = await self.residency.role_plan("rerank", "RRsmall")
        self.assertEqual([], plan.blocks)

    async def test_the_plan_says_a_loaded_new_model_with_other_options_is_reloaded(self):
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["backends"]["lemonade"]["model_load_options"]["RRsmall"] = {"ctx_size": 512}
        self.write_config(data)
        self.backend.add("RR")
        self.backend.add("RRsmall")
        plan = await self.residency.role_plan("rerank", "RRsmall")
        self.assertTrue(any("載著的參數跟設定檔不同" in w for w in plan.warns), plan.warns)

    async def test_a_failed_rerank_switch_checks_the_old_one_as_a_reranker(self):
        """換重排失敗退回：舊的重排照類型驗（重排收不到對話請求），驗得過就是載回了、不停用。"""
        self.backend.add("RR")
        self.backend.fail_verify.add("RRsmall")
        self.reply_hook = lambda target, kwargs: _raise(LlmAPIError("HTTP 501", status=501))
        line = await self.residency.switch_role("rerank", "RRsmall", expect_old="RR")
        self.assertTrue(line.startswith("❌ 沒換"), line)
        self.assertIn("已載回 RR", line)
        self.assertIn(("verify", "RR", "reranking"), self.backend.events)
        self.assertIsNone(self.state().get("stopped"))
        self.assertEqual([], self.replies, "沒有對重排送對話請求")

    async def test_ocr_candidates_without_load_options_or_vision_are_blocked(self):
        self.backend.add("Main")
        plan = await self.residency.role_plan("ocr", "OCR2")
        self.assertTrue(any("ocr_load_options 補" in b for b in plan.blocks))
        plan = await self.residency.role_plan("ocr", "Tiny")
        self.assertTrue(any("沒標看圖" in b for b in plan.blocks))

    async def test_rerank_switch_checks_with_the_smallest_request(self):
        self.backend.add("RR")
        line = await self.residency.switch_role("rerank", "RRsmall", expect_old="RR")
        self.assertIn("✅", line)
        self.assertIn(("verify", "RRsmall", "reranking"), self.backend.events)
        self.assertNotIn("RR", self.backend.loaded)

    async def test_moderation_only_changes_the_config_and_swap_list(self):
        self.backend.add("Small2")
        line = await self.residency.switch_role("moderation", "Small2", expect_old="user.Small")
        self.assertIn("✅ 審核模型換成 Small2", line)
        cfg = load_llm_runtime_config(self.config_path)
        self.assertEqual("Small2", cfg.moderation_model)
        self.assertEqual(["Small2"], cfg.backends["lemonade"].swap_in_models)
        self.assertNotIn("Small2", self.backend.loaded, "它從現在起是換入用的：在載就卸")
        self.assertEqual([], self.backend.of("load"))

    def test_config_changes_for_main_carry_residency_without_duplicates(self):
        data = dict(BASE_CONFIG, backends={"lemonade": dict(BASE_CONFIG["backends"]["lemonade"],
                                                            resident_models=["OCR", "Main", "Gemma"])})
        cfg = llm_settings.LLMRuntimeConfig.model_validate(data)
        changes = model_residency.config_changes_for("main", "Gemma", cfg)
        resident = [c for c in changes if c.path[-1] == "resident_models"][0]
        self.assertEqual(["OCR", "Gemma"], resident.value, "新的已在清單上：只拿掉舊的")
        self.assertEqual({("model",), ("ambient_model",), ("personality_model",)},
                         {c.path for c in changes if c.path[-1] != "resident_models"})


class MainSpeedTests(ResidencyTestBase):
    """主模型載著時再載別顆。線上實測：讀字模型在主模型之後載，主模型產生速度 37.1→25.6；重排在主模型之後載 37.1→36.0。
    假的後端照這個算：在主模型之後載的那幾顆裡最慢的那個數字，沒有就是 37.1。"""

    def setUp(self):
        super().setUp()
        self.slows = {"OCR": 25.6, "OCR2": 25.6, "RR1": 36.0}
        self.always_slow = False
        self.refuse = set()
        self.reply_hook = self.speeds

    def speeds(self, target, kwargs):
        if target in self.refuse:
            raise LlmAPIError("HTTP 500", status=500)
        if target != "Main" or kwargs.get("max_tokens") != 128:
            return reply()
        loaded = self.backend.loaded
        later = [gb for name, gb in self.slows.items()
                 if name in loaded and (self.always_slow or loaded[name]["pid"] > loaded["Main"]["pid"])]
        return reply(speed=min(later) if later else 37.1)

    def measured(self):
        return len([1 for target, kwargs in self.replies if target == "Main" and kwargs.get("max_tokens") == 128])

    def order(self):
        return [(e[0], e[1]) for e in self.backend.events if e[0] in ("load", "unload")
                or (e[0] == "reply" and e[1] == "Main")]

    async def reload_ocr(self):
        await self.residency.tick()
        self.t += 130
        await self.residency.tick()

    def live_layout(self):
        """主模型、向量、重排在，讀字模型不見：第二張卡剩約 2.57，載回讀字模型剩約 0.17。"""
        self.resident("OCR")
        self.backend.add("Main", pinned=True)
        self.backend.add("Emb")
        self.backend.add("RR")
        self.backend.base = 5.5

    async def test_plenty_of_room_measures_nothing(self):
        self.resident("OCR")
        self.backend.add("Main")
        await self.reload_ocr()
        self.assertEqual(["OCR"], [e[1] for e in self.backend.of("load")])
        self.assertEqual(0, self.measured(), "剩很多不浪費時間量")

    async def test_a_tight_card_without_a_slowdown_keeps_the_main_model(self):
        """第一張卡載完只剩約 0.9（重排那種）：量了，速度沒掉就不重載。"""
        self.resident("RR1")
        self.backend.add("OCR")
        self.backend.add("Main")
        self.backend.add("Emb")
        self.backend.base = 7.13
        await self.reload_ocr()
        self.assertEqual([("load", "RR1")], [e for e in self.order() if e[0] != "reply"])
        self.assertEqual(2, self.measured(), "載之前一次、載之後一次")
        self.assertTrue(any("主模型速度沒掉（37→36 tok/s）" in a.text for a in self.sent("info")))

    async def test_a_slowdown_reloads_the_main_model_and_measures_again(self):
        self.live_layout()
        await self.reload_ocr()
        self.assertEqual([("reply", "Main"), ("load", "OCR"), ("reply", "Main"), ("reply", "Main"), ("unload", "Main"),
                          ("load", "Main"), ("reply", "Main")], self.order())
        main_load = [e for e in self.backend.of("load") if e[1] == "Main"][0]
        self.assertEqual({"ctx_size": 65536}, main_load[2], "照設定檔的參數載回主模型")
        self.assertTrue(self.backend.loaded["Main"]["pinned"], "原本釘著：重載後補釘")
        self.assertTrue(self.backend.loaded["OCR"]["pinned"])
        [line] = [a.text for a in self.sent("info") if "已自己載回" in a.text]
        self.assertIn("主模型從 37 掉到 26 tok/s，重載了主模型（之後 37 tok/s）", line)
        self.assertEqual([], self.sent("warning"))
        self.assertIsNone(self.state().get("stopped"))

    async def test_one_slow_measurement_is_measured_again_before_reloading(self):
        """載完第一次量到慢、再量一次就正常（剛載好還在讀硬碟那種）：不重載。"""
        self.live_layout()
        calls = {"n": 0}
        normal = self.speeds

        def first_after_is_slow(target, kwargs):
            if target == "Main" and kwargs.get("max_tokens") == 128:
                calls["n"] += 1
                if calls["n"] == 2:
                    return reply(speed=25.6)
                return reply(speed=37.1)
            return normal(target, kwargs)
        self.reply_hook = first_after_is_slow
        await self.reload_ocr()
        self.assertEqual(3, self.measured())
        self.assertEqual([], [e for e in self.backend.of("unload") if e[1] == "Main"])
        self.assertTrue(any("第一次量的比較慢" in a.text for a in self.sent("info")))

    async def test_the_round_after_a_main_reload_is_not_an_outside_wipe(self):
        """重載主模型時它的行程換了：下一輪再有一顆不見，不能跟它湊成「兩顆同時不見」當成外面清空。"""
        self.live_layout()
        await self.reload_ocr()
        del self.backend.loaded["RR"]
        with self.assertNoLogs("services.model_residency", "WARNING"):
            await self.residency.tick()

    async def test_within_an_hour_the_same_model_only_loads_itself(self):
        self.live_layout()
        await self.reload_ocr()
        measured, unloads = self.measured(), len(self.backend.of("unload"))
        del self.backend.loaded["OCR"]
        await self.reload_ocr()
        self.assertEqual(2, len([e for e in self.backend.of("load") if e[1] == "OCR"]))
        self.assertEqual((measured, unloads), (self.measured(), len(self.backend.of("unload"))), "只載它、不量")
        del self.backend.loaded["OCR"]
        self.t += 3600
        await self.reload_ocr()
        self.assertGreater(self.measured(), measured, "過了一小時又會看")

    async def test_still_slow_after_the_reload_is_told_once_and_not_retried(self):
        self.live_layout()
        self.always_slow = True
        await self.reload_ocr()
        self.assertEqual(1, len([e for e in self.backend.of("unload") if e[1] == "Main"]))
        [slow] = self.sent("warning", "slow_OCR")
        self.assertIn("37→26 tok/s", slow.text)
        self.assertIn("還是 26 tok/s，不再試", slow.text)
        self.assertIsNone(self.state().get("stopped"), "不停用")
        del self.backend.loaded["OCR"]
        await self.reload_ocr()
        self.assertEqual(1, len([e for e in self.backend.of("unload") if e[1] == "Main"]), "不重試")
        self.assertEqual(1, len(self.sent("warning", "slow_OCR")))

    async def test_a_main_model_that_does_not_come_back_stops_and_keeps_the_new_one(self):
        self.live_layout()
        self.backend.fail_load.add("Main")
        await self.reload_ocr()
        self.assertEqual("main", self.state()["stopped"]["kind"])
        self.assertIn("OCR", self.backend.loaded, "讀字模型本身沒問題：照留")

    async def test_an_ocr_switch_also_watches_the_main_model(self):
        """換讀字模型：卸掉舊的之後量主模型當基準、新的驗過之後再量，掉了才重載主模型；設定檔照樣改。"""
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["backends"]["lemonade"]["ocr_load_options"]["OCR2"] = {"ctx_size": 4096, "llamacpp_device": "vulkan1",
                                                                    "merge_args": False}
        self.write_config(data)
        self.backend.add("Main", pinned=True)
        self.backend.add("OCR")
        self.backend.base = 6.57
        line = await self.residency.switch_role("ocr", "OCR2", expect_old="OCR")
        self.assertTrue(line.startswith("✅ 讀字模型換成 OCR2"), line)
        self.assertIn("重載了主模型", line)
        self.assertEqual([("reply", "Main"), ("load", "OCR2"), ("reply", "Main"), ("reply", "Main"), ("unload", "Main"),
                          ("load", "Main"), ("reply", "Main")], self.order()[1:], "第一步是卸舊的讀字模型")
        self.assertEqual("OCR2", load_llm_runtime_config(self.config_path).ocr_model)

    async def test_a_rolled_back_ocr_switch_watches_the_main_model_too(self):
        """換讀字模型失敗、退回時舊的在主模型之後載回：照卸掉舊的之後量的基準比，掉了一樣重載主模型。"""
        data = json.loads(self.config_path.read_text(encoding="utf-8"))
        data["backends"]["lemonade"]["ocr_load_options"]["OCR2"] = {"ctx_size": 4096, "llamacpp_device": "vulkan1",
                                                                    "merge_args": False}
        self.write_config(data)
        self.backend.add("Main", pinned=True)
        self.backend.add("OCR")
        self.backend.base = 6.57
        self.slows["OCR2"] = 37.0
        self.refuse.add("OCR2")
        line = await self.residency.switch_role("ocr", "OCR2", expect_old="OCR")
        self.assertTrue(line.startswith("❌ 沒換"), line)
        self.assertIn("已載回 OCR", line)
        self.assertIn("重載了主模型", line)
        loads = [e[1] for e in self.backend.of("load")]
        self.assertEqual(["OCR2", "OCR", "Main"], loads, "主模型最後載")
        self.assertEqual("OCR", load_llm_runtime_config(self.config_path).ocr_model)


class InGateTests(ResidencyTestBase):
    """拿到閘門之後：閘門裡再看一次維護時段、收拾（`_restore`）照什麼順序載回、載完怎麼確認。"""

    async def test_the_gate_reached_after_four_does_not_load(self):
        """03:59:50 守門都過、等閘門等到 04:00 之後：閘門裡再看一次，不載（人格萃取已經開始用主模型）。"""
        self.resident("OCR")
        self.backend.add("Main")
        await self.residency.tick()
        self.t += 130
        self.now = datetime(2026, 12, 7, 3, 59, 50, tzinfo=APP_TZ)
        self.backend.on_busy = lambda: setattr(self, "now", datetime(2026, 12, 7, 4, 0, 30, tzinfo=APP_TZ))
        await self.residency.tick()
        self.assertEqual([], self.backend.of("load"))
        self.assertIn("維護時段", self.residency.describe("OCR"))

    async def test_cleanup_loads_the_main_model_last_even_without_sizes(self):
        """收拾時讀不到清單（檔案大小都不知道）：主模型照樣最後載回，不照 dict 的順序先載它。"""
        for name in ("Main", "Emb", "OCR"):
            self.backend.add(name)
        before = self.backend.inventory()          # 沒要清單：檔案大小都不知道
        self.backend.loaded.clear()
        async with self.svc.held_backend("models:test", gate_seconds=5, settings=self.residency.settings) as session:
            restored, _ = await self.residency._restore(session, before, [])
        self.assertTrue(restored)
        reloads = [e[1] for e in self.backend.of("load")]
        self.assertEqual({"Main", "Emb", "OCR"}, set(reloads))
        self.assertEqual("Main", reloads[-1], reloads)

    async def test_cleanup_rescues_main_only_when_capacity_allows(self):
        """讀字模型載不回、順序載入停下時主模型還沒輪到：放得下才補載主模型一次；補回來也不算完整復原。"""
        for fits in (True, False):
            with self.subTest(fits=fits):
                self.backend.loaded.clear()
                self.backend.events.clear()
                # 主模型沒量過、照檔案大小 32.5 GB 算：每張卡 20 時兩張合計放得下，10 時放不下
                self.backend.total = 20.0 if fits else 10.0
                for name in ("Main", "OCR"):
                    self.backend.add(name)
                before = self.backend.inventory(available=True)
                self.backend.loaded.clear()
                self.backend.fail_load = {"OCR"}
                async with self.svc.held_backend("models:test", gate_seconds=5, settings=self.residency.settings) as session:
                    restored, after = await self.residency._restore(session, before, [])
                self.assertFalse(restored)
                self.assertEqual(["OCR", "Main"] if fits else ["OCR"], [e[1] for e in self.backend.of("load")])
                self.assertEqual({"Main"} if fits else set(), set(after.loaded))

    async def test_cleanup_rescues_main_if_ocr_failure_clears_it(self):
        self.backend.total = 20.0
        for name in ("Main", "OCR"):
            self.backend.add(name)
        before = self.backend.inventory(available=True)
        del self.backend.loaded["OCR"]
        self.backend.fail_load = {"OCR"}
        # 讀字模型載入失敗時連主模型一起清掉（後端載入失敗會清空全部模型）
        self.backend.on_load = lambda name: self.backend.loaded.clear() if name == "OCR" else None
        async with self.svc.held_backend("models:test", gate_seconds=5, settings=self.residency.settings) as session:
            restored, after = await self.residency._restore(session, before, [])
        self.assertFalse(restored)
        self.assertEqual(["OCR", "Main"], [e[1] for e in self.backend.of("load")])
        self.assertEqual({"Main"}, set(after.loaded))

    async def test_cleanup_does_not_rescue_main_after_deadline(self):
        self.backend.total = 20.0
        for name in ("Main", "OCR"):
            self.backend.add(name)
        before = self.backend.inventory(available=True)
        self.backend.loaded.clear()
        self.backend.fail_load = {"OCR"}
        async with self.svc.held_backend("models:test", gate_seconds=5, settings=self.residency.settings) as session:
            self.backend.on_load = lambda name: setattr(session, "deadline", session.started)   # 載讀字模型那一刻時限就到了
            restored, after = await self.residency._restore(session, before, [])
        self.assertFalse(restored)
        self.assertEqual(["OCR"], [e[1] for e in self.backend.of("load")])
        self.assertEqual({}, after.loaded)

    async def test_the_ocr_model_is_checked_with_a_picture_by_its_load_options(self):
        """照 ocr_load_options 決定要不要讀小白圖（不照現在的 ocr_model）：讀字模型讀圖，別顆照類型送最小請求、不讀圖。"""
        picture = [{"role": "user", "content": [{"type": "text", "text": "小白圖"}]}]
        asked = []

        async def ocr_probe():
            asked.append(1)
            return picture
        self.resident("OCR", "RRsmall")
        self.backend.add("Main")
        residency = self.make(ocr_probe=ocr_probe)
        await residency.tick()
        self.t += 130
        await residency.tick()
        await residency.tick()
        self.assertEqual(["RRsmall", "OCR"], [e[1] for e in self.backend.of("load")])
        self.assertEqual([picture], [kwargs["messages"] for target, kwargs in self.replies if target == "OCR"])
        self.assertIn(("verify", "RRsmall", "reranking"), self.backend.events)
        self.assertEqual(1, len(asked), "只有讀字模型要那張圖")


class RetestTests(ResidencyTestBase):
    async def test_only_the_stop_alert_lifts_the_stop(self):
        """格子全被釘住、某顆先不載的那幾則按「重新偵測」只看現況：原因跟停用無關，不能順手放掉停用。"""
        self.resident("OCR")
        runtime_file.save(self.state_path, {"stopped": {"kind": "load", "model": "OCR", "reason": "載不進來"}})
        residency = self.make()
        looked = await residency.retest("slots_llm")
        self.assertFalse(looked.ok)
        self.assertIsNotNone(self.state().get("stopped"), "格子那則不解除停用")
        self.assertIsNotNone(residency.stopped())
        await residency.retest(model_residency.STOPPED_KEY)
        self.assertIsNone(self.state().get("stopped"))
        runtime_file.save(self.state_path, {"stopped": {"kind": "load", "model": "OCR", "reason": "載不進來"}})
        residency = self.make()
        await residency.retest("*")
        self.assertIsNone(self.state().get("stopped"), "面板那一列沒有警報時（*）也解除")


if __name__ == "__main__":
    unittest.main()
