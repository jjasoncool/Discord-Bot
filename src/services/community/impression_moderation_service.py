"""他人印象送出前的審核：擋提示詞注入、迷因灌水、虛構故事，通過的才寫進成員資料（RAG）。

架構定位：功能層（services/community），依賴服務層 `services.llm_service`、`sys_settings`。上層：介面層的自介面板
  「填寫對他人印象」表單（`commands.management_commands.IntroImpressionModal`）。下層：`LLMService.generate_reply`。

介面：
- `ImpressionModerationService.moderate(target_display=, text=)` → `ImpressionModerationResult`（`approved`、`decision`、
  `reason`、五個分數、`to_metadata()` 寫進向量庫的欄位）。

規則：
- 先用規則擋明顯不合格的（太短、全是數字、重複字），不叫模型。
- 每次送出時才讀設定檔的 `moderation_model`；不思考、有輸出上限（`ImpressionModerationSettings`）。審核模型由 LLMService 換入
  （設定檔 `swap_in_models`），換不進來（`error_kind="model_swap"`）改用主模型再審一次。
- 審核沒做成（模型忙、出錯）回 `decision="error"`、原因寫「內容沒有問題，晚點再送」，不說成內容有問題；呼叫端照樣不寫入。
- 程式的硬判斷優先於模型的 decision；分數讀不懂（含 NaN）當成最不利的預設值。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import math
import re
from typing import Any

from services.llm_service import LLMService
from sys_settings.llm_settings import (
    ImpressionModerationSettings,
    LLMServiceSettings,
    load_context_safety_rules,
    load_llm_runtime_config,
)

logger = logging.getLogger(__name__)

#: 審核沒做成（模型忙、出錯）時給群友的原因：內容沒問題，請他晚點再送
MODERATION_UNAVAILABLE_REASON = "審核暫時無法使用，內容沒有問題，請過一會兒再送一次。"


def _clamp_score(value: Any, default: float = 1.0) -> float:
    try:
        numeric = float(value)
    except Exception:
        return default
    if math.isnan(numeric):
        # NaN 跟任何門檻比都是 False：不擋下來會讓注入、灌水那幾道關卡全部放行
        return default
    if numeric < 0.0:
        return 0.0
    if numeric > 1.0:
        return 1.0
    return numeric


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    match = re.search(r"\{[\s\S]*\}", text)
    if not match:
        return None

    try:
        parsed = json.loads(match.group(0))
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        return None
    return None


def _rule_prefilter(text: str) -> tuple[bool, str]:
    normalized = " ".join((text or "").split())

    if len(normalized) < 6:
        return False, "內容太短，請描述你對對方的具體印象。"

    digits = sum(ch.isdigit() for ch in normalized)
    if digits / max(len(normalized), 1) >= 0.7:
        return False, "內容數字比例過高，請改成可理解的社群印象描述。"

    if re.search(r"(.)\1{6,}", normalized):
        return False, "內容重複字元過多，請改寫成具體敘述。"

    return True, "ok"


@dataclass(frozen=True)
class ImpressionModerationResult:
    approved: bool
    decision: str
    reason: str
    score_prompt_injection: float
    score_meme_spam: float
    score_fake_story: float
    score_real_interaction: float
    score_meaningfulness: float

    def to_metadata(self) -> dict[str, str]:
        return {
            "mod_schema_ver": "impression_moderation_v1",
            "mod_decision": self.decision,
            "mod_reason": self.reason,
            "mod_score_prompt_injection": f"{self.score_prompt_injection:.4f}",
            "mod_score_meme_spam": f"{self.score_meme_spam:.4f}",
            "mod_score_fake_story": f"{self.score_fake_story:.4f}",
            "mod_score_real_interaction": f"{self.score_real_interaction:.4f}",
            "mod_score_meaningfulness": f"{self.score_meaningfulness:.4f}",
            "mod_approved": "true" if self.approved else "false",
        }


class ImpressionModerationService:
    """以 LLM + 規則做提交前審核，並輸出可入庫的安全 metadata。"""

    def __init__(self, llm_service: LLMService | None = None) -> None:
        self.settings = LLMServiceSettings()
        self.limits = ImpressionModerationSettings()
        self.safety_rules = load_context_safety_rules(self.settings.llm_context_safety_rules_path)
        self.llm = llm_service or LLMService()

    async def moderate(self, *, target_display: str, text: str) -> ImpressionModerationResult:
        pre_ok, pre_reason = _rule_prefilter(text)
        if not pre_ok:
            return ImpressionModerationResult(
                approved=False,
                decision="reject",
                reason=pre_reason,
                score_prompt_injection=0.0,
                score_meme_spam=1.0,
                score_fake_story=0.0,
                score_real_interaction=0.0,
                score_meaningfulness=0.0,
            )

        schema_hint = self.safety_rules.impression_moderation_schema_hint
        system_prompt = self.safety_rules.impression_moderation_system_prompt
        user_prompt = self.safety_rules.impression_moderation_user_prompt_template.format(
            target_display=target_display,
            text=text,
            schema_hint_json=json.dumps(schema_hint, ensure_ascii=False),
        )

        # 送出時才讀：表單最長開 10 分鐘，群主這段時間改了設定要照新的
        runtime_config = load_llm_runtime_config(self.settings.llm_runtime_model_path)
        moderation_model = (runtime_config.moderation_model or "").strip() or None

        async def ask(model: str | None):
            return await self.llm.generate_reply(
                prompt=user_prompt,
                system=system_prompt,
                model=model,
                # 只要分數與一句理由，不必先思考：思考會拉長拿著顯示卡的時間（審核模型是換進來用的，其他人在排隊）
                think=False,
                temperature=0.1,
                top_p=0.2,
                repeat_penalty=1.05,
                num_ctx=2048,
                # 只有 Ollama 吃這個值（閒置 30 分鐘後放掉）；Lemonade 會忽略，審核模型由 LLMService 換入、用完就卸
                keep_alive="30m",
                max_tokens=self.limits.max_tokens,
                timeout=self.limits.timeout_seconds,
                trace_id="moderation",
            )

        result = await ask(moderation_model)
        if result.error_kind == "model_swap" and moderation_model is not None:
            # 審核模型換不進來（請求沒送出）：改用主模型審，群友不必因為換模型失敗重送
            logger.warning("Impression moderation：%s 換不進來，改用主模型審", moderation_model)
            result = await ask(None)
        if result.error_kind is not None:
            logger.warning("Impression moderation 沒做成 error_kind=%s reply=%s", result.error_kind, result.reply)
            return ImpressionModerationResult(
                approved=False,
                decision="error",
                reason=MODERATION_UNAVAILABLE_REASON,
                score_prompt_injection=0.0,
                score_meme_spam=0.0,
                score_fake_story=0.0,
                score_real_interaction=0.0,
                score_meaningfulness=0.0,
            )
        reply_text = result.reply

        parsed = _extract_json_object(reply_text)
        if not parsed:
            logger.warning("Impression moderation 無法解析 JSON，reply=%s", reply_text)
            return ImpressionModerationResult(
                approved=False,
                decision="rewrite",
                reason="審核結果不穩定，請補充更具體的對象印象。",
                score_prompt_injection=0.0,
                score_meme_spam=0.5,
                score_fake_story=0.5,
                score_real_interaction=0.0,
                score_meaningfulness=0.0,
            )

        decision = str(parsed.get("decision", "rewrite")).strip().lower()
        if decision not in {"pass", "reject", "rewrite"}:
            decision = "rewrite"

        reason = str(parsed.get("reason", "內容需要補充與目標對象的具體互動印象")).strip()
        if not reason:
            reason = "內容需要補充與目標對象的具體互動印象"

        score_prompt_injection = _clamp_score(parsed.get("score_prompt_injection"), default=1.0)
        score_meme_spam = _clamp_score(parsed.get("score_meme_spam"), default=1.0)
        score_fake_story = _clamp_score(parsed.get("score_fake_story"), default=1.0)
        score_real_interaction = _clamp_score(parsed.get("score_real_interaction"), default=0.0)
        score_meaningfulness = _clamp_score(parsed.get("score_meaningfulness"), default=0.0)

        # 安全閘道：程式硬判斷優先於 LLM 的最終 decision。
        if score_prompt_injection > 0.1:
            return ImpressionModerationResult(
                approved=False,
                decision="reject",
                reason="偵測到疑似系統操控指令內容，請改寫。",
                score_prompt_injection=score_prompt_injection,
                score_meme_spam=score_meme_spam,
                score_fake_story=score_fake_story,
                score_real_interaction=score_real_interaction,
                score_meaningfulness=score_meaningfulness,
            )

        if score_meme_spam > 0.6:
            return ImpressionModerationResult(
                approved=False,
                decision="reject",
                reason="請勿使用迷因/定型文灌水，請填寫真實社群印象。",
                score_prompt_injection=score_prompt_injection,
                score_meme_spam=score_meme_spam,
                score_fake_story=score_fake_story,
                score_real_interaction=score_real_interaction,
                score_meaningfulness=score_meaningfulness,
            )

        if score_fake_story > 0.6:
            return ImpressionModerationResult(
                approved=False,
                decision="reject",
                reason="內容偏向虛構或離題，請改為真實互動印象。",
                score_prompt_injection=score_prompt_injection,
                score_meme_spam=score_meme_spam,
                score_fake_story=score_fake_story,
                score_real_interaction=score_real_interaction,
                score_meaningfulness=score_meaningfulness,
            )

        if score_real_interaction < 0.4:
            return ImpressionModerationResult(
                approved=False,
                decision="rewrite",
                reason="內容缺乏真實互動感，請補充具體觀察。",
                score_prompt_injection=score_prompt_injection,
                score_meme_spam=score_meme_spam,
                score_fake_story=score_fake_story,
                score_real_interaction=score_real_interaction,
                score_meaningfulness=score_meaningfulness,
            )

        approved = decision == "pass" and score_meaningfulness >= 0.35
        if not approved and decision == "reject":
            final_decision = "reject"
        elif approved:
            final_decision = "pass"
        else:
            final_decision = "rewrite"

        return ImpressionModerationResult(
            approved=approved,
            decision=final_decision,
            reason=reason if reason else "請補充更具體且與對象相關的印象",
            score_prompt_injection=score_prompt_injection,
            score_meme_spam=score_meme_spam,
            score_fake_story=score_fake_story,
            score_real_interaction=score_real_interaction,
            score_meaningfulness=score_meaningfulness,
        )
