# 经营督办存量核对指引

本次升级新增派发回执、个人草稿、事项历史三个表，服务启动时自动创建。原始事项和审批记录继续保留。开发环境测试请使用临时数据库，生产数据无需重置。

## 历史事项

下列只读查询用于列出最后一次申请闭环后发生过更正或转交的待审、已销号事项。结果包含正常改期，需要对照每次提交的证明、经办人和办理记录核对。发现项目或经办人变化时，待审单按原流程退回重报，已销号单保留历史记录并交业务负责人确认。

```sql
WITH last_proof AS (
    SELECT task_id, MAX(id) AS event_id
    FROM events WHERE action='submit_close' GROUP BY task_id
)
SELECT t.code, t.stage, p.actor_id AS submitter, t.assignee_id,
       e.created_at, e.action, e.note
FROM tasks t JOIN last_proof l ON l.task_id=t.id
JOIN events p ON p.id=l.event_id
LEFT JOIN events e ON e.task_id=t.id AND e.id>l.event_id
                  AND e.action IN ('amend','transfer')
WHERE t.stage IN ('dept_review','final_review','closed')
  AND (p.actor_id<>t.assignee_id OR e.id IS NOT NULL)
ORDER BY t.id, e.id;
```

## 派发与组织

- 对同一发起人、来源、标题和主办部门相同的存量事项，结合派发时间和原文确认是否重复。合法同名任务应保留。
- 对照纪要的协办原文和实际知会记录核实遗漏。审核中需调整协办时先退回，按原流程重新审核。
- 进入“配置 → 转交清单”，检查缺少经办人的待指派单。补充在职成员或更正主办部门后再指派。
- 进入事项类型配置，核对升级之前改过名的年度任务类型。需要年度催报时，选择每月提醒并勾选年度任务催报。
- 升级前的历史统计以留存报表为核对依据。系统从启用变更记录起保存调整之前的状态，无法重建旧系统未保存的数据。

## 复测

在开发环境运行 `python -m pytest -q tests/test_review_regressions.py` 可回放独立审查中的关键反例。测试环境会使用模拟组织和消息，不会验证真实企业微信的身份、收件人或送达结果。
