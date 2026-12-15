"""/askai 多輪評估的共用：資料夾位置、評估行程的 log 與後端設定、前文從哪來、帶回思考、重放最後一步的兩組 messages。

架構定位：容器裡手動跑的工具（`src/scripts/`），不在 bot 行程裡、不在分層守衛裡。上層：同資料夾的 `harness`
（照劇本跑多輪）、`replay`（重放某一輪的最後一步）、測試 `test_askai_eval`。下層：`sys_settings.paths`；
`time_settings`、後端與 `services.llm_service` 叫的時候才 import（`redirect_logs` 之前不能載入別的專案模組）。

介面：
- `EVAL_DIR`／`PRIVATE_DIR`（劇本、標準答案、頻道快照、變體的提示詞與佐證）／`REPORTS_DIR`（每輪紀錄、送出的 messages、
  評估行程的 log）／`REPLAY_DIR`（重放的輸出）。
- `private_path(name)`／`report_path(name)`：名字是 `private/<名字>.json`、`reports/<名字>.jsonl`，絕對路徑照路徑；
  `replay_path(name)`：`reports/replay/<名字>.jsonl`，只收名字。
- `redirect_logs()`：這個行程的 log 改寫到 `reports/logs/`，回正式 log 的位置；`loaded_too_early(modules)` 是它的檢查。
- `keep_backend_options()`：這個行程叫後端載入模型時不存選項。
- `maintenance_left(now)`／`refuse_maintenance()`／`wait_out_maintenance(label)`：避開每天的維護時段。
- `carry_thinking()`：期間工具輪要叫工具的 assistant 訊息帶上那一步的思考（`with_reasoning`）。
- `load_records(path)`：讀一份輸出，每輪留最後一筆不是 dry-run 的。
- `starting_history(own, history_from=, history_only_from=)`／`pick_history`／`remembers`：後面幾輪的頻道歷史放哪幾輪的回答。
- `generation(llm, model)`／`setting_drift(recorded, current)`：送出時的模型設定、跟紀錄比哪裡不同。
- `replay_groups(messages, reasoning)`／`only_reasoning_differs(a, b)`／`replay_max_tokens(record, default)`：重放用。

規則：
- `private/`、`reports/` 不進版控：劇本與快照有群友的名字與聊天，輸出有整段 prompt 與回答，repo 有公開鏡像。
  所以相對路徑一律不收：打錯一個斜線就可能寫進 repo 裡沒被擋的地方。
- `redirect_logs()` 要在 import 其他專案模組之前叫：log 設定與幾份設定的預設值在 import 當下就照 `LOGS_DIR` 定下來，晚了只會寫進正式 log。
- 只有寫進頻道的回答（`channel_post`）才放進後面幾輪的前文：出錯、逾時、dry-run 的那輪不能蓋掉別份的好回答。

例外與決策：
- 資料夾從 `APP_ROOT` 找，不從程式檔位置往上推，理由同 `sys_settings.paths`。
- 評估行程第一次叫一顆模型時，跟 bot 一樣推一次載入選項（已載入、選項相同的後端不重載），但不存進後端的設定檔：
  後端存的設定是 bot 的，評估不該改。
- 帶回思考只換 `services.llm_service` 裡的 `assistant_message` 這個名字，不改 repo 其他程式；換不到（工具輪改了寫法）
  測試會紅。
- 重放的思考照 messages 的順序配：工具輪每次回應記一段思考，但被擋下的那次（查滿輪數還想查、沒寫出東西）沒有 assistant
  訊息、只換來一則提醒；對不上的（關掉思考重答、提醒後改用不帶工具的呼叫：最後一步不是帶工具的那次）一律拒絕。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Mapping, Optional

from sys_settings import paths

EVAL_DIR = paths.APP_ROOT / "scripts" / "askai_eval"
PRIVATE_DIR = EVAL_DIR / "private"
REPORTS_DIR = EVAL_DIR / "reports"
REPLAY_DIR = REPORTS_DIR / "replay"
LOGS_SUBDIR = "logs"

#: 換 log 位置之前可以先載入的專案模組：不讀 `LOGS_DIR`，或就是換位置的這幾份
_LOADED_BEFORE_REDIRECT = frozenset({"sys_settings", "sys_settings.paths", "scripts", "scripts.askai_eval",
                                     "scripts.askai_eval.common"})


def _named(name: str, folder: Path, suffix: str) -> Path:
    if os.path.isabs(name):
        return Path(name)
    if "/" in name or "\\" in name:
        raise ValueError(f"{name!r}：給名字或絕對路徑；相對路徑可能寫進 repo 裡沒被 .gitignore 擋的地方")
    return folder / f"{name.removesuffix(suffix)}{suffix}"


def private_path(name: str) -> Path:
    """劇本、快照這類輸入：`scenario50` 是 `private/scenario50.json`；絕對路徑照路徑。"""
    return _named(name, PRIVATE_DIR, ".json")


def report_path(name: str) -> Path:
    """一份輸出：`v3`、`v3.jsonl` 都是 `reports/v3.jsonl`；絕對路徑照路徑（例：還在容器 /tmp 的舊輸出）。"""
    return _named(name, REPORTS_DIR, ".jsonl")


def replay_path(name: str) -> Path:
    """重放的輸出：`reports/replay/<名字>.jsonl`。跟 harness 的輸出分開放：每列的樣子不同，接進同一份會讓兩邊都讀不了。"""
    if os.path.isabs(name):
        raise ValueError(f"{name!r}：重放的輸出只給名字")
    return _named(name, REPLAY_DIR, ".jsonl")


def loaded_too_early(modules: Mapping[str, object]) -> list[str]:
    """已經載入、可能已經照正式 `LOGS_DIR` 定好 log 位置的專案模組（檔案在 `APP_ROOT` 底下的）。"""
    root = paths.APP_ROOT.resolve()
    early = []
    for name, module in modules.items():
        if name in _LOADED_BEFORE_REDIRECT or name == "__main__":
            continue
        file = getattr(module, "__file__", None)
        if file and Path(file).resolve().is_relative_to(root):
            early.append(name)
    return sorted(early)


def redirect_logs() -> Path:
    """這個行程的 log（含 prompt 除錯檔）改寫到 `reports/logs/`，回原本（正式）log 的位置，給只讀的名字對照用。"""
    early = loaded_too_early(sys.modules)
    if early:
        raise RuntimeError(f"redirect_logs() 要在 import 其他專案模組之前叫，已經載入：{', '.join(early[:5])}")
    production = paths.LOGS_DIR
    target = REPORTS_DIR / LOGS_SUBDIR
    target.mkdir(parents=True, exist_ok=True)
    os.environ["LOGS_DIR"] = str(target)
    paths.LOGS_DIR = target
    return production


def keep_backend_options() -> None:
    """這個行程叫後端載入模型時，照 bot 的選項載入、但一律不存（理由見模組說明）。"""
    from llm.client import lemonade_admin

    original = lemonade_admin.LemonadeAdmin.load

    def load_without_saving(self, *, model_name, recipe_options, timeout, save_options=True):
        return original(self, model_name=model_name, recipe_options=recipe_options, timeout=timeout,
                        save_options=False)

    lemonade_admin.LemonadeAdmin.load = load_without_saving


def maintenance_left(now: datetime) -> float:
    """`now` 在每天的維護時段裡就回離結束還有幾秒，不在回 0。"""
    from sys_settings.time_settings import APP_TZ, MAINTENANCE_END, in_maintenance

    if not in_maintenance(now):
        return 0.0
    local = now.astimezone(APP_TZ)
    return (datetime.combine(local.date(), MAINTENANCE_END, tzinfo=APP_TZ) - local).total_seconds()


def refuse_maintenance() -> None:
    """開跑時在維護時段裡就停：評估會叫模型與重排，跟人格萃取搶顯示卡。"""
    from sys_settings.time_settings import APP_TZ, MAINTENANCE_END, MAINTENANCE_START

    if maintenance_left(datetime.now(APP_TZ)) > 0:
        raise SystemExit(f"現在是維護時段（{MAINTENANCE_START:%H:%M}～{MAINTENANCE_END:%H:%M}），不跑；dry-run 不叫模型，可以跑")


async def wait_out_maintenance(label: str) -> None:
    """跑到一半碰到維護時段：等它結束再接著跑。開跑時就在時段裡的由 `refuse_maintenance` 擋。"""
    from sys_settings.time_settings import APP_TZ, MAINTENANCE_END

    left = maintenance_left(datetime.now(APP_TZ))
    if left > 0:
        print(f"{label} 碰到維護時段：等 {left / 60:.0f} 分鐘，{MAINTENANCE_END:%H:%M} 後再接著跑", flush=True)
        await asyncio.sleep(left + 5)


def with_reasoning(message: dict, thoughts: Optional[list[str]]) -> dict:
    """要叫工具的 assistant 訊息加上這一步的思考。`thoughts` 是 `collect_reasoning` 收的清單：
    工具輪拿到回應後才組這則訊息，所以最後一段就是這一步的；沒有思考就原樣回。"""
    if thoughts and thoughts[-1]:
        return {**message, "reasoning_content": thoughts[-1]}
    return message


@contextmanager
def carry_thinking() -> Iterator[None]:
    """期間工具輪的 assistant 訊息帶上那一步的思考；離開時換回原本的。要在 `collect_reasoning()` 裡用才收得到思考。"""
    from services import llm_service

    original = llm_service.assistant_message

    def carry(content, tool_calls):
        return with_reasoning(original(content, tool_calls), llm_service._REASONING_SINK.get())

    llm_service.assistant_message = carry
    try:
        yield
    finally:
        llm_service.assistant_message = original


def load_records(path: Optional[Path]) -> dict[int, dict]:
    """一份輸出（每輪一行 JSON）：輪號 → 那一輪最後一筆。dry-run 的沒有真的回答，不算；沒有檔回空的。"""
    if path is None or not path.exists():
        return {}
    out: dict[int, dict] = {}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rec = json.loads(line)
                if not rec.get("dry_run"):
                    out[int(rec["id"])] = rec
    return out


def _posted(records: dict[int, dict]) -> dict[int, dict]:
    return {rid: rec for rid, rec in records.items() if rec.get("channel_post")}


def pick_history(own: dict[int, dict], other: dict[int, dict], *, pinned: bool) -> dict[int, dict]:
    """前幾輪的回答（放進頻道歷史），只收寫進頻道的。平常這份輸出自己已有的輪優先、沒有的才拿 `other`。
    `pinned` 時只拿 `other`：A/B 一輪一輪補跑同一份輸出時，後面幾輪才不會接到同組前面的回答。"""
    if pinned:
        return _posted(other)
    return {**_posted(other), **_posted(own)}


def remembers(record: dict, *, pinned: bool) -> bool:
    """這輪的回答要不要放進後面幾輪的頻道歷史：要寫進頻道的才算；`pinned` 時前文只來自指定的那份。"""
    return not pinned and bool(record.get("channel_post"))


def starting_history(own: dict[int, dict], *, history_from: Optional[str] = None,
                     history_only_from: Optional[str] = None) -> tuple[dict[int, dict], bool]:
    """開跑時的前文與 `pinned`（前文是不是只來自指定的那份）。`own` 是這份輸出已有的輪。
    指定的那份不存在、或沒有任何一輪真的回答就丟 ValueError：照跑的話 A/B 是在沒有前文的情況下比的。"""
    if history_from and history_only_from:
        raise ValueError("--history-from 與 --history-only-from 只能給一個")
    name = history_only_from or history_from
    other: dict[int, dict] = {}
    if name:
        path = report_path(name)
        if not path.exists():
            raise ValueError(f"前文的來源 {path} 不存在")
        other = load_records(path)
        if not other:
            raise ValueError(f"前文的來源 {path} 沒有任何一輪真的回答（dry-run 的不算）")
    pinned = history_only_from is not None
    return pick_history(own, other, pinned=pinned), pinned


def generation(llm, model: str) -> dict:
    """這顆模型送出時的取樣與思考強度（照 `_build_chat_extra_body` 的找法：模型自己的設定優先，再看頂層）。"""
    config = llm._load_runtime_config_cached()
    if config is None:
        return {}
    opts = config.generation_options_for(model)
    return {"temperature": getattr(opts, "temperature", None), "top_p": getattr(opts, "top_p", None),
            "reasoning_effort": (getattr(opts, "reasoning_effort", None) or config.reasoning_effort)}


#: 紀錄裡沒有這一項（舊紀錄）：比不了，當成不同
NOT_RECORDED = "（紀錄沒有）"


def setting_drift(recorded: dict, current: dict) -> list[tuple[str, object, object]]:
    """`current` 的每一項跟紀錄不同的：(項目, 紀錄的, 現在的)。"""
    return [(key, recorded.get(key, NOT_RECORDED), value) for key, value in current.items()
            if key not in recorded or recorded[key] != value]


def _refuse_images(messages: list[dict]) -> None:
    # 存檔時圖換成「<n images>」，照那份重放等於沒給圖
    for message in messages:
        if "images" in message:
            raise ValueError("這輪帶圖，存下來的 messages 沒有圖，重放不了")


def _tool_steps(messages: list[dict], reasoning: list[str]) -> dict[int, str]:
    """叫工具的 assistant 訊息（索引）→ 那一步的思考。照 messages 的順序走：第一則 user（題目）之後，叫工具的 assistant
    訊息各配一段；提醒（之後的 user）配被擋下的那次。最後一步要是帶工具的那次：結尾是工具結果或提醒，
    而且配完剛好剩一段（最後那次的思考）；其他形狀都丟 ValueError。"""
    asked = next((i for i, m in enumerate(messages) if m.get("role") == "user"), None)
    if asked is None:
        raise ValueError("messages 裡沒有題目")
    steps: dict[int, str] = {}
    used = 0
    nudged = False
    previous = "user"
    for i, message in enumerate(messages[asked + 1:], start=asked + 1):
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            steps[i] = reasoning[used] if used < len(reasoning) else ""
            used += 1
        elif role == "tool" and previous in ("assistant", "tool"):
            pass
        elif role == "user" and not nudged:
            nudged = True
            used += 1
        else:
            raise ValueError(f"第 {i} 則（{role}）不是工具輪會寫出來的形狀")
        previous = role
    if used + 1 != len(reasoning):
        raise ValueError(f"思考有 {len(reasoning)} 段，照 messages 該有 {used + 1} 段：不是同一次，"
                         "或最後一步不是帶工具的那次（關掉思考重答、提醒後改用不帶工具的呼叫）")
    return steps


def replay_groups(messages: list[dict], reasoning: list[str]) -> dict[str, list[dict]]:
    """重放最後一步的兩組 messages：`plain` 每則都不帶思考，`carry` 叫工具的 assistant 訊息帶那一步的思考。
    思考怎麼配、哪些輪拒絕見 `_tool_steps`；帶圖、兩組會一模一樣（沒有工具輪或工具輪都沒思考）也丟 ValueError。"""
    _refuse_images(messages)
    plain = [{k: v for k, v in m.items() if k != "reasoning_content"} for m in messages]
    carry = list(plain)
    for i, thought in _tool_steps(plain, reasoning).items():
        if thought:
            carry[i] = {**plain[i], "reasoning_content": thought}
    if carry == plain:
        raise ValueError("這輪沒有工具輪，或工具輪都沒有思考：兩組會一模一樣")
    return {"plain": plain, "carry": carry}


def only_reasoning_differs(a: list[dict], b: list[dict]) -> bool:
    """兩組 messages 拿掉 `reasoning_content` 後完全一樣。"""
    def bare(messages):
        return [{k: v for k, v in m.items() if k != "reasoning_content"} for m in messages]

    return bare(a) == bare(b)


def replay_max_tokens(record: dict, default: int) -> int:
    """重放用那一輪的輸出上限：紀錄有寫照寫的，舊紀錄只在換過上限時記在 variant，都沒有就是 /askai 的預設。"""
    return int(record.get("max_tokens") or (record.get("variant") or {}).get("max_tokens") or default)
