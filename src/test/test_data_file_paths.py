"""資料檔的位置只由專案根目錄（`sys_settings.paths.APP_ROOT`）決定，不隨程式檔搬動而變。

守的底線：
  這幾個資料檔都從 `APP_ROOT` 推（容器裡是 /app），這裡釘住每個檔相對根目錄的位置。照程式檔所在的位置找的話，
  搬動或改名程式檔就會算到另一個位置——最危險的是 `services/state_db.py`：它會默默開一個新的空 `sent_articles.db`，
  所有轉發都以為沒發過，把舊文章重發一遍。有人改成看程式檔位置、或把檔搬到別的子目錄，啟動 gate 就擋下來，
  而不是上線後才發現。

只比對位置、不要求檔案存在：這些多半是不進版控的執行期資料，乾淨的副本裡本來就沒有。
另守：每個測試檔先 import test 套件再碰專案模組（`_test_package_first`），用什麼指令跑都套得上測試隔離。
"""

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC_DIR = HERE.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣

import ast  # noqa: E402


def _imported_roots(node):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Import):
            yield from (alias.name.split(".")[0] for alias in sub.names)
        elif isinstance(sub, ast.ImportFrom) and sub.level == 0 and sub.module:
            yield sub.module.split(".")[0]


def _test_package_first(path, project_roots):
    """這個測試檔在任何專案模組之前就 import 了 test 套件（只看模組層級，函式裡的 import 是跑到才載入）。"""
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        roots = set(_imported_roots(node))
        if "test" in roots:
            return True
        if roots & project_roots:
            return False
    return False


class DataFileLocationTests(unittest.TestCase):

    def assertLocation(self, actual, *expected_parts):
        from sys_settings.paths import APP_ROOT
        self.assertEqual(Path(actual), APP_ROOT.joinpath(*expected_parts))

    def test_sent_articles_db(self):
        from services import state_db
        self.assertLocation(state_db.DEFAULT_DB_PATH, "services", "sent_articles.db")

    def test_startup_gate_counts_as_a_test_run(self):
        """啟動 gate（`python -m test.gate`）也要換掉正式的資料庫與鎖檔：它先 import test 套件、才 import unittest。"""
        import test
        self.assertTrue(test._is_test_run({}, ["python", "-m", "test.gate"]))
        self.assertTrue(test._is_test_run({}, ["python", "-m", "test.test_data_file_paths"]))
        self.assertTrue(test._is_test_run({"unittest": object()}, ["python", "-m", "unittest", "discover"]))
        self.assertFalse(test._is_test_run({}, ["python", "-m", "test.integration.it_ai_insults_sql"]))
        # 直接跑測試檔：檔案可能先 import 這個套件、才 import unittest
        self.assertTrue(test._is_test_run({}, ["python", "test/test_data_file_paths.py"]))
        self.assertFalse(test._is_test_run({}, ["python", "test/integration/it_ai_insults_sql.py"]))

    def test_ad_hoc_runners_isolate_before_unittest_is_imported(self):
        """載入順序不能讓單元測試寫入正式統計或讀取正式金鑰。"""
        for argv in (["python", "-B", "-c", "import test; import unittest"],
                     ["python", "-"], ["python", "/tmp/runner.py"], []):
            with self.subTest(argv=argv):
                self.assertTrue(test._is_test_run({}, argv))

    def test_market_db(self):
        """商品市集的正本：搬到別處的話會默默開一個空的新檔，商品與交易全部「不見」。"""
        import ast

        from services import market_db
        from sys_settings import paths
        self.assertLocation(paths.MARKET_DB, "services", "market.db")
        tree = ast.parse(Path(market_db.__file__).read_text(encoding="utf-8"))
        self.assertTrue(any(isinstance(node, ast.ImportFrom) and node.module == "sys_settings.paths"
                            and any(alias.name == "MARKET_DB" for alias in node.names) for node in ast.walk(tree)),
                        "市集資料庫的預設位置要用 sys_settings.paths.MARKET_DB")
        # 跑測試時共用連線換成暫存檔（test/__init__.py），漏注入資料庫的測試才不會寫到正式檔
        self.assertNotEqual(market_db.MARKET_DB, paths.MARKET_DB)
        self.assertEqual(market_db.MarketDB().path, market_db.MARKET_DB)
        # 備份要跟資料庫在同一個掛載點：先寫暫存檔再換名，跨掛載點換名會失敗
        self.assertLocation(paths.MARKET_BACKUP_DIR, "services", "market_backup")

    def test_article_relay_config(self):
        from services.relay import base_monitor
        self.assertLocation(base_monitor._ARTICLE_RUNTIME_PATH, "settings", "article_relay.json")

    def test_rollcall_state(self):
        from services.community import rollcall_service
        self.assertLocation(rollcall_service.RUNTIME_FILE, "settings", "runtime", "rollcall.json")

    def test_scraper_articles_db(self):
        import inspect
        from services.community import community_lookup_service
        from services.events import event_scheduler
        from sys_settings import paths
        from sys_settings.search_settings import SearchSettings

        self.assertLocation(paths.ARTICLES_DB, "scraper", "articles.db")
        # 三個讀它的地方都用同一個常數，不自己拼
        resolver_default = inspect.signature(event_scheduler.VersionDateResolver.__init__).parameters["db_path"].default
        for actual in (resolver_default, community_lookup_service.DEFAULT_SCRAPER_DB_PATH, SearchSettings().articles_db_path):
            self.assertEqual(Path(actual), paths.ARTICLES_DB)
        # 唯讀開：mode=ro、不用 immutable（WAL 裡還沒寫回的新公告也要看得到）
        uri = paths.sqlite_readonly_uri(paths.ARTICLES_DB)
        self.assertEqual(uri, f"file:{paths.ARTICLES_DB}?mode=ro")
        self.assertNotIn("immutable", uri)
        self.assertEqual(paths.sqlite_readonly_uri("/tmp/x.db"), "file:/tmp/x.db?mode=ro")

    def test_logging_config(self):
        from utils import logger_config
        self.assertLocation(logger_config.CONFIG_PATH, "settings", "logging.json")

    def test_music_cache_dir(self):
        from music import ytdl
        self.assertLocation(ytdl.CACHE_DIR, "music", "cache")

    def test_music_playlists_and_state(self):
        from music import config
        self.assertLocation(config.MUSIC_PLAYLISTS_PATH, "settings", "music_playlists.json")
        self.assertLocation(config.MUSIC_STATE_PATH, "settings", "runtime", "music.json")

    def test_switches_and_item_prices(self):
        from services.community import item_prices
        from sys_settings import switches
        self.assertLocation(switches.SWITCHES_PATH, "settings", "switches.json")
        self.assertLocation(item_prices.PRICES_PATH, "settings", "runtime", "item_prices.json")

    def test_every_runtime_file_lives_in_the_runtime_folder(self):
        """bot 執行時寫的檔全部在 settings/runtime/（整個資料夾不進版控）；誰放到別處就會又出現在 git 清單裡。"""
        from commands import community_lookup_commands, management_commands, telegram_quarantine_commands, user_commands
        from services.relay import telegram_quarantine
        from sys_settings.periodic_reminder_settings import PeriodicReminderSettings
        for actual, name in (
            (management_commands.INTRO_PANEL_RUNTIME_FILE, "intro_panel.json"),
            (management_commands.INTRO_SUBMISSION_RUNTIME_FILE, "intro_submissions.json"),
            (community_lookup_commands.COMMUNITY_PANEL_RUNTIME_FILE, "community_panel.json"),
            (telegram_quarantine_commands.PANEL_RUNTIME_PATH, "telegram_quarantine_panel.json"),
            (telegram_quarantine.RUNTIME_PATH, "telegram_quarantine.json"),
            (user_commands.monitored_channels_file, "monitored_channels.json"),
            (PeriodicReminderSettings().runtime_path, "periodic_reminder.json"),
        ):
            with self.subTest(name=name):
                self.assertLocation(actual, "settings", "runtime", name)


@test.not_in_gate
class TestPackageFirstTests(unittest.TestCase):
    """不經過 test 套件跑（直接跑檔、discover 少了 `-t .`）時，假資料庫、暫存檔、GPU 鎖都不會套上，測試會碰到正式資料。
    啟動 gate 不跑：測試檔漏了這行不該擋 bot 起來，交給完整測試。"""

    def test_every_test_module_imports_the_test_package_before_the_project(self):
        project_roots = {p.stem if p.suffix == ".py" else p.name for p in SRC_DIR.iterdir()
                         if (p.is_dir() and not p.name.startswith(("_", "."))) or p.suffix == ".py"} - {"test"}
        missing = [path.name for path in sorted(HERE.glob("test_*.py")) if not _test_package_first(path, project_roots)]
        self.assertEqual([], missing, "在專案模組的 import 之前加一行 `import test  # noqa: E402,F401`")


if __name__ == "__main__":
    unittest.main()
