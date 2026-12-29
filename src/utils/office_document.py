"""Claude 和 GPT 共用的 Office 附件檢查，交付前在背景執行緒呼叫 valid。

- 只在記憶體中限量讀 ZIP 與 XML，拒絕巨集、外部連結和嵌入物件。
- Excel 限靜態值，至少一張可見工作表要有資料。這裡不核對資料內容的正確性。
- 兩家的 Excel 指令都加上 SPREADSHEET_RULES，讓產檔與驗檔遵守相同限制。
"""
from __future__ import annotations

import io
import re
import zipfile
import zlib

from lxml import etree


SPREADSHEET_RULES = (
    "試算表只放靜態值，合計先算好再填數字，保留編號開頭的零。"
    "不要加入公式、巨集、外部連結或嵌入物件。至少一張可見工作表要有資料。"
)
MAX_BYTES = 12 * 1024 * 1024
_MAIN_PARTS = {
    "docx": ("word/document.xml", "document"),
    "pptx": ("ppt/presentation.xml", "presentation"),
    "xlsx": ("xl/workbook.xml", "workbook"),
}
FORMATS = tuple(_MAIN_PARTS)
# python-pptx 的預設範本也附印表機設定。不能把所有 .bin 都當成巨集。
_PRINTER_SETTINGS = re.compile(r"(?:ppt|xl|word)/printersettings/printersettings[0-9]+\.bin")
_SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_SHEET_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml"
_BOOK_RELS = "xl/_rels/workbook.xml.rels"
_LOCAL_RANGE = re.compile(r"(?:'[^'\[\]]+'|[\w.]+)!\$[A-Z]{1,3}\$\d+:\$[A-Z]{1,3}\$\d+")


def _static_xml(root: etree._Element) -> bool:
    """數值快取可與公式並存，不能只看儲存格顯示的值。篩選與列印則會留下合法的固定範圍。"""
    if any(root.find(f".//{{*}}{tag}") is not None for tag in (
        "f", "formula", "formula1", "formula2", "calculatedColumnFormula", "totalsRowFormula",
        "externalReferences", "ddeLink", "oleObject",
    )):
        return False
    return all(
        node.get("name") in ("_xlnm._FilterDatabase", "_xlnm.Print_Area")
        and _LOCAL_RANGE.fullmatch(node.text or "")
        for node in root.iterfind(".//{*}definedName")
    )


def _has_values(sheet: etree._Element, strings: set[str]) -> bool:
    """字串可以直接寫在儲存格裡，也可以只存共用字串表的索引。"""
    if sheet.tag != _SHEET + "worksheet":
        return False
    for cell in sheet.iterfind(f"{_SHEET}sheetData/{_SHEET}row/{_SHEET}c"):
        kind = cell.get("t", "n")
        if kind == "inlineStr":
            if any((t.text or "").strip() for t in cell.iterfind(f"{_SHEET}is//{_SHEET}t")):
                return True
        else:
            value = (cell.findtext(_SHEET + "v") or "").strip()
            if value and (kind != "s" or value in strings):
                return True
    return False


def _has_visible_data(archive: zipfile.ZipFile, parser: etree.XMLParser) -> bool:
    """循工作簿的關聯找工作表，避免把不在清單裡的孤立 XML 當成成品。只重讀已通過大小與內容檢查的項目。"""
    names = set(archive.namelist())
    if _BOOK_RELS not in names:
        return False

    def xml(name: str) -> etree._Element:
        return etree.fromstring(archive.read(name), parser)

    types = {item.get("PartName"): item.get("ContentType") for item in xml("[Content_Types].xml")}
    if types.get("/xl/workbook.xml") != _SHEET_MIME + ".sheet.main+xml":
        return False
    if not any(r.get("Type", "").endswith("/officeDocument") and r.get("Target", "").lstrip("/") == "xl/workbook.xml"
               for r in xml("_rels/.rels")):
        return False
    targets = {r.get("Id"): r.get("Target", "") for r in xml(_BOOK_RELS) if r.get("Type", "").endswith("/worksheet")}
    strings: set[str] = set()
    if "xl/sharedStrings.xml" in names:
        entries = xml("xl/sharedStrings.xml").iterfind(_SHEET + "si")
        strings = {str(i) for i, entry in enumerate(entries) if any((t.text or "").strip() for t in entry.iter(_SHEET + "t"))}
    visible = False
    seen: set[str] = set()
    for sheet in xml("xl/workbook.xml").iterfind(f"{_SHEET}sheets/{_SHEET}sheet"):
        target = targets.get(sheet.get(_REL_ID, ""), "")
        path = target[1:] if target.startswith("/") else "xl/" + target
        if (path in seen or path not in names or not path.startswith("xl/worksheets/")
                or types.get("/" + path) != _SHEET_MIME + ".worksheet+xml"):
            return False
        seen.add(path)
        if not visible and sheet.get("state", "visible") == "visible":
            visible = _has_values(xml(path), strings)
    return visible


def valid(data: bytes, fmt: str) -> bool:
    """Office 檔都是 ZIP，要看主文件才能分辨格式。逐項限量驗讀，不解到磁碟。"""
    if fmt not in _MAIN_PARTS or len(data) > MAX_BYTES or not data.startswith(b"PK\x03\x04"):
        return False
    main, expected = _MAIN_PARTS[fmt]
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 2048 or sum(i.file_size for i in entries) > MAX_BYTES * 4:
                return False
            names = {i.filename for i in entries}
            if len({n.lower() for n in names}) != len(entries) or not {main, "[Content_Types].xml", "_rels/.rels"} <= names:
                return False
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            for entry in entries:
                name = entry.filename.lower()
                if (name.startswith("/") or "\\" in name or ".." in name.split("/")
                        or (name.endswith(".bin") and not _PRINTER_SETTINGS.fullmatch(name))
                        or "/macrosheets/" in name or name == "xl/connections.xml"
                        or "/embeddings/" in name or "/externallinks/" in name or "/activex/" in name
                        or entry.flag_bits & 1 or entry.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)):
                    return False
                raw = archive.read(entry)
                if not name.endswith((".xml", ".rels")):
                    continue
                if len(raw) > 4 * 1024 * 1024:
                    return False
                root = etree.fromstring(raw, parser)
                if root.getroottree().docinfo.doctype:
                    return False
                if entry.filename == main and etree.QName(root).localname != expected:
                    return False
                if name.endswith(".rels") and any(
                    child.get("TargetMode", "").strip().lower() == "external"
                    or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:|^//", child.get("Target", "").strip())
                    for child in root
                ):
                    return False
                if fmt == "xlsx" and not _static_xml(root):
                    return False
            return fmt != "xlsx" or _has_visible_data(archive, parser)
    except (zipfile.BadZipFile, zlib.error, ValueError, EOFError, OSError, etree.XMLSyntaxError):
        return False
