"""成員資料（自介、印象、精簡版人格卡、偏好、招牌梗）在 pgvector 的讀寫。

架構定位：服務層（`llm/storage`），不認得 Discord；依賴 `sys_settings`（連線、交易、向量庫建構）、技術層的 embedding 客戶端
  與 llama_index 的資料結構。
  上層：自介與印象（`IntroProfileService`）、persona agent 發布精簡版（`run_publish`）、偏好與招牌梗抽取
  （`preference_extractor`、`signature_tag_extractor`，經 `MemoryService` 與插話記憶）、`/forget_tag`、每日維護的招牌梗衰減；
  讀取端是 `context_retriever` 的人物卡檢索與名字對照。
  下層：pgvector（psycopg2 交易；LlamaIndex 的 PGVectorStore 只用來建表）、embedding 後端。

介面：
- `index_intro_profile`／`index_impression`／`index_auto_personality`／`index_preference_fact`／`index_signature_tag`：
  寫入一份資料；同一份（同 doc_id）重送＝取代。失敗都記 ERROR、不往外丟；回傳值各自不同：auto_personality 回是否寫進去，
  preference_fact 與 signature_tag 回 doc_id（失敗回 None），intro_profile 與 impression 不回傳（成敗都是 None）。
- `list_preference_facts`／`list_signature_tags`：讀；`delete_preference_fact`／`delete_signature_tag`：刪一份。
- `sweep_signature_tags`：招牌梗衰減；`set_signature_tag_flags`：本人退出（`/forget_tag`）。
- `find_user_ids_by_alias`／`aliases_for_users`：用名字找人、找人的名字。
- `get_member_profile_store()`：單例。

規則：
- 寫入一律先算好新向量，再在同一個交易裡刪舊寫新（`_insert`）：任何一步失敗都往外丟、舊資料不動。
- 一份資料一個節點、不切段：同一個 ref_doc_id 有唯一索引，切成兩段會讓整筆寫不進去。
- 別的路徑在管的欄位（招牌梗的 suppressed／blacklisted：本人用 `/forget_tag` 設）寫回時沿用資料庫裡現在的值：
  在同一個交易裡先鎖住舊列再讀，呼叫端讀到的那份可能在算向量的期間就被改了。
- 同步的資料庫與 embedding I/O 都在執行緒裡跑（`_ainsert`）。

例外與決策：
- 寫入用手寫 SQL，不用 LlamaIndex 的 `index.insert`：它的刪除與寫入是兩條連線、兩個交易，向量又在刪除之後才算，
  後端一出錯就變成舊的已刪、新的沒寫，偏好的累積次數跟著歸零。列格式用 LlamaIndex 公開的 `node_to_metadata_dict`，
  和它自己寫的列、讀取端看的欄位一字不差；向量輸入維持 metadata 加內文。
- 寫入失敗只保住舊資料；這次的新內容沒寫進去，要不要重送由呼叫端決定。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from sys_settings.llm_settings import LLMServiceSettings, load_llm_runtime_config
from sys_settings.pgvector_settings import HYBRID_RETRIEVAL_SETTINGS


try:
    from llama_index.core.schema import MetadataMode, NodeRelationship, RelatedNodeInfo, TextNode
    from llama_index.core.vector_stores.utils import node_to_metadata_dict
    from llama_index.vector_stores.postgres import PGVectorStore
    from llm.client.embedding_client import SafeLLMEmbedding, make_safe_llm_embedding
except Exception:  # pragma: no cover - 依賴可能在部份環境尚未安裝
    MetadataMode = None
    NodeRelationship = None
    RelatedNodeInfo = None
    TextNode = None
    node_to_metadata_dict = None
    SafeLLMEmbedding = None
    make_safe_llm_embedding = None
    PGVectorStore = None


#: 同一份資料（同 doc_id）的舊列。LlamaIndex 把 doc_id 寫在 metadata 的三個鍵，三個都比，哪一版寫的列都找得到
_DOC_WHERE = "metadata_->>'ref_doc_id' = %s OR metadata_->>'doc_id' = %s OR metadata_->>'document_id' = %s"
_DELETE_DOC_SQL = "DELETE FROM {table} WHERE " + _DOC_WHERE
#: 寫回前鎖住舊列再讀：改旗標的 UPDATE 會等這個交易結束，不會在讀完之後、刪掉之前插進來
_LOCK_DOC_SQL = "SELECT metadata_ FROM {table} WHERE " + _DOC_WHERE + " ORDER BY id DESC FOR UPDATE"
#: 表格是 LlamaIndex 建的；text_search_tsv 由資料庫從 text 自動產生，id 由序列給
_INSERT_ROW_SQL = "INSERT INTO {table} (text, metadata_, node_id, embedding) VALUES (%s, %s::json, %s, %s::vector)"


logger = logging.getLogger(__name__)


@runtime_checkable
class MemberProfileStore(Protocol):
    async def index_intro_profile(
        self,
        *,
        guild_id: int,
        channel_id: int,
        author_id: int,
        alias: str,
        wuwa_uid: str,
        bio: str,
        message_to_all: str,
    ) -> None:
        """將自我介紹資料寫入 RAG/向量資料庫。"""

    async def index_impression(
        self,
        *,
        guild_id: int,
        channel_id: int,
        author_id: int,
        target_user_id: int,
        target_alias: str,
        target_habit: str,
        impression: str,
        moderation_metadata: dict[str, str] | None = None,
    ) -> None:
        """將他人印象資料寫入 RAG/向量資料庫。"""

    async def index_auto_personality(
        self,
        *,
        guild_id: int,
        author_id: int,
        alias: str,
        personality: str,
        extra_metadata: dict[str, str] | None = None,
    ) -> bool:
        """將 LLM 自動萃取的人格描述寫入 RAG/向量資料庫。回傳是否寫入成功。

        `extra_metadata` 會蓋在預設 metadata 上。
        """


class NullMemberProfileStore:
    """預設 no-op 串接，尚未接真正向量庫前使用。"""

    async def index_intro_profile(
        self,
        *,
        guild_id: int,
        channel_id: int,
        author_id: int,
        alias: str,
        wuwa_uid: str,
        bio: str,
        message_to_all: str,
    ) -> None:
        _ = (guild_id, channel_id, author_id, alias, wuwa_uid, bio, message_to_all)

    async def index_impression(
        self,
        *,
        guild_id: int,
        channel_id: int,
        author_id: int,
        target_user_id: int,
        target_alias: str,
        target_habit: str,
        impression: str,
        moderation_metadata: dict[str, str] | None = None,
    ) -> None:
        _ = (
            guild_id,
            channel_id,
            author_id,
            target_user_id,
            target_alias,
            target_habit,
            impression,
            moderation_metadata,
        )

    async def index_auto_personality(
        self,
        *,
        guild_id: int,
        author_id: int,
        alias: str,
        personality: str,
        extra_metadata: dict[str, str] | None = None,
    ) -> bool:
        _ = (guild_id, author_id, alias, personality, extra_metadata)
        return False   # 沒有真的寫到任何地方

    def aliases_for_users(self, *, guild_id: int, user_ids: list[str]) -> dict[str, list[str]]:
        _ = (guild_id, user_ids)
        return {}


class PgVectorMemberProfileStore:
    """以 pgvector 實作的 MemberProfileStore。"""

    def __init__(self) -> None:
        self.settings = LLMServiceSettings()
        source = HYBRID_RETRIEVAL_SETTINGS.get_source("member_profile")
        self.table_name = (
            source.table_name
            if source is not None
            else "discord_member_profiles_index"
        )
        self.embed_dim = HYBRID_RETRIEVAL_SETTINGS.pgvector_embed_dim
        self._embed_model = None
        self._embed_model_name: str | None = None
        self._vector_store = None
        self._schema_ready = False
        # 保護 _get_vector_store / _get_embed_model 的 lazy init 與熱切換，避免多 thread race。
        self._index_lock = threading.RLock()

    def _get_physical_table_name(self) -> str:
        """LlamaIndex PGVectorStore 的實體表名稱通常為 data_<table_name>。

        消毒（僅允許英數與底線，避免 identifier 注入）已收斂到
        `HybridRetrievalSettings.physical_table()`，四處呼叫端共用同一份。
        """
        return HYBRID_RETRIEVAL_SETTINGS.physical_table(self.table_name)

    def _get_db_conn(self):
        return self.settings.pgvector_connect()

    def _ensure_schema_constraints(self) -> None:
        """建立跨環境可重現的約束（idempotent）。"""
        if self._schema_ready:
            return

        table = self._get_physical_table_name()

        try:
            with self._get_db_conn() as conn:
                with conn.cursor() as cur:
                    # 1) 先去重：同 ref_doc_id 只保留最新一筆
                    cur.execute(
                        f"""
                        WITH ranked AS (
                            SELECT
                                id,
                                metadata_->>'ref_doc_id' AS ref_doc_id,
                                ROW_NUMBER() OVER (
                                    PARTITION BY metadata_->>'ref_doc_id'
                                    ORDER BY id DESC
                                ) AS rn
                            FROM {table}
                            WHERE metadata_->>'ref_doc_id' IS NOT NULL
                        )
                        DELETE FROM {table} t
                        USING ranked r
                        WHERE t.id = r.id
                          AND r.rn > 1;
                        """
                    )

                    # 2) 對 ref_doc_id 建立唯一索引，確保相同業務 key 不重複
                    cur.execute(
                        f"""
                        CREATE UNIQUE INDEX IF NOT EXISTS {self.table_name}_uniq_ref_doc_id
                        ON {table} ((metadata_->>'ref_doc_id'))
                        WHERE metadata_->>'ref_doc_id' IS NOT NULL;
                        """
                    )

                    # 3) 補常用查詢索引（guild + profile_kind + author/target）
                    cur.execute(
                        f"""
                        CREATE INDEX IF NOT EXISTS {self.table_name}_idx_profile_author
                        ON {table} (
                            (metadata_->>'guild_id'),
                            (metadata_->>'profile_kind'),
                            (metadata_->>'author_id')
                        );
                        """
                    )
                    cur.execute(
                        f"""
                        CREATE INDEX IF NOT EXISTS {self.table_name}_idx_profile_target
                        ON {table} (
                            (metadata_->>'guild_id'),
                            (metadata_->>'profile_kind'),
                            (metadata_->>'target_user_id')
                        );
                        """
                    )

            self._schema_ready = True
            logger.info("Intro RAG schema constraints ready: table=%s", table)
        except Exception as exc:
            logger.error("建立 Intro RAG schema constraints 失敗: %s", exc, exc_info=True)

    def _delete_existing_doc(self, *, doc_id: str) -> None:
        """刪掉一份資料（管理用的 delete_*）；寫入的取代在 `_insert` 的交易裡做，不走這裡。"""
        table = self._get_physical_table_name()
        try:
            with self._get_db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(_DELETE_DOC_SQL.format(table=table), (doc_id, doc_id, doc_id))
        except Exception as exc:
            logger.error("刪除舊 Intro RAG 文件失敗: doc_id=%s err=%s", doc_id, exc, exc_info=True)

    def _dependencies_ready(self) -> bool:
        if any(dep is None for dep in (TextNode, node_to_metadata_dict, SafeLLMEmbedding, PGVectorStore)):
            logger.warning("Intro RAG 依賴未就緒，略過 pgvector 寫入。")
            return False
        return True

    def _get_embed_model(self):
        runtime_config = load_llm_runtime_config(self.settings.llm_runtime_model_path)
        embed_model_name = runtime_config.embed_model
        # Fast path：model 沒變直接返回，不進 lock
        if self._embed_model is not None and self._embed_model_name == embed_model_name:
            return self._embed_model

        # 首次 init 或 runtime 熱切換 → 進 lock 保護 mutation（self._embed_model / self._embed_model_name）
        with self._index_lock:
            if self._embed_model is not None and self._embed_model_name == embed_model_name:
                return self._embed_model
            self._embed_model = make_safe_llm_embedding(
                settings=self.settings,
                runtime_config=runtime_config,
            )
            self._embed_model_name = embed_model_name
            return self._embed_model

    def _get_vector_store(self):
        """LlamaIndex 的 PGVectorStore：只用來建表與決定 metadata 的寫法，寫入走 `_insert` 自己的交易。

        第一次呼叫時建表（沒有才建）、補唯一索引與查詢索引。兩者失敗都只記 log、不往外丟（LlamaIndex 建表失敗只記
        WARNING，`_ensure_schema_constraints` 記 ERROR），這個行程也不會再試：新環境第一次寫入時資料庫要是正常的，
        不然之後的寫入都會因為表不存在而失敗，要重啟才會再建。
        """
        # Fast path：已 init 過直接返回，不進 lock
        if self._vector_store is not None:
            return self._vector_store

        # 首次 init 由 lock 保護；double-checked 避免 lock 釋放後重複建立
        with self._index_lock:
            if self._vector_store is not None:
                return self._vector_store
            vector_store = self.settings.pgvector_vector_store(
                table_name=self.table_name,
                embed_dim=self.embed_dim,
            )
            # 空的 add：只觸發 LlamaIndex 建表、不寫任何列。寫入走手寫 SQL，新環境第一次寫入前表要先存在
            vector_store.add([])
            self._ensure_schema_constraints()
            self._vector_store = vector_store
            return vector_store

    @staticmethod
    def _profile_node(*, doc_id: str, text: str, metadata: dict[str, str]):
        """一份資料一個節點（不切段）。SOURCE 關係給出 ref_doc_id；沒設的話 LlamaIndex 會把它寫成字串 "None"。"""
        return TextNode(
            text=text,
            metadata=dict(metadata),
            relationships={NodeRelationship.SOURCE: RelatedNodeInfo(node_id=doc_id)},
        )

    def _insert(
        self, *, doc_id: str, text: str, metadata: dict[str, str], keep_current: tuple[str, ...] = (),
    ) -> None:
        """先算好新向量，再在同一個交易裡刪舊寫新；任何一步失敗都往外丟，舊資料不動。

        `keep_current`：這些 metadata 欄位寫回時沿用資料庫裡現在的值（別的路徑在管，例如 `/forget_tag` 設的旗標），
        沒有舊列就用呼叫端給的。
        """
        vector_store = self._get_vector_store()
        node = self._profile_node(doc_id=doc_id, text=text, metadata=metadata)
        # 先算向量：後端連不上、逾時、5xx 都在這裡丟出，這時資料庫還沒碰
        [embedding] = self._get_embed_model().get_text_embedding_batch(
            [node.get_content(metadata_mode=MetadataMode.EMBED)]
        )
        table = self._get_physical_table_name()
        # 刪舊與寫新在同一條連線、同一個交易：寫入失敗或行程中斷時資料庫整段回滾，舊列還在
        with self.settings.pgvector_cursor(commit=True) as cur:
            if keep_current:
                cur.execute(_LOCK_DOC_SQL.format(table=table), (doc_id, doc_id, doc_id))
                current = cur.fetchone()
                if current is not None:
                    stored = json.loads(current[0]) if isinstance(current[0], str) else (current[0] or {})
                    # 向量是用呼叫端給的值算的；這幾個旗標只是 metadata 裡的幾行，對向量的影響可以忽略
                    node.metadata.update({key: stored[key] for key in keep_current if key in stored})
            row_metadata = node_to_metadata_dict(node, remove_text=True, flat_metadata=vector_store.flat_metadata)
            cur.execute(_DELETE_DOC_SQL.format(table=table), (doc_id, doc_id, doc_id))
            cur.execute(
                _INSERT_ROW_SQL.format(table=table),
                (
                    node.get_content(metadata_mode=MetadataMode.NONE),
                    json.dumps(row_metadata),
                    node.node_id,
                    list(embedding),   # psycopg2 送成陣列，資料庫轉成 vector；維度不對會在交易內被拒
                ),
            )

    async def _ainsert(
        self, *, doc_id: str, text: str, metadata: dict[str, str], keep_current: tuple[str, ...] = (),
    ) -> None:
        """把同步 _insert 丟到 executor thread，避免阻塞 event loop。

        _insert 內含 embedding HTTP 與 pgvector 的刪舊寫新，皆為同步 IO，
        直接 await 會讓整個 event loop 停住（影響語音 heartbeat / 其他 callback）。
        """
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            lambda: self._insert(doc_id=doc_id, text=text, metadata=metadata, keep_current=keep_current),
        )

    async def index_intro_profile(
        self,
        *,
        guild_id: int,
        channel_id: int,
        author_id: int,
        alias: str,
        wuwa_uid: str,
        bio: str,
        message_to_all: str,
    ) -> None:
        if not self._dependencies_ready():
            return

        try:
            text = (
                f"[Intro Profile]\n"
                f"alias: {alias or '-'}\n"
                f"wuwa_uid: {wuwa_uid or '-'}\n"
                f"bio: {bio or '-'}\n"
                f"message_to_all: {message_to_all or '-'}"
            )
            metadata = {
                "doc_type": "member_profile",
                "profile_kind": "intro_profile",
                "guild_id": str(guild_id),
                "channel_id": str(channel_id),
                "author_id": str(author_id),
                "alias": alias or "",
                "wuwa_uid": wuwa_uid or "",
            }
            doc_id = f"intro_profile:{guild_id}:{author_id}"
            await self._ainsert(doc_id=doc_id, text=text, metadata=metadata)
        except Exception as exc:
            logger.error("寫入 intro profile 至 pgvector 失敗（沒寫進去，舊資料保留）: %s", exc, exc_info=True)

    async def index_impression(
        self,
        *,
        guild_id: int,
        channel_id: int,
        author_id: int,
        target_user_id: int,
        target_alias: str,
        target_habit: str,
        impression: str,
        moderation_metadata: dict[str, str] | None = None,
    ) -> None:
        if not self._dependencies_ready():
            return

        try:
            text = (
                f"[Member Impression]\n"
                f"target_user_id: {target_user_id}\n"
                f"target_alias: {target_alias or '-'}\n"
                f"target_habit: {target_habit or '-'}\n"
                f"impression: {impression or '-'}"
            )
            metadata = {
                "doc_type": "member_profile",
                "profile_kind": "impression",
                "guild_id": str(guild_id),
                "channel_id": str(channel_id),
                "author_id": str(author_id),
                "target_user_id": str(target_user_id),
                "target_alias": target_alias or "",
            }
            if moderation_metadata:
                for key, value in moderation_metadata.items():
                    if value is None:
                        continue
                    metadata[str(key)] = str(value)
            doc_id = f"impression:{guild_id}:{author_id}:{target_user_id}"
            await self._ainsert(doc_id=doc_id, text=text, metadata=metadata)
        except Exception as exc:
            logger.error("寫入 member impression 至 pgvector 失敗（沒寫進去，舊資料保留）: %s", exc, exc_info=True)

    async def index_auto_personality(
        self,
        *,
        guild_id: int,
        author_id: int,
        alias: str,
        personality: str,
        extra_metadata: dict[str, str] | None = None,
    ) -> bool:
        """寫入（同 doc_id 取代舊的）。成功回 True；依賴未就緒或寫入失敗回 False（不丟例外，舊的那張保留）。"""
        if not self._dependencies_ready():
            return False

        try:
            text = (
                f"[Auto Personality]\n"
                f"alias: {alias or '-'}\n"
                f"personality: {personality or '-'}"
            )
            metadata = {
                "doc_type": "member_profile",
                "profile_kind": "auto_personality",
                "guild_id": str(guild_id),
                "author_id": str(author_id),
                "alias": alias or "",
                # 用 UTC ISO 8601；排程啟動補跑判斷會 query 這個欄位
                "last_extracted_at": datetime.now(timezone.utc).isoformat(),
            }
            # persona agent 發布精簡版時用來標記來源與版本
            metadata.update(extra_metadata or {})
            doc_id = f"auto_personality:{guild_id}:{author_id}"
            await self._ainsert(doc_id=doc_id, text=text, metadata=metadata)
            return True
        except Exception as exc:
            logger.error("寫入 auto personality 至 pgvector 失敗（沒寫進去，舊資料保留）: %s", exc, exc_info=True)
            return False

    # ── 功能二記憶：使用者偏好事實 preference_fact（Phase C-1 儲存層）─────────
    # 與 intro/impression/auto_personality 同表，用 profile_kind='preference_fact' 區分。
    # 不同於前三者「一人一卡」，preference_fact 是「一人多筆原子事實」，doc_id 含 fact_key 雜湊。

    @staticmethod
    def _preference_doc_id(guild_id: int, author_id: int, fact_key: str) -> str:
        """同一件偏好（同 fact_key）→ 同 doc_id → app 層 replace，不重複堆積。"""
        key_hash = hashlib.sha1(
            f"{guild_id}:{author_id}:{fact_key}".encode("utf-8")
        ).hexdigest()[:12]
        return f"preference_fact:{guild_id}:{author_id}:{key_hash}"

    async def index_preference_fact(
        self,
        *,
        guild_id: int,
        author_id: int,
        alias: str,
        fact: str,
        fact_key: str,
        category: str,
        confidence: float,
        status: str,
        mention_count: int,
        first_seen: str,
        last_seen: str,
    ) -> str | None:
        """寫入/更新一筆使用者偏好事實。回傳 doc_id（失敗回 None）。

        status: "tentative"（首見、不公開引用）| "trusted"（≥2 次或 /remember，才會被召回）。
        同 fact_key 重送＝replace（呼叫端先讀舊 mention_count 再 +1 帶進來）。
        """
        if not self._dependencies_ready():
            return None
        try:
            doc_id = self._preference_doc_id(guild_id, author_id, fact_key)
            text = (
                f"[Preference Fact]\n"
                f"alias: {alias or '-'}\n"
                f"category: {category or '-'}\n"
                f"fact: {fact or '-'}"
            )
            metadata = {
                "doc_type": "member_profile",
                "profile_kind": "preference_fact",
                "guild_id": str(guild_id),
                "author_id": str(author_id),
                "alias": alias or "",
                "doc_id": doc_id,
                "fact": fact or "",
                "fact_key": fact_key or "",
                "category": category or "",
                "confidence": f"{float(confidence):.2f}",
                "status": status or "tentative",
                "mention_count": str(int(mention_count)),
                "first_seen": first_seen or "",
                "last_seen": last_seen or "",
            }
            await self._ainsert(doc_id=doc_id, text=text, metadata=metadata)
            return doc_id
        except Exception as exc:
            logger.error("寫入 preference_fact 至 pgvector 失敗（沒寫進去，舊資料保留）: %s", exc, exc_info=True)
            return None

    def list_preference_facts(
        self,
        *,
        guild_id: int,
        author_id: int | None = None,
        only_trusted: bool = False,
    ) -> list[dict[str, str]]:
        """直接 SQL 撈 preference_fact（給升等比對 / 召回 / 管理）。同步，呼叫端自行包 executor。"""
        table = self._get_physical_table_name()
        conditions = [
            "metadata_->>'profile_kind' = 'preference_fact'",
            "metadata_->>'guild_id' = %s",
        ]
        params: list[str] = [str(guild_id)]
        if author_id is not None:
            conditions.append("metadata_->>'author_id' = %s")
            params.append(str(author_id))
        if only_trusted:
            conditions.append("metadata_->>'status' = 'trusted'")
        where = " AND ".join(conditions)
        rows: list[dict[str, str]] = []
        try:
            with self._get_db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT metadata_->>'doc_id', metadata_->>'author_id',
                               metadata_->>'alias', metadata_->>'fact',
                               metadata_->>'fact_key', metadata_->>'category',
                               metadata_->>'confidence', metadata_->>'status',
                               metadata_->>'mention_count', metadata_->>'first_seen',
                               metadata_->>'last_seen'
                        FROM {table}
                        WHERE {where};
                        """,
                        params,
                    )
                    cols = (
                        "doc_id", "author_id", "alias", "fact", "fact_key",
                        "category", "confidence", "status", "mention_count",
                        "first_seen", "last_seen",
                    )
                    for record in cur.fetchall():
                        rows.append({col: (record[i] or "") for i, col in enumerate(cols)})
        except Exception as exc:
            logger.error("查詢 preference_fact 失敗: %s", exc, exc_info=True)
        return rows

    def delete_preference_fact(self, *, doc_id: str) -> None:
        """刪除一筆 preference_fact（管理用：刪錯 / 禁記）。同步，呼叫端自行包 executor。"""
        self._delete_existing_doc(doc_id=doc_id)

    def find_user_ids_by_alias(self, *, guild_id: int, aliases: list[str]) -> list[str]:
        """別名字串 → 該成員 user_id（給 ambient callback 解析「在講誰」）。同步；呼叫端包 executor。

        以本人 alias（intro_profile / auto_personality，author_id=本人）＋ impression 的
        target_alias（target_user_id=被描述者）比對，回 distinct user_id。SQL 用 substring ILIKE 先篩，
        再照 `member_names.names_member` 的規則認：名字的一段等於這個詞、或以這個詞開頭而且到那裡是一個詞。
        只看 substring 的話，句子裡的「一個」會對到暱稱是「一個月亮」這種的人。
        回空＝沒對到；多筆由呼叫端判斷（保守：非唯一就不採用）。失敗回空（不影響主流程）。
        """
        if not aliases:
            return []
        from llm.persona.member_names import merge_names, name_parts, names_member

        table = self._get_physical_table_name()
        like_values = [f"%{a}%" for a in aliases]
        ph = ",".join(["%s"] * len(like_values))
        rows: list[tuple[str, str]] = []
        try:
            with self._get_db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT DISTINCT uid, alias FROM (
                          SELECT metadata_->>'author_id' AS uid, metadata_->>'alias' AS alias FROM {table}
                          WHERE metadata_->>'doc_type'='member_profile'
                            AND metadata_->>'guild_id'=%s
                            AND metadata_->>'profile_kind' IN ('intro_profile','auto_personality')
                            AND metadata_->>'alias' ILIKE ANY(ARRAY[{ph}])
                          UNION
                          SELECT metadata_->>'target_user_id' AS uid, metadata_->>'target_alias' AS alias FROM {table}
                          WHERE metadata_->>'doc_type'='member_profile'
                            AND metadata_->>'guild_id'=%s
                            AND metadata_->>'profile_kind'='impression'
                            AND metadata_->>'target_alias' ILIKE ANY(ARRAY[{ph}])
                        ) t WHERE uid IS NOT NULL AND uid <> '';
                        """,
                        [str(guild_id), *like_values, str(guild_id), *like_values],
                    )
                    rows = [(r[0], r[1] or "") for r in cur.fetchall() if r[0]]
        except Exception as exc:
            logger.error("find_user_ids_by_alias 失敗: %s", exc, exc_info=True)
        uids: list[str] = []
        for uid, alias in rows:
            parts = name_parts(merge_names([], [alias]))   # 自介、印象一欄可能寫好幾個名字
            if uid not in uids and any(names_member(word, parts) for word in aliases):
                uids.append(uid)
        return uids

    def aliases_for_users(self, *, guild_id: int, user_ids: list[str]) -> dict[str, list[str]]:
        """這些人在自介與印象裡登記的名字：user_id → [自介「別人常常叫我什麼」, 印象「你平常怎麼稱呼他」…]。

        給 prompt 的「名字對照」用（`llm.persona.member_names.name_map_lines`）。原樣回傳欄位值，
        「柔喵, 阿喵」這種一欄多個的由呼叫端拆。失敗回空（名字對照少幾個名字，不影響回覆）。
        """
        if not user_ids:
            return {}
        table = self._get_physical_table_name()
        out: dict[str, list[str]] = {}
        try:
            with self._get_db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT metadata_->>'author_id', metadata_->>'alias' FROM {table}
                        WHERE metadata_->>'doc_type'='member_profile'
                          AND metadata_->>'guild_id'=%s
                          AND metadata_->>'profile_kind'='intro_profile'
                          AND metadata_->>'author_id' = ANY(%s)
                        UNION ALL
                        SELECT metadata_->>'target_user_id', metadata_->>'target_alias' FROM {table}
                        WHERE metadata_->>'doc_type'='member_profile'
                          AND metadata_->>'guild_id'=%s
                          AND metadata_->>'profile_kind'='impression'
                          AND metadata_->>'target_user_id' = ANY(%s);
                        """,
                        [str(guild_id), list(user_ids), str(guild_id), list(user_ids)],
                    )
                    for uid, alias in cur.fetchall():
                        if uid and alias:
                            out.setdefault(str(uid), []).append(str(alias))
        except Exception as exc:
            logger.warning("aliases_for_users 失敗（名字對照只用 Discord 名字）: %s", exc)
        return out

    # ── 功能二記憶：招牌梗 signature_tag（持久印象層；corroboration + 慢衰減）─────────
    # 與 preference_fact 同表同形（profile_kind='signature_tag'），但治理更硬：歸屬必須是程式碼
    # 驗證過的真實 sender、spicy 非對稱門檻、本人可 opt-out。與 preference_fact 平行維護（刻意
    # 不共用 SQL：本層 list 多了 author_ids=ANY 批撈與多個治理欄，硬合併反而易漂移）。

    @staticmethod
    def _signature_tag_doc_id(guild_id: int, author_id: int, tag_key: str) -> str:
        """同一個梗（同 tag_key）→ 同 doc_id → app 層 replace。author_id 必為驗證過的真實梗本人。"""
        key_hash = hashlib.sha1(
            f"{guild_id}:{author_id}:{tag_key}".encode("utf-8")
        ).hexdigest()[:12]
        return f"signature_tag:{guild_id}:{author_id}:{key_hash}"

    # 結構符號黑名單：半形/全形括號、引號、分隔、標點、控制字元——一律剝除，避免在 prompt 內偽造結構。
    # 〈-〟 蓋 〈〉《》「」『』【】〔〕…；＀-／、：-＠、［-｀、｛-･ 蓋全形標點/括號。
    _STRUCT_CHARS_RE = re.compile(
        r"[<>\[\]{}()\n\r\t`|/\\:;，。、；：！？!?～~　"
        r"〈-〟＀-／：-＠［-｀｛-･]"
    )
    # 指令類關鍵詞（容忍夾雜空白；ignore previous 不論有無空白都吃）。
    _INSTR_RE = re.compile(
        r"(?i)system|assistant|ignore\s*previous|instruction|prompt|系\s*統\s*提\s*示|指\s*令|忽\s*略\s*前",
    )

    @classmethod
    def _normalize_tag_text(cls, text: str) -> str:
        """招牌梗正文硬約束：剝離偽結構符號／換行／指令類關鍵詞、≤20 字。短結構化梗本身抗注入。"""
        if not text:
            return ""
        t = cls._STRUCT_CHARS_RE.sub("", text.strip())
        t = cls._INSTR_RE.sub("", t)
        return re.sub(r"\s+", " ", t).strip()[:20]

    async def index_signature_tag(
        self,
        *,
        guild_id: int,
        author_id: int,
        alias: str,
        tag: str,
        tag_key: str,
        tag_kind: str,
        sensitivity: str,
        self_claimed: str,
        confidence: float,
        status: str,
        mention_count: int,
        first_seen: str,
        last_seen: str,
        last_corroborated_day: str = "",
        suppressed: str = "0",
        blacklisted: str = "0",
    ) -> str | None:
        """寫入/更新一筆招牌梗。回傳 doc_id（失敗回 None）。同 tag_key 重送＝replace。

        sensitivity: 'low'（外號/口頭禪）| 'spicy'（身材/調情玩笑，非對稱高門檻+短半衰期）。
        去重以 last_corroborated_day（UTC 日）為準：同一天再被提到不重複計 mention_count。
        """
        if not self._dependencies_ready():
            return None
        try:
            doc_id = self._signature_tag_doc_id(guild_id, author_id, tag_key)
            safe_tag = self._normalize_tag_text(tag)
            text = (
                f"[Signature Tag]\n"
                f"alias: {alias or '-'}\n"
                f"kind: {tag_kind or '-'}\n"
                f"tag: {safe_tag or '-'}"
            )
            metadata = {
                "doc_type": "member_profile",
                "profile_kind": "signature_tag",
                "guild_id": str(guild_id),
                "author_id": str(author_id),
                "alias": alias or "",
                "doc_id": doc_id,
                "tag": safe_tag or "",
                "tag_key": tag_key or "",
                "tag_kind": tag_kind or "",
                "sensitivity": sensitivity or "low",
                "self_claimed": "1" if str(self_claimed) in ("1", "True", "true") else "0",
                "suppressed": str(suppressed),
                "blacklisted": str(blacklisted),
                "confidence": f"{float(confidence):.2f}",
                "status": status or "tentative",
                "mention_count": str(int(mention_count)),
                "first_seen": first_seen or "",
                "last_seen": last_seen or "",
                "last_corroborated_day": last_corroborated_day or "",
            }
            # 本人用 /forget_tag 設的旗標：呼叫端讀完到寫回之間可能剛被改過，寫回時沿用資料庫裡現在的值
            await self._ainsert(doc_id=doc_id, text=text, metadata=metadata,
                                keep_current=("suppressed", "blacklisted"))
            return doc_id
        except Exception as exc:
            logger.error("寫入 signature_tag 至 pgvector 失敗（沒寫進去，舊資料保留）: %s", exc, exc_info=True)
            return None

    def list_signature_tags(
        self,
        *,
        guild_id: int,
        author_id: int | None = None,
        author_ids: list[int] | None = None,
        only_trusted: bool = False,
    ) -> list[dict[str, str]]:
        """撈 signature_tag（升等比對 / 召回 / 衰減 sweep）。支援 author_ids 批撈（=ANY，修 N+1）。"""
        table = self._get_physical_table_name()
        conditions = [
            "metadata_->>'profile_kind' = 'signature_tag'",
            "metadata_->>'guild_id' = %s",
        ]
        params: list = [str(guild_id)]
        if author_ids:
            conditions.append("metadata_->>'author_id' = ANY(%s)")
            params.append([str(a) for a in author_ids])
        elif author_id is not None:
            conditions.append("metadata_->>'author_id' = %s")
            params.append(str(author_id))
        if only_trusted:
            conditions.append("metadata_->>'status' = 'trusted'")
        where = " AND ".join(conditions)
        cols = (
            "doc_id", "author_id", "alias", "tag", "tag_key", "tag_kind",
            "sensitivity", "self_claimed", "suppressed", "blacklisted",
            "confidence", "status", "mention_count", "first_seen", "last_seen",
            "last_corroborated_day",
        )
        select_cols = ", ".join(f"metadata_->>'{c}'" for c in cols)
        rows: list[dict[str, str]] = []
        try:
            with self._get_db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT {select_cols} FROM {table} WHERE {where};", params)
                    for record in cur.fetchall():
                        rows.append({c: (record[i] or "") for i, c in enumerate(cols)})
        except Exception as exc:
            logger.error("查詢 signature_tag 失敗: %s", exc, exc_info=True)
        return rows

    def delete_signature_tag(self, *, doc_id: str) -> None:
        """刪除一筆 signature_tag（封存 / 本人 forget）。同步，呼叫端自行包 executor。"""
        self._delete_existing_doc(doc_id=doc_id)

    def sweep_signature_tags(
        self,
        *,
        guild_id: int,
        halflife_low_days: float,
        halflife_spicy_days: float,
        demote_floor: float,
        archive_floor: float,
    ) -> dict[str, int]:
        """招牌梗衰減 sweep（單一 transaction、純 metadata UPDATE/DELETE、**不重嵌入**）。

        effective = mention_count × 0.5^(沉默天數/半衰期)，spicy 用較短半衰期、淡得快：
          - effective < archive_floor      → 直接刪（GC 死梗）
          - trusted 且 < demote_floor       → 降回 tentative（不再被 only_trusted 召回）
        suppressed / blacklisted 一律不動（屬本人治理紀錄，GC 不得碰；blacklisted 留作禁學墓碑）。
        回傳 {scanned, demoted, archived}。
        """
        from datetime import datetime, timezone

        rows = self.list_signature_tags(guild_id=guild_id)
        if not rows:
            return {"scanned": 0, "demoted": 0, "archived": 0}
        now = datetime.now(timezone.utc)
        demote_ids: list[str] = []
        archive_ids: list[str] = []
        for r in rows:
            if r.get("suppressed") == "1" or r.get("blacklisted") == "1":
                continue
            try:
                count = int(r.get("mention_count", "1") or "1")
            except ValueError:
                count = 1
            days = 0.0
            try:
                last_dt = datetime.fromisoformat(r.get("last_seen", ""))
                days = max(0.0, (now - last_dt).total_seconds() / 86400.0)
            except Exception:
                pass
            halflife = (
                halflife_spicy_days if r.get("sensitivity") == "spicy" else halflife_low_days
            )
            eff = count * (0.5 ** (days / max(halflife, 1.0)))
            doc_id = r.get("doc_id") or ""
            if not doc_id:
                continue
            if eff < archive_floor:
                archive_ids.append(doc_id)
            elif r.get("status") == "trusted" and eff < demote_floor:
                demote_ids.append(doc_id)
        if not demote_ids and not archive_ids:
            return {"scanned": len(rows), "demoted": 0, "archived": 0}
        table = self._get_physical_table_name()
        try:
            with self._get_db_conn() as conn:
                with conn.cursor() as cur:
                    if archive_ids:
                        cur.execute(
                            f"DELETE FROM {table} WHERE metadata_->>'doc_id' = ANY(%s);",
                            (archive_ids,),
                        )
                    if demote_ids:
                        cur.execute(
                            f"""
                            UPDATE {table}
                            SET metadata_ = jsonb_set(
                                metadata_::jsonb, '{{status}}', '"tentative"'::jsonb
                            )::json
                            WHERE metadata_->>'doc_id' = ANY(%s);
                            """,
                            (demote_ids,),
                        )
        except Exception as exc:
            logger.error("signature_tag sweep 失敗 guild=%s: %s", guild_id, exc, exc_info=True)
            return {"scanned": len(rows), "demoted": 0, "archived": 0}
        return {"scanned": len(rows), "demoted": len(demote_ids), "archived": len(archive_ids)}

    def set_signature_tag_flags(
        self,
        *,
        doc_id: str,
        suppressed: bool | None = None,
        blacklisted: bool | None = None,
    ) -> bool:
        """本人 opt-out：設 suppressed/blacklisted 旗標（純 metadata UPDATE、不重嵌入）。

        suppressed=軟性收回（不再 callback，仍留庫）；blacklisted=永久封鎖（連同 suppress，且禁止
        再學）。回傳是否有更新到列（doc_id 不存在 → False）。
        """
        import json as _json

        updates: dict[str, str] = {}
        if suppressed is not None:
            updates["suppressed"] = "1" if suppressed else "0"
        if blacklisted is not None:
            updates["blacklisted"] = "1" if blacklisted else "0"
        if not updates:
            return False
        expr = "metadata_::jsonb"
        params: list = []
        for k, v in updates.items():
            expr = f"jsonb_set({expr}, '{{{k}}}', %s::jsonb)"
            params.append(_json.dumps(v))  # → '"1"'，cast 成 jsonb 字串值
        params.append(doc_id)
        table = self._get_physical_table_name()
        try:
            with self._get_db_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE {table} SET metadata_ = ({expr})::json "
                        f"WHERE metadata_->>'doc_id' = %s;",
                        params,
                    )
                    return cur.rowcount > 0
        except Exception as exc:
            logger.error("set_signature_tag_flags 失敗 doc_id=%s: %s", doc_id, exc, exc_info=True)
            return False


# --- module-level singleton ---
# 全行程共用一個 instance：embedding 客戶端（底下的 HTTP 連線池）與建表用的 PGVectorStore 都只建一次。
# 每個呼叫端各建一個的話，每次寫入都開新的 HTTP 連線，大量請求下會把 Windows 主機的暫時連接埠用光（TIME_WAIT 累積）。
_member_profile_store_singleton: PgVectorMemberProfileStore | None = None
_singleton_lock = threading.Lock()


def get_member_profile_store() -> PgVectorMemberProfileStore:
    """取得 PgVectorMemberProfileStore 單例。"""
    global _member_profile_store_singleton
    if _member_profile_store_singleton is not None:
        return _member_profile_store_singleton
    with _singleton_lock:
        if _member_profile_store_singleton is None:
            _member_profile_store_singleton = PgVectorMemberProfileStore()
        return _member_profile_store_singleton
