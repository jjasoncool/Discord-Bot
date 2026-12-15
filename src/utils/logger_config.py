"""統一的日誌配置：所有 log 的去向都寫在 `settings/logging.json`（Python 標準 dictConfig 格式）。

- 一般模組一律 `logger = logging.getLogger(__name__)`：名稱就是模組路徑（例：`llm.ambient.ambient_reply`），
  設定檔可以依前綴分類——要把某一類拆到獨立檔、調等級、靜音，改 json 重啟即可，不動程式碼。
- 刻意獨立的「類別」logger（`article_monitor`、`llm_anomaly`）也定義在設定檔裡。
- 測試模式（`test/__init__.py` 設 `APP_TEST_LOG_FILE`，或 `started_for_tests` 從進入點認出在跑測試）：所有檔案
  handler 改寫到同一個測試 log，不把假紀錄混進正式 log。進了測試模式就不再出來；先照正式設定套用過、之後才進入的
  （腳本先 import 專案模組、再 import 測試）會重新套用。
- import 本模組就會套用設定（重複呼叫不會重複加 handler），任何入口都不會漏掉。
"""
import copy
import json
import logging
import logging.config
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from sys_settings.paths import LOGS_DIR, SETTINGS_DIR

load_dotenv()

LOG_DIR = str(LOGS_DIR)
CONFIG_PATH = SETTINGS_DIR / "logging.json"

#: 測試執行時（由 `test/__init__.py` 設定）所有 log 檔改寫到這一個檔，不把假紀錄混進正式 log
TEST_LOG_ENV = "APP_TEST_LOG_FILE"
#: 從進入點認出在跑測試、環境變數還沒設時用的檔名（跟 test 套件設的同一個）
TEST_LOG_NAME = "test_run.log"
#: 這幾個套件當進入點（`python -m …`）就是在跑測試
_TEST_ENTRY_PACKAGES = ("unittest", "pytest", "test")

#: 刻意獨立的類別 logger（去向定義在 settings/logging.json）
ARTICLE_MONITOR_LOGGER = "article_monitor"
LLM_ANOMALY_LOGGER = "llm_anomaly"

_configured = False
#: 上次套用的測試 log 檔名（正式設定是 None）；跟現在的不同就要重新套用
_applied_test_log = None
#: 進了測試模式就記住：測試把環境變數清掉之後，再套用設定也不會回到正式 log
_test_log_name = None


def started_for_tests(main=None) -> bool:
    """這個行程是不是為了跑測試開的：進入點是 `python -m unittest`／`pytest`／`test.…`，或直接跑 `test_*.py`、`it_*.py`。

    測試模組不一定經過 test 套件：`discover` 沒給 `-t .`、直接跑測試檔、在 test 資料夾裡跑，都是把模組當頂層
    import，test 套件根本沒載入，只靠它設的環境變數會漏。`main` 給測試換假的 `__main__`。"""
    main = sys.modules.get("__main__") if main is None else main
    spec = getattr(main, "__spec__", None)
    if spec is not None and spec.name.split(".")[0] in _TEST_ENTRY_PACKAGES:
        return True
    return os.path.basename(getattr(main, "__file__", None) or "").startswith(("test_", "it_"))


def redirected_log_name():
    """測試模式下要改寫到的檔名；正式執行回 None。從進入點認出來的也設進環境變數，測試開的子行程跟著寫測試 log。"""
    global _test_log_name
    if _test_log_name is None:
        name = os.getenv(TEST_LOG_ENV)
        if not name and started_for_tests():
            name = os.environ[TEST_LOG_ENV] = TEST_LOG_NAME
        _test_log_name = name or None
    return _test_log_name


def build_config(raw: dict, *, log_dir: str = LOG_DIR, test_log_name=None, level=None,
                 root_handlers=None) -> dict:
    """把設定檔內容轉成可直接交給 dictConfig 的 dict（不碰全域狀態，方便測試）。

    `root_handlers`：換掉 root 的去向。給同一個容器裡另開的行程用（例如 MCP server、手動跑的工具）：
    兩個行程寫同一個輪替檔，輪替時會互相蓋掉，所以那個行程的 root 改寫自己的檔。類別 logger 不往 root 傳、自己掛著
    bot 的檔（`llm_anomaly.log` 這類），那幾個檔也換成同一組去向。
    """
    config = copy.deepcopy(raw)
    for handler in config.get("handlers", {}).values():
        if "filename" in handler:
            handler["filename"] = os.path.join(log_dir, test_log_name or handler["filename"])
    if test_log_name:
        # 測試模式只寫測試 log 檔，不印到畫面：啟動 gate 的畫面輸出就是 docker logs，測試故意製造的 ERROR
        # 會被當成 bot 出錯；unittest 自己的失敗報告走 stderr，不受影響
        screen = {name for name, handler in config.get("handlers", {}).items() if "filename" not in handler}
        for section in [config.get("root", {}), *config.get("loggers", {}).values()]:
            if "handlers" in section:
                section["handlers"] = [h for h in section["handlers"] if h not in screen]
    if level:
        config.setdefault("root", {})["level"] = level
    if root_handlers is not None:
        config.setdefault("root", {})["handlers"] = list(root_handlers)
        files = {name for name, handler in config.get("handlers", {}).items() if "filename" in handler}
        for section in config.get("loggers", {}).values():
            if files & set(section.get("handlers", [])):
                swapped = [target for name in section["handlers"]
                           for target in (root_handlers if name in files else [name])]
                section["handlers"] = list(dict.fromkeys(swapped))
    return config


def configure_logging(force: bool = False, *, root_handlers=None) -> None:
    """套用 settings/logging.json；環境變數 LOG_LEVEL 可覆寫 root 等級。`root_handlers` 見 `build_config`。

    套用過就不再套用，除非這之後才進了測試模式：那時正式 log 的 handler 已經掛上，不重新套用測試會寫進去。"""
    global _configured, _applied_test_log
    test_log = redirected_log_name()
    if _configured and not force and test_log == _applied_test_log:
        return
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    level = os.getenv("LOG_LEVEL", "").upper() or None
    logging.config.dictConfig(build_config(raw, test_log_name=test_log, level=level,
                                           root_handlers=root_handlers))
    _configured = True
    _applied_test_log = test_log


def get_article_monitor_logger() -> logging.Logger:
    """文章／爬蟲監控類別 logger（獨立寫 article_monitor.log，也輸出到畫面）。"""
    return logging.getLogger(ARTICLE_MONITOR_LOGGER)


def get_llm_anomaly_logger() -> logging.Logger:
    """LLM 異常回應的完整 raw dump（獨立寫 llm_anomaly.log，不輸出到畫面、不混進主 log）。"""
    return logging.getLogger(LLM_ANOMALY_LOGGER)


configure_logging()
