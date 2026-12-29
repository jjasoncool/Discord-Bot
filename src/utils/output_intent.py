"""從發問者這一句辨認製作附件的要求，避免聊天中提到格式就扣款。

共用文字工具，供 /askai 與乾爹串決定是否提供製作工具，僅依賴標準函式庫。
output_intent 只收本人這次的原文；前文、檢索內容及模型回答不能授權付費。
回 None 時照常聊天。fmt 保留明確指定的格式，由服務核對能否製作。ambiguous 時只問 issue，不能照 fmt 下單；
use_context 表示欠缺本題資料，不能自動補上前文。needs_reference 交給呼叫端確認同一則訊息有附圖。
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class OutputIntent:
    fmt: str
    use_context: bool = False
    ambiguous: bool = False
    issue: str = ""
    unsupported: bool = False
    needs_reference: bool = False


# 引用可以是標題，但裡頭的動詞、格式與「上文」不能決定這一輪的工作。
_QUOTED = re.compile(
    r'(?ms)^[ \t]*>>>.*|^[ \t]*>[^\n]*|```.*?(?:```|\Z)|`[^`]*`|'
    r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"|‘[^’]*’|\'[^\']*\''
)
_DISCUSSION = re.compile(
    r"怎[麼樣]|如何|教我|教學|教程|步驟|方法|會不會|你會|你能(?!幫|替)|能不能(?!幫|替)|"
    r"能否(?!幫|替)|有辦法|支援|費用|多少錢|多少額度|會扣|提示[詞語]|prompt|咒語|指令|"
    r"程式碼|範例|範本的|大綱|摘要|腳本|講稿|純文字(?!檔)|只[要用]文字|文字就好|用文字|mermaid|markdown(?!檔|文件|附件|格式)|"
    r"搜尋|尋找|找圖|讀取|分析|評價|評論|建議|對嗎|會嗎|難嗎|是否|為什麼|意思是|代表什麼|"
    r"(?:不要|別)(?:再|真的|實際|幫我)?(?:畫|做|製|產|生|給|附|轉|出|扣|花|付|輸出|檔|圖|文件|pdf|word|excel|ppt|"
    r"參考|重繪|重畫|改|修圖|修改|換成)|"
    r"不用|不必|不需要|不想|別幫|先別|禁止|請勿|取消|假設|如果|例如|舉例"
)
_PREFIX = re.compile(r"^(?:請問|請你?|麻煩你?|拜託你?|可不可以|可以|能不能|能否|你能|"
                     r"我想(?=請|要)|幫我|幫忙|協助我?|替我|為我|直接|再|重新|另外|順便|[,!])+")
_CONTEXT = re.compile(r"上[文面方述]|以上|前[面文述]|先前|之前|剛[剛才]|(?:上|前)一[份則篇段輪次個張版]|上張|"
                      r"你(?:說|寫|整理|回[答覆])的|對話紀錄")
_ACTION = re.compile(
    r"^(?:(?:把|將)[^。!?\n]{0,200}?)?"
    r"(?P<action>(?P<draw>繪製|繪圖|畫(?!面|風|質|法|家)|生圖|產圖|出圖)|"
    r"製作|製成|生成|產生|產出?|做成?|寫成?|整理[成為]|整理(?=[一1]?份)|轉(?:換)?[成為]|"
    r"匯出[成為]?|輸出[成為]?|存成|另存成|設計|給我|我要|要一|我需要|來)"
)
# 設定檔的 image 開關管整組靜態圖。沒有指定副檔名時沿用原來的 image 單，交付 PNG。
IMAGE_FORMATS = {"image": "png", "jpeg": "jpeg", "webp": "webp"}
_IMAGE_NAMES = {encoding: key for key, encoding in IMAGE_FORMATS.items()} | {"jpg": "jpeg"}
_IMAGE_EXT = re.compile(r"(?<![a-z0-9])(?:" + "|".join(_IMAGE_NAMES) + r")(?![a-z0-9])")
_NEGATED_IMAGE = re.compile(r"(?:不要|別)(?:用|使用|選|給我|是)?\.?" + _IMAGE_EXT.pattern)
# 「不要用公式」要照常製作，和肯定要求一起比對才不會把中間的「用公式」單獨當成要求。
_DYNAMIC_SHEET = re.compile(
    r"(?P<negative>不要|不需要|不必|不|無需|禁止|避免|別|免)?"
    r"(?:加入|加上|包含|含有?|帶有?|要有?|使用|用|保留|插入|套用|啟用|寫入)"
    r"(?:(?:自動)?(?:加總|計算|合計)|動態|excel|sum)?"
    r"(?:公式|巨集|vba|外部連結)(?!教學|說明|介紹)"
)
_IMAGE_NOUN = r"(?:圖片|插圖|圖像|插畫|海報|照片|圖檔|圖案|封面圖)"
_FORMAT = re.compile(
    rf"(?P<image>{_IMAGE_NOUN}|(?:^|(?<=[、與和或]))圖(?=$|[,!。]))|"
    r"(?P<pdf>pdf)|(?P<docx>word|docx?)|(?P<pptx>簡報|投影片|pptx?|powerpoint)|"
    r"(?P<xlsx>試算表|xlsx|excel)"
)
_DOCUMENT = re.compile(r"企[劃畫]書|計[劃畫]書|報告書|文件|檔案|附件|做檔|成檔|出檔")
# 指定副檔名時要保留原格式。「畫」只能推斷想要圖片，不能當成同意把 JPG 改成 PNG。
_FORMAT_PREFIX = r"(?:輸出|匯出|存成|另存|格式|副檔名)(?:成|為|用|是|指定)?[:=]?"
_EXPLICIT_FORMAT = re.compile(
    rf"(?:\.|{_FORMAT_PREFIX})"
    r"([a-z][a-z0-9]{0,19}|7z)(?![a-z0-9])|"
    r"(?<![a-z0-9])([a-z][a-z0-9]{0,19}|7z)(?=格式|檔)"
)
_OTHER_FORMAT = re.compile(
    r"(?<![a-z0-9])(?:csv|tsv|ods|odt|odp|rtf|epub|mobi|pages|numbers|keynote|docm|xls|xlsm|pptm|"
    r"txt|md|markdown|json|xml|ya?ml|html?|css|sql|tex|py|ipynb|ics|"
    r"gif|svg|bmp|tiff?|heic|avif|ico|psd|eps|raw|apng|"
    r"mp[34]|m4[av]|wav|ogg|flac|aac|avi|mov|mkv|webm|srt|"
    r"zip|rar|7z|tar|gz|exe|apk|dwg|dxf|stl|obj|glb|gltf|blend)(?![a-z0-9])"
)


def reference_encoding(filename: str) -> str | None:
    """參考圖和輸出共用靜態格式。副檔名只用於篩選，下載後仍要驗證檔案內容。"""
    _, dot, ext = filename.lower().rpartition(".")
    key = _IMAGE_NAMES.get(ext) if dot else None
    return IMAGE_FORMATS[key] if key else None


def _quoted_text(match: re.Match[str]) -> str:
    content = match[0][1:-1].strip()
    # 「JPG」也算指定格式。保留單一副檔名，引用的指令不能開單。
    if (not match[0].lstrip().startswith((">", "```"))
            and (content.removeprefix(".") in _IMAGE_NAMES
                 or _OTHER_FORMAT.fullmatch(content.removeprefix("."))
                 or (re.fullmatch(r"\.[a-z][a-z0-9]{0,19}", content)
                     and not _FORMAT.fullmatch(content[1:])))):
        return content
    return "□" if content else ""


def _other_format(target: str, action: str, has_format: bool) -> str:
    """只看製作動作之後的格式，略過輸入檔、文件主題和網址。"""
    if action == "寫" and not re.search(r"檔|附件|文件|格式|一份", target):
        return ""
    for match in _EXPLICIT_FORMAT.finditer(target):
        token = match[1] or match[2]
        # PPT、Word 等名稱沿用一般說法，明指舊版副檔名時不能代換成新版檔案。
        if match[0].startswith(".") and token in ("doc", "ppt"):
            return token
        if token not in _IMAGE_NAMES and not _FORMAT.fullmatch(token):
            return token
    if match := _OTHER_FORMAT.search(target):
        return match[0]
    if not has_format:
        if match := re.search(r"影片|動畫|動圖|音檔|音訊|影音檔|壓縮檔|電子書", target):
            return match[0]
        if action.endswith(("成", "為", "輸出", "匯出")) and re.fullmatch(r"[a-z][a-z0-9]{0,19}", target):
            return target
    return ""


_GENERIC = re.compile(
    rf"{_FORMAT_PREFIX}|靜態|"
    r"[一二三四五六七八九十幾兩\d]+[頁份幅個張]|以下|這些|這[份個段張]|內容|資料|"
    r"繁體中文|繁體|繁中|中文|英文|表格|文件|附件|檔案|主題|漂亮|精美|好嗎|[份幅個張的圖檔吧嗎呢~!。?,:.]"
)

# 先分出參考圖，避免「這一張」被算進輸出張數，或把原圖本身誤當新圖的描述。
_PICTURE = rf"(?:{_IMAGE_NOUN}|相片|圖)"
_SOURCE = (rf"(?:(?:這一?|上一?|前一)張{_PICTURE}?|(?:剛[剛才]|上[面方]|先前|之前)(?:的|那張){_PICTURE}|"
           rf"這(?:個|幅){_PICTURE}|附圖|原圖)")
_REFERENCE = re.compile(
    rf"(?:(?:參考|依照|按照|照著|仿照){_SOURCE}|"
    rf"(?:以|拿|用|把|將)?{_SOURCE}(?:作為|做為|當作?|當成|為|來)?參考圖?|(?:用|以|拿){_SOURCE})"
)
_CHANGE = r"(?:更改|修改|調整|替換|換|改|變|轉換?)[成為]"
_EDIT = re.compile(
    rf"^(?:(?:把|將)?(?:{_SOURCE}(?:的?(?:背景|天空))?|背景)(?:{_CHANGE}|重[繪畫]成?)|"
    rf"(?:重繪|重畫)(?:{_SOURCE})?|(?:改圖|修圖)(?=$|[,:。!]|把|將|改|換|去掉|加上|移除))"
)
_EDIT_DISCUSSION = re.compile(
    r"翻譯|翻成|譯成|這句話|說明|描述|辨識|解讀|看圖|先問|寫一|[一1][段篇首句]|什麼|^文字|文字[稿檔]"
)
_EDIT_GENERIC = re.compile(
    rf"{_CHANGE}|不一樣|不同|同樣|一樣|類似|相似|其他|(?:另外?|別|新)(?=[一張幅個的圖版])|"
    r"一次|版本|就好|即可|好不好|可以嗎|請|□"
)


def _reference_action(text: str) -> tuple[str, bool]:
    """改圖與畫新圖共用格式、張數與描述檢查。只整理判斷用的文字，不改送給模型的原文。"""
    ref = _REFERENCE.match(text)
    if ref:
        text = _PREFIX.sub("", text[ref.end():].lstrip(",:。"))
    edit = _EDIT.match(text) or (ref and re.match(_CHANGE, text))
    if edit:
        return "繪圖" + text[edit.end():], True
    if ref and not text:
        return "繪圖", True
    return text, bool(ref)


def output_intent(question: str) -> OutputIntent | None:
    """先確認有製作動作，再看動作後的格式，以免把輸入檔也算成要產出的檔案。"""
    text = unicodedata.normalize("NFKC", question).casefold()
    text = _QUOTED.sub(_quoted_text, text)
    text = re.sub(r"https?://[^\s,。]+", "□", text)
    text = re.sub(r"\s+", "", text).strip("，,。!")
    if not text or _DISCUSSION.search(text) or _NEGATED_IMAGE.search(text):
        return None
    if re.search(r"嗎[?。!]?$|\?$", text) and not re.search(r"幫我|替我|麻煩|請你", text):
        return None
    text = _PREFIX.sub("", text)
    leading = re.match(r"用(\.?[a-z][a-z0-9]{0,19})格式", text)
    if leading:
        text = _PREFIX.sub("", text[leading.end():])
    previous = bool(_CONTEXT.search(text))
    text, reference = _reference_action(text)
    match = _ACTION.match(text)
    if not match:
        return None
    action = match["action"]
    body = (leading[1] + "格式" if leading else "") + text[match.end():]
    formats = dict.fromkeys(m.lastgroup for m in _FORMAT.finditer(body) if m.lastgroup)
    if reference and not match["draw"] and "image" not in formats and not re.match(
            r"(?:別|另外?)?[一二三四五六七八九十幾兩多\d]*[張幅]", body):
        return None
    # 也接受先描述新圖、最後才寫「以附圖為參考」；提到圖片的文字作業不當成改圖。
    if match["draw"] or "image" in formats:
        reference = reference or bool(re.search(_SOURCE, text))
    if reference and (_EDIT_DISCUSSION.search(body) or action.startswith("寫")):
        return None
    # 「介紹 JPEG 格式」是內容，後面仍可能有「，請存成 WebP」。
    target = re.sub(r"關於[^,。]*?的", "", body)
    target = re.sub(r"(?:介紹|說明|主題是|內容[為是含:]|標題[為是:])[^,。!;]*", "", target)
    encodings = dict.fromkeys(_IMAGE_NAMES[m[0]] for m in _IMAGE_EXT.finditer(target))
    if other := _other_format(target, action, bool(formats or encodings)):
        return OutputIntent(other, unsupported=True, needs_reference=reference)
    if encodings and (motion := re.search(r"動圖|動態|動畫(?!風|感|角色|人物)", target)):
        return OutputIntent(motion[0], unsupported=True, needs_reference=reference)
    # 「做一張星圖」可以推斷要圖片，「製作 PDF，內容包含星圖」只有一份 PDF。
    picture = body.endswith("圖") or (action in ("生成", "產", "產生") and re.match(r"[一1]?張", body))
    if encodings:
        formats.pop("image", None)
        formats.update(encodings)
    elif match["draw"] or reference or (not formats and picture):
        formats["image"] = None
    if not formats and not _DOCUMENT.search(text[match.start("action"):]):
        return None

    # 份數、頁數和檔案類型本身都不是要畫或要寫的內容。
    source = text[:match.start("action")].lstrip("把將")
    if reference:
        body = _EDIT_GENERIC.sub("", re.sub(_SOURCE, "", _REFERENCE.sub("", source + body)))
        source = ""
    description = _GENERIC.sub("", _FORMAT.sub("", _IMAGE_EXT.sub("", body)))
    bare = not description and not _GENERIC.sub("", source)
    conversion = action.endswith(("成", "為", "匯出", "輸出"))
    context = (bare and conversion) or previous
    issue = ""
    if (len(formats) > 1 or re.search(r"(?:[兩二三四五六七八九十多幾]|[2-9]|\d{2,})[份張幅]", text)
            or len(re.findall(r"[一1][份張幅]", text)) > 1):
        issue = "一次只能製作一個附件，請選一種格式並一起寫下要製作的內容。"
    elif not formats:
        issue = "請在同一則訊息裡寫下製作內容，並指定要 Word、PDF、簡報或 Excel。"
    elif "xlsx" in formats and any(not m["negative"] for m in _DYNAMIC_SHEET.finditer(text)):
        issue = "Excel 只支援靜態值，無法加入公式、巨集或外部連結。這次沒有扣款，請改用靜態值再送出。"
    elif conversion and encodings and source and not description:
        issue = "只要求轉換檔案格式時不會產生新圖。若要製作新圖，請一起寫下新圖的內容或想修改的地方。"
    elif reference and (bare or context):
        issue = "請在同一則訊息附上參考圖，並具體說明新圖的內容或想修改的地方。"
    elif bare or context:
        issue = "這次只用當前訊息，請把要製作的主題或資料和格式寫在同一則訊息裡。"
    return OutputIntent(next(iter(formats), "docx"), context, bool(issue), issue, needs_reference=reference)
