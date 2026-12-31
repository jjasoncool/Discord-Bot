"""全站時區：所有服務跑在同一台機器、同一個時區，不應各自硬編。

原本專案有 8 處各自寫 `timezone(timedelta(hours=8))`（`TAIPEI_TZ` / `_TAIPEI_TZ` /
`TZ_UTC8` / `SERVER_TZ` 四種命名），而 `AskAICommandSettings.taipei_utc_offset_hours`
是唯一可設定的來源、卻只有 /askai 一處在用——真去改那個設定值，只有它會跟著動。
收斂成單一來源後，要調整就只有這裡一個地方。

**唯一的例外是 scraper 容器**：它掛的是 `./src/scraper` → `/app`，根目錄看不到
`sys_settings`，所以 `scraper/tools/extract_fingerprint.py` 只能自己保留一份
（那裡有註解指回本檔）。要真正共用得改 compose 掛載，代價大於收益；兩邊都吃
compose 的 `TZ=Asia/Taipei`，實務上不會分岔。

每天的維護時段（`MAINTENANCE_START`～`MAINTENANCE_END`、`in_maintenance`）也放這裡：避開它的背景工作共用同一份。
`busy_hours` 把維護時段與夜間工作的兩個時段合起來問一次，給要挑空檔做的事用（主機上的 Hermes 升版腳本進 bot 容器問它）。

若日後要處理其他國家的資料（例如非 UTC+8 的遊戲伺服器公告），**不要改這個值**——
那屬於「那份資料宣告的時區」，應該在該處另立常數，而不是把全站時區跟著搬。
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings


class TimeSettings(BaseSettings):
    """全站時區與啟動檢查時限。"""

    app_utc_offset_hours: int = 8
    # 多個容器同時冷啟動會搶 CPU，留足檢查時間，也避免卡住時永遠無法重啟。
    startup_gate_timeout_seconds: int = Field(default=600, gt=0)


TIME_SETTINGS = TimeSettings()

#: 全站共用時區物件。需要 `datetime.now(...)` / `astimezone(...)` 時一律用它。
APP_TZ = timezone(timedelta(hours=TIME_SETTINGS.app_utc_offset_hours))

#: 每天的維護時段（本機時間）：人格萃取、persona agent 長時間用顯示卡，這段時間不跑會搶顯示卡或動模型的背景工作
MAINTENANCE_START, MAINTENANCE_END = time(4, 0), time(7, 30)


def in_maintenance(now: datetime) -> bool:
    """`now`（任何時區）換成本機時間後是不是在維護時段裡。"""
    return MAINTENANCE_START <= now.astimezone(APP_TZ).time() < MAINTENANCE_END


def busy_hours(now: Optional[datetime] = None, lead_seconds: float = 0) -> Optional[str]:
    """現在是不是在夜間工作或每日維護的時段裡，或 `lead_seconds` 秒內就到：回那個時段的名字，都不是回 None。

    主機上的 Hermes 升版腳本進 bot 容器照這個名字、`lead_seconds` 與印出來的時段名稱問：改了要在主機跑 `scripts/test`
    （它問的是正在跑的 bot，bot 重啟之後才驗得到）。
    """
    # 夜間工作的時段跟著它的設定走；在這裡才 import，這個模組不必為了一個函式在載入時就拉進整份 LLM 設定
    from sys_settings.llm_settings import KnowledgeJobSettings

    now = (now or datetime.now(APP_TZ)).astimezone(APP_TZ)
    jobs = KnowledgeJobSettings()
    windows = (
        ("每日維護（{}～{}）", (MAINTENANCE_START.hour, MAINTENANCE_START.minute),
         (MAINTENANCE_END.hour, MAINTENANCE_END.minute), in_maintenance(now)),
        ("夜間工作（晚上那輪 {}～{}）", *jobs.evening_window, None),
        ("夜間工作（早上那輪 {}～{}）", *jobs.morning_window, None),
    )
    minute = now.hour * 60 + now.minute + now.second / 60
    for label, start, end, inside in windows:
        begins, ends = start[0] * 60 + start[1], end[0] * 60 + end[1]
        if inside is None:
            inside = begins <= minute < ends
        # 離這個時段下一次開始還有幾分鐘
        if inside or ((begins - minute) % 1440) * 60 <= lead_seconds:
            return label.format(f"{start[0]:02d}:{start[1]:02d}", f"{end[0]:02d}:{end[1]:02d}")
    return None
