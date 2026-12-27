"""單元測試套件。

import 這個套件時就進入「測試模式」：所有 log 檔（含 prompt 除錯檔）改寫到
`/logs/test_run.log`（見 `utils.logger_config.TEST_LOG_ENV`），啟動 gate 與手動跑測試
都不會把假紀錄混進正式 log。整合測試（`test/integration/it_*.py`）也在這個套件底下，一併適用。
跑單元測試時（`_is_test_run`）另外把會碰正式資料的東西換成這次專用的暫存檔或直接擋下、拿掉 Claude 金鑰與 bot 打
search-mcp 的金鑰，理由寫在下面各段；整合測試不套這些。每個測試檔要在專案模組之前 `import test`，用什麼指令跑都套得上。
"""
import os
import sys

os.environ.setdefault("APP_TEST_LOG_FILE", "test_run.log")



def _is_test_run(modules, argv) -> bool:
    """匯入測試套件預設隔離，只有明確執行整合腳本才保留正式環境。

    臨時驗收腳本可能先載入 test 再載入 unittest。只看當下已載入的模組會讓測試寫入正式資料。
    """
    if "unittest" in modules:
        return True
    for index, arg in enumerate(argv[1:], start=1):
        if arg == "-m":
            module = argv[index + 1] if index + 1 < len(argv) else ""
            package, _, name = module.rpartition(".")
            return not (package == "test.integration" and name.startswith("it_"))
        if arg in ("-c", "-"):
            return True
        if not arg.startswith("-"):
            path = os.path.abspath(arg)
            return not (os.path.dirname(path) == os.path.join(os.path.dirname(__file__), "integration")
                        and os.path.basename(path).startswith("it_") and path.endswith(".py"))
    return True


_TEST_RUN = _is_test_run(sys.modules, getattr(sys, "orig_argv", ()))

# 跑單元測試時（啟動 gate、手動 unittest），GPU 閘門的跨行程鎖檔換成這次專用的暫存檔：
# 用正式的鎖檔會跟執行中的 bot 互相排隊。手動抽查腳本（test/integration/it_*.py）
# 不經過 unittest，照樣用正式的鎖檔跟 bot 一起排隊（手動抽查也該和 bot 排隊，不然會互搶 GPU）。
# 要蓋掉、不能 setdefault：容器的環境變數已經把 LEMONADE_GPU_LOCK_PATH 指到和 search-mcp 共用的正式鎖檔
if _TEST_RUN:
    import atexit
    import shutil
    import tempfile

    _lock_dir = tempfile.mkdtemp(prefix="gpu_lock_")
    atexit.register(shutil.rmtree, _lock_dir, True)
    os.environ["LEMONADE_GPU_LOCK_PATH"] = os.path.join(_lock_dir, "gpu.lock")
    # 狀態檔（settings/runtime/*.json）改寫前的備份也換到暫存目錄：測試用假路徑寫檔，備份不該進正式的 /logs
    os.environ["RUNTIME_BACKUP_DIR"] = os.path.join(_lock_dir, "runtime_backup")
    # Hermes 的身分檔也換到暫存目錄：容器裡 /hermes 掛的是正式的 Hermes 設定目錄，測試開預設 profile 的工作會寫它
    os.environ["HERMES_SOUL_PATH"] = os.path.join(_lock_dir, "hermes", "SOUL.md")
    # LLM 設定檔改寫前的備份也一樣：正式的那份當天有備份就不再備，測試的假備份會讓群主那天第一次改沒有備份
    os.environ["LLM_CONFIG_BACKUP_DIR"] = os.path.join(_lock_dir, "llm_config_backup")

_SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

# 一定要在設定環境變數之後才 import：import 當下就會套用 settings/logging.json
from utils.logger_config import configure_logging  # noqa: E402

configure_logging()

if _TEST_RUN:
    # 市集資料庫（商品與交易的正本）的共用連線也換成這次專用的暫存檔：測試漏了注入資料庫時，
    # 寫到的是暫存檔，不會在正式的 services/market.db 開出一個新檔或寫進假交易
    from pathlib import Path  # noqa: E402

    from services import market_db as _market_db  # noqa: E402

    _market_db.MARKET_DB = Path(_lock_dir) / "market.db"

    # 模型回答換字的統計同理：/askai、插話、日記的流程測試都會經過 model_text，不能記進正式的統計檔
    from utils import chinese_text as _chinese_text  # noqa: E402

    _chinese_text.MODEL_TEXT_STATS_PATH = str(Path(_lock_dir) / "model_text_stats.json")

    # Postgres 一般表的存放（Claude 用量帳、乾爹串、Hermes 工作、讀圖的字、夜間資料庫，之後新加的也一樣）沒注入假的
    # 資料庫就直接丟錯：漏了替身的測試不能讀寫正式的表。擋在共用元件一處，新的存放不用再加一段
    from utils import pg_store as _pg_store  # noqa: E402

    def _no_real_pg_db():
        raise RuntimeError("測試沒有注入假的資料庫：不能碰正式的 Postgres 表")

    _pg_store.default_db = _no_real_pg_db

    # 主控台會改寫 LLM 設定檔（模型、常駐清單）：漏了暫存路徑的測試寫正式的檔直接丟錯，不會改到 bot 正在讀的設定
    from sys_settings import llm_settings as _llm_settings  # noqa: E402

    _llm_settings._BLOCK_REAL_WRITES = True

    # 模型常駐的執行狀態（停用、正在做、量到的佔用、bot 釘過的）也換到暫存檔：漏了替身的測試不會改到正式的停用狀態
    from services import model_residency as _model_residency  # noqa: E402

    _model_residency.RESIDENCY_FILE = str(Path(_lock_dir) / "model_residency.json")

    # Claude 帳的結算日（群主在主控台設的）也換到暫存檔：測試設結算日不會改到正式的那天
    from services import claude_usage as _claude_usage  # noqa: E402

    _claude_usage.BILLING_PATH = str(Path(_lock_dir) / "claude_billing.json")

    # 給 search-mcp 的群友名字片段也寫到暫存檔
    from llm.persona import member_names as _member_names  # noqa: E402

    _member_names.MEMBER_NAME_PARTS_PATH = str(Path(_lock_dir) / "member_name_parts.json")
    # 測試不拿真的 Claude 金鑰：容器的環境變數有正式的金鑰，漏了替身的測試打不到 API、扣不到錢
    for _key in [key for key in os.environ if key.startswith(("CLAUDE_", "ANTHROPIC_", "OPENAI_"))]:
        del os.environ[_key]
    # bot 與 search-mcp 之間的金鑰也拿掉：bot 的網路搜尋沒有金鑰就不送出，漏了替身的測試打不到正式的 search-mcp
    # （它會真的去查 SearXNG）；要測這條路的測試自己給假的金鑰
    os.environ.pop("NOTIFY_SEARCH_RELAY_KEY", None)
    # 瀏覽器備援的瀏覽器服務指到連不上的位址：漏了替身的測試不會真的請瀏覽器去開搜尋引擎的頁面
    os.environ["WEB_BROWSER_CAMOFOX_URL"] = "http://127.0.0.1:9"

#: 靠真實時間、又換不成假時鐘的測試（流程裡夾著真的執行緒 IO，假時鐘沒辦法知道該什麼時候撥時間）掛這個：
#: 啟動 gate（compose 設 APP_STARTUP_GATE=1）跳過，手動跑與 CI 照跑。容器啟動時其他服務在搶 CPU，
#: 這類測試會把幾十毫秒的誤差判成失敗，bot 就多等一輪 gate。能用 `test.fake_clock.FakeClock` 的就不要掛這個。
import unittest  # noqa: E402

_IN_STARTUP_GATE = os.environ.get("APP_STARTUP_GATE") == "1"
timing_sensitive = unittest.skipIf(_IN_STARTUP_GATE, "靠真實時間，啟動 gate 不跑；手動與 CI 照跑")
#: gate 清單裡的模組夾帶的行為測試（開子行程這類）掛這個：gate 只為了擋「起不來」，這類交給完整測試。
not_in_gate = unittest.skipIf(_IN_STARTUP_GATE, "行為測試，不是啟動守衛；啟動 gate 不跑，手動與 CI 照跑")


def assert_only_in_debug(case, records, words, summary):
    """守「查詢字、網址只記在 DEBUG」：`records` 是 `assertLogs(..., "DEBUG")` 收到的紀錄。INFO 以上要有含 `summary`
    的那行摘要（拆行，不是整行降級），而且不含 `words` 的任何一個；DEBUG 那幾行要有每一個。"""
    import logging

    above = [r.getMessage() for r in records if r.levelno >= logging.INFO]
    debug = "\n".join(r.getMessage() for r in records if r.levelno < logging.INFO)
    case.assertTrue([line for line in above if summary in line], f"INFO 以上要留「{summary}」那行摘要：{above}")
    for word in words:
        case.assertFalse([line for line in above if word in line], f"「{word}」不該記在 INFO 以上：{above}")
        case.assertIn(word, debug, f"「{word}」要記在 DEBUG")
