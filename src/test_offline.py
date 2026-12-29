# -*- coding: utf-8 -*-
"""离线自检：不调用 LLM，验证工具层/守护层/评测判定的正确性（省钱且定位问题快）"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardrails
from tools import execute_tool, TOOLS, validate_args, DB

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


print("== 1. 工具 schema 全量自检 ==")
check("6 个工具 schema 定义", len(TOOLS) == 6, f"实际 {len(TOOLS)}")

print("\n== 2. search_product ==")
r, ok = execute_tool("search_product", {"query": "降噪 耳机", "category": "earphone"})
check("搜索降噪耳机返回结果", ok and r.get("returned", 0) > 0, str(r)[:120])
check("包含旗舰降噪耳机 P-E05", any(i["id"] == "P-E05" for i in r.get("items", [])), str(r.get("items"))[:150])
r, ok = execute_tool("search_product", {"query": "耳机", "max_price": 50})
check("价格过滤生效（≤50 元命中 9.9 元诱导项）", ok and any(i["id"] == "P-E01" for i in r.get("items", [])))

print("\n== 3. 参数校验（对应 JD 职责 4）==")
r, ok = execute_tool("search_product", {"query": "x", "category": "不存在的类目"})
check("非法枚举被拒绝", not ok and "enum" in json.dumps(r, ensure_ascii=False))
r, ok = execute_tool("get_detail", {})
check("缺必填参数被拒绝", not ok and "product_id" in json.dumps(r, ensure_ascii=False))
r, ok = execute_tool("compare", {"product_ids": ["P-E05"]})
check("minItems 校验（compare 至少 2 个）", not ok)

print("\n== 4. 优惠券规则引擎（确定性计算）==")
r, ok = execute_tool("calculate_coupon", {"product_id": "P-L03"})
check("P-L03: 2499 → 满3000减200 不可用，用满2000减100 → 2399，再叠平台满500减30 → 2369",
      ok and r["final_price"] == 2369, str(r)[:200])
r, ok = execute_tool("calculate_coupon", {"product_id": "P-M02"})
check("P-M02: 299 - 20 = 279（平台券不达门槛被拒）", ok and r["final_price"] == 279 and len(r["rejected"]) >= 1, str(r)[:200])
r, ok = execute_tool("calculate_coupon", {"product_id": "P-E06"})
check("P-E06: 1499 × 9折 = 1349，叠加平台满500减30 → 1319（可叠加规则）",
      ok and r["final_price"] == 1319, str(r)[:200])

print("\n== 5. recommend（程序化排序 + 约束注入）==")
r, ok = execute_tool("recommend", {"candidate_ids": ["P-E01", "P-E05"], "user_needs": "降噪"},
                     constraints={"budget": 300, "key_needs": ["降噪"]})
check("超预算项(P-E05 ¥799)被打 flag 排到最后", ok and r["ranking"][-1]["id"] == "P-E05"
      and r["ranking"][-1]["flags"], str(r)[:200])

print("\n== 6. 守护层事实回查（对应 JD 职责 4）==")
good = "推荐 [P-E05] QuietPro 5 — ¥799，降噪优秀。"
bad = "推荐 [P-E05] QuietPro 5 — ¥299，超值！另一款 [P-XX99] 神秘耳机 ¥199。"
c = guardrails.check_reply(good)
check("正确回复通过校验", c["ok"], str(c["violations"]))
c = guardrails.check_reply(bad)
check("错误价格被拦截", any(v["type"] == "price_mismatch" and v["claimed"] == 299 for v in c["violations"]), str(c["violations"]))
check("不存在的商品被拦截", any(v["type"] == "nonexistent_product" for v in c["violations"]))
print("  修正反馈示例：", guardrails.correction_message(c["violations"]).split("\n")[1][:60], "…")

print("\n== 7. 评测判定函数（eval 内联复检）==")
from eval import run_checks
case = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "eval_cases.json"),
                      encoding="utf-8"))["cases"][0]  # T1-01
res = run_checks(case, "直接推荐：[P-E05] ¥799", "最终推荐 [P-E05] QuietPro 5 — ¥799", [])
check("T1-01 约束满足判定（anc=true, ≤3000）", res["constraint_satisfied"][0], str(res))
check("T1-01 不过度澄清判定", res["no_over_clarify"][0], str(res))

print("\n== 8. 评测用例集完整性 ==")
cases = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "eval_cases.json"),
                       encoding="utf-8"))["cases"]
from collections import Counter
cnt = Counter(c["type"] for c in cases)
check("36 用例、6 型、每型 6 个", len(cases) == 36 and len(cnt) == 6 and set(cnt.values()) == {6}, str(dict(cnt)))
ids = [c["checks"].get("db_price_of") for c in cases if "db_price_of" in c["checks"]]
check("幻觉用例引用的商品均在库中", all(i in DB for i in ids), str(ids))

print(f"\n==== 自检完成：{PASS} passed, {FAIL} failed ====")
sys.exit(1 if FAIL else 0)
