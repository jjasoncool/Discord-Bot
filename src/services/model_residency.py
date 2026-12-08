"""模型常駐：群主勾的模型 bot 一直載著、釘選，不見了自己載回；主控台「模型」的載入、卸載、換角色也在這裡做。

架構定位：服務層（services），不 import discord。依賴 `services.llm_service`（`held_backend` 拿著閘門的後端會話、閘門外唯讀的
  `backend_inventory`、`pin_model`）、`sys_settings`（設定檔與它的寫入、細項設定、維護時段）、`utils`（runtime 檔、群主通知）、
  `llm.client.gpu_gate`（閘門現況，被動量佔用時看）。
  上層：介面層 `commands.owner_alert_commands`（建一份、每分鐘叫 `tick`、登記狀態面板那一項、主控台用的薄方法）、
  `commands.admin_status`（「全部重測」只看 `look`）。
  下層：Lemonade 的管理 API（經 `LLMService`）、設定檔 `llm_runtime_config.json`、`settings/runtime/model_residency.json`。

介面：
- `ModelResidency(llm, ocr_probe=, path=, settings=, clock=, now=)`（`ocr_probe` 給驗讀字模型的那題）：
  `tick(want_snapshot=)` → `ResidencyTick`（每分鐘一輪；None＝操作鎖被拿著、這輪略過）；`look()`（只看、不解除停用）；
  `retest(key)`（私訊與狀態面板那一列的「重新偵測」：停用那一則解除停用，其他只看）；
  `resume()`（解除停用：停用那一則的重新偵測、主控台的「解除停用」）；`status()`（狀態面板，只讀）；
  `describe(model)`（讀圖那一列接的現況）；`busy_with`（正在做的操作）。
- 主控台：`screen()` → `ModelsScreen`（畫面資料）；`try_start(label)`／`run_op(label, op)`（操作鎖、背景跑一個操作、程式錯誤停用）；
  `apply_page(page_models, picked)`（選單送出：先取消再勾）、`check(name)`（勾＝閘門裡載入、確認、寫設定檔、重讀後才釘）、
  `uncheck(name)`（取消＝先寫設定檔、再解釘、卸載；角色模型擋下，讀字模型＝同一次清空 `ocr_model`），都回結果一句。
- `watch_retired(old)`：換角色成功、放閘門之後盯換下來的那顆一陣子，又被叫回來就卸掉（換角色自己會開、新的換角色會取消上一次的）。
- 換角色：`role_plan(role, new)` → `RolePlan`（確認畫面：改哪些鍵、提醒、擋下）、`switch_role(role, new, expect_old=)`
  （閘門裡驗過才寫設定檔、收尾重讀設定檔決定、不行就退回）；純函式 `config_changes_for(role, new, cfg)`、
  `switch_blocked_by_maintenance(now, settings)`、`digest(name)`（按鈕上的模型短碼）。
- `is_resident(model)`／`stopped_note(path=)`：讀圖用（現讀設定檔與 runtime 檔）。
- `ALERT_KIND`、`RESIDENCY_FILE`、`KNOWN_TYPES`；純函式 `slot_block`／`vram_check`／`footprint_valid`／`measure_seen`／`outside_wipe`。

規則：
- 常駐清單只在設定檔 `backends.<後端>.resident_models`（群主的意圖）；bot 的執行狀態（停用、正在做、量到的佔用、bot 釘過的、
  bot 最後一次寫設定檔後的樣子）只在 runtime 檔，經 `utils.runtime_file` 讀寫（缺檔或壞檔＝沒停用、沒量過、沒釘過）。
- 每分鐘的檢查是唯一的輪詢：勾著的在而沒釘就釘；不在滿兩分鐘、守門都過（不在維護時段、後端最近沒壞過、外面沒剛清空、格子、
  顯示卡）才拿閘門載回，拿到閘門後再看一次維護時段與放不放得下；一輪最多碰一顆，照檔案大小由小到大。
- 載入一律不存進後端、不帶釘選；載完不論後端回什麼都比對前後（別顆不見或行程換了＝清空）；確認能算（`ocr_load_options` 有它的
  讀一張小白圖，其他照類型送最小請求）；之後重讀設定檔，還在常駐清單上才釘、記進 `pinned_by_bot`。
  送出第一個會改後端的請求之前先在 runtime 檔記 `attempt`，記不下就不送；新行程或下一輪看到它還在＝上次做到一半中斷，停用。
- 主模型載著的時候要載別顆（每分鐘的檢查載回、主控台勾選、換讀字或重排、換失敗退回時載回舊的），估計載完它用到的卡剩不到
  「快滿了」的門檻：同一段閘門裡載之前先量一次主模型的產生速度（固定一題），載完那幾張卡真的很擠就再量；掉超過
  `main_slowdown_ratio` 再量一次確認，兩次都掉才卸主模型、照設定檔載回、照原本的釘選補釘、再量一次。剩很多、算不出來、
  量不到速度都不量、不重載。同一顆一小時最多為它重載一次主模型（之後只載它）；重載主模型本身不會再觸發；重載後還是慢不再試、
  私訊一次（key `slow_<那顆>`）、不停用。
- 每分鐘的檢查載入失敗一次就整個停（`stopped`）、私訊，等群主解除；收拾（卸掉這次載的、載回跟著不見的：照檔案大小由小到大、
  主模型最後）照做。
- bot 釘過、設定檔已經不要的（不在常駐清單、也不是任何角色）每分鐘解除釘選；群主自己在後端釘的不碰。設定檔的角色或常駐清單
  不是 bot 寫的那樣（被手改、被舊內容蓋回）私訊一行、只講一次。
- 主控台的操作與每分鐘的檢查共用一把操作鎖（不等）：拿不到的那一方這次不做。
- 主控台的操作失敗自己收拾（卸掉這次載的、載回跟著不見的）；收拾得了不停用（群主在看結果），收拾不了才停用、私訊。
  取消先寫設定檔再卸：寫不成就什麼都沒動；反過來的話寫失敗時已經卸掉、設定檔卻還勾著，兩分鐘後又被載回、釘住。
- 自動載入停用中不擋主控台的勾選、取消與換角色（群主按的、常常正是在修停用的原因），成功也不解除停用。
- 換角色：設定檔只在新模型驗過之後寫、釘選只在重讀確認設定檔是新的之後做；寫入結果只看重讀的設定檔（新的＝已提交、舊的＝退回、
  第三個值＝不動模型、停用）；停機被取消時不退回（停機只給十秒，做不完），留下 attempt 交給重啟後停用並私訊。
  主模型只換等於舊主模型的插話、人格欄位；換主模型照試（有速度比較兜底：新的不到舊的一半再量一次，還是不到就退回），
  讀字、重排照放不放得下擋；讀字的新模型在 `ocr_load_options` 沒有參數就擋；向量不在主控台換；審核只改設定檔。
  維護時段，以及換到一半會撞進 04:00 的那段不換；閘門裡寫設定檔前再看一次。
- 停用的警報 key 固定 `stopped`、主控台結果的一行 key `console`、每顆模型的「要群主」key 是模型名稱，互相不會順手解除；
  「重新偵測」只有停用那一則（面板那一列沒有警報時也算）解除停用，其他幾則只看現況：那幾則的原因跟停用無關。

例外與決策：
- 失敗一次全部停：後端載入失敗會把全部模型清掉；只停那一顆的話下一輪載下一顆、再清空一次。被清掉的主模型、向量、重排下一個請求
  自己會叫回來，群主也馬上收到私訊。「全部重測」只看、不解除停用：原因還沒排除前再清空一次正是要防的。
- 格子連設定檔要用、現在不在的角色模型一起算（預留），不是角色的不能把一類釘滿：只數載著的話，半夜沒人講話時常駐會先把勾著的
  舊主模型載進去釘住，早上主模型的請求被拒、對話全停。
- 卡的 id 是 Windows 的 adapter LUID，只保證開機期間不變：量到的佔用記下當時全部卡的 id、選項指紋、後端版本，任一不同整筆作廢。
  量過的只看它用到的那幾張卡（另一張卡快滿不擋它）；沒量過的照檔案大小比：只放一張卡的不知道是哪一張（後端的裝置編號對不到
  卡號），有一張放得下就算，其他跟合計比。放哪幾顆是群主決定，bot 只擋放不下的（預設不另留餘裕：讀字模型載完那張卡只剩約
  0.1 GiB 照樣正常）；剩不到「快滿了」的門檻只標出來；剩多少算不出來（後端不給每張卡用量）不算快滿。
- 收拾時主模型最後載回：顯示卡快滿時先載的大模型會被擠到共用記憶體（後端不回錯、只是慢），讀不到檔案大小時也照這條。
- 主模型要不要重載看速度、不看剩多少：主模型先在、讀字模型後載（那張卡剩約 0.1 GiB）時主模型慢三成；重排後載（剩約 0.9）
  照樣正常。只看剩多少的話，重排每次被載回都會白白重載一次主模型（AI 排隊等它載回）。載之前量的速度當基準：主模型在那之前
  就已經慢了的話比不出來（基準本身就是慢的）。
- 會自己載入或卸載模型的只有這幾處：每分鐘的檢查（勾著的不在滿兩分鐘才載）、收拾（卸這次載的、載回跟著不見的）、
  盯換下來的（只卸、不載），以及唯一會重載載著的模型的那條：上面的主模型速度重載（量到真的變慢才做）。載著的不因為參數跟
  設定檔不同、量到的佔用作廢、釘選掉了（只補釘）、順序不理想而重載。主控台的勾選與換角色是群主按的：載著但參數跟設定檔
  不同的照設定檔重載（選單與確認畫面先講）。
- 被動量佔用：請求叫起來的主模型、向量也要量得到；只在 health 前後一致、閘門沒人拿、跟上一輪比只多一顆出現時量，只往大的方向改。
- 外面清空過（兩顆以上同時不見或行程一起換）先等十分鐘：群主自己重啟、升級後端也會走到這裡，等太久讀字模型就一直不在。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import secrets
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from llm.client import gpu_gate
from llm.client.gpu_gate import GpuBusy
from llm.client.http_client import BackendInventory, LlmAPIError, LlmConnectionError, LlmTimeoutError, backend_message
from llm.client.tool_calls import has_tool_call_text
from llm.prompt.answer_line import has_thinking
from llm.prompt.prompt_builder import model_note_files
from sys_settings import switches
from sys_settings.llm_settings import (
    MODEL_ROLE_LABELS, LLMServiceSettings, LLMRuntimeConfig, ModelResidencySettings, RuntimeConfigNotWritten,
    load_llm_runtime_config, model_key, preview_llm_runtime_config,
)
from utils.safe_write import JsonChange, JsonSet, NotWrittenError
from sys_settings.paths import runtime_path
from sys_settings.time_settings import APP_TZ, in_maintenance
from utils import hot_files, owner_alerts, runtime_file
from utils.background_tasks import spawn
from utils.owner_alerts import RetestResult, Status

if TYPE_CHECKING:
    from services.llm_service import BackendSession, LLMService

logger = logging.getLogger(__name__)

#: 群主通知的種類（狀態面板那一項「模型常駐」）
ALERT_KIND = "model_residency"
#: runtime 檔的位置；測試行程由 `test/__init__.py` 換成暫存檔
RESIDENCY_FILE = runtime_path("model_residency.json")
#: 停用警報與主控台結果那一行的 key（跟每顆模型的 key 分開：`inform` 會順手解除同一把）
STOPPED_KEY = "stopped"
CONSOLE_KEY = "console"
#: 閘門持有者
OWNER_TICK = "models:residency"
#: 請求會自己叫回來的角色：沒量過放不下時只等、不私訊（叫回來時 bot 會看到它出現、量一次）
_RECALLED_ROLES = ("model", "ambient_model", "personality_model", "embed_model", "rerank_model")
#: 會跟常駐搶格子的角色（審核是換入用的，不算）
_SLOT_ROLES = ("model", "ambient_model", "personality_model", "ocr_model", "embed_model", "rerank_model")
#: 能確認能算、能常駐的類型（主控台的「模型」畫面也照這一份）
KNOWN_TYPES = ("llm", "embedding", "reranking")
#: 被動量佔用：總和小於這個（GiB）當雜訊
_SEEN_NOISE_GB = 0.05
#: 量到的佔用在某張卡小於這個（GiB）當沒用到那張卡（前後兩次讀的雜訊）
_USED_GB = 0.05

#: 驗讀字模型的那題（讀一張小白圖的請求）；介面層給，服務層不建讀圖核心
OcrProbe = Callable[[], Awaitable[list[dict[str, Any]]]]


# ---------- 純函式：格子、顯示卡、佔用、外面清空 ----------

def _restore_line(names: tuple[str, ...], after: Optional[BackendInventory]) -> str:
    if after is None:
        return "；無法確認復原後的模型狀態"
    online = [name for name in names if after.live(name) is not None]
    missing = [name for name in names if after.live(name) is None]
    return (f"；目前在線：{'、'.join(online)}" if online else "") + \
        (f"；未載回：{'、'.join(missing)}" if missing else "")


def _type_of(name: str, inventory: BackendInventory) -> Optional[str]:
    entry = inventory.loaded.get(model_key(name))
    if entry is not None and entry.type:
        return entry.type
    listed = (inventory.available or {}).get(model_key(name))
    return listed.type if listed is not None else None


def _labels(fields: tuple[str, ...]) -> str:
    return "、".join(MODEL_ROLE_LABELS.get(f, f) for f in fields)


def slot_block(model: str, kind: str, inventory: BackendInventory, cfg: LLMRuntimeConfig) -> Optional[str]:
    """這一類的格子放不放得下它：佔用（行程活著、一般格子、不是它自己）＋預留（設定檔要用、這一類、現在不在、不是它的角色模型）＋1
    不能超過格數；它不是角色時，載了之後這一類釘住的不能等於格數。放得下回 None，不然回原因。"""
    if inventory.max_models is None:
        return "讀不到 Lemonade 每類幾格"
    limit = inventory.max_models.get(kind)
    if limit is None or limit < 0:
        return None
    key = model_key(model)
    occupied = [e for e in inventory.loaded.values() if e.alive and e.standard and e.type == kind and e.name != key]
    roles = cfg.model_roles()
    reserved = []
    for name, fields in roles.items():
        if name == key or not any(f in _SLOT_ROLES for f in fields):
            continue
        if inventory.live(name) is None and _type_of(name, inventory) == kind:
            reserved.append((name, fields))
    if len(occupied) + len(reserved) + 1 > limit:
        if reserved:
            name, fields = reserved[0]
            reason = f"載 {model} 會佔掉 {name}（{_labels(fields)}）要用的格子，它現在不在" + \
                ("、請求會再叫它" if any(f in _RECALLED_ROLES for f in fields) else "")
        else:
            names = "、".join(f"{e.name}{'📌' if e.pinned else ''}" for e in occupied)
            reason = f"{kind} 的 {limit} 格已經被 {names} 佔著，載 {model} 會擠掉其中一顆"
            if occupied and all(e.pinned for e in occupied):
                reason += "（全被釘著，Lemonade 會直接拒絕）"
        if key not in roles:
            reason += f"；{model} 不是設定檔用到的模型（可能是換下來的舊主模型），不要的話到主控台「模型」取消勾選"
        return reason
    if key not in roles and limit > 0:
        pinned = [e for e in occupied if e.pinned]
        if len(pinned) + 1 >= limit:
            return f"載了會讓 {kind} 的格子全被釘住，之後設定檔換模型時 Lemonade 會拒絕載入新的那顆"
    return None


def footprint_valid(record: Optional[dict[str, Any]], inventory: BackendInventory, fingerprint: str) -> bool:
    """量過的佔用還能不能用：卡組、選項指紋、後端版本都對得上，而且它的每一張卡這次都找得到；任一不同整筆作廢（不准逐張跳過）。"""
    if not isinstance(record, dict) or not inventory.gpus:
        return False
    ids = sorted(g.id for g in inventory.gpus)
    gpus = record.get("gpus")
    return (isinstance(gpus, dict) and bool(gpus) and sorted(record.get("gpu_set") or []) == ids
            and all(card in ids for card in gpus) and record.get("options") == fingerprint
            and record.get("version") == inventory.version)


def _single_card(options: Optional[dict[str, Any]]) -> bool:
    """載入參數只放一張卡（`llamacpp_device` 是單一一張、或 `-sm none`）。"""
    options = options or {}
    device = str(options.get("llamacpp_device") or "")
    args = str(options.get("llamacpp_args") or "")
    return (bool(device) and "," not in device) or "-sm none" in " ".join(args.split())


@dataclass(frozen=True)
class VramVerdict:
    """顯示卡判斷：`block` 放不下的原因（None＝放得下）；`wait`＝讀不到、或請求會叫回來的角色（只等、不私訊）；
    `left_gb`＝估計載完它用到的卡最少剩多少（算不出來是 None）；`measured`＝照量到的佔用算的。"""
    block: Optional[str] = None
    wait: bool = False
    left_gb: Optional[float] = None
    measured: bool = False

    def tight(self, threshold: float) -> bool:
        """估計載完會剩不到門檻；算不出來不算（不知道就不當成快滿）。"""
        return self.left_gb is not None and self.left_gb < threshold


def vram_check(model: str, inventory: BackendInventory, *, footprint: Optional[dict[str, Any]], fingerprint: str,
               options: Optional[dict[str, Any]], size_gb: Optional[float], recalled: bool,
               margin: float, freed: Optional[dict[str, float]] = None, freed_somewhere: float = 0.0) -> VramVerdict:
    """它放不放得下（見模組說明）。量過的只看它用到的卡：每張要「它的佔用＋餘裕」；沒量過的照檔案大小：只放一張卡的有一張放得下
    就算（剩多少取放得下的那幾張裡最少的，寧可把快滿估多），其他跟合計比（剩多少取平均）。`freed`＝會先卸掉的那顆量過的每張卡
    佔用；`freed_somewhere`＝會先卸掉、沒量過的那顆的檔案大小（不知道在哪張卡：只放一張卡的當成就在要放的那張，其他加進合計）。
    system-stats 404 不看；其他讀不到只等。放不下時請求會叫回來的角色只等、不私訊。"""
    if not inventory.gpus_supported:
        return VramVerdict()
    if not inventory.gpus:
        return VramVerdict("讀不到每張卡用了多少", wait=True)
    free = {g.id: g.free_gb + (freed or {}).get(g.id, 0.0) for g in inventory.gpus}
    if footprint_valid(footprint, inventory, fingerprint):
        need = {card: float(gb) for card, gb in footprint["gpus"].items() if float(gb) >= _USED_GB}
        if not need:
            return VramVerdict(measured=True)
        left = min(free[card] - need[card] for card in need)
        if any(free[card] < need[card] + margin for card in need):
            return VramVerdict(f"顯示卡放不下：量過要 {sum(need.values()):.1f} GiB，它用的卡剩 "
                               + "、".join(f"{free[c]:.1f}" for c in need) + " GiB", wait=recalled, left_gb=left,
                               measured=True)
        return VramVerdict(left_gb=left, measured=True)
    if size_gb is None:
        return VramVerdict(f"不知道 {model} 的檔案大小，也沒量過，判斷不了放不放得下", wait=recalled)
    if _single_card(options):
        room = {card: gb + freed_somewhere for card, gb in free.items()}
        fits = [gb - size_gb for gb in room.values() if gb >= size_gb + margin]
        if not fits:
            most = max(room.values())
            return VramVerdict(f"顯示卡放不下：沒量過，檔案 {size_gb:.1f} GB，只放一張卡，剩最多的那張剩 {most:.1f} GiB",
                               wait=recalled, left_gb=most - size_gb)
        return VramVerdict(left_gb=min(fits))
    total = sum(free.values()) + freed_somewhere
    left = (total - size_gb) / len(free)
    if total < size_gb + margin:
        return VramVerdict(f"顯示卡放不下：沒量過，檔案 {size_gb:.1f} GB，兩張卡合計剩 {total:.1f} GiB", wait=recalled,
                           left_gb=left)
    return VramVerdict(left_gb=left)


def measure_seen(previous: Optional[BackendInventory], current: BackendInventory) -> Optional[tuple[str, dict[str, float]]]:
    """每分鐘看到一顆新出現時量它的佔用：兩輪都穩（health 前後一致）、只有一顆出現、沒有別的消失或行程換掉，
    每張卡這次−上次（負的當 0），總和太小當雜訊。消失那個方向不量（同時有別的在載入會讓差值偏小）。"""
    if previous is None or not previous.steady or not current.steady or not previous.gpus or not current.gpus:
        return None
    before = {n: e.pid for n, e in previous.loaded.items() if e.alive}
    after = {n: e.pid for n, e in current.loaded.items() if e.alive}
    appeared = [n for n in after if n not in before]
    if len(appeared) != 1 or any(n not in after or after[n] != pid for n, pid in before.items()):
        return None
    used_before = {g.id: g.used_gb for g in previous.gpus}
    delta = {g.id: max(0.0, g.used_gb - used_before.get(g.id, g.used_gb)) for g in current.gpus}
    if sum(delta.values()) < _SEEN_NOISE_GB:
        return None
    return appeared[0], delta


def outside_wipe(previous: Optional[BackendInventory], current: BackendInventory, swap_in: set[str]) -> bool:
    """跟上一輪比，換入清單以外的模型有兩顆以上同時不見或行程一起換掉：後端剛被清空過（別人的載入失敗、重啟後端）。"""
    if previous is None:
        return False
    gone = 0
    for name, entry in previous.loaded.items():
        if not entry.alive or name in swap_in:
            continue
        now = current.loaded.get(name)
        if now is None or not now.alive or now.pid != entry.pid:
            gone += 1
    return gone >= 2


def _gpu_delta(before: BackendInventory, after: BackendInventory) -> Optional[dict[str, float]]:
    if not before.gpus or not after.gpus:
        return None
    used = {g.id: g.used_gb for g in before.gpus}
    return {g.id: max(0.0, round(g.used_gb - used.get(g.id, g.used_gb), 3)) for g in after.gpus}


def _used_left(before: BackendInventory, after: BackendInventory) -> Optional[float]:
    """載完之後它用到的那幾張卡（前後差至少 `_USED_GB`）最少剩多少；讀不到、看不出用了哪張回 None。"""
    delta = _gpu_delta(before, after)
    if not delta or not after.gpus:
        return None
    free = {g.id: g.free_gb for g in after.gpus}
    used = [free[card] for card, gb in delta.items() if gb >= _USED_GB and card in free]
    return min(used) if used else None


def _fingerprint(cfg: Optional[LLMRuntimeConfig], name: str, inventory: Optional[BackendInventory]) -> str:
    """量到的佔用跟哪份載入參數對：記的時候與比的時候都照這一條（設定檔的參數；沒寫照後端存著的）。"""
    from services.llm_service import options_fingerprint
    listed = ((inventory.available or {}) if inventory is not None else {}).get(model_key(name))
    return options_fingerprint(cfg.load_options_for(name) if cfg is not None else None,
                               listed.saved_options if listed is not None else None)


def _left_line(inventory: Optional[BackendInventory]) -> str:
    if inventory is None or not inventory.gpus:
        return ""
    return "、".join(f"第 {n} 張卡剩 {g.free_gb:.1f} GiB" for n, g in enumerate(inventory.gpus, 1))


def _reason(exc: BaseException) -> str:
    return (backend_message(exc) or str(exc) or type(exc).__name__)[:200]


def _now_text(now: datetime) -> str:
    return now.astimezone(APP_TZ).strftime("%m-%d %H:%M")


# ---------- 換角色：改哪些鍵、維護時段 ----------

#: 主控台能換的角色 → 設定檔欄位（向量不換：換了聊天、人物、情報索引的向量全部要重算；插話、人格跟著主模型）
SWITCH_ROLES = {"main": "model", "ocr": "ocr_model", "rerank": "rerank_model", "moderation": "moderation_model"}
ROLE_WORDS = {"main": "主模型", "ocr": "讀字模型", "rerank": "重排模型", "moderation": "審核模型"}
#: 量速度那題：固定一段說明文字（長度寫死，新舊兩顆比的是同一題；開頭放亂數不吃提示詞快取）；不讀任何功能的 prompt 檔，
#: 被改短或改名時新舊的數字就不能比
_SPEED_PASSAGE = (
    "這是一段給模型量產生速度用的說明文字，內容本身不重要，重要的是每次都一樣長。" * 12
    + "請把上面這段重新整理成條列，每一條都寫完整的句子，盡量寫長一點，不要停下來問問題，也不要只寫一句就結束。"
)
#: 驗看圖那題的圖：一張紅色方塊（解碼一次就好）
_RED_SQUARE: Optional[str] = None


def _red_square() -> str:
    global _RED_SQUARE
    if _RED_SQUARE is None:
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (64, 64), (220, 30, 30)).save(buffer, format="JPEG")
        _RED_SQUARE = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    return _RED_SQUARE


def digest(name: Optional[str]) -> str:
    """模型名稱放進按鈕 custom_id 的短碼（sha256 前 10 碼；沒有就是 -）：按下時照現在的清單與設定檔解回名稱，對不到＝畫面過期。"""
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:10] if name else "-"


def switch_blocked_by_maintenance(now: datetime, settings: ModelResidencySettings) -> bool:
    """現在在維護時段，或換到一半會撞進維護時段（等閘門上限＋持閘上限之後碰到 04:00）：人格萃取 04:00 一次解析好模型名稱、
    整批用到 07:30，換到一半的主模型會讓那一批用到換下來的那顆。"""
    later = now + timedelta(seconds=settings.gate_seconds + settings.gate_hold_max_seconds)
    return in_maintenance(now) or in_maintenance(later)


def config_changes_for(role: str, new: Optional[str], cfg: LLMRuntimeConfig) -> list[JsonChange]:
    """換角色要改設定檔的哪些鍵（確認畫面與實際寫入共用）：主模型只改等於舊主模型的插話、人格（空著的不動：插話空著＝關著）；
    常駐帶過去（舊的在清單上就在同一個位置換成新的，新的已在清單上就只拿掉舊的）；審核換的是換入清單裡的那一顆。"""
    field_name = SWITCH_ROLES[role]
    old = getattr(cfg, field_name)
    changes: list[JsonChange] = [JsonSet((field_name,), new)]
    if role == "main":
        for extra in ("ambient_model", "personality_model"):
            value = getattr(cfg, extra)
            if value and value.strip() and model_key(value) == model_key(old):
                changes.append(JsonSet((extra,), new))
    profile = cfg.backends.get(cfg.backend)
    if profile is None:
        return changes
    if role == "moderation":
        swap = list(profile.swap_in_models)
        keys = [model_key(n) for n in swap]
        if old and model_key(old) in keys:
            index = keys.index(model_key(old))
            swap = swap[:index] + ([new] if new and model_key(new) not in keys else []) + swap[index + 1:]
        elif new and model_key(new) not in keys:
            swap.append(new)
        if swap != list(profile.swap_in_models):
            changes.append(JsonSet(("backends", cfg.backend, "swap_in_models"), swap, after="model_load_options"))
        return changes
    resident = list(cfg.resident_models())
    keys = [model_key(n) for n in resident]
    if old and model_key(old) in keys:
        index = keys.index(model_key(old))
        replacement = [new] if new and model_key(new) not in keys else []
        changes.append(JsonSet(("backends", cfg.backend, "resident_models"),
                               resident[:index] + replacement + resident[index + 1:], after="swap_in_models"))
    return changes


# ---------- 讀圖用的查詢（現讀設定檔與 runtime 檔） ----------

def _config_path() -> str:
    return LLMServiceSettings().llm_runtime_model_path


def is_resident(model: Optional[str], *, path: Optional[str] = None) -> bool:
    """這顆勾了常駐沒（現讀設定檔；讀不到算沒勾）。"""
    if not model:
        return False
    try:
        cfg = load_llm_runtime_config(path or _config_path())
    except RuntimeError:
        return False
    return model_key(model) in {model_key(name) for name in cfg.resident_models()}


def stopped_note(*, path: Optional[str] = None) -> Optional[str]:
    """自動載入停用中的原因（沒停用回 None）。"""
    stopped = runtime_file.load(path or RESIDENCY_FILE).get("stopped")
    if not isinstance(stopped, dict):
        return None
    return str(stopped.get("reason") or "原因沒記下")


# ---------- 主控台「模型」畫面要的資料 ----------

@dataclass(frozen=True)
class ModelsScreen:
    """畫面資料（主控台畫）：`inventory` 是 None＝讀不到（`problem` 寫原因）；`resident` 是設定檔的常駐清單；`stopped`、`busy`
    是停用與正在做的操作的一句；`footprints` 是量到的佔用；`tight_gb`、`config` 照現讀的。"""
    config: Optional[LLMRuntimeConfig]
    inventory: Optional[BackendInventory]
    resident: tuple[str, ...]
    footprints: dict[str, Any]
    stopped: Optional[str]
    busy: Optional[str]
    problem: str = ""


class _SwitchFailed(Exception):
    """換角色的某一步沒過（預期內的失敗）：收尾照設定檔退回。"""


@dataclass
class RolePlan:
    """換角色的確認畫面資料：`changes` 要改的鍵（`lines` 給人看）；`warns` 只提醒；`blocks` 擋下（有就不給確定）；`steps` 怎麼換。"""
    role: str
    old: Optional[str]
    new: Optional[str]
    changes: list[JsonChange] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    warns: list[str] = field(default_factory=list)
    blocks: list[str] = field(default_factory=list)
    steps: str = ""


# ---------- 結果 ----------

@dataclass(frozen=True)
class ResidencyTick:
    """一輪的結果：`snapshot`＝最後一次讀到的「名稱 → health 那一筆」（讀圖吃這份；None＝查不到）；`reloaded`＝這輪載回的。"""
    snapshot: Optional[dict[str, dict]]
    reloaded: tuple[str, ...] = ()


@dataclass(frozen=True)
class _MainSpeed:
    """載別顆之前量的主模型速度：`main` 主模型名稱、`before` 產生速度（token／秒）、`pinned` 原本釘著沒（重載後照這個補釘）。"""
    main: str
    before: float
    pinned: bool


@dataclass(frozen=True)
class _MainCheck:
    """`_main_after` 的結果：`notes` 給結果的幾句；`failure` 不是 None＝重載主模型沒成（主模型可能不在）；`reloaded` 重載過主模型。"""
    notes: list[str]
    failure: Optional[str] = None
    reloaded: bool = False


@dataclass
class LoadOutcome:
    """`_load_one` 的結果：`ok`；`kind`（失敗的種類：load／timeout／verify／wiped／main）；`detail`；`vanished`（跟著不見的）；
    `restored`（收拾後跟原本一樣）；`after`（最後讀到的現況）；`footprint`（這次量到的每張卡佔用）；`notes`（多講的幾句）。"""
    ok: bool
    kind: str = ""
    detail: str = ""
    vanished: tuple[str, ...] = ()
    restored: bool = True
    after: Optional[BackendInventory] = None
    footprint: Optional[dict[str, float]] = None
    seconds: float = 0.0
    notes: list[str] = field(default_factory=list)


class ModelResidency:
    """模型常駐的本體（見模組說明）。"""

    def __init__(self, llm: "LLMService", *, ocr_probe: Optional[OcrProbe] = None,
                 path: Optional[str] = None, settings: Optional[ModelResidencySettings] = None,
                 clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = lambda: datetime.now(APP_TZ),
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._llm = llm
        self._ocr_probe = ocr_probe
        self.path = path or RESIDENCY_FILE
        self.settings = settings or ModelResidencySettings()
        self._clock = clock
        self._now = now
        self._sleep = sleep
        #: 換角色之後盯換下來的那顆的背景工作
        self._watch_task: Optional[asyncio.Task] = None
        #: 正在做的操作（操作鎖）：(說明, 幾點開始)
        self.busy_with: Optional[tuple[str, datetime]] = None
        self._absent_since: dict[str, float] = {}
        self._load_now: set[str] = set()
        self._pin_failed: dict[str, Optional[int]] = {}
        self._warned: dict[str, str] = {}
        self._previous: Optional[BackendInventory] = None
        self._wipe_until = 0.0
        self._wipe_at: Optional[datetime] = None
        self._wipe_count = 0
        self._stopped: Optional[dict[str, Any]] = None
        self._waiting: dict[str, str] = {}
        self._last: Optional[tuple[datetime, str, str]] = None   # (幾點查, 燈號, 一行)
        self._slot_alerts: set[str] = set()
        #: 為了載某一顆而重載主模型的時刻（`_clock`）：同一顆一小時最多一次
        self._main_reloaded: dict[str, float] = {}
        self._started = False

    # ---------- runtime 檔 ----------

    def _state(self) -> dict[str, Any]:
        return runtime_file.load(self.path)

    async def _write(self, **fields: Any) -> None:
        await asyncio.to_thread(runtime_file.update, self.path, **fields)

    def _config(self, *, fresh: bool = False) -> Optional[LLMRuntimeConfig]:
        """設定檔現在的樣子；`fresh` 直接讀檔（不走快取的修改時間判斷）：收尾一律照磁碟上的決定。"""
        path = self._llm.settings.llm_runtime_model_path
        if fresh:
            hot_files.forget(path)
        try:
            return load_llm_runtime_config(path)
        except RuntimeError:
            return None

    # ---------- 操作鎖 ----------

    def try_start(self, label: str) -> bool:
        """試著拿操作鎖（不等）：拿到回 True；主控台的操作與每分鐘的檢查共用。"""
        if self.busy_with is not None:
            return False
        self.busy_with = (label, self._now())
        return True

    def done(self) -> None:
        self.busy_with = None

    # ---------- 停用 ----------

    def stopped(self) -> Optional[dict[str, Any]]:
        if self._stopped is None:
            stopped = self._state().get("stopped")
            if isinstance(stopped, dict):
                self._stopped = stopped
        return self._stopped

    async def _stop(self, kind: str, model: str, reason: str, *, vanished: tuple[str, ...] = ()) -> None:
        """停用：先記憶體、再寫檔（寫 `stopped`、清 `attempt`）、最後發警報；寫檔失敗這個行程照樣停。"""
        record = {"kind": kind, "model": model, "reason": reason, "at": self._now().isoformat(), "vanished": list(vanished)}
        self._stopped = record
        note = ""
        try:
            await self._write(stopped=record, attempt=None)
        except OSError as exc:
            logger.error("模型常駐：停用狀態寫不進檔：%s", exc)
            note = "（停用狀態沒寫進檔，bot 重啟後會忘記）"
        logger.error("模型常駐自動載入停用：%s %s：%s", kind, model, reason)
        owner_alerts.emit(ALERT_KIND, STOPPED_KEY,
                          f"🛑 模型常駐的自動載入停用：{reason}。不再自己載回；修好後按「重新偵測」或到主控台「模型」按「解除停用」。{note}",
                          severity="error")

    # ---------- 每分鐘的檢查 ----------

    async def tick(self, *, want_snapshot: bool = False) -> Optional[ResidencyTick]:
        """一輪：拿不到操作鎖就略過（主控台正在做）。見模組說明的規則。"""
        if not self.try_start("每分鐘的常駐檢查"):
            return None
        try:
            return await self._tick(want_snapshot)
        finally:
            self.done()

    async def _tick(self, want_snapshot: bool) -> ResidencyTick:
        now, clock = self._now(), self._clock()
        state = self._state()
        if isinstance(state.get("attempt"), dict) and self.stopped() is None:
            attempt = state["attempt"]
            await self._stop("interrupted", str(attempt.get("model") or attempt.get("to") or "?"),
                             f"上次{attempt.get('op', '載入')} {attempt.get('model') or attempt.get('to') or '?'} 做到一半中斷"
                             f"（停在 {attempt.get('phase', '?')}，{attempt.get('at', '?')}）")
        cfg = self._config()
        if cfg is None:
            self._last = (now, "watch", "設定檔讀不到，不知道勾了哪些")
            return ResidencyTick(None)
        resident = cfg.resident_models()
        bot_pinned = [str(n) for n in state.get("pinned_by_bot") or []]
        await self._notice_hand_edits(cfg, state)
        if not resident and not bot_pinned and not want_snapshot:
            self._last = (now, "ok", "沒有勾常駐的模型")
            self._previous = None
            return ResidencyTick(None)
        inventory = await self._llm.backend_inventory(available=bool(resident))
        if inventory is None:
            self._last = (now, "watch", "查不到 Lemonade 載著哪些模型")
            return ResidencyTick(None)
        if not inventory.residency_supported:
            self._last = (now, "watch" if resident else "ok", "這個後端不能由 bot 載入、釘選模型")
            return ResidencyTick(inventory.loaded_map())
        swap_in = {model_key(n) for n in (cfg.backends.get(cfg.backend).swap_in_models if cfg.backends.get(cfg.backend) else [])}
        if outside_wipe(self._previous, inventory, swap_in):
            self._wipe_until = clock + self.settings.wipe_quiet_seconds
            self._wipe_at = now
            self._wipe_count = sum(1 for n, e in self._previous.loaded.items() if e.alive and n not in swap_in
                                   and (inventory.live(n) is None or inventory.live(n).pid != e.pid))
            logger.warning("模型常駐：%s 有 %d 顆同時不見，後端可能剛被清空，%d 分鐘內不自己載", _now_text(now),
                           self._wipe_count, self.settings.wipe_quiet_seconds // 60)
        await self._measure_seen(inventory, state)
        await self._release_unwanted(cfg, inventory, state)
        await self._repin(cfg, resident, inventory)
        absent = self._track_absent(resident, inventory, clock)
        self._check_slots_pinned(cfg, inventory)
        self._previous = inventory
        if self.stopped() is not None:
            if not owner_alerts.is_active(ALERT_KIND, STOPPED_KEY):
                owner_alerts.emit(ALERT_KIND, STOPPED_KEY,
                                  f"🛑 模型常駐的自動載入停用中（{self._stopped.get('reason')}）。修好後按「重新偵測」。")
            self._last = (now, "alert", f"自動載入停用中：{self._stopped.get('reason')}")
            return ResidencyTick(inventory.loaded_map())
        if not absent:
            self._last = (now, "ok", f"常駐 {len(resident)} 顆都在" if resident else "沒有勾常駐的模型")
            return ResidencyTick(inventory.loaded_map())
        wait = self._wait_reason(now, clock)
        if wait is None:
            wait = await self._backend_trouble()
        if wait is not None:
            self._waiting = {name: wait for name in absent}
            self._last = (now, "watch", f"{'、'.join(absent)} 不在：{wait}")
            return ResidencyTick(inventory.loaded_map())
        return await self._try_reload(cfg, absent, inventory, clock)

    def _wait_reason(self, now: datetime, clock: float) -> Optional[str]:
        if in_maintenance(now):
            return "等 04:00～07:30 的維護時段結束"
        if clock < self._wipe_until:
            return f"{_now_text(self._wipe_at)} 有 {self._wipe_count} 顆同時不見，先等十分鐘再載"
        return None

    async def _backend_trouble(self) -> Optional[str]:
        trouble = await self._llm.backend_trouble(self.settings.quiet_seconds)
        return f"後端最近壞過（{trouble}），先不載" if trouble else None

    def _track_absent(self, resident: list[str], inventory: BackendInventory, clock: float) -> list[str]:
        absent = []
        for name in resident:
            key = model_key(name)
            if inventory.live(key) is not None:
                self._absent_since.pop(key, None)
                self._waiting.pop(key, None)
                if owner_alerts.is_active(ALERT_KIND, name):
                    owner_alerts.inform(ALERT_KIND, name, f"常駐模型 {name} 回來了，先前的狀況解除。")
                self._warned.pop(key, None)
                continue
            self._absent_since.setdefault(key, clock)
            absent.append(name)
        return absent

    async def _try_reload(self, cfg: LLMRuntimeConfig, absent: list[str], inventory: BackendInventory,
                          clock: float) -> ResidencyTick:
        available = inventory.available or {}

        def size(name: str) -> tuple[int, float, str]:
            listed = available.get(model_key(name))
            return (0, listed.size_gb, name) if listed is not None and listed.size_gb is not None else (1, 0.0, name)

        roles = cfg.model_roles()
        swap = {model_key(n) for n in cfg.backends[cfg.backend].swap_in_models} if cfg.backend in cfg.backends else set()
        reasons: list[str] = []
        for name in sorted(absent, key=size):
            key = model_key(name)
            block, warn = self._gate_outside(name, cfg, inventory, roles, swap, clock)
            if block is None:
                outcome = await self._reload(name, cfg)
                # 這輪動過模型（重載主模型時它的行程也換了）：下一輪不拿這輪之前的現況比，免得被當成外面清空
                self._previous = None
                return ResidencyTick(outcome.after.loaded_map() if outcome.after else inventory.loaded_map(),
                                     (name,) if outcome.ok else ())
            reasons.append(f"{name}：{block}")
            self._waiting[key] = block
            if warn:
                self._warn(name, block)
        self._last = (self._now(), "watch", "；".join(reasons))
        return ResidencyTick(inventory.loaded_map())

    def _gate_outside(self, name: str, cfg: LLMRuntimeConfig, inventory: BackendInventory, roles: dict,
                      swap: set[str], clock: float) -> tuple[Optional[str], bool]:
        """閘門外的守門（照順序，第一條沒過的就是原因）：回 (原因, 要不要私訊群主)。"""
        key = model_key(name)
        listed = (inventory.available or {}).get(key)
        if key in swap:
            return "是換入用的模型（用時才換進來），不能常駐", True
        if listed is None:
            return "Lemonade 清單上沒有它（被刪了、或名字打錯）", True
        if listed.type not in KNOWN_TYPES:
            return f"類型是 {listed.type}，沒辦法確認能算", True
        since = self._absent_since.get(key, clock)
        if key not in self._load_now and clock - since < self.settings.absent_seconds:
            return f"不在還沒滿 {int(self.settings.absent_seconds // 60)} 分鐘", False
        from services.llm_service import model_swap_in_progress
        if model_swap_in_progress() or any(inventory.live(s) is not None for s in swap):
            return "正在換入審核模型", False
        slot = slot_block(name, listed.type, inventory, cfg)
        if slot is not None:
            return slot, True
        verdict = self._vram(name, inventory, cfg, roles)
        if verdict.block is not None:
            return verdict.block, not verdict.wait
        return None, False

    def _vram(self, name: str, inventory: BackendInventory, cfg: LLMRuntimeConfig, roles: dict, *,
              freed: Optional[dict[str, float]] = None, freed_somewhere: float = 0.0) -> VramVerdict:
        key = model_key(name)
        listed = (inventory.available or {}).get(key)
        footprint = (self._state().get("footprints") or {}).get(key)
        recalled = any(f in _RECALLED_ROLES for f in roles.get(key, ()))
        return vram_check(name, inventory, footprint=footprint, fingerprint=_fingerprint(cfg, name, inventory),
                          options=cfg.load_options_for(name), size_gb=listed.size_gb if listed else None,
                          recalled=recalled, margin=self.settings.vram_margin_gb, freed=freed,
                          freed_somewhere=freed_somewhere)

    def _warn(self, name: str, reason: str) -> None:
        """要群主的私訊：警報還在而且原因種類沒變就不再發；原因換了先解除再發（不然被一小時去重吃掉）。"""
        key = model_key(name)
        kind = reason.split("：", 1)[0][:20]
        if owner_alerts.is_active(ALERT_KIND, name) and self._warned.get(key) == kind:
            return
        if owner_alerts.is_active(ALERT_KIND, name):
            owner_alerts.resolve(ALERT_KIND, name)
        self._warned[key] = kind
        since = self._absent_since.get(key)
        minutes = f" {int((self._clock() - since) // 60)} 分鐘" if since is not None else ""
        owner_alerts.emit(ALERT_KIND, name, f"⚠️ 常駐模型 {name} 不在{minutes}，先不載：{reason}", severity="warning")

    async def _reload(self, name: str, cfg: LLMRuntimeConfig) -> LoadOutcome:
        """每分鐘的檢查載回一顆：拿閘門、閘門裡用新讀的數字再看一次、共用 `_load_one`、失敗就停用、收尾重讀設定檔才釘。"""
        try:
            async with self._llm.held_backend(OWNER_TICK, gate_seconds=self.settings.gate_seconds,
                                              settings=self.settings) as session:
                if in_maintenance(self._now()):
                    # 等閘門的期間過了 04:00：人格萃取已經開始用主模型
                    self._waiting[model_key(name)] = "等 04:00～07:30 的維護時段結束"
                    return LoadOutcome(False, "blocked", "等顯示卡時進了維護時段")
                before = await session.inventory(available=True)
                if before is None:
                    return LoadOutcome(False, "blocked", "查不到後端載著哪些模型")
                if before.live(name) is not None:
                    return LoadOutcome(True, after=before)
                listed = (before.available or {}).get(model_key(name))
                fresh = self._config() or cfg
                block = slot_block(name, listed.type if listed else "llm", before, fresh) or \
                    self._vram(name, before, fresh, fresh.model_roles()).block
                if block is not None:
                    self._waiting[model_key(name)] = block
                    return LoadOutcome(False, "blocked", block, after=before)
                outcome = await self._load_one(session, name, before, op="load")
                await self._finish(session, outcome, name)
        except GpuBusy as exc:
            self._waiting[model_key(name)] = f"顯示卡被別的工作佔著（{exc}）"
            return LoadOutcome(False, "busy", str(exc))
        if outcome.kind == "blocked":
            self._waiting[model_key(name)] = outcome.detail
            return outcome
        if outcome.ok:
            self._absent_since.pop(model_key(name), None)
            self._load_now.discard(model_key(name))
            notes = "；".join(outcome.notes)
            wiped = f"（{_now_text(self._wipe_at)} 有 {self._wipe_count} 顆同時不見）" if self._wipe_at else ""
            owner_alerts.inform(ALERT_KIND, name, f"🔁 常駐模型 {name} 不見了{wiped}，bot 已自己載回（{outcome.seconds:.0f} 秒、"
                                                 f"確認能算、已釘選）。" + (f"{notes}。" if notes else "")
                                + (f"{_left_line(outcome.after)}" if outcome.after else ""))
            self._last = (self._now(), "ok", f"已載回 {name}")
        else:
            vanished = _restore_line(outcome.vanished, outcome.after) if outcome.vanished or not outcome.restored else ""
            await self._stop(outcome.kind or "load", name, f"{_now_text(self._now())} 載 {name}：{outcome.detail}{vanished}",
                             vanished=outcome.vanished)
        return outcome

    # ---------- 共用的載入一顆（每分鐘的檢查、主控台勾選） ----------

    async def _load_one(self, session: "BackendSession", name: str, before: BackendInventory, *, op: str,
                        verify: bool = True) -> LoadOutcome:
        """記 attempt → 載 → 比對前後 → 確認；失敗照 `_restore` 收拾（卸掉這次載的、載回跟著不見的）。
        不寫設定檔、不釘：那是 `_finish` 的事。"""
        started = self._clock()
        notes: list[str] = []
        attempt = {"op": op, "model": name}
        main_speed = await self._main_before(session, name, before)
        try:
            await self._write(attempt={**attempt, "phase": "load", "at": self._now().isoformat()})
        except OSError as exc:
            return LoadOutcome(False, "blocked", f"寫不了常駐檔，先不載（{exc}）", after=before)
        sent = await session.load(name, options=session.options_for(name), until=session.forward_deadline)
        after = await session.inventory()
        if after is None:
            return await self._fail(session, before, name, "load", "載完查不到後端載著哪些模型", started)
        vanished = tuple(sorted(n for n, e in before.loaded.items()
                                if e.alive and n != model_key(name)
                                and (after.live(n) is None or after.live(n).pid != e.pid)))
        if vanished:
            return await self._fail(session, before, name, "wiped",
                                    f"Lemonade 回{'報成功' if sent.ok else '錯'}，但 {'、'.join(vanished)} 跟著不見"
                                    "（它載入失敗時會先清空全部再重試）", started, vanished=vanished)
        if not sent.ok:
            kind = "timeout" if sent.outcome == "timeout" else "load"
            return await self._fail(session, before, name, kind, f"載不進來（{sent.detail}）", started)
        if sent.outcome == "appeared_late":
            notes.append(sent.detail)
        if verify:
            try:
                await self._verify(session, name, after)
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                return await self._fail(session, before, name, "verify", f"載了但算不出來（{_reason(exc)}）", started)
        footprint = None if set(after.loaded) - set(before.loaded) - {model_key(name)} else _gpu_delta(before, after)
        left = _used_left(before, after)
        if left is not None and left < self.settings.vram_tight_gb:
            notes.append(f"⚠️ 顯示卡快滿了（它用的那張卡剩 {left:.1f} GiB），可能溢到共用記憶體、變慢")
        if main_speed is not None:
            checked = await self._main_after(session, name, main_speed, before, after, until=session.forward_deadline,
                                             attempt=attempt)
            notes += checked.notes
            if checked.failure is not None:
                return await self._fail(session, before, name, "main", checked.failure, started, keep_loaded=True)
            if checked.reloaded:
                final = await session.inventory()
                gone = sorted(n for n, e in before.loaded.items() if e.alive and (final is None or final.live(n) is None))
                if final is None or final.live(name) is None or gone:
                    return await self._fail(session, before, name, "wiped",
                                            f"重載主模型 {main_speed.main} 之後 {'、'.join(gone) or name} 不見了", started,
                                            vanished=tuple(gone))
                after = final
        return LoadOutcome(True, after=after, footprint=footprint, seconds=self._clock() - started, notes=notes)

    async def _verify(self, session: "BackendSession", name: str, inventory: BackendInventory, *,
                      until: Optional[float] = None) -> None:
        """確認能算：照讀字模型載法載的（`ocr_load_options` 有它）讀一張小白圖，其他照類型送最小請求。"""
        cfg = session.config()
        picture = self._ocr_probe is not None and cfg is not None and cfg.loads_as_ocr(name)
        messages = await self._ocr_probe() if picture else None
        kind = (inventory.live(name).type if inventory.live(name) else "") or "llm"
        limit = session.forward_deadline if until is None else until
        await session.verify(name, kind=kind, messages=messages,
                             timeout=min(self.settings.verify_timeout_seconds, session.remaining(limit)))

    async def _fail(self, session: "BackendSession", before: BackendInventory, name: str, kind: str, detail: str,
                    started: float, *, vanished: tuple[str, ...] = (), keep_loaded: bool = False) -> LoadOutcome:
        """收拾、回失敗；`keep_loaded`＝這次載的那顆照留（它本身沒問題，是重載主模型沒成）。"""
        restored, after = await self._restore(session, before, [] if keep_loaded else [name])
        return LoadOutcome(False, kind, detail, vanished=vanished, restored=restored, after=after,
                           seconds=self._clock() - started)

    async def _restore(self, session: "BackendSession", before: BackendInventory,
                       loaded_by_us: list[str]) -> tuple[bool, Optional[BackendInventory]]:
        """收拾（用收拾留的時間）：卸掉這次載的；before 裡有、現在不見的照大小由小到大各載回一次、主模型最後（不重試，一顆失敗
        就停止順序載入）。附屬模型失敗時，重新盤點後可在原時限內補救主模型一次。最後照盤點判斷是否完整復原。"""
        for name in loaded_by_us:
            now = await session.inventory()
            if now is not None and now.live(name) is not None:
                try:
                    await session.unload(name)
                except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                    logger.error("模型常駐：收拾時卸不掉 %s：%s", name, _reason(exc))
        now = await session.inventory()
        if now is None:
            return False, None
        missing = [n for n, e in before.loaded.items() if e.alive and now.live(n) is None]
        cfg = session.config()
        main = model_key(cfg.model) if cfg is not None else ""
        listed = before.available or {}

        def order(n: str) -> tuple[bool, float]:
            # 主模型最後：讀不到清單（檔案大小都是 0）時也不會照 dict 的順序先載它
            return n == main, (listed[n].size_gb or 0.0) if n in listed else 0.0
        failed = None
        for name in sorted(missing, key=order):
            sent = await session.load(name, options=session.options_for(name), until=session.deadline)
            if not sent.ok:
                failed = name
                logger.error("模型常駐：收拾時 %s 載不回來：%s", name, sent.detail)
                break
        final = await session.inventory()
        previous_main = before.live(main) if main else None
        if (failed is not None and failed != main and previous_main is not None and cfg is not None
                and final is not None and final.live(main) is None and session.remaining() > 0):
            # 失敗可能清掉原本在線的模型，容量只看最新盤點；舊清單只用來估模型大小。
            fresh = session.config()
            if fresh is not None and model_key(fresh.model) == main and fresh.backend == cfg.backend:
                capacity = replace(final, available=final.available or before.available)
                block = slot_block(main, previous_main.type, capacity, fresh) or \
                    self._vram(main, capacity, fresh, fresh.model_roles()).block
                if block:
                    logger.warning("模型常駐：收拾時不補載主模型 %s：%s", main, block)
                elif session.remaining() > 0:
                    sent = await session.load(main, options=fresh.load_options_for(main), until=session.deadline)
                    if not sent.ok:
                        logger.error("模型常駐：收拾時主模型 %s 載不回來：%s", main, sent.detail)
                    final = await session.inventory()
        restored = final is not None and all(final.live(n) is not None for n, e in before.loaded.items() if e.alive)
        return restored, final

    # ---------- 載別顆時看主模型的速度 ----------

    def _cooling(self, name: str) -> bool:
        """這顆一小時內為它重載過主模型：這次只載它、不量。"""
        last = self._main_reloaded.get(model_key(name))
        return last is not None and self._clock() - last < self.settings.main_reload_cooldown_seconds

    async def _main_before(self, session: "BackendSession", name: str,
                           inventory: BackendInventory) -> Optional[_MainSpeed]:
        """載 `name` 之前：主模型載著、要載的不是它、估計載完它用到的卡剩不到「快滿了」、這顆一小時內沒為它重載過主模型，才在
        同一段閘門裡量一次主模型；其他情況（剩很多、算不出來、量不到）回 None，之後不量也不重載。"""
        cfg = session.config()
        main = cfg.model.strip() if cfg is not None else ""
        entry = inventory.live(main) if main else None
        if cfg is None or entry is None or model_key(main) == model_key(name) or self._cooling(name):
            return None
        if not self._vram(name, inventory, cfg, cfg.model_roles()).tight(self.settings.vram_tight_gb):
            return None
        speed = await self._speed(session, main)
        if speed is None:
            logger.info("模型常駐：載 %s 之前量不到主模型 %s 的速度，這次不比", name, main)
            return None
        return _MainSpeed(main, speed, entry.pinned)

    async def _main_after(self, session: "BackendSession", name: str, check: _MainSpeed, before: BackendInventory,
                          after: BackendInventory, *, until: float, attempt: dict[str, Any]) -> _MainCheck:
        """載完 `name` 之後（見模組說明）：它用到的卡其實還有餘裕就不量；不然量主模型，比載之前掉超過 `main_slowdown_ratio` 就再量
        一次，兩次都掉才卸主模型、照設定檔載回、照原本的釘選補釘、再量一次；重載後還是慢不再試、私訊一次。"""
        left = _used_left(before, after)
        if left is not None and left >= self.settings.vram_tight_gb:
            return _MainCheck([])
        floor = check.before * (1 - self.settings.main_slowdown_ratio)
        first = await self._speed(session, check.main, until=until)
        if first is None or first >= floor:
            return _MainCheck([f"主模型速度沒掉（{check.before:.0f}→{first:.0f} tok/s），沒重載"] if first else [])
        again = await self._speed(session, check.main, until=until)
        if again is None or again >= floor:
            return _MainCheck([f"主模型速度沒掉（{check.before:.0f}→{max(first, again or 0.0):.0f} tok/s，"
                               "第一次量的比較慢），沒重載"])
        slowed = max(first, again)
        self._main_reloaded[model_key(name)] = self._clock()
        logger.warning("模型常駐：載 %s 之後主模型 %s 從 %.1f 掉到 %.1f tok/s，重載主模型", name, check.main, check.before, slowed)
        head = f"載 {name} 之後主模型從 {check.before:.0f} 掉到 {slowed:.0f} tok/s"
        await self._write(attempt={**attempt, "phase": "reload_main", "at": self._now().isoformat()})
        try:
            await session.unload(check.main)
        except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
            return _MainCheck([], f"{head}，卸不掉主模型 {check.main}（{_reason(exc)}）")
        back = await session.load(check.main, options=session.options_for(check.main), until=until)
        if not back.ok:
            return _MainCheck([], f"{head}，重載主模型 {check.main} 沒載回來（{back.detail}）", reloaded=True)
        notes: list[str] = []
        if check.pinned:
            try:
                await session.pin(check.main, True)
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                notes.append(f"主模型重載後沒釘上（{_reason(exc)}）")
        final = await self._speed(session, check.main, until=until)
        if final is None:
            try:
                await session.reply(check.main, messages=[{"role": "user", "content": "ping"}], think=False,
                                    reasoning_effort=None, max_tokens=8,
                                    timeout=min(self.settings.verify_timeout_seconds, session.remaining(until)))
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                return _MainCheck(notes, f"{head}，重載主模型 {check.main} 之後答不出來（{_reason(exc)}）", reloaded=True)
        line = f"{head}，重載了主模型" + (f"（之後 {final:.0f} tok/s）" if final else "")
        if final is not None and final < floor:
            line += "，還是慢，不再試"
            owner_alerts.emit(ALERT_KIND, f"slow_{name}",
                              f"⚠️ 載 {name} 之後主模型 {check.main} 變慢：{check.before:.0f}→{slowed:.0f} tok/s；重載主模型之後"
                              f"還是 {final:.0f} tok/s，不再試（一小時內載 {name} 不再重載主模型，自動載入照常）。"
                              "可能要調整載入參數或少常駐一顆。", severity="warning")
        logger.info("模型常駐：%s", line)
        return _MainCheck([line] + notes, reloaded=True)

    # ---------- 收尾：一律重讀設定檔決定 ----------

    async def _finish(self, session: "BackendSession", outcome: LoadOutcome, name: str) -> None:
        """重讀設定檔（直接讀檔）：載著、在常駐清單上的才釘、記進 `pinned_by_bot`；記佔用；清 `attempt`。"""
        cfg = self._config(fresh=True)
        state = self._state()
        pinned = [str(n) for n in state.get("pinned_by_bot") or []]
        footprints = dict(state.get("footprints") or {})
        resident = {model_key(n) for n in cfg.resident_models()} if cfg is not None else set()
        if outcome.ok and outcome.after is not None and model_key(name) in resident and outcome.after.live(name) is not None:
            try:
                await session.pin(name, True)
                if model_key(name) not in {model_key(p) for p in pinned}:
                    pinned.append(name)
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                outcome.notes.append(f"釘選失敗（{_reason(exc)}），下一分鐘再補")
        if outcome.ok and outcome.footprint and outcome.after is not None and outcome.after.gpus:
            footprints[model_key(name)] = {
                "gpus": outcome.footprint, "gpu_set": sorted(g.id for g in outcome.after.gpus),
                "options": _fingerprint(cfg if cfg is not None else session.config(), name, outcome.after),
                "version": outcome.after.version, "at": self._now().isoformat(), "how": "bot"}
        fields: dict[str, Any] = {"pinned_by_bot": pinned, "footprints": footprints}
        if outcome.ok or outcome.restored:
            fields["attempt"] = None
        await self._write(**fields)

    # ---------- 每輪的其他事 ----------

    async def _repin(self, cfg: LLMRuntimeConfig, resident: list[str], inventory: BackendInventory) -> None:
        """勾著、載著、沒釘的補釘（只設旗標、不拿閘門）；同一個行程釘失敗過不再試；停用中不補停用的那顆。"""
        stopped_model = model_key((self.stopped() or {}).get("model"))
        state = self._state()
        pinned = [str(n) for n in state.get("pinned_by_bot") or []]
        changed = False
        for name in resident:
            entry = inventory.live(name)
            key = model_key(name)
            if entry is None or entry.pinned or key == stopped_model:
                continue
            if key in self._pin_failed and self._pin_failed[key] == entry.pid:
                continue
            try:
                await self._llm.pin_model(name, pinned=True)
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                self._pin_failed[key] = entry.pid
                logger.warning("模型常駐：釘不住 %s（行程 %s）：%s", name, entry.pid, _reason(exc))
                continue
            if key not in {model_key(p) for p in pinned}:
                pinned.append(name)
                changed = True
        if changed:
            await self._write(pinned_by_bot=pinned)

    async def _release_unwanted(self, cfg: LLMRuntimeConfig, inventory: BackendInventory, state: dict) -> None:
        """bot 釘過、設定檔已經不要的（不在常駐清單、也不是任何角色）解除釘選；群主自己在後端釘的不在名單上、不碰。"""
        pinned = [str(n) for n in state.get("pinned_by_bot") or []]
        if not pinned:
            return
        wanted = {model_key(n) for n in cfg.resident_models()} | set(cfg.model_roles())
        keep, released = [], []
        for name in pinned:
            entry = inventory.live(name)
            if model_key(name) in wanted:
                keep.append(name)
                continue
            if entry is not None and entry.pinned:
                try:
                    await self._llm.pin_model(name, pinned=False)
                except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                    logger.warning("模型常駐：解不了 %s 的釘選：%s", name, _reason(exc))
                    keep.append(name)
                    continue
            released.append(name)
        if released:
            await self._write(pinned_by_bot=keep)
            owner_alerts.inform(ALERT_KIND, "released",
                                f"📌 設定檔已經不要 {'、'.join(released)}（不在常駐清單、也不是任何角色），bot 先前釘住的已解除釘選。")

    async def _notice_hand_edits(self, cfg: LLMRuntimeConfig, state: dict) -> None:
        """角色欄位或常駐清單跟 bot 最後一次寫的不同、而且檔案在那之後改過：私訊一行（只講一次），把 `written` 更新成現在的。"""
        written = state.get("written")
        if not isinstance(written, dict):
            return
        current = self.written_now(cfg)
        if current["roles"] == written.get("roles") and current["resident_models"] == written.get("resident_models"):
            return
        try:
            mtime = Path(self._llm.settings.llm_runtime_model_path).stat().st_mtime
            at = datetime.fromisoformat(str(written.get("at"))).timestamp()
        except (OSError, ValueError, TypeError):
            return
        if mtime <= at:
            return
        changes = []
        old_roles = written.get("roles") or {}
        for field_name, value in current["roles"].items():
            if old_roles.get(field_name) != value:
                changes.append(f"{MODEL_ROLE_LABELS.get(field_name, field_name)}從 {old_roles.get(field_name) or '（空）'} 變成 "
                               f"{value or '（空）'}")
        if current["resident_models"] != written.get("resident_models"):
            changes.append(f"常駐清單變成 {'、'.join(current['resident_models']) or '（空）'}")
        owner_alerts.inform(ALERT_KIND, "hand_edit", f"📝 設定檔的{'；'.join(changes)}（不是從主控台改的）。")
        await self._write(written={**current, "at": self._now().isoformat()})

    @staticmethod
    def written_now(cfg: LLMRuntimeConfig) -> dict[str, Any]:
        from sys_settings.llm_settings import MODEL_ROLE_FIELDS
        return {"roles": {f: getattr(cfg, f) for f in MODEL_ROLE_FIELDS}, "resident_models": list(cfg.resident_models())}

    def _check_slots_pinned(self, cfg: LLMRuntimeConfig, inventory: BackendInventory) -> None:
        """某一類釘住的筆數＝格數，而這一類有設定檔要用的不在：Lemonade 會拒絕載入它（錯誤警報，key `slots_<類型>`）。"""
        if inventory.max_models is None:
            return
        for kind, limit in inventory.max_models.items():
            if limit is None or limit <= 0:
                continue
            pinned = [e for e in inventory.loaded.values() if e.alive and e.standard and e.type == kind and e.pinned]
            missing = [(n, f) for n, f in cfg.model_roles().items()
                       if any(x in _SLOT_ROLES for x in f) and inventory.live(n) is None and _type_of(n, inventory) == kind]
            key = f"slots_{kind}"
            if len(pinned) >= limit and missing:
                name, fields = missing[0]
                owner_alerts.emit(ALERT_KIND, key, f"🛑 Lemonade 會拒絕載入 {name}（{_labels(fields)}），因為 {kind} 的格子全被釘住："
                                                   f"{'、'.join(e.name for e in pinned)}；到主控台「模型」取消勾選其中一顆。")
                self._slot_alerts.add(key)
            elif key in self._slot_alerts:
                self._slot_alerts.discard(key)
                owner_alerts.inform(ALERT_KIND, key, f"{kind} 的格子不再全被釘住，設定檔要用的載得進來了。")

    async def _measure_seen(self, inventory: BackendInventory, state: dict) -> None:
        """被動量佔用（見模組說明）；閘門有人拿著（這個行程或別的行程）時不量。"""
        if gpu_gate.stream_busy() or gpu_gate.cross_process_status().get("other_process"):
            return
        seen = measure_seen(self._previous, inventory)
        if seen is None:
            return
        name, delta = seen
        cfg = self._config()
        if cfg is None:
            return
        fingerprint = _fingerprint(cfg, name, inventory)
        footprints = dict(state.get("footprints") or {})
        old = footprints.get(name)
        if footprint_valid(old, inventory, fingerprint):
            if old.get("how") == "bot" or sum(delta.values()) - sum(old["gpus"].values()) <= self.settings.footprint_min_change_gb:
                return
        footprints[name] = {"gpus": delta, "gpu_set": sorted(g.id for g in inventory.gpus), "options": fingerprint,
                            "version": inventory.version, "at": self._now().isoformat(), "how": "seen"}
        await self._write(footprints=footprints)

    # ---------- 主控台的操作（背景跑、結果私訊一行；呼叫端先拿操作鎖） ----------

    async def screen(self) -> ModelsScreen:
        """主控台「模型」畫面要的資料：讀一次後端（含可以載入的清單）＋設定檔＋runtime 檔。"""
        cfg = self._config()
        state = self._state()
        inventory = await self._llm.backend_inventory(available=True)
        stopped = self.stopped()
        busy = None
        if self.busy_with is not None and self.busy_with[0] != "每分鐘的常駐檢查":
            busy = f"正在{self.busy_with[0]}（{_now_text(self.busy_with[1])} 開始；做完會私訊你）"
        return ModelsScreen(cfg, inventory, tuple(cfg.resident_models()) if cfg else (), dict(state.get("footprints") or {}),
                            str(stopped.get("reason")) if stopped else None, busy,
                            "" if inventory is not None else "讀不到 Lemonade（health 查不到）")

    async def run_op(self, label: str, op: Callable[[], Awaitable[str]]) -> str:
        """跑一個主控台的操作（呼叫端已拿到操作鎖，這裡做完放掉）。預期內的失敗由操作自己收拾、回結果一句；程式錯誤停用、發警報，
        例外照樣往外（交給背景任務記 ERROR）；被取消（bot 停機）不再碰後端、不清 attempt。"""
        finished = cancelled = False
        try:
            line = await op()
            finished = True
            return line
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            self.done()
            # 操作改了載著哪些：下一輪別拿操作前的現況比（一次取消兩顆會被當成後端剛被清空、十分鐘不載）
            self._previous = None
            if not finished and not cancelled:
                error = sys.exc_info()[1]
                await self._stop("error", label, f"{label}時程式出錯（{type(error).__name__ if error else '?'}）")

    def _resident_path(self, cfg: LLMRuntimeConfig) -> tuple[str, ...]:
        return ("backends", cfg.backend, "resident_models")

    def _resident_change(self, cfg: LLMRuntimeConfig, names: list[str]) -> JsonSet:
        return JsonSet(self._resident_path(cfg), names, after="swap_in_models")

    async def _record_written(self) -> None:
        cfg = self._config(fresh=True)
        if cfg is not None:
            await self._write(written={**self.written_now(cfg), "at": self._now().isoformat()})

    async def apply_page(self, page_models: list[str], picked: list[str]) -> str:
        """主控台選單送出：這一頁有哪幾顆只認選單自己的選項（畫面開到送出之間清單位移，沒看到的不會被當成取消）。
        先取消（騰出格子）、再勾（照檔案大小由小到大）；每一顆各拿一次閘門；一顆收拾不了而停用了就不做後面的。"""
        cfg = self._config()
        if cfg is None:
            return "⚠️ 設定檔現在讀不懂或讀不到，沒有改；先修好再勾"
        resident = {model_key(n) for n in cfg.resident_models()}
        page = {model_key(n): n for n in page_models}
        chosen = {model_key(n) for n in picked}
        uncheck = [page[k] for k in page if k in resident and k not in chosen]
        check = [page[k] for k in page if k not in resident and k in chosen]
        if not uncheck and not check:
            return "沒有變"
        lines = []
        for name in uncheck:
            lines.append(await self.uncheck(name))
            if self._console_stopped:
                return "；".join(lines + ["收拾不了，後面的沒做"])
        inventory = await self._llm.backend_inventory(available=True)
        sizes = {k: (v.size_gb or 0.0) for k, v in ((inventory.available or {}) if inventory else {}).items()}
        for name in sorted(check, key=lambda n: sizes.get(model_key(n), 0.0)):
            lines.append(await self.check(name))
            if self._console_stopped:
                return "；".join(lines + ["收拾不了，後面的沒做"])
        return "；".join(lines)

    _console_stopped = False

    async def check(self, name: str) -> str:
        """勾一顆：閘門裡載入、確認、寫進設定檔、重讀後才釘。放不下時角色模型照樣寫進設定檔（請求叫回來時會釘）、其他不寫。"""
        self._console_stopped = False
        cfg = self._config()
        if cfg is None:
            return f"⚠️ 沒勾 {name}：設定檔讀不到"
        if in_maintenance(self._now()):
            return f"⚠️ 沒勾 {name}：04:00～07:30 維護時段不載（人格萃取在用主模型），07:30 以後再勾"
        profile = cfg.backends.get(cfg.backend)
        if profile is not None and model_key(name) in {model_key(n) for n in profile.swap_in_models}:
            return f"⚠️ 沒勾 {name}：它是用時才換進來的模型，不能常駐"
        stopped_note_text = f"（自動載入停用中：{self._stopped.get('reason')}；這次照做，停用要按「解除停用」才解除）" \
            if self.stopped() is not None else ""
        try:
            async with self._llm.held_backend("models:check", gate_seconds=self.settings.gate_seconds,
                                              settings=self.settings) as session:
                line = await self._check_in_gate(session, name)
        except GpuBusy:
            return f"⚠️ 沒勾 {name}：顯示卡忙（別的工作拿著），等一下再按"
        except LlmAPIError as exc:
            return f"⚠️ 沒勾 {name}：{_reason(exc)}"
        return line + stopped_note_text

    async def _check_in_gate(self, session: "BackendSession", name: str) -> str:
        if in_maintenance(self._now()):
            # 等閘門的期間過了 04:00：人格萃取已經開始用主模型
            return f"⚠️ 沒勾 {name}：等顯示卡時進了 04:00～07:30 維護時段（人格萃取在用主模型），07:30 以後再勾"
        cfg = self._config(fresh=True)
        if cfg is None:
            return f"⚠️ 沒勾 {name}：設定檔現在讀不懂"
        resident = [n for n in cfg.resident_models()]
        before = await session.inventory(available=True)
        if before is None:
            return f"⚠️ 沒勾 {name}：查不到後端載著哪些模型"
        listed = (before.available or {}).get(model_key(name))
        roles = cfg.model_roles()
        is_role = model_key(name) in roles
        notes: list[str] = []
        outcome = LoadOutcome(True, after=before)
        entry = before.live(name)
        reloading = False
        if model_key(name) not in {model_key(n) for n in resident}:
            if entry is not None and not session.options_match(entry, name):
                # 群主按的勾選：照設定檔的參數重載（選單上那顆的說明先講了）；每分鐘的檢查不會為了參數不同重載
                notes.append("載著的參數跟設定檔不同，照設定檔重載")
                await session.unload(name)
                before = await session.inventory(available=True) or before
                entry = None
                reloading = True
            if entry is None:
                block = slot_block(name, listed.type if listed else "llm", before, cfg) if listed else \
                    "Lemonade 清單上沒有它"
                verdict = None
                if block is None:
                    verdict = self._vram(name, before, cfg, roles)
                    block = verdict.block
                if block is not None:
                    if not is_role:
                        return f"⚠️ 沒勾 {name}：{block}"
                    written = await self._write_resident(session, cfg, resident + [name], name)
                    if written is True:
                        await self._record_written()
                        recalled = any(f in _RECALLED_ROLES for f in roles.get(model_key(name), ()))
                        later = "請求叫回來時會釘住" if recalled else "每分鐘的檢查放得下時會載回、釘住"
                        return f"📝 {name} 先記下了（{block}）；{later}"
                    return f"⚠️ 沒勾 {name}：{block}；設定檔也沒寫成（{written}）"
                outcome = await self._load_one(session, name, before, op="load")
                if not outcome.ok:
                    line = await self._console_failure(session, outcome, name, f"沒勾 {name}")
                    return line + ("（它原本載著；照設定檔的參數重載沒成功，沒有照原本的參數載回）" if reloading else "")
        written = await self._write_resident(session, cfg, resident + [name], name) \
            if model_key(name) not in {model_key(n) for n in resident} else True
        await self._finish(session, outcome, name)
        fresh = self._config(fresh=True)
        if fresh is None or model_key(name) not in {model_key(n) for n in fresh.resident_models()}:
            if not is_role and outcome.after is not None and outcome.after.live(name) is not None:
                await session.unload(name)
            return f"⚠️ 沒勾 {name}：設定檔沒寫成（{written if isinstance(written, str) else '被別人改了'}）"
        await self._record_written()
        if outcome.after is None or outcome.after.live(name) is None:
            return f"📝 {name} 已在常駐清單上，還沒載著：每分鐘的檢查會載回"
        notes = notes + outcome.notes
        left = _left_line(outcome.after)
        return f"✅ {name} 已常駐、釘選" + (f"（{'；'.join(notes)}）" if notes else "") + (f"；{left}" if left else "")

    async def _write_resident(self, session: "BackendSession", cfg: LLMRuntimeConfig, names: list[str], name: str):
        """寫常駐清單；回 True＝寫了（或不用寫），回字串＝沒寫的原因。"""
        def expect(current: LLMRuntimeConfig) -> Optional[str]:
            swap = current.backends.get(current.backend)
            if swap is not None and model_key(name) in {model_key(n) for n in swap.swap_in_models}:
                return f"{name} 現在是換入用的模型"
            return None
        current = session.config() or cfg
        names = [n for n in current.resident_models()]
        if model_key(name) not in {model_key(n) for n in names}:
            names.append(name)
        try:
            await session.write_config([self._resident_change(current, names)], expect=expect)
        except (RuntimeConfigNotWritten, NotWrittenError) as exc:
            return str(exc)
        return True

    async def _console_failure(self, session: "BackendSession", outcome: LoadOutcome, name: str, head: str) -> str:
        """主控台操作載入失敗：`_load_one` 已經收拾；收拾好了不停用（群主在看結果），收拾不了才停用、私訊。"""
        await self._finish(session, outcome, name)
        vanished = _restore_line(outcome.vanished, outcome.after) if outcome.vanished or not outcome.restored else ""
        if not outcome.restored:
            self._console_stopped = True
            await self._stop("console", name, f"{_now_text(self._now())} {head}：{outcome.detail}{vanished}")
            return f"❌ {head}：{outcome.detail}{vanished}，自動載入已停用"
        return f"❌ {head}：{outcome.detail}{vanished}"

    async def uncheck(self, name: str) -> str:
        """取消一顆：角色模型（讀字模型除外）擋下；閘門裡先寫設定檔（讀字模型同一次清空 `ocr_model`）、再解釘、卸載。"""
        self._console_stopped = False
        cfg = self._config()
        if cfg is None:
            return f"⚠️ 沒取消 {name}：設定檔讀不到"
        roles = cfg.model_roles().get(model_key(name), ())
        if roles and roles != ("ocr_model",):
            return f"⚠️ 沒取消 {name}：它是{_labels(roles)}，要先在「換角色」換掉才能取消"
        try:
            async with self._llm.held_backend("models:uncheck", gate_seconds=self.settings.gate_seconds,
                                              settings=self.settings) as session:
                return await self._uncheck_in_gate(session, name)
        except GpuBusy:
            return f"⚠️ 沒取消 {name}：顯示卡忙（別的工作拿著），等一下再按"
        except LlmAPIError as exc:
            return f"⚠️ 沒取消 {name}：{_reason(exc)}"

    async def _uncheck_in_gate(self, session: "BackendSession", name: str) -> str:
        cfg = self._config(fresh=True)
        if cfg is None:
            return f"⚠️ 沒取消 {name}：設定檔現在讀不懂"
        await self._write(attempt={"op": "unload", "model": name, "phase": "write", "at": self._now().isoformat()})
        ocr = model_key(cfg.ocr_model) == model_key(name) and bool(cfg.ocr_model)
        names = [n for n in cfg.resident_models() if model_key(n) != model_key(name)]
        changes = [self._resident_change(cfg, names)]
        if ocr:
            changes.append(JsonSet(("ocr_model",), None))

        def expect(current: LLMRuntimeConfig) -> Optional[str]:
            if model_key(name) not in {model_key(n) for n in current.resident_models()} and not \
                    (ocr and model_key(current.ocr_model) == model_key(name)):
                return f"{name} 已經不在常駐清單上了"
            return None
        try:
            await session.write_config(changes, expect=expect)
        except (RuntimeConfigNotWritten, NotWrittenError) as exc:
            await self._write(attempt=None)
            return f"⚠️ 沒取消 {name}：{exc}（什麼都沒動）"
        fresh = self._config(fresh=True)
        state = self._state()
        pinned = [str(n) for n in state.get("pinned_by_bot") or []]
        if fresh is not None and model_key(name) in {model_key(n) for n in fresh.resident_models()}:
            await self._write(attempt=None)
            return f"⚠️ 沒取消 {name}：設定檔剛被別人改回去了"
        parts = [f"✅ {name} 已從常駐拿掉"]
        if ocr:
            parts.append("讀字模型已清空（讀圖改由主模型代讀；要讀字模型回來在「換角色」選回它）")
        unpinned = True
        try:
            await session.pin(name, False)
        except LlmAPIError as exc:
            if exc.status != 400:
                unpinned = False
                parts.append(f"還釘著（{_reason(exc)}），下一分鐘會再解")
        except (LlmTimeoutError, LlmConnectionError) as exc:
            unpinned = False
            parts.append(f"還釘著（{_reason(exc)}），下一分鐘會再解")
        try:
            await session.unload(name)
            parts.append("已卸載")
        except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
            parts.append(f"卸不掉：{_reason(exc)}")
        if unpinned:
            pinned = [p for p in pinned if model_key(p) != model_key(name)]
        await self._write(pinned_by_bot=pinned, attempt=None)
        await self._record_written()
        return "、".join(parts)

    # ---------- 換角色 ----------

    async def role_plan(self, role: str, new: Optional[str]) -> RolePlan:
        """確認畫面：會改什麼、要注意什麼、擋在哪（閘門外、唯讀；按「確定」時閘門裡會再查一次）。"""
        cfg = self._config(fresh=True)
        inventory = await self._llm.backend_inventory(available=True)
        return self._plan(role, new, cfg, inventory)

    def _plan(self, role: str, new: Optional[str], cfg: Optional[LLMRuntimeConfig],
              inventory: Optional[BackendInventory]) -> RolePlan:
        field_name = SWITCH_ROLES[role]
        plan = RolePlan(role, getattr(cfg, field_name) if cfg is not None else None, new)
        if cfg is None:
            plan.blocks.append("設定檔現在讀不懂或讀不到，先修好再換")
            return plan
        if inventory is None:
            plan.blocks.append("讀不到 Lemonade（health 查不到）")
            return plan
        if not inventory.residency_supported:
            plan.blocks.append("這個後端不能由 bot 載入、卸載模型")
        if switch_blocked_by_maintenance(self._now(), self.settings):
            plan.blocks.append("04:00～07:30 維護時段（以及換到一半會撞進 04:00 的那段）不換：人格萃取 04:00 開始用主模型，07:30 以後再換")
        old = plan.old
        if model_key(old) == model_key(new):
            plan.blocks.append("沒有變")
            return plan
        listed = (inventory.available or {}).get(model_key(new)) if new else None
        if new and listed is None:
            plan.blocks.append(f"Lemonade 清單上沒有 {new}")
        roles = cfg.model_roles()
        new_roles = [f for f in roles.get(model_key(new), ()) if f != field_name] if new else []
        profile = cfg.backends.get(cfg.backend)
        resident = {model_key(n) for n in cfg.resident_models()}
        has_ocr_options = bool(new) and cfg.loads_as_ocr(new)
        if role == "main":
            if model_key(new) == model_key(cfg.ocr_model):
                plan.blocks.append(f"{new} 現在是讀字模型：先在讀字那一欄換掉")
            if has_ocr_options:
                plan.blocks.append(f"{new} 在 ocr_load_options 有參數（那是讀字模型的載法），不能當主模型")
            if listed is not None and listed.type != "llm":
                plan.blocks.append(f"{new} 的類型是 {listed.type}，不是對話模型")
        elif role == "ocr" and new:
            if new_roles:
                plan.blocks.append(f"{new} 現在是{_labels(tuple(new_roles))}，不能同時當讀字模型")
            if listed is not None and (listed.type != "llm" or "vision" not in listed.labels):
                plan.blocks.append(f"{new} Lemonade 沒標看圖（vision），讀不了圖")
            if not has_ocr_options:
                plan.blocks.append(f"先在設定檔 ocr_load_options 補 {new} 的參數（要 merge_args: false 與放哪張卡），再來換："
                                   "沒有的話 Lemonade 會照模型檔自己加參數，載入失敗會清空全部模型")
        elif role == "rerank" and listed is not None and listed.type != "reranking":
            plan.blocks.append(f"{new} 的類型是 {listed.type}，不是重排模型")
        elif role == "moderation" and new:
            if new_roles:
                plan.blocks.append(f"{new} 現在是{_labels(tuple(new_roles))}，不能同時當審核模型")
            if model_key(new) in resident:
                plan.blocks.append(f"{new} 勾了常駐：審核模型是用時才換進來的，先到「模型」取消勾選")
        plan.changes = config_changes_for(role, new, cfg)
        invalid = preview_llm_runtime_config(plan.changes, path=self._llm.settings.llm_runtime_model_path)
        if invalid:
            plan.blocks.append(f"改完的設定檔驗證不過：{invalid}")
        for change in plan.changes:
            before = cfg
            for part in change.path:
                before = getattr(before, part, None) if not isinstance(before, dict) else before.get(part)
            shown = "、".join(change.value) if isinstance(change.value, list) else (change.value or "（空）")
            was = "、".join(before) if isinstance(before, list) else (before or "（空）")
            plan.lines.append(f"{'.'.join(change.path)}：{was} → {shown or '（空）'}")
        if role == "main":
            for extra in ("ambient_model", "personality_model"):
                value = getattr(cfg, extra)
                if value and value.strip() and model_key(value) != model_key(old):
                    plan.warns.append(f"{MODEL_ROLE_LABELS[extra]}用的是 {value}，不跟著換")
            if new and new.strip() not in cfg.reasoning_efforts and model_key(new) not in \
                    {model_key(n) for n in cfg.reasoning_efforts}:
                plan.warns.append(f"⚠️ {new} 沒登記思考強度：bot 不會送強度（插話開關設的強度也不送），要用請在設定檔 "
                                  "reasoning_efforts 補一筆（照模板收哪幾級）")
            old_notes, new_notes = model_note_files(old), model_note_files(new)
            if old_notes != new_notes:
                plan.warns.append(f"⚠️ 模型補丁：原本接 {'、'.join(old_notes) or '（沒有）'}，新的接 {'、'.join(new_notes) or '（沒有）'}")
            if listed is not None and "vision" not in listed.labels:
                plan.warns.append(f"⚠️ {new} Lemonade 沒標 vision：插話、/askai、乾爹串的圖會讀不了")
        if new and role != "moderation" and not has_ocr_options and \
                (profile is None or model_key(new) not in {model_key(n) for n in profile.model_load_options}):
            saved = listed.saved_options if listed is not None else {}
            plan.warns.append(f"⚠️ 設定檔沒有 {new} 的載入參數，照 Lemonade 存著的（{saved or '沒有'}）")
        entry = inventory.live(new) if new else None
        if entry is not None and role != "moderation":
            from services.llm_service import options_match
            if not options_match(entry.options, cfg.load_options_for(new)):
                plan.warns.append(f"⚠️ {new} 載著的參數跟設定檔不同：會先卸掉、照設定檔重載")
        if new and role != "moderation" and listed is not None:
            self._plan_vram(plan, role, new, cfg, inventory)
        if self.stopped() is not None:
            plan.warns.append(f"⚠️ 自動載入停用中（{self._stopped.get('reason')}）；這次照做，停用要按「解除停用」才解除")
        plan.steps = self._steps(role, old, new)
        return plan

    def _plan_vram(self, plan: RolePlan, role: str, new: str, cfg: LLMRuntimeConfig, inventory: BackendInventory) -> None:
        """顯示卡：換主模型照試（有速度比較兜底），只提醒；讀字、重排照量到的佔用或檔案大小，放不下就擋。快滿了只標出來。
        舊的那顆載著就把它佔的算回來：量過的照每張卡，沒量過的照檔案大小（不知道在哪張卡）。"""
        freed, somewhere = None, 0.0
        old = plan.old
        if old and inventory.live(old) is not None:
            record = (self._state().get("footprints") or {}).get(model_key(old))
            if footprint_valid(record, inventory, _fingerprint(cfg, old, inventory)):
                freed = {card: float(gb) for card, gb in record["gpus"].items()}
            else:
                listed_old = (inventory.available or {}).get(model_key(old))
                somewhere = (listed_old.size_gb or 0.0) if listed_old is not None else 0.0
        verdict = self._vram(new, inventory, cfg, cfg.model_roles(), freed=freed, freed_somewhere=somewhere)
        if verdict.block is not None:
            if role == "main":
                plan.warns.append(f"⚠️ {verdict.block}；換主模型照試（載不下會退回、載回原本的；速度不到一半也退回）")
            else:
                plan.blocks.append(verdict.block)
        elif verdict.tight(self.settings.vram_tight_gb):
            plan.warns.append(f"⚠️ 這張卡快滿了（估計剩 {verdict.left_gb:.1f} GiB），可能溢到共用記憶體、變慢")
            if role != "main" and inventory.live(cfg.model) is not None:
                plan.warns.append(f"⚠️ 主模型載著：換的時候量它載 {new} 前後的速度，掉超過 "
                                  f"{self.settings.main_slowdown_ratio:.0%} 才重載主模型（多花幾十秒到一兩分鐘）")

    @staticmethod
    def _steps(role: str, old: Optional[str], new: Optional[str]) -> str:
        if role == "moderation":
            return "只改設定檔（審核模型用時才換進來）；第一次審核時才換進來，換不進來照現有規則改用主模型審、私訊你"
        if not new:
            return f"拿顯示卡 → 改設定檔 → 解除釘選、卸掉 {old}"
        verify = "短題、思考、工具、看圖、速度" if role == "main" else ("讀一張小白圖" if role == "ocr" else "最小請求")
        first = f"量 {old} 的速度 → " if role == "main" and old else ""
        return (f"拿顯示卡 → {first}卸 {old or '（沒有）'} → 載 {new} → 驗：{verify}（一題不過就停）→ 都過才改設定檔；"
                f"不行就載回 {old or '原本的'}、設定檔不動。拿著顯示卡最長 10 分鐘")

    async def switch_role(self, role: str, new: Optional[str], *, expect_old: Optional[str]) -> str:
        """換角色（呼叫端已拿到操作鎖）：閘門外再查一次擋下的條件；閘門裡驗過新模型才寫設定檔、收尾一律重讀設定檔決定。"""
        word = ROLE_WORDS[role]
        plan = await self.role_plan(role, new)
        if plan.blocks:
            return f"⚠️ 沒換{word}：{plan.blocks[0]}"
        if model_key(plan.old) != model_key(expect_old):
            return f"⚠️ 沒換：{word}在你按之前變了（現在是 {plan.old or '（空）'}），請重新整理"
        self.on_switch_start()
        try:
            async with self._llm.held_backend("models:switch", gate_seconds=self.settings.gate_seconds,
                                              settings=self.settings) as session:
                line = await self._switch_in_gate(session, role, new, expect_old)
        except GpuBusy:
            return f"⚠️ 沒換{word}：顯示卡忙（別的工作拿著），等一下再按"
        except LlmAPIError as exc:
            return f"⚠️ 沒換{word}：{_reason(exc)}"
        if line.startswith("✅") and expect_old:
            self.on_switched(expect_old)
        return line + "".join(f"\n{w}" for w in plan.warns if w.startswith("⚠️"))

    def on_switch_start(self) -> None:
        """新的換角色開始：取消上一次還在盯的（它拿操作鎖才動手，取消時不會停在卸載中間）。"""
        if self._watch_task is not None and not self._watch_task.done():
            self._watch_task.cancel()
        self._watch_task = None

    def on_switched(self, old: str) -> None:
        """換角色成功、放閘門之後：盯換下來的那顆一陣子（保險；源頭是拿到閘門才決定送哪顆）。"""
        self._watch_task = spawn(self.watch_retired(old), name=f"盯換下來的模型 {old}")

    async def watch_retired(self, old: str) -> None:
        """`retire_watch_seconds` 內每 `retire_watch_poll_seconds` 秒讀一次 health；換下來的那顆又出現了（多半是換之前就排好的請求、
        整批先解析好名稱的長工作把它叫回來）：拿得到操作鎖才動手（拿不到這一輪略過）、等它閒下來、閘門裡重讀設定檔，又變回角色或
        被勾了常駐就不卸（群主剛換回去），不然卸掉、私訊一行。同一次換角色最多卸一次，第二次再出現只記 ERROR。"""
        rounds = max(1, int(self.settings.retire_watch_seconds // self.settings.retire_watch_poll_seconds))
        started = self._clock()
        unloaded = False
        for _ in range(rounds):
            await self._sleep(self.settings.retire_watch_poll_seconds)
            inventory = await self._llm.backend_inventory()
            entry = inventory.live(old) if inventory is not None else None
            if entry is None:
                continue
            if unloaded:
                logger.error("換下來的 %s 卸掉之後又出現了：有東西一直在叫它（行程 %s）", old, entry.pid)
                return
            if not self.try_start(f"卸掉換下來的 {old}"):
                continue
            try:
                for _wait in range(6):
                    if not entry.raw.get("is_busy"):
                        break
                    await self._sleep(self.settings.retire_watch_poll_seconds)
                    inventory = await self._llm.backend_inventory()
                    entry = inventory.live(old) if inventory is not None else None
                    if entry is None:
                        break
                if entry is None:
                    continue
                async with self._llm.held_backend("models:watch", gate_seconds=self.settings.gate_seconds,
                                                  settings=self.settings) as session:
                    cfg = self._config(fresh=True)
                    wanted = set(cfg.model_roles()) | {model_key(n) for n in cfg.resident_models()} if cfg is not None else None
                    if wanted is None or model_key(old) in wanted:
                        logger.info("換下來的 %s 又變回設定檔要用的，不卸、不盯了", old)
                        return
                    await session.unload(old)
                unloaded = True
                self._previous = None      # 下一輪不拿卸之前的現況比
                owner_alerts.inform(ALERT_KIND, f"retired_{old}",
                                    f"🧹 換下來的 {old} 在換完 {int(self._clock() - started)} 秒後又被叫回來"
                                    "（多半是別的行程換之前就排好的請求），已卸掉。")
            except GpuBusy:
                continue
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                logger.warning("換下來的 %s 卸不掉：%s", old, _reason(exc))
            finally:
                self.done()

    async def _switch_in_gate(self, session: "BackendSession", role: str, new: Optional[str],
                              expect_old: Optional[str]) -> str:
        word = ROLE_WORDS[role]
        field_name = SWITCH_ROLES[role]
        cfg = self._config(fresh=True)
        if cfg is None:
            return f"⚠️ 沒換{word}：設定檔現在讀不懂"
        if model_key(getattr(cfg, field_name)) != model_key(expect_old):
            return f"⚠️ 沒換：{word}在你按之前變了（現在是 {getattr(cfg, field_name) or '（空）'}），請重新整理"
        before = await session.inventory(available=True)
        plan = self._plan(role, new, cfg, before)
        if plan.blocks:
            return f"⚠️ 沒換{word}：{plan.blocks[0]}"

        def expect(current: LLMRuntimeConfig) -> Optional[str]:
            value = getattr(current, field_name)
            if model_key(value) != model_key(expect_old):
                return f"{word}已經不是 {expect_old or '（空）'} 了，現在是 {value or '（空）'}"
            return None

        if role == "moderation" or not new:
            return await self._switch_config_only(session, role, new, expect_old, plan, expect)
        old = expect_old
        started = self._clock()
        old_speed = None
        if role == "main" and old and before.live(old) is not None:
            old_speed = await self._speed(session, old)
        await self._write(attempt={"op": "switch", "role": role, "from": old, "to": new, "phase": "unload",
                                   "at": self._now().isoformat()})
        entry = before.live(new)
        preloaded = entry is not None and session.options_match(entry, new)
        notes: list[str] = []
        attempt = {"op": "switch", "role": role, "from": old, "to": new}
        main_speed: Optional[_MainSpeed] = None
        mid: Optional[BackendInventory] = None
        try:
            if entry is not None and not preloaded:
                await session.unload(new)
                notes.append(f"{new} 載著的選項跟設定檔不同，重新照設定檔載")
            if not preloaded and old and before.live(old) is not None and \
                    not [f for f in cfg.model_roles().get(model_key(old), ()) if f != field_name and
                         not (role == "main" and f in ("ambient_model", "personality_model"))]:
                await session.unload(old)
            if not preloaded and role in ("ocr", "rerank"):
                # 新的在主模型之後載：卸掉舊的之後量一次主模型當基準（舊的在場時量到的可能已經是慢的）
                mid = await session.inventory(available=True)
                if mid is not None:
                    main_speed = await self._main_before(session, new, mid)
            if not preloaded:
                await self._write(attempt={"op": "switch", "role": role, "from": old, "to": new, "phase": "load",
                                           "at": self._now().isoformat()})
                sent = await session.load(new, options=session.options_for(new), until=session.forward_deadline)
                if not sent.ok:
                    raise _SwitchFailed(f"{new} 載不進來（{sent.detail}）"
                                        + ("；Lemonade 剛升級的話第一次載入比較久，等它載好再換一次" if sent.outcome == "timeout" else ""))
            after = await session.inventory()
            if after is None or after.live(new) is None:
                raise _SwitchFailed(f"{new} 載完不在")
            skip = {model_key(new), model_key(old)} if old else {model_key(new)}
            vanished = sorted(n for n, e in before.loaded.items()
                              if e.alive and n not in skip and (after.live(n) is None or after.live(n).pid != e.pid))
            if vanished:
                raise _SwitchFailed(f"Lemonade 載 {new} 之後 {'、'.join(vanished)} 跟著不見（它載入失敗時會先清空全部再重試）")
            await self._write(attempt={"op": "switch", "role": role, "from": old, "to": new, "phase": "verify",
                                       "at": self._now().isoformat()})
            notes += await self._verify_switch(session, role, new, after, old_speed,
                                               listed=(before.available or {}).get(model_key(new)))
            if main_speed is not None and mid is not None:
                checked = await self._main_after(session, new, main_speed, mid, after, until=session.forward_deadline,
                                                 attempt=attempt)
                notes += checked.notes
                if checked.failure is not None:
                    raise _SwitchFailed(checked.failure)
            if preloaded and old and before.live(old) is not None:
                await session.unload(old)
            if in_maintenance(self._now()):
                raise _SwitchFailed("換到一半進了 04:00 的維護時段")
            await self._write(attempt={"op": "switch", "role": role, "from": old, "to": new, "phase": "write",
                                       "at": self._now().isoformat()})
            write_error = None
            settled = False
            try:
                try:
                    written = await session.write_config(plan.changes, expect=expect)
                except (RuntimeConfigNotWritten, NotWrittenError) as exc:
                    write_error = str(exc)
                    written = None
                settled = True
            finally:
                if not settled and not isinstance(sys.exc_info()[1], asyncio.CancelledError):
                    # 寫設定檔時出了意料外的錯：檔案可能已經換了，照重讀的設定檔收尾（新的就釘、舊的就退回），例外照樣往外
                    await self._finish_switch(session, role, new, old, before, "❌ 寫設定檔時程式出錯", notes,
                                              main_speed=main_speed, mid=mid)
        except _SwitchFailed as failed:
            return await self._finish_switch(session, role, new, old, before, f"❌ 沒換：{failed}", notes,
                                             main_speed=main_speed, mid=mid)
        except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
            return await self._finish_switch(session, role, new, old, before, f"❌ 沒換：{_reason(exc)}", notes,
                                             main_speed=main_speed, mid=mid)
        failure = f"❌ 沒換：設定檔沒寫成（{write_error}）" if write_error else ""
        if written is not None and written.overwritten:
            notes.append("設定檔剛被別人改過，請看一下")
        notes.append(f"載入 {self._clock() - started:.0f} 秒")
        return await self._finish_switch(session, role, new, old, before, failure, notes)

    async def _switch_config_only(self, session: "BackendSession", role: str, new: Optional[str],
                                  expect_old: Optional[str], plan: RolePlan, expect) -> str:
        """審核換別顆或不用、讀字或重排改成不用：只改設定檔（拿著閘門寫，跟換入那一輪錯開），之後卸掉該卸的。"""
        word = ROLE_WORDS[role]
        try:
            await session.write_config(plan.changes, expect=expect)
        except (RuntimeConfigNotWritten, NotWrittenError) as exc:
            return f"⚠️ 沒換{word}：{exc}"
        notes = []
        inventory = await session.inventory()
        state = self._state()
        pinned = [str(n) for n in state.get("pinned_by_bot") or []]
        targets = [new] if role == "moderation" and new else ([expect_old] if role != "moderation" and expect_old else [])
        for name in targets:
            if inventory is not None and inventory.live(name) is not None:
                try:
                    await session.pin(name, False)
                except LlmAPIError:
                    pass
                await session.unload(name)
                notes.append(f"已卸掉 {name}")
            pinned = [p for p in pinned if model_key(p) != model_key(name)]
        await self._write(pinned_by_bot=pinned)
        await self._record_written()
        what = f"換成 {new}" if new else "改成不用"
        tail = "（第一次審核時才換進來）" if role == "moderation" and new else ""
        return f"✅ {word}{what}{tail}；設定檔已改" + (f"；{'、'.join(notes)}" if notes else "")

    async def _finish_switch(self, session: "BackendSession", role: str, new: str, old: Optional[str],
                             before: BackendInventory, failure: str, notes: list[str], *,
                             main_speed: Optional[_MainSpeed] = None, mid: Optional[BackendInventory] = None) -> str:
        """收尾一律重讀設定檔（直接讀檔）看角色的值：新的＝已提交（釘新的、舊的拿出 bot 釘的名單）；舊的＝退回模型（卸新的、
        載回舊的與跟著不見的、驗舊的；主模型一直載著的話，舊的是在它之後載回的，照 `main_speed` 那次的基準比速度）；
        第三個值＝不釘任何一顆、不再動模型、停用並私訊現況。"""
        word = ROLE_WORDS[role]
        field_name = SWITCH_ROLES[role]
        cfg = self._config(fresh=True)
        value = getattr(cfg, field_name) if cfg is not None else None
        state = self._state()
        pinned = [str(n) for n in state.get("pinned_by_bot") or []]
        if cfg is not None and model_key(value) == model_key(new):
            after = await session.inventory()
            if model_key(new) in {model_key(n) for n in cfg.resident_models()} and after is not None and after.live(new):
                try:
                    await session.pin(new, True)
                    if model_key(new) not in {model_key(p) for p in pinned}:
                        pinned.append(new)
                except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                    notes.append(f"釘選失敗（{_reason(exc)}），下一分鐘再補")
            if old:
                pinned = [p for p in pinned if model_key(p) != model_key(old)]
            await self._write(pinned_by_bot=pinned, attempt=None)
            await self._record_written()
            fields = "／".join(f for f in ("model", "ambient_model", "personality_model") if role == "main"
                               and model_key(getattr(cfg, f)) == model_key(new)) or field_name
            left = _left_line(after)
            return (f"✅ {word}換成 {new}（{'；'.join(notes)}）；設定檔 {fields} 已改" + (f"；{left}" if left else "")
                    + (f"\n（原本想退回：{failure}）" if failure else ""))
        if cfg is not None and model_key(value) == model_key(old):
            restored, after = await self._restore(session, before, [new])
            if old and after is not None and after.live(old) is not None:
                try:
                    await self._verify(session, old, after, until=session.deadline)
                    if model_key(old) in {model_key(n) for n in cfg.resident_models()}:
                        await session.pin(old, True)
                except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                    restored = False
                    notes.append(f"{old} 載回來了但答不出來（{_reason(exc)}）")
            if restored and old and main_speed is not None and mid is not None and after is not None \
                    and after.live(old) is not None and not self._cooling(old):
                kept, then = after.live(main_speed.main), mid.live(main_speed.main)
                if kept is not None and then is not None and kept.pid == then.pid:
                    checked = await self._main_after(session, old, main_speed, mid, after, until=session.deadline,
                                                     attempt={"op": "switch", "role": role, "from": old, "to": new})
                    notes += checked.notes
                    if checked.failure is not None:
                        restored = False
                        notes.append(checked.failure)
            if not restored:
                summary = _restore_line(tuple(n for n, e in before.loaded.items() if e.alive), after)
                await self._stop("console", new, f"{_now_text(self._now())} 換{word} {old} → {new}：{failure.removeprefix('❌ ')}"
                                                 f"{summary}")
                return f"{failure}{summary}；復原未完成，自動載入已停用" + (f"（{'；'.join(notes)}）" if notes else "")
            await self._write(attempt=None)
            return f"{failure}；已載回 {old or '原本的'}，設定檔沒動" + (f"（{'；'.join(notes)}）" if notes else "")
        now = await session.inventory()
        loaded = "、".join(now.loaded) if now is not None else "查不到"
        await self._stop("conflict", new, f"設定檔的{word}現在是 {value or '讀不懂'}（不是 {old or '（空）'} 也不是 {new}），"
                                          f"bot 不動模型；Lemonade 載著 {loaded}")
        return f"⚠️ 設定檔的{word}現在是 {value or '讀不懂'}（不是 {old} 也不是 {new}），bot 不動模型、已停用自動載入，請看一下"

    async def _speed(self, session: "BackendSession", model: str, *, until: Optional[float] = None) -> Optional[float]:
        """同一題量產生速度（token／秒）：後端回應沒有 timings、量的那題出錯都回 None（之後不比）。"""
        prompt = f"（{secrets.token_hex(4)}）{_SPEED_PASSAGE}"
        limit = session.forward_deadline if until is None else until
        try:
            reply = await session.reply(model, messages=[{"role": "user", "content": prompt}], think=False,
                                        reasoning_effort=None, max_tokens=self.settings.speed_max_tokens,
                                        timeout=min(self.settings.switch_verify_timeout_seconds, session.remaining(limit)))
        except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
            logger.info("量 %s 的速度失敗：%s", model, _reason(exc))
            return None
        speed = (reply.get("timings") or {}).get("predicted_per_second")
        return float(speed) if isinstance(speed, (int, float)) and speed > 0 else None

    async def _verify_switch(self, session: "BackendSession", role: str, new: str, inventory: BackendInventory,
                             old_speed: Optional[float], *, listed: Any = None) -> list[str]:
        """驗新的一顆（一題不過就丟 `_SwitchFailed`，後面不送）：主模型照 bot 平常做的事各送一題；讀字讀一張小白圖；其他最小請求。"""
        if role != "main":
            try:
                await self._verify(session, new, inventory)
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                raise _SwitchFailed(f"{new} 載了但算不出來（{_reason(exc)}）") from exc
            return []
        notes: list[str] = []
        cfg = session.config()
        timeout = lambda: min(self.settings.switch_verify_timeout_seconds, session.remaining(session.forward_deadline))  # noqa: E731

        async def ask(label: str, **kwargs: Any) -> dict[str, Any]:
            try:
                return await session.reply(new, timeout=timeout(), **kwargs)
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                raise _SwitchFailed(f"{new} 的{label}那題回錯（{_reason(exc)}）") from exc

        def text_of(reply: dict[str, Any]) -> str:
            return str(((reply.get("choices") or [{}])[0].get("message") or {}).get("content") or "")

        reply = await ask("短題", messages=[{"role": "user", "content": "用一句話介紹你自己。"}], think=False,
                          reasoning_effort=None, max_tokens=64)
        content = text_of(reply)
        if not content.strip():
            raise _SwitchFailed(f"{new} 的短題什麼都沒寫")
        if has_thinking(content):
            raise _SwitchFailed(f"{new} 關著思考，回答裡卻有思考標記")
        efforts = [cfg.reasoning_effort if cfg is not None else None]
        chime = switches.ambient_reasoning_effort()
        if chime is not None and chime not in efforts:
            efforts.append(chime)
        for effort in efforts:
            reply = await ask(f"思考（強度 {effort or '預設'}）", messages=[{"role": "user", "content": "1+1 等於多少？"}],
                              think=None, reasoning_effort=effort, max_tokens=512)
            content = text_of(reply)
            if has_thinking(content):
                raise _SwitchFailed(f"{new} 的思考漏進回答（強度 {effort or '預設'}）")
            if not content.strip() and not ((reply.get("choices") or [{}])[0].get("message") or {}).get("reasoning_content"):
                raise _SwitchFailed(f"{new} 的思考那題什麼都沒有（強度 {effort or '預設'}）")
        tools = [{"type": "function", "function": {"name": "get_weather", "description": "查一個城市現在的天氣",
                                                   "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                                                                  "required": ["city"]}}}]
        reply = await ask("工具", messages=[{"role": "user", "content": "台北現在天氣怎樣？請用工具查。"}], think=False,
                          reasoning_effort=None, max_tokens=256, tools=tools)
        message = (reply.get("choices") or [{}])[0].get("message") or {}
        if has_tool_call_text(str(message.get("content") or "")):
            raise _SwitchFailed(f"{new} 的工具呼叫漏成文字")
        if not message.get("tool_calls"):
            notes.append("工具那題沒叫工具（只記下）")
        if listed is not None and "vision" in listed.labels:
            image = [{"type": "image_url", "image_url": {"url": _red_square()}}, {"type": "text", "text": "這張圖是什麼顏色？"}]
            reply = await ask("看圖", messages=[{"role": "user", "content": image}], think=False, reasoning_effort=None,
                              max_tokens=64)
            if not text_of(reply).strip():
                raise _SwitchFailed(f"{new} 看圖那題什麼都沒寫")
        speed = await self._speed(session, new)
        if old_speed and speed:
            ratio = self.settings.switch_speed_ratio
            if speed < old_speed * ratio:
                again = await self._speed(session, new)
                speed = max(speed, again or 0.0)
                if speed < old_speed * ratio:
                    raise _SwitchFailed(f"{new} 產生速度 {speed:.0f} tok/s，不到原本 {old_speed:.0f} 的一半"
                                        "（多半是溢到共用記憶體）")
            notes.append(f"產生 {speed:.0f} tok/s，原本 {old_speed:.0f}")
        elif speed:
            notes.append(f"產生 {speed:.0f} tok/s")
        notes.insert(0, "短題、思考、工具" + ("、看圖" if listed is not None and "vision" in listed.labels else "") + "都過")
        return notes

    # ---------- 查看、解除停用、狀態 ----------

    async def look(self) -> RetestResult:
        """「全部重測」用：讀一次後端、回報誰不在、誰沒釘、停用中寫原因；不清停用、不載、不補釘、不寫檔。"""
        cfg = self._config()
        if cfg is None:
            return RetestResult(False, "設定檔讀不到", untested=True)
        resident = cfg.resident_models()
        if not resident and self.stopped() is None:
            return RetestResult(True, "沒有勾常駐的模型")
        inventory = await self._llm.backend_inventory()
        if inventory is None:
            return RetestResult(False, "查不到後端現況", untested=True)
        missing = [n for n in resident if inventory.live(n) is None]
        loose = [n for n in resident if inventory.live(n) is not None and not inventory.live(n).pinned]
        parts = []
        if missing:
            parts.append(f"不在：{'、'.join(missing)}")
        if loose:
            parts.append(f"沒釘：{'、'.join(loose)}")
        if self.stopped() is not None:
            parts.append(f"自動載入停用中（{self._stopped.get('reason')}）")
        text = "；".join(parts) or (f"常駐 {len(resident)} 顆都在、都釘著" if resident else "沒有勾常駐的模型")
        return RetestResult(not parts, text)

    async def retest(self, key: str) -> RetestResult:
        """私訊上與狀態面板那一列的「重新偵測」：停用那一則（面板那一列沒有警報時是 `*`）解除停用；其他幾則（某顆先不載、格子全被
        釘住…）只看現況：那幾則的原因跟停用無關，按了就解除會放掉還沒排除的停用。"""
        if key in (STOPPED_KEY, "*"):
            return await self.resume()
        return await self.look()

    async def resume(self) -> RetestResult:
        """解除停用（只有三個明確的入口）：清檔裡的 `stopped`、`attempt`、記憶體那份、釘失敗、外面清空後的等待，解除這一種的
        全部警報，讀一次後端回報。解除後不在的不用再等兩分鐘。"""
        self._stopped = None
        self._pin_failed.clear()
        self._wipe_until = 0.0
        self._wipe_at = None
        await self._write(stopped=None, attempt=None)
        for alert in owner_alerts.active(kind=ALERT_KIND):
            owner_alerts.resolve(ALERT_KIND, alert.key)
        cfg = self._config()
        inventory = await self._llm.backend_inventory()
        if cfg is None or inventory is None:
            return RetestResult(False, "已解除停用；查不到後端現況，下一次檢查會再看", untested=True)
        missing = [n for n in cfg.resident_models() if inventory.live(n) is None]
        self._load_now.update(model_key(n) for n in missing)
        if missing:
            return RetestResult(False, f"已解除停用；{'、'.join(missing)} 還不在，下一次檢查會試著載回，結果會私訊你",
                                untested=True)
        return RetestResult(True, "已解除停用；常駐的都在")

    def status(self) -> Status:
        """狀態面板那一項（只讀記憶體與檔案、不打網路）。"""
        if self.stopped() is not None:
            return Status("alert", f"自動載入停用中：{self._stopped.get('reason')}")
        if self.busy_with is not None and self.busy_with[0] != "每分鐘的常駐檢查":
            label, at = self.busy_with
            return Status("watch", f"正在{label}（{_now_text(at)} 開始）")
        if self._last is None:
            return Status("ok", "這個行程還沒查過")
        at, level, text = self._last
        return Status(level, f"{text}（{_now_text(at)} 查）")

    def describe(self, model: Optional[str]) -> str:
        """讀圖那一列接的一句：勾了沒、等什麼、停用中。"""
        if not model:
            return ""
        if not is_resident(model, path=self._llm.settings.llm_runtime_model_path):
            return "沒勾常駐（到主控台「模型」勾它）"
        if self.stopped() is not None:
            return f"勾了常駐，但自動載入停用中（{self._stopped.get('reason')}）"
        waiting = self._waiting.get(model_key(model))
        return f"勾了常駐：{waiting}" if waiting else "勾了常駐，不見了滿兩分鐘會自己載回"
