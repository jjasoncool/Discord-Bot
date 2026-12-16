"""簡繁字形：載入 OpenCC 轉換器（沒裝就回 None），以及只把「不是繁體字」的字換成繁體。

架構定位：基礎層（`utils`），依賴標準庫、選裝的 opencc（用到才載入）與記統計用的 `utils.runtime_file`；不認得遊戲名詞、不碰網路。
  上層：搜尋的正規化（`services.search.text`，整段簡轉繁）、讀圖（`llm.retrievers.images.reader`，只換錯的字形）、
  模型回答送出前（/askai、插話、乾爹串、日記：`model_text`）、送出前認回覆裡的群友名字（`llm.persona.member_names`：
  `model_glyphs`）、主控台 AI 畫面（`model_text_stats`）。

介面：
- `opencc_converter(config)`：照設定檔名（例：`"s2t.json"`）回 OpenCC 轉換器；沒裝 opencc 回 None。同一個設定只載入一次。
- `traditional_glyphs(text)`：把編不進 Big5、而且一個字轉得出另一個 Big5 字的字換掉（簡體或日文字形 → 繁體），其餘不動。
- `model_text(text, feature=)`：模型寫的回答送出前用。同 `traditional_glyphs`，再把當「麼」用的「么」換成「麼」
  （前一個字在 `MO_BEFORE_YAO`、後一個字不在 `YOUNGEST_AFTER_YAO`）、「干么」換成「幹麼」、`WORD_FIXES` 的詞換成繁體
  （这种、几乎、之后、蘿卜、坏），並把這則換了幾個字記進當天的統計（`settings/runtime/model_text_stats.json`，
  留 `MODEL_TEXT_STATS_DAYS` 天）。
- `model_glyphs(text)`：`model_text` 換字的那一步，不記統計。送出前認回覆裡的群友名字時，名單另收一份照它換過的寫法：
  名字裡的簡體、日文字形在回覆裡已經被 `model_text` 換掉。
- `model_text_stats(days)`：最近幾天（含今天）每個功能的統計：幾則回答、幾則有換字、共換幾個字。
- `script_of(ch)`、`is_boundary(text, i)`：字界判斷（漢字與假名、韓文一類，其他文字與數字一類，符號另一類；頭尾、旁邊是
  符號、換了一類就是邊界）。群友名字比對（`llm.persona.member_names`）與夜間資料庫的詞比對共用這一份。

規則：
- 整段簡轉繁只拿來比對（搜尋的索引與查詢兩邊一起轉）；要給人或模型看的字用 `traditional_glyphs`。
- 轉換器是行程共用的物件，呼叫端不要改它。
- `model_text` 只給模型寫的那段：/askai 不動群友打的問題，交易訊息不經過它。統計寫不進去只記一行 log，照樣回換好的字。
- 「么」換「麼」與詞表只在 `model_text`，`traditional_glyphs` 不換：它只看單字，這些字要看前後的字才分得出是不是簡體的用法。

例外與決策：
- 不整段簡轉繁：OpenCC 會把本來就對的用語換成另一種寫法（「共鳴回路」變「共鳴迴路」、「凶」變「兇」），
  讀圖的同一批 24 題答對的從 22 題掉到 17 題。只換 Big5 裡沒有的字，官網公告 40 萬字只動到 50 個字，
  都是公告自己混進的簡體字。
- 有假名的那一行整行不換：日文的漢字很多也編不進 Big5，換了會把日文改壞。片假名中點「・」不算假名：中文的人名、
  標題也拿它分隔（秧秧・玄翎），算進去整行的簡體字都不換。長音「ー」照算：中文不用它，有它就是日文。
- 一個字轉出不只一個字（詞組轉換）的不換。
- 台灣用字排在簡轉繁、日文字形之後，只補前兩個給不出 Big5 字的字：「为众启伪着」簡轉繁給「爲衆啓僞着」，
  都編不進 Big5，台灣用字給「為眾啟偽著」。它會改用字（腭換成顎、相容區的「里」換成「裡」），前兩個給得出的照它們。
  Big5 以外的舊繁體寫法（爲、衆、峯、羣）也照台灣用字換。
- 送出前換字而不是在提示詞裡要求寫繁體：提示詞補丁實測擋不住模型混進簡體字。統計數得到 Big5 以外的字、換掉的「么」「干」
  與詞表裡換掉的字；不在詞表的 Big5 簡體字換不到也數不到。
- Big5 裡也有的簡體字字形轉換換不到，單字在繁體又另有用法，只看前後的字或整個詞換：
  「么」照下一條；种、几、赶、后、卜只換 `WORD_FIXES` 列的詞（种是姓、几是茶几、后是皇后、卜是占卜），`WORD_KEEPS`
  的茶几、皇后這類先認，「茶几位置」「皇后來了」不會被換；「坏」在繁體只是罕用字，單字就換。里、只繁體照樣在用，不換。
  詞表跟「么」一樣不看假名（列的詞日文不用）；詞只寫換過字形的寫法，沒裝 opencc 時「这种」這類換不到。
- 簡體把「麼」併進「么」，模型常寫出「那么」「這么」「是么？」。只換接在 `MO_BEFORE_YAO` 後面的（什么、这么、
  多么、要么，句尾問句的是么、好么、对么）；「对」也列著，沒裝 opencc 時它換不成「對」。
- 「么」後面接 `YOUNGEST_AFTER_YAO`（兒、妹、女、弟這類稱呼）的不換：那是「么」在繁體自己的意思「最小的」，
  「他是么兒」「是么妹」「這么女」的「么」都是這個；「儿」也列著，它在 Big5 裡，字形不會換成「兒」。
- 「干么」整個換成「幹麼」：簡體的「干么」就是幹嘛，「干」接「么」在繁體沒有正常用法；「干」自己在繁體另有意思
  （干涉、若干），所以只在接「么」時換。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, Optional

from sys_settings.paths import runtime_path
from sys_settings.time_settings import APP_TZ
from utils import runtime_file

logger = logging.getLogger(__name__)

#: 平假名、片假名；中點「・」（30FB）不算，中文的人名、標題也用它
_KANA = re.compile(r"[\u3040-\u30fa\u30fc-\u30ff]")
#: 依序試：簡轉繁、日文字形轉繁（「撃」「戦」這類簡轉繁不管）、簡轉台灣用字
_GLYPH_CONFIGS = ("s2t.json", "jp2t.json", "s2tw.json")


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


#: 接在這幾個字後面的「么」是當「麼」用：什么、这么、多么、要么，句尾問句的是么、好么、对么，幹么
MO_BEFORE_YAO = "什甚怎那這这多要是好對对幹"
#: 「么」後面接這幾個字時是「最小的」（么兒、么妹、么女），不換
YOUNGEST_AFTER_YAO = "兒儿妹女子弟叔姑舅姨"
_YAO_AS_MO = re.compile(f"(?<=[{MO_BEFORE_YAO}])么(?![{YOUNGEST_AFTER_YAO}])")
#: 簡體的「干么」是幹嘛，「干」接「么」在繁體沒有正常用法，兩個字一起換
_GAN_YAO = re.compile(f"干么(?![{YOUNGEST_AFTER_YAO}])")


def _yao_as_mo(text: str) -> str:
    """「干么」換成「幹麼」、當「麼」用的「么」換成「麼」；一個字只換成一個字。"""
    return _YAO_AS_MO.sub("麼", _GAN_YAO.sub("幹麼", text))


#: Big5 裡也有、單字在繁體另有用法的簡體字，只在這些詞裡換：{簡體字: (繁體字, 詞)}。查表在換字形之後，
#: 詞裡 Big5 以外的字已經換成繁體（这种 → 這种），詞只寫那個寫法。
WORD_FIXES: dict[str, tuple[str, str]] = {
    "种": ("種", "那种 這种 哪种 各种 一种 兩种 幾种 几种 多种 某种 每种 此种 該种 同种 別种 有种 數种 "
                 "二种 三种 四种 五种 六种 七种 八种 九种 十种 0种 1种 2种 3种 4种 5种 6种 7种 8种 9种 "
                 "种類 物种 品种 兵种 人种 變种 特种"),
    "几": ("幾", "几乎 几個 几次 几天 几位 几號 几句 几年 几點 几分 几十 几百 几千 几萬 几張 几隻 几種 几名 "
                 "几輪 几抽 几週 几周 几秒 几回 几步 几小 好几 沒几 十几 這几 那几 前几 哪几"),
    "赶": ("趕", "赶上 赶快 赶得 赶緊 赶到 赶來 赶去 赶回 赶時 赶不 赶在 赶著 赶工 赶路 追赶"),
    "后": ("後", "先后 前后 之后 以后 然后 后來 最后 落后 背后 隨后 今后 此后 而后 其后 往后 稍后 事后 午后 "
                 "后面 后續 后果 后悔 后期 后方 后半"),
    "卜": ("蔔", "蘿卜"),
    "坏": ("壞", "坏"),
}
#: 用到單字本義的詞，比 `WORD_FIXES` 先認：「茶几位置」的几不換成幾、「皇后來了」的后不換成後
WORD_KEEPS = ("茶几", "皇后", "王后", "太后", "母后")
_WORD_CHARS = str.maketrans({simplified: traditional for simplified, (traditional, _) in WORD_FIXES.items()})
_WORD_REPLACEMENTS = {word: word.translate(_WORD_CHARS)
                      for _, words in WORD_FIXES.values() for word in words.split()}
_WORD_REPLACEMENTS.update({word: word for word in WORD_KEEPS})
# 同一個位置對得上幾個詞時取最長的；左邊先對上的詞先認，WORD_KEEPS 才擋得住跟它重疊的詞
_WORD_PATTERN = re.compile("|".join(map(re.escape, sorted(_WORD_REPLACEMENTS, key=len, reverse=True))))


def _word_fixes(text: str) -> str:
    """`WORD_FIXES` 列的詞換成繁體；一個字只換成一個字。"""
    return _WORD_PATTERN.sub(lambda m: _WORD_REPLACEMENTS[m.group()], text)


#: 模型回答換字的統計：{"days": {"YYYY-MM-DD": {功能: {"replies", "fixed", "chars"}}}}
MODEL_TEXT_STATS_PATH = runtime_path("model_text_stats.json")
#: 統計留幾天（主控台看昨天與近 7 天，多留一些給事後對照）
MODEL_TEXT_STATS_DAYS = 30


def model_glyphs(text: str) -> str:
    """`model_text` 換字的那一步：Big5 以外的字形換成繁體、當「麼」用的「么」換成「麼」、詞表的詞換掉；不記統計。"""
    fixed = traditional_glyphs(text)
    return _word_fixes(_yao_as_mo(fixed)) if fixed else fixed


def model_text(text: str, *, feature: str) -> str:
    """模型寫的回答送出前照 `model_glyphs` 換字，並把這則換了幾個字記進當天、這個功能的統計。"""
    fixed = model_glyphs(text)
    # 一個字只換成一個字，長度不變，逐字比就是換了幾個
    changed = sum(1 for before, after in zip(text or "", fixed or "") if before != after)
    try:
        _record_model_text(feature, changed)
    except Exception as exc:
        logger.warning("模型回答換字的統計寫不進去 feature=%s：%s", feature, exc)
    return fixed


def _record_model_text(feature: str, changed: int, *, now: Optional[datetime] = None) -> None:
    today = (now or datetime.now(APP_TZ)).date()
    data = runtime_file.load(MODEL_TEXT_STATS_PATH)
    days = data.get("days") if isinstance(data.get("days"), dict) else {}
    entry = days.setdefault(today.isoformat(), {}).setdefault(feature, {"replies": 0, "fixed": 0, "chars": 0})
    entry["replies"] = int(entry.get("replies", 0)) + 1
    entry["fixed"] = int(entry.get("fixed", 0)) + (1 if changed else 0)
    entry["chars"] = int(entry.get("chars", 0)) + changed
    oldest = (today - timedelta(days=MODEL_TEXT_STATS_DAYS - 1)).isoformat()
    runtime_file.save(MODEL_TEXT_STATS_PATH, {"days": {day: v for day, v in days.items() if day >= oldest}})


def model_text_stats(days: int, *, now: Optional[datetime] = None) -> dict[str, dict[str, dict[str, int]]]:
    """最近 days 天（含今天）的統計，照日期排：{日期: {功能: {"replies", "fixed", "chars"}}}；沒資料的日子不列。"""
    today = (now or datetime.now(APP_TZ)).date()
    wanted = {(today - timedelta(days=offset)).isoformat() for offset in range(days)}
    stored = runtime_file.load(MODEL_TEXT_STATS_PATH).get("days")
    if not isinstance(stored, dict):
        return {}
    return {day: stored[day] for day in sorted(stored) if day in wanted and isinstance(stored[day], dict)}


def script_of(ch: str) -> str:
    """字元屬於哪一類：漢字／假名／韓文（`cjk`）、其他文字與數字（`word`）、符號（含空白、表情，`other`）。"""
    code = ord(ch)
    if (0x3040 <= code <= 0x30FF or 0x3400 <= code <= 0x9FFF or 0xAC00 <= code <= 0xD7AF
            or 0xF900 <= code <= 0xFAFF):
        return "cjk"
    return "word" if ch.isalnum() else "other"


def is_boundary(text: str, i: int) -> bool:
    """`text[i-1]` 與 `text[i]` 之間是不是詞的邊界：頭尾、旁邊是符號，或換了一類文字。"""
    if i <= 0 or i >= len(text):
        return True
    left, right = script_of(text[i - 1]), script_of(text[i])
    return "other" in (left, right) or left != right

