"""送一題給主模型、帶很小的思考預算，看後端有沒有照預算切掉思考、切了之後接不接得出回答、速度正不正常。

架構定位：容器裡手動跑的工具（src/scripts）。經 `services.llm_service.LLMService.chat_with_tools` 送（拿 GPU 閘門、確認載入、
  固定開著思考：預算只在開著思考時有作用；強度照插話的開關），只送設定檔的主模型。

介面：
  docker exec -w /app discord-bot python -m scripts.probe_reasoning_budget [--budget 200] [--no-control]
  每個請求印秒數、finish_reason、usage、讀提示詞與生成速度（bot 那行 llm_usage）、思考字數與結尾、回答。

規則：
- 最多送兩個請求：帶預算的一次，加上不帶預算的對照一次（看這題本來想多長，預算才算有切到東西）。
- 維護時段（04:00～07:30）不送。
- log 只印到畫面，不寫 bot 的任何 log 檔，`llm_anomaly.log` 也不寫（兩個行程寫同一個輪替檔會互相蓋掉）。

例外與決策：後端沒有分開回思考用了幾個 token，所以印思考字數與整段輸出的 token 數，兩個請求對照著看；
思考裡出現預算用完時插的那句話（`thought_cut_by_budget`），就是後端照預算切的直接證據。
重播工具（`scripts.replay_ambient_rounds`）借這裡的 `UsageLines`／`usage_fields`。
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
import time
from datetime import datetime

from utils.logger_config import configure_logging

# 先換掉 log 的去向再 import 其他模組：import 期間記的 log 也不進 bot 的檔
configure_logging(force=True, root_handlers=["console"])

from services.llm_service import LLM_SERVICE_SETTINGS, LLMService, collect_reasoning, thought_cut_by_budget  # noqa: E402
from sys_settings import switches  # noqa: E402
from sys_settings.time_settings import APP_TZ, in_maintenance  # noqa: E402

#: 要想一下才答得出來的題：不帶預算時思考會比小預算長，才看得出有沒有被切
QUESTION = ("一個水池有兩根進水管：甲管單獨開 6 小時注滿，乙管單獨開 9 小時注滿。兩根一起開，幾小時注滿？"
            "用一句繁體中文回答，附上算式。")
#: 整段輸出（含思考）的上限與每個請求的時限：對照組不帶預算，不給上限可能寫很久
MAX_TOKENS = 4096
TIMEOUT_SECONDS = 300


class UsageLines(logging.Handler):
    """收 `log_llm_usage` 那一行（讀提示詞花多久、生成速度）：`chat_with_tools` 的結果沒帶這些數字。"""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith("llm_usage "):
            self.lines.append(message)


def usage_fields(line: str) -> dict[str, str]:
    """`llm_usage` 那一行的 鍵=值。"""
    return dict(re.findall(r"(\w+)=(\S+)", line))


async def ask(llm: LLMService, model: str, budget: int | None, effort: str | None, usage: UsageLines) -> None:
    label = f"預算 {budget}" if budget is not None else "不帶預算（對照）"
    print(f"\n== {label} ==", flush=True)
    before = len(usage.lines)
    started = time.monotonic()
    with collect_reasoning() as thoughts:
        try:
            result = await llm.chat_with_tools(
                model=model, messages=[{"role": "user", "content": QUESTION}], think=True, reasoning_effort=effort,
                max_tokens=MAX_TOKENS, timeout=TIMEOUT_SECONDS, trace_id=f"budgetprobe-{budget or 'none'}",
                reasoning_budget=budget)
        except Exception as exc:  # 邊界：探測工具照實印出失敗，不往外丟
            print(f"失敗（{time.monotonic() - started:.1f} 秒）：{type(exc).__name__}: {exc}")
            if thoughts:
                print(f"思考 {len(thoughts[-1])} 字；結尾：{thoughts[-1][-300:]!r}")
            return
    seconds = time.monotonic() - started
    thought = thoughts[-1] if thoughts else ""
    print(f"秒數 {seconds:.1f}　finish_reason={result.finish_reason}　usage={result.usage}")
    for line in usage.lines[before:]:
        fields = usage_fields(line)
        print(f"llm_usage：prompt={fields.get('prompt')} cached={fields.get('cached')} prompt_ms={fields.get('prompt_ms')} "
              f"output={fields.get('output')} tok_s={fields.get('tok_s')}")
    print(f"思考 {len(thought)} 字；被預算切到：{'是' if thought_cut_by_budget(thought) else '否'}")
    print(f"思考結尾 300 字：{thought[-300:]!r}")
    print(f"回答：{result.content!r}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--budget", type=int, default=200, help="思考預算（token）")
    parser.add_argument("--no-control", action="store_true", help="不送不帶預算的對照組")
    args = parser.parse_args()
    if args.budget <= 0:
        parser.error("--budget 要是正整數")
    if in_maintenance(datetime.now(APP_TZ)):
        print("現在是維護時段（04:00～07:30），不送。")
        return 1

    usage = UsageLines()
    logging.getLogger("services.llm_service").addHandler(usage)
    llm = LLMService()
    model = llm.resolve_request_model()
    effort = switches.ambient_reasoning_effort()
    print(f"主模型 {model}；思考強度 {effort or '照設定檔'}；上限 {MAX_TOKENS}；時限 {TIMEOUT_SECONDS} 秒")
    print(f"預算用完時插的話：{LLM_SERVICE_SETTINGS.reasoning_budget_message!r}")
    print(f"題目：{QUESTION}")
    await ask(llm, model, args.budget, effort, usage)
    if not args.no_control:
        await ask(llm, model, None, effort, usage)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
