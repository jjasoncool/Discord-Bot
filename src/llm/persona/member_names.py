"""群友的名字：Discord 上的名字、自介與印象裡的暱稱，以及 prompt 裡的「名字對照」。

**為什麼要合起來看**：同一個人在群裡有好幾個叫法——Discord 顯示名稱（就是伺服器暱稱，沒設才是
全域名稱）、另一個 Discord 名稱、自介「別人常常叫我什麼」、印象「你平常怎麼稱呼他」。實測糯糯的
伺服器暱稱是「糯糯 弗糯糯」、全域名稱是「一野shout死你」，群裡叫他一野；柔柔喵的「阿喵」只在
自介與印象裡有。只看其中一處，模型就會把叫人的名字當成口頭禪，或對不到是誰。

**主名字一律用 Discord 顯示名稱**，其他名字放「名字對照」（`name_map_lines`），用同一個
`#尾碼`（`llm.preprocess.person_anchor`）掛在一起。Discord 名字每次從 bot 的成員快取讀——改名時
Discord 會推送、快取自動更新，不另存資料庫。帳號名在聊天畫面上看不到，不收。

**給 search-mcp 的名字片段**：search-mcp 沒有 Discord，查詢字送出網前（`query_names_member`）、讀網頁的網址連線前
（`url_names_member`）的名字檢查讀 bot 匯出的那份
（`export_name_parts`／`exported_name_parts`，`settings/runtime/member_name_parts.json`，不進版控）。
bot 啟動後、每小時、有人加入或離開時重新匯出，改暱稱、改自介最慢一小時跟上。

**送出前拿掉錨點的名單**（`anchor_names_from_guild`）跟上面的不同：bot 自己也收（模型會照抄 bot 的錨點），帳號名也收
（沒有顯示名稱時聊天行的錨點掛的是它），自介、印象的暱稱不收（prompt 裡現有成員的錨點都掛 Discord 名字原樣，查資料庫
每則多一次）。每個名字另收一份 `model_glyphs` 換過的寫法：送出路都先 `model_text` 換字形才拿錨點，名字裡的簡體、日文字形
在回覆裡已經換掉了；有假名的行不換，原樣那份照樣對得上。

介面：
  - `member_names_from_guild(guild)`：每個群友的 Discord 名字（不含 bot）；`display_names` 只取顯示名稱。
  - `merge_names`／`name_parts`／`names_member`／`match_members`：合併名字、切成比對用的片段、判斷一個詞是不是在叫群友。
  - `query_names_member(query, parts)`／`url_names_member(url, parts)`：出網的查詢字、網址有沒有夾帶群友。
  - `name_map_lines(...)`：prompt 裡的「名字對照」。
  - `export_name_parts`／`exported_name_parts`：給 search-mcp 的名字片段。
  - `anchor_names_from_guild(guild)`／`strip_reply_anchors(text, guild, mention_ids=)`：送出前拿掉回覆裡的「名字#尾碼」。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import unquote_plus

from llm.preprocess import person_anchor
from sys_settings.paths import runtime_path
from utils import runtime_file
from utils.chinese_text import is_boundary, model_glyphs, script_of

#: 給 search-mcp 的群友名字片段：bot 寫、search-mcp 讀
MEMBER_NAME_PARTS_PATH = runtime_path("member_name_parts.json")

#: 自介暱稱欄、印象稱呼欄裡分隔多個暱稱的符號（「柔喵, 阿喵」）。不含空白——顯示名稱本身常有空白
_NICKNAME_SEP = re.compile(r"[,，、/／;；|｜]+")
#: 名字頭尾的符號與表情（「❤️柔柔喵❤️-時渺」的開頭）
_EDGE = re.compile(r"^\W+|\W+$")
NAME_MAP_HEADER = "【名字對照】（同一個 #尾碼 就是同一個人；左邊是 Discord 顯示名稱）"


def member_names_from_guild(guild: Any) -> dict[str, list[str]]:
    """Discord 上每個成員的名字：author_id → [顯示名稱, 伺服器暱稱, 全域名稱]（去重、去空）。
    第一個一定是顯示名稱。bot 不收。"""
    out: dict[str, list[str]] = {}
    for m in getattr(guild, "members", None) or []:
        if getattr(m, "bot", False):   # bot 不是被聊的群友；不收，找人時才不會對到 bot 自己
            continue
        names = [n for n in (m.display_name, m.nick, m.global_name) if n]
        out[str(m.id)] = list(dict.fromkeys(names))
    return out


def anchor_names_from_guild(guild: Any) -> dict[str, list[str]]:
    """認回覆裡的錨點用：伺服器現在每個成員（含 bot 自己）在 Discord 上的名字：user_id → [顯示名稱, 伺服器暱稱,
    全域名稱, 帳號名，再接這幾個經 `model_glyphs` 換過、跟原樣不同的寫法]（去重、去空）。只讀 bot 的成員快取，
    不查資料庫、不打 API；沒有伺服器回空的。"""
    members = [*(getattr(guild, "members", None) or [])]
    me = getattr(guild, "me", None)
    if me is not None:
        members.append(me)
    out: dict[str, list[str]] = {}
    for m in members:
        names = [n for n in (getattr(m, key, None) for key in ("display_name", "nick", "global_name", "name"))
                 if isinstance(n, str) and n]
        out[str(m.id)] = list(dict.fromkeys([*names, *(model_glyphs(n) for n in names)]))
    return out


def strip_reply_anchors(text: str, guild: Any, *, mention_ids: Iterable[Any] = ()) -> str:
    """送出前拿掉模型寫進回覆的「名字#尾碼」：名字與尾碼都對到伺服器現在的同一個成員才換，`mention_ids` 裡的人換成
    真的 <@id>、其他人只留名字（規則見 `person_anchor.strip_anchors`）。回覆裡沒有像錨點的地方就不組名單：每則插話都走這裡。"""
    if not person_anchor.has_anchor(text):
        return text
    return person_anchor.strip_anchors(text, anchor_names_from_guild(guild), mention_ids=mention_ids)


def merge_names(discord_names: Iterable[str], listed: Iterable[str] = ()) -> list[str]:
    """合併名字：Discord 名字整個保留，自介、印象欄位拆開（「柔喵, 阿喵」）；去空、去重，保留順序。

    Discord 名字不能拆：顯示名稱本身常帶「/」（實測「Biboolater-只剩我沒6命愛彌斯/緋雪/心了」），
    拆了會多出「緋雪」「心了」這種不是名字的東西。
    """
    names: list[str] = []
    pieces = [*discord_names, *(p for value in listed for p in _NICKNAME_SEP.split(value or ""))]
    for name in pieces:
        name = (name or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def name_parts(names: Iterable[str]) -> frozenset[str]:
    """名字整個與用空白分開的每一段（去掉頭尾符號、至少 2 字），拿來比對「這個詞是不是在叫某個群友」。

    **只用空白分段**：顯示名稱常用符號裝飾，照符號拆會拆出不是名字的詞——實測
    「Biboolater-只剩我沒6命愛彌斯/緋雪/心了」會拆出「緋雪」（遊戲角色），問「緋雪什麼時候復刻」就被
    當成在講他。頭尾符號去掉，「❤️柔柔喵❤️-時渺」的開頭才比得到「柔柔喵」。單字不收——「喵」這種字
    到處都是。
    """
    parts: set[str] = set()
    for name in names:
        for piece in [name or "", *(name or "").split()]:
            piece = _EDGE.sub("", piece)
            if len(piece) >= 2:
                parts.add(piece)
    return frozenset(parts)


def names_member(word: str, parts: Iterable[str], *, allow_longer: bool = False) -> bool:
    """這個詞是不是在叫某個群友。名字的一段等於這個詞，或以這個詞開頭、而且開頭到此是一個詞
    （「一野shout死你」的「一野」後面換成英文；「沒有傘的孩子」的「沒有」後面還是中文，不算）。

    `allow_longer`：詞比名字長也算——中文名字在詞裡任何位置都算（「肥糯糯」含「糯糯」），英文名字
    要整個字（「or」不算出現在「sorry」裡）。描述裡引號括起來的詞短而明確，可以開；問句切出來的詞
    很雜（整句也是候選），開了常見詞會對到名字剛好是它的人。單字一律不算。

    為什麼要看邊界：獨立複查拿 3,408 則真實訊息試，沒看邊界時 54 則對到人、大多是誤中——
    「沒有」→「阿夢 - 沒有傘的孩子」、「丹瑾」（遊戲角色）→「丹瑾偶遇全息…」、「su」→ super。
    """
    word = word.lower()
    if len(word) < 2:
        return False
    for p in (p.lower() for p in parts):
        if p == word or (p.startswith(word) and is_boundary(p, len(word))):
            return True
        if allow_longer and len(p) >= 2:
            start = word.find(p)
            while start >= 0:
                if all(script_of(c) == "cjk" for c in p) or (
                        is_boundary(word, start) and is_boundary(word, start + len(p))):
                    return True
                start = word.find(p, start + 1)
    return False


#: 查詢字裡不該出網的識別碼：`#尾碼`、`<@…>`／`<#…>`、8 位以上的數字（Discord ID、電話、遊戲 UID）、email
_IDENTIFIER = re.compile(r"<[@#]!?\d+>|#\d{4,}|(?<!\d)\d{8,}(?!\d)|[\w.+-]+@[\w-]+\.[\w.-]+")


def query_names_member(query: str, parts: Iterable[str]) -> Optional[str]:
    """要送出網的查詢字是不是在指某個群友：含識別碼回「識別碼」、含群友的名字回「群友名字」，都沒有回 None。

    名字用 `names_member(allow_longer=True)`：中文名字在查詢字任何位置都算（「糯糯生日」含「糯糯」），英文名字
    要整個字。純英數、短於 3 字的片段不算（「or」會擋掉所有含 or 的英文查詢）。名字剛好是常見詞的人（「少年」
    「敗北」）會被誤擋，代價只是那次少查一次；查詢字一送出就收不回來，寧可多擋。
    """
    if _IDENTIFIER.search(query):
        return "識別碼"
    return _names_in(query, parts)


#: 網址裡不該出網的識別碼：`<@…>`／`<#…>` 與 email（網域結尾要是字母，`react@18.3.1` 這種版本號不算）。
#: 長數字與 `#數字` 不看：網址裡的長數字是文章編號、時間戳、日期（PTT 的 M.1732000000、新聞的 20261128），別的網站的
#: 編號（知乎、今日頭條、X）和 Discord ID 一樣是 19 位，`#` 後面是頁內錨點，照查詢字的規則看，搜到的網址四分之一會中。
#: 群友在 prompt 裡寫成「名字#尾碼」、不是完整的 ID，夾帶出去時名字那段由名字規則認
_URL_IDENTIFIER = re.compile(r"<[@#]!?\d+>|[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}(?![\w-])")


def url_names_member(url: str, parts: Iterable[str]) -> Optional[str]:
    """要讀的網址是不是夾帶了群友：含識別碼（`_URL_IDENTIFIER`）回「識別碼」、含群友的名字回「群友名字」，都沒有回 None。
    百分比編碼與查詢字串的 + 先解開，解到不再變為止（最多三次：編兩次的也看得到）；名字規則同 `query_names_member`，
    網址裡的 / ? & = . - 都算詞的邊界。"""
    text = url
    for _ in range(3):
        decoded = unquote_plus(text)
        if decoded == text:
            break
        text = decoded
    if _URL_IDENTIFIER.search(text):
        return "識別碼"
    return _names_in(text, parts)


def _names_in(text: str, parts: Iterable[str]) -> Optional[str]:
    """`text` 裡有沒有群友的名字（規則見 `query_names_member`）：有回「群友名字」。"""
    usable = [p for p in parts if not (p.isascii() and p.isalnum() and len(p) < 3)]
    if not usable:
        return None
    for word in [text, *text.split()]:
        if names_member(word, usable, allow_longer=True):
            return "群友名字"
    return None


def match_members(member_names: Mapping[str, list[str]], candidates: Iterable[str]) -> list[str]:
    """問句裡的詞對得到哪些成員的 Discord 名字（「一野最近在幹嘛」→ 糯糯）。規則見 `names_member`。"""
    # 問句的候選詞已轉小寫（`persona_card_builder.normalize_alias_text`），`names_member` 比小寫
    words = list(dict.fromkeys(candidates))
    hits: list[str] = []
    for uid, names in member_names.items():
        parts = name_parts(names)
        if any(names_member(w, parts) for w in words):
            hits.append(uid)
    return hits


def name_map_lines(
    guild_id: int,
    person_ids: Iterable[Any],
    member_names: Mapping[str, list[str]],
    *,
    profile_store: Any = None,
) -> list[str]:
    """這次 prompt 裡出現的人的「名字對照」：只列有其他名字的人；沒有就回空串列。

    自介與印象的暱稱查一次資料庫（同步，呼叫端丟 executor）；查不到時只用 Discord 名字。
    """
    ids = list(dict.fromkeys(str(p) for p in person_ids if p))
    if not ids:
        return []
    if profile_store is None:
        from llm.storage.member_profile_store import get_member_profile_store
        profile_store = get_member_profile_store()
    try:
        aliases = profile_store.aliases_for_users(guild_id=guild_id, user_ids=ids)
    except Exception:
        aliases = {}
    lines: list[str] = []
    for uid in ids:
        discord_names = member_names.get(uid, [])
        names = merge_names(discord_names, aliases.get(uid, []))
        if not names:
            continue
        label = discord_names[0] if discord_names else names[0]
        others = [n for n in names if n != label]
        if others:
            lines.append(f"- {person_anchor.label(label, uid)} 也叫：{'、'.join(others)}")
    return [NAME_MAP_HEADER, *lines] if lines else []


def display_names(member_names: Optional[Mapping[str, list[str]]]) -> dict[str, str]:
    """`member_names_from_guild` 的結果 → author_id → 顯示名稱。"""
    return {uid: names[0] for uid, names in (member_names or {}).items() if names}


def export_name_parts(parts: Iterable[str], *, updated_at: str) -> None:
    """把名字檢查用的片段（`name_parts` 的結果）寫給 search-mcp。"""
    runtime_file.save(MEMBER_NAME_PARTS_PATH, {"parts": sorted({str(p) for p in parts if p}), "updated_at": updated_at})


def exported_name_parts() -> Optional[list[str]]:
    """bot 匯出的名字片段；bot 還沒匯出過（沒有檔或內容不對）回 None。"""
    parts = runtime_file.load(MEMBER_NAME_PARTS_PATH).get("parts")
    return [str(p) for p in parts] if isinstance(parts, list) else None
