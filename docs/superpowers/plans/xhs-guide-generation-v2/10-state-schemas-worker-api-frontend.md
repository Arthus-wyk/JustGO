# 10 · 任务、城际交通、保存、前端与上线验证

## 城际往返交通与生成参数契约

- **取消自驾与大巴**：从后端 `service/travel/planning.py`（`TRANSPORT_LABELS`、`build_candidates`、`select_candidates`）与前端 `GuidedPlanner.jsx` 中移除 `drive`（自驾）和 `bus`（大巴），城际往返仅保留 **`train`（火车）** 与 **`flight`（飞机）**。
- **支持自定义到达/出发时间**：在选交通步骤允许用户自定义去程**到达时间（`arrive_time`）**与返程**出发时间（`depart_time`）**（校验合法 `HH:MM`）。枢纽站及出入站缓冲统一按 [07](07-node-select-hotels-and-depot.md) 与 [09](09-nodes-route-schedule-audit.md) 执行（去程出站：火车 `+15min`、飞机 `+30min`；返程进站：火车提前 `60min`、飞机提前 `120min`）。
- **`payload` 提交与 `plan` 原子写回**：自动生成 `POST /api/plans/{plan_id}/generation` 请求体携带 `mode="xhs_auto"`、`model`、`pace`（`relaxed | moderate | active`）及 `hotel_strategy`（`"single" | "multi"`），无需传文字或图片。上述偏好先存入任务记录；若任务失败或中断，数据库原 `travel_plans` 不变；若任务成功，在 `commit_result` 同一事务中将 `pace` 写回 `travel_plans.pace` 列，将 `hotel_strategy` 及 `selected_hotel: list[str]` 写回 `planning` JSON。
- **放宽停留时长校验**：移除后端 `planning.py`（`select_activities`、`edit_review_place`、`_edit_activity_fields`）及前端 `GuidedPlanner.jsx`（`ActivityDetailsEditor`）中 `30 <= duration_minutes <= 600` 的限制，统一改为 `1 <= duration_minutes <= 1440` 的基础正整数校验。

## 任务表、分级风控汇报与录制回放基建

- **任务表扩展**：在 `planning_jobs` 表增量补充 `mode`（区分 `"xhs_auto"` 与 `"manual"`）及 `warning`（或元数据 JSON）字段，`read_job` 与生成 WebSocket 同步返回。前端刷新页面或重连后据此渲染对应模式的进度步骤条，失败重试时沿用原模式与已保存的任务 `payload`。
- **分级风控状态语义**：
  1. 首轮景点采集遇 `XHSCookieExpiredError`（且无可用景点缓存）：任务置为 `failed`，`error` 明确返回「小红书 Cookie 未配置、已过期或触发风控，请更换后重试」，前端醒目报错，原计划保留；
  2. 住宿或餐饮阶段遇风控：任务自动切高德兜底继续跑完，最终状态为 `completed`，同时通过任务 `warning`（及 `planning.generation_warnings`）提示前端展示非阻断横幅：「部分酒店/餐厅因小红书风控已自动使用高德数据兜底，建议检查并更新小红书 Cookie」。
- **补齐 `xhs` 录制回放钩子**：在 `service/utils/replay_hooks.py` 与 `evals/recorder.py` 新增 `xhs_interceptor`，录制与回放小红书搜索列表及单篇详情响应。后续单元测试、集成测试与联调回归默认使用离线回放夹具运行，避免消耗真实小红书配额。

## 生成成功覆盖、预算重置与异步补图触发

- **成功原子覆盖与预算重置**：保留提交前 `fingerprint(original)` 并发冲突保护（生成期间用户另行保存审核修改则返回冲突不静默覆盖）。用户主动重新生成成功落库时，以同一 `plan_id` 原子替换 `itinerary`、`routes`、`planning`（含新生成的 `unscheduled_items` 备选池，重置 `stage="review"` 并清除旧 `roadbook` 缓存）。按业务规则将所有账目统一视为预算：**重生成成功时直接清空重置旧 `purchases` 与 `budget_items`**（仅保留顶层总预算上限 `plan["budget"]`），并在同一事务内失效该 `plan_id` 在 `review_checkpoints` 表中的旧撤回卡（`undo_ready`）和暂停草稿（`paused`）。
- **入队异步补图**：`commit_result` 事务提交成功后，立即将本次计划已排景点与备选景点的 `poi_id` 推入必开 Redis 的补图队列，由 `generation_worker` 后台守护线程按 `30s` 全局节流间隔异步拉取落盘。

## 前端及发布验收

- **生成页（`GuideGeneration.jsx`）**：提供「小红书自动生成」与「手动导入攻略」双选项卡。自动模式下以**只读确认卡片展示目的地与旅行天数**，提供**步调选择（轻松 / 标准 / 紧凑）**与**单酒店 / 多酒店开关**；已有行程时在提交前明确提示「重新生成成功后将覆盖现有行程编辑并重置预算明细」。
- **选交通页（`GuidedPlanner.jsx`）与审核页（`ReviewPage.jsx`）**：选交通页仅展示火车、飞机并支持自定义去程到达时刻与返程出发时刻；审核页备选池同时展示系统备选（含移入原因标签）与用户手动暂存项，支持无数量和时长上限自由拖入，支持 `selected_hotel` 列表读取与多酒店展示。
- **上线与回退**：确保 Redis 必开就绪并完成增量建表后再开启自动生成；提供平滑停接与紧急熔断两级配置开关。全量回归通过离线回放夹具 + 隔离 MySQL + Redis 验证，真实小红书接口仅做最小化单次冒烟。
