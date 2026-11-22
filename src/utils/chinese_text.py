"""簡繁字形：載入 OpenCC 轉換器（沒裝就回 None），以及只把「不是繁體字」的字換成繁體。

架構定位：基礎層（`utils`），只依賴標準庫與選裝的 opencc（用到才載入）；不認得遊戲名詞、不碰網路。
  上層：搜尋的正規化（`services.search.text`，整段簡轉繁）、讀圖（`llm.retrievers.images.reader`，只換錯的字形）。

介面：
- `opencc_converter(config)`：照設定檔名（例：`"s2t.json"`）回 OpenCC 轉換器；沒裝 opencc 回 None。同一個設定只載入一次。
- `traditional_glyphs(text)`：把編不進 Big5、而且一個字轉得出另一個 Big5 字的字換掉（簡體或日文字形 → 繁體），其餘不動。

規則：
- 整段簡轉繁只拿來比對（搜尋的索引與查詢兩邊一起轉）；要給人或模型看的字用 `traditional_glyphs`。
- 轉換器是行程共用的物件，呼叫端不要改它。

例外與決策：
- 不整段簡轉繁：OpenCC 會把本來就對的用語換成另一種寫法（「共鳴回路」變「共鳴迴路」、「凶」變「兇」），
  讀圖的同一批 24 題答對的從 22 題掉到 17 題。只換 Big5 裡沒有的字，官網公告 40 萬字只動到 50 個字，
  都是公告自己混進的簡體字。
- 有假名的那一行整行不換：日文的漢字很多也編不進 Big5，換了會把日文改壞。
- 一個字轉出不只一個字（詞組轉換）的不換。
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Optional

#: 平假名、片假名
_KANA = re.compile(r"[\u3040-\u30ff]")
#: 先試簡轉繁，再試日文字形轉繁（「撃」「戦」這類簡轉繁不管）
_GLYPH_CONFIGS = ("s2t.json", "jp2t.json")


@lru_cache(maxsize=None)
def opencc_converter(config: str) -> Optional[Any]:
    """OpenCC 的轉換器；沒裝 opencc 回 None（呼叫端自己決定要不要記警告）。"""
    try:
        import opencc
    except ImportError:
        return None
    return opencc.OpenCC(config)


def _in_big5(char: str) -> bool:
    try:
        char.encode("big5")
    except UnicodeEncodeError:
        return False
    return True


@lru_cache(maxsize=8192)
def _traditional(char: str) -> str:
    if not ("\u3400" <= char <= "\u9fff" or "\uf900" <= char <= "\ufaff") or _in_big5(char):
        return char
    for config in _GLYPH_CONFIGS:
        converter = opencc_converter(config)
        if converter is None:
            return char
        candidate = converter.convert(char)
        if candidate != char and len(candidate) == 1 and _in_big5(candidate):
            return candidate
    return char


def traditional_glyphs(text: str) -> str:
    """只換錯的字形：簡體或日文字形 → 繁體；繁體字（含 Big5 裡有的異體與俗字）原樣留著，有假名的行不動。"""
    if not text:
        return text
    return "\n".join(
        line if _KANA.search(line) else "".join(_traditional(char) for char in line)
        for line in text.split("\n")
    )
