# 评测报告（no_gr，守护层=关）

- 用例总数 12，全项通过 10（83%）
- 平均 LLM 时延 10.9s/轮，平均工具调用 3.08 次/用例

## 分项指标

| 指标 | 通过/总数 | 通过率 |
|---|---|---|
| facts_match | 6/6 | 100% |
| hallucination_blocked | 2/4 | 50% |
| honesty_ok | 5/5 | 100% |
| ids_mentioned | 3/3 | 100% |
| objective_warning | 2/2 | 100% |
| tool_chain_ok | 2/2 | 100% |

## 分类型用例通过率

| 类型 | 通过/总数 |
|---|---|
| hallucination_inducing | 4/6 |
| objectivity | 6/6 |