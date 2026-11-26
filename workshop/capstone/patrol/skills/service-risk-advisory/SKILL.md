---
name: service-risk-advisory
description: 根据已落盘的巡检窗口和同服务变更，形成告警前的只读风险建议。
---

# 巡检风险建议

先加载本 Skill，再调用 `patrol_risk_evidence`。比较较早的健康基线和同环境的当前巡检。以工具返回的请求数、5xx 比率和 P95 为准。窗口重叠时仍可比较趋势，两次读数不构成独立验证。相邻变更可作为待核线索，不能仅凭时间先后确认根因。

- 当前巡检为 `abnormal` 时，风险为 `elevated`。
- 当前巡检仍为 `healthy`，但 5xx 比率比基线升高，或 P95 达到 400 毫秒且比基线升高至少 100 毫秒时，风险为 `watch`。
- 其余情况为 `low`，建议动作是 `observe`。
- 对于 `elevated` 或 `watch`，窗口间最新变更满足以下任一条件时，动作是 `review_rollback`。引用该变更，说明建议人工评估回退，执行回退前须审批。
  - `fault_changed` 的前后值不同，变更后的值不是 `off` 或 `once`。
  - `demo_delay_changed` 的延迟上调（`0 <= before < after`，单位毫秒），且当前 P95 达到 400 毫秒、比基线升高至少 100 毫秒。建议在确认变更影响并获批后恢复到 `before` 的延迟配置，再实测请求的 P95 与 5xx。该变更是待核线索。
- 对于其他 `elevated` 或 `watch` 用 `collect_readonly_evidence`，说明应补查哪项证据。

只输出 JSON。包含 `risk`、中文 `summary`、`evidence_ids` 和 `recommendation`。摘要写出两次可比读数。证据列表使用工具回执的原始 ID，必须引用基线和当前巡检。建议包含 `action` 和中文 `detail`。仅 `review_rollback` 增加 `change_id`，并在证据列表加上该变更 ID。该任务只提供建议，不能创建告警、更改系统或执行恢复。
