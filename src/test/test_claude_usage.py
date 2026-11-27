"""Claude 的用量帳與額度（`services/claude_usage.py`）。

守的底線：
  - API 的 usage 轉成一段用量：快取寫入有分 5 分鐘、1 小時就照分，沒分全算 5 分鐘；網搜次數；缺的欄位當 0
  - 計價照每段實際跑的模型（官方換手時一次呼叫有好幾段）：輸入、快取讀、快取寫（5 分鐘、1 小時）、輸出各照各的價，
    網搜每次 0.01 美元；價目表沒有那顆模型就丟錯，不當成 0。預扣的估計輸入照沒有快取算、輸出照上限算
  - 一期從結算日 00:00 起算：結算日還沒到算上一期；小月沒有那一天用月底；跨年接得上；結算日沒設或寫錯當成 1 號；
    設結算日只收 1～31 的整數
  - 總覽：兩個工作區各自加總、各功能多的在前、花最多的乾爹只列乾爹的、今天的網搜次數
  - 預扣前查的上限：乾爹查個人再查總池（沒給人只查總池），夜間只查夜間；估計加已用超過就丟 QuotaExceeded，
    帶哪一個、還剩多少，而且不留預扣；預扣在同一個工作區的鎖裡做
  - 預扣照估計算進已用；結算照實際；撤銷後不算、也不能再結算；結算不到那一筆丟 LedgerError
  - 用到 8 成、10 成各提醒一次：同一期同一個對象同一個門檻只回一次，一次跨過兩個門檻兩個都回
  - 乾爹總池、夜間的門檻（async 結算時）通知群主：8 成是提醒、用完是警報；個人的不通知群主，交回呼叫端，
    挑得出某位乾爹自己的、有一句給他看的話（幾成、用完了要等下一期）
  - 資料庫的例外換成 LedgerError；async 版本在帳自己的執行緒上跑
  - 今天的網搜次數只算結算過、今天 00:00（本機時區）以後的
  - 測試模式：沒注入資料庫的帳直接丟錯（寫不到正式的帳），環境裡沒有 Claude 與 Anthropic 的金鑰

資料庫用記憶體裡的假表（照這個模組的幾條語句的意思做）；語句本身在 Postgres 的暫存表上另外實跑過。

執行：
    cd src && python -m unittest test.test_claude_usage -v
"""
import asyncio
import contextlib
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import psycopg2  # noqa: E402

from services import claude_usage as cu  # noqa: E402
from sys_settings.llm_settings import ClaudeModelPrice, ClaudeSettings  # noqa: E402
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
    def __init__(self, db: FakeDb):
        self.db = db
        self.result = None
        self.rows_out = []

    def fetchone(self):
        return self.result

    def fetchall(self):
        return list(self.rows_out)

    def _sum(self, workspace, start, end, user_id=None):
        return sum(r["cost"] for r in self.db.rows if r["workspace"] == workspace and r["status"] != cu.RELEASED
                   and start <= r["created_at"] < end and (user_id is None or r["user_id"] == user_id))

    def execute(self, sql, params=()):
        db = self.db
        if sql == cu._DDL or sql == "CREATE SCHEMA IF NOT EXISTS cloud_llm":
            self.result = None
        elif sql == cu._SQL_LOCK:
            db.locks.append(params[0])
        elif sql == cu._SQL_SUM:
            self.result = (self._sum(*params),)
        elif sql == cu._SQL_SUM_USER:
            self.result = (self._sum(*params),)
        elif sql == cu._SQL_RESERVE:
            workspace, feature, user_id, ref, estimate, cost = params
            row = dict(id=len(db.rows) + 1, workspace=workspace, feature=feature, user_id=user_id, ref=ref,
                       status=cu.RESERVED, cost=cost, web=0, created_at=db.now(), model="", tokens=(0, 0, 0, 0, 0))
            db.rows.append(row)
            self.result = (row["id"],)
        elif sql == cu._SQL_SETTLE:
            row = next((r for r in db.rows if r["id"] == params[-1] and r["status"] == cu.RESERVED), None)
            if row:
                row.update(status=cu.SETTLED, model=params[0], web=params[6], cost=params[7], tokens=tuple(params[1:6]))
            self.result = (row["id"],) if row else None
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
                if r["status"] != cu.RELEASED and params[0] <= r["created_at"] < params[1]:
                    key = (r["workspace"], r["feature"])
                    totals[key] = totals.get(key, 0) + r["cost"]
            self.rows_out = sorted(((ws, f, usd) for (ws, f), usd in totals.items()), key=lambda t: -t[2])
        elif sql == cu._SQL_TOP_USERS:
            totals = {}
            for r in db.rows:
                if (r["workspace"] == cu.SPONSOR and r["user_id"] and r["status"] != cu.RELEASED
                        and params[0] <= r["created_at"] < params[1]):
                    totals[r["user_id"]] = totals.get(r["user_id"], 0) + r["cost"]
            self.rows_out = sorted(totals.items(), key=lambda t: -t[1])[: params[2]]
        elif sql == cu._SQL_BY_REFS:
            totals = {}
            for r in db.rows:
                if r["workspace"] == params[0] and r["status"] != cu.RELEASED and r["ref"] in params[1]:
                    fresh, cached, write_5m, write_1h, out = r["tokens"]
                    usd, tokens_in, cache, tokens_out = totals.get(r["ref"], (0, 0, 0, 0))
                    totals[r["ref"]] = (usd + r["cost"], tokens_in + fresh + cached + write_5m + write_1h, cache + cached,
                                        tokens_out + out)
            self.rows_out = [(ref, *values) for ref, values in totals.items()]
        elif sql == cu._SQL_WEB_TODAY:
            self.result = (sum(r["web"] if r["status"] == cu.SETTLED
                               else 1 if r["status"] == cu.RESERVED and r["feature"] == "web_fallback" else 0
                               for r in db.rows if r["created_at"] >= params[0]),)
        else:
            raise AssertionError(f"假表不認得這條語句：{sql[:60]}")


class CostTests(unittest.TestCase):
    def test_each_part_is_priced_by_the_model_that_ran(self):
        parts = [cu.UsagePart("m-a", input_tokens=1_000_000, cache_read_tokens=1_000_000, cache_write_5m_tokens=1_000_000,
                              cache_write_1h_tokens=1_000_000, output_tokens=1_000_000, web_searches=2),
                 cu.UsagePart("m-b", output_tokens=500_000)]
        self.assertAlmostEqual(cu.cost_usd(parts, PRICES), 2 + 0.1 + 2.5 + 4 + 10 + 0.02 + 10)

    def test_usage_from_the_api_becomes_a_part(self):
        split = cu.part_from_usage("m-a", {"input_tokens": 10, "cache_read_input_tokens": 20, "output_tokens": 5,
                                           "cache_creation_input_tokens": 30,
                                           "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20},
                                           "server_tool_use": {"web_search_requests": 2}})
        self.assertEqual(split, cu.UsagePart("m-a", 10, 20, 10, 20, 5, 2))
        unsplit = cu.part_from_usage("m-a", {"cache_creation_input_tokens": 30, "output_tokens": None})
        self.assertEqual(unsplit, cu.UsagePart("m-a", cache_write_5m_tokens=30), "沒分就全算 5 分鐘；缺的、不是數字的當 0")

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


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.clock = [NOW]
        self.db = FakeDb(lambda: self.clock[0])
        settings = ClaudeSettings(sponsor_person_usd=1.0, sponsor_pool_usd=1.5, nightly_usd=0.5)
        self.ledger = cu.ClaudeLedger(db=self.db, settings=settings, prices=lambda: PRICES, now=lambda: self.clock[0])
        self.enterContext(mock.patch.object(cu, "billing_day", lambda: 1))
        self.a = cu.Charge(cu.SPONSOR, "sponsor_chat", user_id="111", ref="t1")

    def test_a_reservation_counts_as_spent_until_settled_at_the_real_cost(self):
        reservation = self.ledger.reserve(self.a, 0.5)
        self.assertEqual(self.ledger.spent(cu.SPONSOR, "111"), 0.5)
        self.assertEqual((reservation.period_start, reservation.period_end),
                         (datetime(2026, 11, 1, tzinfo=APP_TZ), datetime(2026, 12, 1, tzinfo=APP_TZ)))
        settled = self.ledger.settle(reservation, [cu.UsagePart("m-a", output_tokens=20_000)])
        self.assertAlmostEqual(settled.cost_usd, 0.2)
        self.assertAlmostEqual(self.ledger.spent(cu.SPONSOR, "111"), 0.2)
        self.assertEqual(self.db.locks, [f"claude_usage:{cu.SPONSOR}"] * 2, "預扣與結算都在工作區的鎖裡")

    def test_a_sponsor_is_checked_against_their_own_limit_then_the_pool(self):
        self.ledger.reserve(self.a, 0.9)
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(self.a, 0.2)
        self.assertEqual((ctx.exception.scope, round(ctx.exception.remaining, 6)), ("user", 0.1))
        other = cu.Charge(cu.SPONSOR, "askai_premium", user_id="222")
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(other, 0.7)
        self.assertEqual(ctx.exception.scope, "pool")
        self.assertEqual(len(self.db.rows), 1, "擋下的不留預扣")
        unnamed = cu.Charge(cu.SPONSOR, "research")
        self.ledger.reserve(unnamed, 0.6)
        self.assertAlmostEqual(self.ledger.spent(cu.SPONSOR), 1.5)

    def test_nightly_work_has_its_own_limit(self):
        self.ledger.reserve(self.a, 0.9)
        nightly = cu.Charge(cu.NIGHTLY, "nightly", ref="job-1")
        self.ledger.reserve(nightly, 0.5)
        with self.assertRaises(cu.QuotaExceeded) as ctx:
            self.ledger.reserve(nightly, 0.01)
        self.assertEqual(ctx.exception.scope, "nightly")

    def test_a_released_reservation_is_not_spent_and_cannot_be_settled(self):
        reservation = self.ledger.reserve(self.a, 0.5)
        self.ledger.release(reservation)
        self.assertEqual(self.ledger.spent(cu.SPONSOR, "111"), 0)
        with self.assertRaises(cu.LedgerError):
            self.ledger.settle(reservation, [cu.UsagePart("m-a", output_tokens=1)])
        with self.assertRaises(cu.LedgerError):
            self.ledger.settle(self.ledger.reserve(self.a, 0.1), [])

    def test_each_notice_level_is_returned_once_per_period_and_scope(self):
        first = self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=85_000)])
        self.assertEqual([(n.scope, n.ratio) for n in first.notices], [("user:111", 0.8)])
        again = self.ledger.settle(self.ledger.reserve(self.a, 0.05), [cu.UsagePart("m-a", output_tokens=1_000)])
        self.assertEqual(again.notices, [])
        both = self.ledger.settle(self.ledger.reserve(cu.Charge(cu.SPONSOR, "askai_premium", user_id="222"), 0.6),
                                  [cu.UsagePart("m-a", output_tokens=65_000)])   # 總池 0.86＋0.65＝1.51
        self.assertEqual([(n.scope, n.ratio) for n in both.notices], [("pool", 0.8), ("pool", 1.0)],
                         "一次跨過兩個門檻兩個都回；這個人自己還沒到")
        self.clock[0] = datetime(2026, 12, 2, tzinfo=APP_TZ)
        fresh = self.ledger.settle(self.ledger.reserve(self.a, 0.9), [cu.UsagePart("m-a", output_tokens=85_000)])
        self.assertEqual([(n.scope, n.ratio) for n in fresh.notices], [("user:111", 0.8)], "新的一期重新提醒")

    def test_the_owner_hears_about_the_pool_and_nightly_but_not_about_one_sponsor(self):
        emitted = []
        self.enterContext(mock.patch.object(cu.owner_alerts, "emit", lambda kind, key, text, *, severity:
                                            emitted.append((kind, key, severity, text))))
        settled = asyncio.run(self.ledger.asettle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=85_000)]))
        self.assertEqual(["user:111"], [n.scope for n in settled.notices], "個人的門檻照樣交回呼叫端")
        self.assertEqual([], emitted, "個人的門檻不通知群主")
        asyncio.run(self.ledger.asettle(self.ledger.reserve(cu.Charge(cu.SPONSOR, "askai_premium", user_id="222"), 0.6),
                                        [cu.UsagePart("m-a", output_tokens=65_000)]))
        asyncio.run(self.ledger.asettle(self.ledger.reserve(cu.Charge(cu.NIGHTLY, "nightly"), 0.45),
                                        [cu.UsagePart("m-a", output_tokens=42_000)]))
        self.assertEqual([("claude_budget", "pool", "warning"), ("claude_budget", "pool", "error"),
                          ("claude_budget", "nightly", "warning")], [e[:3] for e in emitted])
        self.assertEqual(["Claude 乾爹總池這期用到 80%（$1.50／$1.5）", "Claude 乾爹總池這期用完了（$1.50／$1.5）",
                          "Claude 夜間工作區這期用到 80%（$0.42／$0.5）"], [e[3] for e in emitted])

    def test_a_sponsor_gets_their_own_notices_in_words(self):
        notices = [cu.Notice("user:111", 0.8, 8.02, 10.0), cu.Notice("pool", 0.8, 80.0, 100.0),
                   cu.Notice("user:222", 1.0, 10.3, 10.0), cu.Notice("user:111", 1.0, 10.04, 10.0)]
        mine = cu.personal_notices(notices, 111)
        self.assertEqual([("user:111", 0.8), ("user:111", 1.0)], [(n.scope, n.ratio) for n in mine])
        self.assertEqual(["你這期的乾爹額度已用到 80%（$8.02／$10）。",
                          "你這期的乾爹額度用完了（$10.04／$10），下次結算日之後才能再用高階模型。"],
                         [cu.notice_line(n) for n in mine])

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
        self.assertEqual(self.ledger.web_searches_today(), 2, "別的功能還在預扣：不算")
        web = cu.Charge(cu.NIGHTLY, "web_fallback", ref="hermes")
        self.ledger.reserve(web, 0.08)
        self.ledger.release(self.ledger.reserve(web, 0.08))
        self.assertEqual(self.ledger.web_searches_today(), 3,
                         "網搜備援送出了、還沒結算的先算一次（同時打進來的才不會一起超過上限）；撤銷的不算")

    def test_settling_and_the_summary_remember_the_latest_usage_per_scope(self):
        self.ledger.settle(self.ledger.reserve(self.a, 0.5), [cu.UsagePart("m-a", output_tokens=30_000)])
        self.assertEqual(self.ledger.last_used["user:111"], (0.3, 1.0))
        self.assertEqual(self.ledger.last_used["pool"], (0.3, 1.5))
        self.ledger.reserve(cu.Charge(cu.NIGHTLY, "nightly"), 0.2)
        self.ledger.summary()
        self.assertEqual(self.ledger.last_used["nightly"], (0.2, 0.5))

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
        self.assertEqual(summary.web_searches_today, 1)
        self.assertEqual(summary.period_start, datetime(2026, 11, 1, tzinfo=APP_TZ))
        self.assertAlmostEqual(asyncio.run(self.ledger.asummary()).workspace_usd[cu.SPONSOR], 0.71)

    def test_database_errors_become_ledger_errors(self):
        self.db.fail = True
        with self.assertRaises(cu.LedgerError) as ctx:
            self.ledger.reserve(self.a, 0.1)
        self.assertEqual(str(ctx.exception), "OperationalError: could not connect")
        self.assertIsInstance(ctx.exception.__cause__, psycopg2.Error)

    def test_an_unknown_workspace_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            cu.Charge("weekend", "x")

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
        self.assertEqual(asyncio.run(self.ledger.aweb_searches_today()), 0)
        asyncio.run(self.ledger.arelease(self.ledger.reserve(self.a, 0.1)))
        self.assertAlmostEqual(self.ledger.spent(cu.SPONSOR, "111"), 0.01)


class TestModeGuardTests(unittest.TestCase):
    def test_a_ledger_without_a_fake_db_refuses_and_no_keys_are_around(self):
        with self.assertRaises(RuntimeError):
            cu.ClaudeLedger(prices=lambda: PRICES).spent(cu.SPONSOR)
        self.assertEqual([key for key in os.environ if key.startswith(("CLAUDE_", "ANTHROPIC_"))], [])


if __name__ == "__main__":
    unittest.main()
