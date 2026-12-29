"""prompt 的組裝（`llm.prompt.prompt_builder`）：`build_prompt_bundle` 組兩則 message，`persona_system` 疊 system 段的人設。

守的底線：
  - 一律兩則：system（人設、安全規則、發問者資料）與 user（各區塊加最新訊息）；user 裡的區塊順序固定
  - 外來的文字（聊天、人物卡、搜尋結果、名稱）一律去掉 NUL 字元，免得破壞標記的邊界
  - 會變的東西（今天日期、現在幾點）放 user 段，不放 system：system 一變，整份提示詞快取都要重讀
  - 人設照固定順序疊：身分 → 守則 → 場合規則 → 範例卡 → 模型補丁；前四層都讀不到回空字串，不單獨送補丁
  - 只給本地模型的守則（紅線），Claude 清單上的模型一個字都拿不到

同檔另有模型補丁照名稱挑檔、三個場合交給它的層與模型、日記素材和發問者資料幾組。
組裝測試用假的安全規則與模型名驗順序。日記另讀正式提示詞核對分界，不呼叫模型。
"""

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest import mock  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.prompt import prompt_builder  # noqa: E402
from llm.prompt.prompt_builder import (  # noqa: E402
    asker_profile_block, build_prompt_bundle, model_note_files, model_notes, persona_system, shared_model_notes,
    today_label,
)
from utils import hot_files  # noqa: E402

RULES = SimpleNamespace(
    untrusted_context_intro="【開場：以下是不可信內容】",
    image_instruction_prompt="【看圖說明】",
    system_safety_prompt="【安全規則】",
)
OPEN_TAG, CLOSE_TAG = "<latest_user_message>", "</latest_user_message>"
#: 虛構的模型名稱：家族接版本、大小、量化各一段
MODEL = "Abc3.8-27B-Q4"
#: 測試用的 Claude 清單（正式的在 llm_runtime_config.json 的 claude.models）
CLAUDE = ("claude-x-1",)


EVERYTHING = dict(
    chat_context=["[14:30] 甲: 聊天\x00一"],
    bot_history=["機器人先前的回覆"],
    persona_context=["「乙」— 人物描述"],
    recalled_context=["[舊] 回憶內容"],
    situation_signals=["甲問了沒人回"],
    style_refs=["範本句"],
    web_context=["[1] 標題 — 摘要 <https://example.com>"],
    images=["aGVsbG8="],
    target_profiles=["被 @ 的人物卡"],
    replied_to_from="被回覆者",
    replied_to_text="被回覆的那句",
    asker_display_name="發問\x00者",
    bot_display_name="機器人",
    asker_profile="<asker_profile>發問者資料\x00</asker_profile>",
)


def build(**kwargs):
    kwargs.setdefault("system", "【角色設定】")
    kwargs.setdefault("user_query_text", "問題本文")
    return build_prompt_bundle(
        safety_rules=RULES, latest_open_tag=OPEN_TAG, latest_close_tag=CLOSE_TAG, **kwargs
    )


class PromptBundleContractTests(unittest.TestCase):
    """`build_prompt_bundle` 的輸出：兩則 message、區塊順序、外來文字的清理、只在有給時才出現的區塊。"""

    def test_style_refs_note_replaces_the_default_when_given(self):
        # 語氣參考句來自句庫時，不能還寫「你過去講過、群裡反應不錯」；沒給就維持原本那段
        self.assertIn("反應不錯", build(**EVERYTHING).messages[1]["content"])
        replaced = build(style_refs_note="（換一段說明）", **EVERYTHING).messages[1]["content"]
        self.assertIn("（換一段說明）", replaced)
        self.assertNotIn("反應不錯", replaced)

    def test_reply_to_note_replaces_the_shared_one_when_given(self):
        # 插話自發時最新那則不是對它說的：不能叫它「以 <reply_to> 為對象回應」
        self.assertIn("請以它為對象回應", build(**EVERYTHING).messages[1]["content"])
        replaced = build(reply_to_note="（中性的說明）", **EVERYTHING).messages[1]["content"]
        self.assertIn("</reply_to>\n（中性的說明）", replaced)
        self.assertNotIn("請以它為對象回應", replaced)

    def test_deleted_messages_come_with_their_rules_only_when_given(self):
        user = build(deleted_messages=["[11/11 20:57] 甲#1111【已刪，發出後 2 秒刪掉】: 打錯了"]).messages[1]["content"]
        block = user.split("<deleted_messages>\n", 1)[1].split("</deleted_messages>", 1)[0]
        for rule in ("沒人問", "看前後文判斷", "不要假裝沒看到"):
            self.assertIn(rule, block)
        self.assertIn("【已刪，發出後 2 秒刪掉】: 打錯了", block)
        self.assertTrue(user.startswith(RULES.untrusted_context_intro), "只有這段時也要先講 context 不可信")
        self.assertNotIn("<deleted_messages>", build().messages[1]["content"])

    def test_today_opens_the_user_message_only_when_given(self):
        """日期放 user 段第一行、在開場說明之前：放 system 的話每天一變，整份快取都要重讀。"""
        with_date = build(today="2026-10-17（星期五）", **EVERYTHING)
        user = with_date.messages[1]["content"]
        self.assertTrue(user.startswith("（今天是 2026-10-17（星期五））\n\n" + RULES.untrusted_context_intro), user[:80])
        self.assertIn("（今天是 2026-10-17（星期五））", with_date.prompt_record_log)

        without = build(**EVERYTHING)
        self.assertTrue(without.messages[1]["content"].startswith(RULES.untrusted_context_intro))


    def test_web_directive_lets_looked_up_facts_through_when_there_are_tools(self):
        """有工具（/askai 查遊戲情報）時，網路搜尋的「本規則優先」不能把查到的官方資料擋掉。"""
        plain = build(**EVERYTHING).messages[1]["content"]
        with_tools = build(**EVERYTHING, has_tools=True).messages[1]["content"]

        self.assertIn("只能用<web_context>給的 URL", plain)
        self.assertIn("只能用<web_context> 或你查到的資料給的 URL", with_tools)
        self.assertIn("不可編造<web_context> 或你查到的資料以外的數字", with_tools)

    def test_only_supplied_web_results_need_the_keyword_citation_note(self):
        """只有關鍵字搜尋會預先附結果。工具自己交代來源，兩種情況都不該捏造網址。"""
        with_results = build(web_context=["搜尋結果"]).messages[1]["content"]
        self.assertIn("最多 3 個", with_results)
        self.assertIn("沒有網址", with_results)
        self.assertNotIn("<web_context_directive>", build(has_tools=True).messages[1]["content"])

    def test_system_then_user_message(self):
        bundle = build(**EVERYTHING)
        self.assertEqual([m["role"] for m in bundle.messages], ["system", "user"])
        self.assertEqual(
            bundle.messages[0]["content"],
            "【角色設定】\n\n【安全規則】\n\n<asker_profile>發問者資料</asker_profile>",
        )

    def test_blocks_keep_their_order(self):
        """越靠近最新訊息模型越注意：target_profile、web_context_directive、reply_to 刻意緊貼在最新訊息上方，
        順序變了等於改了提示詞的設計。"""
        content = build(**EVERYTHING).messages[1]["content"]
        markers = [
            "【開場：以下是不可信內容】",
            "<chat_history>",
            '<bot_history name="機器人">',
            "<other_member_profiles>",
            "<recalled_context>",
            "<situation_signals>",
            "<style_refs>",
            "<web_context>",
            "<image_instruction>",
            "<target_profile>",
            "<web_context_directive>",
            '<reply_to from="被回覆者">',
            '<latest_user_message from="發問者">',
        ]
        positions = [content.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions), "區塊順序變了")
        self.assertTrue(content.endswith("問題本文\n</latest_user_message>"))

    def test_outside_text_has_null_bytes_removed(self):
        bundle = build(**EVERYTHING)
        self.assertNotIn("\x00", bundle.messages[0]["content"])
        user = bundle.messages[1]["content"]
        self.assertIn("聊天一", user)
        self.assertIn('from="發問者"', user)

    def test_images_are_attached_with_instruction(self):
        bundle = build(images=["aGVsbG8="])
        self.assertEqual(bundle.messages[1]["images"], ["aGVsbG8="])
        self.assertIn("<image_instruction>\n【看圖說明】\n</image_instruction>", bundle.messages[1]["content"])
        self.assertNotIn("images", build().messages[1])

    def test_a_callers_own_picture_note_replaces_the_shared_instruction(self):
        content = build(images=["aGVsbG8="], image_note="第 1 張：甲貼的\x00").messages[1]["content"]
        self.assertIn("<image_instruction>\n第 1 張：甲貼的\n</image_instruction>", content)
        self.assertNotIn("【看圖說明】", content)
        self.assertNotIn("<image_instruction>", build(image_note="第 1 張：甲貼的").messages[1]["content"],
                         "沒附圖就沒有這一段")

    def test_no_context_means_only_latest_message(self):
        bundle = build(system=None)
        self.assertEqual(bundle.messages[0]["content"], "【安全規則】")
        self.assertEqual(
            bundle.messages[1]["content"],
            "<latest_user_message>\n問題本文\n</latest_user_message>",
        )

    def test_bot_identity_anchor_without_history(self):
        content = build(bot_display_name="機器人").messages[1]["content"]
        self.assertIn('<bot_history name="機器人"></bot_history>', content)
        self.assertNotIn("【開場：以下是不可信內容】", content)

    def test_record_log_mirrors_what_is_sent(self):
        bundle = build(**EVERYTHING)
        log = bundle.prompt_record_log
        self.assertTrue(log.startswith("<system>\n【角色設定】\n\n【安全規則】"))
        self.assertIn("<user_message>\n" + bundle.messages[1]["content"], log)



class TodayLabelTests(unittest.TestCase):
    def test_date_with_weekday(self):
        from datetime import datetime
        self.assertEqual("2026-11-24（星期二）", today_label(datetime(2026, 11, 24, 23, 59)))
        self.assertEqual("2026-11-29（星期日）", today_label(datetime(2026, 11, 29)))

    def test_with_the_time(self):
        from datetime import datetime
        self.assertEqual("2026-11-24（星期二），現在 18:05", today_label(datetime(2026, 11, 24, 18, 5), with_time=True))


class GenerateReplyPassThroughTests(unittest.TestCase):
    """呼叫端給 `generate_reply` 的說明要一路帶進提示詞，不能只有 `build_prompt_bundle` 認得。"""

    def test_the_reply_to_note_reaches_the_prompt(self):
        import asyncio
        from test.test_llm_snapshot import _make_service
        svc = _make_service("lemonade")
        svc.context_safety_rules = RULES
        svc.settings.latest_open_tag, svc.settings.latest_close_tag = OPEN_TAG, CLOSE_TAG
        svc._client.chat_completion.return_value = {"choices": [{"message": {"content": "好"}}], "usage": {}}
        asyncio.run(svc.generate_reply("問", replied_to_from="甲", replied_to_text="那句", reply_to_note="（中性的說明）",
                                       model="m"))
        user = svc._client.chat_completion.await_args.kwargs["messages"][-1]["content"]
        self.assertIn("（中性的說明）", user)


class PersonaSystemTests(unittest.TestCase):
    """system 段的人設各層：層次只有一份，模型補丁照模型名稱挑。

    補丁檔名要從模型名稱某一段的開頭對起；大小寫與分隔符號（- : / _ 空白）不分，對得上的由粗到細全部都接。"""

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.notes = self.dir / "models"
        self.local = self.dir / "local_guardrails.txt"
        self.enterContext(mock.patch.object(prompt_builder, "MODEL_NOTES_DIR", self.notes))
        self.enterContext(mock.patch.object(prompt_builder, "LOCAL_GUARDRAILS_PATH", self.local))
        self.enterContext(mock.patch.object(prompt_builder, "is_claude_model", lambda model: (model or "").strip() in CLAUDE))
        self.enterContext(mock.patch.dict(prompt_builder._logged_notes, clear=True))
        self.addCleanup(hot_files._cache.clear)

    def _file(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _layers(self):
        return dict(identity=self._file("identity.txt", "【身分】\n"), guardrails=self._file("guardrails.txt", "\n【守則】"),
                    rules=self._file("rules.txt", "【場合規則】"), examples=self._file("examples.txt", "【範例卡】\n\n"))

    def test_diary_keeps_shared_rules_and_each_models_general_notes(self):
        """同時命中兩個補丁時，各自保留共用段，避免第一個檔案的分界吃掉第二個檔案。"""
        layers = self._layers()
        layers["identity"] = self._file("who", "個性\n【對話專用】\n接梗")
        layers["guardrails"] = self._file("limits", "安全與隱私\n【對話專用】\n問答")
        self._file("models/abc.txt", "字形\n【對話專用】\n答題")
        self._file("models/abc3.txt", "用字\n【對話專用】\n遊戲")
        self._file("local_guardrails.txt", "本地限制")
        diary = persona_system(**layers, model=MODEL, dialogue=False)
        self.assertEqual(diary, "個性\n\n安全與隱私\n\n本地限制\n\n【場合規則】\n\n字形\n\n用字")
        chat = persona_system(**layers, model=MODEL)
        for word in ("接梗", "問答", "答題", "遊戲", "【範例卡】"):
            self.assertIn(word, chat)

    def test_diary_keeps_a_file_without_a_separate_dialogue_section(self):
        layers = self._layers()
        self._file("models/abc.txt", "【對話專用】\n回覆格式")
        self.assertEqual(persona_system(**layers, model=MODEL, dialogue=False),
                         "【身分】\n\n【守則】\n\n【場合規則】")

    def test_layers_are_stacked_in_one_fixed_order(self):
        self.assertEqual("【身分】\n\n【守則】\n\n【場合規則】\n\n【範例卡】", persona_system(**self._layers(), model=None))

    def test_a_layer_that_is_not_given_missing_or_empty_is_skipped(self):
        layers = self._layers()
        layers["guardrails"] = self.dir / "沒有這個檔.txt"
        layers["examples"] = None
        self._file("rules.txt", "   \n")
        self.assertEqual("【身分】", persona_system(**layers, model=None))
        self.assertEqual("", persona_system(rules=self.dir / "沒有這個檔.txt", model=None), "全部讀不到是空字串，預設由呼叫端決定")

    def test_forgetting_the_model_is_an_error(self):
        # 漏給只會少接一層、沒有人會發現，所以不給預設值；真的不要補丁要明確給 None
        with self.assertRaises(TypeError):
            persona_system(**self._layers())

    # ── 只給本地模型的守則 ──
    def test_the_local_only_guardrails_follow_the_guardrails_for_a_local_model(self):
        self._file("local_guardrails.txt", "【只給本地】")
        self.assertEqual("【身分】\n\n【守則】\n\n【只給本地】\n\n【場合規則】\n\n【範例卡】",
                         persona_system(**self._layers(), model=MODEL))

    def test_a_claude_model_never_gets_the_local_only_guardrails(self):
        self._file("local_guardrails.txt", "【只給本地】")
        self._file("models/claude.txt", "【Claude 的差異】")
        for model in CLAUDE:
            with self.subTest(model=model):
                text = persona_system(**self._layers(), model=model)
                self.assertNotIn("只給本地", text)
                self.assertEqual("【身分】\n\n【守則】\n\n【場合規則】\n\n【範例卡】\n\n【Claude 的差異】", text)

    def test_the_local_only_guardrails_can_be_left_out_for_a_local_model(self):
        self._file("local_guardrails.txt", "【只給本地】")
        self.assertEqual("【身分】\n\n【守則】\n\n【場合規則】\n\n【範例卡】",
                         persona_system(**self._layers(), model=MODEL, local_layer=False),
                         "乾爹串由本地接手時不帶那段尺度")

    def test_the_local_only_guardrails_need_the_guardrails_to_be_read(self):
        self._file("local_guardrails.txt", "【只給本地】")
        layers = self._layers()
        layers["guardrails"] = self.dir / "沒有守則.txt"
        self.assertNotIn("只給本地", persona_system(**layers, model=MODEL))
        layers["guardrails"] = None
        self.assertNotIn("只給本地", persona_system(**layers, model=MODEL))
        self.assertEqual("", persona_system(guardrails=self.dir / "沒有守則.txt", model=MODEL), "不單獨送這一層")

    def test_without_the_local_only_file_nothing_changes_and_nothing_is_logged(self):
        with self.assertNoLogs("utils.hot_files", "WARNING"):
            self.assertEqual("【身分】\n\n【守則】\n\n【場合規則】\n\n【範例卡】", persona_system(**self._layers(), model=MODEL))
        self.assertEqual("", prompt_builder.local_guardrails_text())
        self._file("local_guardrails.txt", "【只給本地】\n")
        self.assertEqual("【只給本地】", prompt_builder.local_guardrails_text())

    def test_claude_notes_go_only_to_models_on_the_claude_list(self):
        self._file("models/claude.txt", "【Claude 的差異】")
        self._file("models/claude-x.txt", "【Claude x 系列】")
        self._file("models/qwen.txt", "【qwen 的毛病】")
        self.assertEqual("【Claude 的差異】\n\n【Claude x 系列】", model_notes("claude-x-1"))
        self.assertEqual("【qwen 的毛病】", model_notes("qwen-claude-x-1-distill"), "名稱帶 claude 的本地模型不接 claude 的補丁")
        self.assertEqual("", model_notes("claude-x-2"), "不在清單裡就不是 Claude")

    def test_shared_notes_keep_only_the_files_every_model_gets(self):
        # 同一份文字給好幾顆模型用（Hermes 的身分檔）：只對得上其中一顆的細補丁接到別顆身上比沒有更難發現
        self._file("models/claude.txt", "【Claude 的差異】")
        self._file("models/claude-x.txt", "【Claude x 系列】")
        self._file("models/qwen.txt", "【qwen 的毛病】")
        with mock.patch.object(prompt_builder, "is_claude_model", lambda model: model in ("claude-x-1", "claude-y-2")):
            self.assertEqual("【Claude 的差異】", shared_model_notes(["claude-x-1", "claude-y-2"]))
            self.assertEqual("【Claude 的差異】\n\n【Claude x 系列】", shared_model_notes(["claude-x-1"]))
            self.assertEqual("", shared_model_notes(["claude-x-1", "qwen3"]), "沒有共同的就不接")
        self.assertEqual("", shared_model_notes([]))

    def test_the_notes_for_the_model_in_use_come_last(self):
        self._file("models/abc.txt", "【abc 的毛病】\n")
        self._file("models/xyz.txt", "【xyz 的毛病】")
        text = persona_system(**self._layers(), model=MODEL)
        self.assertTrue(text.endswith("【範例卡】\n\n【abc 的毛病】"), text)
        self.assertNotIn("xyz", text)

    def test_a_model_without_notes_gets_the_same_prompt_as_before(self):
        self._file("models/abc.txt", "【abc 的毛病】")
        plain = "【身分】\n\n【守則】\n\n【場合規則】\n\n【範例卡】"
        for model in ("別家的模型", "", None):
            self.assertEqual(plain, persona_system(**self._layers(), model=model))

    def test_notes_alone_are_not_a_system_prompt(self):
        # 人設一個字都沒讀到時不單獨送補丁：回空字串，呼叫端才會退回自己的預設 prompt
        self._file("models/abc.txt", "【abc 的毛病】")
        self._file("rules.txt", "  \n")
        self.assertEqual("【abc 的毛病】", model_notes(MODEL), "補丁本身對得上")
        self.assertEqual("", persona_system(identity=self.dir / "沒有身分.txt", guardrails=self.dir / "沒有守則.txt",
                                            rules=self.dir / "rules.txt", examples=None, model=MODEL))

    def test_notes_can_be_as_fine_as_the_version_and_go_from_coarse_to_fine(self):
        for stem, text in (("abc3.8-27b", "【這個大小】"), ("abc", "【整個家族】"), ("abc3.8", "【這一版】"), ("abc3", "【這一代】"),
                           ("27b", "【只講大小】"), ("q4", "【只講量化】")):
            self._file(f"models/{stem}.txt", text)
        self._file("models/abc.md", "不是補丁：只認 .txt")
        self.assertEqual("【整個家族】\n\n【這一代】\n\n【這一版】\n\n【這個大小】\n\n【只講大小】\n\n【只講量化】", model_notes(MODEL))

    def test_the_file_names_are_the_same_files_the_notes_come_from(self):
        """主控台換主模型時列出新舊兩顆接的補丁：跟真的接上的是同一批檔、同一個順序。"""
        for stem, text in (("abc", "【整個家族】"), ("abc3.8", "【這一版】"), ("xyz", "【別顆】")):
            self._file(f"models/{stem}.txt", text)
        self.assertEqual(("abc.txt", "abc3.8.txt"), model_note_files(MODEL))
        self.assertEqual("【整個家族】\n\n【這一版】", model_notes(MODEL))
        self.assertEqual((), model_note_files(""))

    def test_notes_for_another_version_or_size_are_left_out(self):
        for stem in ("abc2.5", "abc2", "abc3.5", "abc35", "7b", "abc3.8-7b", "bc", "q8", "xyz",
                     "ab", "abc3.8-2", "2"):      # 最後三個：停在一個字或一串數字的中間
            self._file(f"models/{stem}.txt", f"【{stem}】")
        self.assertEqual("", model_notes(MODEL))

    def test_a_number_followed_by_a_letter_is_another_model(self):
        self._file("models/abc-4.txt", "【4 這一代】")
        for other in ("abc-4o-mini", "Abc-4n"):
            self.assertEqual("", model_notes(other), other)
        for same in ("abc-4-mini", "Abc-4.1", "abc-4"):
            self.assertEqual("【4 這一代】", model_notes(same), same)
        self._file("models/abc.txt", "【整個家族】")
        self.assertEqual("【整個家族】", model_notes("abc4o"), "字母後面接數字算對上：家族名接版本")

    def test_separators_written_differently_are_the_same_name(self):
        # 同一顆模型各家後端分段的寫法不同，補丁檔不必每種寫法各放一份
        self._file("models/abc3.8-27b.txt", "【這個大小】")
        for name in ("Abc3.8-27B", "abc3.8:27b", "org/abc3.8_27b", "Abc3.8 27B"):
            self.assertEqual("【這個大小】", model_notes(name), name)
        self._file("models/fast_b.txt", "【檔名用底線分段】")
        for name in ("xyz-Fast-B", "xyz:fast_b"):
            self.assertEqual("【檔名用底線分段】", model_notes(name), name)

    def test_with_or_without_a_separator_are_different_names(self):
        self._file("models/abc4.txt", "【黏在一起的寫法】")
        self._file("models/abc-5.txt", "【分開的寫法】")
        self.assertEqual("", model_notes("abc-4-27b"))
        self.assertEqual("", model_notes("abc5:27b"))
        self.assertEqual("【黏在一起的寫法】", model_notes("abc4:27b"))
        self.assertEqual("【分開的寫法】", model_notes("abc-5-27b"))

    def test_a_later_place_in_the_name_still_counts_when_the_first_one_does_not(self):
        self._file("models/7b.txt", "【只講大小】")
        self.assertEqual("【只講大小】", model_notes("Mini27b-Instruct-7B"), "前面那個 7b 夾在 27b 裡不算，後面那個才是")

    def test_a_name_with_a_prefix_in_front_still_finds_its_family(self):
        self._file("models/abc2.5.txt", "【這一版】")
        self._file("models/user.txt", "【前綴也是一段】")
        self.assertEqual("【前綴也是一段】\n\n【這一版】", model_notes("user.Abc2.5-7B-Instruct-Q4"))
        self.assertEqual("", model_notes("Abc3.8-27B"))

    def test_no_notes_folder_is_no_notes(self):
        self.assertEqual("", model_notes("abc"))

    def test_editing_a_layer_takes_effect_on_the_next_call(self):
        layers = self._layers()
        self.assertIn("【場合規則】", persona_system(**layers, model=None))
        path = self._file("rules.txt", "【改過的場合規則】")
        os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000_000))
        self.assertIn("【改過的場合規則】", persona_system(**layers, model=None))

    def test_the_attached_files_are_logged_once_until_they_change(self):
        self._file("models/abc.txt", "【整個家族】")
        with self.assertLogs(prompt_builder.logger, level="INFO") as first:
            model_notes(MODEL)
            model_notes(MODEL)
        self.assertEqual(1, len(first.records), "同樣的結果連叫兩次只記一行")
        self.assertIn(MODEL, first.output[0])
        self.assertIn("abc.txt", first.output[0])

        self._file("models/abc3.txt", "【這一代】")
        with self.assertLogs(prompt_builder.logger, level="INFO") as added:
            model_notes(MODEL)
            model_notes(MODEL)
        self.assertEqual(1, len(added.records), "多了一個檔再記一行")
        self.assertIn("abc.txt、abc3.txt", added.output[0])

        (self.notes / "abc.txt").unlink()
        with self.assertLogs(prompt_builder.logger, level="INFO") as removed:
            model_notes(MODEL)
        self.assertEqual(1, len(removed.records), "少了一個檔再記一行")
        self.assertNotIn("abc.txt", removed.output[0])
        with self.assertNoLogs(prompt_builder.logger, level="INFO"):
            model_notes(MODEL)

    def test_a_model_no_file_matches_is_logged_too(self):
        # 檔名取錯、對不上的時候，要從 log 看得出這顆模型什麼都沒接
        self._file("models/abc.txt", "【整個家族】")
        with self.assertLogs(prompt_builder.logger, level="INFO") as logs:
            model_notes("別家的模型")
            model_notes("別家的模型")
        self.assertEqual(1, len(logs.records))
        self.assertIn("別家的模型", logs.output[0])
        self.assertIn("沒有接上", logs.output[0])
        with self.assertNoLogs(prompt_builder.logger, level="INFO"):
            for no_model in (None, "", "  "):
                model_notes(no_model)


class SurfacesUseTheSharedLayersTests(unittest.TestCase):
    """/askai、插話、日記都交給同一個函式疊，而且把這次用的模型交進去。"""

    def setUp(self):
        self.calls = []

        def fake(**kwargs):
            self.calls.append(kwargs)
            return "疊好的 system"

        self.fake = fake

    def test_ambient_gives_its_four_layers_and_the_model_it_was_handed(self):
        # 模型是這一輪插話傳進來的那一顆，不在這裡再讀一次設定（中途換模型時補丁會對到別顆）
        from llm.ambient import ambient_reply
        llm = mock.Mock(resolve_ambient_model=lambda: "設定檔這一刻的模型")
        with mock.patch.object(ambient_reply, "persona_system", self.fake), \
                mock.patch.object(ambient_reply, "_get_llm", lambda: llm):
            self.assertEqual("疊好的 system", ambient_reply._load_ambient_prompt("這一輪的模型"))
        settings = ambient_reply._SETTINGS
        self.assertEqual(dict(identity=settings.identity_path, guardrails=settings.guardrails_path, rules=settings.prompt_path,
                              examples=settings.examples_path, model="這一輪的模型"), self.calls[0])

    def test_the_diary_gives_no_examples_and_its_own_model(self):
        from llm.ambient import ambient_diary
        with mock.patch.object(ambient_diary, "persona_system", self.fake):
            self.assertEqual("疊好的 system", ambient_diary._load_diary_prompt("日記的模型"))
        settings = ambient_diary._SETTINGS
        self.assertEqual(dict(identity=settings.identity_path, guardrails=settings.guardrails_path, rules=settings.prompt_path,
                              model="日記的模型", dialogue=False), self.calls[0])

    def test_diary_uses_excerpts_without_reaction_counts_or_reply_labels(self):
        """同一段談話的評分、點名與否都不該改寫日記素材。"""
        from llm.ambient.ambient_diary import _format_interactions
        record = dict(trigger_text="最後一塊蛋糕", reply_text="我有帶叉子啊")
        lines = _format_interactions([record])
        rated = dict(record, directed=True, positive_reactions=32, reaction_count=55)
        self.assertEqual(lines, _format_interactions([rated]))
        excerpt = "\n".join(lines)
        self.assertIn(record["trigger_text"], excerpt)
        self.assertIn(record["reply_text"], excerpt)
        self.assertNotRegex(excerpt, "正向|自發|被問|反應|插話紀錄")
        self.assertEqual([], _format_interactions([]))

    def test_diary_files_keep_safety_before_the_dialogue_boundary(self):
        """正式檔案搬段落時，日記也要有隱私與安全界線，不能帶進跟群友對答的規則。"""
        from llm.ambient import ambient_diary
        for model in (None, "qwen4", "qwen3.8"):
            with self.subTest(model=model):
                text = ambient_diary._load_diary_prompt(model)
                for shared in ("琇紫", "隱私", "未成年", "不想活", "繁體中文", "【日記時間】"):
                    self.assertIn(shared, text)
                for chat in ("【對話專用】", "【回應示範】", "【被問身份", "【動作描述", "[PASS]", "接哪一則"):
                    self.assertNotIn(chat, text)

    def test_askai_gives_its_four_layers_and_the_request_model(self):
        from commands import llm_commands
        with mock.patch.object(llm_commands, "persona_system", self.fake):
            self.assertEqual("疊好的 system", llm_commands.load_system_prompt("主模型"))
        self.assertEqual(dict(identity=llm_commands.IDENTITY_FILE_PATH, guardrails=llm_commands.GUARDRAILS_FILE_PATH,
                              rules=llm_commands.PROMPT_FILE_PATH, examples=llm_commands.EXAMPLES_FILE_PATH, model="主模型"),
                         self.calls[0])

    def test_every_surface_must_be_told_the_model(self):
        from commands import llm_commands
        from llm.ambient import ambient_diary, ambient_reply
        for load in (llm_commands.load_system_prompt, ambient_reply._load_ambient_prompt, ambient_diary._load_diary_prompt):
            with self.subTest(load=load.__qualname__), self.assertRaises(TypeError):
                load()

    def _run_diary(self, *, diary_model, ambient_model):
        """跑一次日記（頻道是假的、不叫模型），回 (交給補丁的模型, 交給 `generate_reply` 的 model, 那個 LLMService)。
        模型怎麼決定走真的 `LLMService`：設定檔的主模型是「主模型」、插話的模型是 `ambient_model`。"""
        from llm.ambient import ambient_diary
        from services.llm_service import LLMService
        llm = LLMService.__new__(LLMService)      # 不連線、不讀設定檔，只借它決定模型的那幾個函式
        llm.model_default = "環境變數的模型"
        llm._load_runtime_config_cached = lambda: SimpleNamespace(model="主模型", ambient_model=ambient_model)
        llm.generate_reply = mock.AsyncMock(return_value=SimpleNamespace(reply="", error_kind=None, prompt_record_log=""))
        settings = SimpleNamespace(
            enabled=True, diary_channel_config_key="diary", source_channel_config_key="source", model=diary_model,
            think=None, debug_log=False, use_shared_identity=True, identity_path="身分", guardrails_path="守則", prompt_path="日記規則")
        channels = SimpleNamespace(DEFAULT_ID=0, load_config=lambda caller=None: {"diary": 123})
        bot = SimpleNamespace(user=None, get_channel=lambda cid: SimpleNamespace(guild=None))
        with mock.patch.object(ambient_diary, "_SETTINGS", settings), \
                mock.patch.object(ambient_diary, "ChannelConfig", channels), \
                mock.patch.object(ambient_diary, "_get_llm", lambda: llm), \
                mock.patch.object(ambient_diary, "persona_system", self.fake):
            asyncio.run(ambient_diary.run_daily_reflection(bot))
        return self.calls[-1]["model"], llm.generate_reply.await_args.kwargs["model"], llm

    def test_the_diary_picks_notes_for_the_model_the_request_really_uses(self):
        for diary_model, ambient_model, used in (("日記專用的模型", "插話的模型", "日記專用的模型"),
                                                 (None, "插話的模型", "插話的模型"),
                                                 (None, None, "主模型")):       # 兩個都沒設：請求退到主模型，補丁也要對它
            with self.subTest(diary_model=diary_model, ambient_model=ambient_model):
                for_notes, for_request, llm = self._run_diary(diary_model=diary_model, ambient_model=ambient_model)
                self.assertEqual(used, llm.resolve_request_model(for_request), "請求實際會用的那一顆")
                self.assertEqual(used, for_notes, "補丁要對同一顆")

    def test_askai_uses_its_default_prompt_when_identity_and_rules_are_both_unreadable(self):
        from commands import llm_commands
        with mock.patch.object(llm_commands.hot_files, "read_text", lambda path, **_k: ""), \
                mock.patch.object(llm_commands, "persona_system", self.fake):
            self.assertEqual(llm_commands.ASKAI_SETTINGS.default_system_prompt, llm_commands.load_system_prompt("主模型"))
        self.assertEqual([], self.calls)

    def test_ambient_and_diary_use_their_own_defaults_when_no_persona_file_is_readable(self):
        # 走真的 `persona_system`：補丁對得上、人設檔全讀不到時，不能拿只有補丁的字串當 system
        from llm.ambient import ambient_diary, ambient_reply
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "models").mkdir()
        (folder / "models" / "abc.txt").write_text("【abc 的毛病】", encoding="utf-8")
        nowhere = SimpleNamespace(use_shared_identity=True, identity_path=str(folder / "沒有身分.txt"),
                                  guardrails_path=str(folder / "沒有守則.txt"), prompt_path=str(folder / "沒有規則.txt"),
                                  use_examples=True, examples_path=str(folder / "沒有範例.txt"))
        self.addCleanup(hot_files._cache.clear)
        with mock.patch.object(prompt_builder, "MODEL_NOTES_DIR", folder / "models"), \
                mock.patch.dict(prompt_builder._logged_notes, clear=True), \
                mock.patch.object(ambient_reply, "_SETTINGS", nowhere), mock.patch.object(ambient_diary, "_SETTINGS", nowhere):
            self.assertEqual("【abc 的毛病】", model_notes(MODEL), "補丁本身對得上")
            self.assertEqual(ambient_reply._DEFAULT_AMBIENT_PROMPT, ambient_reply._load_ambient_prompt(MODEL))
            self.assertEqual(ambient_diary._DEFAULT_DIARY_PROMPT, ambient_diary._load_diary_prompt(MODEL))

    def test_the_three_surfaces_point_at_the_same_persona_files(self):
        # 路徑在三個設定類別各寫一份：只改其中一份，三個場合就不再是同一個人設，而且沒有東西會報錯
        from sys_settings.llm_settings import AmbientChatSettings, AskAICommandSettings, DiaryReflectionSettings
        ambient, askai, diary = AmbientChatSettings(), AskAICommandSettings(), DiaryReflectionSettings()
        self.assertEqual(1, len({ambient.identity_path, askai.identity_file_path, diary.identity_path}), "身分檔")
        self.assertEqual(1, len({ambient.guardrails_path, askai.guardrails_file_path, diary.guardrails_path}), "守則檔")
        self.assertEqual(ambient.examples_path, askai.examples_file_path, "範例卡（日記不用）")

    def test_the_real_notes_folder_holds_only_lowercase_txt_files_with_content(self):
        # 只認 .txt；比對不分大小寫，檔名大小寫各一份會兩個都接上；空檔接不上任何東西卻看起來像有補丁
        folder = prompt_builder.MODEL_NOTES_DIR
        for path in sorted(folder.iterdir()) if folder.is_dir() else []:
            with self.subTest(file=path.name):
                self.assertTrue(path.is_file() and path.suffix == ".txt", "補丁資料夾只放 .txt")
                self.assertEqual(path.name.lower(), path.name, "檔名一律小寫")
                self.assertTrue(path.read_text(encoding="utf-8").strip(), "內容不能是空的")


class AskerProfileTests(unittest.TestCase):
    def test_the_block_names_the_asker_but_not_the_time(self):
        """放 system 最後：會變的時間不放這裡（放 user 段），同一人連問時 system 才一字不差、提示詞快取對得上。"""
        text = asker_profile_block(display_name="甲#1111", user_id=1111, persona_text=None, guild_name="觀星台",
                                   channel_name="乾爹串")
        self.assertTrue(text.startswith("<asker_profile>\n"))
        for line in ("display_name: 甲#1111", "user_id: 1111", "persona_summary: （無）", "guild_name: 觀星台",
                     "channel_name: 乾爹串", "</asker_profile>"):
            self.assertIn(line, text)
        self.assertNotIn("time", text)


if __name__ == "__main__":
    unittest.main()
