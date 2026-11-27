# 路线助手运行日志接入

用户已授权记录助手完整执行流程，包括各角色模型上下文、tool call、tool result。

沿用现有 TranscriptLogger、RunTrace、运行日志 API 和页面；不打开原始供应商响应日志，不记录私有 reasoning 或凭证。

- [ ] 先补回归：助手运行进入列表，父子角色及工具调用结果可关联，模型上下文可读，失败也保留结果，密钥脱敏。
- [ ] `service/utils/runtime_log.py` 支持运行范围元数据；审核 `tracing.py` 负责运行与角色边界，`workflow.py` 接入消息和保存生命周期。
- [ ] `model_adapter.py` 记录每次实际模型尝试的输入和公开输出；`loop.py` 记录工具参数、原调用 ID、完整结构化结果与耗时。
- [ ] `service/runtime_logs.py` 与日志前端展示路线助手来源、角色、Tool call / Tool result，支持筛选与复制。
- [ ] 运行相关 unittest、Node、构建与实际浏览器日志页面验证，完成新上下文只读审核，更新问题笔记。

基线：`.uv-cache/review-logs-before`。记录的是模型可见上下文及公开输出，不额外读取私人行程备注或模型内部推理。
