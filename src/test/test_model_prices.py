"""驗證 services.model_prices 取得的單價能交給正式帳本。

- 只認官方標準費率。上游變更短上下文範圍或單位時，舊的轉送限制可能失效。
- 無法分辨單價、快取欄位殘缺或比例錯誤時，擋下該版，保留其他完整的報價。
- 同一家只查一份公開文件，不跟轉址，也不把待查型號交給外站。

以模擬的 Markdown 回應檢查欄位和單位，所有下載都攔在共用抓取函式。
"""
import unittest
from unittest import mock

import test  # noqa: F401
from services import model_prices as prices
from sys_settings.llm_settings import ClaudeModelPrice
from utils import safe_fetch

_CLAUDE = """## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :---- | :---- | :---- | :---- | :---- | :---- |
| Claude Sonnet 8.12 | $2 / MTok | $2.50 / MTok | $4 / MTok | $0.10 / MTok<sup>2</sup> | $10 / MTok |
| Claude Opus 9 | $4 / MTok | $5 / MTok | $8 / MTok | $0.20 / MTok | $20 / MTok |
"""
_OPENAI = """Short applies up to 272,000 input tokens, including cached input.
Prices per 1M tokens.

### Standard pricing data

| Model | Short context input | Short context output | Short context cached input | Short context 30m write | Short context 12h write | Long context input | Long context output | Long context cached input | Long context 30m write | Long context 12h write |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gpt-7.10-sol | $8 | $40 | $0.40 | $10 | $20 | $16 | $60 | $0.80 | $20 | $40 |
"""
_SONNET = "claude-sonnet-8-12"
_OPUS = "claude-opus-9"
_SOL = "gpt-7.10-sol"


class ModelPriceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fetch = self.enterContext(mock.patch.object(safe_fetch, "fetch"))

    def document(self, text):
        self.fetch.return_value = safe_fetch.Fetched(text.encode(), content_type="text/markdown", status=200)

    async def test_one_fixed_url_with_both_requested_models(self):
        self.document(_CLAUDE)
        got = await prices.fetch_prices("claude", {_SONNET, _OPUS, "claude-sonnet-8-1", _SOL})
        self.assertEqual({
            _SONNET: ClaudeModelPrice(input=2, output=10, cache_read=.10, cache_write_5m=2.5, cache_write_1h=4),
            _OPUS: ClaudeModelPrice(input=4, output=20, cache_read=.20, cache_write_5m=5, cache_write_1h=8),
        }, got)
        self.fetch.assert_awaited_once()
        call = self.fetch.await_args
        url = "https://platform.claude.com/docs/en/about-claude/pricing.md"
        self.assertEqual(url, call.args[1])
        self.assertEqual(0, call.kwargs["max_redirects"])
        self.assertTrue(call.kwargs["allowed"](url))
        self.assertFalse(call.kwargs["allowed"](url + "?other"))

    async def test_duplicate_incomplete_or_inconsistent_row_only_blocks_that_model(self):
        for doc in (_CLAUDE + _CLAUDE.splitlines()[4] + "\n",
                    _CLAUDE.replace("$2.50", "$2.51"), _CLAUDE.replace("$4 / MTok | $0.10", "$9 / MTok | $0.10"),
                    _CLAUDE.replace("$0.10", "$0.10 to $0.20"), _CLAUDE.replace("$10 / MTok", "$10 / KTok"),
                    _CLAUDE.replace(" | $10 / MTok", ""), _CLAUDE.replace("Sonnet 8.12", "Sonnet 8.12 (limited)")):
            with self.subTest(doc=doc):
                self.document(doc)
                self.assertEqual({_OPUS}, set(await prices.fetch_prices("claude", {_SONNET, _OPUS})))

    async def test_only_standard_short_rates_and_cache_durations_are_mapped(self):
        fast = _OPENAI.replace("Standard", "Fast").replace("$8 ", "$16 ")
        self.document(fast + "\n" + _OPENAI + "\n" + fast)
        self.assertEqual({_SOL: ClaudeModelPrice(input=8, output=40, cache_read=.4, cache_write_5m=10, cache_write_1h=20)},
                         await prices.fetch_prices("openai", {_SOL}))
        for invalid in ("-", "free", "$NaN", "$-1", "$0", "$10.1/$20", "$1e3"):
            with self.subTest(invalid=invalid):
                self.document(_OPENAI.replace("$10 ", f"{invalid} "))
                self.assertEqual({}, await prices.fetch_prices("openai", {_SOL}))

    async def test_wrong_tier_scope_or_header_cannot_be_used_as_standard(self):
        for doc in (_OPENAI.replace("Standard", "Batch"), _OPENAI + _OPENAI,
                    _OPENAI.replace("30m", "1h"), _OPENAI.replace("1M", "1K"),
                    _OPENAI.replace("272,000", "100,000"), _OPENAI.replace("### Standard pricing data",
                                                                          "### Standard pricing data\n### Fast pricing data")):
            with self.subTest(doc=doc), self.assertRaises(ValueError):
                self.document(doc)
                await prices.fetch_prices("openai", {_SOL})

    async def test_no_other_url_and_no_stale_rate_on_failure(self):
        self.assertEqual({}, await prices.fetch_prices("openai", set()))
        with self.assertRaises(ValueError):
            await prices.fetch_prices("https://example.com", {_SOL})
        self.fetch.assert_not_awaited()
        self.document(_OPENAI)
        self.assertIn(_SOL, await prices.fetch_prices("openai", {_SOL}))
        self.fetch.return_value = safe_fetch.Fetched(None, reason="逾時", kind="retry")
        with self.assertRaises(ValueError):
            await prices.fetch_prices("openai", {_SOL})
