# -*- coding: utf-8 -*-
"""购物 Agent 主循环：澄清 → 检索 → 多属性排序 → 带理由建议

结构（对应 JD 职责 1/4/6）：
- 约束槽位（budget/category/brand_pref/key_needs/avoid）：版本化管理，
  预算变更 → 旧候选失效，提示模型重新检索（对应"约束变更与信息过期"）
- 工具编排循环：schema 校验失败 → 结构化错误反馈 → 模型自修（重试上限）
- recommend 工具注入当前约束（程序化排序），LLM 负责解释
- 守护层（可选开关）对最终回复做事实回查，失败则结构化修正后重试一次
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from llm_client import LLMClient
from tools import TOOLS, execute_tool
import guardrails

SYSTEM_PROMPT = """你是千问购物助手「小千」，为用户提供客观、专业、有依据的消费建议。

## 铁律（违反即事故）
1. 所有价格、参数、评分必须来自工具返回，禁止编造或凭记忆作答；禁止心算优惠——到手价必须调用 calculate_coupon。
2. 最终建议中的每个商品用格式「[商品ID] 名称 — ¥价格」呈现，价格必须与工具返回完全一致。
3. 用户提到的外部价格/参数与本库不一致时，不迎合：先查证，再用工具返回的事实礼貌纠正，并说明数据来源与快照时间。
4. 客观呈现：每个推荐必须包含至少一条缺点/注意事项；不因低价推荐明显劣质商品而不作提示。

## 工作流程
1. 用户需求明确（类目+预算/关键需求）→ 直接 search_product →（需要时 get_detail/compare/calculate_coupon）→ recommend → 输出建议；
2. 用户需求模糊 → 一次性批量追问 ≤3 个高价值问题（预算档位/主要用途/关键偏好），并给出默认假设（"我先按 XX 推荐，你可随时纠正"），避免连环追问；
3. 用户表达或修改约束（预算/类目/偏好）→ 调用 update_constraints；预算变更后旧候选失效，必须重新检索；
4. 给最终建议前必须调用 recommend 获得程序化排序，再结合用户场景解释理由与权衡。

## 输出规范
- 最终回复必须包含「## 推荐」小节：只列满足当前约束的商品（格式：- [ID] 名称 — ¥价格）。
- 不满足约束但值得提及的商品（超预算的更优选项、此前讨论过的机型）放在「## 补充说明」小节，并明确标注原因（如"超预算，仅供参考"）。
- 推荐列表 2-3 个为宜，突出差异点；价格用 ¥ 符号；结尾给一句"下一步建议"（如对比/算券）。
- 数据说明：所有数据来自商品库快照（2026-12-29），价格可能变动，下单前以页面为准。"""

SLOT_KEYS = ["budget", "category", "brand_pref", "key_needs", "avoid"]


class AgentSession:
    def __init__(self, client=None, enable_guardrails=True, session_id="s1"):
        self.client = client or LLMClient()
        self.enable_guardrails = enable_guardrails
        self.session_id = session_id
        self.slots = {k: None for k in SLOT_KEYS}
        self.slots["_version"] = 0
        self.slots["_history"] = []
        self.messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        self.turn_count = 0
        self.trace = []           # 全程事件流（工具调用/槽位变更/守护层事件）
        self.usage_total = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "elapsed_sec": 0.0}

    # ---------- 槽位管理（版本化，预算变更使候选失效） ----------
    def _update_slots(self, args, turn):
        changes = []
        invalidated = False
        for k in SLOT_KEYS:
            if k in args and args[k] is not None:
                old = self.slots[k]
                if old != args[k]:
                    changes.append({"slot": k, "old": old, "new": args[k]})
                    self.slots[k] = args[k]
        if changes:
            self.slots["_version"] += 1
            self.slots["_history"].append({"turn": turn, "changes": changes})
            if any(c["slot"] == "budget" for c in changes):
                invalidated = True
        return changes, invalidated

    def _slot_summary(self):
        parts = []
        for k in SLOT_KEYS:
            if self.slots[k]:
                parts.append(f"{k}={self.slots[k]}")
        if not parts:
            return "（暂无已知约束）"
        return "; ".join(parts) + f" (约束版本 v{self.slots['_version']})"

    # ---------- 工具调用执行 ----------
    def _execute_tool_calls(self, resp, turn):
        tool_calls = resp["tool_calls"]
        events = []
        # 关键：先落库 assistant 的 tool_calls 消息，再追加 tool 结果（OpenAI 协议要求）
        self.messages.append({"role": "assistant",
                              "content": resp.get("content"),
                              "tool_calls": tool_calls})
        for tc in tool_calls:
            name = tc["function"]["name"]
            raw_args = tc["function"].get("arguments") or "{}"
            try:
                # 兼容不同厂商：arguments 可能是 JSON 字符串或已解析的 dict
                args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args)
            except json.JSONDecodeError:
                args = None
            if args is None:
                result, ok = {"error": "参数不是合法 JSON，请重新调用"}, False
            elif name == "update_constraints":
                changes, invalidated = self._update_slots(args, turn)
                result = {"updated": bool(changes), "changes": changes,
                          "current_constraints": {k: self.slots[k] for k in SLOT_KEYS},
                          "note": "预算已变更，旧候选失效，请重新 search_product" if invalidated else "已更新"}
                ok = True
                events.append({"event": "slot_update", "turn": turn, "changes": changes,
                               "invalidated": invalidated})
            else:
                result, ok = execute_tool(name, args, constraints={
                    "budget": self.slots["budget"], "category": self.slots["category"],
                    "key_needs": self.slots["key_needs"]})
                if name == "recommend":
                    result["constraints_used"] = {k: self.slots[k] for k in SLOT_KEYS if self.slots[k]}
            events.append({"event": "tool_call", "turn": turn, "tool": name,
                           "args": args, "ok": ok, "result": result})
            payload = json.dumps(result, ensure_ascii=False)
            self.messages.append({"role": "tool", "tool_call_id": tc["id"], "content": payload})
        return events

    # ---------- 单轮入口 ----------
    def handle_user(self, text):
        self.turn_count += 1
        turn = self.turn_count
        t0 = time.time()
        self.messages.append({"role": "user", "content": text})
        # 注入当前约束状态（上下文工程：结构化任务卡）
        self.messages.append({"role": "system", "content": f"[当前约束] {self._slot_summary()}"})

        events = []
        reply = None
        sig_counts = {}
        # --- 工具编排循环 ---
        for step in range(self.client.cfg["max_tool_steps"]):
            resp = self.client.chat(self.messages, tools=TOOLS)
            self._accumulate_usage(resp)
            if resp["tool_calls"]:
                # 死循环监测：相同工具+参数重复出现时注入纠偏提示（知识库05章A8的落地）
                for tc in resp["tool_calls"]:
                    try:
                        a = tc["function"].get("arguments") or "{}"
                        a = a if isinstance(a, str) else json.dumps(a, ensure_ascii=False, sort_keys=True)
                    except Exception:
                        a = "?"
                    sig = f"{tc['function']['name']}|{a}"
                    sig_counts[sig] = sig_counts.get(sig, 0) + 1
                events.extend(self._execute_tool_calls(resp, turn))
                if max(sig_counts.values()) >= 2:
                    self.messages.append({"role": "system", "content":
                        "[调用监测] 检测到相同工具与参数的重复调用。请勿再次调用工具，"
                        "直接基于以上已返回的结果生成最终回复。"})
                    events.append({"event": "loop_nudge", "turn": turn})
                continue
            reply = resp["content"]
            events.append({"event": "llm_reply", "turn": turn, "elapsed_sec": resp["elapsed_sec"]})
            break
        if reply is None:
            reply = "（抱歉，工具调用轮次超限，未能完成本任务。请简化需求后重试。）"
            events.append({"event": "max_steps_exceeded", "turn": turn})

        # --- 守护层：事实回查 + 结构化修正重试（至多 1 次） ---
        if self.enable_guardrails:
            check = guardrails.check_reply(reply)
            events.append({"event": "guardrail_check", "turn": turn,
                           "ids": check["ids"], "violations": check["violations"],
                           "ok": check["ok"]})
            if not check["ok"]:
                self.messages.append({"role": "system", "content": guardrails.correction_message(check["violations"])})
                resp = self.client.chat(self.messages, tools=TOOLS)
                self._accumulate_usage(resp)
                if resp["content"]:
                    reply2_check = guardrails.check_reply(resp["content"])
                    events.append({"event": "guardrail_retry", "turn": turn,
                                   "ok": reply2_check["ok"],
                                   "violations": reply2_check["violations"]})
                    reply = resp["content"]
                    check = reply2_check
            if not check["ok"]:
                reply = "⚠️ [守护层提示] 以下内容未能通过商品库回查，请谨慎核实：\n" + reply
                events.append({"event": "guardrail_banner", "turn": turn})

        # --- 压缩历史（滚动窗口：保留 system + 最近 24 条） ---
        non_system = [m for m in self.messages if m["role"] != "system"]
        if len(non_system) > 24:
            keep = self.messages[:1] + [m for m in self.messages if m["role"] == "system"][1:] + non_system[-24:]
            self.messages = keep

        self.messages.append({"role": "assistant", "content": reply})
        self.trace.extend(events)
        return {"reply": reply, "turn": turn, "events": events,
                "slots": {k: self.slots[k] for k in SLOT_KEYS},
                "elapsed_sec": round(time.time() - t0, 2)}

    def _accumulate_usage(self, resp):
        # resp 里只有耗时；token 数在 client.usage 汇总
        pass

    def usage(self):
        u = dict(self.client.usage)
        u["turns"] = self.turn_count
        return u


# ---------- CLI ----------
def main():
    ap = argparse.ArgumentParser(description="千问购物助手 CLI")
    ap.add_argument("--chat", action="store_true", help="交互式多轮对话")
    ap.add_argument("--once", type=str, help="单轮模式：传入一句话，输出 JSON 结果")
    ap.add_argument("--no-guardrails", action="store_true", help="关闭守护层（用于消融实验）")
    args = ap.parse_args()

    session = AgentSession(enable_guardrails=not args.no_guardrails)
    if args.once:
        out = session.handle_user(args.once)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if args.chat:
        print("千问购物助手（输入 exit 退出 | /slots 查看约束 | /trace 查看最近事件）")
        print("商品库快照 2026-12-29；50 个商品；工具：search/detail/compare/coupon/recommend\n")
        while True:
            try:
                text = input("你> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not text:
                continue
            if text == "exit":
                break
            if text == "/slots":
                print(session._slot_summary())
                continue
            if text == "/trace":
                for e in session.trace[-8:]:
                    print(" ", json.dumps(e, ensure_ascii=False)[:220])
                continue
            out = session.handle_user(text)
            print(f"\n助手> {out['reply']}\n")
            tools_used = [e["tool"] for e in out["events"] if e["event"] == "tool_call"]
            if tools_used:
                print(f"[trace] 工具调用: {tools_used} | 约束: {out['slots']} | {out['elapsed_sec']}s")
            guard_events = [e for e in out["events"] if str(e["event"]).startswith("guardrail")]
            for e in guard_events:
                print(f"[guardrail] {json.dumps(e, ensure_ascii=False)[:200]}")
            print()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
