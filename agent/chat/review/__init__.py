"""审核助手：LLM Rewrite 拆任务，父/搜索角色经独立进程内 MCP 执行。

catalog.py 唯一声明工具、Schema 和角色；runtime.py 保存每轮状态及搜索委派；
workflow.py 管理会话与交付；loop.py 控制模型/MCP 调用预算、超时和取消。
tools.py 负责查询与视图，search.py 负责地图核验，edit_tools.py 校验排程后直接提交。
提交使用事务内读回快照更新运行时、证据作用域与会话版本，不再生成待确认草稿。
guards.py 仅核验工具证据，rewrite.py 使用结构化模型输出识别意图。"""
