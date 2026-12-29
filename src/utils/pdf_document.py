"""把繁中 Markdown 文字稿排成嵌入字型的 PDF。

獨立工具，由做檔服務在工作執行緒呼叫。需要本機字型與 ReportLab。
- ready() 確認字型可以註冊，舊環境缺套件時仍能載入模組。
- render(markdown) 回傳 PDF 位元組，只繪製純文字、標題與清單。

不讀取稿件中的資源。無法安全排版時只回傳固定錯誤，避免日誌帶出原文。
"""
from __future__ import annotations

import io
import re
import threading
from pathlib import Path

FONT_PATH = Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")
MAX_CHARS = 12000
_FONT = "DocumentZenHei"
_registered: Path | None = None
# ReportLab 的字型表與嵌入子集狀態跨文件共用，從註冊到存檔要一起保護。
_lock = threading.Lock()
_MARKUP = re.compile(r"<[!/?a-zA-Z][^<>]*>|!\[")
_LINK = re.compile(r"\[([^\]\n]+)\]\([^()\n]*\)")
_LINE = re.compile(r"^(#{1,6}|[-*+•]|\d{1,3}[.)、])\s+(.+)$")


def _font_ready() -> bool:
    global _registered
    try:
        if not FONT_PATH.is_file():
            return False
        if _registered != FONT_PATH:
            from reportlab.pdfbase.pdfmetrics import registerFont
            from reportlab.pdfbase.ttfonts import TTFont

            registerFont(TTFont(_FONT, str(FONT_PATH), subfontIndex=0))
            _registered = FONT_PATH
        return True
    except Exception:  # 邊界：套件或本機字型無法載入時，呼叫端必須在付費前停下
        return False


def ready() -> bool:
    with _lock:
        return _font_ready()


def _blocks(markdown: str) -> list[tuple[str, str]]:
    if not isinstance(markdown, str) or not markdown.strip() or len(markdown) > MAX_CHARS:
        raise ValueError("文件內容空白或超過字數限制。")
    if _MARKUP.search(markdown) or re.search(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\ud800-\udfff]", markdown):
        raise ValueError("文件只支援純文字、標題與清單。")
    blocks = []
    for row in markdown.splitlines():
        line = _LINK.sub(r"\1", row.strip()).replace("**", "").replace("`", "").strip()
        if not line:
            continue
        match = _LINE.fullmatch(line)
        blocks.append((match[1], match[2]) if match else ("", line))
    if not blocks:
        raise ValueError("文件缺少可排版的文字。")
    return blocks


def _draw(blocks: list[tuple[str, str]]) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.textsplit import wordSplit
    from reportlab.pdfgen.canvas import Canvas

    buf = io.BytesIO()
    pdf = Canvas(buf, pagesize=A4, pageCompression=1)
    pdf.setTitle("文件")
    width, height = A4
    left, right = 52, width - 52
    accent = "#087D79"

    def page() -> float:
        pdf.setFillColor("#D6E4E6")
        pdf.rect(left, height - 41, right - left, 1, fill=1, stroke=0)
        pdf.rect(left, 44, right - left, 0.6, fill=1, stroke=0)
        pdf.setFillColor(accent)
        pdf.rect(left, height - 42, 48, 3, fill=1, stroke=0)
        pdf.setFont(_FONT, 9)
        pdf.setFillColor("#536D76")
        pdf.drawRightString(right, 25, f"第 {pdf.getPageNumber()} 頁")
        return height - 62

    y = page()
    for marker, text in blocks:
        heading = marker.startswith("#")
        item = bool(marker) and not heading
        size = 23 if marker == "#" else 16 if heading else 11.5
        x = left + 32 if item else left
        leading = size * 1.6
        if heading and y < height - 62:
            y -= 10
        for index, (_, line) in enumerate(wordSplit(text, right - x, _FONT, size)):
            # 標題後至少留一行正文，避免小節標題孤零零印在頁尾。
            if y - leading - (20 if heading else 0) < 55:
                pdf.showPage()
                y = page()
            pdf.setFont(_FONT, size)
            if item and index == 0:
                pdf.setFillColor(accent)
                if marker[0].isdigit():
                    pdf.drawRightString(x - 9, y - size, marker)
                else:
                    # 這個字型不一定有清單圓點，直接繪製避免空白或缺字。
                    pdf.circle(x - 14, y - size * 0.63, 2.2, fill=1, stroke=0)
            pdf.setFillColor(accent if heading and marker != "#" else "#173044")
            pdf.drawString(x, y - size, line)
            y -= leading
        y -= 4 if item else 7
    pdf.save()
    return buf.getvalue()


def render(markdown: str) -> bytes:
    blocks = _blocks(markdown)
    with _lock:
        if not _font_ready():
            raise RuntimeError("PDF 排版套件或繁中字型尚未就緒。")
        try:
            return _draw(blocks)
        except Exception:  # 邊界：排版器的例外可能包含稿件內容，不交給上層記錄
            raise RuntimeError("PDF 排版失敗。") from None
