"""從官方 Markdown 價目表核對線上模型每百萬 token 的美元單價。

服務層。模型更新透過 fetch_prices 取得候選型號的標準單價，下載只走 utils.safe_fetch。
不送金鑰和模型名稱。欄位、單位或適用範圍不明時不報價，讓更新流程保留原版。
OpenAI 的短上下文上限和轉送端點送出前的檢查共用。
"""
import re
from decimal import Decimal
from itertools import takewhile

from sys_settings import sponsor_settings
from sys_settings.llm_settings import ClaudeModelPrice
from utils import safe_fetch

STANDARD_INPUT_LIMIT = 272_000
_URLS = {
    "claude": "https://platform.claude.com/docs/en/about-claude/pricing.md",
    "openai": "https://developers.openai.com/api/docs/pricing.md",
}
_HEADINGS = {"claude": "## Model pricing", "openai": "### Standard pricing data"}
_COLUMNS = {
    "claude": ("Model", "Base input tokens", "5m cache writes", "1h cache writes", "Cache hits and refreshes", "Output tokens"),
    "openai": ("Model", *(f"{size} context {col}" for size in ("Short", "Long")
                         for col in ("input", "output", "cached input", "30m write", "12h write"))),
}


def _table(provider: str, document: str) -> list[tuple[str, ...]]:
    """鎖定指定標題下的第一張表。其他小節有相同欄位的加速與批次費率。"""
    lines = [line.strip() for line in document.splitlines()]
    heading = _HEADINGS[provider]
    if lines.count(heading) != 1:
        raise ValueError("找不到唯一的標準價目表")
    start = lines.index(heading)
    if provider == "openai":
        intro = " ".join(lines[:start])
        if ("Prices per 1M tokens." not in intro
                or f"up to {STANDARD_INPUT_LIMIT:,} input tokens, including cached input" not in intro):
            raise ValueError("短上下文定義或計價單位有變")

    body = takewhile(lambda s: not s.startswith("#"), lines[start + 1:])
    rows = []
    for line in body:
        if not line.startswith("|"):
            if rows:
                break
            continue
        if not line.endswith("|"):
            raise ValueError("價目表不完整")
        rows.append(tuple(value.strip() for value in line[1:-1].split("|")))
    if (len(rows) < 3 or rows[0] != _COLUMNS[provider] or len(rows[1]) != len(rows[0])
            or not all(re.fullmatch(r":?-+:?", value) for value in rows[1])):
        raise ValueError("標準價目表欄位有變")
    return rows[2:]


def _amount(provider: str, text: str) -> Decimal:
    suffix = r"\s*/\s*MTok(?:<sup>[0-9]+</sup>)?" if provider == "claude" else ""
    match = re.fullmatch(r"\$([0-9]{1,6}(?:\.[0-9]{1,10})?)" + suffix, text)
    if not match or not (value := Decimal(match[1])):
        raise ValueError("單價不明")
    return value


def _price(provider: str, row: tuple[str, ...]) -> ClaudeModelPrice:
    if len(row) != len(_COLUMNS[provider]):
        raise ValueError("單價欄位不完整")
    values = [_amount(provider, text) for text in row[1:6]]
    if provider == "claude":
        base, short, long, read, output = values
        if short != base * Decimal("1.25") or long != base * 2:
            raise ValueError("快取寫入單價比例異常")
    else:
        base, output, read, short, long = values
    return ClaudeModelPrice(input=float(base), output=float(output), cache_read=float(read),
                            cache_write_5m=float(short), cache_write_1h=float(long))


def _parse(provider: str, models: set[str], document: str) -> dict[str, ClaudeModelPrice]:
    """同一型號有兩行時可能分級計費。只略過有問題的型號，不影響其他系列。"""
    rows = _table(provider, document)
    result = {}
    for model in models:
        if sponsor_settings.provider_for_series(model) != provider:
            continue
        label = model
        if provider == "claude":
            _, series, version = model.split("-", 2)
            label = f"Claude {series.title()} {version.replace('-', '.')}"
        matches = [row for row in rows if row[0] == label]
        if len(matches) != 1:
            continue
        try:
            result[model] = _price(provider, matches[0])
        except ValueError:
            continue
    return result


async def fetch_prices(provider: str, models: set[str]) -> dict[str, ClaudeModelPrice]:
    """同一家一次只抓一份。整份無法核對丟 ValueError，個別型號不明就不列入結果。"""
    if provider not in _URLS:
        raise ValueError("不認得的線上模型供應商")
    if not models:
        return {}
    url = _URLS[provider]
    async with safe_fetch.public_only_session() as session:
        response = await safe_fetch.fetch(session, url, allowed=lambda target: target == url,
                                          timeout=12, max_bytes=512 * 1024, max_redirects=0)
    if response.data is None:
        raise ValueError(f"官方價目表讀取失敗（{response.reason}）")
    return _parse(provider, models, response.data.decode("utf-8"))
