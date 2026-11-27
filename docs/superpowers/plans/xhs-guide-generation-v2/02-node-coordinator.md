# 02 · 生成入口与两张图的边界

## 选择

增加独立的小红书自动生成 LangGraph，现有 Planning Graph 继续承接手动导入和既有同步规划动作。用户拿到计划后的拖拽编辑、备选拖入、路线优化、保存和确认继续走现有审核服务。景点小红书补图从主生成图中剥离，在计划落库后交由 `generation_worker` 内的 Redis 异步队列守护线程慢速执行，避免阻塞出计划或触发高频风控。

## 入口与节点链路

1. **生成 API（`POST /api/plans/{plan_id}/generation`）**：校验输入，识别 `mode`（`"xhs_auto"` 或 `"manual"`）、模型、步调（`pace`）及住宿偏好（`hotel_strategy: "single" | "multi"`），写入任务表。未传 `mode` 但带文字或截图的请求默认归入 `"manual"` 保持向后兼容。
2. **自动图（XHS Auto Graph）**：
   - `xhs_ validating / coordinator`：校验目的地、日期天数、必选火车/飞机往返班次及自定义到达/出发时刻；
   - `xhs_harvest`：先查 [01](01-storage-xhs-tables-and-cache.md) 缓存，未命中时抓至多 `15` 篇综合攻略并由 LLM 同时提取景点、住宿、餐厅三类候选（首轮遇小红书风控且无缓存则直接终止报错）；
   - `xhs_locate_places`：调用高德 2.0（`/v5/place/*`，`show_fields=business,photos`）定位景点、酒店及首轮餐厅，补齐开闭店时间、评分、人均与高德兜底图片并入库；
   - `xhs_cluster_and_order`：按 `09:00–20:00` 窗口、覆盖饭点比例预扣容量及单大景点豁免规则完成景点分日与备选池归档；
   - `xhs_select_hotels`：完成单酒店或多酒店选址（不足或遇风控则单页补搜或降级高德），建立首日放行李、换店日放行李及末日退房取行李锚点；
   - `xhs_pre_meal_route_audit`：结合火车/飞机枢纽站与出入站缓冲校验真实路线与无餐日程检查点；
   - `xhs_select_dining_anchors` 与 `xhs_mount_dining`（**拆分为两个节点**，先锁午餐锚点排午餐并重算下午时刻，再定晚餐锚点排晚餐；`3km` 内缺餐厅时单挑补搜，遇风控自动切高德兜底）；
   - `xhs_final_audit`：完成餐后路线、时刻与预算汇总复核。
3. **手动图（Manual Planning Graph）**：保留原文或截图 OCR、候选匹配、排程和审核准备流程，同步受益于高德 2.0 基础适配与放宽后的停留时长边界。
4. **生成提交与后台补图触发**：生成成功时在同一数据库事务中覆盖旧行程、写回本次 `pace` 与住宿策略、重置旧预算明细与旧撤回卡，并将已排及备选景点 `poi_id` 推入 Redis 补图队列；若中途曾发生住宿/餐饮阶段风控降级，将风控提示随任务完成状态一并返回前端。
5. **审核服务**：读取标准计划，支持自由拖入备选（不受自动容量上限约束）、路线重排优化（兼容自动餐窗及单日 `>2` 餐软约束罚分）、确认与生成行程单。

## 状态和代码边界

- 两张图共享高德 2.0 定位、路线计算、业务时钟、住宿锚点、CP-SAT 求解器与审计领域能力，各自维护独立的 `next_stage` 映射、节点输出 Schema 校验和检查点恢复边界，两套模式的检查点互斥不可混用。
- 在 `service/utils/replay_hooks.py` 与 `evals/recorder.py` 中与 `llm`、`amap`、`ocr` 并列新增 **`xhs` 录制/回放拦截器**，保证全图回归与故障接手测试零真实小红书请求。
- 重点涉及 `agent/planning/planner.py`、`agent/planning/runtime/`、`service/travel/generation_jobs.py`、`service/travel/generation_worker.py` 与审核服务。

## 验收

- 纯文本、纯截图和旧调用进入手动图，显式 `"xhs_auto"` 请求进入自动图；前端通过同一状态接口与 WebSocket 获取模式及对应步骤进度。
- 验证「定餐饮锚点」与「抓餐厅排餐」作为独立节点保存检查点，Worker 失租接手时从对应节点恢复。
- 验证首轮景点阶段风控直接终止保留原计划，而住宿/餐饮阶段风控降级高德顺利完赛并在完成后回报风控提醒。
