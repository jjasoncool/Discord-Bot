"""把人打的字讀成日期：Discord 視窗裡填的日期與時間，以及句子裡「上週」「最近」這類時間詞的日期範圍。

架構定位：基礎層（`utils`），只用標準庫。上層：社群稽查的起訖日（`commands.community_lookup_commands`）、商品的預購截止
  （`services.community.shop_listing`）、聊天搜尋與情報搜尋的日期參數；時間詞給夜間資料庫的時間軸
  （`llm.ambient.ambient_knowledge.date_range`）與交辦研究的題目（`llm.sponsor.research.dated_topic`）。

介面：
- `parse_user_date(text)`：只要日期的欄位 → `date`；讀不懂回 None。
- `parse_user_datetime(text, default_time=)`：日期＋時間的欄位 → 不帶時區的 `datetime`；讀不懂回 None。
- `TIME_WORDS`：認得的時間詞 → 同一個意思的各種寫法；`time_words(text)`：句子裡出現哪幾個（照 `TIME_WORDS` 的順序）。
- `word_range(word, today, recent_days=)`：一個時間詞 →（起, 訖），兩頭都算。

規則：
- Discord 沒有日期選擇器，日期一律靠文字輸入，所以讀得寬鬆：全形字自動轉半形、`2026/10/20`、`2026-10-20`、
  `2026.10.20`、`2026年10月20日`、`20261020` 都收，月、日、時可以只寫一位數。年份一定要寫四位數（跨年時才不會猜錯）。
- 讀不懂回 None，錯誤訊息由呼叫端寫（各功能的範例不同）；「不能是未來」「最多幾天」這類規則也留給呼叫端。
- 時間詞：「去年」「前年」是整個日曆年；一週從週一算起，「這週」到今天為止；「最近」往回幾天由呼叫端給（各功能要的長短不同），「前幾天」是
  `FEW_DAYS` 天。「最近七天」含今天共七天。一句裡有好幾個時間詞時用哪一個、要不要每個都換，由呼叫端決定。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime, time, timedelta
from typing import Optional

_DATE = (r"(?:(?P<y>\d{4})\s*[-/.年]\s*(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*日?"
         r"|(?P<cy>\d{4})(?P<cm>\d{2})(?P<cd>\d{2}))")
_TIME = r"(?P<H>\d{1,2})\s*:\s*(?P<M>\d{2})"
_PATTERN = re.compile(rf"{_DATE}(?:\s+{_TIME})?")


def _match(text: str) -> Optional[re.Match]:
    # NFKC：全形數字與符號（２０２６／１０／２０　２３：５９）轉成半形
    return _PATTERN.fullmatch(unicodedata.normalize("NFKC", text or "").strip())


def _date_of(match: re.Match) -> Optional[date]:
    y, m, d = (match["y"], match["m"], match["d"]) if match["y"] else (match["cy"], match["cm"], match["cd"])
    try:
        return date(int(y), int(m), int(d))
    except ValueError:  # 2/30 這類不存在的日期
        return None


def parse_user_date(text: str) -> Optional[date]:
    """只要日期的欄位。多寫了時間也算讀不懂（免得使用者以為時間有作用）。"""
    match = _match(text)
    if match is None or match["H"] is not None:
        return None
    return _date_of(match)


def parse_user_datetime(text: str, *, default_time: Optional[time] = None) -> Optional[datetime]:
    """日期＋時間的欄位，回傳不帶時區的 datetime（時區由呼叫端決定）。
    只寫日期時用 default_time；沒給 default_time 就一定要寫時間。"""
    match = _match(text)
    if match is None:
        return None
    day = _date_of(match)
    if day is None:
        return None
    if match["H"] is None:
        return None if default_time is None else datetime.combine(day, default_time)
    try:
        return datetime.combine(day, time(int(match["H"]), int(match["M"])))
    except ValueError:  # 25:00、23:60
        return None


#: 句子裡認得的時間詞 → 同一個意思的寫法。順序是一句裡有好幾個時的優先序：具體的在前（「上週的卡池最近怎樣」照上週算）
TIME_WORDS: dict[str, tuple[str, ...]] = {
    "前年": ("前年",),
    "去年": ("去年",),
    "上週": ("上週", "上周", "上一週", "上一周"),
    "這週": ("這週", "這周", "本週", "本周", "這一週", "這一周"),
    "最近七天": ("最近七天", "最近7天", "近七天", "近7天"),
    "前幾天": ("前幾天",),
    "最近": ("最近",),
    "昨天": ("昨天",),
    "今天": ("今天",),
}
#: 「前幾天」往回算幾天
FEW_DAYS = 7


def time_words(text: str) -> list[str]:
    """句子裡出現的時間詞（`TIME_WORDS` 的鍵，照它的順序）。"""
    return [word for word, spellings in TIME_WORDS.items() if any(s in (text or "") for s in spellings)]


def word_range(word: str, today: date, *, recent_days: int) -> tuple[date, date]:
    """一個時間詞（`TIME_WORDS` 的鍵）→（起, 訖），兩頭都算。不認得的詞丟 ValueError（呼叫端拿 `time_words` 的結果來換）。"""
    if word in ("去年", "前年"):
        year = today.year - (1 if word == "去年" else 2)
        return date(year, 1, 1), date(year, 12, 31)
    if word == "上週":
        monday = today - timedelta(days=today.weekday() + 7)
        return monday, monday + timedelta(days=6)
    if word == "這週":
        return today - timedelta(days=today.weekday()), today
    if word == "最近七天":
        return today - timedelta(days=6), today
    if word == "前幾天":
        return today - timedelta(days=FEW_DAYS), today
    if word == "最近":
        return today - timedelta(days=recent_days), today
    if word == "昨天":
        return today - timedelta(days=1), today - timedelta(days=1)
    if word == "今天":
        return today, today
    raise ValueError(f"不認得的時間詞：{word!r}")
