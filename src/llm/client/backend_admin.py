"""哪家後端掛哪個 admin、對話請求的思考設定怎麼寫、出錯時看哪些端點，只在這裡決定；通用流程（`http_client`、服務層）不出現廠商名字。

架構定位：技術層（llm/client）。上層：建 `LlmHttpClient` 的地方（LLMService、SafeLLMEmbedding、HttpReranker、LlmProxy）；
  組對話請求、抓狀態快照的 `LLMService`。下層：各家的 admin 模組（`lemonade_admin`、`ollama_admin`）。

介面：
- `admin_for(backend, host, *, heal_load_timeout)`：回那家後端的 `BackendAdmin`；沒有專屬功能的後端（vLLM、不認得的名字）回 None，
  `LlmHttpClient` 就不拆信封、不重載，服務層也不載入、不卸載。
- `chat_style_for(backend)`：回那家的 `ChatStyle`，把思考開關、強度、思考預算與每次請求的閒置卸載、上下文長度、重複懲罰
  翻成那家認得的欄位；`reasoning_key` 是回應裡思考放的鍵，工具輪把思考放回 assistant 訊息也用同一個鍵。
- `snapshot_probes(backend)`：對話失敗時抓狀態快照要打的唯讀端點 (log 裡的標籤, 路徑)；沒登記的後端回空。

規則：
- 介面照能力定（拆信封、重載、確認載入、卸載、列模型、格子與顯示卡用量、釘選），實作照廠商各一個 class、只實作它有的；兩家的呼叫方式一字不差就共用，不複製。
- 新後端有專屬功能：加一個 admin 模組、在這裡登記一行；沒有就什麼都不用加。
- 思考開關與強度只在設定檔頂層設（`think`、`reasoning_effort`）。寫法照「誰讀這個欄位」分、不照廠商分：`enable_thinking`、
  `reasoning_effort` 是模型模板的變數，Lemonade 與 vLLM 都把 `chat_template_kwargs` 原樣交給模板，共用 `TemplateStyle`
  （Lemonade 用它的子類 `LlamaCppStyle`，多送思考預算）；
  Ollama 的 OpenAI 相容端點沒有模板參數，寫法在 `ollama_admin.OllamaChatStyle`。設定檔 extra_body 裡的思考設定與那家收不到的欄位
  由寫法拿掉，呼叫端照 `dropped` 記警告。
- 思考預算（思考寫到幾個 token 就強制收尾、在同一個請求裡接著寫回答）是 llama.cpp server 自己的欄位：Lemonade 底下跑的就是它，
  用 `LlamaCppStyle`（模板變數再加預算）；vLLM、Ollama、不認得的後端不帶，列進收不到的參數。關著思考一律不帶。
  預算只由呼叫端每個請求給，設定檔 extra_body 寫了預算欄位一樣拿掉（Ollama 的端點不認得這些欄位，送了也不切，不另外拿）。
- 後端名字、`isinstance(…, LemonadeAdmin)` 這類判斷只寫在這裡與各家的 admin 模組（`test_shared_conventions` 守衛擋）。

例外與決策：
- 寫法不掛在 admin 上：vLLM 沒有 admin，None 代表「沒有管理 API」（不拆信封、不載入、不卸載）；為了寫法給它一個 admin，
  卸載會回報成功卻沒卸，產圖以為顯示卡空了。
- 不認得的後端（含讀不到設定檔）用模板變數的寫法：llama.cpp、vLLM 都認得，其他伺服器多半略過不認得的欄位。
- 思考的鍵 `reasoning_content` 是 llama.cpp 的。vLLM 新版的回應只給 `reasoning`（送進去的兩個鍵都收）、舊版只給
  `reasoning_content`，部署哪一版還不知道，先跟著模板變數的寫法；換成 vLLM 前先核對那一版，新版要給它自己的寫法。
"""
from __future__ import annotations

from typing import Any, Protocol

from llm.client.http_client import BackendAdmin
from llm.client.lemonade_admin import LemonadeAdmin
from llm.client.ollama_admin import OllamaAdmin, OllamaChatStyle


def admin_for(backend: str | None, host: str, *, heal_load_timeout: float = 120.0) -> BackendAdmin | None:
    if backend == "lemonade":
        return LemonadeAdmin(host, heal_load_timeout=heal_load_timeout)
    if backend == "ollama":
        return OllamaAdmin(host)
    return None


class ChatStyle(Protocol):
    """一種對話請求的寫法。"""

    #: 回應的 message 裡思考放在哪個鍵；送回去時 assistant 訊息的思考也放這個鍵，那家才會交給模板
    reasoning_key: str

    def apply(self, body: dict[str, Any], *, think: bool, reasoning_effort: str | None,
              keep_alive: str | None, repeat_penalty: float | None, num_ctx: int | None,
              reasoning_budget: int | None = None, budget_message: str = "") -> list[str]:
        """把設定寫進 body（呼叫端給的是複本，可以直接改）；回這種寫法收不到、沒寫進去的參數名稱。
        `reasoning_budget`：思考最多幾個 token，到了先插 `budget_message` 再收尾；None 是不設。"""
        ...

    def dropped(self, extra_body: dict[str, Any]) -> list[str]:
        """設定檔 extra_body 裡 `apply` 會拿掉的欄位：思考設定（改由頂層決定）與這家收不到的欄位。"""
        ...


#: llama.cpp server 每個請求收的思考預算欄位（`thinking_budget_tokens` 是別名）。只由呼叫端每個請求給：設定檔 extra_body
#: 寫了會讓每個開著思考的請求都被切，所以各寫法先拿掉、列進 `dropped`
_BUDGET_KEYS = ("reasoning_budget_tokens", "thinking_budget_tokens", "reasoning_budget_message")


class TemplateStyle:
    """模型模板變數：思考開關與強度放進 `chat_template_kwargs`，伺服器原樣交給模板。"""

    _KEYS = ("enable_thinking", "reasoning_effort")
    reasoning_key = "reasoning_content"

    def apply(self, body: dict[str, Any], *, think: bool, reasoning_effort: str | None,
              keep_alive: str | None, repeat_penalty: float | None, num_ctx: int | None,
              reasoning_budget: int | None = None, budget_message: str = "") -> list[str]:
        for key in _BUDGET_KEYS:
            body.pop(key, None)
        kwargs = {key: value for key, value in (body.get("chat_template_kwargs") or {}).items() if key not in self._KEYS}
        kwargs["enable_thinking"] = bool(think)
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        body["chat_template_kwargs"] = kwargs
        # 閒置卸載由 release_model 明確做；上下文長度在載入模型時定（admin 的 model_load_options）
        return [name for name, value in (("keep_alive", keep_alive), ("repeat_penalty", repeat_penalty),
                                         ("num_ctx", num_ctx), ("reasoning_budget", _budget_if_thinking(think, reasoning_budget)))
                if value is not None]

    def dropped(self, extra_body: dict[str, Any]) -> list[str]:
        kwargs = extra_body.get("chat_template_kwargs") or {}
        return ([f"chat_template_kwargs.{key}" for key in self._KEYS if key in kwargs]
                + [key for key in _BUDGET_KEYS if key in extra_body])


class LlamaCppStyle(TemplateStyle):
    """llama.cpp server：模板變數之外，思考預算寫成它每個請求收的 `reasoning_budget_tokens`、`reasoning_budget_message`。
    預算到了，server 在思考裡插入那句話與思考結束標記，模型在同一個請求裡接著寫回答；模板認不得思考標記時 server 不設預算。"""

    def apply(self, body: dict[str, Any], *, think: bool, reasoning_effort: str | None,
              keep_alive: str | None, repeat_penalty: float | None, num_ctx: int | None,
              reasoning_budget: int | None = None, budget_message: str = "") -> list[str]:
        ignored = super().apply(body, think=think, reasoning_effort=reasoning_effort, keep_alive=keep_alive,
                                repeat_penalty=repeat_penalty, num_ctx=num_ctx)
        budget = _budget_if_thinking(think, reasoning_budget)
        if budget is not None:
            body["reasoning_budget_tokens"] = budget
            if budget_message:
                body["reasoning_budget_message"] = budget_message
        return ignored


def _budget_if_thinking(think: bool, reasoning_budget: int | None) -> int | None:
    """關著思考不帶預算：沒有思考可切。"""
    return reasoning_budget if think else None


_TEMPLATE_STYLE = TemplateStyle()
#: 寫法跟模板變數不同的後端；其餘（vLLM、不認得的）都用模板變數
_CHAT_STYLES: dict[str, ChatStyle] = {"ollama": OllamaChatStyle(), "lemonade": LlamaCppStyle()}


def chat_style_for(backend: str | None) -> ChatStyle:
    return _CHAT_STYLES.get(backend or "", _TEMPLATE_STYLE)


#: 某個端點不存在由 `admin_get` 收成 dict，不影響其他端點
_SNAPSHOT_PROBES: dict[str, tuple[tuple[str, str], ...]] = {
    # health 看當下載了哪些模型、system-info 看後端 recipe
    "lemonade": (("health", "/api/v1/health"), ("system_info", "/api/v1/system-info")),
    # /api/ps 看已載的模型、各自的 VRAM 與 TTL 倒數；/api/tags 補註冊表
    "ollama": (("ps", "/api/ps"), ("tags", "/api/tags")),
    # 一個行程一個模型、沒有 swap，只能看活著沒、服務哪個模型
    "vllm": (("health", "/health"), ("models", "/v1/models")),
}


def snapshot_probes(backend: str | None) -> tuple[tuple[str, str], ...]:
    return _SNAPSHOT_PROBES.get(backend or "", ())
