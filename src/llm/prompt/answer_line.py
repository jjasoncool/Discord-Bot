"""模型回答的取法：「最後一行結論」（`final_line`、`answer_lines`）、回答裡的 JSON（`json_value`）、有沒有思考漏進回答（`has_thinking`）。

最後一行結論：prompt 要模型先寫一行看到什麼、最後一行才寫結論時，程式只取最後一行。

**為什麼先寫理由再寫結論**：直接要結論時，看圖補字典十張有五張回「不知道」，其實圖都看得清楚；
先寫一行看到什麼，就一題都沒有。

**為什麼要去前綴**：模型常照 prompt 的格式說明，在結論前面多寫「第二行：」「看到什麼：」。
不去掉的話，看圖補字典會把「第二行：」當描述寫進字典，過濾也會因為開頭不是「放行」「隔離」而判讀失敗。

JSON：模型常在 JSON 前後夾說明、包在 ``` 圍欄裡，或先寫一段思考。`json_value` 先去思考區塊與圍欄、整段讀；讀不懂再取
第一個開括號到最後一個閉括號。欄位怎麼檢查留給呼叫端（壞的那一項丟掉、其他照收）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.S)
# 沒收尾的思考區塊（回答被截斷、或模型沒寫完）：從 <think> 到結尾都是思考，不是結論
_OPEN_THINK = re.compile(r"<think>.*\Z", re.S)
# 只剩結尾標記（模板吃掉了開頭那個）
_CLOSE_THINK = "</think>"
# 「第二行：」「第2行:」「看到什麼：」「描述：」「結論：」……這類照抄格式說明的前綴（可能連續好幾個）
_LABEL_PREFIX = re.compile(r"^(?:(?:第\s*[一二三四五六七八九十\d]+\s*行|看到什麼|描述|結論|判斷|判定|回答|答案|結果)\s*[：:]\s*)+")


def has_thinking(text: str) -> bool:
    """回答裡有沒有思考區塊（完整的、沒收尾的、只剩結尾標記的）：關著思考、或思考該在另一欄時，思考漏進回答就是模型或模板的問題
    （主控台換主模型時驗這個）。"""
    text = text or ""
    return bool(_THINK_BLOCK.search(text) or _OPEN_THINK.search(text) or _CLOSE_THINK in text)


def answer_lines(text: str) -> list[str]:
    """去掉思考區塊（含沒收尾的）後的每個非空行，去掉反引號與照抄格式的前綴。"""
    text = _OPEN_THINK.sub("", _THINK_BLOCK.sub("", text or ""))
    lines = []
    for raw in text.splitlines():
        line = raw.strip().strip("`").strip()
        if line:
            lines.append(_LABEL_PREFIX.sub("", line).strip())
    return lines


def final_line(text: str) -> str:
    """去掉思考區塊後的最後一個非空行（去掉反引號與照抄格式的前綴）；沒有內容回空字串。"""
    lines = answer_lines(text)
    return lines[-1] if lines else ""


_FENCE = re.compile(r"\A```[A-Za-z0-9_-]*\s*|\s*```\Z")
# 開頭的思考區塊（沒收尾的就到結尾）：只拿掉開頭那段。JSON 的字串值裡可能照抄群友寫的 <think>，整段亂拿會把幾項接成一項
_LEADING_THINK = re.compile(r"\A\s*<think>.*?(?:</think>|\Z)", re.S)


def json_value(text: str, kind: type = dict) -> Optional[Any]:
    """回答裡的 JSON（`kind` 是 dict 或 list）：去掉開頭的思考區塊（沒收尾的就到結尾）與 ``` 圍欄後整段讀；不行就取第一個
    開括號到最後一個閉括號再讀；都不是那一種就回 None。只拿掉開頭的思考：字串值裡照抄的 <think> 要原樣留著。"""
    if kind not in (dict, list):
        raise ValueError("kind 只能是 dict 或 list")
    body = _FENCE.sub("", _LEADING_THINK.sub("", text or "").strip()).strip()
    candidates = [body]
    opener, closer = ("{", "}") if kind is dict else ("[", "]")
    start, end = body.find(opener), body.rfind(closer)
    if start != -1 and end > start:
        candidates.append(body[start:end + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, kind):
            return value
    return None
