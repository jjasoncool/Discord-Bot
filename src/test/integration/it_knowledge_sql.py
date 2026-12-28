"""夜間資料庫（`llm/storage/knowledge_store.py`）的 SQL 在真的 Postgres 上跑一次。表全換成這條連線的暫存表
（`knowledge.` 換成 `pg_temp.`，換不乾淨就停），連線關掉就消失，不碰正式表。

守的底線：
  - 手寫的詞與詞義夜間改不動、群主改得動；本地草稿不能直接變可信
  - 退回只改狀態、不刪列；發布清單只有可信的詞義
  - 晚上的候選：排除有結論的與手寫的；同一種模式查過的不再出現，有新紀錄才再上來；判定不用寫、查不到的各自隔幾天
  - 意思變了：新的一條可信、舊的記結束日也還可信；結束了的、重查沒過的、不熱門的不提早到期
  - 專有名詞熱門也不提早，上次驗證或重查之後有人問過「X 是誰」才排（別名也算，插話查過的不算；結束了的、手寫的、
    退回的不排；只留幾筆紀錄時一般訊息的問句先留）
  - 熱度：一般聊天裡讀得到的頻道講到的人數，英數照字界、已刪與別的伺服器不算
  - 白天的候選：同一個來源、同一則、同一個詞只記一次（沒有訊息的也一樣）
  - 照跑不寫做完幾晚只算核對過夠多項的（開寫入前的守門靠它）；重啟時跑中的那輪改成失敗

同檔另有詞的大小寫與別名、事件與人物、熱度、本地草稿重查幾組。

執行（容器內，pgvector 要在）：
    docker exec -w /app discord-bot python -m test.integration.it_knowledge_sql
"""
import contextlib
import re
import sys
from datetime import date, datetime, timedelta
from unittest import mock

from llm.storage import knowledge_store as ks
from sys_settings.llm_settings import LLMServiceSettings
from sys_settings.time_settings import APP_TZ


def _temp_sql() -> dict[str, str]:
    """模組裡寫著分區的 SQL（建表語句與 `_SQL_*`）→ 指向暫存表的版本。"""
    patched = {}
    for name, value in vars(ks).items():
        if isinstance(value, str) and (name == "_DDL" or name.startswith("_SQL_")):
            out = re.sub(r"CREATE TABLE IF NOT EXISTS knowledge\.(\w+)", r"CREATE TEMP TABLE IF NOT EXISTS \1", value)
            patched[name] = out.replace("knowledge.", "pg_temp.")
    assert patched and not any("knowledge." in sql for sql in patched.values()), "還有指向正式分區的語句，停止"
    assert "CREATE TABLE IF NOT EXISTS" not in patched["_DDL"], "會建正式表，停止"
    return patched


def main() -> int:
    real = LLMServiceSettings().pgvector_connect()

    class SameConn:
        """每次取 cursor 都用同一條連線：暫存表只在建立它的那條連線看得到。"""

        @contextlib.contextmanager
        def pgvector_cursor(self, *, commit=False):
            if commit:
                with real, real.cursor() as cur:
                    yield cur
            else:
                with real.cursor() as cur:
                    yield cur

    results = []

    def check(label, ok):
        results.append(bool(ok))
        print(("通過" if ok else "失敗"), label)

    try:
        with contextlib.ExitStack() as stack:
            for name, sql in _temp_sql().items():
                stack.enter_context(mock.patch.object(ks, name, sql))
            stack.enter_context(mock.patch.object(ks.KnowledgeStore, "DDL", ks._DDL))
            stack.enter_context(mock.patch.object(ks.KnowledgeStore, "SCHEMA", None))   # 不建分區
            store = ks.KnowledgeStore(db=SameConn())
            store.last_runs()          # 建表
            with real.cursor() as cur:
                cur.execute("SELECT to_regclass('pg_temp.terms') IS NOT NULL, to_regclass('pg_temp.runs') IS NOT NULL,"
                            " (SELECT relpersistence FROM pg_class WHERE oid = to_regclass('pg_temp.senses'))")
                temp_terms, temp_runs, persistence = cur.fetchone()
            check("只建在暫存表", temp_terms and temp_runs and persistence == "t")

            meme = store.upsert_term("何意味", kind="group")
            check("同一個詞再寫回同一個 id", store.upsert_term("何意味", kind="both") == meme)
            store.add_alias(meme, "何意味？", kind="typo")
            store.add_alias(meme, "何意味？", kind="typo")
            check("照別名找得到詞", store.find_term("何意味？").id == meme)
            mygo = store.upsert_term("MyGO")
            check("大小寫不同算同一個詞", store.upsert_term("mygo") == mygo and store.find_term("MYGO").id == mygo)
            try:
                with real, real.cursor() as cur:
                    cur.execute("INSERT INTO pg_temp.terms (term) VALUES ('MYGO')")
                check("小寫的唯一索引擋得住", False)
            except Exception:
                check("小寫的唯一索引擋得住", True)
            py = store.upsert_term("PY")
            for alias in ("py", "派森", "Py派森", "PY派森"):
                store.add_alias(py, alias)
            with real.cursor() as cur:
                cur.execute("SELECT alias FROM pg_temp.aliases WHERE term_id = %s ORDER BY alias", (py,))
                check("只差大小寫的別名不另存（跟詞本身、跟已有的別名）",
                      [r[0] for r in cur.fetchall()] == ["Py派森", "派森"])
            manual =store.upsert_term("老黃", kind="public", source="manual")
            check("手寫的詞夜間改不動、照樣回 id", store.upsert_term("老黃", kind="group") == manual
                  and store.find_term("老黃").kind == "public" and store.find_term("老黃").source == "manual")
            store.set_full_match(meme, True)
            check("要完整比對", store.find_term("何意味").full_match)

            today = date(2026, 11, 26)
            sense = store.add_sense(ks.Sense(term_id=meme, category="meme", meaning="原意", group_usage="群裡的用法",
                                             first_seen=today - timedelta(days=3), author="claude-sonnet-5-5"))
            store.add_evidence(ks.Evidence(sense_id=sense, quote="引文", url="https://a.example", verified=True))
            store.add_evidence(ks.Evidence(sense_id=sense, quote="訊息", message_id=123456789012345678, verified=True))
            check("升成可信", store.set_sense_status(sense, "trusted"))
            published = store.trusted_published()
            check("發布清單：可信的詞義連同別名", len(published) == 1 and published[0].term == "何意味"
                  and published[0].aliases == ("何意味？",) and published[0].full_match
                  and published[0].first_seen == today - timedelta(days=3))
            check("本週新升的", [row["sense_id"] for row in store.promoted_since(datetime.now(APP_TZ) - timedelta(days=7))]
                  == [sense])
            check("退回只改狀態", store.set_sense_status(sense, "reverted", actor="manual") and store.trusted_published() == [])
            with real.cursor() as cur:
                cur.execute("SELECT count(*) FROM pg_temp.senses")
                check("列還在", cur.fetchone()[0] == 1)

            mine = store.add_sense(ks.Sense(term_id=manual, category="news", meaning="手寫的", source="manual",
                                            status="trusted"))
            check("手寫的詞義夜間改不動", store.set_sense_status(mine, "retired") is False)
            check("群主自己改得動", store.set_sense_status(mine, "retired", actor="manual") is True)
            try:
                store.add_sense(ks.Sense(term_id=meme, category="meme", source="local", status="trusted"))
                check("本地草稿不能直接可信", False)
            except ValueError:
                check("本地草稿不能直接可信", True)
            written = store.write_sense(ks.Sense(term_id=mygo, category="anime", meaning="樂團"),
                                        [ks.Evidence(sense_id=0, quote="引文", url="https://m.example", verified=True,
                                                     checked_via="snippet", snippet="當時的摘要")],
                                        promote=True)
            with real.cursor() as cur:
                cur.execute("SELECT s.status, s.promoted_at IS NOT NULL, count(e.id), max(e.checked_via), max(e.snippet)"
                            " FROM pg_temp.senses s LEFT JOIN pg_temp.evidence e ON e.sense_id = s.id WHERE s.id = %s"
                            " GROUP BY s.id", (written,))
                check("夜間寫詞義：佐證接上（記怎麼核對的、當時的摘要）、升可信、升級時間記上",
                      cur.fetchone() == ("trusted", True, 1, "snippet", "當時的摘要"))

            jensen = store.upsert_entity("黃仁勳", ("老黃",))
            check("人物別名合併", store.upsert_entity("黃仁勳", ("Jensen",)) == jensen)
            with real.cursor() as cur:
                cur.execute("SELECT aliases FROM pg_temp.entities WHERE id = %s", (jensen,))
                check("兩次的別名都在", sorted(cur.fetchone()[0]) == ["Jensen", "老黃"])
            store.add_event(ks.Event(event_date=today - timedelta(days=1), title="輝達財報", summary="自己的話寫的摘要",
                                     category="tech", entity_ids=(jensen,), sources=("https://n.example/1",)))
            store.add_event(ks.Event(event_date=today - timedelta(days=30), title="舊事", summary="舊", category="tech"))
            events = store.events_between(today - timedelta(days=7), today)
            check("事件照日期撈", [e.title for e in events] == ["輝達財報"] and events[0].entity_ids == (jensen,)
                  and events[0].sources == ("https://n.example/1",))
            check("人物與別名", store.entities() == [(jensen, "黃仁勳", tuple(sorted(store.entities()[0][2])))]
                  and set(store.entities()[0][2]) == {"老黃", "Jensen"})
            check("這個人最近的事件", [e.title for e in store.events_for_entities([jensen])] == ["輝達財報"]
                  and store.events_for_entities([]) == [] and store.events_for_entities([999]) == [])

            dry = store.start_run("evening", mode="dry_run")
            store.progress_run(dry, checked=2, detail={"terms": ["何意味"]})
            store.finish_run(dry, candidates=12, checked=8, written=0, model="claude-sonnet-5-5", usd=0.42)
            with real.cursor() as cur:
                cur.execute("SELECT status, mode, candidates, usd, finished_at IS NOT NULL, detail->'terms'->>0"
                            " FROM pg_temp.runs WHERE id = %s", (dry,))
                check("執行紀錄（模式、進度的細節）", cur.fetchone() == ("done", "dry_run", 12, 0.42, True, "何意味"))
            morning = store.start_run("morning", mode="on")
            latest = store.last_runs()
            check("早上、晚上各自最近一輪", latest["evening"]["id"] == dry and latest["morning"]["id"] == morning
                  and latest["morning"]["status"] == "running")
            check("這段時間的幾輪", [r["id"] for r in store.runs_since(datetime.now(APP_TZ) - timedelta(hours=1))] == [dry, morning]
                  and [r["id"] for r in store.runs_since(datetime.now(APP_TZ) - timedelta(hours=1), kinds=("morning",))] == [morning])
            check("重啟時跑中的改成失敗", store.fail_stale_runs("bot 重啟") == [morning]
                  and store.last_runs()["morning"]["status"] == "failed" and store.last_runs()["morning"]["note"] == "bot 重啟")
            check("各狀態的詞義數", store.sense_counts() == {"reverted": 1, "retired": 1, "trusted": 1})

            day = date(2026, 11, 27)
            asked = ks.Sighting(term="MyGO", origin="asked", seen_on=day, guild_id=1, channel_id=2, message_id=3, author_id=4,
                                quote="MyGO 是什麼", results=({"title": "標題", "url": "https://a.example", "snippet": "摘要"},))
            check("候選寫進去", store.add_sightings([asked]) == 1)
            check("同一則、同一個詞（不分大小寫）、同一個來源只記一次",
                  store.add_sightings([ks.Sighting(term="mygo", origin="asked", seen_on=day, message_id=3)]) == 0)
            check("別的來源照記", store.add_sightings([ks.Sighting(term="MyGO", origin="lookup", seen_on=day, message_id=3)]) == 1)
            plain = ks.Sighting(term="何意味", origin="askai", seen_on=day, message_id=77, author_id=4, quote="何意味是什麼意思")
            looked = ks.Sighting(term="何意味", origin="askai", seen_on=day, message_id=77, author_id=4,
                                 quote="何意味是什麼意思", query="何意味 意思", results=({"url": "https://b.example"},))
            check("/askai 問句先記、查過的後到：不另記一列", store.add_sightings([plain]) == 1 and store.add_sightings([looked]) == 0)
            again = ks.Sighting(term="何意味", origin="askai", seen_on=day, message_id=77, query="何意味 梗")
            store.add_sightings([again, plain])
            with real.cursor() as cur:
                cur.execute("SELECT count(*), max(query), max(results->0->>'url') FROM pg_temp.sightings"
                            " WHERE origin = 'askai' AND message_id = 77")
                check("查詢字與前幾筆補進那列，已有查詢字的不再被蓋", cur.fetchone() == (1, "何意味 意思", "https://b.example"))
            nameless = ks.Sighting(term="群內梗", origin="slang", seen_on=day)
            check("沒有訊息的也只記一次（NULL 也算重複）",
                  store.add_sightings([nameless]) == 1 and store.add_sightings([nameless]) == 0)
            with real.cursor() as cur:
                cur.execute("SELECT term_key, results->0->>'title', author_id FROM pg_temp.sightings WHERE origin = 'asked'")
                check("小寫的鍵、結果存成 JSON、id 存整數", cur.fetchone() == ("mygo", "標題", 4))

            store.add_sightings([ks.Sighting(term="新詞", origin="asked", seen_on=day, message_id=20, author_id=5),
                                 ks.Sighting(term="新詞", origin="lookup", seen_on=day, message_id=21, author_id=6, query="新詞 意思"),
                                 ks.Sighting(term="新詞", origin="asked", seen_on=day, message_id=22, author_id=7),
                                 ks.Sighting(term="何意味", origin="asked", seen_on=day, message_id=30, author_id=5),
                                 ks.Sighting(term="老黃", origin="asked", seen_on=day, message_id=31, author_id=5),
                                 ks.Sighting(term="舊梗", origin="asked", seen_on=day - timedelta(days=40), message_id=32, author_id=5)])
            since = day - timedelta(days=14)
            quiet = {"now": datetime.now(APP_TZ), "not_worth_days": 90, "not_found_days": 30}
            found = store.candidate_keys(since=since, mode="dry_run", limit=10, samples=2, **quiet)
            check("候選照人數排、排除有可信或被退回詞義的（不分大小寫）與手寫的、太舊的不算",
                  [c.term_key for c in found] == ["新詞", "群內梗"])
            new_word = found[0]
            check("人數、次數、寫法、來源、樣本", (new_word.people, new_word.times, new_word.spellings, new_word.origins)
                  == (3, 3, ("新詞",), ("asked", "lookup")) and len(new_word.samples) == 2
                  and new_word.samples[0].message_id == 22 and new_word.samples[1].query == "新詞 意思")
            check2 = store.start_run("evening", mode="dry_run")
            store.mark_checked(["新詞"], check2, up_to_id=new_word.last_id, outcome="written")
            check("照跑不寫查過的，同一種模式不再出現",
                  "新詞" not in [c.term_key for c in store.candidate_keys(since=since, mode="dry_run", limit=10, **quiet)])
            check("開寫入之後還會再查一次",
                  "新詞" in [c.term_key for c in store.candidate_keys(since=since, mode="on", limit=10, **quiet)])
            store.add_sightings([ks.Sighting(term="新詞", origin="asked", seen_on=day, message_id=23, author_id=8)])
            check("有新的出現紀錄就再上來",
                  "新詞" in [c.term_key for c in store.candidate_keys(since=since, mode="dry_run", limit=10, **quiet)])
            written_run = store.start_run("evening", mode="on")
            latest = store.candidate_keys(since=since, mode="on", limit=10, **quiet)
            store.mark_checked(["新詞"], written_run, up_to_id=next(c.last_id for c in latest if c.term_key == "新詞"),
                               outcome="written")
            check("寫入模式查過的，照跑不寫也不再查（開關切來切去不重查）",
                  "新詞" not in [c.term_key for c in store.candidate_keys(since=since, mode="dry_run", limit=10, **quiet)]
                  and "新詞" not in [c.term_key for c in store.candidate_keys(since=since, mode="on", limit=10, **quiet)])
            later = dict(quiet, now=datetime.now(APP_TZ) + timedelta(days=95))
            store.add_sightings([ks.Sighting(term="一般詞", origin="lookup", seen_on=day, message_id=60, author_id=5),
                                 ks.Sighting(term="查不到詞", origin="lookup", seen_on=day, message_id=61, author_id=5)])
            pick = {c.term_key: c for c in store.candidate_keys(since=since, mode="on", limit=20, **quiet)}
            judged = store.start_run("evening", mode="on")
            store.mark_checked(["一般詞"], judged, up_to_id=pick["一般詞"].last_id, outcome="not_worth")
            store.mark_checked(["查不到詞"], judged, up_to_id=pick["查不到詞"].last_id, outcome="not_found")
            store.add_sightings([ks.Sighting(term="一般詞", origin="asked", seen_on=day, message_id=62, author_id=6),
                                 ks.Sighting(term="查不到詞", origin="asked", seen_on=day, message_id=63, author_id=6)])

            def keys_at(now, mode="on"):
                return [c.term_key for c in store.candidate_keys(since=since, mode=mode, limit=20, **dict(quiet, now=now))]

            now = datetime.now(APP_TZ)
            check("判定不用寫的：有新紀錄也要過 90 天", "一般詞" not in keys_at(now)
                  and "一般詞" not in keys_at(now + timedelta(days=89)) and "一般詞" in keys_at(now + timedelta(days=91)))
            check("查不到的：有新紀錄也要過 30 天", "查不到詞" not in keys_at(now + timedelta(days=29))
                  and "查不到詞" in keys_at(now + timedelta(days=31)))
            check("過了間隔、沒有新紀錄的照舊不出現", "新詞" not in keys_at(later["now"]))
            dry_judged = store.start_run("evening", mode="dry_run")
            store.add_sightings([ks.Sighting(term="照跑詞", origin="asked", seen_on=day, message_id=64, author_id=5)])
            dry_pick = {c.term_key: c for c in store.candidate_keys(since=since, mode="dry_run", limit=20, **quiet)}
            store.mark_checked(["照跑詞"], dry_judged, up_to_id=dry_pick["照跑詞"].last_id, outcome="not_worth")
            store.add_sightings([ks.Sighting(term="照跑詞", origin="asked", seen_on=day, message_id=65, author_id=6)])
            check("照跑不寫判定的不擋寫入模式", "照跑詞" not in keys_at(now, "dry_run") and "照跑詞" in keys_at(now))
            store.add_sightings([ks.Sighting(term="本地詞", origin="asked", seen_on=day, message_id=45, author_id=5)])
            local_run = store.start_run("local", mode="on")
            local_key = next(c for c in store.candidate_keys(since=since, mode="on", limit=10, **quiet) if c.term_key == "本地詞")
            store.mark_checked(["本地詞"], local_run, up_to_id=local_key.last_id, outcome="not_worth")
            check("本地補寫的那一輪標過的不算晚上查過",
                  "本地詞" in [c.term_key for c in store.candidate_keys(since=since, mode="on", limit=10, **quiet)])

            draft_term = store.upsert_term("草稿詞", kind="public")
            draft = store.add_sense(ks.Sense(term_id=draft_term, category="tech", meaning="本地寫的", source="local"))
            store.add_sightings([ks.Sighting(term="草稿詞", origin="asked", seen_on=day, message_id=40, author_id=5)])
            check("有本地草稿等重查的詞不當一般候選",
                  "草稿詞" not in [c.term_key for c in store.candidate_keys(since=since, mode="on", limit=10, **quiet)])
            drafts = store.pending_drafts(limit=5)
            check("列出本地草稿（連最新一筆候選紀錄）", [(d.sense_id, d.term) for d in drafts] == [(draft, "草稿詞")]
                  and drafts[0].last_id is not None)
            check("那個詞的樣本", [s.message_id for s in store.samples_for(["草稿詞"], limit=3)["草稿詞"]] == [40])
            check("重查改寫並升級", store.confirm_draft(draft, ks.Sense(term_id=draft_term, category="tech", meaning="線上重寫的"),
                                                 [ks.Evidence(sense_id=0, quote="引文", url="https://d.example",
                                                              verified=True)], promote=True))
            with real.cursor() as cur:
                cur.execute("SELECT status, source, meaning, promoted_at IS NOT NULL,"
                            " (SELECT count(*) FROM pg_temp.evidence WHERE sense_id = %s) FROM pg_temp.senses WHERE id = %s",
                            (draft, draft))
                check("草稿成了夜間寫的可信條目", cur.fetchone() == ("trusted", "nightly", "線上重寫的", True, 1))
            check("已經不是草稿的不動", store.confirm_draft(draft, ks.Sense(term_id=draft_term, category="tech"), [],
                                                    promote=False) is False and store.pending_drafts(limit=5) == [])

            first = store.add_event(ks.Event(event_date=today, title="新卡池", summary="摘要", category="game",
                                             sources=("https://n.example/a",)))
            found_events = store.find_events_by_sources(["https://n.example/a", "https://n.example/z"],
                                                        since=today - timedelta(days=7))
            check("照來源網址找到同一件事", [e.id for e in found_events] == [first]
                  and store.find_events_by_sources(["https://n.example/a"], since=today + timedelta(days=1)) == [])
            store.add_event_sources(first, ["https://n.example/a", "https://n.example/b"], entity_ids=(jensen, jensen))
            merged = next(e for e in store.events_between(today, today) if e.id == first)
            check("來源與人物併進去、不重複", sorted(merged.sources) == ["https://n.example/a", "https://n.example/b"]
                  and merged.entity_ids == (jensen,))

            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET verified_at = now() - interval '200 days' WHERE id = %s", (written,))
            when = datetime.now(APP_TZ)

            def due_ids(ttl, **kw):
                args = dict(default_days=90, now=when, limit=5, retry_days=7, hot_people=5, hot_days=14)
                return [d.sense_id for d in store.senses_due(ttl, **dict(args, **kw))]

            check("到期要重查的：照類別天數、手寫的不算", due_ids({"anime": 180}) == [written] and due_ids({"anime": 365}) == [])
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET heat = 6 WHERE id = %s", (written,))
            check("熱門的到期天數取小的", due_ids({"anime": 365}) == [written]
                  and due_ids({"anime": 365}, hot_people=7) == [])
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET heat = 0 WHERE id = %s", (written,))
            check("重查沒過：記下來", store.mark_rechecked(written) and due_ids({"anime": 180}) == []
                  and due_ids({"anime": 180}, now=when + timedelta(days=8)) == [written])
            check("手寫的記不了重查", store.mark_rechecked(mine) is False)
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET rechecked_at = NULL WHERE id = %s", (written,))

            new_sense = store.supersede_sense(written, ks.Sense(term_id=mygo, category="anime", meaning="新意思",
                                                                active_from=when.date()),
                                              [ks.Evidence(sense_id=0, quote="引文", url="https://m2.example", verified=True)],
                                              ends_on=when.date() - timedelta(days=1))
            with real.cursor() as cur:
                cur.execute("SELECT id, status, active_from, active_to, promoted_at IS NOT NULL FROM pg_temp.senses"
                            " WHERE term_id = %s ORDER BY id", (mygo,))
                rows = cur.fetchall()
            check("意思變了：舊的記到昨天、還是可信，新的從今天起、升可信",
                  rows == [(written, "trusted", None, when.date() - timedelta(days=1), True),
                           (new_sense, "trusted", when.date(), None, True)])
            check("兩條都在發布清單上（白天照日期挑）",
                  {p.sense_id for p in store.trusted_published() if p.term == "MyGO"} == {written, new_sense})
            check("結束了的舊意思不再到期重查", written not in due_ids({"anime": 1}, now=when + timedelta(days=400)))
            check("舊的已經不是可信的：新的不寫", store.supersede_sense(
                mine, ks.Sense(term_id=manual, category="news", meaning="x"), [], ends_on=when.date()) is None)

            # 專有名詞：熱門不提早到期；上次驗證或重查之後有人問過才提早
            hero = store.upsert_term("某角色")
            store.add_alias(hero, "某角")
            named = store.write_sense(ks.Sense(term_id=hero, category="name", meaning="某遊戲的角色"), [], promote=True)
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET verified_at = now() - interval '200 days', heat = 9 WHERE id = %s",
                            (named,))
            check("專有名詞熱門也不提早到期", named not in due_ids({"name": 365}, steady=("name",))
                  and named in due_ids({"name": 365}))

            def asked(categories=("name",), **kw):
                args = dict(now=when, retry_days=7, after_days=7)
                return {d.sense_id: d.questions for d in store.senses_asked_about(categories, **dict(args, **kw))}

            check("沒人問過的不排", named not in asked())
            store.add_sightings([
                ks.Sighting(term="某角", origin="asked", seen_on=today, message_id=60, author_id=21, quote="某角是誰"),
                ks.Sighting(term="某角色", origin="askai", seen_on=today, message_id=61, author_id=22, quote="某角色強不強"),
                ks.Sighting(term="某角色", origin="lookup", seen_on=today, message_id=62, author_id=23)])
            got = asked()
            check("上次驗證之後問過（別名也算）：附上那幾筆，插話查過的不算",
                  sorted(q[:2] for q in got.get(named, ())) == [("askai", "某角色"), ("asked", "某角")])
            check("別的類別不排", named not in asked(("meme",)))
            check("離上次驗證不到幾天的不排", named not in asked(after_days=300))
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.sightings SET created_at = now() - interval '201 days'"
                            " WHERE message_id IN (60, 61, 62)")
            check("驗證之前問的不算", named not in asked())
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.sightings SET created_at = now() WHERE message_id IN (60, 61, 62)")
            store.mark_rechecked(named)
            check("重查過之後，之前的問句不再排", named not in asked(now=when + timedelta(days=30)))
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET rechecked_at = NULL WHERE id = %s", (named,))
            check("拿掉重查紀錄又排得進來（上一條擋的是重查的時間）", named in asked())

            # 只留幾筆紀錄時，一般訊息的問句不被之後 /askai 查過這個詞的紀錄擠掉
            store.add_sightings([ks.Sighting(term="某角色", origin="askai", seen_on=today, message_id=63 + n, author_id=22,
                                             quote="某角色配隊") for n in range(3)])
            kept = asked(rows=2).get(named, ())
            check("只留兩筆：一般訊息的問句在前、再照新到舊",
                  [q[0] for q in kept] == ["asked", "askai"] and kept[0][2] == "某角是誰")

            # 結束了的（被新意思取代的舊意思）、手寫的、退回的專有名詞：驗證之後有人問過也不排
            ended_term = store.upsert_term("舊角色")
            ended = store.write_sense(ks.Sense(term_id=ended_term, category="name", meaning="某遊戲的角色"), [], promote=True)
            hand_term = store.upsert_term("手寫角色", source="manual")
            hand = store.add_sense(ks.Sense(term_id=hand_term, category="name", meaning="某遊戲的角色", status="trusted",
                                            source="manual"))
            gone_term = store.upsert_term("退回角色")
            gone = store.write_sense(ks.Sense(term_id=gone_term, category="name", meaning="某遊戲的角色"), [], promote=True)
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET verified_at = now() - interval '200 days', created_at = now() - interval"
                            " '200 days' WHERE id IN (%s, %s, %s)", (ended, hand, gone))
            store.add_sightings([
                ks.Sighting(term="舊角色", origin="asked", seen_on=today, message_id=70, author_id=21, quote="舊角色是誰"),
                ks.Sighting(term="手寫角色", origin="asked", seen_on=today, message_id=71, author_id=21, quote="手寫角色是誰"),
                ks.Sighting(term="退回角色", origin="asked", seen_on=today, message_id=72, author_id=21, quote="退回角色是誰")])
            check("對照：三條都還有效、是夜間寫的時候，問過就排（手寫的本來就不排）",
                  {ended, gone} <= set(asked()) and hand not in asked())
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET active_to = %s WHERE id = %s", (when.date() - timedelta(days=1), ended))
            store.set_sense_status(gone, "reverted", actor="manual")
            got = asked()
            check("記了結束日的不排", ended not in got)
            check("手寫的不排", hand not in got)
            check("退回的不排", gone not in got)
            with real, real.cursor() as cur:
                cur.execute("UPDATE pg_temp.senses SET active_to = %s WHERE id = %s", (when.date(), ended))
            check("今天才結束的還排（結束日當天還有效）", ended in asked())

            store.add_sightings([ks.Sighting(term="老黃", origin="asked", seen_on=today, message_id=52, author_id=13)])
            store.add_alias(mygo, "買狗")
            with real, real.cursor() as cur:
                # 原始訊息表換成這條連線的暫存表（暫存的分區排在最前面，SQL 不寫分區時讀到的是它）
                cur.execute("CREATE TEMP TABLE discord_messages_raw (message_id TEXT, guild_id TEXT, channel_id TEXT,"
                            " thread_id TEXT, author_id TEXT, content TEXT, created_at TIMESTAMPTZ, is_deleted BOOLEAN)")
                cur.execute("SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
                            " WHERE c.oid = 'discord_messages_raw'::regclass")
                check("熱度讀的是暫存的原始訊息表", cur.fetchone()[0].startswith("pg_temp"))
                fresh = datetime.combine(today, datetime.min.time(), tzinfo=APP_TZ) + timedelta(hours=12)
                rows = [("100", None, "21", "MyGO 好聽", fresh, False),
                        ("100", "200", "22", "超愛mygo", fresh, False),            # 討論串、中文接英數也是字界
                        ("100", None, "21", "mygo again", fresh, False),          # 同一個人只算一次
                        ("100", None, "23", "這叫 买狗 還是 買狗", fresh, False),   # 別名
                        ("100", None, "24", "mygoat 不算", fresh, False),          # 英數要字界
                        ("300", None, "25", "MyGO", fresh, False),               # 讀不到的頻道
                        ("100", None, "26", "MyGO", fresh, True),                # 已刪
                        ("100", None, "27", "MyGO", fresh - timedelta(days=30), False),   # 太舊
                        ("100", None, "28", "草稿詞也有", fresh, False)]
                for n, row in enumerate(rows, start=1):
                    cur.execute("INSERT INTO discord_messages_raw VALUES (%s, '1', %s, %s, %s, %s, %s, %s)", (str(n), *row))
                cur.execute("INSERT INTO discord_messages_raw VALUES ('10', '2', '100', NULL, '29', 'MyGO', %s, false)",
                            (fresh,))                                                       # 別的伺服器
            senses_changed, events_changed = store.refresh_heat(since=today - timedelta(days=14),
                                                                events_since=today - timedelta(days=60), guild_id=1,
                                                                readable=[100, 200], timeout_seconds=10)
            with real.cursor() as cur:
                cur.execute("SELECT id, heat FROM pg_temp.senses WHERE status = 'trusted' ORDER BY id")
                heats = dict(cur.fetchall())
                cur.execute("SELECT heat FROM pg_temp.events WHERE title = '輝達財報'")
                event_heat = cur.fetchone()[0]
            check("熱度：一般聊天裡講到的人數（詞與別名、英數照字界、讀不到的頻道、已刪、太舊、別的伺服器不算）",
                  heats[written] == 3 and heats[new_sense] == 3 and senses_changed >= 1)
            check("中文照子字串", heats[draft] == 1)
            check("事件的熱度照舊看候選紀錄", event_heat >= 1 and events_changed >= 1)
            check("照跑不寫做完幾晚（核對過幾項以上的才算）", store.count_runs("evening", mode="dry_run") == 1
                  and store.count_runs("evening", mode="dry_run", min_checked=8) == 1
                  and store.count_runs("evening", mode="dry_run", min_checked=9) == 0
                  and store.count_runs("evening", mode="on", status="running") >= 1)
            with_detail = store.runs_since(datetime.now(APP_TZ) - timedelta(hours=1), kinds=("evening",), detail=True)
            check("連 detail 一起讀", with_detail and with_detail[0]["detail"] == {"terms": ["何意味"]})
            # 同題試跑只讀當時的樣本，正式候選即使已標查過也不會消失或混進後來的訊息。
            with real.cursor() as cur:
                cur.execute("SELECT id, term_key FROM pg_temp.sightings ORDER BY id LIMIT 1")
                sample_id, key = cur.fetchone()
            same = store.samples_by_ids([sample_id])
            check("只取原本那一筆樣本", list(same) == [key] and [s.id for s in same[key]] == [sample_id])
            trial = store.start_run("local", mode="dry_run")
            store.finish_run(trial, status="done", model="本地", detail={"reason": "compare", "items": []})
            other = store.start_run("local", mode="dry_run")
            store.finish_run(other, status="done", model="本地", detail={"reason": "money"})
            check("比對紀錄不混入故障補寫", [(r["id"], r["model"]) for r in store.comparison_runs()] == [(trial, "本地")])
    finally:
        real.rollback()
        real.close()
    ok = all(results)
    print("全部通過" if ok else "有失敗")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
