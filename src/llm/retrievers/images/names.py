"""照官網公告的寫法校正圖上讀出來的專有名詞：只差一個字、而且補回的那個字很罕見時才改。

架構定位：服務層（`llm.retrievers.images`），依賴 `services.search.sources`（官網公告的內文）；不叫模型、不碰網路。
  上層：一篇文章的圖（`document_images`：每次把存好的字拿出來給模型時校正）。下層：scraper 的資料庫（唯讀）。

介面：
- `OfficialNames(...)`：`correct(text)` →（改過的文字, [(讀成的寫法, 官方的寫法), …]）。
- `load_official_texts(previous)`：預設的讀法：官網公告的版本記號和全部內文；和上次一樣回 None。

規則：
- 同步函式（要讀資料庫、掃幾十萬字）：async 呼叫端丟到執行緒。
- 讀不到官網公告（資料庫不在、被鎖住）就不校正、原文照回，不往外丟。

例外與決策：
- 準據只收公告裡用括號標起來的詞（「…」【…】這類），不是公告全文的任意片段：全文裡什麼詞都有，
  拿來比對會把一般的詞改成另一個只差一個字的詞。
- 四個條件都成立才改：這個詞在公告裡完全沒出現過；長度相同、只差一個字的官方名稱恰好一個；
  補回的那個字在公告裡很罕見；這個詞前面不是緊接著英數字（「3個珊瑚」的「個珊瑚」是片段）。
  「罕見」這一條擋的是意思不同的常用詞（「加成」改成「加深」、「重擊」改成「攻擊」）：讀字模型認錯的是筆畫多的
  罕見字，常用字它不會錯。門檻與驗證的樣本記在交接檔的讀圖區塊。
- 官網沒用括號標過的名稱校正不到（新角色的名字、沒進過公告的武器）；兩個字的名稱不校正（差一個字的候選太多）。
- 「只差一個字」用事先建好的索引查（名稱的每個位置挖掉一個字當鍵），「公告裡沒出現過」最後才查：每題都會校正，
  圖上的字也可能是人刻意寫滿幾千個詞，逐一和每個名稱比、每個詞都掃一遍幾十萬字的公告，一張圖就要好幾秒。
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from typing import Callable, Optional

from services.search.sources import ArticleSource, open_scraper_db

logger = logging.getLogger(__name__)

_CJK = "㐀-䶿一-鿿"
#: 官網公告標名稱用的括號
_BRACKETED = re.compile(r"[「『【《〈]([^「」『』【】《》〈〉\n]{2,14})[」』】》〉]")
_RUN = re.compile(f"[{_CJK}]+")
#: 文字裡一串連續的中文字；前面緊接英數字的不算（那是被數字切開的片段）
_TOKEN = re.compile(f"(?<![0-9A-Za-z])[{_CJK}]+")

Loader = Callable[[object], Optional[tuple[object, str]]]


def load_official_texts(previous: object = None) -> Optional[tuple[object, str]]:
    """官網公告的版本記號與全部內文；記號和 `previous` 一樣（沒新增也沒修改）回 None，省掉整批重讀。"""
    source = ArticleSource()
    with closing(open_scraper_db()) as con:
        version = source.official_version(con)
        if version == previous:
            return None
        return version, "\n".join(source.official_texts(con))


#: 挖掉的那個字換成這個（不會出現在中文詞裡）
_HOLE = "\x00"


@dataclass(frozen=True)
class _Lexicon:
    version: object
    corpus: str
    names: frozenset[str]
    #: 名稱挖掉一個字 → 那幾個名稱：查「長度相同、只差一個字」不必逐一比對
    holes: dict[str, tuple[str, ...]]
    rare: frozenset[str]


def _holes(word: str) -> list[str]:
    return [word[:i] + _HOLE + word[i + 1:] for i in range(len(word))]


class OfficialNames:
    def __init__(self, *, min_chars: int = 3, max_chars: int = 8, rare_per_million: float = 100.0,
                 refresh_seconds: float = 900.0, load: Loader = load_official_texts,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._min, self._max = min_chars, max_chars
        self._rare_per_million = rare_per_million
        self._refresh_seconds = refresh_seconds
        self._load = load
        self._clock = clock
        self._lock = threading.Lock()
        self._lexicon: Optional[_Lexicon] = None
        self._checked_at: Optional[float] = None

    def _build(self, version: object, corpus: str) -> _Lexicon:
        names: Counter[str] = Counter()
        for match in _BRACKETED.finditer(corpus):
            # 長度只在 `correct` 把關一次：這裡再擋一次，兩邊就互相遮住，少了哪一邊都測不出來
            names.update(_RUN.findall(match.group(1)))
        holes: dict[str, list[str]] = {}
        for name in names:
            for key in _holes(name):
                holes.setdefault(key, []).append(name)
        counts = Counter(char for char in corpus if "㐀" <= char <= "鿿")
        total = sum(counts.values()) or 1
        rare = frozenset(char for char, n in counts.items() if n * 1_000_000 / total <= self._rare_per_million)
        return _Lexicon(version, corpus, frozenset(names), {k: tuple(v) for k, v in holes.items()}, rare)

    def _current(self) -> Optional[_Lexicon]:
        """目前的名稱表；官網公告隔一段時間看一次有沒有變，變了才重建。"""
        with self._lock:
            now = self._clock()
            if self._checked_at is not None and now - self._checked_at < self._refresh_seconds:
                return self._lexicon
            self._checked_at = now
            try:
                loaded = self._load(self._lexicon.version if self._lexicon else None)
            except (OSError, sqlite3.Error) as exc:
                logger.warning("讀不到官網公告，這次不校正圖上的名稱：%s: %s", type(exc).__name__, exc)
                return self._lexicon
            if loaded is not None:
                self._lexicon = self._build(*loaded)
                logger.info("官網公告的名稱表已更新：%d 個名稱", len(self._lexicon.names))
            return self._lexicon

    def correct(self, text: str) -> tuple[str, list[tuple[str, str]]]:
        lexicon = self._current()
        if lexicon is None or not text:
            return text, []
        fixes: list[tuple[str, str]] = []
        for token in dict.fromkeys(_TOKEN.findall(text)):
            if not self._min <= len(token) <= self._max or token in lexicon.names:
                continue
            # 挖掉同一個位置的名稱只在那個位置和這個詞不同；不同位置挖到的不會是同一個名稱
            near = [name for key in _holes(token) for name in lexicon.holes.get(key, ())]
            if len(near) != 1:
                continue
            restored = next(a for a, b in zip(near[0], token) if a != b)
            # 公告全文最後才掃：前面的條件已經篩掉幾乎所有的詞
            if restored in lexicon.rare and token not in lexicon.corpus:
                fixes.append((token, near[0]))
        for wrong, right in fixes:
            text = text.replace(wrong, right)
        return text, fixes
