"""線上模型的用量帳與額度（`services/claude_usage.py`）。

守的底線：
  - 計價照每段實際跑的模型（官方換手時一次有好幾段）；價目表沒有那顆模型就丟錯，不當成 0
  - 預扣前查個人上限、這期總額，夜間工作再查今天能花的，網搜另外查各家白天與夜間的次數。超過就不留預扣
  - 預扣算進已用、結算照實際；撤銷的不算也不能再結；重啟後照預扣額結算、不結第二次
  - 兩家各照自己的結算日 00:00 重算總額，乾爹的基本額度合計，期末放寬只給 Claude
  - 8 成、10 成各提醒一次：這期總額通知群主，個人的不通知群主、交回給本人看

同檔另有今天的額度（`budget_today`）、網搜次數、總覽、給群主的自我檢查幾組。
資料庫是記憶體裡的假表；沒注入假表的帳直接丟錯，寫不到正式的帳。
"""
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import psycopg2  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from services import claude_usage as cu  # noqa: E402
from sys_settings.llm_settings import ClaudeBudget, ClaudeModelPrice, OpenAIConfig  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402

PRICES = {
    "m-a": ClaudeModelPrice(input=2, output=10, cache_read=0.1, cache_write_5m=2.5, cache_write_1h=4),
    "m-b": ClaudeModelPrice(input=4, output=20, cache_read=0.2, cache_write_5m=5, cache_write_1h=8),
}
NOW = datetime(2026, 11, 26, 15, 0, tzinfo=APP_TZ)


class FakeDb:
    """記憶體裡的 claude_usage 與 claude_quota_notices：照模組裡每條語句的意思做。"""

    def __init__(self, now):
        self.now = now
        self.rows: list[dict] = []
        self.notices: set = set()
        self.locks: list = []
        self.web_checks_locked: list[bool] = []
        self.fail = False

    @contextlib.contextmanager
    def pgvector_cursor(self, *, commit: bool = False):
        if self.fail:
            raise psycopg2.OperationalError("could not connect\nsecond line")
        cursor = _Cursor(self)
        snapshot = ([dict(r) for r in self.rows], set(self.notices))
        try:
            yield cursor
        except BaseException:
            self.rows, self.notices = snapshot      # 交易撤回
            raise


class _Cursor:
    """照模組裡的 SQL 常數一條條認，算出 Postgres 會回的結果；不認得的語句直接讓測試失敗。"""

    def __init__(self, db: FakeDb):
        self.db = db
        self.result = None
        self.rows_out = []
        self.locked = False

    def fetchone(self):
        return self.result

    def fetchall(self):
        return list(self.rows_out)

    def _sum(self, workspaces, start, end, user_id=None):
        return sum(r["cost"] for r in self.db.rows if r["workspace"] in workspaces and r["status"] != cu.RELEASED
                   and start <= r["created_at"] < end and (user_id is None or r["user_id"] == user_id))

    @staticmethod
    def _nightly_job(row, nightly):
        return row["feature"] in ("knowledge_evening", "knowledge_morning") or (
            row["workspace"] == nightly and (row["ref"] or "").startswith("job-"))

    def _books(self, p):
        live = [r for r in self.db.rows
                if r["workspace"] in (p["sponsor"], p["nightly"]) and r["status"] != cu.RELEASED
                and min(p["start"], p["window"]) <= r["created_at"] < p["end"]]

        def total(keep):
            return sum(r["cost"] for r in live if keep(r))

        return (total(lambda r: r["created_at"] >= p["start"]),
                total(lambda r: p["start"] <= r["created_at"] < p["midnight"]),
                total(lambda r: r["workspace"] == p["sponsor"] and p["start"] <= r["created_at"] < p["midnight"]),
                total(lambda r: r["workspace"] == p["sponsor"] and p["window"] <= r["created_at"] < p["midnight"]),
                total(lambda r: self._nightly_job(r, p["nightly"]) and r["created_at"] >= p["midnight"]),
                len({r["user_id"] for r in live
                     if r["workspace"] == p["sponsor"] and r["user_id"] is not None and r["created_at"] >= p["start"]}))

    def execute(self, sql, params=()):
        db = self.db
        if sql == cu._DDL or sql == "CREATE SCHEMA IF NOT EXISTS cloud_llm":
            self.result = None
        elif sql == cu._SQL_LOCK:
            db.locks.append(params[0])
            self.locked = True
        elif sql == cu._SQL_SUM:
            self.result = (self._sum(*params),)
        elif sql == cu._SQL_SUM_USER:
            self.result = (self._sum(*params),)
        elif sql == cu._SQL_BOOKS:
            self.result = self._books(params)
        elif sql == cu._SQL_RESERVE:
            workspace, feature, user_id, ref, estimate, cost = params
            row = dict(id=len(db.rows) + 1, workspace=workspace, feature=feature, user_id=user_id, ref=ref,
                       status=cu.RESERVED, cost=cost, web=0, created_at=db.now(), model="", tokens=(0, 0, 0, 0, 0),
                       parts=[])
            db.rows.append(row)
            self.result = (row["id"],)
        elif sql == cu._SQL_SETTLE:
            row = next((r for r in db.rows if r["id"] == params[-1] and r["status"] == cu.RESERVED), None)
            if row:
                row.update(status=cu.SETTLED, model=params[0], web=params[6], cost=params[7], tokens=tuple(params[1:6]),
                           parts=json.loads(params[8]))
            self.result = (row["id"],) if row else None
        elif sql == cu._SQL_ROW_FOR_UPDATE:
            row = next((r for r in db.rows if r["id"] == params[0]), None)
            self.result = (row["status"], row["cost"], row["created_at"], row["workspace"], row["feature"],
                           row["user_id"], row["ref"]) if row else None
        elif sql == cu._SQL_SETTLE_RESERVED:
            row = next((r for r in db.rows if r["id"] == params[1] and r["status"] == cu.RESERVED), None)
            if row:
                row.update(status=cu.SETTLED, parts=json.loads(params[0]))
            self.result = (row["cost"],) if row else None
        elif sql == cu._SQL_RELEASE:
            row = next((r for r in db.rows if r["id"] == params[0] and r["status"] == cu.RESERVED), None)
            if row:
                row.update(status=cu.RELEASED, cost=0)
            self.result = (row["id"],) if row else None
        elif sql == cu._SQL_NOTICE:
            key = tuple(params)
            self.result = None if key in db.notices else (params[2],)
            db.notices.add(key)
        elif sql == cu._SQL_BY_FEATURE:
            totals = {}
            for r in db.rows:
                if r["workspace"] in params[2] and r["status"] != cu.RELEASED and params[0] <= r["created_at"] < params[1]:
                    key = (r["workspace"], r["feature"])
                    totals[key] = totals.get(key, 0) + r["cost"]
            self.rows_out = sorted(((ws, f, usd) for (ws, f), usd in totals.items()), key=lambda t: -t[2])
        elif sql == cu._SQL_TOP_USERS:
            totals = {}
            for r in db.rows:
                if (r["workspace"] == params[0] and r["user_id"] and r["status"] != cu.RELEASED
                        and params[1] <= r["created_at"] < params[2]):
                    totals[r["user_id"]] = totals.get(r["user_id"], 0) + r["cost"]
            self.rows_out = sorted(totals.items(), key=lambda t: -t[1])[: params[3]]
        elif sql == cu._SQL_BY_REFS:
            totals = {}
            for r in db.rows:
                if r["workspace"] in params[0] and r["status"] != cu.RELEASED and r["ref"] in params[1]:
                    fresh, cached, write_5m, write_1h, out = r["tokens"]
                    usd, tokens_in, cache, tokens_out = totals.get(r["ref"], (0, 0, 0, 0))
                    totals[r["ref"]] = (usd + r["cost"], tokens_in + fresh + cached + write_5m + write_1h, cache + cached,
                                        tokens_out + out)
            self.rows_out = [(ref, *values) for ref, values in totals.items()]
        elif sql == cu._SQL_WEB_TODAY:
            db.web_checks_locked.append(self.locked)

            def count(r):
                return (r["web"] if r["status"] == cu.SETTLED
                        else 1 if r["status"] == cu.RESERVED and r["feature"] == "web_fallback" else 0)

            today = [r for r in db.rows if r["created_at"] >= params["midnight"]
                     and r["workspace"] in (params["sponsor"], params["nightly"])]
            self.result = (sum(count(r) for r in today if not self._nightly_job(r, params["nightly"])),
                           sum(count(r) for r in today if self._nightly_job(r, params["nightly"])))
        else:
            raise AssertionError(f"假表不認得這條語句：{sql[:60]}")


class CostTests(unittest.TestCase):
    def test_openai_counts_cached_reads_writes_and_reasoning_only_once(self):
        usage = {"input_tokens": 100, "output_tokens": 50, "output_tokens_details": {"reasoning_tokens": 30},
                 "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 40,
                                          "cache_write_tokens_details": {"ttl_30m_tokens": 10, "ttl_12h_tokens": 30}}}
        part = cu.openai_part_from_usage("m-a", usage)
        self.assertEqual(part, cu.UsagePart("m-a", 40, 20, 10, 30, 50))
        self.assertAlmostEqual(cu.cost_usd([part], PRICES), (40 * 2 + 20 * 0.1 + 10 * 2.5 + 30 * 4 + 50 * 10) / 1_000_000)
        for details, short, long in (
            ({"cache_write_tokens": 40}, 40, 0),
            ({"cache_write_tokens_details": {"ttl_30m_tokens": 10, "ttl_12h_tokens": 30}}, 10, 30),
            ({"cache_write_tokens": 40, "cache_write_tokens_details": {"ttl_12h_tokens": 30}}, 10, 30),
        ):
            with self.subTest(details=details):
                usage["input_tokens_details"] = details
                self.assertEqual(cu.openai_part_from_usage("m-a", usage), cu.UsagePart("m-a", 60, 0, short, long, 50))
        self.assertEqual(cu.openai_part_from_usage("m-a", {"input_tokens": 90}), cu.UsagePart("m-a", 90))

    def test_each_part_is_priced_by_the_model_that_ran(self):
        parts = [cu.UsagePart("m-a", input_tokens=1_000_000, cache_read_tokens=1_000_000, cache_write_5m_tokens=1_000_000,
                              cache_write_1h_tokens=1_000_000, output_tokens=1_000_000, web_searches=2),
                 cu.UsagePart("m-b", output_tokens=500_000)]
        self.assertAlmostEqual(cu.cost_usd(parts, PRICES), 2 + 0.1 + 2.5 + 4 + 10 + 0.02 + 10)   # 網搜每次 0.01 美元

    def test_usage_from_the_api_becomes_a_part(self):
        split = cu.part_from_usage("m-a", {"input_tokens": 10, "cache_read_input_tokens": 20, "output_tokens": 5,
                                           "cache_creation_input_tokens": 30,
                                           "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20},
                                           "server_tool_use": {"web_search_requests": 2}})
        self.assertEqual(split, cu.UsagePart("m-a", 10, 20, 10, 20, 5, 2))
        unsplit = cu.part_from_usage("m-a", {"cache_creation_input_tokens": 30, "output_tokens": None})
        self.assertEqual(unsplit, cu.UsagePart("m-a", cache_write_5m_tokens=30), "沒分就全算 5 分鐘；缺的、不是數字的當 0")

    def test_cache_writes_missing_from_the_split_are_charged_from_the_total(self):
        def writes(total, write_5m, write_1h):
            part = cu.part_from_usage("m-a", {"cache_creation_input_tokens": total, "cache_creation": {
                "ephemeral_5m_input_tokens": write_5m, "ephemeral_1h_input_tokens": write_1h}})
            return part.cache_write_5m_tokens, part.cache_write_1h_tokens

        # 實測：伺服器端工具連跑好幾步做檔，細項只有第一步的，總數才是全部
        self.assertEqual(writes(789_179, 6_095, 0), (789_179, 0), "差額補進 5 分鐘")
        self.assertEqual(writes(100, 10, 20), (80, 20), "兩格都有數字時差額補進 5 分鐘")
        self.assertEqual(writes(50, 0, 0), (50, 0), "兩格都是 0 時照總數算 5 分鐘")
        self.assertEqual(writes(100, 0, 30), (0, 100), "只有 1 小時有數字時差額補進 1 小時")
        self.assertEqual(writes(30, 10, 20), (10, 20), "細項等於總數照細項")
        self.assertEqual(writes(20, 10, 20), (10, 20), "細項比總數多也照細項，不扣")
        no_total = cu.part_from_usage("m-a", {"cache_creation": {"ephemeral_5m_input_tokens": 10}})
        self.assertEqual((no_total.cache_write_5m_tokens, no_total.cache_write_1h_tokens), (10, 0), "沒給總數照細項")
        iterations = {"iterations": [{"type": "message", "model": "m-a", "cache_creation_input_tokens": 100,
                                      "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 40}}]}
        self.assertEqual(cu.parts_from_usage("m-a", iterations), [cu.UsagePart("m-a", cache_write_1h_tokens=100)],
                         "照 iterations 拆段時每一段也照總數補")

    def test_a_fallback_call_is_split_by_the_model_that_ran(self):
        usage = {"input_tokens": 300, "output_tokens": 70, "server_tool_use": {"web_search_requests": 1},
                 "iterations": [{"type": "message", "model": "m-b", "input_tokens": 100, "output_tokens": 20,
                                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                                {"type": "compaction", "input_tokens": 999, "output_tokens": 9},
                                {"type": "fallback_message", "model": "m-a", "input_tokens": 200, "output_tokens": 50,
                                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}]}
        self.assertEqual(cu.parts_from_usage("m-b", usage),
                         [cu.UsagePart("m-b", input_tokens=100, output_tokens=20),
                          cu.UsagePart("m-a", input_tokens=200, output_tokens=50, web_searches=1)])
        self.assertEqual(cu.parts_from_usage("m-a", {"input_tokens": 5}), [cu.UsagePart("m-a", input_tokens=5)])
        no_model = {"iterations": [{"type": "message", "input_tokens": 1, "output_tokens": 1}]}
        self.assertEqual(cu.parts_from_usage("m-a", no_model)[0].model, "m-a", "message 那段沒寫模型就是請求的那顆")

    def test_a_model_missing_from_the_price_list_is_an_error_not_free(self):
        with self.assertRaises(cu.UnknownModelPrice):
            cu.cost_usd([cu.UsagePart("m-x", output_tokens=1)], PRICES)
        with self.assertRaises(cu.UnknownModelPrice):
            cu.estimate_usd("m-x", PRICES, input_tokens=1, max_tokens=1)
        self.assertTrue(issubclass(cu.UnknownModelPrice, cu.LedgerError))

    def test_the_estimate_prices_all_input_uncached_and_the_whole_output_limit(self):
        self.assertAlmostEqual(cu.estimate_usd("m-a", PRICES, input_tokens=12_000, max_tokens=16_000), 0.024 + 0.16)

    def test_image_input_is_a_subset_for_both_estimate_and_settlement(self):
        # 輸入總數含原圖，只有差額按文字單價計費。
        price = OpenAIConfig().outputs.image_price
        self.assertEqual(price.image_input, 8)
        prices = {"image": price}
        for images, expected in ((0, 0.08), (8_000, 0.104), (10_000, 0.11)):
            with self.subTest(images=images):
                part = cu.UsagePart("image", input_tokens=10_000, image_input_tokens=images, output_tokens=1_000)
                self.assertEqual(cu.cost_usd([part], prices), expected)
                self.assertEqual(cu.estimate_usd("image", prices, input_tokens=10_000,
                                                 image_input_tokens=images, max_tokens=1_000), expected)

    def test_missing_image_rate_and_invalid_counts_cannot_generate_a_quote(self):
        prices = {"image": OpenAIConfig().outputs.image_price}
        for images in (-1, 11, 2.5, True):
            with self.subTest(images=images), self.assertRaises(cu.LedgerError):
                cu.estimate_usd("image", prices, input_tokens=10, image_input_tokens=images, max_tokens=1)
        with self.assertRaisesRegex(cu.UnknownModelPrice, "圖片輸入"):
            cu.estimate_usd("m-a", PRICES, input_tokens=10, image_input_tokens=8, max_tokens=1)
        with self.assertRaisesRegex(cu.UnknownModelPrice, "圖片輸入"):
            cu.cost_usd([cu.UsagePart("m-a", input_tokens=10, image_input_tokens=8)], PRICES)

    def test_unused_image_rate_does_not_change_stored_chat_prices(self):
        self.assertNotIn("image_input", PRICES["m-a"].model_dump())
        config = OpenAIConfig(models=PRICES).model_dump()
        self.assertNotIn("image_input", config["models"]["m-b"])
        self.assertEqual(8, config["outputs"]["image_price"]["image_input"])
        with self.assertRaises(ValueError):
            ClaudeModelPrice(**PRICES["m-a"].model_dump(), image_input=0)


class BillingPeriodTests(unittest.TestCase):
    def at(self, *args):
        return datetime(*args, tzinfo=APP_TZ)

    def test_the_period_starts_at_midnight_on_the_billing_day(self):
        self.assertEqual(cu.billing_period(self.at(2026, 11, 26, 9), 15), (self.at(2026, 11, 15), self.at(2026, 12, 15)))
        self.assertEqual(cu.billing_period(self.at(2026, 11, 15, 0), 15)[0], self.at(2026, 11, 15))

    def test_before_the_billing_day_is_the_previous_period_across_years(self):
        self.assertEqual(cu.billing_period(self.at(2026, 1, 3), 15), (self.at(2025, 12, 15), self.at(2026, 1, 15)))
        self.assertEqual(cu.billing_period(self.at(2026, 12, 20), 15), (self.at(2026, 12, 15), self.at(2027, 1, 15)))

    def test_a_short_month_uses_its_last_day(self):
        self.assertEqual(cu.billing_period(self.at(2027, 3, 1), 31), (self.at(2027, 2, 28), self.at(2027, 3, 31)))
        self.assertEqual(cu.billing_period(self.at(2027, 2, 27), 31), (self.at(2027, 1, 31), self.at(2027, 2, 28)))

    def test_the_billing_day_comes_from_the_runtime_file_and_defaults_to_the_first(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(tmp, "billing.json")
        self.enterContext(mock.patch.object(cu, "BILLING_PATH", path))
        self.assertEqual(cu.billing_day(), 1)
        for value, expected in ((15, 15), (0, 1), (32, 1), ("15", 1), (True, 1)):
            cu.runtime_file.save(path, {"billing_day": value}, backup_dir=os.path.join(tmp, "bak"))
            self.assertEqual(cu.billing_day(), expected, value)
        cu.set_billing_day(31)
        self.assertEqual(cu.billing_day(), 31)
        for wrong in (0, 32, "5", True):
            with self.assertRaises(ValueError):
                cu.set_billing_day(wrong)
        self.assertEqual(cu.billing_day(), 31)


def budget(**overrides):
    """測試用的額度分配：預設不放寬、不留保底，數字小好算。"""
    values = dict(total_usd=1.5, person_usd=1.0, sponsor_share_usd=1.5, nightly_share_usd=0.5, reserve_floor_usd=0.0,
                  reserve_factor=2.0, reserve_window_days=7, relax_last_days=0, web_day_limit=10, web_night_limit=40)
    values.update(overrides)
    return ClaudeBudget(**values)


def books(**overrides):
    values = dict(period_start=datetime(2026, 11, 1, tzinfo=APP_TZ), period_end=datetime(2026, 12, 1, tzinfo=APP_TZ),
                  total=0.0, before_today=0.0, sponsor_before_today=0.0, sponsor_window=0.0, nightly_jobs_today=0.0,
                  sponsors=0)
    values.update(overrides)
    return cu._Books(**values)


class PlanTests(unittest.TestCase):
    """今天的額度怎麼算（純計算，帳的數字直接給）。NOW 是 11/26，這期到 12/01：到期前 5 天、能用 4 天。"""

    def plan(self, books_=None, budget_=None, now=NOW):
        return cu._plan(books_ or books(), budget_ or budget(), now)

    def test_the_last_day_of_the_period_does_not_count(self):
        self.assertEqual(4, self.plan()[0].days_left, "11/26～11/30 五天，最後一天不算")
        self.assertEqual(1, self.plan(now=datetime(2026, 11, 30, 23, 0, tzinfo=APP_TZ))[0].days_left, "最後一天也至少 1")
        self.assertEqual(1, self.plan(now=datetime(2026, 11, 29, 1, 0, tzinfo=APP_TZ))[0].days_left)

    def test_the_sponsor_reserve_follows_recent_spend_within_floor_and_share(self):
        cfg = budget(total_usd=200, sponsor_share_usd=150, nightly_share_usd=50, person_usd=10, reserve_floor_usd=20)
        self.assertEqual(20, self.plan(books(), cfg)[0].sponsor_reserve_usd, "乾爹最近沒用也留保底")
        busy = books(sponsor_window=14.0, sponsor_before_today=14.0)
        self.assertEqual(20, self.plan(busy, cfg)[0].sponsor_reserve_usd, "每天 2 × 4 天 × 2 倍＝16，不到保底")
        busier = books(sponsor_window=70.0, sponsor_before_today=70.0)     # 每天 10 × 4 × 2 = 80
        self.assertEqual(80, self.plan(busier, cfg)[0].sponsor_reserve_usd)
        capped = books(sponsor_window=70.0, sponsor_before_today=140.0)    # 乾爹那份只剩 10
        self.assertEqual(10, self.plan(capped, cfg)[0].sponsor_reserve_usd, "最多留到乾爹那份用完為止")
        over = books(sponsor_window=70.0, sponsor_before_today=160.0)
        self.assertEqual(0, self.plan(over, cfg)[0].sponsor_reserve_usd, "乾爹那份用超過了也不會變負的")

    def test_the_nightly_allowance_splits_whats_left_and_rolls_forward(self):
        cfg = budget(total_usd=200, sponsor_share_usd=150, nightly_share_usd=50, person_usd=10, reserve_floor_usd=20)
        today, allowance = self.plan(books(total=40.0, before_today=40.0, sponsor_before_today=30.0), cfg)
        self.assertEqual(35.0, allowance, "（200 − 40 − 20）÷ 4")
        self.assertEqual(35.0, today.nightly_usd)
        tomorrow, _ = self.plan(books(total=41.0, before_today=41.0, sponsor_before_today=30.0), cfg,
                                datetime(2026, 11, 27, 1, 0, tzinfo=APP_TZ))
        self.assertAlmostEqual(139 / 3, tomorrow.nightly_usd, places=5, msg="昨天只花了 1，沒花完的分到後面三天")
        spent_tonight, allowance = self.plan(books(total=50.0, before_today=40.0, sponsor_before_today=30.0,
                                                   nightly_jobs_today=10.0), cfg)
        self.assertEqual((35.0, 25.0), (allowance, spent_tonight.nightly_usd), "今天的帳照 00:00 算，只扣夜間工作今天花的")
        broke, _ = self.plan(books(total=199.0, before_today=199.0, nightly_jobs_today=3.0), cfg)
        self.assertEqual(0.0, broke.nightly_usd, "錢不夠時是 0，不是負的")

    def test_what_nightly_jobs_can_still_spend_never_exceeds_whats_left(self):
        cfg = budget(total_usd=200, sponsor_share_usd=150, nightly_share_usd=50, person_usd=10, reserve_floor_usd=20)
        last_day = datetime(2026, 11, 29, 1, 0, tzinfo=APP_TZ)                # 還能用 1 天
        busy_day = books(total=175.0, before_today=150.0, sponsor_before_today=100.0)
        today, allowance = self.plan(busy_day, cfg, last_day)
        self.assertEqual(50.0, allowance, "今天整天能花的照 00:00 算：（200 − 150）÷ 1，最後一天不替乾爹留保底")
        self.assertEqual(25.0, today.nightly_usd, "白天乾爹多用了 25，這期只剩 25，報的不比剩下的多")
        tonight, _ = self.plan(books(total=180.0, before_today=150.0, sponsor_before_today=100.0, nightly_jobs_today=5.0),
                               cfg, last_day)
        self.assertEqual(20.0, tonight.nightly_usd, "夜間自己花的 5 也算在已用裡，只扣一次")

    def test_the_last_usable_day_keeps_no_floor_for_sponsors(self):
        cfg = budget(total_usd=200, sponsor_share_usd=150, nightly_share_usd=50, person_usd=10, reserve_floor_usd=20)
        self.assertEqual(20, self.plan(books(), cfg, datetime(2026, 11, 28, 1, 0, tzinfo=APP_TZ))[0].sponsor_reserve_usd,
                         "還能用 2 天：照樣留保底")
        last = self.plan(books(sponsor_window=7.0), cfg, datetime(2026, 11, 29, 1, 0, tzinfo=APP_TZ))[0]
        self.assertEqual(2, last.sponsor_reserve_usd, "只剩今天：只留乾爹最近每天平均的 2 倍，保底 20 不套，不然跟著額度過期")

    def test_the_per_sponsor_cap_relaxes_in_the_last_days(self):
        # 這期 30 天、夜間那份 60＝每天 2；今天還能用 4 天，放寬前先替夜間留 8
        cfg = budget(total_usd=200, sponsor_share_usd=150, nightly_share_usd=60, person_usd=10, relax_last_days=5)
        self.assertEqual(10, self.plan(books(total=50.0), budget(**{**cfg.model_dump(), "relax_last_days": 4}))[0].person_usd,
                         "還沒到最後幾天：照原本的")
        spent = dict(before_today=50.0, sponsor_before_today=20.0, sponsors=2)
        self.assertEqual(81, self.plan(books(total=50.0, **spent), cfg)[0].person_usd,
                         "（200 − 乾爹以外的 30 − 夜間後面 4 天的 8）÷ 用過的 2 人（乾爹已用的 20 也在裡面）")
        self.assertEqual(81, self.plan(books(total=120.0, **spent), cfg)[0].person_usd, "今天白天花的不會讓上限縮")
        self.assertEqual(142, self.plan(books(total=50.0, before_today=50.0), cfg)[0].person_usd, "還沒有人用過時當 1 人")
        self.assertEqual(10, self.plan(books(total=195.0, before_today=195.0, sponsors=3), cfg)[0].person_usd,
                         "放寬不會比原本的少")

    def test_web_limits_grow_with_money_up_to_three_times(self):
        cfg = budget(total_usd=200, sponsor_share_usd=150, nightly_share_usd=50, person_usd=10, reserve_floor_usd=20)
        rich = self.plan(books(), cfg)[0]                                   # 今天這份 45：夠付很多輪
        self.assertEqual((30, 120), (rich.web_day_limit, rich.web_night_limit))
        some = self.plan(books(total=185.0, before_today=185.0, sponsor_before_today=140.0), cfg)[0]   # （15 − 留 10）÷ 4
        self.assertEqual((20, 40), (some.web_day_limit, some.web_night_limit), "白天夠兩輪；夜間連一輪都不到也照基本次數")
        broke = self.plan(books(total=200.0, before_today=200.0), cfg)[0]
        self.assertEqual((10, 40), (broke.web_day_limit, broke.web_night_limit), "沒錢也不比基本次數少")
        self.assertEqual(0, self.plan(books(), budget(web_day_limit=0))[0].web_day_limit)


class LedgerTests(unittest.TestCase):
    """帳本身：預扣、結算、撤銷、門檻提醒、總覽。沒另外設時額度照 `budget()` 的預設（這期總額 1.5、每人 1）。"""

    def setUp(self):
        self.clock = [NOW]
        self.db = FakeDb(lambda: self.clock[0])
        self.budget = budget()
        self.ledger = cu.ClaudeLedger(db=self.db, budget=lambda: self.budget, prices=lambda: PRICES,
                                      now=lambda: self.clock[0])
        self.enterContext(mock.patch.object(cu, "billing_day", lambda: 1))
        # 當成結算日沒設的私訊已經發過：只有專門那個測試看這件事
        self.enterContext(mock.patch.object(cu, "_billing_day_warned", True))
        self.a = cu.Charge(cu.SPONSOR, "sponsor_chat", user_id="111", ref="t1")

    def test_a_reservation_counts_as_spent_until_settled_at_the_real_cost(self):
        reservation = self.ledger.reserve(self.a, 0.5)
        self.assertEqual(self.ledger.spent(cu.SPONSOR, "111"), 0.5)
        self.assertEqual((reservation.period_start, reservation.period_end),
                         (datetime(2026, 11, 1, tzinfo=APP_TZ), datetime(2026, 12, 1, tzinfo=APP_TZ)))
        settled = self.ledger.settle(reservation, [cu.UsagePart("m-a", output_tokens=20_000)])
        self.assertAlmostEqual(settled.cost_usd, 0.2)
        self.assertAlmostEqual(self.ledger.spent(cu.SPONSOR, "111"), 0.2)
        self.ledger.settle(self.ledger.reserve(cu.Charge(cu.NIGHTLY, "knowledge_evening", ref="job-1"), 0.1),
                           [cu.UsagePart("m-a", output_tokens=1_000)])
        self.assertEqual(self.db.locks, ["claude_usage"] * 4, "兩個工作區的預扣與結算都在同一把鎖裡")

    def test_a_sponsor_is_checked_against_their_own_limit_then_the_period_total(self):
        self.ledger.reserve(self.a, 0.9)
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(self.a, 0.2)
        self.assertEqual((ctx.exception.scope, round(ctx.exception.remaining, 6)), ("user", 0.1))
        self.assertEqual("這位乾爹這期的額度不夠（剩 0.10 美元）", ctx.exception.describe())
        other = cu.Charge(cu.SPONSOR, "askai_premium", user_id="222")
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(other, 0.7)
        self.assertEqual(ctx.exception.scope, "pool")
        self.assertEqual("這期的 Claude 總額度不夠（剩 0.60 美元）", ctx.exception.describe())
        self.assertEqual(len(self.db.rows), 1, "擋下的不留預扣")
        unnamed = cu.Charge(cu.SPONSOR, "research")
        self.ledger.reserve(unnamed, 0.6)
        self.assertAlmostEqual(self.ledger.spent(cu.SPONSOR), 1.5)

    def test_sponsors_and_nightly_work_share_one_total(self):
        self.ledger.reserve(self.a, 0.9)
        ambient = cu.Charge(cu.NIGHTLY, "web_fallback", ref="ambient")
        self.ledger.reserve(ambient, 0.5)
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(ambient, 0.2)
        self.assertEqual("pool", ctx.exception.scope, "夜間工作區用掉的也算進這期總額")
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(cu.Charge(cu.SPONSOR, "askai_premium", user_id="222"), 0.2)
        self.assertEqual("pool", ctx.exception.scope, "夜間用掉的，乾爹那邊也沒有了")

    def test_nightly_jobs_are_held_to_todays_allowance(self):
        self.budget = budget(total_usd=100, sponsor_share_usd=60, nightly_share_usd=40, person_usd=20, reserve_floor_usd=10)
        self.clock[0] = datetime(2026, 11, 20, 12, tzinfo=APP_TZ)
        self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=1_400_000)])   # 乾爹 14
        self.clock[0] = datetime(2026, 11, 10, 2, tzinfo=APP_TZ)
        self.ledger.settle(self.ledger.reserve(cu.Charge(cu.NIGHTLY, "knowledge_evening", ref="job-0"), 0.5),
                           [cu.UsagePart("m-a", output_tokens=2_000_000)])                                    # 夜間 20
        self.clock[0] = NOW
        today = self.ledger.budget_today()
        self.assertEqual((4, 16.0, 12.5), (today.days_left, today.sponsor_reserve_usd, today.nightly_usd),
                         "留 min(60 − 14, max(10, 14 ÷ 7 × 4 × 2))；（100 − 34 − 16）÷ 4")
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "knowledge_evening", ref="job-1"), 12.0)
        for charge in (cu.Charge(cu.NIGHTLY, "knowledge_morning", ref="job-2"),
                       cu.Charge(cu.NIGHTLY, "web_fallback", ref="job-1")):
            with self.subTest(charge=charge), self.assertRaises(cu.QuotaExceeded) as ctx:
                self.ledger.reserve(charge, 0.6)
            self.assertEqual(("nightly", 12.5, 0.5), (ctx.exception.scope, ctx.exception.limit,
                                                       round(ctx.exception.remaining, 6)))
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="ambient"), 0.6)
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="hermes"), 0.6)
        self.ledger.reserve(self.a, 0.6)
        today = self.ledger.budget_today()
        self.assertEqual((0.5, 47.8), (today.nightly_usd, today.spent_usd),
                         "插話、認不出是哪件的網搜與乾爹只查總額，不扣夜間今天的")
        self.assertIs(today, self.ledger.last_budget)

    def test_the_budget_numbers_are_read_each_time(self):
        self.ledger.reserve(self.a, 0.9)
        self.budget = budget(person_usd=1.2)
        self.ledger.reserve(self.a, 0.25)
        self.assertEqual(1.2, self.ledger.budget_today().person_usd)
        self.assertEqual(1.2, self.ledger.budget_config().person_usd)

    def test_the_cap_relaxes_for_sponsors_who_spent_this_period(self):
        # 夜間那份設 0：不替夜間留錢，數字好算（替夜間留的那段在 PlanTests）
        self.budget = budget(total_usd=10, sponsor_share_usd=8, nightly_share_usd=0, relax_last_days=7)
        b = cu.Charge(cu.SPONSOR, "askai_premium", user_id="222")
        self.ledger.reserve(self.a, 1.0)
        self.ledger.reserve(b, 1.0)
        self.assertEqual(5.0, self.ledger.budget_today().person_usd, "最後幾天：乾爹這期能用的 10 ÷ 2 人")
        settled = self.ledger.settle(self.ledger.reserve(self.a, 3.5), [cu.UsagePart("m-a", output_tokens=300_000)])
        self.assertEqual([("user:111", 0.8, 5.0, "level")],
                         [(n.scope, n.ratio, round(n.limit, 6), n.kind) for n in settled.notices],
                         "門檻照放寬後的上限：已用 4、上限照樣 5，不因為自己花了就縮；那則已經帶了現在的上限，不另送放寬那則")
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(self.a, 1.1)
        self.assertEqual("user_today", ctx.exception.scope, "放寬後的上限照樣擋，講的是今天的")
        self.ledger.reserve(self.a, 1.0)
        self.ledger.reserve(b, 4.0)
        self.assertAlmostEqual(10.0, self.ledger.budget_today().spent_usd, msg="兩人各用到一半，這期的錢全用得完")

    def test_one_sponsor_in_the_last_days_can_spend_until_the_period_total_stops_them(self):
        self.budget = budget(total_usd=10, sponsor_share_usd=8, nightly_share_usd=2, relax_last_days=7)
        self.clock[0] = datetime(2026, 11, 20, 12, tzinfo=APP_TZ)
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="ambient"), 2.0)
        self.ledger.reserve(self.a, 1.0)
        self.clock[0] = NOW
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="ambient"), 1.0)
        for _ in range(12):
            self.ledger.reserve(self.a, 0.5)
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(self.a, 0.5)
        self.assertEqual("pool", ctx.exception.scope, "上限約 7.7（10 − 乾爹以外的 2 − 替夜間留的）、已用 7：擋人的是這期總額，不是縮掉的上限")
        self.assertAlmostEqual(10.0, self.ledger.budget_today().spent_usd)

    def test_budget_today_accepts_a_naive_time_as_local(self):
        today = self.ledger.budget_today(datetime(2026, 11, 29, 9))
        self.assertEqual(1, today.days_left)

    def test_a_released_reservation_is_not_spent_and_cannot_be_settled(self):
        reservation = self.ledger.reserve(self.a, 0.5)
        self.ledger.release(reservation)
        self.assertEqual(self.ledger.spent(cu.SPONSOR, "111"), 0)
        with self.assertRaises(cu.LedgerError):
            self.ledger.settle(reservation, [cu.UsagePart("m-a", output_tokens=1)])
        with self.assertRaises(cu.LedgerError):
            self.ledger.settle(self.ledger.reserve(self.a, 0.1), [])

    def test_reserving_up_to_what_is_left(self):
        self.ledger.reserve(self.a, 0.5)
        first = self.ledger.reserve_up_to(self.a, 3.0, 0.2)
        self.assertEqual((0.5, 0.5), (first.estimate_usd, self.db.rows[-1]["cost"]),
                         "想要 3、這位乾爹只剩 0.5：照剩的預扣")
        self.assertEqual(cu.RESERVED, self.db.rows[-1]["status"])
        b = cu.Charge(cu.SPONSOR, "claude_document", user_id="222", ref="t2")
        second = self.ledger.reserve_up_to(b, 3.0, 0.2)
        self.assertEqual(0.5, second.estimate_usd, "另一位的個人上限還有 1，但這期總額只剩 1.5 − 1.0")
        rows = len(self.db.rows)
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve_up_to(cu.Charge(cu.SPONSOR, "claude_document", user_id="333"), 3.0, 0.2)
        self.assertEqual(("pool", 0.0, 0.2), (ctx.exception.scope, ctx.exception.remaining, ctx.exception.estimate),
                         "擋下時講最緊的那個上限")
        self.assertEqual(rows, len(self.db.rows), "擋下的不留預扣")
        self.assertEqual(["claude_usage"] * 4, self.db.locks, "跟一般預扣同一把鎖")

    def test_reserving_up_to_stops_at_the_personal_limit_first(self):
        self.budget = budget(total_usd=100, sponsor_share_usd=60, nightly_share_usd=40, person_usd=1.0)
        self.ledger.reserve(self.a, 0.9)
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve_up_to(self.a, 1.5, 0.2)
        self.assertEqual(("user", 0.1), (ctx.exception.scope, round(ctx.exception.remaining, 6)))
        taken = self.ledger.reserve_up_to(cu.Charge(cu.SPONSOR, "claude_document", user_id="222"), 1.5, 0.2)
        self.assertEqual(1.0, taken.estimate_usd, "總額還很多時照個人上限夾")
        wanted = self.ledger.reserve_up_to(cu.Charge(cu.SPONSOR, "claude_document", user_id="333"), 0.4, 0.2)
        self.assertEqual(0.4, wanted.estimate_usd, "剩的比想要的多就照想要的")

    def test_reserving_up_to_keeps_room_for_the_rest_of_the_round(self):
        """做檔的預扣替同一輪接著要送的請求留 `keep`：最緊的那個上限扣掉 keep 才是能預扣的；不夠最少的連 keep 一起講。"""
        self.budget = budget(total_usd=100, sponsor_share_usd=60, nightly_share_usd=40, person_usd=2.0)
        document = cu.Charge(cu.SPONSOR, "claude_document", user_id="111", ref="t1")
        taken = self.ledger.reserve_up_to(document, 1.5, 0.2, keep=1.0)
        self.assertEqual(1.0, taken.estimate_usd, "個人剩 2、留 1：照 1 預扣")
        follow_up = self.ledger.reserve(self.a, 0.9)
        self.assertEqual(0.9, follow_up.estimate_usd, "同一輪寫回答的那則還預扣得到")
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve_up_to(cu.Charge(cu.SPONSOR, "claude_document", user_id="111", ref="t2"), 1.5, 0.2,
                                      keep=1.0)
        self.assertEqual(("user", 1.2), (ctx.exception.scope, round(ctx.exception.estimate, 6)), "最少的加上留的")

    def test_an_interrupted_reservation_is_settled_at_the_reserved_amount(self):
        reservation = self.ledger.reserve_up_to(self.a, 0.85, 0.2)
        settled, now_settled = self.ledger.settle_reserved(reservation.id)
        self.assertTrue(now_settled)
        self.assertEqual(0.85, settled.cost_usd)
        self.assertEqual([("user:111", 0.8)], [(n.scope, n.ratio) for n in settled.notices], "門檻照算")
        row = self.db.rows[-1]
        self.assertEqual((cu.SETTLED, 0.85, [{"interrupted": True}]), (row["status"], row["cost"], row["parts"]))
        again = self.ledger.settle_reserved(reservation.id)
        self.assertEqual((0.85, [], False), (again[0].cost_usd, again[0].notices, again[1]), "結過的不再結")
        released = self.ledger.reserve(self.a, 0.05)
        self.ledger.release(released)
        self.assertIsNone(self.ledger.settle_reserved(released.id))
        self.assertIsNone(self.ledger.settle_reserved(999))

    def test_an_interrupted_reservation_stays_in_the_period_it_was_made(self):
        self.ledger.reserve(cu.Charge(cu.SPONSOR, "askai_premium", user_id="222"), 0.5)
        reservation = self.ledger.reserve_up_to(self.a, 0.9, 0.2)
        self.clock[0] = datetime(2026, 12, 2, 9, tzinfo=APP_TZ)
        settled, now_settled = self.ledger.settle_reserved(reservation.id)
        self.assertTrue(now_settled)
        self.assertEqual([("pool", 0.8)], [(n.scope, n.ratio) for n in settled.notices],
                         "門檻照開單那一期算（總額 1.4／1.5）；那一期已經結束，個人的不發")
        self.assertEqual(0.0, self.ledger.spent(cu.SPONSOR, "111"), "新的一期沒有算到它")
        self.clock[0] = NOW
        self.assertEqual(0.9, self.ledger.spent(cu.SPONSOR, "111"))

    def test_each_notice_level_is_returned_once_per_period_and_scope(self):
        first = self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=85_000)])
        self.assertEqual([(n.scope, n.ratio) for n in first.notices], [("user:111", 0.8)])
        again = self.ledger.settle(self.ledger.reserve(self.a, 0.05), [cu.UsagePart("m-a", output_tokens=1_000)])
        self.assertEqual(again.notices, [])
        both = self.ledger.settle(self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="ambient"), 0.6),
                                  [cu.UsagePart("m-a", output_tokens=65_000)])   # 總額 0.86＋0.65＝1.51
        self.assertEqual([(n.scope, n.ratio) for n in both.notices], [("pool", 0.8), ("pool", 1.0)],
                         "一次跨過兩個門檻兩個都回；夜間用的也算進總額")
        self.clock[0] = datetime(2026, 12, 2, tzinfo=APP_TZ)
        fresh = self.ledger.settle(self.ledger.reserve(self.a, 0.9), [cu.UsagePart("m-a", output_tokens=85_000)])
        self.assertEqual([(n.scope, n.ratio) for n in fresh.notices], [("user:111", 0.8)], "新的一期重新提醒")
        self.budget = budget(notice_ratios=(0.5,))
        self.clock[0] = datetime(2027, 1, 2, tzinfo=APP_TZ)
        half = self.ledger.settle(self.ledger.reserve(self.a, 0.6), [cu.UsagePart("m-a", output_tokens=55_000)])
        self.assertEqual([("user:111", 0.5)], [(n.scope, n.ratio) for n in half.notices], "門檻照設定檔")

    def test_the_owner_hears_about_the_total_but_not_about_one_sponsor(self):
        emitted = []
        self.enterContext(mock.patch.object(cu.owner_alerts, "emit", lambda kind, key, text, *, severity:
                                            emitted.append((kind, key, severity, text))))
        settled = asyncio.run(self.ledger.asettle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=85_000)]))
        self.assertEqual(["user:111"], [n.scope for n in settled.notices], "個人的門檻照樣交回呼叫端")
        self.assertEqual([], emitted, "個人的門檻不通知群主")
        asyncio.run(self.ledger.asettle(self.ledger.reserve(cu.Charge(cu.SPONSOR, "askai_premium", user_id="222"), 0.4),
                                        [cu.UsagePart("m-a", output_tokens=36_000)]))
        asyncio.run(self.ledger.asettle(self.ledger.reserve(cu.Charge(cu.NIGHTLY, "knowledge_evening", ref="job-1"), 0.29),
                                        [cu.UsagePart("m-a", output_tokens=29_000)]))
        self.assertEqual([("claude_budget", "pool", "warning"), ("claude_budget", "pool", "error")], [e[:3] for e in emitted])
        self.assertEqual(["Claude 這期的總額度用到 80%（$1.21／$1.5）", "Claude 這期的總額度用完了（$1.50／$1.5）"],
                         [e[3] for e in emitted])

    def test_in_the_relaxed_days_a_sponsors_notices_are_daily_and_say_today(self):
        self.budget = budget(total_usd=10, sponsor_share_usd=8, nightly_share_usd=0, person_usd=1.0, relax_last_days=7)
        self.clock[0] = datetime(2026, 11, 20, 12, tzinfo=APP_TZ)               # 還沒到最後 7 天
        before = self.ledger.settle(self.ledger.reserve(self.a, 1.0), [cu.UsagePart("m-a", output_tokens=100_000)])
        self.assertEqual([(0.8, False), (1.0, False)], [(n.ratio, n.relaxed) for n in before.notices])
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(self.a, 0.1)
        self.assertEqual("user", ctx.exception.scope)
        self.clock[0] = NOW                                                      # 最後 5 天：上限放寬成 10
        first = self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=50_000)])
        self.assertEqual([("raised", 10.0)], [(n.kind, n.limit) for n in first.notices], "放寬前用完的人，放寬後第一次用到時說一次")
        again = self.ledger.settle(self.ledger.reserve(self.a, 0.1), [cu.UsagePart("m-a", output_tokens=10_000)])
        self.assertEqual([], again.notices, "放寬那句這期只說一次")
        busy = self.ledger.settle(self.ledger.reserve(self.a, 7.0), [cu.UsagePart("m-a", output_tokens=700_000)])
        self.assertEqual([(0.8, True)], [(n.ratio, n.relaxed) for n in busy.notices if n.scope == "user:111"],
                         "放寬前發過的 80% 不擋今天的")
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(self.a, 2.0)
        self.assertEqual("user_today", ctx.exception.scope, "放寬期間擋下時講今天的")
        self.clock[0] = NOW + timedelta(days=1)
        tomorrow = self.ledger.settle(self.ledger.reserve(self.a, 0.1), [cu.UsagePart("m-a", output_tokens=10_000)])
        self.assertEqual([0.8], [n.ratio for n in tomorrow.notices if n.scope == "user:111"], "上限每天重算：門檻每天各算一次")

    def test_a_settle_after_midnight_keeps_the_next_periods_notices(self):
        # 上一期最後一天（放寬中）預扣、過了 00:00 才結算：記提醒的日子留在上一期，不然撞掉新一期整期的個人門檻
        self.budget = budget(total_usd=10, sponsor_share_usd=8, nightly_share_usd=0, person_usd=1.0, relax_last_days=7)
        self.clock[0] = datetime(2026, 11, 30, 23, 50, tzinfo=APP_TZ)
        late = self.ledger.reserve(self.a, 8.5)
        self.clock[0] = datetime(2026, 12, 1, 0, 5, tzinfo=APP_TZ)
        settled = self.ledger.settle(late, [cu.UsagePart("m-a", output_tokens=850_000)])
        self.assertEqual([], [n for n in settled.notices if n.scope == "user:111"],
                         "那一期已經結束：放寬的提醒講的是過去的「今天」，不發")
        self.clock[0] = datetime(2026, 12, 5, 12, tzinfo=APP_TZ)
        fresh = self.ledger.settle(self.ledger.reserve(self.a, 0.85), [cu.UsagePart("m-a", output_tokens=85_000)])
        self.assertEqual([(0.8, False)], [(n.ratio, n.relaxed) for n in fresh.notices if n.scope == "user:111"],
                         "新一期照樣發 80%")

    def test_a_settle_after_the_period_sends_no_personal_notice(self):
        # 沒放寬也一樣：上一期最後一天預扣、過了 00:00 才結算，個人的提醒不發；這期總額照舊通知群主
        self.budget = budget(total_usd=1.0, sponsor_share_usd=1.0, nightly_share_usd=0, person_usd=1.0)
        self.clock[0] = datetime(2026, 11, 30, 23, 50, tzinfo=APP_TZ)
        late = self.ledger.reserve(self.a, 0.9)
        self.clock[0] = datetime(2026, 12, 1, 0, 5, tzinfo=APP_TZ)
        settled = self.ledger.settle(late, [cu.UsagePart("m-a", output_tokens=90_000)])
        self.assertEqual(["pool"], [n.scope for n in settled.notices])

    def test_moving_the_billing_day_keeps_the_new_periods_notices(self):
        # 放寬中每天記的提醒跟每期一次的鍵分開：把結算日改到記過的那天，新一期照樣發 80%
        self.budget = budget(total_usd=10, sponsor_share_usd=8, nightly_share_usd=0, person_usd=1.0, relax_last_days=7)
        self.clock[0] = datetime(2026, 11, 25, 23, 50, tzinfo=APP_TZ)
        late = self.ledger.reserve(self.a, 8.5)
        self.clock[0] = datetime(2026, 11, 26, 0, 5, tzinfo=APP_TZ)
        daily = self.ledger.settle(late, [cu.UsagePart("m-a", output_tokens=850_000)])
        self.assertEqual([(0.8, True)], [(n.ratio, n.relaxed) for n in daily.notices
                                         if n.scope == "user:111" and n.kind == "level"], "放寬中，記在 11/26 那天")
        self.clock[0] = datetime(2026, 11, 26, 12, tzinfo=APP_TZ)
        with mock.patch.object(cu, "billing_day", lambda: 26):           # 結算日改成 26 號：新一期從 11/26 起
            fresh = self.ledger.settle(self.ledger.reserve(self.a, 0.85), [cu.UsagePart("m-a", output_tokens=85_000)])
        self.assertEqual([(0.8, False)], [(n.ratio, n.relaxed) for n in fresh.notices if n.scope == "user:111"],
                         "新一期照樣發 80%")

    def test_on_the_last_day_a_used_up_cap_says_a_new_period_starts_tomorrow(self):
        # 這期最後一天放寬的上限用完：明天已經是新的一期、上限回到原本的，不是照這期剩下的錢重算
        self.budget = budget(total_usd=10, sponsor_share_usd=8, nightly_share_usd=0, person_usd=1.0, relax_last_days=7)
        self.clock[0] = datetime(2026, 11, 30, 12, tzinfo=APP_TZ)
        self.assertTrue(self.ledger.budget_today().last_day)
        settled = self.ledger.settle(self.ledger.reserve(self.a, 9.5), [cu.UsagePart("m-a", output_tokens=1_000_000)])
        [full] = [n for n in settled.notices if n.scope == "user:111" and n.ratio == 1.0]
        self.assertEqual("你今天的乾爹額度用完了（$10.00／$10），明天開始新的一期，上限回到 $1。", cu.notice_line(full))
        self.assertEqual([], [n for n in settled.notices if n.kind == "raised"], "同一筆不再另送放寬那則，免得兩句矛盾")
        raised = cu.Notice("user:111", 0.0, 1.2, 10.0, relaxed=True, kind="raised", last_day=True, base_usd=1.0)
        self.assertEqual("乾爹額度放寬了：現在上限 $10（已用 $1.20；這期最後幾天上限每天重算），明天開始新的一期，上限回到 $1。",
                         cu.notice_line(raised))
        self.clock[0] = datetime(2026, 11, 29, 12, tzinfo=APP_TZ)
        self.assertFalse(self.ledger.budget_today().last_day)

    def test_a_cap_the_last_days_do_not_raise_is_still_this_periods(self):
        # 最後幾天算出來的不比原本的多（乾爹多、錢少）：上限沒放寬，擋下講「這期的」，明天也還是用不了
        self.budget = budget(total_usd=10, sponsor_share_usd=10, nightly_share_usd=0, person_usd=6.0, relax_last_days=7)
        self.clock[0] = NOW - timedelta(days=1)
        self.ledger.reserve(self.a, 1.0)
        self.ledger.reserve(cu.Charge(cu.SPONSOR, "askai_premium", user_id="222"), 1.0)
        self.clock[0] = NOW
        today = self.ledger.budget_today()
        self.assertEqual((6.0, False), (today.person_usd, today.relaxed), "10 ÷ 2 人＝5，不比原本的 6 多")
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(self.a, 5.5)
        self.assertEqual("user", ctx.exception.scope)

    def test_a_sponsor_held_back_before_the_relaxed_days_hears_the_new_cap(self):
        # 放寬前被預扣擋下（已用 9.8／10）、沒真的到過原本的上限；放寬後這一筆讓他超過 10：告訴他現在的上限
        self.budget = budget(total_usd=100, sponsor_share_usd=90, nightly_share_usd=0, person_usd=10.0, relax_last_days=7)
        self.clock[0] = datetime(2026, 11, 20, 12, tzinfo=APP_TZ)
        self.ledger.settle(self.ledger.reserve(self.a, 9.8), [cu.UsagePart("m-a", output_tokens=980_000)])
        with self.assertRaises(cu.QuotaExceeded):
            self.ledger.reserve(self.a, 0.5)
        self.clock[0] = NOW
        later = self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=50_000)])
        self.assertEqual([("raised", 100.0)], [(n.kind, n.limit) for n in later.notices if n.scope == "user:111"])
        again = self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=50_000)])
        self.assertEqual([], [n for n in again.notices if n.kind == "raised"], "這期一次")

    def test_a_sponsor_gets_their_own_notices_in_words(self):
        notices = [cu.Notice("user:111", 0.8, 8.02, 10.0), cu.Notice("pool", 0.8, 80.0, 100.0),
                   cu.Notice("user:222", 1.0, 10.3, 10.0), cu.Notice("user:111", 1.0, 10.04, 10.0)]
        mine = cu.personal_notices(notices, 111)
        self.assertEqual([("user:111", 0.8), ("user:111", 1.0)], [(n.scope, n.ratio) for n in mine])
        self.assertEqual(["你這期的乾爹額度已用到 80%（$8.02／$10）。",
                          "你這期的乾爹基本額度用完了（$10.04／$10），下次結算日重置。"],
                         [cu.notice_line(n) for n in mine])
        relaxed = [cu.Notice("user:111", 0.8, 40.0, 48.5, relaxed=True), cu.Notice("user:111", 1.0, 48.6, 48.5, relaxed=True),
                   cu.Notice("user:111", 0.0, 10.2, 48.5, relaxed=True, kind="raised")]
        self.assertEqual(["你今天的乾爹額度已用到 80%（$40.00／$48.50）。",
                          "你今天的乾爹額度用完了（$48.60／$48.50），明天會照這期剩下的錢重算上限。",
                          "乾爹額度放寬了：現在上限 $48.50（已用 $10.20；這期最後幾天上限每天重算），明天會照這期剩下的錢重算上限。"],
                         [cu.notice_line(n) for n in relaxed], "放寬期間：講今天的、明天重算，不叫人等到下次結算日")

    def test_notice_lines_are_only_the_sponsors_own_in_order(self):
        notices = [cu.Notice("user:111", 0.8, 8.02, 10.0), cu.Notice("pool", 0.8, 80.0, 100.0),
                   cu.Notice("user:222", 1.0, 10.3, 10.0), cu.Notice("user:111", 1.0, 10.04, 10.0)]
        self.assertEqual(["你這期的乾爹額度已用到 80%（$8.02／$10）。",
                          "你這期的乾爹基本額度用完了（$10.04／$10），下次結算日重置。"],
                         cu.notice_lines(notices, 111), "這期總額與別人的門檻不給他看")
        self.assertEqual(["你這期的乾爹基本額度用完了（$10.30／$10），下次結算日重置。"],
                         cu.notice_lines(iter(notices), "222"), "id 是字串、門檻是一次性的迭代器也照算")
        self.assertEqual([], cu.notice_lines(notices, 333))

    def test_each_threads_cost_is_summed_across_periods(self):
        thread = cu.Charge(cu.SPONSOR, "sponsor_chat", user_id="111", ref="501")
        self.ledger.settle(self.ledger.reserve(thread, 0.05), [cu.UsagePart("m-a", output_tokens=1_000)])
        self.clock[0] = datetime(2026, 12, 2, tzinfo=APP_TZ)
        self.ledger.settle(self.ledger.reserve(thread, 0.05), [cu.UsagePart("m-a", output_tokens=2_000)])
        self.ledger.reserve(cu.Charge(cu.SPONSOR, "web_fallback", user_id="111", ref="501"), 0.03)
        self.ledger.release(self.ledger.reserve(thread, 0.5))
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "nightly", ref="501"), 0.2)
        spent = asyncio.run(self.ledger.aspent_by_refs([501, "502"]))
        self.assertEqual(["501"], list(spent), "沒花過的串不列；夜間同名的 ref 不算")
        self.assertAlmostEqual(0.06, spent["501"], msg="跨期加總、預扣算進去、撤銷的不算")
        self.assertEqual({}, self.ledger.spent_by_refs([]), "沒有串就不查")

    def test_usage_by_refs_reads_one_workspace_with_tokens(self):
        job = cu.Charge(cu.NIGHTLY, "nightly", ref="nightly-r1-b1")
        self.ledger.settle(self.ledger.reserve(job, 0.2), [cu.UsagePart("m-a", input_tokens=100, cache_read_tokens=900,
                                                                       cache_write_5m_tokens=50, output_tokens=300)])
        self.ledger.reserve(job, 0.1)
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="nightly-r1-b1"), 0.03)
        self.ledger.reserve(cu.Charge(cu.SPONSOR, "research", user_id="111", ref="nightly-r1-b1"), 0.5)
        used = asyncio.run(self.ledger.ausage_by_refs(["nightly-r1-b1", "nightly-r1-b2"], workspace=cu.NIGHTLY))
        self.assertEqual(["nightly-r1-b1"], list(used))
        usage = used["nightly-r1-b1"]
        self.assertEqual((1050, 900, 300), (usage.input_tokens, usage.cache_read_tokens, usage.output_tokens),
                         "輸入含讀快取與寫快取，讀快取另列")
        settled = cu.cost_usd([cu.UsagePart("m-a", input_tokens=100, cache_read_tokens=900, cache_write_5m_tokens=50,
                                            output_tokens=300)], PRICES)
        self.assertAlmostEqual(settled + 0.1 + 0.03, usage.usd, msg="預扣中的照估計、網搜備援記在那件的也算；乾爹工作區同名的不算")
        with self.assertRaises(ValueError):
            self.ledger.usage_by_refs(["x"], workspace="其他")

    def test_web_searches_today_count_settled_calls_and_web_fallbacks_in_flight_since_midnight(self):
        self.clock[0] = NOW - timedelta(days=1)
        self.ledger.settle(self.ledger.reserve(self.a, 0.05), [cu.UsagePart("m-a", web_searches=3)])
        self.clock[0] = NOW
        self.ledger.settle(self.ledger.reserve(self.a, 0.05), [cu.UsagePart("m-a", web_searches=2)])
        self.ledger.reserve(self.a, 0.05)
        self.assertEqual(self.ledger.web_searches_today(), cu.WebSearches(day=2), "別的功能還在預扣：不算")
        web = cu.Charge(cu.NIGHTLY, "web_fallback", ref="hermes")
        self.ledger.reserve(web, 0.08)
        self.ledger.release(self.ledger.reserve(web, 0.08))
        self.assertEqual(self.ledger.web_searches_today(), cu.WebSearches(day=3),
                         "網搜備援送出了、還沒結算的先算一次（同時打進來的才不會一起超過上限）；撤銷的不算；"
                         "認不出是哪件的算白天")
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="job-1"), 0.08)
        self.ledger.settle(self.ledger.reserve(cu.Charge(cu.NIGHTLY, "knowledge_morning", ref="job-2"), 0.08),
                           [cu.UsagePart("m-a", web_searches=2)])
        self.ledger.reserve(cu.Charge(cu.SPONSOR, "web_fallback", user_id="111", ref="job-3"), 0.08)
        self.assertEqual(self.ledger.web_searches_today(), cu.WebSearches(day=4, night=3),
                         "夜間工作（夜間工作區裡工作編號開頭的、夜間工作的功能）另外數；交辦研究的算白天")

    def test_settling_and_the_summary_remember_the_latest_usage(self):
        self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=30_000)])
        self.assertEqual(self.ledger.last_used["user:111"], (0.3, 1.0))
        self.assertEqual(self.ledger.last_used["pool"], (0.3, 1.5))
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "knowledge_evening", ref="job-1"), 0.2)
        summary = self.ledger.summary()
        self.assertEqual(self.ledger.last_used["pool"], (0.5, 1.5), "總額含夜間")
        self.assertIs(summary.budget, self.ledger.last_budget)

    def test_the_summary_totals_workspaces_features_and_top_sponsors(self):
        b = cu.Charge(cu.SPONSOR, "askai_premium", user_id="222")
        self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=30_000, web_searches=1)])
        self.ledger.settle(self.ledger.reserve(b, 0.5), [cu.UsagePart("m-a", output_tokens=40_000)])
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "nightly"), 0.2)
        self.ledger.release(self.ledger.reserve(self.a, 0.1))
        summary = self.ledger.summary(top=1)
        self.assertAlmostEqual(summary.workspace_usd[cu.SPONSOR], 0.71)
        self.assertAlmostEqual(summary.workspace_usd[cu.NIGHTLY], 0.2)
        self.assertEqual([(ws, f) for ws, f, _ in summary.by_feature],
                         [(cu.SPONSOR, "askai_premium"), (cu.SPONSOR, "sponsor_chat"), (cu.NIGHTLY, "nightly")])
        self.assertEqual([uid for uid, _ in summary.top_users], ["222"])
        self.assertEqual(summary.web_searches_today, cu.WebSearches(day=1))
        self.assertEqual(summary.period_start, datetime(2026, 11, 1, tzinfo=APP_TZ))
        self.assertAlmostEqual(summary.budget.spent_usd, 0.91)
        self.assertAlmostEqual(asyncio.run(self.ledger.asummary()).workspace_usd[cu.SPONSOR], 0.71)

    def test_database_errors_become_ledger_errors(self):
        self.db.fail = True
        with self.assertRaises(cu.LedgerError) as ctx:
            self.ledger.reserve(self.a, 0.1)
        self.assertEqual(str(ctx.exception), "OperationalError: could not connect")
        self.assertIsInstance(ctx.exception.__cause__, psycopg2.Error)
        with self.assertRaises(cu.LedgerError):
            self.ledger.budget_today()

    def test_an_unset_billing_day_is_told_to_the_owner_once_until_it_is_set(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(cu, "BILLING_PATH", os.path.join(tmp, "billing.json")))
        self.enterContext(mock.patch.object(cu, "_billing_day_warned", False))
        emitted, resolved = [], []
        self.enterContext(mock.patch.object(cu.owner_alerts, "emit", lambda kind, key, text, *, severity:
                                            emitted.append((kind, key, severity, text))))
        self.enterContext(mock.patch.object(cu.owner_alerts, "resolve", lambda kind, key: resolved.append((kind, key))))
        self.assertFalse(cu.billing_day_set())
        asyncio.run(self.ledger.areserve(self.a, 0.1))
        asyncio.run(self.ledger.areserve(self.a, 0.1))
        self.assertEqual([("claude_budget", "billing_day", "warning")], [e[:3] for e in emitted], "一個行程只私訊一次")
        self.assertIn("設定結算日", emitted[0][3])
        cu.set_billing_day(6)
        self.assertTrue(cu.billing_day_set())
        self.assertEqual([("claude_budget", "billing_day")], resolved, "設了就解除")

    def test_credit_running_out_early_is_told_to_the_owner(self):
        emitted = []
        self.enterContext(mock.patch.object(cu.owner_alerts, "emit", lambda kind, key, text, *, severity:
                                            emitted.append((kind, key, severity, text))))
        self.ledger.reserve(self.a, 0.5)
        asyncio.run(self.ledger.anote_credit_out())
        self.assertEqual([("claude_budget", "credit_early", "warning")], [e[:3] for e in emitted])
        self.assertIn("帳上這期才用了 $0.50（總額 $1.5）", emitted[0][3])
        self.assertIn("結算日設錯", emitted[0][3])
        emitted.clear()
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="ambient"), 0.9)
        asyncio.run(self.ledger.anote_credit_out())
        self.assertEqual([("claude_budget", "credit_early")], [e[:2] for e in emitted], "1.40／1.5 不到 97%：照樣講")
        emitted.clear()
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "web_fallback", ref="ambient"), 0.06)
        asyncio.run(self.ledger.anote_credit_out())
        self.assertEqual([], emitted, "帳上用到 97% 以上（1.46／1.5）：帳本來就差一點，當成正常用完，不用另外講")
        self.db.fail = True
        with self.assertLogs(cu.logger, "WARNING"):
            asyncio.run(self.ledger.anote_credit_out())
        self.assertEqual([], emitted)

    def test_an_unknown_workspace_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            cu.Charge("weekend", "x")

    def test_which_charges_are_nightly_jobs(self):
        self.assertEqual(("knowledge_evening", "knowledge_morning"), cu.NIGHTLY_JOB_FEATURES)
        for charge, expected in ((cu.Charge(cu.NIGHTLY, "knowledge_evening", ref="job-1"), True),
                                 (cu.Charge(cu.NIGHTLY, "knowledge_morning"), True),
                                 (cu.Charge(cu.NIGHTLY, "web_fallback", ref="job-9"), True),
                                 (cu.Charge(cu.NIGHTLY, "web_fallback", ref="ambient"), False),
                                 (cu.Charge(cu.NIGHTLY, "web_fallback", ref="hermes"), False),
                                 (cu.Charge(cu.NIGHTLY, "web_fallback"), False),
                                 (cu.Charge(cu.SPONSOR, "research", user_id="1", ref="job-2"), False)):
            with self.subTest(charge=charge):
                self.assertEqual(expected, cu.is_nightly_job(charge))

    def test_sponsor_ids_are_stored_as_integers_and_must_be_numbers(self):
        """表裡的 Discord id 存整數（跟乾爹串、夜間資料庫一致）；程式這邊照舊傳字串，不是數字的在建 Charge 時就擋。"""
        self.ledger.reserve(self.a, 0.1)
        self.ledger.reserve(cu.Charge(cu.SPONSOR, "web_fallback", user_id=""), 0.1)
        self.assertEqual([row["user_id"] for row in self.db.rows], [111, None])
        self.assertIn("BIGINT", self.db_column("user_id"))
        with self.assertRaises(ValueError):
            cu.Charge(cu.SPONSOR, "sponsor_chat", user_id="someone")

    def db_column(self, name):
        return next(line for line in cu._DDL.splitlines() if line.strip().startswith(name + " "))

    def test_async_calls_run_on_the_ledger_thread(self):
        seen = []
        real = self.ledger.reserve

        def spy(charge, estimate):
            seen.append(threading.current_thread().name)
            return real(charge, estimate)

        self.ledger.reserve = spy
        reservation = asyncio.run(self.ledger.areserve(self.a, 0.1))
        asyncio.run(self.ledger.asettle(reservation, [cu.UsagePart("m-a", output_tokens=1_000)]))
        self.assertTrue(seen[0].startswith("claude-ledger"))
        self.assertAlmostEqual(asyncio.run(self.ledger.aspent(cu.SPONSOR, "111")), 0.01)
        self.assertEqual(asyncio.run(self.ledger.aweb_searches_today()), cu.WebSearches())
        self.assertAlmostEqual(asyncio.run(self.ledger.abudget_today()).spent_usd, 0.01)
        asyncio.run(self.ledger.arelease(self.ledger.reserve(self.a, 0.1)))
        self.assertAlmostEqual(self.ledger.spent(cu.SPONSOR, "111"), 0.01)


class ProviderTests(unittest.TestCase):
    """用兩個不同結算日和價目表，驗證換供應商不會多拿一份額度、也不會把另一家的錢扣掉。"""

    def setUp(self):
        self.now = NOW
        self.db = FakeDb(lambda: self.now)
        self.base = budget()
        self.openai = OpenAIConfig(billing_day=15, models={"m-a": PRICES["m-b"]},
                                   budget=budget(total_usd=2, person_usd=2, relax_last_days=30))
        self.enterContext(mock.patch.object(cu, "_openai_config", lambda: self.openai))
        self.enterContext(mock.patch.object(cu, "billing_day", lambda: 1))
        self.enterContext(mock.patch.object(cu, "_billing_day_warned", True))
        self.emit = self.enterContext(mock.patch.object(cu.owner_alerts, "emit"))
        self.ledger = cu.ClaudeLedger(db=self.db, budget=lambda: self.base, prices=lambda: PRICES, now=lambda: self.now)
        self.a = cu.Charge(cu.SPONSOR, "sponsor_chat", user_id="111", ref="t")
        self.b = cu.Charge(cu.SPONSOR, "sponsor_chat", user_id="111", ref="t", provider="openai")

    def test_only_the_authorized_claude_document_uses_its_price_snapshot(self):
        # 製檔途中模型下架仍可結算，這筆價格不能借給另一顆模型、另一家供應商或一般對話。
        snapshot = {"m-old": PRICES["m-a"]}
        doc = replace(self.a, feature=cu.FEATURE_CLAUDE_DOCUMENT)
        sent = replace(self.ledger.reserve_up_to(doc, 0.25, 0.1), claude_document_price=snapshot)
        with self.assertRaises(cu.UnknownModelPrice):
            self.ledger.settle(sent, [cu.UsagePart("m-b", output_tokens=10_000)])
        parts = [cu.UsagePart("m-old", output_tokens=10_000)]
        self.assertAlmostEqual(self.ledger.settle(sent, parts).cost_usd, 0.1)
        for charge in (self.a, replace(doc, provider="openai")):
            other = replace(self.ledger.reserve(charge, 0.25), claude_document_price=snapshot)
            with self.subTest(charge=charge), self.assertRaises(cu.UnknownModelPrice):
                self.ledger.settle(other, parts)

    def test_openai_settles_at_the_sent_price_even_if_the_model_is_repriced_or_removed(self):
        # 模擬轉送端點在送出時記下當時的單價。串流還沒結束就換價，下一筆才用新價。
        def sent():
            reservation = asyncio.run(self.ledger.areserve(self.b, 0.25))
            return replace(reservation, openai_price={"m-a": self.openai.models["m-a"]})

        parts = [cu.UsagePart("m-a", output_tokens=10_000)]
        first = sent()
        self.openai.models["m-a"] = PRICES["m-a"]
        self.assertAlmostEqual(asyncio.run(self.ledger.asettle(first, parts)).cost_usd, 0.2)
        second = sent()
        del self.openai.models["m-a"]
        self.assertAlmostEqual(asyncio.run(self.ledger.asettle(second, parts)).cost_usd, 0.1)
        self.assertAlmostEqual(self.ledger.spent(cu.SPONSOR, "111"), 0.3)

    def test_the_sent_price_never_pays_for_a_different_model(self):
        reservation = replace(self.ledger.reserve(self.b, 0.25), openai_price={"m-b": PRICES["m-b"]})
        with self.assertRaises(cu.UnknownModelPrice):
            self.ledger.settle(reservation, [cu.UsagePart("m-a", output_tokens=10_000)])

    def test_image_details_do_not_inflate_the_thread_token_total(self):
        image = replace(self.b, feature=cu.FEATURE_OPENAI_IMAGE)
        reserved = replace(self.ledger.reserve(image, 0.2), openai_price={"image": self.openai.outputs.image_price})
        parts = [cu.UsagePart("image", input_tokens=10_000, image_input_tokens=8_000, output_tokens=1_000),
                 cu.UsagePart("image", input_tokens=200)]
        self.assertEqual(self.ledger.settle(reserved, parts).cost_usd, 0.105)
        self.assertEqual(self.ledger.usage_by_refs(["t"])["t"], cu.RefUsage(0.105, 10_200, 0, 1_000))
        self.assertEqual(self.ledger.spent(cu.SPONSOR, "111"), 0.105)
        self.assertEqual(self.ledger.summary(provider="openai").by_feature, [(cu.SPONSOR, "openai_image", 0.105)])
        billed, text = self.db.rows[0]["parts"]
        self.assertEqual(billed.get("image_input_tokens"), 8_000)
        self.assertEqual(billed["input_tokens"], 10_000)
        self.assertNotIn("image_input_tokens", text)

    def test_one_document_container_counts_once_toward_both_notice_thresholds(self):
        # 模型費合計 0.77，連同這次做檔的容器費才剛好到兩邊的八成。
        self.openai.budget = budget(total_usd=1, sponsor_share_usd=1)
        doc = replace(self.b, feature=cu.FEATURE_OPENAI_DOCUMENT)
        reservation = replace(self.ledger.reserve(doc, 0.95), openai_tool_usd=0.03)
        parts = [cu.UsagePart("m-a", output_tokens=n) for n in (20_000, 18_500)]
        paid = asyncio.run(self.ledger.asettle(reservation, parts))
        self.assertEqual(0.8, paid.cost_usd)
        self.assertEqual([("user:111", 0.8), ("openai_pool", 0.8)], [(n.scope, n.ratio) for n in paid.notices])
        self.emit.assert_called_once()
        self.assertEqual("openai_pool", self.emit.call_args.args[1])
        self.assertEqual([None, 0.03], [p.get("openai_tool_usd") for p in self.db.rows[0]["parts"]])
        self.assertEqual([(cu.SPONSOR, "openai_document", 0.8)], self.ledger.summary(provider="openai").by_feature)
        self.assertEqual(cu.WebSearches(), self.ledger.web_searches_today(provider="openai"))
        with self.assertRaises(cu.QuotaExceeded) as personal:
            self.ledger.reserve(self.a, 0.21)
        self.assertEqual("user", personal.exception.scope)
        with self.assertRaises(cu.QuotaExceeded) as pool:
            self.ledger.reserve(replace(self.b, feature=cu.FEATURE_OPENAI_IMAGE, user_id="222"), 0.21)
        self.assertEqual("pool", pool.exception.scope)

    def test_invalid_container_fees_leave_the_reservation_untouched(self):
        doc = replace(self.b, feature=cu.FEATURE_OPENAI_DOCUMENT)
        invalid = [(doc, fee) for fee in (-0.01, float("inf"), float("nan"), True, 1.01)]
        invalid += [(replace(doc, provider="claude"), 0.03), (self.b, 0.03),
                    (replace(self.b, feature=cu.FEATURE_OPENAI_IMAGE), 0.03)]
        for charge, fee in invalid:
            with self.subTest(charge=charge, fee=fee), mock.patch.object(self.db, "rows", []):
                reservation = replace(self.ledger.reserve(charge, 1.0), openai_tool_usd=fee)
                with self.assertRaises(cu.LedgerError):
                    self.ledger.settle(reservation, [cu.UsagePart("m-a", output_tokens=100)])
                row = self.db.rows[-1]
                self.assertEqual((cu.RESERVED, 1.0), (row["status"], row["cost"]))

    def test_image_price_is_independent_of_the_chat_model_and_an_interruption_never_bills_twice(self):
        image = replace(self.b, feature=cu.FEATURE_OPENAI_IMAGE)
        reservation = replace(self.ledger.reserve(image, 0.2), openai_price={"image": PRICES["m-a"]})
        self.ledger.settle(reservation, [cu.UsagePart("image", output_tokens=10_000)])
        self.assertEqual([(cu.SPONSOR, "openai_image", 0.1)], self.ledger.summary(provider="openai").by_feature)
        for charge in (image, replace(self.b, feature=cu.FEATURE_OPENAI_DOCUMENT)):
            reservation = self.ledger.reserve(charge, 0.15)
            for first in (True, False):
                settled, changed = asyncio.run(self.ledger.asettle_reserved(reservation.id))
                self.assertEqual((0.15, first), (settled.cost_usd, changed))
        self.assertAlmostEqual(0.4, self.ledger.spent(cu.SPONSOR, "111"))
        self.assertAlmostEqual(0.4, self.ledger.budget_today(provider="openai").spent_usd)
        self.assertEqual(0, self.ledger.budget_today().spent_usd)

    def test_switching_does_not_refresh_the_sponsors_quota(self):
        self.ledger.reserve(self.a, 0.6)
        with self.assertRaises(cu.QuotaExceeded) as rejected:
            self.ledger.reserve(self.b, 0.5)
        self.assertEqual(("user", 1), (rejected.exception.scope, rejected.exception.limit))
        r = self.ledger.reserve_up_to(self.b, 1, 0.2)
        self.assertAlmostEqual(r.estimate_usd, 0.4)
        with self.assertRaises(cu.QuotaExceeded):
            self.ledger.reserve(self.a, 0.1)
        self.assertEqual(["sponsor", "openai_sponsor"], [row["workspace"] for row in self.db.rows])
        self.assertEqual(["claude_usage"] * 4, self.db.locks, "兩家同時預扣也要排同一把鎖")
        self.ledger.release(r)
        self.assertAlmostEqual(asyncio.run(self.ledger.aspent(cu.SPONSOR, "111")), 0.6)
        with self.assertRaises(ValueError):
            cu.Charge(cu.SPONSOR, "sponsor_chat", provider="other")

    def test_only_claude_can_spend_beyond_the_shared_base(self):
        self.base = budget(total_usd=10, nightly_share_usd=0, relax_last_days=7)
        self.ledger.reserve(self.b, 1.0)
        self.ledger.reserve(self.a, 2.0)
        self.assertTrue(self.ledger.budget_today().relaxed)
        api = asyncio.run(self.ledger.abudget_today(provider="openai"))
        self.assertEqual((1, 1, 2, False), (api.person_usd, api.spent_usd, api.total_usd, api.relaxed))
        with self.assertRaises(cu.QuotaExceeded) as rejected:
            self.ledger.reserve(self.b, 0.1)
        self.assertEqual("user", rejected.exception.scope)

    def test_billing_days_reset_the_pool_and_the_sponsors_quota_independently(self):
        self.now = NOW.replace(day=14)
        old = self.ledger.reserve(self.b, 0.85)
        self.now = NOW
        self.assertEqual(15, self.ledger.period(provider="openai")[0].day)
        self.assertEqual(0, self.ledger.budget_today(provider="openai").spent_usd, "這家的總額已重置")
        with self.assertRaises(cu.QuotaExceeded):
            self.ledger.reserve(self.b, 0.2)
        settled = self.ledger.settle(old, [cu.UsagePart("m-a", output_tokens=42_500)])
        self.assertEqual([("user:111", 0.8)], [(n.scope, n.ratio) for n in settled.notices], "乾爹仍在同一期")
        fresh = self.ledger.reserve(self.b, 0.15)
        self.now = NOW.replace(month=12, day=1)
        self.assertEqual(0, self.ledger.spent(cu.SPONSOR, "111"))
        self.assertEqual(0.15, self.ledger.budget_today(provider="openai").spent_usd, "這家要等十五號才重置")
        previous = self.ledger.settle(fresh, [cu.UsagePart("m-a", output_tokens=7_500)])
        self.assertFalse(previous.notices, "舊的個人週期已過，不補提醒")
        self.ledger.reserve(self.b, 1.0)

    def test_no_billing_day_keeps_one_pool_across_months_and_blocks_automatic_work(self):
        self.openai = OpenAIConfig(billing_day=0, models=self.openai.models, budget=self.openai.budget)
        self.ledger.reserve(self.b, 1.0)
        self.now = NOW.replace(month=12)
        self.ledger.reserve(self.b, 1.0)
        self.now = NOW.replace(year=2027, month=1)
        today = self.ledger.budget_today(provider="openai")
        self.assertEqual((2, 0, 0), (today.spent_usd, today.nightly_usd, today.days_left))
        self.assertEqual(0, self.ledger.spent(cu.SPONSOR, "111"), "乾爹基本額度仍照原本的結算日重置")
        with self.assertRaises(cu.QuotaExceeded) as rejected:
            self.ledger.reserve(self.b, 0.1)
        self.assertEqual("pool", rejected.exception.scope)
        self.openai.budget = budget(total_usd=10)
        for feature, ref in (("knowledge_morning", None), ("knowledge_evening", "askai"), ("web_fallback", None),
                             ("web_fallback", "hermes"), ("web_fallback", "job-1")):
            with self.assertRaises(cu.QuotaExceeded) as blocked:
                self.ledger.reserve(cu.Charge(cu.NIGHTLY, feature, ref=ref, provider="openai"), 0.01)
            self.assertEqual("nightly", blocked.exception.scope)
        self.openai.billing_day = 15
        self.assertEqual(0, self.ledger.budget_today(provider="openai").spent_usd)
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "knowledge_morning", provider="openai"), 0.01)

    def test_before_the_billing_day_is_known_local_search_uses_only_the_basic_daytime_limit(self):
        self.openai.billing_day = 0
        self.openai.budget = budget(total_usd=200, web_day_limit=2, web_night_limit=3)
        today = self.ledger.budget_today(provider="openai")
        self.assertEqual((2, 0, 0), (today.web_day_limit, today.web_night_limit, today.nightly_usd))
        askai = cu.Charge(cu.NIGHTLY, "web_fallback", ref="askai", provider="openai")
        ambient = replace(askai, ref="ambient")
        sponsor = replace(self.b, feature="web_fallback")
        first = self.ledger.reserve(askai, 0.05)
        self.assertEqual((0, 2), (first.web_used_before, first.web_limit))
        paid = self.ledger.settle(first, [cu.UsagePart("m-a", output_tokens=1000, web_searches=1)])
        self.assertAlmostEqual(paid.cost_usd, 0.03, "模型花 0.02 美元，網搜另收 0.01 美元")
        second = self.ledger.reserve(ambient, 0.05)
        self.assertEqual((1, 2), (second.web_used_before, second.web_limit))
        with self.assertRaises(cu.QuotaExceeded) as full:
            self.ledger.reserve(sponsor, 0.02)
        self.assertEqual("web_day", full.exception.scope, "乾爹、插話和本地 /askai 共用這家白天的次數")
        self.assertEqual(0, self.ledger.spent(cu.SPONSOR, "111"), "白天使用夜間金鑰不扣乾爹個人的錢")
        self.ledger.release(second)
        retried = self.ledger.reserve(sponsor, 0.03)
        self.assertEqual(1, retried.web_used_before)
        self.ledger.settle(retried, [cu.UsagePart("m-a", web_searches=0)])
        self.assertEqual(cu.WebSearches(day=1), self.ledger.web_searches_today(provider="openai"))
        self.now += timedelta(days=1)
        self.assertEqual(cu.WebSearches(), self.ledger.web_searches_today(provider="openai"))
        self.assertAlmostEqual(self.ledger.budget_today(provider="openai").spent_usd, 0.03)
        self.openai.budget = budget(total_usd=1.5)
        with self.assertRaises(cu.QuotaExceeded) as pool:
            self.ledger.reserve(ambient, 1.48)
        self.assertEqual("pool", pool.exception.scope, "白天次數重置仍要受未換期的總額限制")

    def test_web_limits_separate_both_providers_and_nightly_jobs(self):
        self.openai.budget = budget(total_usd=2, web_day_limit=2, web_night_limit=1)
        today = self.ledger.budget_today(provider="openai")
        self.assertEqual((2, 1), (today.web_day_limit, today.web_night_limit))
        night = cu.Charge(cu.NIGHTLY, "web_fallback", ref="job-1", provider="openai")
        reserved = self.ledger.reserve(night, 0.02)
        self.assertEqual((0, 1), (reserved.web_used_before, reserved.web_limit))
        with self.assertRaises(cu.QuotaExceeded) as full:
            self.ledger.reserve_up_to(night, 0.02, 0.01)
        self.assertEqual("web_night", full.exception.scope)
        self.assertIn("剩 0 次", full.exception.describe())
        self.assertNotIn("美元", str(full.exception))
        self.ledger.settle(reserved, [cu.UsagePart("m-a", web_searches=1)])
        self.ledger.reserve(replace(night, ref="askai"), 0.02)
        self.ledger.reserve(replace(self.a, feature="web_fallback"), 0.02)
        self.assertEqual(cu.WebSearches(day=1), asyncio.run(self.ledger.aweb_searches_today()))
        expected = cu.WebSearches(day=1, night=1)
        self.assertEqual(expected, asyncio.run(self.ledger.aweb_searches_today(provider="openai")))
        self.assertEqual(expected, asyncio.run(self.ledger.asummary(provider="openai")).web_searches_today)
        self.assertEqual(cu.WebSearches(day=1), self.ledger.summary().web_searches_today)
        self.openai.budget = budget(web_day_limit=0)
        self.now += timedelta(days=1)
        with self.assertRaises(cu.QuotaExceeded) as disabled:
            self.ledger.reserve(replace(night, ref="ambient"), 0.02)
        self.assertEqual(("web_day", 0, 0), (disabled.exception.scope, disabled.exception.used, disabled.exception.limit))

    def test_only_one_concurrent_search_can_reserve_the_last_slot(self):
        # 兩件都在預查時看到還能搜。預扣要在同一把鎖裡重查，才不會一起送出、也不會漏發最後一次提醒。
        self.openai.billing_day = 0
        self.openai.budget = budget(web_day_limit=1)
        web = cu.Charge(cu.NIGHTLY, "web_fallback", ref="askai", provider="openai")

        async def race():
            checks = await asyncio.gather(*(self.ledger.aweb_searches_today(provider="openai") for _ in range(2)))
            self.assertEqual([cu.WebSearches()] * 2, checks)
            return await asyncio.gather(*(self.ledger.areserve(web, 0.03) for _ in range(2)), return_exceptions=True)

        results = asyncio.run(race())
        self.assertCountEqual([cu.Reservation, cu.QuotaExceeded], map(type, results))
        self.assertEqual(["claude_usage"] * 2, self.db.locks)
        self.assertEqual([False, False, True, True], self.db.web_checks_locked, "兩件預查後都在預扣的交易內拿鎖重查")
        self.assertEqual(1, len(self.db.rows))
        self.assertEqual(cu.WebSearches(day=1), self.ledger.web_searches_today(provider="openai"))

    def test_summaries_are_separate_but_a_threads_cost_and_tokens_are_combined(self):
        self.ledger.settle(self.ledger.reserve(self.a, 0.2), [cu.UsagePart("m-a", output_tokens=20_000)])
        saved = self.ledger.last_budget
        paid = self.ledger.settle(self.ledger.reserve(self.b, 0.4), [cu.UsagePart("m-a", output_tokens=20_000)])
        self.assertEqual(0.4, paid.cost_usd, "同一個模型名在兩家的單價不同")
        nightly = cu.Charge(cu.NIGHTLY, "web_fallback", ref="t", provider="openai")
        self.ledger.reserve(nightly, 0.1)
        summary = asyncio.run(self.ledger.asummary(provider="openai"))
        self.assertIs(saved, self.ledger.last_budget)
        self.assertEqual((0.5, 2), self.ledger.last_used["openai_pool"])
        self.assertEqual({cu.SPONSOR: 0.4, cu.NIGHTLY: 0.1}, summary.workspace_usd)
        self.assertEqual([("111", 0.4)], summary.top_users)
        self.assertEqual([(cu.SPONSOR, "sponsor_chat", 0.2)], self.ledger.summary().by_feature)
        self.assertEqual(cu.WebSearches(), self.ledger.web_searches_today())
        ref = self.ledger.usage_by_refs(["t"])["t"]
        self.assertEqual(40_000, ref.output_tokens)
        self.assertAlmostEqual(0.6, ref.usd)

    def test_pool_notices_stay_separate_even_when_the_billing_days_match(self):
        self.openai.billing_day = 1
        self.openai.budget = budget()
        for charge in (self.a, self.b):
            r = self.ledger.reserve(cu.Charge(cu.SPONSOR, "research", provider=charge.provider), 1.3)
            settled, changed = asyncio.run(self.ledger.asettle_reserved(r.id))
            self.assertTrue(changed)
            self.assertEqual([0.8], [n.ratio for n in settled.notices])
            with self.assertRaises(cu.QuotaExceeded) as rejected:
                self.ledger.reserve(charge, 0.3)
            self.assertEqual("pool", rejected.exception.scope)
            self.assertIn("OpenAI" if charge is self.b else "Claude", rejected.exception.describe())
        self.assertEqual(["pool", "openai_pool"], [call.args[1] for call in self.emit.call_args_list])
        self.assertIn("OpenAI", self.emit.call_args.args[2])

    def test_personal_notices_do_not_repeat_when_switching_providers(self):
        self.ledger.reserve(self.a, 0.4)
        first = self.ledger.settle(self.ledger.reserve(self.b, 0.45), [cu.UsagePart("m-a", output_tokens=22_500)])
        self.assertEqual([("user:111", 0.8)], [(n.scope, n.ratio) for n in first.notices])
        again = self.ledger.settle(self.ledger.reserve(self.a, 0.1), [cu.UsagePart("m-a", output_tokens=10_000)])
        self.assertFalse(again.notices)
        self.emit.assert_not_called()

    def test_zero_budget_and_unpriced_models_never_borrow_from_claude(self):
        self.openai.budget = budget(total_usd=0, nightly_share_usd=0, sponsor_share_usd=0, person_usd=0)
        with self.assertRaises(cu.QuotaExceeded) as rejected:
            self.ledger.reserve(self.b, 0)
        self.assertEqual("pool", rejected.exception.scope)
        self.openai.budget = budget()
        r = self.ledger.reserve(self.b, 0.3)
        with self.assertRaises(cu.UnknownModelPrice):
            self.ledger.settle(r, [cu.UsagePart("m-b", output_tokens=10_000)])
        self.assertEqual(0.3, self.ledger.budget_today(provider="openai").spent_usd, "查不到單價仍保留預扣")
        self.assertEqual(0, self.ledger.budget_today().spent_usd)


class TestModeGuardTests(unittest.TestCase):
    def test_a_ledger_without_a_fake_db_refuses_and_no_keys_are_around(self):
        with self.assertRaises(RuntimeError):
            cu.ClaudeLedger(prices=lambda: PRICES).spent(cu.SPONSOR)
        self.assertEqual([key for key in os.environ if key.startswith(("CLAUDE_", "ANTHROPIC_", "OPENAI_"))], [])


if __name__ == "__main__":
    unittest.main()
