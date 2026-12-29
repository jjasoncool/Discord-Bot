"""測試 /askai 指定格式的附件，入口是 services.openai_documents.generate_document。

守的底線
  - 一題只付一次生成費，只提供隔離的程式執行工具。
  - 只認本次容器的引用或唯一成品，回答裡的網址不能拿來下載。
  - 核對內容與大小才交付。Excel 要有可見的靜態資料，公式有計算結果也要擋。
  - 產出失敗也要交回用量、回收這次的容器。

用假客戶端記錄送出的請求。Office 樣本是記憶體裡的最小 ZIP 結構。
"""

import asyncio
import io
import unittest
from unittest.mock import Mock
import zipfile

import test  # noqa: F401
from services import openai_documents as docs
from services.openai_outputs import OutputClient


_PDF = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\nstartxref\n10\n%%EOF\n"
_CONTAINER = "/v1/containers/cntr_1"
_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
_SHEET_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml"


def _worksheet(cells: str) -> bytes:
    return (f'<worksheet xmlns="{_SHEET_NS}"><sheetData><row r="1">{cells}</row></sheetData></worksheet>').encode()


def _workbook_parts() -> dict[str, bytes]:
    """工作簿中的 rId1 要能循關聯找到那一張有資料的工作表。"""
    return {
        "[Content_Types].xml": (
            f'<Types xmlns="{_TYPES}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{_SHEET_MIME}.sheet.main+xml"/>'
            f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_SHEET_MIME}.worksheet+xml"/></Types>'
        ).encode(),
        "_rels/.rels": (
            f'<Relationships xmlns="{_RELS}"><Relationship Id="rId1" Type="{_OFFICE_REL}/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>'
        ).encode(),
        "xl/workbook.xml": (
            f'<workbook xmlns="{_SHEET_NS}" xmlns:r="{_OFFICE_REL}"><sheets>'
            '<sheet name="支出" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ).encode(),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{_RELS}"><Relationship Id="rId1" Type="{_OFFICE_REL}/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>'
        ).encode(),
        "xl/worksheets/sheet1.xml": _worksheet(
            '<c r="A1" t="inlineStr"><is><t>餐費</t></is></c><c r="B1"><v>200</v></c>'),
    }


def _office(fmt: str, **extras: bytes) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        if fmt == "xlsx":
            parts = _workbook_parts()
        else:
            path, root = {"docx": ("word/document.xml", "w:document"),
                          "pptx": ("ppt/presentation.xml", "w:presentation")}[fmt]
            parts = {"[Content_Types].xml": b"<Types/>", "_rels/.rels": b"<Relationships/>",
                     path: f'<{root} xmlns:w="urn:test"/>'.encode()}
            if fmt == "pptx":
                parts["ppt/printerSettings/printerSettings1.bin"] = b"printer settings"
        for name, body in (parts | extras).items():
            archive.writestr(name, body)
    return data.getvalue()


def _client(fmt="pdf", data=_PDF) -> Mock:
    client = Mock(spec=OutputClient)
    client.safety_id = "private_id"
    client.list_files.return_value = {}
    client.download.return_value = data
    citation = {"type": "container_file_citation", "container_id": "cntr_1",
                "file_id": "cfile_1", "filename": f"report.{fmt}"}
    block = {"type": "output_text", "text": "https://example.invalid/other", "annotations": [citation]}
    client.post_json.return_value = {
        "status": "completed",
        "usage": {"input_tokens": 120, "output_tokens": 80, "input_tokens_details": {"cached_tokens": 20}},
        "output": [
            {"type": "code_interpreter_call", "container_id": "cntr_1", "status": "completed"},
            {"type": "message", "role": "assistant", "status": "completed", "content": [block]},
        ],
    }
    return client


def _listing():
    return {
        "object": "list", "has_more": False, "first_id": "cfile_1", "last_id": "cfile_1",
        "data": [{"object": "container.file", "id": "cfile_1", "container_id": "cntr_1",
                  "source": "assistant", "path": "/mnt/data/document.pdf"}],
    }


async def _run(client, fmt="pdf", limit=4096, *, public_reply=False):
    return await docs.generate_document(client, model="gpt-test", prompt="整理成表格", fmt=fmt, limit=limit,
                                        public_reply=public_reply)


class DocumentTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_isolated_call_and_download(self):
        for fmt in ("pdf", "docx", "pptx", "xlsx"):
            with self.subTest(fmt=fmt):
                data = _PDF if fmt == "pdf" else _office(fmt)
                client = _client(fmt, data)
                out = await _run(client, fmt)
                self.assertEqual((out.error, out.filename, out.data), ("", f"document.{fmt}", data))
                client.post_json.assert_awaited_once()
                path, body = client.post_json.await_args.args
                self.assertEqual(path, "/v1/responses")
                self.assertEqual((body["input"], body["model"], body["safety_identifier"]),
                                 ("整理成表格", "gpt-test", client.safety_id))
                self.assertFalse(body["store"])
                self.assertNotIn("previous_response_id", body)
                self.assertEqual(body["tools"], [{"type": "code_interpreter",
                                                  "container": {"type": "auto", "memory_limit": "1g"}}])
                self.assertEqual((body["tool_choice"], body["max_tool_calls"], body["max_output_tokens"]),
                                 ({"type": "code_interpreter"}, 1, docs.MAX_OUTPUT_TOKENS))
                self.assertFalse(body["parallel_tool_calls"])
                self.assertEqual(["code_interpreter_call.outputs"], body["include"])
                self.assertIn("不要讀取其他路徑", body["instructions"])
                self.assertIn(f"sandbox:/mnt/data/document.{fmt}", body["instructions"])
                self.assertIn("繁體中文", body["instructions"])
                self.assertEqual(fmt == "pdf", "MSung-Light" in body["instructions"])
                client.list_files.assert_not_awaited()
                client.download.assert_awaited_once_with(f"{_CONTAINER}/files/cfile_1/content", 4096)
                client.delete.assert_awaited_once_with(_CONTAINER)
                self.assertEqual((out.part.model, out.part.input_tokens, out.part.cache_read_tokens,
                                  out.part.output_tokens, out.tool_usd), ("gpt-test", 100, 20, 80, 0.03))

    async def test_public_answer_uses_file_contents_without_exposing_the_container_link(self):
        for fmt in ("xlsx", "docx", "pptx"):
            data = _office(fmt)
            link = f"[下載文件](sandbox:/mnt/data/document.{fmt})"
            summary = "餐費為 200 元。"
            for public, answer in ((True, summary), (True, ""), (False, summary)):
                with self.subTest(fmt=fmt, public=public, answer=answer):
                    client = _client(fmt, data)
                    msg = client.post_json.return_value["output"][1]
                    msg["content"][0]["text"] = f"{answer}\n{link}"
                    out = await _run(client, fmt, public_reply=public)
                    client.post_json.assert_awaited_once()
                    instructions = client.post_json.await_args.args[1]["instructions"]
                    self.assertIn(link, instructions)
                    self.assertEqual(public, "文件內容" in instructions)
                    self.assertEqual((answer if public else "", data, docs.CONTAINER_USD),
                                     (out.answer, out.data, out.tool_usd))
                    client.list_files.assert_not_awaited()
                    client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_document_summary_never_released_before_verification(self):
        client = _client("xlsx", b"bad")
        msg = client.post_json.return_value["output"][1]
        msg["content"][0]["text"] = "餐費為 200 元。"
        out = await _run(client, "xlsx", public_reply=True)
        self.assertTrue(out.error)
        self.assertEqual(("", b"", 80, docs.CONTAINER_USD),
                         (out.answer, out.data, out.part.output_tokens, out.tool_usd))
        client.post_json.assert_awaited_once()
        client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_untrusted_citations_never_become_urls(self):
        for change in ({"container_id": "cntr_other"}, {"file_id": "cfile_../other"}, {"file_id": "cfile_%2Fother"},
                       {"filename": "report.pdf.exe"}, {"type": "file_citation"}, {"file_id": None}):
            with self.subTest(change=change):
                client = _client()
                ref = client.post_json.return_value["output"][1]["content"][0]["annotations"][0]
                ref.update(change)
                out = await _run(client)
                self.assertTrue(out.error)
                self.assertFalse(out.data)
                client.list_files.assert_not_awaited()
                client.download.assert_not_awaited()
                client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_missing_reference_checks_only_this_container(self):
        for missing in ("annotations", "filename", "path", "empty"):
            with self.subTest(missing=missing):
                client = _client()
                part = client.post_json.return_value["output"][1]["content"][0]
                if missing == "annotations":
                    del part["annotations"]
                elif missing == "filename":
                    del part["annotations"][0]["filename"]
                elif missing == "path":
                    part["annotations"][0]["filename"] = "/mnt/data/document.pdf"
                else:
                    part["annotations"].clear()
                client.list_files.return_value = _listing()
                out = await _run(client)
                self.assertEqual((out.data, out.filename, out.error), (_PDF, "document.pdf", ""))
                self.assertEqual((out.part.output_tokens, out.tool_usd), (80, 0.03))
                client.post_json.assert_awaited_once()
                client.list_files.assert_awaited_once_with(f"{_CONTAINER}/files")
                client.download.assert_awaited_once_with(f"{_CONTAINER}/files/cfile_1/content", 4096)
                client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_completed_python_without_a_file_never_leaks_logs_or_retries(self):
        """工具顯示完成仍可能無檔可取，保留用量並僅記錄指定錯誤類別。"""
        client = _client("xlsx")
        code, message = client.post_json.return_value["output"]
        code["outputs"] = [{"type": "logs", "logs": "FileNotFoundError: 私人資料"}]
        message["content"][0]["annotations"] = []
        client.list_files.return_value = {"object": "list", "has_more": False, "data": []}
        with self.assertLogs(docs.logger, "WARNING") as captured:
            out = await _run(client, "xlsx")
        self.assertIn("FileNotFoundError", str(captured.output))
        self.assertNotIn("私人資料", str(captured.output) + out.error)
        self.assertFalse(out.data)
        self.assertEqual((80, docs.CONTAINER_USD), (out.part.output_tokens, out.tool_usd))
        client.post_json.assert_awaited_once()
        client.download.assert_not_awaited()
        client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_listing_must_identify_one_trusted_file(self):
        page = _listing()
        row = page["data"][0]
        invalid = [{"has_more": True}, {"has_more": None}, {"data": [row, row]}, {"data": []},
                   {"first_id": "cfile_other"}, {"last_id": "cfile_other"}, {"object": "other"}]
        for change in ({"source": "user"}, {"source": None}, {"source": "unknown"}, {"container_id": "cntr_other"},
                       {"id": "cfile_..%2F"}, {"object": "other"}, {"path": "/mnt/data/report.pdf"},
                       {"path": "/mnt/data/../document.pdf"}, {"path": "/mnt/data/document.xlsx"}):
            invalid.append({"data": [{**row, **change}]})
        for change in invalid:
            with self.subTest(change=change):
                client = _client()
                client.post_json.return_value["output"][1]["content"][0]["annotations"].clear()
                client.list_files.return_value = {**page, **change}
                out = await _run(client)
                self.assertTrue(out.error)
                self.assertEqual((out.part.output_tokens, out.tool_usd), (80, 0.03))
                client.download.assert_not_awaited()
                client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_invalid_citation_or_refusal_cannot_be_overruled_by_listing(self):
        for problem in ("different_file", "mixed", "refusal", "wrong_container", "incomplete"):
            with self.subTest(problem=problem):
                client = _client()
                client.list_files.return_value = _listing()
                message = client.post_json.return_value["output"][1]
                refs = message["content"][0]["annotations"]
                if problem == "different_file":
                    del refs[0]["filename"]
                    refs[0]["file_id"] = "cfile_other"
                elif problem == "mixed":
                    refs.append({**refs[0], "container_id": "cntr_other"})
                elif problem == "wrong_container":
                    refs[0]["container_id"] = "cntr_other"
                elif problem == "incomplete":
                    message["status"] = "incomplete"
                else:
                    refs.clear()
                    message["content"].append({"type": "refusal"})
                out = await _run(client)
                self.assertTrue(out.error)
                if problem != "different_file":
                    client.list_files.assert_not_awaited()
                client.download.assert_not_awaited()
                client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_rejected_or_unfinished_output_never_delivered(self):
        for problem in ("refusal", "incomplete", "tool_failed", "two_files", "no_annotation"):
            with self.subTest(problem=problem):
                client = _client()
                response = client.post_json.return_value
                tool, message = response["output"]
                refs = message["content"][0]["annotations"]
                if problem == "refusal":
                    message["content"].append({"type": "refusal"})
                elif problem == "incomplete":
                    response["status"] = "incomplete"
                elif problem == "tool_failed":
                    tool["status"] = "failed"
                elif problem == "two_files":
                    refs.append({**refs[0], "file_id": "cfile_other"})
                else:
                    refs.clear()
                out = await _run(client)
                self.assertTrue(out.error)
                self.assertFalse(out.data)
                self.assertEqual((out.part.output_tokens, out.tool_usd), (80, 0.03))
                client.download.assert_not_awaited()
                client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_never_delete_a_container_named_only_in_message(self):
        for tool in (None, {"type": "code_interpreter_call", "status": "completed", "container_id": "cntr_1/../../"}):
            with self.subTest(tool=tool):
                client = _client()
                client.post_json.return_value["output"][0] = tool
                out = await _run(client)
                self.assertTrue(out.error)
                self.assertEqual(out.tool_usd, 0 if tool is None else 0.03)
                client.download.assert_not_awaited()
                client.delete.assert_not_awaited()

    async def test_unusable_files_never_discard_the_receipt(self):
        for fmt, data, limit in (
            ("pdf", b"", 100), ("pdf", _PDF, len(_PDF) - 1), ("pdf", _PDF[:20], 100),
            ("pdf", _PDF.replace(b"Catalog", b"JavaScript"), 100),
            ("docx", _office("xlsx"), 4096), ("pptx", b"PK\x03\x04broken", 4096),
            ("docx", _office("docx", **{"word/vbaProject.bin": b"m"}), 4096),
            ("pptx", _office("pptx", **{"_rels/.rels": b'<Relationships><R TargetMode="External"/></Relationships>'}), 4096),
            ("xlsx", _office("xlsx", **{"xl/worksheets/sheet1.xml": b"<worksheet><f>1+2</f></worksheet>"}), 4096),
        ):
            with self.subTest(fmt=fmt, size=len(data), limit=limit):
                client = _client(fmt, data)
                out = await _run(client, fmt, limit)
                self.assertTrue(out.error)
                self.assertFalse(out.data)
                self.assertEqual((out.part.output_tokens, out.tool_usd), (80, 0.03))
                client.post_json.assert_awaited_once()
                client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_xlsx_requires_a_visible_static_sheet(self):
        """假容器傳回冒名、無資料或含動態內容的檔案時，保留費用並回收容器。"""
        parts = _workbook_parts()
        sheet = "xl/worksheets/sheet1.xml"
        rels = "xl/_rels/workbook.xml.rels"
        types = "[Content_Types].xml"
        for name, raw in (
            (sheet, _worksheet("")),
            (sheet, _worksheet('<c r="A1" t="inlineStr"><is><t> </t></is></c>')),
            (sheet, _worksheet('<c r="A1"><f>1+2</f><v>3</v></c>')),
            (sheet, _worksheet('<c r="A1" t="s"><v>0</v></c>')),
            (rels, parts[rels].replace(b"sheet1.xml", b"missing.xml")),
            (rels, parts[rels].replace(b"worksheets/", b"https://example.invalid/")),
            ("xl/workbook.xml", parts["xl/workbook.xml"].replace(b"sheetId", b'state="hidden" sheetId')),
            (types, parts[types].replace(b"sheet.main", b"sheet.macroEnabled.main")),
            ("xl/vbaProject.bin", b"macro"),
            ("xl/externalLinks/externalLink1.xml", b"<externalLink/>"),
        ):
            with self.subTest(part=name, xml=raw[:100]):
                client = _client("xlsx", _office("xlsx", **{name: raw}))
                out = await _run(client, "xlsx")
                self.assertTrue(out.error)
                self.assertFalse(out.data)
                self.assertEqual((80, 0.03), (out.part.output_tokens, out.tool_usd))
                client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_xlsx_absolute_sheet_path_and_shared_strings(self):
        """兩種常見的寫檔方式都可交件，欄位值也可透過共用字串表取得。"""
        rels = "xl/_rels/workbook.xml.rels"
        parts = {
            rels: _workbook_parts()[rels].replace(b"worksheets/", b"/xl/worksheets/"),
            "xl/worksheets/sheet1.xml": _worksheet('<c r="A1" t="s"><v>0</v></c>'),
            "xl/sharedStrings.xml": f'<sst xmlns="{_SHEET_NS}"><si><t>餐費</t></si></sst>'.encode(),
        }
        data = _office("xlsx", **parts)
        client = _client("xlsx", data)
        out = await _run(client, "xlsx")
        self.assertEqual(out.data, data)
        self.assertIn("靜態值", client.post_json.await_args.args[1]["instructions"])

    async def test_named_ranges_cannot_run_calculations(self):
        """篩選和列印會產生內建名稱。只接受指向工作表的靜態範圍，冒用相同名稱的公式要擋下。"""
        book = "xl/workbook.xml"
        for name, value, accepted in (
            ("_xlnm._FilterDatabase", "支出!$A$1:$B$3", True),
            ("_xlnm.Print_Area", "'支出'!$A$1:$B$4", True),
            ("_xlnm.Print_Area", "SUM(支出!$A$1:$B$4)", False),
            ("_xlnm._FilterDatabase", "'[other.xlsx]支出'!$A$1:$B$3", False),
        ):
            with self.subTest(name=name, value=value):
                named = f'<definedNames><definedName name="{name}">{value}</definedName></definedNames>'
                xml = _workbook_parts()[book].replace(b"</sheets>", b"</sheets>" + named.encode())
                data = _office("xlsx", **{book: xml})
                result = await _run(_client("xlsx", data), "xlsx")
                self.assertEqual(bool(result.data), accepted)

    async def test_missing_usage_is_not_free(self):
        client = _client()
        del client.post_json.return_value["usage"]
        out = await _run(client)
        self.assertIsNone(out.part)
        self.assertEqual(out.tool_usd, 0.03)
        self.assertEqual(out.data, _PDF)

    async def test_cancel_during_download_still_cleans_up(self):
        client = _client()
        client.download.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await _run(client)
        client.delete.assert_awaited_once_with(_CONTAINER)

    async def test_unsupported_format_rejected_before_billing(self):
        client = _client()
        with self.assertRaises(ValueError):
            await _run(client, "exe")
        client.post_json.assert_not_awaited()
