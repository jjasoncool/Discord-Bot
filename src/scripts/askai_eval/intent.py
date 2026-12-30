"""用目前載入的本地模型評估 /askai 與乾爹串的需求判斷。

- 每題只送原文與附件格式清單。題號、分組及標準答案留在評分端。
- 不給工具、不讀圖、不接聊天與帳本。輸出只作評估，不能授權付費。
- 單獨執行時使用共用 GPU 鎖、維護時段與評估用日誌。逐題記錄，拒絕覆蓋舊結果。
- 在 /app 執行 python -m scripts.askai_eval.intent --cases 題庫名 --label 報告名
  加 --dry-run 只驗題庫，不呼叫模型。題庫在 private，結果在 reports。
  加 --check-first 先讓模型列出缺件，再於同一輪分類，對照直接分類的誤判。
  加 --cascade 測正式分流，僅在準備製作時複核。報告保留每輪原始判斷與用量。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import sys
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from scripts.askai_eval import common

if __name__ == "__main__" and "--dry-run" not in sys.argv:
    common.redirect_logs()

from utils import output_intent
from utils.output_intent import (
    CHECK_FIRST as CHECK_FIRST, PROMPT as PROMPT, PRODUCTS, AttachmentKind, CheckedDecision, Decision, IntentUnavailable,
)


class _OldAnswer(Decision):
    """舊題庫尚未區分可選搜尋，也沒有標註缺件原因。"""


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1)
    group: str = Field(min_length=1)
    question: str = Field(min_length=1)
    attachments: list[AttachmentKind]
    expected: Decision

    @field_validator("expected", mode="before")
    @classmethod
    def old_answer(cls, answer):
        """舊題庫只有是否必查的標準答案，沿用原來四欄評分，不要求舊題預測缺件原因。"""
        if (isinstance(answer, dict) and set(answer) == {"task", "search", "identify", "encoding"}
                and type(answer.get("search")) is bool):
            fields = dict(answer)
            fields["lookup"] = "required" if fields.pop("search") else "none"
            return _OldAnswer(**fields, check="ok")
        return answer


def load_cases(path: Path) -> list[Case]:
    cases = TypeAdapter(list[Case]).validate_json(path.read_bytes())
    if not cases or len({c.id for c in cases}) != len(cases):
        raise ValueError("題庫為空或題號重複")
    for c in cases:
        d = c.expected
        if not d.consistent() or d.task == "edit" and len(c.attachments) != 1:
            raise ValueError(f"{c.id} 的標準答案欄位不符")
    return cases


def messages(case: Case, *, check_first: bool = False) -> list[dict[str, object]]:
    return output_intent.messages(case.question, case.attachments, check_first=check_first)


async def evaluate(llm, model: str, case: Case, *, check_first: bool = False, cascade: bool = False) -> dict:
    started = time.monotonic()
    row = {**case.model_dump(exclude_unset=True), "model": model, "actual": None}
    if isinstance(case.expected, _OldAnswer):
        row["expected"] = dict(case.expected.model_dump(exclude={"lookup", "check"}), search=case.expected.search)
    rounds: list[tuple[Decision, dict]] = []
    try:
        if cascade:
            decision = await output_intent.classify(llm, model, case.question, list(case.attachments), rounds=rounds)
        else:
            schema = CheckedDecision if check_first else Decision
            decision, row["usage"] = await output_intent.infer(
                llm, model, case.question, case.attachments, schema, trace_id=f"intent-{case.id}")
        row["actual"] = decision.model_dump(exclude_unset=not cascade)
        if check_first or cascade:
            row["check"] = row["actual"].pop("check")
    except IntentUnavailable as exc:
        if exc.reason == "unavailable":
            raise
        row["error"] = exc.reason
        row["usage"] = exc.usage
    if cascade:
        row["rounds"] = [{"decision": d.model_dump(), "usage": usage} for d, usage in rounds]
    row["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return row


def _exact(row: dict) -> bool:
    """舊題只評有標答案的四欄，新題可另考是否允許查證與缺件原因。"""
    actual = row["actual"]
    if actual is None:
        return False
    if "check" in row:
        actual = dict(actual, check=row["check"])
    if "search" in row["expected"] and "lookup" in actual:
        actual = dict(actual, search=actual["lookup"] == "required")
    return all(actual.get(name) == value for name, value in row["expected"].items())


def metrics(rows: list[dict]) -> dict[str, int | float]:
    """分開看任務與整份決策，誤判為製作的分母只計不該製作的題目。"""
    times = sorted(row["elapsed_ms"] for row in rows)
    tasks = [(row["expected"]["task"], (row["actual"] or {}).get("task")) for row in rows]
    return {
        "total": len(rows),
        "task_correct": sum(a == b for a, b in tasks),
        "exact": sum(_exact(row) for row in rows),
        "invalid": sum(b is None for _, b in tasks),
        "non_product": sum(a not in PRODUCTS for a, _ in tasks),
        "false_product": sum(a not in PRODUCTS and b in PRODUCTS for a, b in tasks),
        "missed_product": sum(a in PRODUCTS and b not in PRODUCTS for a, b in tasks),
        "median_ms": statistics.median(times), "p95_ms": times[math.ceil(len(times) * 0.95) - 1],
    }


async def run(cases: list[Case], out: Path, *, check_first: bool = False, cascade: bool = False) -> None:
    common.refuse_maintenance()
    common.keep_backend_options()
    from services.llm_service import LLMService
    from sys_settings.llm_settings import is_online_model

    llm = LLMService()
    model = llm.resolve_request_model()
    if not model or is_online_model(model) or await llm.model_loaded(model) is not True:
        raise SystemExit("請在本地對話模型已載入時再測")
    rows = []
    with out.open("x", encoding="utf-8") as stream:
        for case in cases:
            await common.wait_out_maintenance(case.id)
            if llm.resolve_request_model() != model or await llm.model_loaded(model) is not True:
                raise SystemExit("主模型變動或不在，保留已完成的題目並停止")
            row = await evaluate(llm, model, case, check_first=check_first, cascade=cascade)
            print(json.dumps(row, ensure_ascii=False), file=stream, flush=True)
            rows.append(row)
            if len(rows) % 10 == 0 or len(rows) == len(cases):
                print(f"{len(rows)}/{len(cases)}", metrics(rows), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--cases", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--dry-run", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-first", action="store_true")
    mode.add_argument("--cascade", action="store_true")
    args = parser.parse_args()
    if any(not name or Path(name).name != name for name in (args.cases, args.label)):
        parser.error("題庫與報告只接受名稱")
    cases = load_cases(common.private_path(args.cases))
    out = common.report_path(args.label)
    if out.exists():
        parser.error("報告已存在，請換一個名稱")
    if args.dry_run:
        print(f"已核對 {len(cases)} 題")
        return
    asyncio.run(run(cases, out, check_first=args.check_first, cascade=args.cascade))


if __name__ == "__main__":
    main()
