"""固定證據的回答評分：把問題與凍結的證據交給正式模型、要它照固定 JSON 回答，
再由 `services/search/eval/answer_eval.py` 照寫死的規則逐欄判對錯。量的是照證據取事實、守格式、
該拒答時拒答，不等於 /askai 平常的回答品質（這裡沒有人設、工具、聊天紀錄）。

守的底線：
  - 先驗評分器：對照答案自動判的要和人工標的一樣，有一筆不一樣或一筆都沒有就停、不問模型也不寫檔
  - 每題只問一次；逾時或出錯只記在那一題，算進分母、不算通過
  - 同名的經過檔或報告已經在就停、不覆寫，而且在問模型之前擋
  - 報告不放證據與問題原文，但模型的答案出自證據：進版控之前要看過 results 的 parsed 與 reason

單元測試 `test_search_answer_eval.py` 把問模型的類別換成替身、走完整的 `main`。

執行（容器內；會叫主模型、排顯示卡的鎖，避開 04:00～07:30 維護時段）：
    docker exec -w /app discord-bot python -m test.integration.it_askai_answer_eval --label 名稱
    docker exec -w /app discord-bot python -m test.integration.it_askai_answer_eval --score-only services/search/eval/private/<檔名>-回答經過.jsonl
"""
import argparse
import asyncio
import hashlib
import json
import math
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, TextIO

from llm.client.http_client import LlmTimeoutError
from services.llm_service import LLMService
from services.search.eval import answer_eval
from services.search.eval.answer_eval import (
    CONFIRMED,
    LABELLED_ANSWERS,
    VERDICTS,
    build_answer_report,
    build_messages,
    check_grader,
    load_labelled,
    prompt_sha256,
)
from services.search.eval.evaluate import EVAL_DIR
from sys_settings.llm_settings import load_llm_runtime_config
from sys_settings.paths import APP_ROOT
from sys_settings.time_settings import APP_TZ

PRIVATE_DIR = EVAL_DIR / "private"
REPORT_DIR = EVAL_DIR / "reports"
DEFAULT_CASES = PRIVATE_DIR / "answer_cases.json"

#: 固定的低溫：同一題重跑要盡量得到同一個回答；記進報告
TEMPERATURE = 0.0

EXIT_OK, EXIT_GRADER, EXIT_FILES = 0, 1, 2

_TRACE_SUFFIX = "-回答經過.jsonl"
_REPORT_SUFFIX = "-回答.json"
_RESCORE_SUFFIX = "-回答-重算.json"
_THINK = {"on": True, "off": False, "default": None}
#: 報告 settings 的欄位；除了 finished 都記在經過檔第一行
_SETTINGS = ("model", "think", "think_used", "reasoning_effort", "top_p", "temperature", "timeout", "limit",
             "cases_file", "cases_sha256", "prompt_sha256", "started", "finished")
_MODE_NOTE = "這是結構化測試模式：量的是模型照證據取事實、守格式、該拒答時拒答，不等於 /askai 平常自由文字回答的品質。"
_PUBLIC_NOTE = "報告會進版控：commit 前看過 results 的 parsed 與 reason，裡面有模型寫的答案（答案出自證據，字串已截短）。"


def _now() -> datetime:
    return datetime.now(APP_TZ)


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _git_commit(repo: Optional[Path] = None) -> Optional[str]:
    """repo 的 HEAD 指到哪個 commit；看不到 .git、讀不出來回 None（不猜）。預設看程式根目錄的上一層。"""
    git = (repo if repo is not None else APP_ROOT.parent) / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            head = (git / head.split(":", 1)[1].strip()).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return head or None


def load_cases(path: Path) -> tuple[list[Any], str]:
    """題目檔 `{"cases": [...]}` →（題目, 檔案的 sha256）；讀的和算指紋的是同一份內容。"""
    raw = Path(path).read_bytes()
    data = json.loads(raw.decode("utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list):
        raise ValueError('題目檔要是 {"cases": [...]}')
    return cases, hashlib.sha256(raw).hexdigest()


def load_trace(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """經過檔 →（第一行記的怎麼問的，沒有就是空的；每題的紀錄）。同一題的紀錄都留著，重複的由報告列出來。"""
    run: dict[str, Any] = {}
    records: list[dict[str, Any]] = []
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            raise ValueError(f"第 {number} 行不是 JSON") from None
        if isinstance(row, dict) and isinstance(row.get("case_id"), str):
            records.append(row)
        elif isinstance(row, dict) and isinstance(row.get("run"), dict):
            run = row["run"]
        else:
            raise ValueError(f"第 {number} 行不是一題的紀錄，也不是開頭記怎麼問的那一行")
    return run, records


def verify_grader() -> Optional[dict[str, Any]]:
    """標好的對照答案逐筆評分。每一筆都和人工標的一樣才回摘要（不含逐筆；另記標記是誰給的各幾筆、對照答案的
    指紋）；有不一樣的、一筆都沒有、跑不起來，印出來、回 None：呼叫端不該往下跑。"""
    try:
        labelled = load_labelled()
        check = check_grader(labelled)
        label_by = Counter(str(item.get("label_by")) for item in labelled["answers"] if isinstance(item, dict))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"評分器驗證跑不起來（{type(exc).__name__}: {exc}），不往下跑")
        return None
    # 還沒有人確認的標記要講出來：不講的話，讀的人會以為每一筆都是人工的標準答案
    unconfirmed = check["total"] - label_by.get(CONFIRMED, 0)
    print(f"評分器驗證：對照答案 {check['total']} 筆、一致 {check['agree']} 筆；"
          f"已知壞的 {check['known_bad']} 筆裡被放行 {check['bad_passed']} 筆；"
          f"已知好的 {check['known_good']} 筆裡被誤殺 {check['good_failed']} 筆"
          + (f"；其中 {unconfirmed} 筆的標記還沒有人確認" if unconfirmed else ""))
    if not check["total"]:
        print("沒有對照答案可以驗，不往下跑")
        return None
    if check["disagreements"]:
        wrong = set(check["disagreements"])
        for name, label, auto in check["checked"]:
            if name in wrong:
                print(f"  {name}：人工標 {label}、自動判 {auto}")
        print("評分器和人工標的不一致，不往下跑：先修評分器或對照答案")
        return None
    summary = {key: value for key, value in check.items() if key != "checked"}
    summary["label_by"] = dict(sorted(label_by.items()))
    summary["labelled_sha256"] = _sha256(LABELLED_ANSWERS)
    return summary


def _reasoning_effort(service: LLMService) -> Optional[str]:
    """設定檔頂層的思考強度；沒設、讀不到都是 None（不送，由模型的模板決定）。"""
    try:
        return load_llm_runtime_config(service.settings.llm_runtime_model_path).reasoning_effort
    except RuntimeError:
        return None


def _failure(exc: BaseException) -> str:
    """錯誤種類與訊息前段；只寫進經過檔。"""
    kind = getattr(exc, "kind", None)
    return f"{type(exc).__name__}{f'[{kind}]' if kind else ''}: {str(exc)[:300]}"


async def ask_one(service: LLMService, case: dict[str, Any], asking: dict[str, Any], limit: float) -> dict[str, Any]:
    """問一題、只呼叫一次模型服務 → 那一題的紀錄。`asking` 是每題都一樣的那一組（模型、思考開關與強度、top_p）。
    逾時、出錯都記在紀錄裡，不往外丟。"""
    record: dict[str, Any] = {"case_id": case["case_id"], "status": "ok", "output": "", "elapsed_s": 0.0, "error": None}
    try:
        messages = build_messages(case)
    except ValueError as exc:
        record.update(status="error", error=f"組不出提示：{exc}")
        return record
    started = time.monotonic()
    try:
        # 外面那層時限連排顯示卡、確認載入都算；請求自己的時限給同一個值，沒給的話它用服務的預設值
        record["output"] = await asyncio.wait_for(
            service.chat_raw(messages=messages, temperature=TEMPERATURE, timeout=math.ceil(limit),
                             trace_id=f"answer-eval-{case['case_id']}", self_heal=False, **asking),
            limit)
    except (asyncio.TimeoutError, LlmTimeoutError) as exc:
        record.update(status="timeout", error=_failure(exc))
    except Exception as exc:  # 邊界：一題是一次對外請求，出什麼錯都只記在這一題，後面的題照問
        record.update(status="error", error=_failure(exc))
    record["elapsed_s"] = round(time.monotonic() - started, 1)
    return record


def _write_line(trace: TextIO, row: dict[str, Any]) -> None:
    trace.write(json.dumps(row, ensure_ascii=False) + "\n")
    trace.flush()


async def ask_all(cases: list[dict[str, Any]], trace_path: Path, run: dict[str, Any], *, think: Optional[bool],
                  limit: float) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """照順序問完每一題，邊問邊寫經過檔 →（這次怎麼問的，每題的紀錄）。"""
    service = LLMService()
    # 開跑前取一次、每題明確送同一組：跑到一半設定檔被改，報告記的還是每一題實際用的
    asking = {"model": service.resolve_request_model(), "think": service.resolve_request_think(think),
              "reasoning_effort": _reasoning_effort(service), "top_p": service.settings.default_top_p}
    run = {**run, "model": asking["model"], "think_used": asking["think"],
           "reasoning_effort": asking["reasoning_effort"], "top_p": asking["top_p"]}
    records: list[dict[str, Any]] = []
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    # 獨立行程、一題才寫一行：直接寫檔，不必丟執行緒。"x"：同名的檔已經在就開不了。
    # 輸出裡落單的代理字元寫不進 UTF-8：改寫成跳脫的樣子，不讓一題的怪字中斷整趟
    with trace_path.open("x", encoding="utf-8", errors="backslashreplace") as trace:
        _write_line(trace, {"run": run})
        for position, case in enumerate(cases, 1):
            record = await ask_one(service, case, asking, limit)
            _write_line(trace, record)
            records.append(record)
            print(f"[{position}/{len(cases)}] {record['case_id']} {record['elapsed_s']:>6.1f} 秒  {record['status']}",
                  flush=True)
    return run, records


def _paper_problem(cases: list[Any]) -> Optional[str]:
    """題目對不對得上紀錄（題號有缺、重複）；沒問題回 None。"""
    if not cases:
        return "沒有題目可以問"
    try:
        build_answer_report(cases, [])
    except ValueError as exc:
        return str(exc)
    return None


def _taken(what_to_do: str, *paths: Path) -> Optional[str]:
    names = "、".join(str(path) for path in paths if path.exists())
    return f"同名的檔已經在，不覆寫：{names}（{what_to_do}）" if names else None


def _grading(when: datetime, cases_path: Path, cases_sha: str, limit: Optional[int], grader: dict[str, Any],
             run: dict[str, Any]) -> dict[str, Any]:
    """這次怎麼評的。`grader` 是開跑前取好的那幾樣（評分程式的指紋、commit、驗評分器的摘要）；`run` 是這些回答
    怎麼問出來的：拿它記的題目檔指紋和現在這一份比。"""
    asked_with = run.get("cases_sha256")
    return {
        "when": when.isoformat(), "cases_file": cases_path.name, "cases_sha256": cases_sha,
        # 重算時題目檔可能改過：只改預期值是正常的，改了問題或證據的話舊回答對不上
        "cases_changed": None if asked_with is None else asked_with != cases_sha,
        "limit": limit, **grader,
    }


def _report(mode: str, trace_path: Path, run: dict[str, Any], finished: Optional[datetime], grading: dict[str, Any],
            cases: list[dict[str, Any]], records: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "label": run.get("label"), "mode": mode, "note": _MODE_NOTE, "trace_file": trace_path.name,
        "settings": {**{field: run.get(field) for field in _SETTINGS},
                     "finished": finished.isoformat() if finished is not None else None},
        "grading": grading,
        **build_answer_report(cases, records),
    }


def _print_summary(report: dict[str, Any]) -> None:
    s = report["summary"]
    print("=" * 70)
    print(f"應測 {s['expected']} 題、有紀錄 {s['recorded']} 題")
    print(f"缺 {len(s['missing'])} 題：{'、'.join(s['missing'])}" if s["missing"] else "缺題：沒有")
    print(f"沒答完 {len(s['not_answered'])} 題（逾時或出錯，算進分母、不算通過）：{'、'.join(s['not_answered'])}"
          if s["not_answered"] else "沒答完：沒有")
    if s["duplicates"]:
        print(f"同一題不只一筆紀錄（用最後一筆）：{'、'.join(s['duplicates'])}")
    if s["unknown"]:
        print(f"紀錄裡不在題目上的：{'、'.join(s['unknown'])}")
    print("判定：" + "、".join(f"{verdict} {s[verdict]}" for verdict in VERDICTS))
    failed = "、".join(f"{name} {count}" for name, count in s["failed_criteria"].items() if count)
    if failed:
        print(f"沒過的項目（題數）：{failed}")
    passed = s["confirmed_pass"]
    print(f"確認通過 {passed[0]}/{passed[1]}" if passed else "確認通過：沒有題目")
    if report["grading"]["cases_changed"]:
        print("題目檔和問模型的時候不一樣：只改預期值是正常的；改了問題或證據的話，舊回答對不上新題目")


def _finish(report: dict[str, Any], report_path: Path, trace_path: Path) -> int:
    # 先整份組好再開檔：組不出來的話不留半個檔擋住之後的重算
    try:
        text = json.dumps(report, ensure_ascii=False, indent=1, allow_nan=False)
    except ValueError as exc:
        print(f"報告寫不成標準的 JSON（{exc}）：經過檔裡有 NaN 或無限大，先看 {trace_path}")
        return EXIT_FILES
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("xb") as fh:
        # 答案裡落單的代理字元寫成跳脫的樣子（讀回來還是同一個字）
        fh.write(text.encode("utf-8", errors="backslashreplace"))
    _print_summary(report)
    print(f"經過（不進 git）：{trace_path}")
    print(f"報告：{report_path}")
    print(_PUBLIC_NOTE)
    print(_MODE_NOTE)
    return EXIT_OK


def _run(args: argparse.Namespace, cases: list[Any], cases_sha: str, grader: dict[str, Any]) -> int:
    if args.limit is not None:
        cases = cases[:args.limit]
    started = _now()
    stem = f"{started:%Y%m%d-%H%M}-{args.label}"
    trace_path, report_path = PRIVATE_DIR / f"{stem}{_TRACE_SUFFIX}", REPORT_DIR / f"{stem}{_REPORT_SUFFIX}"
    problem = _paper_problem(cases) or _taken("換一個 --label，或把舊的移開", trace_path, report_path)
    if problem:
        print(problem)
        return EXIT_FILES
    run = {"label": args.label, "think": args.think, "temperature": TEMPERATURE, "timeout": args.question_timeout,
           "limit": args.limit, "cases_file": args.cases.name, "cases_sha256": cases_sha,
           "prompt_sha256": prompt_sha256(), "started": started.isoformat()}
    run, records = asyncio.run(ask_all(cases, trace_path, run, think=_THINK[args.think], limit=args.question_timeout))
    finished = _now()
    grading = _grading(finished, args.cases, cases_sha, args.limit, grader, run)
    return _finish(_report("run", trace_path, run, finished, grading, cases, records), report_path, trace_path)


def _rescore(args: argparse.Namespace, cases: list[Any], cases_sha: str, grader: dict[str, Any]) -> int:
    trace_path: Path = args.score_only
    try:
        run, records = load_trace(trace_path)
    except (OSError, ValueError) as exc:
        print(f"經過檔讀不了：{trace_path}（{exc}）")
        return EXIT_FILES
    # 沒另外指定時，考的是當時問的那幾題：試跑的經過檔不會被算成缺了後面的題
    limit = args.limit if args.limit is not None else run.get("limit")
    if isinstance(limit, int) and not isinstance(limit, bool):
        cases = cases[:limit]
    else:
        limit = None
    name = trace_path.name
    stem = name.removesuffix(_TRACE_SUFFIX) if name.endswith(_TRACE_SUFFIX) else trace_path.stem
    report_path = REPORT_DIR / f"{stem}{_RESCORE_SUFFIX}"
    problem = _paper_problem(cases) or _taken("重算的檔名跟著經過檔、不看 --label：把舊的移開再重算", report_path)
    if problem:
        print(problem)
        return EXIT_FILES
    print(f"重新評分（不問模型）：{trace_path}")
    grading = _grading(_now(), args.cases, cases_sha, limit, grader, run)
    return _finish(_report("rescore", trace_path, run, None, grading, cases, records), report_path, trace_path)


def _count(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("不能是負的")
    return value


def _seconds(text: str) -> float:
    value = float(text)
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("要大於 0")
    return value


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="固定證據回答評分：問模型、照寫死的規則逐欄判（結構化測試模式）")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES, help='題目檔 {"cases": [...]}')
    parser.add_argument("--label", default="回答評分", help="這次的名稱，會寫進報告與檔名（--score-only 時跟著經過檔）")
    parser.add_argument("--limit", type=_count, default=None, help="只問題目檔的前幾題（試跑用）")
    parser.add_argument("--question-timeout", type=_seconds, default=120.0,
                        help="一題最多等幾秒，超過就中止這一題、記成逾時")
    parser.add_argument("--think", choices=sorted(_THINK), default="default", help="思考開關；default＝不指定，照設定檔")
    parser.add_argument("--score-only", type=Path, default=None, help="不問模型，拿這份經過檔重新評分")
    args = parser.parse_args(argv)

    check = verify_grader()
    if check is None:
        return EXIT_GRADER
    # 評分程式是哪一份也在問模型之前取：問完才取的話，其間檔案被改，記的就不是拿來評分的那一份
    # git_commit 只是 HEAD、不含沒提交的修改（容器裡看不到 .git 是 null）；程式的版本看 answer_eval_sha256 與 prompt_sha256
    grader = {"answer_eval_sha256": _sha256(Path(answer_eval.__file__)), "git_commit": _git_commit(),
              "grader_check": check}
    if Path(args.label).name != args.label or args.label in ("", ".", ".."):
        print(f"--label 會用在檔名裡，不能帶路徑：{args.label!r}")
        return EXIT_FILES
    try:
        cases, cases_sha = load_cases(args.cases)
    except (OSError, ValueError) as exc:
        print(f"題目檔讀不了：{args.cases}（{exc}）")
        return EXIT_FILES
    if args.score_only is not None:
        return _rescore(args, cases, cases_sha, grader)
    return _run(args, cases, cases_sha, grader)


if __name__ == "__main__":
    sys.exit(main())
