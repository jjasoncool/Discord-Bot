"""守的底線：狀態 JSON 只有一套讀寫——缺檔與壞檔不炸、改檔即生效、更新只動自己的欄位、寫入先備份且不留半成品；
同一瞬間寫兩次（修改時間一樣）讀到的也是後一次的。

「照最新內容改寫」（`safe_write.update_text`，config.json、字典、狀態檔、LLM 設定檔都走它）：寫成就備份、丟熱讀快取；
檔案不在就拒絕（給了 missing_ok 當空檔）；transform 出錯或說不用改就不寫；讀完到換名之間被別人改了照最新的重算一次、
別人改的留著，連兩次被改就不寫；換名失敗原檔不動；換名之後馬上被改只標出來、不算沒寫；兩個執行緒同時寫同一個檔都留下。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import threading  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from utils import hot_files, runtime_file, safe_write  # noqa: E402


class RuntimeFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "x_runtime.json"
        self.backup = Path(self.tmp.name) / "backup"

    def _write(self, text):
        self.path.write_text(text, encoding="utf-8")
        # 修改時間往後推：熱讀快取只看修改時間，連寫兩次可能落在同一個時刻、被當成沒改
        os.utime(self.path, ns=(os.stat(self.path).st_mtime_ns + 1_000_000,) * 2)

    def test_missing_or_broken_file_reads_empty(self):
        self.assertEqual({}, runtime_file.load(self.path))
        self._write("{broken")
        self.assertEqual({}, runtime_file.load(self.path))
        self._write("[1, 2]")
        self.assertEqual({}, runtime_file.load(self.path))

    def test_edits_to_the_file_are_seen(self):
        self._write('{"a": 1}')
        self.assertEqual({"a": 1}, runtime_file.load(self.path))
        self._write('{"a": 2}')
        self.assertEqual({"a": 2}, runtime_file.load(self.path))

    def test_update_merges_top_level_fields_and_keeps_the_rest(self):
        self._write('{"a": 1, "nested": {"k": "v"}}')
        runtime_file.update(self.path, b=2, backup_dir=self.backup)
        self.assertEqual({"a": 1, "nested": {"k": "v"}, "b": 2}, json.loads(self.path.read_text(encoding="utf-8")))
        self.assertTrue(any(self.backup.glob("x_runtime_*.json")), "改寫前要備份一份")

    def test_save_replaces_everything_and_creates_the_folder(self):
        path = Path(self.tmp.name) / "deeper" / "y_runtime.json"
        runtime_file.save(path, {"only": True}, backup_dir=self.backup)
        self.assertEqual({"only": True}, runtime_file.load(path))

    def test_writes_in_the_same_instant_are_both_seen(self):
        """熱讀快取只看修改時間：同一瞬間寫兩次（修改時間一樣）也要讀到後一次的，`update` 也不能拿舊的合併。"""
        same = os.stat(self.tmp.name).st_mtime_ns

        def at_same_instant():
            os.utime(self.path, ns=(same, same))

        runtime_file.save(self.path, {"a": 1}, backup_dir=self.backup)
        at_same_instant()
        self.assertEqual({"a": 1}, runtime_file.load(self.path))
        runtime_file.save(self.path, {"a": 2}, backup_dir=self.backup)
        at_same_instant()
        self.assertEqual({"a": 2}, runtime_file.load(self.path))
        runtime_file.update(self.path, b=3, backup_dir=self.backup)
        at_same_instant()
        runtime_file.update(self.path, c=4, backup_dir=self.backup)
        self.assertEqual({"a": 2, "b": 3, "c": 4}, json.loads(self.path.read_text(encoding="utf-8")),
                         "後一次合併要拿到前一次寫的欄位")

    def test_returned_dict_is_a_copy(self):
        self._write('{"a": {"b": 1}}')
        runtime_file.load(self.path)["a"]["b"] = 9
        self.assertEqual({"a": {"b": 1}}, runtime_file.load(self.path))

    def test_failed_write_leaves_the_old_file_intact(self):
        self._write('{"a": 1}')
        with mock.patch("utils.safe_write.os.replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                runtime_file.update(self.path, a=2, backup_dir=self.backup)
        self.assertEqual({"a": 1}, json.loads(self.path.read_text(encoding="utf-8")))
        self.assertEqual([self.path.name], [p.name for p in Path(self.tmp.name).iterdir() if p.is_file()], "不留暫存檔")

    def test_backup_folder_follows_the_environment_variable(self):
        """測試套件把它指到暫存目錄；沒這條，跑測試會把假資料的備份寫進正式的 /logs。"""
        self._write('{"a": 1}')
        with mock.patch.dict(os.environ, {"RUNTIME_BACKUP_DIR": str(self.backup)}):
            self.assertEqual(str(self.backup), runtime_file.default_backup_dir())
            runtime_file.update(self.path, b=2)
        self.assertTrue(any(self.backup.glob("x_runtime_*.json")))
        with mock.patch.dict(os.environ, {"RUNTIME_BACKUP_DIR": ""}):
            self.assertEqual(runtime_file.DEFAULT_BACKUP_DIR, runtime_file.default_backup_dir())



class UpdateTextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "hand.txt"
        self.backup = Path(self.tmp.name) / "backup"
        self.path.write_text("a\n", encoding="utf-8")

    def update(self, transform, **kwargs):
        return safe_write.update_text(self.path, transform, backup_dir=self.backup, **kwargs)

    def disk(self):
        return self.path.read_text(encoding="utf-8")

    def test_writes_backs_up_and_drops_the_hot_cache(self):
        self.assertEqual("a", hot_files.read_text(self.path, label="t"))
        result = self.update(lambda old: old + "b\n")
        self.assertEqual(("a\n", "a\nb\n", True, False),
                         (result.before, result.after, result.written, result.overwritten))
        self.assertEqual("a\nb\n", self.disk())
        self.assertEqual(["a\n"], [p.read_text(encoding="utf-8") for p in self.backup.glob("hand_*.txt")])
        self.assertEqual("a\nb", hot_files.read_text(self.path, label="t"), "寫完丟掉熱讀快取")

    def test_missing_file_is_refused_unless_it_may_be_missing(self):
        self.path.unlink()
        with self.assertRaises(safe_write.NotWrittenError):
            self.update(lambda old: old + "x")
        self.assertFalse(self.path.exists(), "檔案不見時寫回去，整份就只剩這次改的")
        result = self.update(lambda old: old + "x", missing_ok=True)
        self.assertEqual(("", "x"), (result.before, self.disk()))

    def test_transform_errors_and_no_change_do_not_write(self):
        with self.assertRaises(KeyError):
            self.update(lambda old: {}["x"])
        self.assertFalse(self.update(lambda old: None).written)
        self.assertFalse(self.update(lambda old: old).written)
        self.assertEqual("a\n", self.disk())
        self.assertFalse(self.backup.exists(), "沒寫就不備份")

    def _someone_saves(self, edits):
        """讀完之後、換名之前別人存了檔：換名前的那次讀取先把別人的內容寫進去。"""
        real = safe_write._read_latest
        calls = {"n": 0}

        def read(path, missing_ok):
            calls["n"] += 1   # 每一輪讀兩次（開頭、換名前）：偶數次是換名前那次
            if calls["n"] % 2 == 0 and edits:
                path.write_text(path.read_text(encoding="utf-8") + edits.pop(0), encoding="utf-8")
            return real(path, missing_ok)
        return mock.patch.object(safe_write, "_read_latest", read)

    def test_an_edit_between_reading_and_renaming_is_kept_and_ours_is_redone(self):
        with self._someone_saves(["hand\n"]):
            result = self.update(lambda old: old + "bot\n")
        self.assertTrue(result.written)
        self.assertEqual("a\nhand\nbot\n", self.disk(), "別人改的留著，這次的照最新的重算")

    def test_two_edits_in_a_row_give_up_without_writing(self):
        with self._someone_saves(["hand1\n", "hand2\n"]), self.assertRaises(safe_write.ConcurrentEditError):
            self.update(lambda old: old + "bot\n")
        self.assertEqual("a\nhand1\nhand2\n", self.disk(), "不寫：別人改的都留著")

    def test_failed_rename_leaves_the_file_and_says_not_written(self):
        with mock.patch("utils.safe_write.os.replace", side_effect=OSError("disk")):
            with self.assertRaises(safe_write.NotWrittenError):
                self.update(lambda old: old + "b\n")
        self.assertEqual("a\n", self.disk())

    def test_an_edit_right_after_renaming_is_flagged_not_raised(self):
        real = safe_write.replace_text

        def replace_then_someone_saves(path, text, **kwargs):
            real(path, text, **kwargs)
            Path(path).write_text("someone else\n", encoding="utf-8")
        with mock.patch.object(safe_write, "replace_text", replace_then_someone_saves):
            result = self.update(lambda old: old + "b\n")
        self.assertTrue(result.written, "換名之後就是寫了")
        self.assertTrue(result.overwritten)

    def test_two_threads_writing_the_same_file_both_stay(self):
        barrier = threading.Barrier(2)

        def add(line):
            def transform(old):
                return old + line
            barrier.wait()
            self.update(transform)
        threads = [threading.Thread(target=add, args=(f"t{n}\n",)) for n in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(self.disk().splitlines()), ["a", "t0", "t1"])


if __name__ == "__main__":
    unittest.main()
