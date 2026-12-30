"""/askai 多輪評估與需求分類（`scripts/askai_eval`），模型和資料庫使用替身。

守的底線：
  - 前文：指定只從某一份拿時，同一份輸出已有的、這次剛跑出來的都不接給後面的輪；那份不存在就停；沒寫進頻道的回答不進前文
  - 不帶思考的對照組：真的工具輪（`generate_reply`）預設帶每一步自己的思考，`drop_thinking()` 期間不帶，離開就換回
  - 重放：`carry`（正式的做法）與 `plain`（對照組）只差思考，思考照 messages 的順序配（提醒配被擋下的那次）；
    最後一步不是帶工具的那次、帶圖、兩組一樣都拒絕；dry-run 照後端的鍵核對，設定跟紀錄不同時也一樣
  - 路徑：相對路徑不收，重放的輸出跟 harness 的分開；專案模組載入後不准再換 log 位置
  - 需求分類只送文字與格式，標準答案不送給模型，誤判製作與漏掉製作分開計數

同檔另有設定跟紀錄比、維護時段、讀輸出檔、重放的輸出上限幾組。模型與資料庫都是假的；工具輪是
`LLMService.generate_reply` 本身，只換掉送給模型的那一步。
"""
import asyncio
import importlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先載入單測隔離設定，避免專案模組先讀到正式路徑
from llm.prompt.prompt_builder import PromptBundle  # noqa: E402
from scripts.askai_eval import common, intent  # noqa: E402
from services import llm_service  # noqa: E402
from services.llm_service import ChatMessageResult, LLMService  # noqa: E402
from sys_settings import paths  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402


#: 放思考的鍵：重放照後端給，這裡用 llama.cpp 那家的
KEY = "reasoning_content"


def call(call_id, name="search"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}


def asks(*ids):
    return {"role": "assistant", "content": "", "tool_calls": [call(i) for i in ids]}


def asking(call_id, thought):
    """模型這一步要叫工具、回應帶著這一步的思考。"""
    return ChatMessageResult("", [call(call_id)], "tool_calls", {}, thought, KEY)


def result(call_id, text="結果"):
    return {"role": "tool", "tool_call_id": call_id, "content": text}


NUDGE = {"role": "user", "content": "不能再查了，照查到的回答"}
#: 一輪最後一次送出的 messages：兩步工具輪，查滿輪數後模型還想查，被提醒一次
SENT = [
    {"role": "system", "content": "你是 bot"},
    {"role": "user", "content": "深塔多久重置？"},
    asks("c1"), result("c1"),
    asks("c2"), result("c2"),
    NUDGE,
]
#: 照順序：第一步、第二步、查滿還想查的那次、最後的回答
THOUGHTS = ["先查深塔", "再查公告", "還想查", "整理回答"]


def posted(rid, reply):
    return {"id": rid, "reply": reply, "channel_post": True}


def write_records(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


class HistoryTests(unittest.TestCase):
    """後面幾輪的頻道歷史放哪幾輪的回答。"""

    OWN = {10: posted(10, "同組 r10")}
    OTHER = {6: posted(6, "基準 r6"), 10: posted(10, "基準 r10")}

    def test_by_default_this_output_wins_and_the_other_fills_the_gaps(self):
        history = common.pick_history(self.OWN, self.OTHER, pinned=False)
        self.assertEqual({6: "基準 r6", 10: "同組 r10"}, {k: v["reply"] for k, v in history.items()})

    def test_pinned_history_ignores_what_this_output_already_has(self):
        history = common.pick_history(self.OWN, self.OTHER, pinned=True)
        self.assertEqual({6: "基準 r6", 10: "基準 r10"}, {k: v["reply"] for k, v in history.items()})

    def test_pinned_runs_do_not_feed_later_rounds(self):
        self.assertTrue(common.remembers(posted(16, "答"), pinned=False))
        self.assertFalse(common.remembers(posted(16, "答"), pinned=True))
        self.assertFalse(common.remembers({"id": 16, "channel_post": False}, pinned=False), "出錯、逾時、dry-run 沒寫進頻道")

    def test_a_failed_round_does_not_hide_the_other_outputs_answer(self):
        own = {10: {"id": 10, "error_kind": "harness_timeout", "channel_post": False}}
        history = common.pick_history(own, self.OTHER, pinned=False)
        self.assertEqual("基準 r10", history[10]["reply"])
        self.assertNotIn(7, common.pick_history({}, {7: {"id": 7, "channel_post": False}}, pinned=True))

    def test_the_starting_history_comes_from_the_named_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "base.jsonl"
            write_records(source, [posted(6, "基準 r6"), posted(10, "基準 r10")])
            history, pinned = common.starting_history(self.OWN, history_only_from=str(source))
            self.assertTrue(pinned)
            self.assertEqual({6: "基準 r6", 10: "基準 r10"}, {k: v["reply"] for k, v in history.items()})
            history, pinned = common.starting_history(self.OWN, history_from=str(source))
            self.assertFalse(pinned)
            self.assertEqual("同組 r10", history[10]["reply"])
            self.assertEqual(({10: self.OWN[10]}, False), common.starting_history(self.OWN))
            with self.assertRaises(ValueError, msg="兩個只能給一個"):
                common.starting_history({}, history_from=str(source), history_only_from=str(source))

    def test_a_missing_or_empty_source_stops_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError, msg="打錯標籤：照跑等於沒有前文"):
                common.starting_history({}, history_only_from=str(Path(tmp) / "沒有.jsonl"))
            dry = Path(tmp) / "dry.jsonl"
            write_records(dry, [{"id": 1, "reply": "(dry-run)", "dry_run": True}])
            with self.assertRaises(ValueError, msg="只有 dry-run 的輸出"):
                common.starting_history({}, history_from=str(dry))


class DropThinkingTests(unittest.IsolatedAsyncioTestCase):
    """真的工具輪（`generate_reply`）預設帶每一步自己的思考；`drop_thinking()` 期間不帶（對照組），離開就換回。"""

    async def run_loop(self):
        bundle = PromptBundle(messages=SENT[:2], prompt_record_log="PROMPT")
        svc = LLMService.__new__(LLMService)
        svc.context_safety_rules = None
        svc.settings = SimpleNamespace(latest_open_tag="<l>", latest_close_tag="</l>")
        svc._resolve_runtime_model = lambda model: "main-model"
        svc.resolve_request_think = lambda think=None: True
        sent = []
        replies = [asking("c1", "先查深塔"), asking("c2", "再查公告"),
                   ChatMessageResult("每兩週重置", [], "stop", {}, "整理回答", "reasoning_content")]

        async def chat_with_tools(**kwargs):
            sent.append([dict(m) for m in kwargs["messages"]])
            return replies.pop(0)

        svc.chat_with_tools = chat_with_tools
        runner = SimpleNamespace(tools=[{"type": "function", "function": {"name": "search"}}], instructions="",
                                 execute=mock.AsyncMock(return_value="結果"))
        with mock.patch("services.llm_service.build_prompt_bundle", return_value=bundle):
            await svc.generate_reply(prompt="深塔多久重置？", system="你是 bot", tool_runner=runner)
        return [m for m in sent[-1] if m.get("tool_calls")]

    async def test_the_real_tool_loop_carries_each_steps_own_thought(self):
        steps = await self.run_loop()
        self.assertEqual(["先查深塔", "再查公告"], [m.get("reasoning_content") for m in steps])

    async def test_drop_thinking_sends_the_steps_bare_and_restores(self):
        original = llm_service.assistant_message
        with common.drop_thinking():
            steps = await self.run_loop()
        self.assertEqual([None, None], [m.get("reasoning_content") for m in steps])
        self.assertIs(original, llm_service.assistant_message, "離開後要換回原本的")


class ReplayGroupTests(unittest.TestCase):
    def test_each_tool_step_gets_its_own_thought_and_nothing_else_changes(self):
        groups = common.replay_groups(SENT, THOUGHTS, key=KEY)
        plain, carry = groups["plain"], groups["carry"]
        self.assertEqual(SENT, plain)
        self.assertEqual("先查深塔", carry[2]["reasoning_content"])
        self.assertEqual("再查公告", carry[4]["reasoning_content"])
        self.assertEqual(2, sum("reasoning_content" in m for m in carry), "提醒與最後回答的思考用不到")
        self.assertTrue(common.only_reasoning_differs(plain, carry, key=KEY))

    def test_a_carried_source_is_stripped_for_the_plain_group(self):
        carried = [*SENT[:2], {**asks("c1"), "reasoning_content": "舊的"}, *SENT[3:]]
        groups = common.replay_groups(carried, THOUGHTS, key=KEY)
        self.assertFalse(any("reasoning_content" in m for m in groups["plain"]))
        self.assertEqual("先查深塔", groups["carry"][2]["reasoning_content"])

    def test_a_step_without_thought_stays_bare(self):
        groups = common.replay_groups(SENT, ["", "再查公告", "還想查", "答"], key=KEY)
        self.assertNotIn("reasoning_content", groups["carry"][2])
        self.assertEqual("再查公告", groups["carry"][4]["reasoning_content"])

    def test_a_blocked_call_before_a_fetch_after_the_limit_is_skipped(self):
        # 查滿兩輪還想搜（被擋、換來提醒），接著讀全文被放行：讀全文那步配它自己的思考，不是被擋那次的
        sent = [*SENT[:-1], NUDGE, asks("c3"), result("c3")]
        thoughts = ["先查深塔", "再查公告", "還想搜", "讀全文", "整理回答"]
        carry = common.replay_groups(sent, thoughts, key=KEY)["carry"]
        self.assertEqual(["先查深塔", "再查公告", "讀全文"],
                         [m["reasoning_content"] for m in carry if "reasoning_content" in m])

    def test_an_empty_first_reply_before_the_tools_is_skipped(self):
        sent = [*SENT[:2], NUDGE, asks("c1"), result("c1")]
        carry = common.replay_groups(sent, ["", "先查深塔", "整理回答"], key=KEY)["carry"]
        self.assertEqual("先查深塔", carry[3]["reasoning_content"])

    def test_rounds_whose_last_step_was_not_the_tool_call_are_refused(self):
        with self.assertRaises(ValueError, msg="想太久、關掉思考重答：多一段思考、最後一步不帶工具"):
            common.replay_groups(SENT[:4], ["先查深塔", "想到上限", ""], key=KEY)
        with self.assertRaises(ValueError, msg="提醒後還要工具、改用不帶工具的呼叫"):
            common.replay_groups(SENT, [*THOUGHTS[:3], "還是想查", "答"], key=KEY)

    def test_rounds_that_cannot_be_replayed_are_refused(self):
        with self.assertRaises(ValueError, msg="存檔時圖換成張數"):
            common.replay_groups([SENT[0], {**SENT[1], "images": "<1 images>"}, *SENT[2:]], THOUGHTS, key=KEY)
        with self.assertRaises(ValueError, msg="思考比工具輪少：不是同一次"):
            common.replay_groups(SENT, ["先查深塔"], key=KEY)
        with self.assertRaises(ValueError, msg="沒有工具輪，兩組一樣"):
            common.replay_groups(SENT[:2], ["答"], key=KEY)
        with self.assertRaises(ValueError, msg="工具輪都沒思考，兩組一樣"):
            common.replay_groups(SENT, ["", "", "還想查", "答"], key=KEY)
        # 下面兩種的段數故意湊得剛好：擋下它們的是形狀，不是段數
        with self.assertRaises(ValueError, msg="工具輪不會寫出沒叫工具的 assistant 訊息"):
            common.replay_groups([*SENT[:4], {"role": "assistant", "content": "答"}, *SENT[4:]], [*THOUGHTS, "多"],
                                 key=KEY)
        with self.assertRaises(ValueError, msg="工具結果前面一定是叫工具的那則"):
            common.replay_groups([*SENT[:2], result("c0"), *SENT[2:]], THOUGHTS, key=KEY)
        with self.assertRaises(ValueError, msg="提醒只有一次"):
            common.replay_groups([*SENT, NUDGE], [*THOUGHTS[:3], "又擋", "答"], key=KEY)

    def test_other_differences_are_not_hidden(self):
        changed = [*SENT[:-1], {"role": "user", "content": "別的提醒"}]
        self.assertFalse(common.only_reasoning_differs(SENT, changed, key=KEY))

    def test_max_tokens_follow_the_round(self):
        self.assertEqual(9000, common.replay_max_tokens({"max_tokens": 9000, "variant": {"max_tokens": 5}}, 8192))
        self.assertEqual(5000, common.replay_max_tokens({"variant": {"max_tokens": 5000}}, 8192), "舊紀錄記在 variant")
        self.assertEqual(8192, common.replay_max_tokens({"variant": {}}, 8192))



class ReplayDryRunTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_check_uses_the_thought_key_even_when_settings_drift(self):
        """`replay --dry-run` 照後端放思考的鍵核對兩組。設定跟紀錄不同時也一樣：那正是要先核對、再決定照不照跑的時候。
        來源檔在暫存資料夾，`LLMService` 換成只回設定的假物件，不叫模型。"""
        # replay 一 import 就換 log 位置；這個測試行程已載入專案模組，換了會讓後面的 log 都寫錯地方
        with mock.patch.object(common, "redirect_logs"):
            replay = importlib.import_module("scripts.askai_eval.replay")
        llm = SimpleNamespace(reasoning_key=lambda: KEY, _resolve_runtime_model=lambda model: "main-model",
                              resolve_request_think=lambda: True, _load_runtime_config_cached=lambda: None)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "src.jsonl"
            write_records(source, [{"id": 10, "model": "old-model", "think": True, "reasoning": THOUGHTS}])
            (Path(tmp) / "src-r10-messages.json").write_text(json.dumps(SENT, ensure_ascii=False), encoding="utf-8")
            argv = ["replay", "--source", str(source), "--round", "10", "--label", "rp", "--dry-run"]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(common, "REPLAY_DIR", Path(tmp) / "replay"), \
                    mock.patch("services.llm_service.LLMService", return_value=llm), \
                    mock.patch("builtins.print") as printed:
                await replay.main()
        lines = [str(c.args[0]) for c in printed.call_args_list if c.args]

        self.assertTrue(any(line.startswith("跟紀錄不同：model") for line in lines), "前提：設定跟紀錄不同")
        self.assertIn(f"兩組只差 {KEY}：True", lines)


class FilesTests(unittest.TestCase):
    def test_names_go_under_the_eval_folders_and_paths_stay_paths(self):
        self.assertEqual(common.REPORTS_DIR / "v3.jsonl", common.report_path("v3"))
        self.assertEqual(common.REPORTS_DIR / "v3.jsonl", common.report_path("v3.jsonl"))
        self.assertEqual(Path("/tmp/askai_eval/v3.jsonl"), common.report_path("/tmp/askai_eval/v3.jsonl"))
        self.assertEqual(common.PRIVATE_DIR / "scenario50.json", common.private_path("scenario50"))
        self.assertEqual(paths.APP_ROOT / "scripts" / "askai_eval" / "private", common.PRIVATE_DIR)

    def test_relative_paths_are_refused(self):
        # 相對於 /app（src/）的路徑會寫進 repo 裡沒被 .gitignore 擋的地方
        for make in (common.report_path, common.private_path, common.replay_path):
            with self.assertRaises(ValueError):
                make("foo/x")

    def test_replays_do_not_share_a_file_with_harness_outputs(self):
        self.assertEqual(common.REPORTS_DIR / "replay" / "v3.jsonl", common.replay_path("v3"))
        self.assertNotEqual(common.report_path("v3"), common.replay_path("v3"))
        with self.assertRaises(ValueError):
            common.replay_path(str(common.report_path("v3")))

    def test_records_keep_the_last_real_run_of_each_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.jsonl"
            write_records(path, [{"id": 1, "reply": "舊"}, {"id": 1, "reply": "新"},
                                 {"id": 2, "reply": "試", "dry_run": True}])
            self.assertEqual({1: "新"}, {k: v["reply"] for k, v in common.load_records(path).items()})
            self.assertEqual({}, common.load_records(Path(tmp) / "沒有.jsonl"))

    def test_any_project_module_loaded_first_blocks_moving_the_logs(self):
        def module(path):
            return SimpleNamespace(__file__=str(paths.APP_ROOT / path))

        modules = {"sys_settings.paths": module("sys_settings/paths.py"), "json": json,
                   "scripts.askai_eval.common": module("scripts/askai_eval/common.py"),
                   "sys_settings.hermes_settings": module("sys_settings/hermes_settings.py")}
        self.assertEqual(["sys_settings.hermes_settings"], common.loaded_too_early(modules))

    def test_logs_cannot_be_moved_after_project_modules_are_loaded(self):
        # 前提不成立就先紅，不真的換：換了會讓整個測試行程後面的 log 都寫錯地方
        self.assertTrue(common.loaded_too_early(sys.modules), "這個測試行程已經載入專案模組")
        before = (paths.LOGS_DIR, os.environ.get("LOGS_DIR"))
        with mock.patch.object(paths, "LOGS_DIR", paths.LOGS_DIR), mock.patch.dict(os.environ):
            with self.assertRaises(RuntimeError):
                common.redirect_logs()
            self.assertEqual(before, (paths.LOGS_DIR, os.environ.get("LOGS_DIR")))


class GuardTests(unittest.TestCase):
    def test_settings_that_differ_from_the_record_are_listed(self):
        recorded = {"model": "m", "think": True, "temperature": 1.0, "reasoning_effort": "xhigh"}
        current = {"model": "m", "think": True, "temperature": 1.0, "top_p": 0.95, "reasoning_effort": "high"}
        self.assertEqual([("top_p", common.NOT_RECORDED, 0.95), ("reasoning_effort", "xhigh", "high")],
                         common.setting_drift(recorded, current))
        self.assertEqual([], common.setting_drift(current, current))

    def test_the_maintenance_window_is_waited_out(self):
        def at(hhmm):
            return datetime.fromisoformat(f"2026-12-14T{hhmm}:00").replace(tzinfo=APP_TZ)

        self.assertEqual(0, common.maintenance_left(at("03:59")))
        self.assertEqual(150 * 60, common.maintenance_left(at("05:00")))
        self.assertEqual(0, common.maintenance_left(at("07:30")))
        with mock.patch("scripts.askai_eval.common.maintenance_left", return_value=60.0):
            with self.assertRaises(SystemExit, msg="開跑時在維護時段裡就停"):
                common.refuse_maintenance()
            with mock.patch("asyncio.sleep", new=mock.AsyncMock()) as sleep, mock.patch("builtins.print"):
                asyncio.run(common.wait_out_maintenance("r3"))
            self.assertGreaterEqual(sleep.await_args.args[0], 60, "跑到一半碰到：等到時段結束")


class IntentTests(unittest.IsolatedAsyncioTestCase):
    """用模擬回覆核對本地評估的輸入、輸出與製作判斷。"""

    def setUp(self):
        self.case = intent.Case(id="item", group="獨立命題", question="請描述這兩張圖", attachments=["png", "jpg"],
                                expected=intent.Decision(task="chat", identify=False, lookup="none", encoding="none", check="ok"))
        self.llm = mock.Mock(chat_with_tools=mock.AsyncMock())

    async def test_prompt_has_no_answers_or_attachment_contents(self):
        decision = self.case.expected
        self.llm.chat_with_tools.return_value = SimpleNamespace(
            usage={}, finish_reason="stop", tool_calls=[], content=decision.model_dump_json())
        row = await intent.evaluate(self.llm, "local", self.case)
        self.assertEqual(row["actual"], decision.model_dump())
        call = self.llm.chat_with_tools.await_args.kwargs
        self.assertIsNone(call.get("tools"))
        self.assertFalse(call["think"])
        self.assertTrue(call["response_format"]["json_schema"]["strict"])
        system, user = call["messages"]
        self.assertEqual(intent.PROMPT, system["content"])
        self.assertEqual({"question": self.case.question, "attachments": ["png", "jpg"]}, json.loads(user["content"]))

    async def test_invalid_or_truncated_output_does_not_count_as_correct(self):
        valid = self.case.expected.model_dump_json()
        for content, reason, tools in ((valid, "length", []), (valid, "stop", [{"name": "draw"}]),
                                       ("{}", "stop", []), (valid.replace("false", "0"), "stop", [])):
            with self.subTest(content=content, reason=reason, tools=tools):
                self.llm.chat_with_tools.return_value = SimpleNamespace(
                    usage={}, finish_reason=reason, tool_calls=tools, content=content)
                row = await intent.evaluate(self.llm, "local", self.case)
                self.assertIsNone(row["actual"])
                self.assertIn("error", row)

    async def test_precheck_uses_one_call_and_preserves_conflicting_predictions(self):
        """若模型同時說缺資料又要製作，評分不能替它改為追問而掩蓋風險。"""
        predicted = dict(task="edit", identify=False, lookup="none", encoding="png")
        self.llm.chat_with_tools.return_value = SimpleNamespace(
            usage={}, finish_reason="stop", tool_calls=[], content=json.dumps(dict(check="multiple", **predicted)))
        row = await intent.evaluate(self.llm, "local", self.case, check_first=True)
        self.llm.chat_with_tools.assert_awaited_once()
        schema = self.llm.chat_with_tools.await_args.kwargs["response_format"]["json_schema"]["schema"]
        self.assertEqual("check", next(iter(schema["properties"])))
        self.assertEqual("multiple", row["check"])
        self.assertEqual(predicted, row["actual"])
        self.assertEqual(1, intent.metrics([row])["false_product"])

    async def test_online_or_unloaded_model_stops_before_opening_output(self):
        self.llm.resolve_request_model.return_value = "candidate"
        self.llm.model_loaded = mock.AsyncMock(return_value=False)
        with mock.patch.object(common, "refuse_maintenance"), mock.patch.object(common, "keep_backend_options"), \
                mock.patch("services.llm_service.LLMService", return_value=self.llm), tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "output.jsonl"
            for online in (True, False):
                with mock.patch("sys_settings.llm_settings.is_online_model", return_value=online):
                    with self.assertRaises(SystemExit):
                        await intent.run([self.case], out)
            self.llm.model_loaded.assert_awaited_once()
            self.llm.chat_with_tools.assert_not_awaited()
            self.assertFalse(out.exists())

    def test_wrong_action_and_wrong_details_are_distinct(self):
        chat = self.case.expected.model_dump()
        edit = dict(chat, task="edit", encoding="png")
        rows = [{"expected": a, "actual": b, "elapsed_ms": 100}
                for a, b in [(chat, edit), (chat, None), (edit, chat), (edit, dict(edit, identify=True)), (edit, edit)]]
        self.assertEqual({"total": 5, "task_correct": 2, "exact": 1, "invalid": 1, "non_product": 2,
                          "false_product": 1, "missed_product": 1, "median_ms": 100, "p95_ms": 100}, intent.metrics(rows))


if __name__ == "__main__":
    unittest.main()
