"""網路搜尋的評估：拿固定考卷考網路搜尋（`WebSearchTools`），算對題名次、主要網站的名次、有日期的比例、新聞夠不夠新、
重複網址、直接答案與耗時，報告寫成 JSON。

架構定位：LLM 技術層（`llm/retrievers/web`）的手動工具，不在 bot 行程裡跑。上層：沒有程式呼叫；在連得到 SearXNG 的容器裡
`python -m llm.retrievers.web.eval.evaluate --label 名稱`（discord-bot 或 search-mcp）。下層：`WebSearchTools`（/askai、插話、
search-mcp 的 `internet_search` 都用它：題目類型的路由、新聞的查法、補查、重查都在裡面）、`searxng.url_key`（算重複網址）。

介面：
- `load_questions(path)`：讀考卷；題目類型不對、沒有查詢字或沒有對題條件的題目直接報錯。
- `await run_exam(questions, *, settings, pause_seconds=, now=, sleep=)`：逐題查一次，題與題之間停 `pause_seconds` 秒，
  回 `QuestionResult` 清單。
- `judge(question, payload, *, now, elapsed_ms)`：一題的成績（對題名次、主要網站的名次、有日期幾筆、新的幾筆、重複網址幾筆、
  有沒有直接答案）。
- `summarize(results)`／`by_category(results)`／`format_table(results)`：題數的加總；分類別各算一份；印給人看的表。
- `write_report(results, label=, settings=)`：寫 `reports/<時間>-<名稱>.json`（每題回了哪些網址、日期、摘要前段），回路徑。

規則：
- 打的是線上的 SearXNG，引擎被連發會擋：題與題之間至少停 `MIN_PAUSE_SECONDS` 秒（給更小的也照這個），一次考完就好，
  不拿來反覆調參。不接 Claude 網搜備援（不花錢，也才量得到 SearXNG 本身）、不做群友名字檢查（考卷裡沒有群友名字）。
- 考卷 `private/questions.json` 與報告 `reports/` 都不進 git：題目取自群友實際問過的查詢，repo 有公開鏡像。
  考卷每題：qid、category（報告照它分組）、kind（`WebSearchTools` 的題目類型）、query、對題條件（`hosts`：網域，
  子網域也算；`terms`：標題加摘要都要含的詞；天氣與匯率改給 `expect_answer: true`），要看新舊的另給 `fresh_days`。
- 對題只看字面：結果的網域落在 `hosts`，或標題加摘要含 `terms` 的每一個詞（全形半形、大小寫不分）。這是前後比較用的
  粗略指標，不是人工評分；同一份考卷改動前後各考一次才有意義。
- 結論與數字記在交接檔，報告檔只留原始資料。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import statistics
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

from llm.retrievers.web.searxng import url_key
from llm.retrievers.web.tools import WEB_SEARCH_TOOL, WebSearchTools
from sys_settings.llm_settings import AskAIWebSettings
from sys_settings.time_settings import APP_TZ

logger = logging.getLogger(__name__)

#: 考卷與報告和這支程式放在同一個資料夾（兩個子資料夾都在 .gitignore）
EVAL_DIR = Path(__file__).resolve().parent
DEFAULT_QUESTIONS = EVAL_DIR / "private" / "questions.json"
REPORTS_DIR = EVAL_DIR / "reports"
HIT_KS = (1, 5)
#: 題與題之間最少停幾秒：引擎看到同一個來源連發會開始要真人驗證或限流
MIN_PAUSE_SECONDS = 3.0
#: 題目類型照工具宣告的那份，工具加了類型這裡跟著認
KINDS = tuple(WEB_SEARCH_TOOL["function"]["parameters"]["properties"]["kind"]["enum"])
#: 報告裡每筆結果的摘要留幾個字（看日期寫在摘要哪裡、對題的詞有沒有出現）
_SNIPPET_CHARS = 200


@dataclass(frozen=True)
class QuestionResult:
    qid: str
    category: str
    kind: str
    query: str
    rank: Optional[int]          # 第一筆對題（網域或詞）的名次，從 1 開始；沒有是 None
    host_checked: bool           # 這題有沒有給 hosts
    host_rank: Optional[int]     # 第一筆在 hosts 網域裡的名次；沒有或沒給 hosts 是 None
    answered: Optional[bool]     # 看直接答案的題目（天氣、匯率）有沒有答案；其他題 None
    results: int
    dated: int                   # 有日期的筆數
    fresh: Optional[int]         # 給了 fresh_days 的題目：日期在那幾天內、而且對題的筆數；沒給是 None
    duplicates: int              # 和前面某筆是同一頁（`url_key` 相同）的筆數
    error: str
    elapsed_ms: float
    returned: list[dict[str, Any]] = field(default_factory=list)


def load_questions(path: Path | str = DEFAULT_QUESTIONS) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    questions = data["questions"] if isinstance(data, dict) else data
    for q in questions:
        qid = q.get("qid")
        if q.get("kind") not in KINDS:
            raise ValueError(f"題目 {qid!r} 的 kind 要是 {'／'.join(KINDS)} 其中一個")
        if not str(q.get("query") or "").strip():
            raise ValueError(f"題目 {qid!r} 沒有 query")
        if not (q.get("hosts") or q.get("terms") or q.get("expect_answer")):
            raise ValueError(f"題目 {qid!r} 沒有對題條件：要給 hosts、terms 或 expect_answer")
    return list(questions)


def _fold(text: Any) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).lower()


def _on_hosts(url: str, hosts: list[str]) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == wanted or host.endswith("." + wanted) for wanted in hosts)


def _day(value: Any) -> Optional[date]:
    """結果的日期（工具回的是 YYYY-MM-DD 開頭的字串）；沒有或讀不懂回 None。"""
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def judge(question: dict[str, Any], payload: dict[str, Any], *, now: datetime, elapsed_ms: float) -> QuestionResult:
    hosts = [_fold(h) for h in question.get("hosts") or []]
    terms = [_fold(t) for t in question.get("terms") or []]
    fresh_days = question.get("fresh_days")
    since = (now - timedelta(days=fresh_days)).date() if fresh_days else None
    rank = host_rank = None
    dated = fresh = duplicates = 0
    seen: set[str] = set()
    returned = []
    for position, item in enumerate(payload.get("results") or [], 1):
        url = str(item.get("url") or "")
        text = _fold(f"{item.get('title') or ''} {item.get('snippet') or ''}")
        on_host = bool(hosts) and _on_hosts(url, hosts)
        relevant = on_host or (bool(terms) and all(term in text for term in terms))
        if on_host and host_rank is None:
            host_rank = position
        if relevant and rank is None:
            rank = position
        day = _day(item.get("published_date"))
        dated += day is not None
        fresh += bool(since and day and day >= since and relevant)
        key = url_key(url)
        duplicates += key in seen
        seen.add(key)
        returned.append({"url": url, "title": item.get("title") or "", "date": item.get("published_date") or "",
                         "snippet": str(item.get("snippet") or "")[:_SNIPPET_CHARS], "relevant": relevant})
    return QuestionResult(
        qid=str(question["qid"]), category=str(question.get("category") or ""), kind=question["kind"],
        query=question["query"], rank=rank, host_checked=bool(hosts), host_rank=host_rank,
        answered=bool(payload.get("answers")) if question.get("expect_answer") else None,
        results=len(returned), dated=dated, fresh=fresh if since else None, duplicates=duplicates,
        error=str(payload.get("error") or ""), elapsed_ms=round(elapsed_ms, 1), returned=returned,
    )


async def run_exam(questions: list[dict[str, Any]], *, settings: Any, pause_seconds: float = MIN_PAUSE_SECONDS,
                   now: Optional[Callable[[], datetime]] = None,
                   sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> list[QuestionResult]:
    """逐題用 `WebSearchTools` 查一次（每題一份新的工具：呼叫紀錄不互相影響），題與題之間停一下。"""
    pause = max(pause_seconds, MIN_PAUSE_SECONDS)
    clock = now or (lambda: datetime.now(APP_TZ))
    results = []
    for index, question in enumerate(questions):
        if index:
            await sleep(pause)
        tools = WebSearchTools(settings=settings, instructions="")
        started = time.perf_counter()
        payload = json.loads(await tools.execute("web_search", {"query": question["query"], "kind": question["kind"]}))
        result = judge(question, payload, now=clock(), elapsed_ms=(time.perf_counter() - started) * 1000)
        results.append(result)
        logger.info("%s %-8s %-8s 對題=%s 網站=%s 答案=%s 日期=%d/%d 新=%s 重複=%d %s%.0fms  %s",
                    result.qid, result.category, result.kind, result.rank or "-", result.host_rank or "-",
                    "-" if result.answered is None else result.answered, result.dated, result.results,
                    "-" if result.fresh is None else result.fresh, result.duplicates,
                    f"錯誤={result.error} " if result.error else "", result.elapsed_ms, result.query)
    return results


def summarize(results: list[QuestionResult]) -> dict[str, Any]:
    """都是題數（考卷才十幾題，題數比百分比好讀）；`dated_share` 是所有結果裡有日期的比例。"""
    pages = [r for r in results if r.answered is None]
    hosted = [r for r in results if r.host_checked]
    answers = [r for r in results if r.answered is not None]
    fresh = [r for r in results if r.fresh is not None]
    total = sum(r.results for r in results)
    return {
        "n": len(results),
        "pages_n": len(pages),
        **{f"hit@{k}": sum(1 for r in pages if r.rank is not None and r.rank <= k) for k in HIT_KS},
        "hosts_n": len(hosted),
        "host@5": sum(1 for r in hosted if r.host_rank is not None and r.host_rank <= 5),
        "answers_n": len(answers),
        "answered": sum(1 for r in answers if r.answered),
        "fresh_n": len(fresh),
        "fresh": sum(1 for r in fresh if r.fresh),
        "dated_share": round(sum(r.dated for r in results) / total, 2) if total else None,
        "duplicates": sum(r.duplicates for r in results),
        "errors": sum(1 for r in results if r.error),
        "median_ms": round(statistics.median(r.elapsed_ms for r in results), 1) if results else None,
    }


def by_category(results: list[QuestionResult]) -> dict[str, dict[str, Any]]:
    return {c: summarize([r for r in results if r.category == c]) for c in sorted({r.category for r in results})}


def format_table(results: list[QuestionResult]) -> str:
    rows = [f"{'分類':8} {'題數':>3} {'對題@1':>6} {'對題@5':>6} {'網站@5':>6} {'答案':>5} {'有新的':>5} "
            f"{'有日期':>5} {'重複':>3} {'錯誤':>3} {'耗時中位ms':>8}"]
    for name, s in list(by_category(results).items()) + [("all", summarize(results))]:
        rows.append(
            f"{name:8} {s['n']:>3} {s['hit@1']:>3}/{s['pages_n']:<2} {s['hit@5']:>3}/{s['pages_n']:<2} "
            f"{s['host@5']:>3}/{s['hosts_n']:<2} {s['answered']:>2}/{s['answers_n']:<2} {s['fresh']:>2}/{s['fresh_n']:<2} "
            f"{'-' if s['dated_share'] is None else s['dated_share']:>5} {s['duplicates']:>3} {s['errors']:>3} "
            f"{str(s['median_ms']):>8}")
    return "\n".join(rows)


def write_report(results: list[QuestionResult], *, label: str, settings: dict[str, Any]) -> Path:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(APP_TZ)
    path = REPORTS_DIR / f"{now.strftime('%Y%m%d-%H%M')}-{label}.json"
    payload = {
        "label": label, "time": now.isoformat(timespec="seconds"), "settings": settings,
        "summary": summarize(results), "by_category": by_category(results),
        "questions": [asdict(r) for r in results],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def _settings_snapshot(settings: Any, pause: float, questions: int) -> dict[str, Any]:
    """報告記下這次用的引擎與時限：改的就是這些，前後兩份報告要對得起來。"""
    fields = settings.model_dump()
    kept = {key: value for key, value in fields.items()
            if "engines" in key or "time_range" in key or key in ("top_k", "timeout_seconds", "language", "safesearch")}
    return {**kept, "pause_seconds": pause, "questions": questions}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="拿固定考卷考網路搜尋（線上的 SearXNG），比較改動前後")
    parser.add_argument("--label", required=True, help="報告檔名的一部分（例：改動前）")
    parser.add_argument("--questions", default=str(DEFAULT_QUESTIONS))
    parser.add_argument("--pause", type=float, default=MIN_PAUSE_SECONDS + 0.5,
                        help=f"題與題之間停幾秒（最少 {MIN_PAUSE_SECONDS:g}）")
    parser.add_argument("--only", default="", help="只考這些分類，逗號分隔（例：news,game）")
    parser.add_argument("--no-report", action="store_true", help="只印表格、不寫報告檔")
    args = parser.parse_args(argv)
    # 手動工具：結果直接印到畫面（和其他評估一樣走 logger）；網路搜尋自己的 log 也留著，看得到哪個引擎沒回應
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    logger.setLevel(logging.INFO)

    questions = load_questions(args.questions)
    if args.only:
        wanted = {c.strip() for c in args.only.split(",") if c.strip()}
        questions = [q for q in questions if str(q.get("category") or "") in wanted]
    settings = AskAIWebSettings()
    pause = max(args.pause, MIN_PAUSE_SECONDS)
    snapshot = _settings_snapshot(settings, pause, len(questions))
    started = time.monotonic()
    results = asyncio.run(run_exam(questions, settings=settings, pause_seconds=pause))
    logger.info("%d 題，%.0f 秒；設定 %s\n\n%s", len(results), time.monotonic() - started, snapshot, format_table(results))
    if not args.no_report:
        logger.info("\n報告：%s", write_report(results, label=args.label, settings=snapshot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
