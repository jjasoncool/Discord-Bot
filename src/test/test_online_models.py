"""守住共用的線上模型選擇與派工，測試不使用正式金鑰或連線。

- 同一系列只給官方仍提供、且已核價的最新版。清單分工作區，換代不得改送其他供應商。
- 上游分頁全部成功才替換清單，撤下的版本和未核價的版本不出現在選單。
- 夜間的供應商、額度與派工一致，不因乾爹工作區或另一家的設定而改變。
- 線上模型不能走本地後端，供應商的開關、錯誤和金鑰也各自獨立。
- 真正寫入暫存設定檔，核價與付費試答都換成替身，驗證失敗不切換、重啟不重扣、回復後不再自動升級。
"""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test  # noqa: F401
from aiohttp import web
from aiohttp.test_utils import TestServer

from llm.ambient import ambient_knowledge as ak
from services import claude_usage as usage, hermes_jobs as jobs, llm_proxy, llm_service
from services import model_updates as updates
from sys_settings import sponsor_settings as catalog, switches
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import ClaudeSettings, OpenAISettings, load_llm_runtime_config, online_provider


SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
UPGRADE = "gpt-6.10-sol"


class OnlineModelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(catalog._CATALOG, clear=True))
        self.current = switches.Switches(claude_mode="off", openai_mode="on", knowledge_provider="openai")
        self.enterContext(mock.patch.object(switches, "current", return_value=self.current))
        self.keys = OpenAISettings(sponsor_api_key="a", nightly_api_key="b")
        self.enterContext(mock.patch.object(catalog, "OpenAISettings", return_value=self.keys))

    def test_workspace_with_no_key_has_no_menu_and_switches_are_independent(self):
        current = self.current.model_copy(update={"claude_mode": "on"})
        with mock.patch.object(catalog, "ClaudeSettings", return_value=ClaudeSettings()):
            self.assertEqual([SOL, ASTRA], list(catalog.available_models(current=current)))
        with mock.patch.object(catalog, "OpenAISettings", return_value=OpenAISettings(nightly_api_key="test")):
            self.assertEqual({}, catalog.available_models())
            self.assertEqual((SOL, ASTRA), catalog.nightly_models("openai"))
        self.assertEqual({}, catalog.available_models(current=switches.Switches()))

    def test_newer_release_needs_price_and_never_switches_series_or_downgrades(self):
        active = {SOL, ASTRA, UPGRADE, "gpt-6.12-sol-preview"}
        self.assertEqual([UPGRADE], catalog.update_catalog("openai", "sponsor", active))
        self.assertEqual([SOL, ASTRA], list(catalog.available_models()))
        self.assertIsNone(catalog.resolve_model(UPGRADE))
        self.assertIsNone(catalog.resolve_model("claude-sonnet-5-5"))
        config = load_llm_runtime_config().model_copy(deep=True)
        config.openai.models[UPGRADE] = config.openai.models[SOL]
        with mock.patch.object(catalog, "load_llm_runtime_config", return_value=config):
            self.assertEqual(UPGRADE, catalog.resolve_model(SOL))
            self.assertEqual([UPGRADE, ASTRA], list(catalog.available_models()))
            self.assertEqual(ASTRA, catalog.resolve_model(ASTRA))
        catalog.update_catalog("openai", "nightly", {ASTRA})
        self.assertIsNone(catalog.nightly_models("openai"))
        self.assertEqual(SOL, catalog.resolve_model(SOL))

    async def test_refresh_uses_all_pages_and_keeps_previous_complete_list_on_error(self):
        seen = []
        broken = False

        async def models(request):
            seen.append((request.headers.get("Authorization"), request.query.get("after")))
            if request.query:
                if broken:
                    return web.Response(status=503)
                return web.json_response({"data": [{"id": SOL}, {"id": UPGRADE}]})
            return web.json_response({"data": [{"id": ASTRA, "shutdown_date": "2000-01-01"}], "has_more": True})

        app = web.Application()
        app.router.add_get("/v1/models", models)
        async with TestServer(app) as server:
            settings = HermesSettings(openai_upstream=str(server.make_url("/")))
            relay = llm_proxy.ClaudeRelay(settings, openai_settings=self.keys)
            pending = []
            ok, note = await relay.probe_keys("openai", refresh=True, pending=pending)
            self.assertTrue(ok, "有新版待驗收也能繼續使用目前的版本")
            self.assertEqual([UPGRADE, UPGRADE], pending)
            self.assertIn(UPGRADE, note)
            self.assertEqual([("Bearer a", None), ("Bearer a", ASTRA), ("Bearer b", None), ("Bearer b", ASTRA)], seen)
            self.assertEqual([SOL], list(catalog.available_models()))
            broken = True
            ok, note = await relay.probe_keys("openai", refresh=True)
            self.assertFalse(ok)
            self.assertIn("503", note)
            self.assertEqual([SOL], list(catalog.available_models()))

    async def test_nightly_freezes_the_selection_and_does_not_subtract_another_providers_promises(self):
        deps = ak._deps(ak.NightDeps(store=object(), jobs=object(), runner=object()))
        self.assertEqual(("openai", SOL, ASTRA), (deps.provider, deps.settings.model, deps.settings.larger_model))
        ledger = mock.AsyncMock()
        ledger.abudget_today.return_value = SimpleNamespace(nightly_usd=1.25)
        with mock.patch.object(usage, "get_ledger", return_value=ledger), mock.patch.object(ak, "_research_promised") as promised:
            self.assertEqual(1.25, await ak._spendable(deps.provider))
        ledger.abudget_today.assert_awaited_once_with(provider="openai")
        promised.assert_not_called()

    async def test_same_hermes_path_binds_workspace_and_ledger_before_dispatch(self):
        runner = jobs.HermesJobs(HermesSettings())
        for workspace in ("sponsor", "nightly"):
            spec = jobs.JobSpec(job_id="check", charge=usage.Charge(workspace, "test"), model=SOL,
                                input="測試", max_seconds=20, budget_usd=1.0)
            with mock.patch.object(runner, "_run", new_callable=mock.AsyncMock) as start:
                await runner.run(spec)
            sent = start.await_args.args[0]
            self.assertEqual("openai", sent.charge.provider)
            self.assertEqual(f"openai-{workspace}", runner._provider(sent))
            self.assertEqual(f"claude-{workspace}", runner._provider(spec))

    def test_cloud_guard_and_api_state_are_independent(self):
        self.assertEqual("openai", online_provider(SOL))
        self.assertIsNone(online_provider("local/" + SOL))
        llm_service.check_claude_request([], SOL)
        with mock.patch.object(switches, "current", return_value=switches.Switches(claude_mode="on")):
            with self.assertRaises(llm_service.ClaudeUnavailable):
                llm_service.check_claude_request([], SOL)
        with mock.patch.dict(llm_service._openai_last, clear=True), mock.patch.dict(llm_service._claude_last, clear=True):
            llm_service.note_openai_outcome("credit", alert=True)
            llm_service.note_claude_outcome()
            self.assertEqual("credit", llm_service.openai_status()["error_kind"])
            self.assertNotIn("error_kind", llm_service.claude_status())


class ModelUpdateTests(unittest.IsolatedAsyncioTestCase):
    """兩家的價表、更新決定與用量各自獨立，只有上架才讓舊串、夜間和付費網搜一起換。"""

    def setUp(self):
        self.old, self.new = "claude-sonnet-5-5", "claude-sonnet-5-6"
        self.opus, self.next_opus = "claude-opus-5-5", "claude-opus-5-6"
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "runtime.json"
        self.price = dict(input=2, output=10, cache_read=.1, cache_write_5m=2.5, cache_write_1h=4)
        self.path.write_text(json.dumps({
            "model": "test", "embed_model": "embed", "unrelated": {"keep": "原樣保留"},
            "claude": {"models": {self.old: self.price, self.opus: self.price}},
            "openai": {"models": {SOL: self.price, ASTRA: self.price}, "billing_day": 27},
        }, ensure_ascii=False, indent=2))
        self.service = llm_service.LLMService.__new__(llm_service.LLMService)
        self.service.settings = SimpleNamespace(llm_runtime_model_path=str(self.path))
        self.service._client = SimpleNamespace(admin=None)
        self.bot = SimpleNamespace(get_cog=lambda _: SimpleNamespace(llm_service=self.service))
        self.active = {"claude": {self.old, self.opus, self.new}, "openai": {SOL, ASTRA}}
        self.switch = SimpleNamespace(claude_mode="on", openai_mode="on")
        self.enterContext(mock.patch.dict(catalog._CATALOG, clear=True))
        self.enterContext(mock.patch.dict(updates._reviews, clear=True))
        self.enterContext(mock.patch.object(updates, "_LOCKS", {p: asyncio.Lock() for p in self.active}))
        self.enterContext(mock.patch.object(switches, "current", return_value=self.switch))
        self.enterContext(mock.patch.object(catalog, "workspaces", return_value=("sponsor", "nightly")))
        for module in (catalog, updates):
            self.enterContext(mock.patch.object(module, "load_llm_runtime_config", side_effect=self.config))
        self.alerts = self.enterContext(mock.patch.object(updates, "owner_alerts"))
        self.probe = self.enterContext(mock.patch.object(llm_proxy.ClaudeRelay, "probe_keys", side_effect=self._probe))
        self.base = self.config().claude.models[self.old]
        self.quotes = dict.fromkeys((self.new, self.old, self.opus, self.next_opus, UPGRADE, SOL, ASTRA), self.base)
        self.pricing = self.enterContext(mock.patch.object(updates, "fetch_prices", side_effect=self._prices))
        self.trial = self.enterContext(mock.patch.object(updates, "trial_model", return_value=.01))

    def config(self):
        return load_llm_runtime_config(self.path)

    async def _probe(self, provider, *, refresh):
        self.assertTrue(refresh)
        for ws in ("sponsor", "nightly"):
            catalog.update_catalog(provider, ws, self.active[provider])
        return True, ""

    async def _prices(self, provider, names):
        return {key: self.quotes[key] for key in names if key in self.quotes}

    async def act(self, action, model="", provider="claude", token=None):
        return await updates.execute(self.bot, provider, action, token or updates.snapshot(provider).token, model)

    async def test_both_providers_upgrade_without_publishing_a_trial_or_touching_other_config(self):
        self.active["openai"].add(UPGRADE)
        self.quotes[UPGRADE] = self.base.model_copy(update={"output": 9})

        async def verify(provider, model, price):
            self.assertNotIn(model, catalog.available_models())
            self.assertIn(model, self.config().update_policy(provider).attempts)
            return .004

        self.trial.side_effect = verify
        await updates.check_daily(self.bot)
        self.assertEqual(2, self.trial.await_count)
        self.assertEqual([self.new, self.opus, UPGRADE, ASTRA], list(catalog.available_models()))
        self.assertEqual(self.new, catalog.resolve_model(self.old))
        self.assertEqual(UPGRADE, catalog.resolve_model(SOL))
        self.assertEqual((self.new, self.opus), catalog.nightly_models("claude"))
        self.assertEqual((UPGRADE, ASTRA), catalog.nightly_models("openai"))
        for provider, model in (("claude", self.new), ("openai", UPGRADE)):
            self.assertEqual(model, catalog.search_model(provider, "nightly", getattr(self.config(), provider).models))
            self.assertIn("0.004", updates.snapshot(provider).rows[0].result)
        self.assertIn('"keep": "原樣保留"', self.path.read_text())
        self.assertEqual(27, self.config().openai.billing_day)
        self.assertEqual(2, self.alerts.inform.call_count)
        await updates.check_daily(self.bot)
        self.assertEqual(2, self.trial.await_count)

    async def test_changed_current_price_warns_without_repricing_or_approving_its_successor(self):
        self.quotes[self.old] = self.base.model_copy(update={"input": 1})
        await updates.check_daily(self.bot)
        self.assertIn(self.old, updates.pricing_problem("claude"))
        self.assertIn(self.old, self.alerts.emit.call_args.args[2])
        self.assertEqual(self.base, self.config().claude.models[self.old])
        self.trial.assert_not_awaited()
        self.quotes[self.old] = self.base
        await self.act("refresh")
        self.assertEqual("", updates.pricing_problem("claude"))
        self.trial.assert_not_awaited()

    async def test_cache_price_rise_requires_approval_and_changed_quote_invalidates_the_button(self):
        self.quotes[self.new] = self.base.model_copy(update={"output": 8, "cache_read": .11})
        await updates.check_daily(self.bot)
        view = updates.snapshot("claude")
        self.assertIn("快取讀取", view.rows[0].price)
        self.assertTrue(view.rows[0].ready)
        self.assertIn("模型更新", self.alerts.emit.call_args.args[2])
        self.quotes[self.new] = self.base.model_copy(update={"cache_read": .11000001})
        self.assertIn("變更", await self.act("approve", self.new, token=view.token))
        self.trial.assert_not_awaited()
        self.assertIn("已上線", await self.act("approve", self.new))
        self.assertIn("變更", await self.act("approve", self.new, token=view.token))
        self.trial.assert_awaited_once()

    async def test_free_refresh_pause_resume_and_manual_batch_leave_other_provider_untouched(self):
        self.active["claude"].add(self.next_opus)
        await self.act("refresh")
        await self.act("defer", self.new)
        await self.act("manual")
        self.assertEqual("smart", updates.snapshot("openai").mode)
        await updates.check_daily(self.bot)
        self.trial.assert_not_awaited()
        await self.act("approve")
        self.assertEqual((self.old, self.next_opus), catalog.nightly_models("claude"))
        await self.act("resume", self.new)
        await updates.check_daily(self.bot)
        self.trial.assert_awaited_once()
        await self.act("approve", self.new)
        self.assertEqual((self.new, self.next_opus), catalog.nightly_models("claude"))

    async def test_rollback_preserves_prices_and_explicit_downgrade_for_existing_threads(self):
        await updates.check_daily(self.bot)
        self.assertIn("回復", await self.act("rollback", self.new))
        updates._reviews.clear()
        await updates.check_daily(self.bot)
        self.assertEqual(self.old, catalog.resolve_model(self.new))
        self.assertEqual((self.old, self.opus), catalog.nightly_models("claude"))
        self.assertNotIn(self.new, catalog.available_models())
        self.assertIn(self.new, self.config().claude.models)
        self.assertEqual(self.old, catalog.search_model("claude", "sponsor", self.config().claude.models))
        self.assertIsNone(catalog.resolve_model("claude-sonnet-9-9"))
        self.trial.assert_awaited_once()
        await self.act("resume", self.new)
        await updates.check_daily(self.bot)
        self.assertEqual(self.new, catalog.resolve_model(self.old))
        self.assertEqual(2, self.trial.await_count)

    async def test_removed_rollback_target_is_not_reinstated(self):
        await updates.check_daily(self.bot)
        self.active["claude"].remove(self.old)
        self.assertIn("變更", await self.act("rollback", self.new))
        self.assertFalse(updates.snapshot("claude").rows[0].previous)
        self.assertEqual(self.new, catalog.resolve_model(self.old))

    async def test_failed_trial_stays_closed_until_an_explicit_retry(self):
        self.trial.side_effect = RuntimeError("回覆錯誤")
        await updates.check_daily(self.bot)
        updates._reviews.clear()
        await updates.check_daily(self.bot)
        self.trial.assert_awaited_once()
        self.assertNotIn(self.new, self.config().claude.models)
        self.assertIn("失敗", updates.snapshot("claude").rows[0].result)
        self.trial.side_effect = None
        await self.act("approve", self.new)
        self.assertEqual(self.new, catalog.resolve_model(self.old))

    async def test_auto_still_blocks_threefold_price_and_missing_or_unreadable_prices(self):
        await self.act("auto")
        self.quotes[self.new] = self.base.model_copy(update={"output": 30})
        await updates.check_daily(self.bot)
        self.assertIn("大幅", updates.snapshot("claude").rows[0].result)
        del self.quotes[self.new]
        await updates.check_daily(self.bot)
        self.assertFalse(updates.snapshot("claude").rows[0].ready)
        self.pricing.side_effect = ValueError()
        await updates.check_daily(self.bot)
        await self.act("approve")
        self.trial.assert_not_awaited()
        self.pricing.side_effect = self._prices
        self.quotes[self.new] = self.base.model_copy(update={"output": 15})
        await updates.check_daily(self.bot)
        self.trial.assert_awaited_once()

    async def test_interrupted_trial_is_not_repeated_on_restart_or_promoted_into_the_menu(self):
        self.trial.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await updates.check_daily(self.bot)
        self.trial.side_effect = None
        await updates.check_daily(self.bot)
        self.trial.assert_awaited_once()
        self.assertIn(self.old, catalog.available_models())

    async def test_no_paid_call_if_settings_are_unwritable_or_a_workspace_has_not_listed_the_model(self):
        async def one(provider, *, refresh):
            catalog.update_catalog(provider, "sponsor", self.active[provider])
            catalog.update_catalog(provider, "nightly", {self.old})
            return True, ""
        self.probe.side_effect = one
        await updates.check_daily(self.bot)
        self.assertFalse(updates.snapshot("claude").rows[0].ready)
        self.probe.side_effect = self._probe
        with mock.patch.object(self.service, "write_online_config", side_effect=OSError()), self.assertLogs(updates.logger, "ERROR"):
            await updates.check_daily(self.bot)
        self.assertNotIn(self.new, self.config().claude.models)
        self.trial.assert_not_awaited()

    async def test_concurrent_buttons_cannot_pay_twice(self):
        await self.act("refresh")
        token = updates.snapshot("claude").token
        results = await asyncio.gather(*(self.act("approve", self.new, token=token) for _ in range(2)))
        self.assertEqual(1, sum("已上線" in msg for msg in results))
        self.trial.assert_awaited_once()

    async def test_disabled_during_trial_cannot_publish_or_retry(self):
        async def switch_off(*args):
            self.switch.claude_mode = "off"
            return .01
        self.trial.side_effect = switch_off
        await self.act("refresh")
        self.assertIn("未上架", await self.act("approve", self.new))
        self.assertNotIn(self.new, self.config().claude.models)
        self.assertIn("停用", await self.act("approve", self.new))
        self.probe.reset_mock()
        await updates.check_daily(self.bot)
        self.probe.assert_awaited_once_with("openai", refresh=True)
