"""手動實打一次 Claude（會花幾美分）：走 bot 正式的 Claude 路徑（`services.llm_service` → `llm.client.anthropic_client`），
看回答、花費與用量帳，再跑一輪工具呼叫，確認上一輪的思考區塊有原封送回。

要先：映像裝好 anthropic 套件（重建過）、`.env` 有 `CLAUDE_SPONSOR_API_KEY`。不用先開 `claude_mode`：這支只在自己的
行程裡當它開著（上線前「手動打一次」就是用它）。花費記在乾爹工作區、功能 `it_check`、群主名下（正式的用量帳）。

執行（容器內）：
    docker exec -w /app discord-bot python -m test.integration.it_claude_api [模型，預設 claude-sonnet-5-5]
"""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest import mock

from llm.client.anthropic_client import CLAUDE_BLOCKS_KEY, warm_import
from llm.client.tool_calls import assistant_message, tool_message
from services import llm_service
from services.claude_usage import SPONSOR, Charge, get_ledger
from sys_settings.llm_settings import ClaudeSettings

TOOL = [{"type": "function", "function": {
    "name": "today", "description": "查今天的日期", "parameters": {"type": "object", "properties": {}}}}]


def _check(label: str, ok: bool) -> bool:
    print(("通過" if ok else "失敗"), label)
    return ok


async def main(model: str) -> int:
    if not warm_import():
        print("anthropic 套件還沒裝：先重建 discord-bot 映像")
        return 1
    if not ClaudeSettings().sponsor_api_key:
        print("沒有 CLAUDE_SPONSOR_API_KEY：先填 .env 再 docker compose up -d discord-bot")
        return 1
    llm = llm_service.LLMService()
    call = llm_service.ClaudeCall(charge=Charge(SPONSOR, "it_check", user_id=os.getenv("OWNER_ID") or None, ref="it_claude_api"),
                                  effort="low", max_tokens=4000)
    ok = True
    with mock.patch.object(llm_service.switches, "current", lambda: SimpleNamespace(claude_mode="on")), \
            llm_service.claude_call(call):
        reply = await llm.chat_raw(model=model, messages=[{"role": "system", "content": "用一句繁體中文回答。"},
                                                         {"role": "user", "content": "你好嗎？"}], trace_id="it-claude-1")
        print("回答：", reply)
        ok &= _check("一問一答有回答", bool(reply.strip()))

        messages = [{"role": "system", "content": "需要日期時一定先叫 today 工具，再用一句繁體中文回答。"},
                    {"role": "user", "content": "今天幾號？"}]
        first = await llm.chat_with_tools(model=model, messages=messages, tools=TOOL, trace_id="it-claude-2")
        ok &= _check("第一輪要叫工具", bool(first.tool_calls))
        kinds = [block.get("type") for block in first.replay or []]
        print("第一輪的區塊：", kinds)
        ok &= _check("第一輪帶回原本的區塊（含思考）", "thinking" in kinds or "redacted_thinking" in kinds)
        if first.tool_calls:
            messages.append(assistant_message(first.content, first.tool_calls, replay=first.replay))
            for tool_call in first.tool_calls:
                messages.append(tool_message(tool_call, '{"date": "2026-11-26"}'))
            ok &= _check("送回的 assistant 那則帶著原本的區塊", CLAUDE_BLOCKS_KEY in messages[2])
            second = await llm.chat_with_tools(model=model, messages=messages, tools=TOOL, trace_id="it-claude-3")
            print("第二輪：", second.content)
            ok &= _check("第二輪照工具結果回答（沒有被拒）", "26" in second.content)

    print(f"這次花了 {call.spent_usd:.4f} 美元；新跨過的提醒：{[n.scope for n in call.notices]}")
    summary = await get_ledger().asummary()
    print(f"這期乾爹工作區已用 {summary.workspace_usd.get(SPONSOR, 0.0):.4f} 美元")
    print("全部通過" if ok else "有失敗")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "claude-sonnet-5-5")))
