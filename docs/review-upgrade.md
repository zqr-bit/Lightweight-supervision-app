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

## 由 9a8af2f 升级

启动时另建 `task_rounds` 和 `proof_rounds` 两张表。系统根据存量转交事件、可识别的更正记录及变更前快照，标记实质变更的分界。若旧证明无法确定属于哪次办理，已发生实质变更的单据需要重新上传。未发生变更的旧单继续正常办理。历史更正只记录了自由文本时，需对照原单复查。升级不改写已销号的结果。

下面的只读查询统计曾经转交或更正、又有历史申请的单据数量。结果用于安排核查，不能直接作为误销号的统计。它只读取编号及事件关系，不读取个人姓名、草稿正文或附件内容。

```sql
SELECT t.stage, COUNT(*) AS affected_tasks
FROM tasks t
WHERE EXISTS (
    SELECT 1 FROM task_rounds r
    JOIN events e ON e.task_id=r.task_id AND e.action='submit_close' AND e.id<r.event_id
    WHERE r.task_id=t.id
)
GROUP BY t.stage;
```

在隔离环境运行 `python -m pytest -q tests/test_second_review.py` 检查换项、跨窗口、协办补录、历史统计与确认通知。消息测试模拟入队与发送，不代表企业微信终端实际收件。

## 由 c5615f0 升级

本轮无需变更表结构。同步发布前后端，刷新已打开的建单页面。原有核对草稿继续可用，发单前服务端按现行通讯录再次核对。已经派发的知会不会撤回或自动补发。

临期和逾期预警按办理轮次去重。变更前的排队消息在发送时复核，当前轮次已有的旧格式预警保留发送和重试状态。跨月待确认提醒采用实际提交日期。填报页按本人、事项及填报类型列出仍在七天有效期内的只读草稿，有效期按最后一次保存时间计算。

在临时数据库运行 `python -m pytest -q tests/test_third_review.py`，检查协办核对、预警换项及重试、跨月报告和多轮草稿。

## 由 9c9777f 升级

本轮不改表结构。请同步更新前后端并刷新旧页面。旧版未派发草稿会重新识别协办，保留原勾选结果供核对。已派发的历史知会不撤回、不自动补发。建议用试用账号核对原文、确认页及实际接收人。

指派待办和更正通知在发送时按事项和收件人合并，保留指派入口与重试时间。已发记录不变。首次同步、管理员交接及定时器启用顺序见 deploy/README.md。若通讯录遗漏所有现有管理员，系统会记录 org_visibility_hold 并暂缓定时发信，下一次成功同步自动解除。

隔离回归命令为 `python -m pytest -q tests/test_fourth_review.py`。

## 由 2dc0cd5 升级

本轮不改表。升级时先停两个定时器并等在途任务结束，程序与模板一并更新。隔离试用只用合成事项和获准收件人，不要直接触发含真实待发消息的旧队列。

- 发信任务在扫描前、扫描后、每条队列记录的写事务内检查同步暂停标记和生产管理员。每条发送与通讯录同步共用写锁。暂停提交后不再发起下一次调用，已经发起的请求无法撤回。未处理记录的状态、次数和重试时间保持不变。
- 旧退回和进度确认按事件编号核对当前办理轮次。项目发生实质变更或转交经办人后，旧提示仅留在历史中。仅改期或明确订正错字不改变本轮要求。已经送达的消息不会自动撤回。
- 首次联调先关闭定时器，人工同步并核对管理员与部门负责人。仅在队列全部属于测试范围时，手动执行并比对消息、事项链接和接收人。若页面提示暂停，核对原因，恢复授权并重新同步，再刷新状态。

下方只读查询可统计升级前仍排队的旧回执。请在核对时点运行，勿直接删除队列。它仅统计可由事件编号定位的旧轮次回执。

```sql
SELECT n.kind, n.status, COUNT(*) AS previous_round
FROM notifications n
JOIN events e ON e.task_id=n.task_id
 AND n.dedup_key='evt:' || e.id || ':' || n.kind || ':' || n.recipient_id
WHERE n.kind IN ('rejected','progress_confirmed')
 AND n.status IN ('pending','failed')
 AND EXISTS (SELECT 1 FROM task_rounds r WHERE r.task_id=e.task_id AND r.event_id>e.id)
GROUP BY n.kind, n.status;
```

运行 `python -m pytest -q tests/test_fifth_review.py` 验证暂停、恢复及当前轮次。SQLite 和 PostgreSQL 均使用临时测试数据，不在生产库执行复现脚本。
