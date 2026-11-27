"""Claude（Anthropic API）的客戶端：全專案唯一叫官方 anthropic 套件的地方。

架構定位：技術層（`llm/client`），依賴標準庫、`llm.preprocess.vision_image`（圖片格式）與官方 anthropic 套件
  （只在 `_sdk_factory` 裡 import）。不認得 Discord、不讀設定檔、不記帳：金鑰由呼叫端交進來，用量原樣交回去，
  記帳在 `services.claude_usage`。上層：search-mcp 的 Claude 網搜備援（`llm.mcp_server.relay_web_fallback`，經 bot 的
  轉送端點，`base_url` 指過去）；`services.llm_service` 的 Claude 路徑（bot 直接打，對話改走 Hermes 後拿掉）。

介面：
- `ClaudeClient(keys=, factory=, base_url=)`：`create(workspace=, model=, system=, messages=, tools=, max_tokens=, effort=,
  extra_headers=, ...)` → `ClaudeReply`；`list_models(workspace)` 列得到的模型（不花錢，狀態面板重測用）。錯誤一律換成
  `ClaudeCallError`。`keys` 是工作區名稱 → 金鑰；`base_url` 預設官方 API，經 bot 轉送時指到轉送端點。
- `to_claude_messages(messages)`：bot 內部的 OpenAI 格式 messages → （system 區塊, Claude 的 messages）。
- `to_claude_tools(tools)`：OpenAI 格式的工具宣告 → Claude 的。
- `image_data_url(value)`：圖 → JPEG 或 PNG 的 data URL（別的格式轉 PNG 第一幀，跟送 Claude 的一樣）。
- `from_claude_message(message)`：Claude 的回應（dict）→ `ClaudeReply`：文字、OpenAI 格式的工具呼叫、要原樣送回的區塊。
- `CLAUDE_BLOCKS_KEY`：assistant 那則訊息上放「Claude 原本回的區塊」的欄位（`llm.client.tool_calls.assistant_message`
  帶著它，下一輪 `to_claude_messages` 原樣送回）。
- `PERSONAL_BLOCK_KEY`：system 區塊上的標記，這塊是個人資料；`create` 把快取點下在它前一塊、送出前拿掉標記。
- `classify_error(exc)` → `ClaudeCallError`（`kind`：見 `ERROR_KINDS`；`local_fallback`、`alert_owner`）；
  `classify_status(status, message, error_code)`：只有狀態碼與錯誤訊息時（轉送端點讀到的上游錯誤）用同一份分類。
- `warm_import()`：先把 anthropic 套件載進來（啟動時丟到執行緒，第一個請求才不會卡住 event loop）。

規則：
- 模型上一輪的回應（思考區塊含簽章、文字、工具呼叫）原封送回，順序不變：新帳號改過或少了會被拒，也會讓模型每輪重想。
  bot 自己組的 assistant 那則（沒有原本的區塊）才照文字與工具呼叫組。
- 同一輪的工具結果併在同一則 user 裡（分開會 400）；連續同角色的訊息併成一則；第一則與最後一則一定要是 user
  （最後一則是 assistant 會被當成接著寫，新模型回 400），不是就丟 ValueError：那是組訊息的程式錯了。
- 不送 temperature／top_p（新模型收到就 400）；思考一律 adaptive，深淺照呼叫端給的 `effort`；一定給 `max_tokens`。
- 固定的 system 最後一塊下快取點（`cache_ttl`）；`cache_tail=True` 時另在最後一則 user 的最後一塊下 5 分鐘快取點
  （同一題的工具輪前綴一路變長，適合；聊天的最近 40 則每則都在滑動，不下）。
- 官方換手（Claude 擋下時改由另一顆接手）預設開：`fallbacks: "default"`；回應裡有換手區塊時，要原樣送回的區塊從最後
  一個換手區塊起算（它前面的思考與工具呼叫是被擋下的那顆的，送回去接手的那顆讀不了），工具呼叫也只取它之後的。
- 一律串流（`get_final_message`）：長輸出不串流，套件會在送出前就拒絕（怕連線閒置被切斷）。
- 金鑰、網址都明確給：不讓套件自己讀 `ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL`（會繞過工作區分流）。金鑰是空的就丟
  `ClaudeCallError(kind="no_key")`，等於這條線不用 Claude。

例外與決策：
- anthropic 套件只在 `_sdk_factory` 裡 import：套件只裝在 search-mcp 的映像（多階段建置），bot 的映像沒有它也照樣載得起來
  （啟動檢查會 import 每個指令模組）；轉換、拒答與錯誤的判斷都只看 dict 與錯誤物件的屬性，測試不必有套件。沒有套件時
  建客戶端丟 `ClaudeCallError("no_sdk")`（要通知群主、改用本地）：bot 直接打 Claude 的那條還在，丟原本的 ImportError
  會讓預扣撤不掉。
- 錯誤分類只看狀態碼、錯誤種類、訊息開頭與 `error_code`：工作區或組織的花費上限、預付額度用完都是 400（訊息開頭分得出來），
  月上限是 429 加 `enforced_spend_limit_reached`；這幾種與 401、403 要通知群主。
"""
from __future__ import annotations

import base64
import copy
import importlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

from llm.preprocess.vision_image import is_universal_image, to_png_first_frame

logger = logging.getLogger(__name__)

#: assistant 那則訊息上放 Claude 原本回的區塊的欄位
CLAUDE_BLOCKS_KEY = "_claude_blocks"
#: system 區塊上的標記：這塊是個人資料（發問者是誰、現在幾點），快取點下在它前一塊、送出前拿掉
PERSONAL_BLOCK_KEY = "_personal"
#: 官方 API 的網址（明確給，不讓套件讀環境變數）
API_BASE_URL = "https://api.anthropic.com"
#: 官方換手要的 beta
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_JPEG_MAGIC = b"\xff\xd8\xff"

#: 錯誤種類 → （要不要改用本地模型, 要不要通知群主）
ERROR_KINDS: dict[str, tuple[bool, bool]] = {
    "no_key": (True, False),          # 這條線沒設金鑰
    "no_sdk": (True, True),           # 這個映像沒有 anthropic 套件（只裝在 search-mcp 的映像）
    "workspace_limit": (True, True),  # 後台工作區的花費上限到了（400）
    "org_limit": (True, True),        # 組織的花費上限到了（400）
    "credit": (True, True),           # 預付額度用完（400）
    "spend_limit": (True, True),      # 月上限（429 enforced_spend_limit_reached）
    "rate_limit": (True, False),      # 一般限流（429，含 ramp limit）
    "overloaded": (True, False),      # 529
    "server": (True, False),          # 其他 5xx、串流途中的錯誤事件
    "auth": (True, True),             # 401、403：金鑰錯或沒權限
    "bad_request": (True, True),      # 其他 4xx：多半是組請求的程式錯了
    "connection": (True, False),
    "timeout": (True, False),
}
_LIMIT_MESSAGES = (
    ("workspace_limit", "you have reached your specified workspace api usage limits"),
    ("org_limit", "you have reached your specified api usage limits"),
    ("credit", "your credit balance is too low"),
)


class ClaudeCallError(Exception):
    """叫 Claude 失敗：`kind` 是 `ERROR_KINDS` 的一種；`status` 是 HTTP 狀態碼（連不上時是 None）。"""

    def __init__(self, kind: str, message: str, *, status: Optional[int] = None, request_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.kind, self.status, self.request_id = kind, status, request_id

    @property
    def local_fallback(self) -> bool:
        return ERROR_KINDS.get(self.kind, (True, True))[0]

    @property
    def alert_owner(self) -> bool:
        return ERROR_KINDS.get(self.kind, (True, True))[1]


def classify_error(exc: BaseException) -> ClaudeCallError:
    """anthropic 套件丟的錯 → `ClaudeCallError`。只看屬性與類別名稱，不 import 套件。"""
    name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    message = str(getattr(exc, "api_message", None) or getattr(exc, "message", None) or exc)
    request_id = getattr(exc, "request_id", None)
    if name == "APITimeoutError":
        return ClaudeCallError("timeout", message, request_id=request_id)
    if status is None:
        kind = "connection" if name == "APIConnectionError" else "server"
        return ClaudeCallError(kind, message, request_id=request_id)
    return classify_status(status, message, getattr(exc, "error_code", None), request_id=request_id)


def classify_status(status: int, message: str, error_code: Optional[str] = None, *,
                    request_id: Optional[str] = None) -> ClaudeCallError:
    """Anthropic 回的 HTTP 錯誤（狀態碼、`error.message`、`error.details.error_code`）→ `ClaudeCallError`。套件丟的錯與
    轉送端點從上游讀到的錯都照這一份分類。"""
    lowered = message.strip().lower()
    if status == 400:
        kind = next((kind for kind, prefix in _LIMIT_MESSAGES if lowered.startswith(prefix)), "bad_request")
    elif status == 429:
        kind = "spend_limit" if error_code == "enforced_spend_limit_reached" else "rate_limit"
    elif status in (401, 403):
        kind = "auth"
    elif status == 529:
        kind = "overloaded"
    elif status >= 500:
        kind = "server"
    else:
        kind = "bad_request"
    return ClaudeCallError(kind, message, status=status, request_id=request_id)


@dataclass(frozen=True)
class ClaudeReply:
    """一次回應：`text` 是所有文字區塊接起來；`tool_calls` 是 OpenAI 格式（沿用 bot 的工具輪）；`blocks` 是下一輪要原樣
    送回的區塊；`model` 是最後實際跑的那顆；`usage` 原樣交回（記帳用）。"""

    text: str
    tool_calls: list[dict[str, Any]]
    blocks: list[dict[str, Any]]
    stop_reason: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)
    refusal_category: Optional[str] = None

    @property
    def refused(self) -> bool:
        return self.stop_reason == "refusal"


def _image_block(data: bytes) -> dict[str, Any]:
    if not is_universal_image(data):
        data = to_png_first_frame(data)
    media = "image/jpeg" if data.startswith(_JPEG_MAGIC) else "image/png"
    return {"type": "image", "source": {"type": "base64", "media_type": media,
                                        "data": base64.b64encode(data).decode("ascii")}}


def image_data_url(value: str) -> str:
    """圖（data URL 或純 base64）→ 一律是 JPEG 或 PNG 的 data URL：跟直接打 Claude 時一樣，別的格式先轉成 PNG 第一幀
    （交給 Hermes 的對話帶圖時用）。"""
    source = _image_block(_decode_image(value))["source"]
    return f"data:{source['media_type']};base64,{source['data']}"


def _decode_image(value: str) -> bytes:
    """data URL 或純 base64 → 原始位元組。"""
    payload = value.split(",", 1)[1] if value.startswith("data:") and "," in value else value
    return base64.b64decode(payload)


def _content_blocks(content: Any) -> list[dict[str, Any]]:
    """user 的內容（字串，或 OpenAI 的 text／image_url 區塊）→ Claude 的區塊；空字串略過。"""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    blocks: list[dict[str, Any]] = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, Mapping):
            continue
        if part.get("type") == "text" and str(part.get("text") or "").strip():
            blocks.append({"type": "text", "text": str(part["text"])})
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), Mapping) else None
            if isinstance(url, str) and url:
                blocks.append(_image_block(_decode_image(url)))
    return blocks


def _assistant_blocks(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    """assistant 那則：有 Claude 原本的區塊就原樣用；沒有（bot 自己組的）才照文字與工具呼叫組。"""
    original = message.get(CLAUDE_BLOCKS_KEY)
    if isinstance(original, list):
        return copy.deepcopy(original)
    blocks = _content_blocks(message.get("content") or "")
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = function.get("arguments") or "{}"
        try:
            parsed = json.loads(arguments) if isinstance(arguments, str) else dict(arguments)
        except (ValueError, TypeError):
            parsed = {}
        blocks.append({"type": "tool_use", "id": str(call.get("id") or ""), "name": str(function.get("name") or ""),
                       "input": parsed if isinstance(parsed, dict) else {}})
    return blocks


def to_claude_messages(messages: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """OpenAI 格式的 messages → （system 區塊, Claude 的 messages）。規則見模組說明。"""
    system: list[dict[str, Any]] = []
    turns: list[dict[str, Any]] = []

    def add(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": blocks})

    for message in messages:
        role = message.get("role")
        if role == "system":
            text = str(message.get("content") or "")
            if text.strip():
                system.append({"type": "text", "text": text})
        elif role == "assistant":
            add("assistant", _assistant_blocks(message))
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": str(message.get("tool_call_id") or ""),
                          "content": str(message.get("content") or "")}])
        else:
            images = [_image_block(base64.b64decode(b64)) for b64 in message.get("images") or []]
            add("user", images + _content_blocks(message.get("content")))
    if not turns or turns[0]["role"] != "user" or turns[-1]["role"] != "user":
        raise ValueError("Claude 的 messages 第一則與最後一則都要是 user")
    return system, turns


def to_claude_tools(tools: Optional[Sequence[Mapping[str, Any]]]) -> list[dict[str, Any]]:
    """OpenAI 格式（`{"type": "function", "function": {...}}`）→ Claude 的工具宣告。"""
    converted = []
    for tool in tools or []:
        function = tool.get("function") or {}
        converted.append({"name": str(function.get("name") or ""), "description": str(function.get("description") or ""),
                          "input_schema": function.get("parameters") or {"type": "object", "properties": {}}})
    return converted


def from_claude_message(message: Mapping[str, Any]) -> ClaudeReply:
    """Claude 的回應（`Message.to_dict()`）→ `ClaudeReply`。有換手區塊時，要送回的區塊從最後一個換手區塊起算。"""
    content = [dict(block) for block in message.get("content") or [] if isinstance(block, Mapping)]
    handoffs = [index for index, block in enumerate(content) if block.get("type") == "fallback"]
    if handoffs:
        cut = handoffs[-1]
        # 被擋下的那顆寫的思考與工具呼叫不送回（接手的那顆讀不了）；它寫到一半的文字也不算回答
        after = content[cut:]
        content = [block for block in content[:cut] if block.get("type") not in ("thinking", "redacted_thinking", "tool_use")] \
            + after
    else:
        after = content
    text = "".join(str(block.get("text") or "") for block in after if block.get("type") == "text")
    calls = [{"id": str(block.get("id") or ""), "type": "function",
              "function": {"name": str(block.get("name") or ""),
                           "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False)}}
             for block in after if block.get("type") == "tool_use"]
    details = message.get("stop_details") if isinstance(message.get("stop_details"), Mapping) else {}
    return ClaudeReply(text=text, tool_calls=calls, blocks=content, stop_reason=str(message.get("stop_reason") or ""),
                       model=str(message.get("model") or ""), usage=dict(message.get("usage") or {}),
                       refusal_category=details.get("category"))


def warm_import() -> bool:
    """先把 anthropic 套件載進來；沒裝（映像還沒重建）回 False。"""
    try:
        importlib.import_module("anthropic")
    except ImportError:
        return False
    return True


def _sdk_factory(api_key: str, *, timeout: float, max_retries: int, base_url: str = API_BASE_URL) -> Any:
    import anthropic   # 只在這裡 import（見模組說明的例外與決策）

    return anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=max_retries)


class ClaudeClient:
    def __init__(self, *, keys: Mapping[str, str], factory: Optional[Callable[..., Any]] = None,
                 timeout: float = 600.0, max_retries: int = 1, base_url: str = API_BASE_URL) -> None:
        self._keys = dict(keys)
        self._factory = factory or _sdk_factory
        self._timeout = timeout
        self._max_retries = max_retries
        self._base_url = base_url
        self._sdk: dict[str, Any] = {}

    def has_key(self, workspace: str) -> bool:
        return bool(self._keys.get(workspace))

    def _client(self, workspace: str) -> Any:
        key = self._keys.get(workspace)
        if not key:
            raise ClaudeCallError("no_key", f"{workspace} 工作區沒有設 Claude 金鑰")
        if workspace not in self._sdk:
            try:
                self._sdk[workspace] = self._factory(key, timeout=self._timeout, max_retries=self._max_retries,
                                                     base_url=self._base_url)
            except ImportError as exc:     # 這個映像沒裝套件：當成這條線不能用，呼叫端照常撤銷預扣、改用本地
                raise ClaudeCallError("no_sdk", f"這個映像沒有 anthropic 套件：{exc}") from exc
        return self._sdk[workspace]

    async def list_models(self, workspace: str) -> list[str]:
        """這把金鑰看得到的模型 id（模型清單端點不收費）。"""
        client = self._client(workspace)
        try:
            page = await client.models.list(limit=100)
        except Exception as exc:   # 邊界：套件丟的錯一律換成 ClaudeCallError
            raise classify_error(exc) from exc
        return [str(model.id) for model in page.data]

    async def create(self, *, workspace: str, model: str, system: Sequence[Mapping[str, Any]],
                     messages: Sequence[Mapping[str, Any]], max_tokens: int, effort: str,
                     tools: Optional[Sequence[Mapping[str, Any]]] = None, tool_choice: Optional[Mapping[str, Any]] = None,
                     cache_ttl: str = "1h", cache_tail: bool = False, fallbacks: bool = True,
                     extra_headers: Optional[Mapping[str, str]] = None) -> ClaudeReply:
        """送一次請求（Claude 格式的 system 與 messages，`to_claude_messages` 轉好的）。`extra_headers`：另外帶的
        請求標頭（經 bot 轉送端點時給它看的，例：Claude 網搜備援的號碼牌）。"""
        client = self._client(workspace)
        system_blocks = copy.deepcopy(list(system))
        # 快取點下在最後一塊共用的：個人資料（`PERSONAL_BLOCK_KEY`）放在後面、不進快取，大家才共用同一份
        shared = [index for index, block in enumerate(system_blocks) if not block.pop(PERSONAL_BLOCK_KEY, False)]
        if shared:
            system_blocks[shared[-1]]["cache_control"] = {"type": "ephemeral", "ttl": cache_ttl}
        turns = copy.deepcopy(list(messages))
        if cache_tail and turns and turns[-1]["content"]:
            turns[-1]["content"][-1]["cache_control"] = {"type": "ephemeral", "ttl": "5m"}
        params: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": turns,
                                  "thinking": {"type": "adaptive"}, "output_config": {"effort": effort}}
        if system_blocks:
            params["system"] = system_blocks
        if tools:
            params["tools"] = list(tools)
            if tool_choice:
                params["tool_choice"] = dict(tool_choice)
        betas: list[str] = []
        if fallbacks:
            betas.append(FALLBACK_BETA)
            params["fallbacks"] = "default"
        if extra_headers:
            params["extra_headers"] = dict(extra_headers)
        try:
            async with client.beta.messages.stream(betas=betas, **params) as stream:
                message = await stream.get_final_message()
        except ClaudeCallError:
            raise
        except Exception as exc:   # 邊界：套件丟的錯一律換成 ClaudeCallError，呼叫端只認這一種
            raise classify_error(exc) from exc
        return from_claude_message(message.to_dict())
