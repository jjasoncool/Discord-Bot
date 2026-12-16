"""重放 /askai 評估某一輪的最後一步：工具結果固定不動，只比工具輪的 assistant 訊息帶不帶那一步的思考。
兩組：`carry` 帶（正式的工具輪就是這樣送的）、`plain` 不帶（對照組，不是正式的做法）。

架構定位：容器裡手動跑的工具（`src/scripts/`），在 discord-bot 容器跑。上層：沒有程式呼叫，群主或 agent 手動跑。
下層：`LLMService.chat_with_tools`（跟工具輪同一個呼叫，排同一把顯示卡閘門）、同資料夾的 `common`（兩組 messages 怎麼組）。

介面（指令）：
    docker exec -w /app discord-bot python -m scripts.askai_eval.replay --source v3 --round 10 --repeat 3 --label rp_v3_r10
- `--source`：`harness` 的一份輸出（標籤或 jsonl 的絕對路徑）；`<來源>-r<輪>-messages.json` 與 `-tools.json` 在它旁邊。
- `--round`：重放哪一輪。`--repeat`：每組送幾次（兩組交錯送，先後順序每次對調）。
- `--label`：輸出的名字（只給名字）。
- `--tools`：工具宣告換一份（路徑）。舊的輸出沒存 `-tools.json`：先用 `harness --dry-run --only <輪>` 另一個標籤跑同一輪產生一份。
- `--max-tokens`：換輸出上限（沒給照那一輪的）。`--call-timeout`：一次呼叫的時限（沒給跟正式的 /askai 一樣）。
- `--allow-drift`：現在的模型、思考開關、取樣、思考強度跟那一輪的紀錄不同時照跑（預設停下）。
- `--dry-run`：不叫模型，只印兩組的差別、核對兩組只差思考（鍵照後端），兩組 messages 寫成檔給人比對。
輸出（都在 `reports/replay/`，跟 harness 的輸出分開）：`<標籤>.jsonl` 每次呼叫一行（組別、第幾次、秒數、回答、要叫的工具、
結束原因、usage、這次的思考與字數）；dry-run 寫 `<標籤>-plain-messages.json`、`<標籤>-carry-messages.json`；
這個行程的 log 在 `reports/logs/`。

規則：
- 04:00～07:30 是維護時段（會叫模型）：開跑時在時段裡就停，跑到一半碰到就等它結束；dry-run 不擋。
- 只重跑最後一步：messages 是那一輪最後一次送出的（含工具輪、查滿輪數的提醒），模型照同一份工具宣告、思考設定、輸出上限答；
  答出來要叫工具也只記下、不執行。
- 帶圖的輪重放不了：存下來的 messages 沒有圖。最後一步不是帶工具的那次（關掉思考重答、提醒後改用不帶工具的呼叫）的也不重放，
  思考段數跟 messages 對不上就停（`common.replay_groups`）。
- 現在的設定跟紀錄不同時重放出來的不能跟那一輪比：開跑前先比，不同就停。

例外與決策：
- 兩組交錯送、每次對調先後：後端會沿用前一個請求的提示詞快取，固定先後會讓其中一組一直比較快。
- 呼叫出錯只記在那一筆，其他次照跑：重放是為了比兩組，少一筆比整批停掉好。
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import statistics
import time
from pathlib import Path

from scripts.askai_eval import common

# 一定要在 import 其他專案模組之前：log 不寫進正式的 log
common.redirect_logs()

GROUPS = ("plain", "carry")


def _round_file(source: Path, round_id: int, suffix: str) -> Path:
    return source.parent / f"{source.name.removesuffix('.jsonl')}-r{round_id}-{suffix}"


def _summary(group: str, rows: list[dict]) -> str:
    ok = [r for r in rows if not r.get("error")]

    def median(key):
        values = [r[key] for r in ok if isinstance(r.get(key), (int, float))]
        return round(statistics.median(values), 1) if values else None

    tokens = [int((r.get("usage") or {}).get("completion_tokens") or 0) for r in ok]
    calls = sum(1 for r in ok if r.get("tool_calls"))
    return (f"{group}: {len(rows)} 次（出錯 {len(rows) - len(ok)}、又要叫工具 {calls}），秒數中位數 {median('elapsed_s')}、"
            f"思考字數中位數 {median('reasoning_chars')}、產出 token 中位數 "
            f"{statistics.median(tokens) if tokens else None}")


async def _call(llm, *, group: str, n: int, messages: list[dict], tools, model: str, think, max_tokens: int,
                timeout: float, trace: str) -> dict:
    from services.llm_service import collect_reasoning

    row: dict = {"group": group, "n": n, "trace_id": trace}
    started = time.monotonic()
    with collect_reasoning() as thoughts:
        try:
            result = await llm.chat_with_tools(model=model, messages=copy.deepcopy(messages), tools=tools or None,
                                               think=think, max_tokens=max_tokens, keep_alive="1h", trace_id=trace,
                                               timeout=int(timeout))
            row.update(content=result.content, finish_reason=result.finish_reason, usage=result.usage,
                       tool_calls=[(c.get("function") or {}).get("name") for c in result.tool_calls])
        except Exception as exc:  # 邊界：一次呼叫出錯只記在那一筆，其他次照跑
            row["error"] = f"{type(exc).__name__}: {exc}"[:500]
    row["elapsed_s"] = round(time.monotonic() - started, 1)
    row["reasoning"] = thoughts[-1] if thoughts else ""
    row["reasoning_chars"] = len(row["reasoning"])
    return row


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", required=True, help="harness 的一份輸出：標籤或 jsonl 的絕對路徑")
    ap.add_argument("--round", type=int, required=True)
    ap.add_argument("--label", required=True, help="輸出 reports/replay/<標籤>.jsonl（只給名字）")
    ap.add_argument("--repeat", type=int, default=3, help="每組送幾次")
    ap.add_argument("--tools", default=None, help="工具宣告（JSON 路徑）；沒給用來源旁邊的 -tools.json")
    ap.add_argument("--max-tokens", type=int, default=None)
    ap.add_argument("--call-timeout", type=float, default=None, help="一次呼叫的時限；沒給跟正式的 /askai 一樣")
    ap.add_argument("--allow-drift", action="store_true", help="現在的設定跟紀錄不同也照跑")
    ap.add_argument("--dry-run", action="store_true", help="不叫模型：只核對兩組只差思考，兩組 messages 寫成檔")
    args = ap.parse_args()
    if not args.dry_run:
        common.refuse_maintenance()

    from sys_settings.llm_settings import AskAICommandSettings

    settings = AskAICommandSettings()
    out = common.replay_path(args.label)
    source = common.report_path(args.source)
    record = common.load_records(source).get(args.round)
    if record is None:
        raise SystemExit(f"{source} 沒有第 {args.round} 輪（dry-run 的不算）")
    messages = json.loads(_round_file(source, args.round, "messages.json").read_text(encoding="utf-8"))

    from services.llm_service import LLMService

    llm = LLMService()
    thought_key = llm.reasoning_key()
    groups = common.replay_groups(messages, record.get("reasoning") or [], key=thought_key)
    tools_path = Path(args.tools) if args.tools else _round_file(source, args.round, "tools.json")
    tools = json.loads(tools_path.read_text(encoding="utf-8")) if tools_path.exists() else None
    model, think = record["model"], record.get("think")
    max_tokens = args.max_tokens or common.replay_max_tokens(record, settings.answer_max_tokens)
    timeout = args.call_timeout or settings.answer_timeout_seconds
    out.parent.mkdir(parents=True, exist_ok=True)
    stem = out.name.removesuffix(".jsonl")

    carried = [(i, len(m[thought_key])) for i, m in enumerate(groups["carry"]) if thought_key in m]
    print(f"第 {args.round} 輪：messages {len(messages)} 則、帶思考的工具輪（第幾則, 字數）{carried}、"
          f"工具宣告 {len(tools) if tools is not None else '沒有'}（{tools_path}）、model={model} think={think} "
          f"max_tokens={max_tokens} timeout={timeout}", flush=True)

    current_model = llm._resolve_runtime_model(None)
    current = {"model": current_model, "think": llm.resolve_request_think(), **common.generation(llm, current_model)}
    recorded = {"model": model, "think": think, **(record.get("generation") or {})}
    drift = common.setting_drift(recorded, current)
    for item, then, now in drift:
        print(f"跟紀錄不同：{item} 紀錄 {then!r}、現在 {now!r}", flush=True)
    if args.dry_run:
        same = common.only_reasoning_differs(groups["plain"], groups["carry"], key=thought_key)
        print(f"兩組只差 {thought_key}：{same}", flush=True)
        for group in GROUPS:
            path = out.parent / f"{stem}-{group}-messages.json"
            path.write_text(json.dumps(groups[group], ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"{group}：{path}", flush=True)
        return
    if tools is None:
        raise SystemExit(f"沒有工具宣告 {tools_path}：先用 harness --dry-run --only {args.round} 產生一份，再用 --tools 指定")
    if drift and not args.allow_drift:
        raise SystemExit("現在的設定跟那一輪的紀錄不同，重放出來的不能跟它比；確定要跑加 --allow-drift")

    common.keep_backend_options()
    rows: dict[str, list[dict]] = {group: [] for group in GROUPS}
    base = {"source": str(source), "round": args.round, "model": model, "think": think, "max_tokens": max_tokens,
            "timeout": timeout, "generation": current, "drift": [item for item, _, _ in drift]}
    with out.open("a", encoding="utf-8") as fh:
        for n in range(1, args.repeat + 1):
            for group in (GROUPS if n % 2 else GROUPS[::-1]):
                await common.wait_out_maintenance(f"{group} #{n}")
                row = await _call(llm, group=group, n=n, messages=groups[group], tools=tools, model=model, think=think,
                                  max_tokens=max_tokens, timeout=timeout,
                                  trace=f"ask-eval-replay-{stem}-{group}-{n}")
                row = {**base, **row}
                rows[group].append(row)
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                fh.flush()
                print(f"{group} #{n} {row['elapsed_s']}s 思考 {row['reasoning_chars']} 字 err={row.get('error')} "
                      f"tools={row.get('tool_calls')} reply={(row.get('content') or '')[:80]!r}", flush=True)
    for group in GROUPS:
        print(_summary(group, rows[group]), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
