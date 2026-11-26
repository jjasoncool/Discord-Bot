"""單元測試套件。

import 這個套件時就進入「測試模式」：所有 log 檔（含 prompt 除錯檔）改寫到
`/logs/test_run.log`（見 `utils.logger_config.TEST_LOG_ENV`），啟動 gate 與手動跑測試
都不會把假紀錄混進正式 log。整合測試（`test/integration/it_*.py`）也在這個套件底下，一併適用。
"""
import os
import sys

os.environ.setdefault("APP_TEST_LOG_FILE", "test_run.log")



def _is_test_run(modules, argv) -> bool:
    """這次是不是在跑單元測試。手動與 discover 會先 import unittest 才 import 這個套件；啟動 gate
    （`python -m test.gate`）與直接跑一個測試模組（`python -m test.test_xxx`）是先 import 這個套件、
    模組本體才 import unittest，只能從命令列認出來。手動抽查腳本（`python -m test.integration.it_*`）不算。"""
    if "unittest" in modules:
        return True
    return any(arg.startswith("test.") and not arg.startswith("test.integration") for arg in argv)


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
    # 狀態檔（*_runtime.json、價格表）改寫前的備份也換到暫存目錄：測試用假路徑寫檔，備份不該進正式的 /logs
    os.environ["RUNTIME_BACKUP_DIR"] = os.path.join(_lock_dir, "runtime_backup")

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

    # Claude 的用量帳沒注入假的資料庫就直接丟錯：漏了替身的測試不能寫進正式的帳
    from services import claude_usage as _claude_usage  # noqa: E402

    def _no_real_ledger_db():
        raise RuntimeError("測試沒有注入假的資料庫：不能寫正式的 Claude 用量帳")

    _claude_usage._default_db = _no_real_ledger_db
    _claude_usage.BILLING_PATH = str(Path(_lock_dir) / "claude_billing.json")

    # 乾爹串的登記表同理：沒注入假的資料庫就丟錯
    from llm.storage import sponsor_store as _sponsor_store  # noqa: E402

    def _no_real_sponsor_db():
        raise RuntimeError("測試沒有注入假的資料庫：不能碰正式的乾爹串登記表")

    _sponsor_store._default_db = _no_real_sponsor_db

    # 交給 Hermes 的工作表同理
    from services import hermes_jobs as _hermes_jobs  # noqa: E402

    def _no_real_hermes_db():
        raise RuntimeError("測試沒有注入假的資料庫：不能碰正式的 hermes_jobs 表")

    _hermes_jobs._default_db = _no_real_hermes_db

    # 夜間資料庫的七張表同理
    from llm.storage import knowledge_store as _knowledge_store  # noqa: E402

    def _no_real_knowledge_db():
        raise RuntimeError("測試沒有注入假的資料庫：不能碰正式的夜間資料庫")

    _knowledge_store._default_db = _no_real_knowledge_db

    # 給 search-mcp 的群友名字片段也寫到暫存檔
    from llm.persona import member_names as _member_names  # noqa: E402

    _member_names.MEMBER_NAME_PARTS_PATH = str(Path(_lock_dir) / "member_name_parts.json")
    # 測試不拿真的 Claude 金鑰：容器的環境變數有正式的金鑰，漏了替身的測試打不到 API、扣不到錢
    for _key in [key for key in os.environ if key.startswith(("CLAUDE_", "ANTHROPIC_"))]:
        del os.environ[_key]

#: 靠真實時間、又換不成假時鐘的測試（流程裡夾著真的執行緒 IO，假時鐘沒辦法知道該什麼時候撥時間）掛這個：
#: 啟動 gate（compose 設 APP_STARTUP_GATE=1）跳過，手動跑與 CI 照跑。容器啟動時其他服務在搶 CPU，
#: 這類測試會把幾十毫秒的誤差判成失敗，bot 就多等一輪 gate。能用 `test.fake_clock.FakeClock` 的就不要掛這個。
import unittest  # noqa: E402

timing_sensitive = unittest.skipIf(os.environ.get("APP_STARTUP_GATE") == "1", "靠真實時間，啟動 gate 不跑；手動與 CI 照跑")
