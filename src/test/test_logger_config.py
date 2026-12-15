"""log 設定（`utils/logger_config.py`＋`settings/logging.json`）。

守的底線：
  - 類別 logger 不往 root 傳、不重複寫進主 log；httpx 這類大量寫 log 的套件壓到 WARNING
  - 測試怎麼跑都寫不進正式 log、也不印到畫面（畫面就是 docker logs）
  - bot 與工具不會被認成測試，照舊寫正式 log
  - 同容器另開的行程（MCP server、手動跑的工具）寫自己的檔，類別 logger 的檔也是：跟 bot 寫同一個輪替檔會互相蓋掉
  - 設定檔裡的 logger 名稱都對得到模組：改名或打錯字時設定不會悄悄失效
"""

import importlib.util
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from test import not_in_gate  # noqa: E402
from utils import logger_config  # noqa: E402
from utils.logger_config import (  # noqa: E402
    ARTICLE_MONITOR_LOGGER,
    CONFIG_PATH,
    LLM_ANOMALY_LOGGER,
    LOG_DIR,
    TEST_LOG_ENV,
    TEST_LOG_NAME,
    build_config,
    started_for_tests,
)

RAW = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


class BuildConfigTests(unittest.TestCase):
    def file_handlers(self, config):
        return {name: h for name, h in config["handlers"].items() if "filename" in h}

    def test_files_go_under_log_dir(self):
        config = build_config(RAW, log_dir="/somewhere")
        for name, handler in self.file_handlers(config).items():
            self.assertTrue(handler["filename"].startswith("/somewhere/"), name)
        self.assertIn("filename", RAW["handlers"]["main_file"])
        self.assertFalse(RAW["handlers"]["main_file"]["filename"].startswith("/"), "原始設定不可被改動")

    def test_test_mode_redirects_every_file(self):
        config = build_config(RAW, log_dir="/logs", test_log_name="test_run.log")
        files = {h["filename"] for h in self.file_handlers(config).values()}
        self.assertEqual(files, {"/logs/test_run.log"})

    def test_test_mode_writes_only_to_the_test_log(self):
        """啟動 gate 的畫面輸出就是 docker logs：測試故意製造的 ERROR 不能印到畫面，否則會被當成 bot 出錯。"""
        config = build_config(RAW, log_dir="/logs", test_log_name="test_run.log")
        screen = {name for name, h in config["handlers"].items() if "filename" not in h}
        self.assertTrue(screen, "設定檔應該有畫面輸出，才有東西可以關")
        sections = [config["root"], *config.get("loggers", {}).values()]
        for section in sections:
            self.assertFalse(screen & set(section.get("handlers", [])), section)
        self.assertTrue(set(config["root"]["handlers"]), "root 還是要有檔案輸出")
        self.assertTrue(screen & set(build_config(RAW)["root"]["handlers"]), "正式執行照舊印到畫面")

    def test_level_override(self):
        self.assertEqual(build_config(RAW, level="DEBUG")["root"]["level"], "DEBUG")

    def test_another_process_can_send_root_to_its_own_file(self):
        """MCP server 跟 bot 同一個容器：它的 root 不能寫 bot 的輪替檔，否則輪替時互相蓋掉。"""
        config = build_config(RAW, root_handlers=["mcp_file"])
        self.assertEqual(config["root"]["handlers"], ["mcp_file"])
        self.assertIn("mcp_file", config["handlers"])
        self.assertNotEqual(config["handlers"]["mcp_file"]["filename"],
                            config["handlers"]["main_file"]["filename"])
        self.assertEqual(build_config(RAW)["root"]["handlers"], RAW["root"]["handlers"])  # bot 照舊

    def test_another_process_does_not_write_the_bots_category_files_either(self):
        """類別 logger 不往 root 傳、自己掛著 bot 的檔：另開的行程只換 root 的話，llm_anomaly.log 照樣兩個行程一起寫。"""
        bot_files = {name for name, h in RAW["handlers"].items() if "filename" in h} - {"mcp_file"}
        for root in (["console"], ["mcp_file"], ["console", "mcp_file"]):
            with self.subTest(root=root):
                config = build_config(RAW, root_handlers=root)
                for name in (ARTICLE_MONITOR_LOGGER, LLM_ANOMALY_LOGGER):
                    handlers = config["loggers"][name]["handlers"]
                    self.assertFalse(bot_files & set(handlers), (name, handlers))
                    self.assertTrue(set(root) <= set(handlers), "照樣有地方寫")
                    self.assertEqual(len(handlers), len(set(handlers)), "同一個去向不重複掛")
        self.assertEqual(build_config(RAW)["loggers"][LLM_ANOMALY_LOGGER]["handlers"], ["anomaly_file"])  # bot 照舊


class SettingsFileTests(unittest.TestCase):
    def test_root_has_console_and_main_file(self):
        """模組 logger 都往 root 送：root 有畫面與主 log 檔，模組的 log 才有地方去。"""
        self.assertEqual(set(RAW["root"]["handlers"]), {"console", "main_file"})

    def test_category_loggers_do_not_propagate(self):
        for name in (ARTICLE_MONITOR_LOGGER, LLM_ANOMALY_LOGGER):
            self.assertIs(RAW["loggers"][name]["propagate"], False, name)

    def test_logger_names_exist(self):
        """每個名稱必須是：類別 logger、專案裡存在的模組／資料夾、或裝得起來的第三方套件。

        logger 名稱就是模組路徑，模組搬家或改名後，json 裡針對舊名稱的設定不會報錯、只會
        默默不再套用——這條就是為了讓它變紅。
        """
        missing = []
        for name in RAW["loggers"]:
            if name in (ARTICLE_MONITOR_LOGGER, LLM_ANOMALY_LOGGER):
                continue
            project_path = Path(SRC_DIR, *name.split("."))
            if Path(SRC_DIR, name.split(".")[0]).is_dir():
                if not (project_path.is_dir() or project_path.with_suffix(".py").is_file()):
                    missing.append(name)
            elif importlib.util.find_spec(name) is None:
                missing.append(name)
        self.assertEqual(missing, [], "settings/logging.json 裡這些 logger 名稱對不到任何模組")

    def test_noisy_libraries_are_quiet(self):
        for name in ("httpx", "httpcore"):
            self.assertEqual(RAW["loggers"][name]["level"], "WARNING", name)


class AppliedConfigTests(unittest.TestCase):
    """test/__init__.py 已經在測試模式下套用過真正的設定檔：驗證它真的生效。"""

    def test_every_file_handler_writes_test_log(self):
        test_log = os.environ[TEST_LOG_ENV]
        for logger in (logging.getLogger(), logging.getLogger(ARTICLE_MONITOR_LOGGER),
                       logging.getLogger(LLM_ANOMALY_LOGGER)):
            files = [h.baseFilename for h in logger.handlers if isinstance(h, logging.FileHandler)]
            self.assertTrue(files, f"{logger.name} 沒有檔案輸出")
            for path in files:
                self.assertTrue(path.endswith(test_log), f"{logger.name} 寫到 {path}")

    def test_module_logger_reaches_root(self):
        with self.assertLogs(level="INFO") as caught:
            logging.getLogger("services.some_module").info("hello")
        self.assertIn("hello", caught.output[0])


def _main(spec=None, file=None):
    """假的 `__main__`：`python -m X` 有 `__spec__`，直接跑檔案只有 `__file__`，`python -c` 兩個都沒有。"""
    return SimpleNamespace(__spec__=SimpleNamespace(name=spec) if spec else None, __file__=file)


class TestEntryPointTests(unittest.TestCase):
    """`started_for_tests`：照 `__main__` 認出測試的跑法，沒經過 test 套件也認得，log 才不會寫進正式檔。"""

    def test_test_runs_are_recognised_without_the_test_package(self):
        for main in (_main("unittest.__main__", "/usr/lib/python3/unittest/__main__.py"), _main("pytest.__main__"),
                     _main("test.gate"), _main("test.test_paths"), _main(file="test/test_paths.py"),
                     _main(file="/tmp/copy/src/test/integration/it_probe.py")):
            self.assertTrue(started_for_tests(main), vars(main))

    def test_bot_and_tools_are_not_test_runs(self):
        for main in (_main(file="discord_bot.py"), _main("llm.mcp_server"), _main("services.search.__main__"),
                     _main()):
            self.assertFalse(started_for_tests(main), vars(main))


class ModeSwitchTests(unittest.TestCase):
    """套用狀態換成乾淨的、dictConfig 只記下設定：不動這個測試行程真正的 log 設定。"""

    def setUp(self):
        for name, value in (("_configured", False), ("_applied_test_log", None), ("_test_log_name", None)):
            patcher = mock.patch.object(logger_config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(TEST_LOG_ENV, None)
        self.applied = []
        applied = mock.patch("logging.config.dictConfig", side_effect=self.applied.append)
        applied.start()
        self.addCleanup(applied.stop)
        entry = mock.patch.object(logger_config, "started_for_tests", return_value=False)
        self.entry = entry.start()
        self.addCleanup(entry.stop)

    def files(self):
        return {h["filename"] for h in self.applied[-1]["handlers"].values() if "filename" in h}

    def test_entering_test_mode_later_reapplies(self):
        """腳本先 import 專案模組（照正式設定套用了）再 import 測試：test 套件那次不能因為「套用過」就跳過。"""
        logger_config.configure_logging()
        self.assertIn(os.path.join(LOG_DIR, "discord_bot.log"), self.files())
        os.environ[TEST_LOG_ENV] = TEST_LOG_NAME
        logger_config.configure_logging()
        self.assertEqual({os.path.join(LOG_DIR, TEST_LOG_NAME)}, self.files())
        logger_config.configure_logging()
        self.assertEqual(2, len(self.applied), "模式沒變就不重新套用")

    def test_test_mode_survives_a_cleared_environment(self):
        os.environ[TEST_LOG_ENV] = TEST_LOG_NAME
        logger_config.configure_logging()
        del os.environ[TEST_LOG_ENV]
        logger_config.configure_logging(force=True)
        self.assertEqual({os.path.join(LOG_DIR, TEST_LOG_NAME)}, self.files())

    def test_recognised_entry_point_needs_no_environment_and_passes_it_on(self):
        self.entry.return_value = True
        logger_config.configure_logging()
        self.assertEqual({os.path.join(LOG_DIR, TEST_LOG_NAME)}, self.files())
        self.assertEqual(TEST_LOG_NAME, os.environ.get(TEST_LOG_ENV), "測試開的子行程要跟著寫測試 log")

    def test_bot_keeps_its_logs(self):
        logger_config.configure_logging()
        logger_config.configure_logging()
        self.assertEqual(1, len(self.applied))
        self.assertIn(os.path.join(LOG_DIR, "discord_bot.log"), self.files())
        self.assertNotIn(TEST_LOG_ENV, os.environ)


#: 照一般測試模組的開頭（自己把 src 加進路徑、import 專案模組）寫一行 log，但不 import test 套件
PROBE_MODULE = """import logging
import sys
import unittest

sys.path.insert(0, {src!r})
import utils.logger_config  # noqa: E402,F401


class Probe(unittest.TestCase):
    def test_log(self):
        logging.getLogger("services.probe").warning("PROBE-LINE")


if __name__ == "__main__":
    unittest.main()
"""


@not_in_gate
class RealRunTests(unittest.TestCase):
    """真的開一個行程照會漏的跑法跑，看那行落在哪個檔；log 目錄換成暫存的，不碰正式的。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.probe = self.tmp / "probe" / "test_logprobe.py"
        self.probe.parent.mkdir()
        self.probe.write_text(PROBE_MODULE.format(src=SRC_DIR), encoding="utf-8")

    def landed_in(self, *argv):
        logs = self.tmp / f"logs{len(list(self.tmp.glob('logs*')))}"
        logs.mkdir()
        env = {key: value for key, value in os.environ.items() if key != TEST_LOG_ENV}
        env.update(LOGS_DIR=str(logs), PYTHONDONTWRITEBYTECODE="1")
        run = subprocess.run(argv, cwd=SRC_DIR, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, run.returncode, run.stderr[-2000:])
        return {path.name for path in logs.iterdir() if "PROBE-LINE" in path.read_text(encoding="utf-8")}

    def test_test_module_outside_the_test_package(self):
        """`discover` 沒給 `-t .`、直接跑測試檔：test 套件沒載入，環境變數沒人設。"""
        self.assertEqual({TEST_LOG_NAME}, self.landed_in(
            sys.executable, "-m", "unittest", "discover", "-s", str(self.probe.parent), "-p", self.probe.name))
        self.assertEqual({TEST_LOG_NAME}, self.landed_in(sys.executable, str(self.probe)))

    def test_project_imported_before_the_test_package(self):
        """腳本先 import 專案模組再 import 測試：log 已經照正式設定掛上，test 套件要換過去。"""
        script = (f"import logging, sys; sys.path.insert(0, {SRC_DIR!r}); import utils.logger_config; import test; "
                  "logging.getLogger('services.probe').warning('PROBE-LINE')")
        self.assertEqual({TEST_LOG_NAME}, self.landed_in(sys.executable, "-c", script))


if __name__ == "__main__":
    unittest.main()
