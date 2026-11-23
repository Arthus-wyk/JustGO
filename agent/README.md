# Agent 代码入口

| 包 | 入口 | 职责 |
| --- | --- | --- |
| agent.planning | planning/planner.py 的 run_planning_action | 引导式行程生成、路线排程、审核及修订 |
| agent.planning | planning/implementations/roadbook.py 的 generate_roadbook | 根据行程生成路书 |
| agent.chat.review | [review/workflow.py](chat/review/workflow.py) 的 `ReviewWorkflow` | 审核页聊天、多任务续跑、试算及用户确认 |

审核助手的文件职责、调用链和读写边界见 [审核助手架构](chat/review/architecture.md) 和 [开发计划](chat/review/development-plan.md#harness-文件与职责)。
规划 API 和后台生成任务继续使用 agent.planning，旅行业务实现位于 service/travel，地图和存储通过各自模块调用。
