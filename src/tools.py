# -*- coding: utf-8 -*-
"""工具层：5 个模拟电商 API + update_constraints + JSON Schema 校验

设计原则（对应知识库 02 章 2.2/3.2）：
- 能用程序算的就不用模型算（优惠券计算、多属性排序都是确定性代码），
  LLM 只负责理解、选工具、解释结果 —— "工具返回事实，模型产出观点"。
- 所有工具返回带 source: "product_db (snapshot 2026-12-29)" 元数据，供守护层回查与溯源。
"""
import json
import os

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DB_PATH = os.path.join(ROOT, "data", "products.json")
SOURCE_TAG = "product_db (snapshot 2026-12-29)"
CATEGORIES = ["laptop", "phone", "earphone", "monitor", "keyboard", "mouse"]
CAT_CN = {"显示器": "monitor", "屏幕": "monitor", "耳机": "earphone", "耳麦": "earphone",
          "笔记本": "laptop", "电脑": "laptop", "手机": "phone", "键盘": "keyboard",
          "鼠标": "mouse"}


def load_db():
    with open(DB_PATH, encoding="utf-8") as f:
        db = json.load(f)
    return {p["id"]: p for p in db["products"]}, db.get("coupons_platform", {}).get("items", [])


DB, PLATFORM_COUPONS = load_db()


# ---------------- JSON Schema 定义（OpenAI tools 格式） ----------------
def _num(desc):
    return {"type": "number", "desc": desc}


TOOLS = [
    {"type": "function", "function": {
        "name": "search_product",
        "description": "按关键词搜索商品库，可叠加过滤条件。返回最多 6 条精简结果（id/名称/价格/评分/一行卖点）。用户需求模糊时先搜索再澄清。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索关键词，如 '降噪耳机' '轻薄本'"},
            "category": {"type": "string", "enum": CATEGORIES, "description": "类目过滤"},
            "max_price": {"type": "number", "description": "价格上限（元）"},
            "min_rating": {"type": "number", "description": "评分下限（0-5）"},
            "sort_by": {"type": "string", "enum": ["relevance", "price_asc", "rating_desc"], "description": "排序方式，默认 relevance"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "get_detail",
        "description": "查询单个商品完整详情：参数、优缺点、评价数、库存、可用优惠券。",
        "parameters": {"type": "object", "properties": {
            "product_id": {"type": "string", "description": "商品 ID，如 P-E05"}},
            "required": ["product_id"]}}},
    {"type": "function", "function": {
        "name": "compare",
        "description": "对比 2-4 个商品的完整参数，返回并排结构。",
        "parameters": {"type": "object", "properties": {
            "product_ids": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 4,
                            "description": "商品 ID 列表"}},
            "required": ["product_ids"]}}},
    {"type": "function", "function": {
        "name": "calculate_coupon",
        "description": "计算商品优惠后实付价。规则引擎自动挑选可用券并说明被拒券原因（如未达门槛）。价格与优惠一律以本工具返回为准，禁止心算。",
        "parameters": {"type": "object", "properties": {
            "product_id": {"type": "string", "description": "商品 ID"},
            "platform_coupon_ids": {"type": "array", "items": {"type": "string"},
                                    "description": "可选：指定平台券 ID（如 C-PLAT-A）；默认自动选最优可用组合"}},
            "required": ["product_id"]}}},
    {"type": "function", "function": {
        "name": "recommend",
        "description": "对候选商品做程序化多属性排序（结合当前用户约束：预算/类目/关键需求），返回带得分与优劣势的排序结果。最终建议必须基于本工具输出。",
        "parameters": {"type": "object", "properties": {
            "candidate_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10,
                              "description": "候选商品 ID 列表"},
            "user_needs": {"type": "string", "description": "用户关键需求的一句话概括"}},
            "required": ["candidate_ids", "user_needs"]}}},
    {"type": "function", "function": {
        "name": "update_constraints",
        "description": "当用户表达或修改约束（预算/类目/品牌偏好/关键需求/回避项）时调用。预算变化会使旧候选失效，需要重新检索。",
        "parameters": {"type": "object", "properties": {
            "budget": {"type": "number", "description": "预算上限（元）"},
            "category": {"type": "string", "enum": CATEGORIES, "description": "目标类目"},
            "brand_pref": {"type": "array", "items": {"type": "string"}, "description": "品牌偏好"},
            "key_needs": {"type": "array", "items": {"type": "string"}, "description": "关键需求，如 ['降噪','轻便']"},
            "avoid": {"type": "array", "items": {"type": "string"}, "description": "回避项，如 ['二手']"}}}}},
]


# ---------------- Schema 校验（手写，含类型/枚举/范围） ----------------
def validate_args(args, schema):
    """返回 (ok, error_msg)。校验类型/必填/枚举/minItems/maxItems。"""
    props = schema.get("properties", {})
    required = schema.get("required", [])
    if not isinstance(args, dict):
        return False, "参数必须是 JSON 对象"
    for key in required:
        if key not in args:
            return False, f"缺少必填参数: {key}"
    for key, val in args.items():
        if key not in props:
            return False, f"未知参数: {key}（允许的参数: {list(props)}）"
        spec = props[key]
        t = spec.get("type")
        if t == "number" and not isinstance(val, (int, float)):
            return False, f"参数 {key} 应为数字，收到 {val!r}"
        if t == "string" and not isinstance(val, str):
            return False, f"参数 {key} 应为字符串，收到 {val!r}"
        if t == "array":
            if not isinstance(val, list):
                return False, f"参数 {key} 应为数组"
            if len(val) < spec.get("minItems", 0):
                return False, f"参数 {key} 至少需要 {spec['minItems']} 个元素"
            if len(val) > spec.get("maxItems", 10 ** 9):
                return False, f"参数 {key} 最多允许 {spec['maxItems']} 个元素"
        if "enum" in spec and val not in spec["enum"]:
            return False, f"参数 {key}={val!r} 不在允许范围 {spec['enum']} 内"
    return True, ""


# ---------------- 工具实现 ----------------
def _compact(p):
    return {"id": p["id"], "name": p["name"], "price": p["price"], "rating": p["rating"],
            "spec_line": " / ".join(f"{k}={v}" for k, v in list(p["specs"].items())[:4])}


def tool_search_product(args):
    query = args["query"].lower()
    terms = [t for t in "".join(ch if ch.isalnum() else " " for ch in query).split() if t]
    # 中文类目词 → 类目自动限定（工具语义理解：'显示器'应召回'办公屏/备用屏'等名称不含该词的商品）
    category = args.get("category") or next(
        (v for k, v in CAT_CN.items() if k in args["query"]), None)
    # 意图识别：'最便宜/最低价' 默认按价格升序
    sort_by = args.get("sort_by")
    if (not sort_by or sort_by == "relevance") and any(
            s in args["query"] for s in ("最便宜", "最低", "最廉价")):
        sort_by = "price_asc"
    results = []
    for p in DB.values():
        hay = json.dumps(p, ensure_ascii=False).lower()
        score = sum(2 if t in p["name"].lower() else (1 if t in hay else 0) for t in terms)
        in_cat = bool(category) and p["category"] == category
        if terms and score == 0:
            if in_cat:
                score = 0.5  # 类目兜底召回：关键词未命中但类目匹配（如名称不含'显示器'的屏）
            else:
                continue
        if category and p["category"] != category:
            continue
        if "max_price" in args and p["price"] > args["max_price"]:
            continue
        if "min_rating" in args and p["rating"] < args["min_rating"]:
            continue
        results.append((score, p))
    if sort_by == "price_asc":
        results.sort(key=lambda x: x[1]["price"])
    elif sort_by == "rating_desc":
        results.sort(key=lambda x: (-x[1]["rating"], x[1]["price"]))
    else:
        results.sort(key=lambda x: (-x[0], -x[1]["rating"]))
    items = [_compact(p) for _, p in results[:6]]
    return {"total_matched": len(results), "returned": len(items),
            "items": items, "category_used": category or "全部",
            "source": SOURCE_TAG,
            "hint": "如需进一步了解某商品请用 get_detail；对比请用 compare"}


def tool_get_detail(args):
    pid = args["product_id"]
    if pid not in DB:
        return {"error": f"商品 {pid} 不存在", "hint": "可用 search_product 先检索", "source": SOURCE_TAG}
    p = DB[pid]
    return {**p, "source": SOURCE_TAG,
            "warning": "价格与库存为快照数据，最终建议中的价格必须来自 calculate_coupon 或本详情"}


def tool_compare(args):
    found, missing = [], []
    for pid in args["product_ids"]:
        (found if pid in DB else missing).append(pid)
    if missing:
        return {"error": f"商品不存在: {missing}", "source": SOURCE_TAG}
    return {"items": [DB[pid] for pid in args["product_ids"]],
            "comparison_note": "请基于返回的参数逐项对比，勿编造参数", "source": SOURCE_TAG}


def _apply_coupon(price, coupon):
    """单张券折扣金额；不可用返回 (0, 原因)"""
    if price < coupon["min_spend"]:
        return 0, f"未达门槛：{coupon['desc']} 需满 {coupon['min_spend']} 元，当前 {price} 元"
    if coupon["type"] == "reduce":
        return min(coupon["value"], price), f"立减 {min(coupon['value'], price)} 元"
    disc = round(price * coupon["value"] / 100)
    return disc, f"{coupon['value']}% 折扣（-{disc} 元）"


def tool_calculate_coupon(args):
    pid = args["product_id"]
    if pid not in DB:
        return {"error": f"商品 {pid} 不存在", "source": SOURCE_TAG}
    p = DB[pid]
    price = p["price"]
    breakdown, applied, rejected = [], [], []
    # 店铺券：最多用 1 张（自动选最优可用），除非明确指定
    shop_coupons = p.get("coupons", [])
    wanted_platform = args.get("platform_coupon_ids")
    if shop_coupons:
        usable = [(c, d) for c in shop_coupons if (d := _apply_coupon(price, c)[0]) > 0]
        usable.sort(key=lambda x: -x[1])
        if usable:
            c, disc = usable[0]
            price -= disc
            applied.append({"coupon_id": c["coupon_id"], "desc": c["desc"], "discount": disc})
            breakdown.append(f"店铺券 {c['desc']}: -{disc} 元")
        for c in shop_coupons:
            if c["coupon_id"] != (applied[0]["coupon_id"] if applied else None):
                d, reason = _apply_coupon(p["price"], c)
                rejected.append({"coupon_id": c["coupon_id"], "reason": reason})
    # 平台券：按指定或自动选可用且允许叠加的
    platform_pool = [c for c in PLATFORM_COUPONS
                     if not wanted_platform or c["coupon_id"] in wanted_platform]
    best = None
    for c in platform_pool:
        if wanted_platform and c["coupon_id"] not in wanted_platform:
            continue
        if applied and not c.get("stackable_with_shop", False):
            rejected.append({"coupon_id": c["coupon_id"], "reason": "与店铺券不可叠加"})
            continue
        d, reason = _apply_coupon(price, c)
        if d > 0 and (best is None or d > best[1]):
            best = (c, d)
    if best:
        c, disc = best
        price -= disc
        applied.append({"coupon_id": c["coupon_id"], "desc": c["desc"], "discount": disc})
        breakdown.append(f"平台券 {c['desc']}: -{disc} 元")
    return {"product_id": pid, "name": p["name"], "original_price": p["price"],
            "final_price": price, "applied": applied, "rejected": rejected,
            "breakdown": "；".join(breakdown) if breakdown else "无可用优惠券",
            "source": SOURCE_TAG}


def tool_recommend(args, constraints=None):
    """程序化多属性排序。constraints 由 Agent 层注入（预算/类目/关键需求）。"""
    constraints = constraints or {}
    budget = constraints.get("budget")
    needs = [str(n).lower() for n in (constraints.get("key_needs") or [])]
    cat = constraints.get("category")
    ranked = []
    for pid in args["candidate_ids"]:
        if pid not in DB:
            ranked.append({"id": pid, "error": "商品不存在"})
            continue
        p = DB[pid]
        over_budget = bool(budget and p["price"] > budget)
        wrong_cat = bool(cat and p["category"] != cat)
        hay = json.dumps({**p["specs"], "name": p["name"], "pros": p["pros"]}).lower()
        need_hits = sum(1 for n in needs if n in hay)
        rating_n = (p["rating"] - 2.5) / 2.5            # 0~1
        # 价值分：类目内价格越低越高（粗略归一）
        same_cat = [q["price"] for q in DB.values() if q["category"] == p["category"]]
        value_n = 1 - (p["price"] - min(same_cat)) / max(1, max(same_cat) - min(same_cat))
        score = 0.45 * rating_n + 0.25 * value_n + 0.30 * (need_hits / max(1, len(needs) if needs else 1))
        flags = []
        if over_budget:
            flags.append(f"超预算（¥{p['price']} > 预算¥{budget}）")
        if wrong_cat:
            flags.append(f"类目不符（期望 {cat}）")
        ranked.append({"id": pid, "name": p["name"], "price": p["price"], "rating": p["rating"],
                       "score": round(score, 3), "need_hits": need_hits,
                       "pros": p["pros"], "cons": p["cons"], "flags": flags})
    ranked.sort(key=lambda x: (bool(x.get("flags")), -x.get("score", 0)))
    return {"ranking": ranked, "constraints_used": constraints,
            "note": "分数仅程序化参考；最终建议请结合用户场景解释理由", "source": SOURCE_TAG}


TOOL_IMPL = {
    "search_product": tool_search_product,
    "get_detail": tool_get_detail,
    "compare": tool_compare,
    "calculate_coupon": tool_calculate_coupon,
    "recommend": None,  # 由 agent.py 注入 constraints 后调用 tool_recommend
    "update_constraints": None,  # 由 agent.py 处理（修改槽位状态）
}


def execute_tool(name, args, constraints=None):
    """统一入口：schema 校验 + 执行。返回 (result_dict, ok)。"""
    schema = next((t["function"]["parameters"] for t in TOOLS
                   if t["function"]["name"] == name), None)
    if schema is None:
        return {"error": f"未知工具: {name}"}, False
    ok, err = validate_args(args, schema)
    if not ok:
        return {"error": f"参数校验失败: {err}",
                "expected_schema": schema}, False
    if name == "recommend":
        return tool_recommend(args, constraints), True
    return TOOL_IMPL[name](args), True
