# Review MCP Runtime Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans for inline implementation; one fresh read-only reviewer at the end.

**Goal:** 以进程内 MCP 和每轮独立 ReviewRuntime 统一审核工具及状态。
**Architecture:** catalog.py 唯一声明工具、输入输出契约和角色；MCP 过滤后的会话负责发现与分发。runtime.py 持有请求状态及搜索委派，workflow.py 负责会话生命周期和交付。
**Tech Stack:** Python unittest、现有 MCP SDK、Pydantic、Playwright。
**Spec:** 用户在本对话已批准进程内 MCP 与每轮 Runtime，并要求直接保存、LLM Rewrite、角色隔离及取消透传。

## Global Constraints
- 不覆盖工作区已有改动；基线保存在 .uv-cache/review-mcp-baseline。
- 搜索角色只暴露 search_review_places / estimate_review_walk；所有模型工具调用经过 MCP。
- 继续以 RunBudget.remaining() 包裹 asyncio.wait_for；15 分钟无候选才放宽至 25 分钟。
- 修改校验后直接提交，立即同步快照、证据作用域与会话版本；不引入二次勾选。

## Review Focus
- 搜索会话猜测父工具名也不能越权。
- 保存后查询不能返回旧预算，旧版本不能再次写入。
- 两个运行对象不能共享候选、缓存或回执。
- 取消及超时须停止内部地图请求，不能隐式重放写操作。
- 多日搜索不得沿用第一个任务的日期和偏好；放宽不得伪称 15 分钟内可达。

### Task 1: Runtime 与统一工具目录
- [x] 新增 tests/test_review_mcp_runtime.py，先验证角色隔离、请求隔离和提交后版本更新失败。
- [x] 新增 runtime.py / catalog.py，将 tools.py 改为显式对象方法，edit_tools.py 只负责校验与提交，search.py 只负责搜索执行。
- [x] 接入 workflow.py / loop.py 的请求内 MCP 会话，模型 Schema 使用 MCP 发现结果。
- [x] 运行 unittest 定向验证，覆盖越权、错误参数、旧版本、连续提交和取消。

### Task 2: 业务链路与证据
- [x] 保留结构化 LLM Rewrite，移到独立 rewrite.py，提示词集中到 prompts.py；guards.py 仅做证据校验。
- [x] 离线验证按 day / anchor 新增地点，复合搜索后直接保存及 900/1500 秒回退；真实复合请求未通过，触发24次地图配额。
- [x] 执行后端全量、前端 Node 和浏览器主链路；区分基线失败、外部阻塞与本次回归。
- [x] 更新问题笔记与模块说明，交付限定任务 Diff 和日志给新上下文 Reviewer，完成两轮自动修复。
- [ ] 最终复审通过：尚有跨天移动后地点详情丢失P2；已按两轮上限停止自动修改。

## Execution ledger
- 用户已明确要求开始实施；在当前工作区执行，保留未提交代码，不另建丢失这些改动的 worktree，不自动提交。
- 基线全量测试已启动，结果写入 .uv-cache/review-mcp-baseline/tests.log。
- 沙箱创建asyncio事件循环卡在socketpair；正式检查使用获批的沙箱外命令，基线见 tests-unsandboxed.log。
- 验证与最终Reviewer剩余事项：.uv-cache/review-mcp-review-final.md。未提交或推送工作区改动。
