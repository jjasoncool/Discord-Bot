"""拿插話紀錄檔（ambient_prompt.txt）裡的輪次照原樣重送給主模型，比「不帶思考預算」與「帶預算 N」：秒數、輸出 token、
思考長度、開不開口、回答有沒有外文字、回答是不是先在思考裡寫好中文稿。

架構定位：容器裡手動跑的工具（src/scripts）。讀 bot 寫的插話紀錄檔（`AmbientChatSettings.debug_prompt_log_path` 與輪替的
  .1～.3），經 `services.llm_service.LLMService.chat_with_tools` 送主模型（拿 GPU 閘門、確認載入，思考開關照設定檔頂層、
  強度照插話的開關）；工具宣告照現在的 `llm.ambient.ambient_search.prepare`；開不開口照 `ambient_reply._judge`。
  讀用量那一行借 `scripts.probe_reasoning_budget` 的 `UsageLines`。

介面：
  docker exec -w /app discord-bot python -m scripts.replay_ambient_rounds --list [--outcome error:timeout]
  docker exec -w /app discord-bot python -m scripts.replay_ambient_rounds --budget 4000 [--budget 2000] --limit 10 \\
      [--outcome error:timeout] [--trace amb-…] [--images skip|drop] [--include-directed] [--no-baseline] \\
      [--out /tmp/replay.jsonl]
  每次請求印一行，最後照版本彙整；`--out` 另存 JSON Lines。

規則：
- 只重送每一輪的第一次請求（判斷要不要查、或直接決定開不開口的那次）；叫了工具只記叫了什麼，不真的去查。
- 紀錄檔沒存圖，只有 user 段 <image_instruction> 那段說明（附了幾張、誰貼的）。帶圖的輪次預設略過（skip）；
  drop＝拿掉那段說明、不附圖照送，只能當「同一段對話沒附圖」的參考，不是原本的條件。逾時集中在帶圖的輪次，要比圖的條件
  得在當時就把圖留下來。
- 預設只挑自發的輪次（預算只給自發）；`--include-directed` 連被點名、接續一起，上限與時限照同一組參數。紀錄分不出
  被點名與接續，這些輪次一律照被點名判讀（不照思考判 [PASS]）。
- 每一輪的幾個版本輪流換先後：同一份提示詞第二次送會吃到快取，秒數之外另印讀提示詞花的毫秒數。
- 上限（`--max-tokens`）與時限（`--timeout`）預設照現在的自發插話；撞到上限、逾時都記成結果，不重答。
- 維護時段（04:00～07:30）不送；送到一半進了維護時段就停。log 只印到畫面，不寫 bot 的任何 log 檔（`llm_anomaly.log` 也不寫）。
- 預算用完時插的那句話照 `LLMServiceSettings.reasoning_budget_message`；要比別的寫法，執行時設環境變數
  `REASONING_BUDGET_MESSAGE`。

例外與決策：後端沒有分開回思考用了幾個 token，印思考字數與整段輸出的 token 數。外文字只抓回答裡、提示詞沒出現過的拉丁字母詞
與假名、韓文、西里爾字母；「先寫中文稿」看回答開頭的幾個中文字有沒有先出現在思考裡，都是粗略的判斷。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from utils.logger_config import configure_logging

# 先換掉 log 的去向再 import 其他模組：import 期間記的 log 也不進 bot 的檔
configure_logging(force=True, root_handlers=["console"])

from llm.ambient import ambient_search  # noqa: E402
from llm.ambient.ambient_reply import _judge, _split_line_choice  # noqa: E402
from llm.client.http_client import LlmTimeoutError  # noqa: E402
from llm.client.tool_calls import call_name_and_arguments  # noqa: E402
from llm.retrievers.chat_search import ONE_CHANNEL_TOOL  # noqa: E402
from scripts.probe_reasoning_budget import UsageLines, usage_fields  # noqa: E402
from services.llm_service import LLMAPIError, LLMService, collect_reasoning, thought_cut_by_budget  # noqa: E402
from sys_settings import switches  # noqa: E402
from sys_settings.llm_settings import AmbientChatSettings  # noqa: E402
from sys_settings.time_settings import APP_TZ, in_maintenance  # noqa: E402

_SETTINGS = AmbientChatSettings()

_RECORD = re.compile(
    r"^=+ AMBIENT trace=(?P<trace>\S+) outcome=(?P<outcome>\S+) =+\n(?P<body>.*?)\n---- thinking ----\n"
    r"(?P<thinking>.*?)\n---- reply ----\n(?P<reply>.*?)\n=+ END =+$", re.S | re.M)
#: 自發輪的最新訊息是這句中性的提示（`ambient_reply._frame_latest`）；被點名的是對方的話、帶 from
_SPONTANEOUS = "<latest_user_message>\n（以上是你在群裡旁觀到的最新對話"
_IMAGES = re.compile(r"\n<image_instruction>\n.*?\n</image_instruction>\n", re.S)
#: system 段有插話的查詢規則，就是那一輪有宣告查詢工具
_SEARCH_RULES = "【插話時的查詢規則】"
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'’\-]+")
#: 假名、韓文、西里爾字母
_OTHER_SCRIPTS = re.compile(r"[\u3040-\u30ff\uac00-\ud7af\u0400-\u04ff]")
_HAN = re.compile(r"[\u4e00-\u9fff]")


@dataclass
class Round:
    trace: str
    outcome: str
    system: str
    user: str
    spontaneous: bool
    images: bool
    tools: bool
    chat_tool: bool
    thinking_chars: int


@dataclass
class Run:
    trace: str
    variant: str
    seconds: float
    result: str
    output_tokens: Optional[int]
    prompt_ms: Optional[str]
    tok_s: Optional[str]
    thinking_chars: int
    budget_cut: bool
    foreign: list[str]
    chinese_draft: Optional[bool]
    reply: str


def read_rounds(paths: list[Path]) -> list[Round]:
    """紀錄檔裡的輪次，新的在前。prompt 紀錄的寫法見 `prompt_builder.build_prompt_bundle`：<system> 之後到 <user_message>
    是 system 那則的全文，之後是 user 那則（工具輪的紀錄另接在 <tool_rounds>，不是送出去的內容）。"""
    rounds: list[Round] = []
    for path in paths:
        if not path.exists():
            continue
        for match in _RECORD.finditer(path.read_text(encoding="utf-8", errors="replace")):
            body = match["body"]
            if not body.startswith("<system>\n") or "\n<user_message>\n" not in body:
                continue
            system, user = body.removeprefix("<system>\n").split("\n<user_message>\n", 1)
            user = user.split("\n<tool_rounds>\n", 1)[0]
            rounds.append(Round(
                trace=match["trace"], outcome=match["outcome"], system=system, user=user,
                spontaneous=_SPONTANEOUS in user, images=bool(_IMAGES.search(user)),
                tools=_SEARCH_RULES in system, chat_tool=ambient_search.CHAT_RULES_HEADING in system,
                thinking_chars=0 if match["thinking"] == "(無)" else len(match["thinking"])))
    return rounds[::-1]


def default_paths() -> list[Path]:
    base = Path(_SETTINGS.debug_prompt_log_path)
    return [base.with_name(f"{base.name}.{n}") for n in (3, 2, 1)] + [base]


async def tool_declarations(chat: bool) -> list[dict[str, Any]]:
    """照現在的授權表與開關宣告插話的查詢工具；紀錄裡沒有聊天紀錄搜尋的規則就不宣告它。只拿宣告，不查。"""
    async def no_names() -> frozenset[str]:
        return frozenset()

    tools = await ambient_search.prepare("重播", now=lambda: datetime.now(APP_TZ), names=no_names,
                                         trace_id="replay", chat=lambda: None)
    declared = list(tools.tools) if tools is not None else []
    chat_name = ONE_CHANNEL_TOOL["function"]["name"]
    return declared if chat else [tool for tool in declared if (tool.get("function") or {}).get("name") != chat_name]


def foreign_words(reply: str, context: str) -> list[str]:
    seen = context.lower()
    words = [word for word in _LATIN_WORD.findall(reply) if word.lower() not in seen and word.lower() != "pass"]
    return words + _OTHER_SCRIPTS.findall(reply)


def chinese_draft(reply: str, thought: str) -> Optional[bool]:
    """回答開頭的六個中文字有沒有先出現在思考裡；回答沒有中文字回 None。"""
    head = "".join(_HAN.findall(reply))[:6]
    return None if not head else head in "".join(_HAN.findall(thought))


#: `ambient_reply._judge` 不送的原因 → 結果欄的寫法
_QUIET = {"thought": "pass(照思考)", "tool_text": "pass(工具呼叫原文)", "truncated": "pass(被截斷)",
          "redraft": "pass(寫了兩版)", "insult_mention": "pass(夾著 [INSULT])", "bracket_only": "pass(只有括號標記)"}


def judge(content: str, thought: str, *, spontaneous: bool) -> tuple[str, str]:
    """跟插話一樣判讀（`ambient_reply._judge`）：(結果, 要講的話)。結果是 pass、pass(原因)、insult、reply。
    被點名與接續分不出來，不是自發的一律照被點名判。"""
    raw = content.strip()
    _choice, _preamble, said = _split_line_choice(raw)
    outcome, quiet = _judge(raw, said, thought, error_kind=None, directed=not spontaneous, followup=False)
    return _QUIET.get(quiet, outcome), said


async def replay(llm: LLMService, model: str, item: Round, user: str, budget: Optional[int],
                 declared: list[dict[str, Any]], args: argparse.Namespace, usage: UsageLines) -> Run:
    variant = f"budget={budget}" if budget is not None else "no-budget"
    before = len(usage.lines)
    started = time.monotonic()
    content, result, thought = "", "", ""
    with collect_reasoning() as thoughts:
        try:
            answer = await llm.chat_with_tools(
                model=model, messages=[{"role": "system", "content": item.system}, {"role": "user", "content": user}],
                tools=declared or None, reasoning_effort=switches.ambient_reasoning_effort(),
                max_tokens=args.max_tokens, timeout=args.timeout, trace_id=f"replay-{item.trace}-{variant}",
                reasoning_budget=budget)
        except LlmTimeoutError:
            result = "timeout"
        except LLMAPIError as exc:
            result = exc.kind or "error"
        except Exception as exc:  # 邊界：一次請求失敗照實記下，換下一個
            result = f"error:{type(exc).__name__}"
        else:
            if answer.tool_calls:
                result = "tool:" + ",".join(call_name_and_arguments(call)[0] for call in answer.tool_calls)
            elif answer.finish_reason == "length":
                result = "length(寫到一半)"
            content = answer.content
        thought = thoughts[-1] if thoughts else ""
    seconds = time.monotonic() - started
    said = ""
    if not result:
        result, said = judge(content, thought, spontaneous=item.spontaneous)
    fields = usage_fields(usage.lines[-1]) if len(usage.lines) > before else {}
    output = fields.get("output")
    return Run(trace=item.trace, variant=variant, seconds=round(seconds, 1), result=result,
               output_tokens=int(output) if output and output.isdigit() else None,
               prompt_ms=fields.get("prompt_ms"), tok_s=fields.get("tok_s"), thinking_chars=len(thought),
               budget_cut=thought_cut_by_budget(thought),
               foreign=foreign_words(said, item.system + item.user) if result == "reply" else [],
               chinese_draft=chinese_draft(said, thought) if result == "reply" else None, reply=content.strip()[:200])


def summarize(runs: list[Run]) -> None:
    print("\n== 彙整 ==")
    for variant in sorted({run.variant for run in runs}):
        group = [run for run in runs if run.variant == variant]
        replies = [run for run in group if run.result == "reply"]
        drafts = [run.chinese_draft for run in replies if run.chinese_draft is not None]
        tokens = [run.output_tokens for run in group if run.output_tokens is not None]
        print(f"{variant}：{len(group)} 次｜秒數中位 {statistics.median(run.seconds for run in group):.1f}"
              f"｜輸出 token 中位 {statistics.median(tokens) if tokens else '-'}"
              f"｜逾時 {sum(run.result == 'timeout' for run in group)}"
              f"｜撞上限 {sum(run.result.startswith('length') for run in group)}"
              f"｜預算切到 {sum(run.budget_cut for run in group)}"
              f"｜開口 {len(replies)}｜不開口 {sum(run.result.startswith('pass') for run in group)}"
              f"｜叫工具 {sum(run.result.startswith('tool:') for run in group)}"
              f"｜夾外文字 {sum(bool(run.foreign) for run in replies)}"
              f"｜先寫中文稿 {sum(drafts)}/{len(drafts)}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true", help="只列出挑到的輪次，不送")
    parser.add_argument("--budget", type=int, action="append", default=[], help="思考預算（token），可給好幾個")
    parser.add_argument("--limit", type=int, help="最多幾輪（新的先）；送的時候沒給是 1，只列出時沒給是全部")
    parser.add_argument("--outcome", help="只挑這種結果的輪次（開頭比對，例：error:timeout、pass、reply）")
    parser.add_argument("--trace", action="append", default=[], help="只挑這幾輪")
    parser.add_argument("--images", choices=("skip", "drop"), default="skip", help="帶圖的輪次：略過，或拿掉圖的說明照送")
    parser.add_argument("--include-directed", action="store_true", help="連被點名、接續的輪次一起")
    parser.add_argument("--timeout", type=int, default=int(_SETTINGS.pass_timeout_seconds))
    parser.add_argument("--max-tokens", type=int, default=_SETTINGS.spontaneous_max_tokens)
    parser.add_argument("--out", type=Path, help="另存每次請求的結果（JSON Lines）")
    parser.add_argument("--no-baseline", action="store_true",
                        help="不送不帶預算的那版（拿紀錄裡當時的結果當對照，省一半時間）")
    parser.add_argument("--files", type=Path, nargs="*", help="紀錄檔（預設 bot 的 ambient_prompt.txt 與 .1～.3）")
    args = parser.parse_args()
    if any(budget <= 0 for budget in args.budget):
        parser.error("--budget 要是正整數")

    rounds = [item for item in read_rounds(args.files or default_paths())
              if (item.spontaneous or args.include_directed)
              and (not args.outcome or item.outcome.startswith(args.outcome))
              and (not args.trace or item.trace in args.trace)
              and (args.images == "drop" or not item.images)]
    sending = bool(args.budget) and not args.list
    rounds = rounds[:args.limit if args.limit is not None else (1 if sending else None)]
    if not sending:
        for item in rounds:
            print(f"{item.trace} {item.outcome} 自發={item.spontaneous} 帶圖={item.images} 工具={item.tools}"
                  f" 當時思考 {item.thinking_chars} 字 提示詞 {len(item.system) + len(item.user)} 字")
        if not args.list:
            print("沒給 --budget，只列出輪次。")
        return 0

    if in_maintenance(datetime.now(APP_TZ)):
        print("現在是維護時段（04:00～07:30），不送。")
        return 1
    usage = UsageLines()
    logging.getLogger("services.llm_service").addHandler(usage)
    llm = LLMService()
    model = llm.resolve_request_model()
    if llm.resolve_ambient_model() != model:
        print(f"注意：插話模型 {llm.resolve_ambient_model()} 不是主模型，照規定只送主模型 {model}")
    print(f"主模型 {model}；強度 {switches.ambient_reasoning_effort() or '照設定檔'}；上限 {args.max_tokens}；"
          f"時限 {args.timeout} 秒；版本：{'' if args.no_baseline else '不帶預算、'}"
          f"{'、'.join(f'預算 {b}' for b in args.budget)}；{len(rounds)} 輪")
    declared_cache: dict[bool, list[dict[str, Any]]] = {}
    runs: list[Run] = []
    out = args.out.open("a", encoding="utf-8") if args.out else None
    try:
        for index, item in enumerate(rounds):
            user = _IMAGES.sub("\n", item.user) if item.images else item.user
            declared: list[dict[str, Any]] = []
            if item.tools:
                if item.chat_tool not in declared_cache:
                    declared_cache[item.chat_tool] = await tool_declarations(item.chat_tool)
                declared = declared_cache[item.chat_tool]
                if not declared:
                    print(f"{item.trace}：現在的開關沒宣告查詢工具，這輪不帶工具送")
            variants: list[Optional[int]] = [*([] if args.no_baseline else [None]), *args.budget]
            for budget in variants if index % 2 == 0 else variants[::-1]:
                if in_maintenance(datetime.now(APP_TZ)):
                    print("進了維護時段（04:00～07:30），停。")
                    return 1
                run = await replay(llm, model, item, user, budget, declared, args, usage)
                runs.append(run)
                print(f"{run.trace} {run.variant}：{run.seconds}s {run.result} 輸出={run.output_tokens} "
                      f"讀提示詞={run.prompt_ms}ms tok/s={run.tok_s} 思考={run.thinking_chars}字 預算切到={run.budget_cut} "
                      f"外文字={run.foreign} 中文稿={run.chinese_draft} 原本={item.outcome} 回答={run.reply[:60]!r}",
                      flush=True)
                if out is not None:
                    out.write(json.dumps({**asdict(run), "original": item.outcome, "images_dropped": item.images},
                                         ensure_ascii=False) + "\n")
                    out.flush()
    finally:
        if out is not None:
            out.close()
    if runs:
        summarize(runs)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
