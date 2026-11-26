"""通知伺服器（`services.notify_server`）的設定：爬蟲打進來要帶的共用密鑰。

架構定位：基礎層（`sys_settings`），不依賴專案內其他模組。上層：`services.notify_server`。下層：無。

介面：`NotifyServerSettings`（`shared_secret`、`bot_url`）；`SECRET_HEADER`：帶密鑰的標頭名（打進 bot 的一方與 bot 共用）。

規則：
- 密鑰由環境變數 `NOTIFY_SHARED_SECRET` 給；compose 從 `.env` 帶進 bot 與 scraper 兩個容器，兩邊是同一個值。
- 沒設就不驗，只在 bot 啟動時警告一次；但花錢的端點（Claude 網搜代查）沒設密鑰就不開。
- `bot_url`（`NOTIFY_BOT_URL`）給打進 bot 的容器用（search-mcp 請 bot 代查 Claude 網搜），例：`http://discord-bot:5000`；
  沒設就不請 bot 代查。

例外與決策：通知伺服器只在 docker 內網開放、原本沒有任何驗證，爬蟲容器被攻破就能叫 bot 發文，所以加一把共用密鑰。
沒設不擋、只警告，是讓升級順序不受限：先重啟哪一邊都不會讓通知斷掉；要真的擋就把值設上，兩邊重啟後生效。
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


#: 打進 bot 通知伺服器時帶密鑰的標頭
SECRET_HEADER = "X-Notify-Secret"


class NotifyServerSettings(BaseSettings):
    shared_secret: str = ""
    bot_url: str = ""

    model_config = SettingsConfigDict(env_prefix="NOTIFY_", extra="ignore", frozen=True)
