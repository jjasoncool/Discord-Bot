"""通知伺服器（`services.notify_server`）的設定：爬蟲打進來要帶的共用密鑰。

架構定位：基礎層（`sys_settings`），不依賴專案內其他模組。上層：`services.notify_server`。下層：無。

介面：`NotifyServerSettings`（`shared_secret`、`bot_url`）；`SECRET_HEADER`：帶密鑰的標頭名（打進 bot 的一方與 bot 共用）；
`WEB_TICKET_HEADER`：Claude 網搜備援的號碼牌標頭（search-mcp 打 bot 網搜轉送端點時帶，bot 照牌記帳）；
`WEB_SEARCH_ARGS_HEADER`：沒有號碼牌（Hermes 叫的）時帶網路搜尋的原始參數，bot 照它認是哪件工作。

規則：
- 密鑰由環境變數 `NOTIFY_SHARED_SECRET` 給；compose 從 `.env` 帶進 bot、scraper、search-mcp，三邊是同一個值。
- 沒設就不驗，只在 bot 啟動時警告一次；但花錢的端點（Claude 網搜轉送 `/websearch`）沒設密鑰就不開，它也不收
  `X-Notify-Secret`，只收 anthropic 套件帶金鑰的標頭（新版是 `Authorization: Bearer`、舊版是 `x-api-key`，值是同一把密鑰）。
- `bot_url`（`NOTIFY_BOT_URL`）給打進 bot 的容器用（search-mcp 經 bot 打 Claude 網搜），例：`http://discord-bot:5000`；
  沒設就不用 Claude 網搜備援。

例外與決策：通知伺服器只在 docker 內網開放、原本沒有任何驗證，爬蟲容器被攻破就能叫 bot 發文，所以加一把共用密鑰。
沒設不擋、只警告，是讓升級順序不受限：先重啟哪一邊都不會讓通知斷掉；要真的擋就把值設上，兩邊重啟後生效。
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


#: 打進 bot 通知伺服器時帶密鑰的標頭
SECRET_HEADER = "X-Notify-Secret"
#: Claude 網搜備援的號碼牌標頭（bot 自己的網搜登記、經 search-mcp 帶回 bot 的轉送端點）
WEB_TICKET_HEADER = "X-Web-Ticket"
#: Hermes 叫 search-mcp 網路搜尋時的原始參數（JSON，只用 ASCII）：沒有號碼牌時，bot 的轉送端點照它認是哪件工作
WEB_SEARCH_ARGS_HEADER = "X-Web-Search-Args"


class NotifyServerSettings(BaseSettings):
    shared_secret: str = ""
    bot_url: str = ""

    model_config = SettingsConfigDict(env_prefix="NOTIFY_", extra="ignore", frozen=True)
