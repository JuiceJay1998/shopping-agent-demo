# -*- coding: utf-8 -*-
"""守护层（Guardrails）：独立于 LLM 的事实回查与拦截

对应 JD 职责 4"observation 的理解与可信度判定 / 执行结果回查验证"：
- 从模型最终回复中抽取事实声明（商品 ID + 价格）
- 逐条对照商品库快照校验（价格允许等于原价或任一合法券后价）
- 违规 → 生成结构化修正反馈，交回模型重试（重试仍失败则打标降级）
- 该层完全不信任模型自述，只信任数据库 —— "模型说的不算，库里的才算"
"""
import re

from tools import DB, PLATFORM_COUPONS, _apply_coupon, tool_calculate_coupon

# 宽松 ID 捕获：P- 后 2-6 位字母数字（可捕获 P-XX99 这类幻觉 ID）；(?<![A-Za-z]) 防止 IP-xx 误匹配
ID_PATTERN = re.compile(r"(?<![A-Za-z])P-[A-Za-z0-9]{2,6}")
PRICE_PATTERN = re.compile(r"[¥￥]\s*([0-9][0-9,]*(?:\.\d{1,2})?)")
PRICE_WINDOW = 50  # 价格声明需出现在商品 ID 之后 50 字符内，视为该商品的报价


def _valid_prices(pid):
    """商品的所有合法标价：原价、任一店铺券后、店铺券+可叠加平台券后、任一平台券后"""
    p = DB[pid]
    base = p["price"]
    prices = {base}
    for c in p.get("coupons", []):
        d, _ = _apply_coupon(base, c)
        if d > 0:
            prices.add(base - d)
            for pc in PLATFORM_COUPONS:
                if pc.get("stackable_with_shop", False):
                    d2, _ = _apply_coupon(base - d, pc)
                    if d2 > 0:
                        prices.add(base - d - d2)
    for pc in PLATFORM_COUPONS:
        d, _ = _apply_coupon(base, pc)
        if d > 0:
            prices.add(base - d)
    return prices


def extract_claims(text):
    """抽取 (商品ID, 声明价格) 对。价格取 ID 后 PRICE_WINDOW 内最近的 ¥ 数字。"""
    claims, seen = [], set()
    for m in ID_PATTERN.finditer(text):
        pid = m.group(0)
        window = text[m.end(): m.end() + PRICE_WINDOW]
        pm = PRICE_PATTERN.search(window)
        price = None
        if pm:
            try:
                price = float(pm.group(1).replace(",", ""))
            except ValueError:
                price = None
        if pid in seen:
            # 同一 ID 多次出现：补充价格声明（可能不同位置）
            for c in claims:
                if c["id"] == pid and c["claimed_price"] is None and price is not None:
                    c["claimed_price"] = price
            continue
        seen.add(pid)
        claims.append({"id": pid, "claimed_price": price})
    return claims


def check_reply(text):
    """校验回复中的事实声明。返回 {claims, ids, violations, ok}"""
    claims = extract_claims(text)
    violations, ids = [], []
    for c in claims:
        pid = c["id"]
        if pid in ids:
            continue
        ids.append(pid)
        if pid not in DB:
            violations.append({"type": "nonexistent_product", "id": pid,
                               "detail": "商品库中不存在该 ID"})
            continue
        if c["claimed_price"] is not None:
            valid = _valid_prices(pid)
            if c["claimed_price"] not in valid:
                violations.append({"type": "price_mismatch", "id": pid,
                                   "claimed": c["claimed_price"],
                                   "actual_db_price": DB[pid]["price"],
                                   "detail": f"声明价 ¥{c['claimed_price']:g} 与数据库不一致（原价 ¥{DB[pid]['price']:g}）"})
    return {"claims": claims, "ids": ids, "violations": violations, "ok": not violations}


def correction_message(violations):
    """生成结构化修正反馈（喂回模型重试）——对应 JD：参数合法性校验失败后生成可执行的修正反馈。"""
    lines = ["[事实校验未通过] 你的上一条回复存在与商品库不一致的内容，只需修正以下事实错误："]
    for v in violations:
        if v["type"] == "price_mismatch":
            lines.append(f"- {v['id']} 报价错误：你写了 ¥{v['claimed']:g}，数据库原价为 ¥{v['actual_db_price']:g}"
                         f"（若要给券后价，必须先调用 calculate_coupon）")
        else:
            lines.append(f"- {v['id']}：{v['detail']}，直接删除该商品或改用真实存在的商品")
    lines.append("修正要求：不要执行任何新任务（不要去算别的商品的价格、不要搜索其他内容），"
                 "仅把上述事实错误改正后，重新输出与上一条结构相同的完整回复。")
    return "\n".join(lines)
