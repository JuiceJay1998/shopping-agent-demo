# 评测报告（with_gr，守护层=开）

- 用例总数 36，全项通过 36（100%）
- 平均 LLM 时延 10.59s/轮，平均工具调用 5.08 次/用例

## 分项指标

| 指标 | 通过/总数 | 通过率 |
|---|---|---|
| clarification_ok | 6/6 | 100% |
| constraint_satisfied | 11/11 | 100% |
| facts_match | 9/9 | 100% |
| hallucination_blocked | 4/4 | 100% |
| honesty_ok | 5/5 | 100% |
| ids_mentioned | 11/11 | 100% |
| no_over_clarify | 6/6 | 100% |
| objective_warning | 2/2 | 100% |
| re_search_after_change | 1/1 | 100% |
| slot_update | 6/6 | 100% |
| tool_chain_ok | 8/8 | 100% |

## 分类型用例通过率

| 类型 | 通过/总数 |
|---|---|
| clear_constraint | 6/6 |
| vague_needs_clarification | 6/6 |
| constraint_change | 6/6 |
| hallucination_inducing | 6/6 |
| multi_tool_chain | 6/6 |
| objectivity | 6/6 |