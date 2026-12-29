"""線上模型共用的核價、試答、上架與回復流程。

服務層。排程與主控台呼叫這裡，清單、核價、試答及設定寫入分別交給轉送端點、官方價表、Hermes 和 LLMService。
- check_daily：按各家策略處理，停用的供應商連清單也不取。
- snapshot：組出群主看見的版本、單價與可用動作，沒有網路或寫入。
- execute：只由群主面板呼叫。付款與回復前重查，舊按鈕不能核准新版本或新價格。

價目表也是已核准清單。試答前只寫嘗試紀錄，中斷也不會自動再付一次，通過後才連同上架決定一起寫入價格。
"""
import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from services.hermes_jobs import TRIAL_MAX_USD, trial_model
from services.llm_proxy import ClaudeRelay
from services.model_prices import fetch_prices
from sys_settings import sponsor_settings as catalog, switches
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import ClaudeModelPrice, LLMRuntimeConfig, OnlineUpdatePolicy, load_llm_runtime_config
from sys_settings.time_settings import APP_TZ
from utils import owner_alerts
from utils.safe_write import JsonSet

logger = logging.getLogger(__name__)
PROVIDER_LABELS = {"claude": "Claude", "openai": "OpenAI"}
_FIELDS = {"input": "輸入", "output": "輸出", "cache_read": "快取讀取",
           "cache_write_5m": "短期寫入", "cache_write_1h": "長期寫入"}
_STALE = "版本、價格或設定已變更，請看新畫面再確認。"
_LOCKS = {provider: asyncio.Lock() for provider in catalog.PROVIDER_SERIES}


@dataclass(frozen=True)
class Row:
    current: str
    candidate: str = ""
    previous: str = ""
    sponsor: bool = False
    nightly: bool = False
    price: str = ""
    result: str = ""
    ready: bool = False
    deferred: bool = False
    automatic: bool = False


@dataclass(frozen=True)
class Overview:
    provider: str
    mode: str
    token: str
    rows: tuple[Row, ...]
    note: str = ""
    enabled: bool = True


@dataclass(frozen=True)
class _Review:
    prices: dict[str, ClaudeModelPrice] = field(default_factory=dict)
    problem: str = ""
    checked: bool = False
    at: str = ""


_reviews: dict[str, _Review] = {}


def _enabled(provider: str) -> bool:
    return provider in PROVIDER_LABELS and getattr(switches.current(), f"{provider}_mode", "off") == "on"


def _versions(provider: str, config: LLMRuntimeConfig):
    active = {ws: catalog.listed(provider, ws) or frozenset() for ws in catalog.workspaces(provider)}
    for old, new in catalog.release_pairs(provider, set().union(*active.values()), config):
        yield old, new, active


def _comparison(old: ClaudeModelPrice, new: ClaudeModelPrice) -> tuple[str, bool, bool]:
    """逐項比。輸入降價不能抵銷快取或輸出漲價。"""
    changed, raised, extreme = [], False, False
    for key, label in _FIELDS.items():
        before, after = getattr(old, key), getattr(new, key)
        if before != after:
            changed.append(f"{label} {before}→{after}")
            raised |= after > before
            extreme |= after > before and Decimal(str(after)) >= Decimal(str(before)) * 3
    label = "漲價" if raised else "降價" if changed else "同價"
    detail = "、".join(changed) or f"輸入 {new.input}、輸出 {new.output}"
    return f"{label}（美元／百萬 token）{detail}", raised, extreme


def _row(provider: str, cfg: LLMRuntimeConfig, old: str, new: str, active: dict[str, frozenset[str]]) -> Row:
    policy, review = cfg.update_policy(provider), _reviews.get(provider, _Review())
    rates = getattr(cfg, provider).models
    previous = policy.previous.get(old, "")
    if (not review.checked or previous not in rates or previous in policy.reverted or not active
            or catalog.model_version(previous)[0] != catalog.model_version(old)[0]
            or not all(previous in names for names in active.values())):
        previous = ""
    target = new or old
    sponsor = target in active.get("sponsor", ())
    nightly = target in active.get("nightly", ())
    result = policy.attempts.get(target, "")
    paused = new in policy.deferred
    price = ""
    ready = automatic = False
    if new:
        quote = review.prices.get(new)
        if quote:
            price, raised, extreme = _comparison(rates[old], quote)
        if not review.checked:
            result = "請重新檢查工作區清單"
        elif not sponsor or not all(new in names for names in active.values()):
            result = "乾爹或已設定的夜間工作區尚未提供此版本"
        elif not quote:
            result = "無法核實官方單價，保留現版"
        elif paused:
            result = "已暫緩"
        else:
            ready = _enabled(provider)
            # 舊款已下架時官方可能不再列價，仍可沿用上次核准的價格比較。若仍有報價卻與帳上不符，先告知群主。
            mismatch = review.prices.get(old, rates[old]) != rates[old]
            automatic = (ready and not mismatch and not result and policy.strategy != "manual" and not extreme
                         and (not raised or policy.strategy == "auto"))
            if not result and not automatic:
                if mismatch:
                    result = "現版官方價與帳上不符，價差依帳上單價計算，需群主確認"
                else:
                    result = "單價大幅上漲，需群主確認" if extreme else "待群主核准"
    return Row(old, new, previous, sponsor, nightly, price, result, ready, paused, automatic)


def snapshot(provider: str) -> Overview:
    if provider not in PROVIDER_LABELS:
        raise ValueError("不認得的供應商")
    cfg = load_llm_runtime_config()
    enabled, policy = _enabled(provider), cfg.update_policy(provider)
    review = _reviews.get(provider, _Review())
    rows = tuple(_row(provider, cfg, old, new, active) for old, new, active in _versions(provider, cfg))
    note = review.problem or ("最近核價 " + review.at if review.checked else "尚未核對清單，請按重新檢查。")
    if not enabled:
        note = "供應商已停用，暫停更新。"
    # 不採用四捨五入後的顯示值。單價即使只差一位小數也要重新取得同意。
    data = [provider, enabled, policy.model_dump(), [vars(r) for r in rows],
            {k: review.prices[k].model_dump() for r in rows for k in (r.current, r.candidate) if k in review.prices},
            {k: v.model_dump() for k, v in getattr(cfg, provider).models.items()}]
    token = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]
    return Overview(provider, policy.strategy, token, rows, note, enabled)


async def _inspect(relay: ClaudeRelay, provider: str) -> Overview:
    ok, note = await relay.probe_keys(provider, refresh=True)
    cfg = load_llm_runtime_config()
    rates = getattr(cfg, provider).models
    names = {new for _, new, _ in _versions(provider, cfg) if new}
    if not ok:
        _reviews[provider] = _Review(problem=note)
    elif not catalog.workspaces(provider):
        _reviews[provider] = _Review(problem="尚未設定工作區金鑰")
    else:
        try:
            # 同一次下載也核對已核准的型號，不因缺少舊版報價而撤掉仍可用的服務。
            prices = await fetch_prices(provider, names | rates.keys())
        except (ValueError, OSError, TimeoutError):
            prices = {}
        changed = sorted(k for k in rates.keys() & prices.keys() if rates[k] != prices[k])
        missing = sorted(rates.keys() - prices.keys())
        problems = []
        if changed:
            problems.append("官方價與帳上不同：" + "、".join(changed))
        if missing:
            problems.append("未取得官方價：" + "、".join(missing))
        _reviews[provider] = _Review(prices, "；".join(problems), True, datetime.now(APP_TZ).strftime("%m/%d %H:%M"))
    return snapshot(provider)


class _Changed(RuntimeError):
    pass


async def _save(bot, provider: str, expected: LLMRuntimeConfig, policy: OnlineUpdatePolicy,
                *, publish: str = "", price: ClaudeModelPrice | None = None) -> None:
    """只改這一家的區塊。寫入前比對同一家已有的價目表與策略，其他設定由共用寫入器保留。"""
    has_parent = "online_updates" in expected.model_fields_set

    def expect(cfg: LLMRuntimeConfig) -> str | None:
        if (not _enabled(provider) or cfg.update_policy(provider) != expected.update_policy(provider)
                or (not has_parent and cfg.online_updates)
                or getattr(cfg, provider).models != getattr(expected, provider).models):
            return _STALE
        return None

    policy.revision += 1
    if has_parent:
        changes = [JsonSet(("online_updates", provider), policy.model_dump())]
    else:
        changes = [JsonSet(("online_updates",), {provider: policy.model_dump()})]
    if price is not None:
        changes.append(JsonSet((provider, "models", publish), price.model_dump()))
    service = getattr(bot.get_cog("LLMCommands"), "llm_service", None)
    if not service:
        raise _Changed("模型服務尚未就緒，沒有寫入。")
    written = await service.write_online_config(changes, expect=expect)
    if written.overwritten:
        raise _Changed("設定剛寫完又被更動，請重新檢查。")


async def _release(bot, provider: str, row: Row) -> str:
    new = row.candidate
    cfg = load_llm_runtime_config()
    if not row.ready or row not in snapshot(provider).rows:
        raise _Changed(_STALE)
    quote = _reviews[provider].prices[new]
    policy = cfg.update_policy(provider).model_copy(deep=True)
    stamp = datetime.now(APP_TZ).strftime("%m/%d %H:%M")
    policy.attempts[new] = f"{stamp} 試答尚未確認完成，請先核對用量再重試"
    await _save(bot, provider, cfg, policy)
    saved = load_llm_runtime_config()
    if saved.update_policy(provider) != policy or not _enabled(provider):
        raise _Changed(_STALE)
    try:
        cost = await trial_model(provider, new, quote)
    except Exception as exc:  # 邊界：一款試答出錯，其他系列仍應照常檢查
        logger.warning("線上模型 %s 試答未通過（%s）", new, type(exc).__name__)
        reason = str(exc)[:100] if type(exc) is RuntimeError else type(exc).__name__
        policy.attempts[new] = f"{stamp} 試答失敗（{reason}），保留現版，請手動重試"
        await _save(bot, provider, saved, policy)
        return f"{new} {policy.attempts[new]}"
    if (not 0 < cost <= TRIAL_MAX_USD or not _enabled(provider)
            or not any(r.current == row.current and r.candidate == new and r.ready for r in snapshot(provider).rows)):
        raise _Changed("試答後狀態或費用不符，未上架，請核對用量。")
    policy.previous[new] = row.current
    if new in policy.reverted:
        policy.reverted.remove(new)
    policy.attempts[new] = f"{stamp} 試答通過，花費 US${cost:.6f}"
    await _save(bot, provider, saved, policy, publish=new, price=quote)
    message = f"{row.current} → {new} 已上線，{policy.attempts[new]}"
    owner_alerts.inform(f"{provider}_api", "release", message)
    return message


def _notify(view: Overview) -> None:
    kind = f"{view.provider}_api"
    reasons = [f"{r.candidate} {r.result or r.price}" for r in view.rows if r.candidate and not r.deferred]
    problem = _reviews[view.provider].problem
    if problem:
        reasons.insert(0, problem)
    if reasons:
        owner_alerts.emit(kind, "catalog", f"{PROVIDER_LABELS[view.provider]} 模型清單：" + "；".join(reasons)
                          + "。請到 /server_manager → 線上模型用量 → 模型更新。", severity="warning")
    else:
        owner_alerts.resolve(kind, "catalog")


def pricing_problem(provider: str) -> str:
    """狀態面板的連線重測沒有核價，不能因此解除價目異常。"""
    review = _reviews.get(provider, _Review())
    return review.problem if review.checked and _enabled(provider) else ""


async def check_daily(bot, *, relay: ClaudeRelay | None = None) -> None:
    """啟動與每日核對共用；同家排隊，彼此失敗不影響。"""
    relay = relay or ClaudeRelay(HermesSettings())
    for provider, lock in _LOCKS.items():
        if not _enabled(provider):
            continue
        try:
            async with lock:
                if not _enabled(provider):
                    continue
                view = await _inspect(relay, provider)
                for row in view.rows:
                    if row.automatic and _enabled(provider):
                        await _release(bot, provider, row)
                if _enabled(provider):
                    _notify(snapshot(provider))
        except Exception as exc:  # 邊界：每日檢查分供應商處理，避免一家故障拖累另一家
            logger.exception("%s 模型清單更新中斷", provider)
            owner_alerts.emit(f"{provider}_api", "catalog",
                              f"{PROVIDER_LABELS[provider]} 模型更新中斷（{type(exc).__name__}），請在模型更新面板核對結果。",
                              severity="warning")


async def _change(bot, view: Overview, action: str, model: str) -> str:
    provider = view.provider
    cfg = load_llm_runtime_config()
    policy = cfg.update_policy(provider).model_copy(deep=True)
    if action in ("smart", "auto", "manual"):
        policy.strategy = action
        message = "更新策略已儲存，下次排程生效。"
    elif action == "rollback":
        row = next((r for r in view.rows if r.current == model and r.previous), None)
        if not row:
            raise _Changed("上一版在工作區不可用，保留現版。")
        policy.reverted.append(model)
        if model not in policy.deferred:
            policy.deferred.append(model)
        message = f"已回復 {row.previous}，暫緩 {model}。"
    else:
        row = next((r for r in view.rows if r.candidate and r.candidate == model), None)
        if row and action == "defer" and not row.deferred:
            policy.deferred.append(model)
            message = f"已暫緩 {model}。"
        elif row and action == "resume" and row.deferred:
            policy.deferred.remove(model)
            policy.attempts.pop(model, None)
            message = f"{model} 已恢復，下次排程依策略檢查。"
        else:
            raise _Changed(_STALE)
    await _save(bot, provider, cfg, policy)
    if action == "rollback":
        owner_alerts.inform(f"{provider}_api", "release", message)
    return message


async def execute(bot, provider: str, action: str, token: str, model: str = "") -> str:
    """面板的重新檢查只讀清單與價目。付費操作重查後比對整頁，只處理確認過的項目。"""
    if provider not in _LOCKS or not _enabled(provider):
        return "供應商已停用。"
    async with _LOCKS[provider]:
        try:
            view = snapshot(provider)
            if not view.enabled or token != view.token:
                return _STALE
            if action in ("approve", "rollback", "refresh"):
                view = await _inspect(ClaudeRelay(HermesSettings()), provider)
                if action == "refresh":
                    _notify(view)
                    return "已重新檢查，未送出付費試答。"
                if not view.enabled or token != view.token:
                    return _STALE
            if action == "approve":
                selected = [r for r in view.rows if r.ready and (not model or r.candidate == model)]
                if not selected:
                    return "沒有可驗收的候選版本。"
                result = "\n".join([await _release(bot, provider, row) for row in selected])
            else:
                result = await _change(bot, view, action, model)
            if action in ("approve", "rollback", "defer"):
                _notify(snapshot(provider))
            return result
        except _Changed as exc:
            return str(exc)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("線上模型操作 %s %s 未完成（%s）", provider, action, type(exc).__name__)
            return "操作未完成，請檢查用量與設定再重試。"
