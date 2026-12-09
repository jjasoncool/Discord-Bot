"""prompt 裡分辨人的錨點：「名字#user_id 尾碼」。

**對照靠錨點，不靠名字**：同一個人在聊天行、人物卡、名字對照裡都掛同一個尾碼；群友會改名、也有
同名的人，模型認人靠的是尾碼。完整 user_id 不進 prompt（降敏、省 token，長串數字也容易被模型抄錯）。

**預設 4 碼，撞號的人自動加長**：128 人用 4 碼約 56% 會出現至少一組撞號，撞了模型會把兩個人當成
同一個。`refresh()` 用成員名單找出誰跟誰撞，只有撞號的人改用分得開的最短長度；沒撞號的人永遠是
4 碼，名單更新不會讓其他人的錨點變動。錨點每次組 prompt 時現算、不存檔（2026-10-01 查證：人物
資料與 agent 版本 0 筆含錨點；只有插話紀錄的情境快照有，那裡只當背景引用、不拿來對人），所以
加長不會讓舊資料對不上。

加長過的人不縮回（見 `refresh`）。重啟前就離開伺服器的人不在名單裡，一律 4 碼；他跟現有成員
撞號時，`chat_line` 組 prompt 時會警告。

**送出前拿掉錨點**：錨點只給模型認人，模型偶爾照抄進回覆。`strip_anchors` 認人跟組 prompt 用同一份
`suffix`（撞號加長的照算），名字與尾碼對到同一個人才換；只看尾碼會把「工單#1234」這種剛好撞到某人尾碼的
編號當成人，只看名字分不開同名的兩個人。名單由呼叫端交進來（這一層不碰 Discord），已離開伺服器的人
不在名單裡，他的錨點照原樣留著。

介面：
  - `refresh(member_ids)`：用成員名單重算撞號名單。
  - `suffix(user_id)`／`label(name, user_id)`：錨點的數字部分／「名字#尾碼」。
  - `has_anchor(text)`：有沒有像錨點的「#數字」；沒有就不必組名單。
  - `strip_anchors(text, names_by_id, mention_ids=)`：送出前拿掉「名字#尾碼」，點名的人換成 <@id>。
"""
from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Mapping

logger = logging.getLogger(__name__)

MIN_DIGITS = 4

#: 撞號的人 → 要用幾碼。只放撞號的人：沒撞號的一律 MIN_DIGITS。整份換掉（不原地改），
#: executor 執行緒讀到的永遠是完整的一份
_extended: dict[str, int] = {}

#: 回覆裡像錨點的地方：「#」或全形「＃」後面 4 位以上數字，數字後面不再接數字（「甲#12345」不是「甲#1234」）
_ANCHOR_IN_TEXT = re.compile(rf"[#＃]([0-9]{{{MIN_DIGITS},}})(?!\d)")
#: 名字前面跟著拿掉的 @：照問題寫法抄的「@名字#尾碼」，交給 Hermes 的題目在 @ 後面隔了一個空白、照抄時也帶著
_AT_BEFORE_NAME = ("@ ", "＠ ", "@", "＠")
#: 對不到名字時記進 log 的前文字數：夠看出前面寫了什麼，不整段記
_LOG_CONTEXT_CHARS = 12
#: 網址：裡面的「#數字」是網頁的錨點，路徑剛好以某人的名字結尾也不動，拿掉連結就壞了
_URL_IN_TEXT = re.compile(r"https?://\S+")


def refresh(member_ids: Iterable[Any]) -> None:
    """用目前的成員名單重算撞號名單。啟動與成員加入／離開時呼叫。

    **加長過的人不縮回**：撞號的兩人有一人離開，他的舊訊息還在聊天歷史裡；留下的人縮回 4 碼的話，
    兩人又變成同一個錨點。所以上一份名單裡加長過的人照樣算進來（重啟後這份記憶就沒了，那時
    由 `chat_line` 的撞號警告兜底）。
    """
    global _extended
    groups: dict[str, list[str]] = {}
    for uid in {str(i) for i in member_ids} | set(_extended):
        if len(uid) >= MIN_DIGITS:
            groups.setdefault(uid[-MIN_DIGITS:], []).append(uid)
    extended: dict[str, int] = {}
    for same in groups.values():
        if len(same) < 2:
            continue
        digits = MIN_DIGITS
        while len({u[-digits:] for u in same}) < len(same) and digits < max(map(len, same)):
            digits += 1
        extended.update(dict.fromkeys(same, digits))
    if extended != _extended:
        logger.info("人名錨點撞號名單更新：%s",
                    {u: u[-n:] for u, n in sorted(extended.items())} or "（無撞號）")
    _extended = extended


def suffix(user_id: Any) -> str:
    """錨點的數字部分（不含 #）；user_id 太短時回空字串。"""
    uid = str(user_id or "")
    if len(uid) < MIN_DIGITS:
        return ""
    return uid[-_extended.get(uid, MIN_DIGITS):]


def label(name: str, user_id: Any) -> str:
    """「名字#尾碼」；沒有可用的尾碼時只回名字。"""
    tail = suffix(user_id)
    return f"{name}#{tail}" if tail else name


def has_anchor(text: str) -> bool:
    """`text` 裡有沒有像錨點的「#數字」（4 位以上）。沒有就不用組成員名單。"""
    return bool(text) and _ANCHOR_IN_TEXT.search(text) is not None


def strip_anchors(text: str, names_by_id: Mapping[Any, Iterable[str]], *, mention_ids: Iterable[Any] = ()) -> str:
    """送出前拿掉模型寫進回覆的「名字#尾碼」：`mention_ids` 裡的人換成 <@id>，其他人只留名字。

    `names_by_id` 是 {user_id: [他的名字…]}。每個「#數字」先找尾碼（`suffix`）剛好是這串數字的人，再看「#」前面緊接的
    字是不是以那個人的某個名字結尾（長的名字先比）；名字與尾碼都對到同一個 id 才換。名字前面的 @（`_AT_BEFORE_NAME`）
    一起換掉：只留名字的人前面掛著 @ 看起來像 @ 了他、其實沒通知到。

    不換的：數字不是任何人的尾碼（「工單 #1234」、插話選行的 #12）；尾碼對得到、前面卻不是那個人的名字（記一行 INFO，
    看會不會發生）；尾碼相同、名字也一樣長地對得上的不只一個人（`refresh` 過的名單不會撞號，撞了就不猜）；在網址裡的。
    """
    urls = [m.span() for m in _URL_IN_TEXT.finditer(text or "")]
    found = [m for m in _ANCHOR_IN_TEXT.finditer(text or "")
             if not any(start <= m.start() < end for start, end in urls)]
    if not found:
        return text
    owners: dict[str, list[tuple[str, str]]] = {}   # 尾碼 → [(user_id, 名字)]
    for uid, names in names_by_id.items():
        tail = suffix(uid)
        if not tail:
            continue
        for name in dict.fromkeys(n for n in names if isinstance(n, str) and n):
            owners.setdefault(tail, []).append((str(uid), name))
    pinged = {str(uid) for uid in mention_ids}
    pieces: list[str] = []
    done = 0          # text[:done] 已經放進 pieces
    for anchor in found:
        candidates = owners.get(anchor.group(1))
        if not candidates:
            continue
        before = text[done:anchor.start()]
        hits = [(uid, name) for uid, name in candidates if before.endswith(name)]
        excerpt = text[max(done, anchor.start() - _LOG_CONTEXT_CHARS):anchor.end()]
        if not hits:
            logger.info("回覆裡的「#數字」是成員的尾碼、前面卻不是他的名字，照原樣留著：%r", excerpt)
            continue
        longest = max(len(name) for _uid, name in hits)
        people = {uid for uid, name in hits if len(name) == longest}
        if len(people) > 1:
            logger.info("回覆裡的錨點對得上不只一個成員，照原樣留著：%r", excerpt)
            continue
        uid = people.pop()
        name_start = anchor.start() - longest
        start = name_start
        for at in _AT_BEFORE_NAME:
            if text[done:name_start].endswith(at):
                start = name_start - len(at)
                break
        pieces.append(text[done:start])
        pieces.append(f"<@{uid}>" if uid in pinged else text[name_start:anchor.start()])
        done = anchor.end()
    pieces.append(text[done:])
    return "".join(pieces)
