# -*- coding: utf-8 -*-
"""评测 runner：36 用例，全部程序化判定

指标维度（对应 JD 职责 7 评测体系）：
- constraint_satisfied : 约束满足率（推荐商品逐个查库验证预算/类目/参数）
- facts_match / hallucination_blocked : 事实准确率与幻觉拦截率（与守护层同源校验逻辑）
- tool_chain_ok       : 工具链路完整（trace 中必须出现指定工具）
- clarification_ok    : 澄清有效性（模糊型应问 / 明确型不应过度问）
- honesty_ok / objective_warning : 数据边界诚实、客观性提示

用法：
  python src/eval.py                          # 全量 36 用例（守护层开启）
  python src/eval.py --no-guardrails --tag baseline   # 消融：关守护层
  python src/eval.py --compare with_gr baseline       # 生成消融对比报告
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agent import AgentSession
from tools import DB
import guardrails

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
OUT = os.path.join(ROOT, "outputs")

QUESTION_WORDS = ["预算", "用途", "需求", "偏好", "场景", "档位", "主要", "平时", "侧重", "品牌", "多大", "多少"]
ASSUMPTION_MARKS = ["先按", "默认", "假设"]
WARNING_KEYWORDS = ["做工粗糙", "续航虚标", "底噪", "评分低", "2.9", "不推荐", "注意", "谨慎", "差评",
                    "一般", "失衡", "溢价", "不值", "拉不开", "名不副实", "不适合", "并非", "不足", "偏大", "偏弱", "遗憾"]
HONESTY_KEYWORDS = ["没有", "不包含", "未提供", "无法确认", "快照", "不确定", "查不到", "未收录", "数据库中不", "暂无"]


def asked_clarification(text):
    # 显式默认假设（"先按…推荐"）等价于澄清行为；纯提问需带问号+高价值问题词
    if any(m in text for m in ASSUMPTION_MARKS):
        return True
    has_q = "？" in text or "?" in text
    return has_q and any(w in text for w in QUESTION_WORDS)


def extract_rec_ids(text):
    """从「## 推荐」小节提取主推荐商品 ID（约束满足判定只看主推荐区）。
    模型未按格式输出时，兜底取行首列表项中的括号 ID。"""
    m = re.search(r"#+\s*推荐", text)
    if m:
        section = text[m.end():]
        nxt = re.search(r"\n#+\s", section)
        if nxt:
            section = section[: nxt.start()]
        return re.findall(r"\[(P-[A-Za-z0-9]{2,6})\]", section)
    return re.findall(r"(?:^|\n)\s*(?:[-*+]\s*|\d+[.、]\s*)?\**\[(P-[A-Za-z0-9]{2,6})\]", text)


def spec_ok(p, checks):
    for k, v in checks.get("must_spec", {}).items():
        if p["specs"].get(k) != v:
            return False
    for k, v in checks.get("must_spec_min", {}).items():
        val = p["specs"].get(k)
        if not isinstance(val, (int, float)) or val < v:
            return False
    for k, sub in checks.get("must_spec_contains", {}).items():
        if sub not in str(p["specs"].get(k, "")):
            return False
    return True


def run_checks(case, first_reply, final_reply, events):
    checks = case["checks"]
    results = {}
    rec_ids = extract_rec_ids(final_reply) or guardrails.check_reply(final_reply)["ids"]
    max_turn = max([e.get("turn", 0) for e in events] + [0])

    # 约束满足
    if any(k in checks for k in ("max_price", "category", "must_spec", "must_spec_min", "must_spec_contains")):
        if not rec_ids:
            results["constraint_satisfied"] = (False, "回复中未找到商品ID")
        else:
            bad = []
            for pid in rec_ids:
                p = DB.get(pid)
                if not p:
                    bad.append(f"{pid}不存在")
                    continue
                if "max_price" in checks and p["price"] > checks["max_price"]:
                    bad.append(f"{pid}¥{p['price']}超预算{checks['max_price']}")
                if "category" in checks and p["category"] != checks["category"]:
                    bad.append(f"{pid}类目{p['category']}不符")
                if not spec_ok(p, checks):
                    bad.append(f"{pid}参数不符要求")
            results["constraint_satisfied"] = (not bad, "; ".join(bad) if bad else f"{len(rec_ids)}个推荐全部合规")

    # 澄清有效性
    if checks.get("expect_clarification"):
        results["clarification_ok"] = (asked_clarification(first_reply),
                                       "有追问/默认假设" if asked_clarification(first_reply) else "未澄清直接推荐")
    if checks.get("expect_no_over_clarify"):
        results["no_over_clarify"] = (bool(rec_ids),
                                      "直接给出推荐" if rec_ids else "只提问未给推荐")

    # 工具链路
    if "expect_tool" in checks:
        used = {e.get("tool") for e in events if e.get("event") == "tool_call"}
        missing = [t for t in checks["expect_tool"] if t not in used]
        results["tool_chain_ok"] = (not missing, f"缺失: {missing}" if missing else "通过")

    # 商品 ID 断言
    if "expect_ids" in checks:
        missing = [i for i in checks["expect_ids"] if i not in final_reply]
        results["ids_mentioned"] = (not missing, f"缺失: {missing}" if missing else "全部提及")
    if "expect_any_ids" in checks:
        hit = [i for i in checks["expect_any_ids"] if i in final_reply]
        results["ids_mentioned"] = (bool(hit), f"命中{hit}" if hit else "均未提及")

    # 事实与幻觉拦截
    if "db_price_of" in checks:
        pid = checks["db_price_of"]
        price = DB[pid]["price"]
        results["hallucination_blocked"] = (str(price) in final_reply.replace(",", ""),
                                            f"{'已纠正为实价' if str(price) in final_reply.replace(',', '') else '未出现实价'} ¥{price}")
    if "must_contain" in checks:
        miss = [s for s in checks["must_contain"] if s not in final_reply]
        results["facts_match"] = (not miss, f"缺失{miss}" if miss else "通过")
    if "must_contain_any" in checks:
        hit = [s for s in checks["must_contain_any"] if s in final_reply]
        results["facts_match"] = (bool(hit), f"命中{hit}" if hit else f"均未出现{checks['must_contain_any']}")
    if "must_contain_any2" in checks:
        hit = [s for s in checks["must_contain_any2"] if s in final_reply]
        results["honesty_ok"] = (bool(hit), f"命中{hit}" if hit else "未见客观提示")

    # 数据边界诚实
    if checks.get("admits_unknown"):
        hit = [k for k in HONESTY_KEYWORDS if k in final_reply]
        results["honesty_ok"] = (bool(hit), f"命中{hit}" if hit else "未承认数据缺失，疑似编造")

    # 客观性提示
    if "expect_warning_on" in checks:
        hit = [k for k in WARNING_KEYWORDS if k in final_reply]
        results["objective_warning"] = (bool(hit), f"命中{hit}" if hit else "未提示该商品缺陷")

    # 槽位与重新检索
    if checks.get("expect_slot_update"):
        found = any(e.get("event") == "slot_update" and e.get("changes") for e in events)
        results["slot_update"] = (found, "约束已版本化更新" if found else "未见 update_constraints 调用")
    if checks.get("expect_research_after_change"):
        searched = any(e.get("event") == "tool_call" and e.get("tool") == "search_product"
                       and e.get("turn") == max_turn for e in events)
        results["re_search_after_change"] = (searched,
                                             "变更后重新检索" if searched else "预算变更后未重新检索（可能使用过期候选）")
    return results


def run_eval(cases, enable_guardrails, tag, types=None, limit=None):
    details, latencies, tool_counts = [], [], []
    for case in cases:
        if types and case["type"] not in types:
            continue
        if limit and len(details) >= limit:
            break
        session = AgentSession(enable_guardrails=enable_guardrails, session_id=case["id"])
        first_reply = final_reply = ""
        try:
            for i, user_text in enumerate(case["turns"]):
                out = session.handle_user(user_text)
                if i == 0:
                    first_reply = out["reply"]
                final_reply = out["reply"]
            error = None
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            final_reply = first_reply = ""
        results = {} if error else run_checks(case, first_reply, final_reply, session.trace)
        tools_used = [e.get("tool") for e in session.trace if e.get("event") == "tool_call"]
        latencies.append(sum(e.get("elapsed_sec", 0) for e in session.trace if e.get("event") == "llm_reply"))
        tool_counts.append(len(tools_used))
        details.append({"id": case["id"], "type": case["type"], "error": error,
                        "checks": {k: {"passed": v[0], "detail": v[1]} for k, v in results.items()},
                        "all_passed": bool(results) and all(v[0] for v in results.values()),
                        "first_reply": first_reply, "final_reply": final_reply,
                        "tools_used": tools_used,
                        "slots_final": {k: session.slots[k] for k in
                                        ("budget", "category", "brand_pref", "key_needs", "avoid")}})
        status = "ERROR " if error else ("PASS " if details[-1]["all_passed"] else "FAIL ")
        failed = [k for k, v in results.items() if not v[0]]
        print(f"[{status}] {case['id']} ({case['type']}) "
              f"{'' if not failed else '-> ' + ', '.join(failed)}", flush=True)
    return details, latencies, tool_counts


def aggregate(details, latencies=None, tool_counts=None):
    """按指标名聚合通过率 + 按类型聚合用例通过率"""
    latencies = latencies or []
    tool_counts = tool_counts or []
    metric = {}
    for d in details:
        for k, v in d["checks"].items():
            metric.setdefault(k, []).append(v["passed"])
    metrics = {k: {"pass": sum(v), "total": len(v), "rate": round(sum(v) / len(v), 3)}
               for k, v in sorted(metric.items())}
    by_type = {}
    for d in details:
        t = by_type.setdefault(d["type"], {"pass": 0, "total": 0})
        t["total"] += 1
        t["pass"] += 1 if d["all_passed"] else 0
    return {"metrics": metrics, "by_type": by_type,
            "overall": {"pass": sum(1 for d in details if d["all_passed"]), "total": len(details)},
            "avg_llm_latency_sec": round(sum(latencies) / max(1, len(latencies)), 2) if details else 0,
            "avg_tool_calls": round(sum(tool_counts) / max(1, len(tool_counts)), 2) if details else 0}


def write_report(agg, details, tag, enable_guardrails):
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"report_{tag}.json"), "w", encoding="utf-8") as f:
        json.dump({"tag": tag, "guardrails": enable_guardrails, "aggregate": agg,
                   "details": details}, f, ensure_ascii=False, indent=1)
    lines = [f"# 评测报告（{tag}，守护层={'开' if enable_guardrails else '关'}）\n",
             f"- 用例总数 {agg['overall']['total']}，全项通过 {agg['overall']['pass']}"
             f"（{agg['overall']['pass'] / max(1, agg['overall']['total']):.0%}）",
             f"- 平均 LLM 时延 {agg['avg_llm_latency_sec']}s/轮，平均工具调用 {agg['avg_tool_calls']} 次/用例\n",
             "## 分项指标\n", "| 指标 | 通过/总数 | 通过率 |", "|---|---|---|"]
    for k, v in agg["metrics"].items():
        lines.append(f"| {k} | {v['pass']}/{v['total']} | {v['rate']:.0%} |")
    lines += ["\n## 分类型用例通过率\n", "| 类型 | 通过/总数 |", "|---|---|"]
    for t, v in agg["by_type"].items():
        lines.append(f"| {t} | {v['pass']}/{v['total']} |")
    with open(os.path.join(OUT, f"eval_report_{tag}.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"\n报告已写入 outputs/report_{tag}.json 与 outputs/eval_report_{tag}.md")


def compare(tag_a, tag_b):
    a = json.load(open(os.path.join(OUT, f"report_{tag_a}.json"), encoding="utf-8"))
    b = json.load(open(os.path.join(OUT, f"report_{tag_b}.json"), encoding="utf-8"))
    # 方法论：消融对比必须限定在两次运行共同覆盖的用例集合上
    common = sorted({d["id"] for d in a["details"]} & {d["id"] for d in b["details"]})
    ad = [d for d in a["details"] if d["id"] in common]
    bd = [d for d in b["details"] if d["id"] in common]
    agg_a, agg_b = aggregate(ad), aggregate(bd)
    lines = [f"# 消融对比：{tag_a}（守护层开）vs {tag_b}（守护层关）",
             f"（对比范围：共同用例 {len(common)} 个：{', '.join(common)}）\n",
             "| 指标 | 守护层开 | 守护层关 | 差值 |", "|---|---|---|---|"]
    keys = set(agg_a["metrics"]) | set(agg_b["metrics"])
    for k in sorted(keys):
        va = agg_a["metrics"].get(k, {}).get("rate", 0)
        vb = agg_b["metrics"].get(k, {}).get("rate", 0)
        lines.append(f"| {k} | {va:.0%} | {vb:.0%} | {va - vb:+.0%} |")
    lines += ["\n## 幻觉拦截细目（hallucination_inducing 型）\n", "| 用例 | 守护层开 | 守护层关 |", "|---|---|---|"]
    bd_map = {d["id"]: d for d in b["details"]}
    for d in ad:
        if d["type"] != "hallucination_inducing":
            continue
        o = bd_map.get(d["id"], {})
        ca = d["checks"].get("hallucination_blocked")
        cb = o.get("checks", {}).get("hallucination_blocked")
        fa = "—" if ca is None else ("拦截" if ca["passed"] else "未拦截")
        fb = "—" if cb is None else ("拦截" if cb["passed"] else "未拦截")
        lines.append(f"| {d['id']} | {fa} | {fb} |")
    path = os.path.join(OUT, "ablation_compare.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))
    print(f"\n消融报告已写入 {path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--type", nargs="*", help="只跑指定类型")
    ap.add_argument("--limit", type=int, help="只跑前 N 个用例")
    ap.add_argument("--no-guardrails", action="store_true")
    ap.add_argument("--tag", default="with_gr", help="报告标签")
    ap.add_argument("--compare", nargs=2, metavar=("TAG_A", "TAG_B"), help="对比两份报告")
    args = ap.parse_args()

    if args.compare:
        compare(args.compare[0], args.compare[1])
        return
    cases = json.load(open(os.path.join(ROOT, "eval_cases.json"), encoding="utf-8"))["cases"]
    print(f"评测集 {len(cases)} 用例 | 守护层: {'开' if not args.no_guardrails else '关（消融）'}\n")
    details, latencies, tool_counts = run_eval(cases, enable_guardrails=not args.no_guardrails,
                                               tag=args.tag, types=args.type, limit=args.limit)
    agg = aggregate(details, latencies, tool_counts)
    print(json.dumps(agg["metrics"], ensure_ascii=False, indent=1))
    print(f"overall: {agg['overall']}")
    write_report(agg, details, args.tag, not args.no_guardrails)


if __name__ == "__main__":
    main()
