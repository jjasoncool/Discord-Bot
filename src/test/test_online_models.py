"""守住共用的線上模型選擇與派工，測試不使用正式金鑰或連線。

- 同一系列只給官方仍提供、且已核價的最新版。清單分工作區，換代不得改送其他供應商。
- 上游分頁全部成功才替換清單，撤下的版本和未核價的版本不出現在選單。
- 夜間的供應商、額度與派工一致，不因乾爹工作區或另一家的設定而改變。
- 線上模型不能走本地後端，供應商的開關、錯誤和金鑰也各自獨立。
"""
import unittest
from types import SimpleNamespace
from unittest import mock

import test  # noqa: F401
from aiohttp import web
from aiohttp.test_utils import TestServer

from llm.ambient import ambient_knowledge as ak
from services import claude_usage as usage, hermes_jobs as jobs, llm_proxy, llm_service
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
