# Travel Planner · 智能旅行规划助手

基于 **LangGraph + 多模型服务 + MCP + MySQL + React** 的旅行规划项目。用户通过规划向导创建旅行、生成攻略和路线，并在审核页手动调整后确认行程。MCP 工具提供地点查询和旅行数据管理能力。

提供 React 网页和供 MCP 客户端连接的 stdio 工具服务。

## Agent 执行方式

规划 API 和后台生成任务通过 `agent/planning/planner.py` 执行行程生成与审核。审核页路线助手支持查询、地点选择和批量修改试算，经用户确认后使用共享审核服务保存。当前入口见 [Agent 目录说明](agent/README.md)。

## 快速开始

### 1. 安装依赖

准备 Python 3.10+、uv 和可连接的 MySQL。网页端另需满足 Vite 7 要求的 Node.js（20.19+ 或 22.12+）及 npm。在项目根目录运行：

```powershell
uv sync
```

### 2. 配置服务

在启动后端的 PowerShell 窗口中设置：

```powershell
$env:TRAVEL_DB_HOST = "127.0.0.1"
$env:TRAVEL_DB_PORT = "3306"
$env:TRAVEL_DB_USER = "root"
$env:TRAVEL_DB_PASSWORD = "your-password"
$env:TRAVEL_DB_NAME = "custom_travel_planner"
$env:AMAP_API_KEY = "your-amap-web-service-key"
```

数据库主机、端口、用户、库名的默认值如上；密码请显式设置为自己的 MySQL 密码。MCP 服务启动时自动创建数据库及 `travel_plans`、`conversations`、`messages` 表，数据库账户需要相应建库、建表权限。

在网页的攻略生成界面，通过“模型”下拉框选择本次使用的模型。默认使用 `deepseek-ai/DeepSeek-V4.1-Flash`，也可选择 `Qwen/Qwen3.5-122B-A10B` 或原有的 `zai-org/GLM-5.3-Flash`。

在项目根目录的 `.env` 中配置服务地址和密钥。新安装可复制 `.env.example`。

```dotenv
LLM_PROVIDER=siliconflow
SILICONFLOW_BASE_URL=https://api.siliconflow.cn/v1
SILICONFLOW_API_KEY=your-siliconflow-api-key
```

部署时请确认所配置的服务支持所选模型 ID、工具调用和结构化输出。其他已支持的服务可继续使用原来的 `LLM_PROVIDER`、`LLM_BASE_URL` 和 `LLM_API_KEY`。已有的 `LLM_MODEL` 和 `SILICONFLOW_MODEL` 可从 `.env` 删除。

地图功能使用高德 Web 服务 API：POI 搜索、地理编码、静态地图和路径规划。项目根目录 `.env` 已预留 `AMAP_API_KEY=`，填入高德开放平台申请的 **Web 服务类型 Key** 后重启服务；环境变量优先于 `.env`。`AMAP_TIMEOUT_SECONDS=10` 可在 `.env` 中调整请求超时。服务端密钥不应配置到前端。

### 3. 选择入口

**网页端**：在已配置环境变量的窗口启动 HTTP API，另开窗口启动前端。

```powershell
# 项目根目录：后端
uv run python api_server.py
```

本机启动时默认开启路线助手。打开任一审核中的行程，点击「路线助手」。临时关闭可加 `--no-review-assistant-local`。真实服务验收见 [审核页手动验收](agent/chat/review/development-plan.md#用户手动验收)。

```powershell
# 另一个窗口：前端
cd frontend
npm ci
npm run dev
```


飞机、火车和大巴候选班次时间仅用于规划，价格未知，不计入已知费用。酒店每晚房价与景点门票没有可靠报价时也保持未知。新向导统一使用人民币；高德 POI 返回的饭店人均消费、选中路线的公交或打车费用，以及用户记录的实际支出会计入已知费用，未知项在审核页提示。酒店和活动地点优先使用高德 POI 候选；没有地图密钥或查询失败时，酒店显示待定位方案，活动提供默认不选的主题建议。攻略图片先通过本机 RapidOCR 识别文字，再由已配置的模型按 [攻略识别 skill](.agents/skills/guide-recognition/SKILL.md) 提取地点和提示；原图不保存，文字与地点会显示供用户核对。模型不可用时提取操作会明确失败。地点间路线在地图服务可用时比较步行、公交和驾车的预计时长，否则按临时通勤估算并在审核中提示。路线审核提示会随日期或行程节点显示，预算等全程提示显示在审核页顶部。可带着审核提示确认并生成行程单。

后端地址改变时，在启动前端前设置 `VITE_API_BASE`：

```powershell
$env:VITE_API_BASE = "http://127.0.0.1:8788"
npm run dev
```

对应后端可用 `uv run python api_server.py --port 8788` 启动。构建前端使用 `npm run build`。

**MCP 工具服务**：

```powershell
uv run python server.py
```

这是 stdio 服务，需要由 MCP 客户端通过子进程连接。客户端配置可参考以下结构，替换为自己的项目路径，并向子进程传入前面的服务环境变量：

```json
{
  "mcpServers": {
    "travel-planner": {
      "command": "uv",
      "args": ["--directory", "D:/Python_Program/Travel-Planner", "run", "python", "server.py"]
    }
  }
}
```

项目还声明了 `travel-mcp` 和 `travel-api` 两个脚本入口；上面的 Python 文件命令可直接用于当前仓库。

## 重点模块：做什么、亮点与使用方式

当前规划入口见 [Agent 目录说明](agent/README.md)。

### 3. 旅行计划与需求管理

代码：[agent/tools/implementations/plan/](agent/tools/implementations/plan/)、[service/mcp/server.py](service/mcp/server.py)。

- **做什么**：创建、修改、查询、汇总、列出和删除旅行计划，维护目的地、日期、人数、预算、兴趣、约束、节奏等信息。
- **亮点**：将高层需求与具体日程分开保存；一个计划可关联多段网页对话，方便持续调整。
- **怎么用**：先调用 `create_travel_plan`，后续调用传回的 `plan_id`。自然语言示例：“创建杭州三日游，2026-11-06 到 2026-11-08，两个人，总预算 3000 元，喜欢美食和博物馆，节奏轻松。”

### 4. 日程安排、路线协调与确定性审计

代码：[agent/tools/implementations/itinerary/](agent/tools/implementations/itinerary/)、[service/validation.py](service/validation.py)、[service/travel/itinerary_audit.py](service/travel/itinerary_audit.py)。

- **做什么**：增删改查日程、跨天移动活动、保存路线，并检查时间、强度、餐饮、预算和预订风险。
- **亮点**：开始时间要求为 24 小时制 `HH:MM`，日程按时间排序；基于活动时长检查重叠。删除或移动日程会清理关联的旧路线。`reconcile_travel_plan` 可按受影响日期或活动重新计算相邻活动的交通，结合审计提示交通缓冲不足。
- **怎么用**：用 `add_itinerary_item` 添加活动，`day` 从 1 开始；变更后调用 `reconcile_travel_plan`，也可单独调用 `audit_travel_plan`。审计返回 `issues`、严重程度和 `suggestions`，路线失败记录在 `route_errors` 中。

审计提供建议，不会自动修复所有问题。预算检查使用已记录的估算费用，不代表实际报价或支付金额。

### 5. 高德地图：地点搜索、地理编码、静态地图与路线

代码：[agent/tools/implementations/maps/](agent/tools/implementations/maps/)、[service/integrations/travel_amap.py](service/integrations/travel_amap.py)。

- **做什么**：搜索景点、餐厅、酒店，计算地点间的距离和交通时长。
- **亮点**：酒店、景点、餐饮使用 POI 关键词搜索；传入中心坐标时使用周边搜索。路径规划自动解析起终点地址和公交城市编码，并转换成现有行程审核所需的米数与秒数。
- **怎么用**：配置地图密钥后，调用 `amap_search_places`、`amap_search_hotels`、`amap_compute_route`，或输入“找西湖附近的酒店，计算到浙江省博物馆的公共交通时间”。可通过 `AMAP_TIMEOUT_SECONDS` 调整超时，默认 10 秒。

另外提供 `amap_geocode(address, city)` 和 `amap_static_map(center, zoom, width, height, markers)`。静态地图返回 `image_data_url`，由后端请求图片，结果不包含密钥；支持最多 10 个地点标记，图片最大 1024×1024，缩放级别 1–17。地图工具名称已由 `google_maps_*` 改为 `amap_*`，外部调用方需同步更新。

地点选择中，每个地点都可通过“搜索 POI，确定具体位置”查询候选并确认。确认后保存高德 POI 信息、地址解析结果、GCJ-02 坐标和地图图片引用。地图是地点位置示意，不是景点实景照片。

生成路线后进入独立页面 `/plans/:planId/review`：按日期查看路线地图与当天行程，卡片直接显示攻略备注和已知费用。右侧为“手动暂存区”，首次生成为空，只由用户拖入或点击“移至暂存区”填写；重新生成会保留用户手动暂存并从自动排程中排除。未定位、漏排和时间不足通过注意事项提示，不自动填写暂存区。家、酒店起终点和已选车次固定。每段市内路线可选择步行、公交、驾车，并按交通耗时重排游玩开始时间；也可在卡片内修改停留信息。费用明细仅计当前实际安排及已支付项目，未知金额不计入合计。无法计算的路段标注临时估算；超出当天的活动标注次日偏移及风险，不截断为 23:59。

高德响应缓存在 MySQL `map_api_cache` 表，首次访问时自动建表：POI、地址解析和静态图缓存 30 天，路径规划缓存 24 小时；相同接口与参数优先读库，失败和空搜索结果不缓存。图片通过后端 `/api/maps/images/:key` 读取，行程 JSON 只保存引用，历史图片引用过期后仍可读取，重新请求地图时更新缓存。路线缓存可能滞后于实时路况，出行前请核对。静态图最多标记 10 个地点和绘制 4 段不连续路线，完整地点和路段保留在行程列表中。路线选择只更新交通时间，费用仍按现有每日交通预算核算。

交通卡片内可填写实际出发站与到达站（或机场），车站接驳同样支持步行、公交、驾车并计入时间审核。尚未确定具体站点时会标注按城市位置估算，不把城市中心的计算结果当成准确接驳路线；当天游玩地图展示目的地内的接驳和景点路线，不把跨城车次画成市内导航直线。

接口清单与官方文档：[POI 搜索](https://lbs.amap.com/api/webservice/guide/api/search/)（`/v3/place/text`、`/v3/place/around`）、[地理编码](https://lbs.amap.com/api/webservice/guide/api/georegeo)（`/v3/geocode/geo`，坐标输入的公交路线通过 `/v3/geocode/regeo` 获取城市编码）、[静态地图](https://lbs.amap.com/api/webservice/guide/api/staticmaps)（`/v3/staticmap`）、[路径规划 2.0](https://lbs.amap.com/api/webservice/guide/api/newroute)（`/v5/direction/driving`、`walking`、`bicycling`、`electrobike`、`transit/integrated`）。

地点和坐标以中国境内、高德 GCJ-02 坐标为准，经度在前、纬度在后；旧 Google 地点 ID 和坐标不能直接当成高德数据复用。`region_code` 现在接受中文城市名、citycode 或 adcode；`language_code` 与 `units` 为调用兼容参数，距离始终返回米，`TWO_WHEELER` 对应电动自行车。驾车避让选项使用高德“少收费/不走高速”策略，“少收费”不保证零收费；`avoid_ferries=True` 会明确报不支持。高德 POI 的人均消费不是酒店每晚房价或景点门票，不能代替报价。

### 6. 候选推荐、可解释评分与预算明细

代码：[agent/tools/implementations/recommendation/](agent/tools/implementations/recommendation/)、[service/travel/recommendation_ranker.py](service/travel/recommendation_ranker.py)。

- **做什么**：保存尚未排入日程的候选酒店、餐厅、景点等，更新推荐，记录交通、住宿、餐饮等预算项。
- **亮点**：`rank_recommendations` 使用规则综合评分、评价数量、价格档位、类别、营业状态及偏好关键词；返回分数、推荐理由 `reasons` 和取舍 `tradeoffs`，方便解释选择。
- **怎么用**：搜索候选后调用 `rank_recommendations` 排序，再用 `add_recommendation` 保存；确定后再安排日程。用 `add_budget_item` 记录费用，用 `summarize_travel_plan` 或审计查看费用与覆盖情况。

### 7. 偏好存储

MCP 偏好读写工具与存储实现保留，普通聊天的自动记忆提取已移除。

### 8. 工具契约、领域目录与执行策略

代码：[agent/tools/](agent/tools/)、[agent/tools/catalog.py](agent/tools/catalog.py)、[agent/tools/dispatcher.py](agent/tools/dispatcher.py)。

只有一个 `ToolRegistry`。MCP 定义适配成 `ToolSpec`，所有调用经过 `ToolExecutor` 的工具范围、权限和 JSON Schema 校验。MCP `isError` 与业务失败都进入结构化 `ToolResult`，不能被外层传输成功覆盖。

注册异步 handler 即可添加本地能力；未来专业 Agent 也可用 handler 调用同一个 `run_turn`。风险元数据用于记录和后续审批设计，当前没有确认界面或可由客户端设置的批准标志。

### 9. MySQL 持久化与基础设施适配

代码：[service/storage/travel_db.py](service/storage/travel_db.py)、[infrastructure/](infrastructure/)、[service/config.py](service/config.py)。

- **做什么**：保存旅行计划、关联对话、消息顺序及工具信息，提供数据库与外部服务适配入口。
- **亮点**：启动时初始化表结构；网页消息按会话和序号读取；计划与对话持久化后可在服务重启后继续使用。
- **怎么用**：配置 `TRAVEL_DB_*` 并启动服务即可。开发代码可通过 `infrastructure.repositories` 访问仓储函数，通过 `infrastructure.external_clients` 获取地图和模型客户端。

### 10. HTTP API 与 React 网页

代码：[service/api/server.py](service/api/server.py)、[frontend/src/App.jsx](frontend/src/App.jsx)、[frontend/package.json](frontend/package.json)。

- **做什么**：用 Python 标准库 FastAPI 服务连接浏览器与规划流程；React 展示行程列表、日程时间线、路线、推荐、约束。

| HTTP 接口 | 用途 |
| --- | --- |
| `GET /api/health` | 查看服务状态与默认模型 |
| `GET /api/models` | 获取可选模型和默认模型 |
| `GET /api/plans`、`GET /api/plans/{plan_id}` | 查看计划列表、详情 |


### 11. 请求重试与结果验证

模型请求重试见 infrastructure/llm.py，工具结果验证见 service/travel/tool_verification.py。

### 12. 对话日志、API 遥测与用量统计

生成和 API 排错日志位于项目 `logs/`，UTF-8、多行缩进 JSON，每条记录单独成块：

| 文件 | 内容 |
| --- | --- |
| `model.requests.log` | 所有共享模型客户端实际发出的 HTTP 请求：API URL、方法、请求头、模型、消息、工具、Schema 和参数 |
| `model.responses.log` | 模型原始响应、HTTP 状态、耗时；流式响应保存所有已接收片段，取消或中断标记 `complete=false` |
| `api.requests.log` | 后端收到的 HTTP API 请求、WebSocket 连接与入站消息，以及实际发往高德的请求（缓存命中不产生网络请求） |
| `api.responses.log` | 对应 API 响应体、状态和耗时；WebSocket 出站消息逐条记录 |
| `errors.log` | HTTP/网络错误、取消、生成阶段异常和模型输出校验失败；异常含类型、消息和堆栈 |
| `generation.log` | 生成任务进度、检查点及恢复信息 |

请求与响应使用相同 `call_id`；可用 `request_id`、`job_id`、`plan_id`、`stage` 或对话 `run_id` 关联上游任务。密钥、认证头和 Cookie 脱敏。入站 HTTP 和 WebSocket 默认记录正文大小等元数据。设置 `TRAVEL_LOG_HTTP_BODY=1` 可额外记录不超过 16 KiB 的正文。HTTP 请求体只观察应用实际读取的内容，提前拒绝或未读取的请求会标记 `body_complete=false`。模型和地图调用仍记录诊断正文，流式模型响应在结束或中断后写入。这些日志每个文件 20 MB 轮转、保留 5 份备份。日志含旅行信息，请妥善保管。

行程排序会将同一份 JSON Schema 同时发送到系统消息和结构化输出参数，仍严格检查每个地点恰好安排一次。点击“重试生成”时，若行程、输入和检查点版本匹配，则恢复已完成步骤、反馈及审核修订状态，并为行程格式校验重新提供最多 3 次模型调用。点击“重新生成”会从头开始。

前端侧栏的“运行日志”（`/logs`）可按会话 ID、生成任务编号、运行状态和 UTC 日期筛选。对话页可查看当前会话的日志，新消息下的“查看本次运行日志”可直接定位某次回答；攻略生成页的“查看本次生成日志”可定位当前任务。选择运行后，时间线展示实际模型请求上下文与工具定义、模型响应、重试错误、工具参数与结果、意图分析和最终状态；展开事件可查看完整 JSON，顶部汇总耗时和模型 Token。行程生成任务按 `job_id` 聚合项目 `logs/` 中的阶段进度、模型请求与响应、地图/API 请求与响应及异常堆栈，兼容已有历史文件；仅使用顶层任务编号归属，避免混入其他任务或页面查询。点击“刷新”读取最新进度；无结束事件的运行会显示“运行中 / 未收尾”。

每次 HTTP 聊天任务生成独立 `run_id`，HTTP 响应和持久化消息的 metadata 同时保存该 ID。连接失败、执行异常和取消会记录结束状态及异常堆栈。日志继续保存为现有项目目录下的 JSONL，API 遥测也会同步到运行时间线；未含运行 ID 的旧日志按会话合并展示，不能补回旧请求的上下文。

展开地图/API 日志可分别查看“请求参数”和“响应内容”；展开模型日志可分别查看“Prompt（模型输入）”“模型请求参数”和“模型输出”（含工具调用）。响应条目通过 `call_id` 或 `requestId` 关联对应请求，方便直接对照；缺失请求时会明确提示无法还原。完整元数据保留在“原始日志 JSON”中。

只读接口：`GET /api/logs/runs?conversation_id=...&job_id=...&status=...&since=YYYY-MM-DD&until=YYYY-MM-DD`、`GET /api/logs/runs/{run_id}?conversation_id=...`。生成任务直接以任务编号作为 `run_id`，例如 `/logs?job_id=<任务编号>&run_id=<任务编号>`。会话 ID 只筛选对话日志，任务编号只筛选生成日志；同时填写时无匹配记录。接口仅允许本机客户端和本机页面访问，只读取当前工作目录对应项目的日志；查询非法 ID 返回 400，缺失运行返回 404。对话日志读取限最近 100 个会话、每会话末尾 5000 行；生成日志每组读取当前文件及 5 个轮转备份的最新 8 MiB，忽略损坏或未写完的记录及符号链接。列表最多返回 200 次运行，截断时页面会提示，已被轮转清理或超出读取范围的历史无法补回。未额外安装日志服务或数据库。

日志会保存模型可见的对话、记忆和工具结果。写入及读取时会脱敏常见凭据字段、Bearer/Basic 认证值和文本中的密钥赋值，但不替代个人信息清理；请保护本地日志文件。完整请求上下文会增加磁盘占用，目前不自动轮转或删除。

代码：[service/utils/transcript_log.py](service/utils/transcript_log.py)、[service/utils/api_telemetry.py](service/utils/api_telemetry.py)、[service/utils/log_paths.py](service/utils/log_paths.py)。

- **做什么**：记录对话、意图、工具调用与结果，另行记录模型请求耗时、重试、错误及可用的 token 用量。

## MCP 工具一览

工具统一由 [agent/tools/catalog.py](agent/tools/catalog.py) 注册，目前共 24 个。

| 业务领域 | 工具 |
| --- | --- |
| 旅行计划 | `create_travel_plan`、`update_travel_profile`、`get_travel_plan`、`summarize_travel_plan`、`list_travel_plans`、`delete_travel_plan` |
| 日程与审计 | `add_itinerary_item`、`update_itinerary_item`、`delete_itinerary_item`、`move_itinerary_item`、`list_itinerary`、`update_itinerary_routes`、`reconcile_travel_plan`、`audit_travel_plan` |
| 地图 | `amap_search_places`、`amap_search_hotels`、`amap_compute_route`、`amap_geocode`、`amap_static_map` |
| 推荐与预算 | `add_recommendation`、`update_recommendation`、`rank_recommendations`、`add_budget_item` |
| 偏好与验证 | `read_travel_preference_profile`、`update_travel_preference_profile`、`verify_last_tool_result` |

一个典型的工具使用顺序是：创建计划 → 搜索候选 → 评分和保存推荐 → 添加日程与预算 → 协调路线 → 审计 → 返回摘要。修改已有行程时，使用已有 `plan_id` 和 `item_id`，检查变更结果及审计意见。

## 项目结构与阅读顺序

```text
agent/
  chat/                        # planner 入口、schemas、runtime、review
  planning/                    # planner 入口、schemas、runtime、implementations
  tools/                       # 共享 schemas、registry、dispatcher、retry、implementations
service/
  api/                         # HTTP 路由、JSON、状态码
  travel/                      # 旅行领域规则
  storage/                     # MySQL、Markdown、JSONL 存储
  mcp/                         # 旅行工具业务服务
infrastructure/                # 模型和 MCP 连接适配
tests/                         # 行为回归、协议快照和依赖边界
```

建议从 [Agent 目录说明](agent/README.md) 和 `agent/planning/planner.py` 开始。

历史迁移计划保留在 `docs/superpowers/plans/`。旧源码在忽略的 `data/` 中留有本地备份，运行时不会导入。

## 检查与测试

现有测试使用 Python 标准库 `unittest`：

```powershell
uv run python -m unittest discover -s tests -v
```

测试覆盖时间排序与冲突、删除/移动后的路线处理、协调与审计、空洞执行承诺护栏、工具注册及策略检查。它们不能代替 MySQL、Ollama 和 高德地图 的真实服务联调。
# 攻略直接生成每日行程

选择往返交通后，在规划页上传攻略图片或粘贴文字，点击“生成每日行程”。系统将攻略分为每日原文和备用信息，然后按天并行查找景点，同时查找住宿。未指定日期的地点在备用组中查找，供排序时使用。地点匹配按高德返回顺序选用首个城市、类别与坐标均有效的候选。生成后直接打开每日行程草稿，切换日期可查看当天的攻略原文。没有可靠匹配时，可在攻略里补充地名或区县后重新生成。

生成接口为 `POST /api/plans/{plan_id}/generation`，状态查询为同路径 GET。任务保存在 MySQL `planning_jobs` 表，重复提交进行中的相同输入不会启动第二个任务；提交结果时校验原计划，编辑过的计划不会被旧生成结果覆盖。

使用现有 API 启动入口运行单进程。启动时遗留的生成任务会标记失败，原计划保留，可手动重试；本版本不支持跨多个 API worker 恢复任务。OpenAI 兼容模型需支持严格 JSON Schema 和 function calling；Ollama 使用原生工具调用并由服务端校验，未返回合法工具调用时不会执行地图请求。

### 审核页动态地图

审核页使用高德地图 JS API 2.0，支持拖动、缩放和显示全程。在 `frontend/.env.local` 配置并重启前端：

```dotenv
VITE_AMAP_JS_KEY=你的Web端JS_API类型Key
VITE_AMAP_SECURITY_CODE=该Key对应的安全密钥
```

这两个配置不同于后端的 `AMAP_API_KEY`（Web 服务类型）。生产部署推荐按高德官方安全密钥代理方案配置 `VITE_AMAP_SERVICE_HOST`，其值为代理地址（包含 `/_AMapService`），安全密钥由代理服务保存，此时无需前端安全密钥配置。地点缩略图仍使用后端静态地图接口。
