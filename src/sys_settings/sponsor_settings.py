"""乾爹專屬功能怎麼運作的參數：串用哪幾顆模型、一人同時開幾串、串裡帶幾則、過往對話一頁幾筆、思考強度與輸出上限。

架構定位：基礎層（`sys_settings`），依賴同層的線上模型與開關設定。上層：`commands.sponsor_commands`、`commands.llm_commands`
  （/askai 高階的選項）、`llm.sponsor.thread_chat`。下層：`llm_settings`、`switches`。

介面：
- `available_models` 每次選擇都查最新核准的價格與工作區上游清單，`resolve_model` 只在同系列內升級或明確回復。
- `release_pairs` 統一面板、每日排程及重測的候選版本；`search_model` 只用該工作區已核准的基本款。
- `update_catalog` 收到完整清單才換，無法連線時保留前次結果。初次查詢前 Claude 沿用原清單。
- `SponsorSettings` 其餘參數可用 `SPONSOR_` 開頭的環境變數覆寫。
"""
import re
from collections.abc import Iterable
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

from sys_settings import switches
from sys_settings.llm_settings import ClaudeSettings, LLMRuntimeConfig, OpenAISettings, load_llm_runtime_config

#: 乾爹可選的 Claude 模型：API 的模型 id →（顯示名稱, 選項上的補充）；第一個是預設
SPONSOR_MODELS: dict[str, tuple[str, str]] = {
    "claude-sonnet-5-5": ("Sonnet 5.5", "乾爹專屬"),
    "claude-opus-5-5": ("Opus 5.5", "乾爹專屬，花費兩倍"),
}


_CATALOG: dict[tuple[str, str], frozenset[str]] = {}
PROVIDER_SERIES = {"claude": ("sonnet", "opus"), "openai": ("sol", "astra")}
_SERIES = {"sonnet": "Sonnet", "opus": "Opus", "sol": "GPT Sol", "astra": "GPT Astra"}


def model_version(name: str) -> tuple[str, int, int]:
    """只比正式版，沒有對應系列的名稱不列入選單。"""
    if match := re.fullmatch(r"claude-(sonnet|opus)-(\d{1,4})(?:-(\d{1,4}))?", name):
        return match[1], int(match[2]), int(match[3] or 0)
    if match := re.fullmatch(r"gpt-(\d{1,4})(?:\.(\d{1,4}))?-(sol|astra)", name):
        return match[3], int(match[1]), int(match[2] or 0)
    return "", 0, 0


def provider_for_series(model: str) -> str | None:
    series = model_version(model)[0]
    return next((p for p, names in PROVIDER_SERIES.items() if series in names), None)


def latest_by_series(names: Iterable[str]) -> dict[str, str]:
    selected: dict[str, str] = {}
    for name in names:
        version = model_version(name)
        if version[0] and (version[0] not in selected or version > model_version(selected[version[0]])):
            selected[version[0]] = name
    return selected


def listed(provider: str, workspace: str) -> frozenset[str] | None:
    """None 表示尚未查過，空集合表示確認沒有可用模型。"""
    return _CATALOG.get((provider, workspace))


def workspaces(provider: str) -> tuple[str, ...]:
    settings = ClaudeSettings() if provider == "claude" else OpenAISettings()
    return tuple(ws for ws in ("sponsor", "nightly") if settings.workspace_key(ws))


def release_pairs(provider: str, active: Iterable[str], config: LLMRuntimeConfig) -> list[tuple[str, str]]:
    """只更新已設定的系列。已回復的版本保留價格，但不算目前的版本。"""
    rates = getattr(config, provider).models
    current = latest_by_series(rates.keys() - set(config.update_policy(provider).reverted))
    newest = latest_by_series(active)
    pairs = []
    for series in PROVIDER_SERIES[provider]:
        if old := current.get(series):
            new = newest.get(series, "")
            pairs.append((old, new if model_version(new) > model_version(old) else ""))
    return pairs


def update_catalog(provider: str, workspace: str, active: set[str]) -> list[str]:
    """收到完整清單才換。新版本先交給核價和試答，未核准前不列入選單。"""
    config = load_llm_runtime_config()
    _CATALOG[provider, workspace] = frozenset(active)
    paused = config.update_policy(provider).deferred
    return [new for _, new in release_pairs(provider, active, config) if new and new not in paused]


def _approved(provider: str, workspace: str, priced: Iterable[str], reverted: Iterable[str]) -> set[str]:
    active = listed(provider, workspace)
    names = set(priced).difference(reverted)
    if active is None:
        active = frozenset(SPONSOR_MODELS if provider == "claude" else names)
    return names.intersection(active)


def search_model(provider: str, workspace: str, priced: Iterable[str]) -> str | None:
    """付費網搜只用該工作區核准的基本款，遵守跟對話相同的回復設定。"""
    policy = load_llm_runtime_config().update_policy(provider)
    names = _approved(provider, workspace, priced, policy.reverted)
    return latest_by_series(names).get(PROVIDER_SERIES[provider][0])


def available_models(*, workspace: str = "sponsor", current: Any = None) -> dict[str, tuple[str, str]]:
    """每個系列只顯示一顆。還沒查到官方清單時使用已驗過的起始版本。"""
    current = current or switches.current()
    config = load_llm_runtime_config()
    names: set[str] = set()
    for provider in PROVIDER_SERIES:
        if getattr(current, f"{provider}_mode", "off") == "on" and workspace in workspaces(provider):
            names.update(_approved(provider, workspace, getattr(config, provider).models,
                                   config.update_policy(provider).reverted))
    latest = latest_by_series(names)
    result = {}
    for series, title in _SERIES.items():
        if name := latest.get(series):
            _, major, minor = model_version(name)
            label = f"{title} {major}" + (f".{minor}" if minor else "")
            extra = "乾爹專屬" + ("，單價較高" if series in ("opus", "astra") else "")
            result[name] = SPONSOR_MODELS.get(name, (label, extra))
    return result


def resolve_model(model: str, *, workspace: str = "sponsor", current: Any = None,
                  models: Iterable[str] | None = None) -> str | None:
    """舊串只跟同系列換代。降版必須是群主明確回復的版本。"""
    before = model_version(model)
    if before[0]:
        if models is None:
            models = available_models(workspace=workspace, current=current)
        for name in models:
            after = model_version(name)
            if before[0] != after[0]:
                continue
            if after >= before:
                return name
            provider = provider_for_series(model)
            if provider:
                policy = load_llm_runtime_config().update_policy(provider)
                while model in policy.reverted:
                    target = policy.previous.get(model, "")
                    if not target or model_version(target) >= model_version(model):
                        break
                    if target == name:
                        return name
                    model = target
    return None


class SponsorSettings(BaseSettings):
    #: 一個人同時開著幾串：開新串或舊串解封後超過，就封存最久沒動的那串（照資料庫的最後活動時間算）
    max_open_threads: int = 2
    #: 閒置多久 Discord 自動封存（分鐘；Discord 只收 60、1440、4320、10080）
    idle_archive_minutes: int = 1440
    #: 串裡帶最近幾則給模型（從 Discord 讀，只留擁有者的話與 bot 的回答）
    history_messages: int = 40
    #: 這一輪還沒回的那幾則裡最多帶幾張圖（近的優先；動圖拆成幾幀仍算一張）
    history_images: int = 3
    #: 其中最多幾張動圖、所有圖加起來最多幾幀（跟插話一樣：幀多了回得慢，交給 Hermes 時每幀都要預扣）
    image_max_animated: int = 1
    image_max_count: int = 9
    #: 抓不到幾張就不再抓：外站的網址圖一張抓不到最久要等兩個網址各自逾時，圖床卡住時整輪會被拖好幾分鐘
    image_max_misses: int = 2
    #: 他剛貼的連結還沒長出預覽時，讀串前最多等幾秒（貼成網址的圖要等預覽長出來才認得）
    link_preview_wait_seconds: float = 3.0
    #: 「我的過往對話」一頁幾串
    page_size: int = 10
    #: 串名＝擁有者第一句的前幾個字
    title_chars: int = 20
    #: 串裡的思考強度（跟 /askai 高階一樣：low 常常不查就下結論）
    effort: str = "medium"
    #: 輸出上限（思考也算在裡面，至少留 16K）
    max_tokens: int = 16000
    #: 「還能聊幾則、問幾題」用的平均花費（美元）：聊天每則約 0.08（照串裡實際記的帳，查過情報的一則就在這附近），
    #: 10 美元約 125 則；/askai 高階 10 美元約 90～100 題
    chat_usd_estimate: float = 0.08
    askai_usd_estimate: float = 0.1
    #: 交辦研究：單件預算上限（美元）與時間上限（秒）；剩的不到 `research_min_usd` 就不收單（至少要夠一般的花費：
    #: 轉送端點每次請求先照全額估計，預算太小的研究在收尾前就被擋下、沒有報告）
    research_budget_usd: float = 2.0
    research_max_seconds: int = 900
    research_min_usd: float = 0.6
    #: 報價上寫的一般花費（Hermes 查十幾輪）
    research_estimate: str = "0.3～0.6"
    #: 報價的確認按鈕幾分鐘內有效
    research_quote_minutes: int = 30

    model_config = SettingsConfigDict(env_prefix="SPONSOR_", extra="ignore", frozen=True)


def nightly_models(provider: str, *, current: Any = None) -> tuple[str, str] | None:
    """一般查證只用基本款，預算允許才換進階款。基本款不可用時不自行改用高價款。"""
    choices = latest_by_series(available_models(workspace="nightly", current=current))
    base, larger = PROVIDER_SERIES[provider]
    if base not in choices:
        return None
    return choices[base], choices.get(larger, choices[base])
