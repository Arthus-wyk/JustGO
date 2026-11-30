# Travel Planner · AI 旅行规划助手

从一份旅行攻略，到一份可以检查、调整和携带的行程单。Travel Planner 把大模型的理解能力与地图查询、确定性排程、人工审核和持久化结合起来，帮助旅行者处理地点、交通、时间与预算之间的实际约束。

项目提供 **React 网页**和 **MCP stdio 工具服务**：前者面向完整的旅行规划流程，后者让兼容 MCP 的客户端直接使用旅行数据和地图工具。核心技术包括 Python、FastAPI、LangGraph、Pydantic、MCP、MySQL、React、Vite、高德地图、RapidOCR 和 OR-Tools。

## 项目亮点

- **从攻略原文生成行程，而不只是生成一段建议**：粘贴文字或上传图片，识别地点、日期、游玩提示和约束；地点经地图检索与匹配，再进入每日行程、路线和审核。
- **大模型与确定性规则协作**：模型处理攻略理解与行程排序；程序负责结构校验、地点匹配、路线计算、时间排程和审计。模型输出不能直接代替真实地图结果或可靠报价。
- **地图数据贯穿规划过程**：高德 POI、地址解析、路线和地图图片用于地点确认、交通方式比较、时长计算和可视化；路线不可用时明确标注估算。
- **用户始终可以检查和修改**：审核页支持拖动、暂存、调整交通和活动、查看风险；路线助手支持自然语言查询、澄清和修改，并通过共享审核服务处理变更。
- **Agent 工程不止于提示词**：规划使用 LangGraph 节点和条件边；工具具有 Schema、执行范围和结构化结果；审核助手包含模型协议适配、执行预算、检查点和恢复机制。
- **面向真实失败设计**：生成任务去重、版本检查、阶段检查点和重试保护已有计划；模型、地图和工具失败有明确的反馈或降级路径。
- **可追踪、可测试**：按任务和会话查看模型、工具、地图及 API 的运行轨迹；后端、前端逻辑和浏览器流程分别有回归测试。

## 一次旅行如何变成行程单

1. **填写需求**：设置目的地、日期、人数、预算、兴趣和节奏，并选择往返交通。
2. **导入攻略**：输入文字或上传图片。本地 RapidOCR 提取图片文字，模型按结构化契约提取地点、餐饮、住宿区域和攻略约束；原图不保存，识别结果可供核对。
3. **查找真实地点**：按攻略日期分组并并行检索，结合城市、类别和坐标匹配高德候选；也可以手动搜索并确认具体 POI。
4. **生成草稿**：规划图组织候选、地点、行程、路线、时间和审计步骤；行程排序的结构化输出会经过校验，地点不能被随意遗漏或重复安排。
5. **审核与调整**：按天查看地图和时间线，调整地点顺序、停留时间、接驳站点及交通方式，查看预算和行程风险。用户主动移入暂存区的地点不会被重新生成自动排回。
6. **确认并使用**：确认后生成行程单；购买记录和实际支出可继续记录。路线、时长和费用仍应在出行前核对。

## 系统架构

```mermaid
flowchart TB
    User[旅行者] --> Web[React / Vite 网页]
    Web -->|HTTP / WebSocket| API[FastAPI]
    Client[MCP 客户端] -->|stdio| MCP[MCP 服务与工具目录]
    API -->|同步规划| Graph[LangGraph 规划编排]
    API -->|创建和查询任务| Jobs[生成任务存储]
    Worker[独立生成 Worker] -->|领取任务与续租| Jobs
    Worker --> Graph
    API --> Review[审核助手工作流]
    API --> Travel[旅行领域服务]
    Graph --> Travel
    Review --> Travel
    MCP --> Tools[工具执行与权限校验]
    Tools --> Travel
    Graph --> LLM[模型服务]
    Review --> LLM
    Travel --> Map[高德地图]
    Travel --> OCR[本地 RapidOCR]
    Travel --> Solver[OR-Tools 排程优化]
    Travel --> Storage[存储与仓储]
    Jobs --> Storage
    Storage --> MySQL[(MySQL)]
    Review --> Storage
```

网页经 API 访问规划与审核能力；MCP 客户端通过独立的 stdio 入口使用工具。攻略生成由 API 写入任务，Worker 领取任务后执行规划图；领域服务负责路线、排程等规则，外部模型和地图结果需要校验。图中展示主要依赖，省略日志等横切能力。

## 技术深度

### 规划编排：把生成过程拆成可检查的步骤

[规划图](agent/planning/runtime/agent_loop.py) 使用 LangGraph `StateGraph` 组织协调、交通、住宿、攻略、地点、日程、路线、排程和审计节点。不同操作从协调节点进入相应分支，生成流程则依次经过攻略处理、地点搜索、草稿、行程、路线、排程和审计；审计可以将需要修订的结果送回行程步骤。

每个节点接收隔离的状态副本，输出经过对应 JSON Schema 和 JSON 可序列化检查；符合条件的异常采用有上限的重试。生成进度可流式反馈，检查点让重试能够在输入和版本匹配时继续已完成的步骤；“重新生成”则从头开始。相关入口见 [planner.py](agent/planning/planner.py)、[生成任务服务](service/travel/generation_jobs.py) 和 [任务存储](service/storage/planning_jobs.py)。

生成任务保存在 MySQL：相同输入的进行中任务不会重复启动；提交结果时检查原计划是否已变化，避免旧结果覆盖用户编辑。服务重启后遗留的进行中任务会标记失败并保留原计划，可手动重试；当前不支持跨多个 API worker 恢复任务。

### 攻略理解：保留原文，校验结构，核对地点

[攻略服务](service/travel/guide.py) 将图片 OCR 与模型提取分开：图片大小和识别结果先经过检查；攻略按每日原文与备用信息拆分，模型输出使用 JSON Schema 校验，失败时携带反馈重试。地点带有类别、日期、停留时长、门票需求和备注等字段；约束引用未知地点会被拒绝。

地点名是检索线索，不自动视为真实地点。系统使用 [地点匹配](service/travel/place_matching.py) 检查候选城市、类别和坐标，并保留人工确认入口。地图不可用时会提供待定位或主题建议，避免把无法验证的地点包装成已确认事实。

### 路线、排程与审计：将旅行约束落到时间线上

[地图集成](service/integrations/travel_amap.py) 接入 POI 搜索、地理编码、静态地图和路径规划；地点使用高德 GCJ-02 坐标。系统可比较步行、公交和驾车等路线，更新相邻地点的交通时间，并结合活动停留时长重新排程。车站或机场未确定时，接驳按城市位置估算并明确提示；跨城交通不会被当作市内导航直线。

[排程](service/travel/reorder.py) 和 [行程审计](service/travel/itinerary_audit.py) 处理时间冲突、交通缓冲、行程强度、餐饮、预算及预订等风险。固定班次、住宿边界和用户指定时间参与规划；跨日活动显示日期偏移，而不是截断到当天。审计提出提示和建议，用户可以带着提示确认，不等于系统已解决全部风险。

审核中的路线优化使用 OR-Tools CP-SAT：并行获取候选有向路段，以固定节点、停留时长、餐饮时间窗和攻略约束建立模型，优先减少交通时间，再考虑每日跨度和开始时间。求解限时 5 秒；无可行解或缺少必要路线时保留原行程，可行解也会区分是否已证明最优。

高德请求使用 MySQL 缓存：POI、地理编码和静态地图缓存 30 天，路线缓存 24 小时；失败和空搜索结果不缓存。地图图片通过后端引用访问，不向前端暴露 Web 服务密钥。路线缓存可能滞后于实时路况。

POI 照片链接和审核地点详情使用 Redis 缓存。若 Redis 在运行中暂时断连，查询会回退到 MySQL 或上游地图服务。照片 URL 的有效性由上游决定。连接配置见下方「Redis 缓存与生成唤醒」。

### 费用与推荐：说明依据，也说明不知道的部分

[推荐评分](service/travel/recommendation_ranker.py) 综合评分、评价数量、价格档位、地点类别、营业状态和偏好关键词，返回分数、推荐理由与取舍。推荐候选与已排入行程的活动分开管理。

预算区分已知费用和未知费用：例如地图返回的餐饮人均、选中路线的可用交通费用及用户记录的实际支出可以计入；缺少可靠报价的机票、车票、酒店房价和门票保持未知。候选班次用于规划，不应视为实时库存或报价。费用合计不等于最终旅行支出。

### 审核助手：自然语言操作有边界、有证据

[审核助手](agent/chat/review/) 面向当前计划和审核上下文，支持查询、地点搜索、结构化追问及行程调整。复杂请求可拆分为任务；地点搜索使用地图结果和证据记录，界面通过结构化内容展示地点、路线、预算、审计和操作状态。

修改走 [共享审核服务](service/travel/review.py) 的试算、校验和保存流程，并通过版本化输入和检查点处理并发或过期状态；提供草稿决策、取消及撤销接口。模型适配层区分超时、服务不可用、协议错误、无效 JSON 和 Schema 错误，并对部分供应商不支持的参数进行受控降级和本地校验。支持的操作和交互以当前界面与实际工具返回为准。

审核对话历史和待续答状态使用与行程相同的 MySQL 配置，首次访问时自动创建 `review_conversation_turns` 和 `review_waiting_runs`。升级后，审核助手从空的对话历史开始，旧 SQLite 对话和未完成的追问不导入。[审核对话存储](service/storage/review_conversations.py)

### MCP 与工具契约：同一套领域能力，多种入口

[工具目录](agent/tools/catalog.py) 按旅行计划、日程、地图、推荐和结果验证组织工具；[注册与执行](agent/tools/) 统一处理工具定义、范围、权限、JSON Schema 和结构化结果。MCP 传输成功不代表业务成功：工具错误和业务失败仍作为失败返回。工具元数据描述风险和副作用；当前不提供通用工具审批界面。

| 领域 | 能力 |
| --- | --- |
| 计划 | 创建、读取、更新、汇总、列出和删除计划 |
| 日程 | 增删改查、跨天移动、保存路线、协调及审计 |
| 地图 | 地点与酒店搜索、地理编码、静态地图和路线计算 |
| 推荐与预算 | 候选排序、保存与更新推荐、记录预算项 |
| 结果验证 | 核验工具返回是否支持宣称操作完成 |

完整工具及输出契约见 [工具索引](docs/tool-index.md) 和 [工具输出契约](docs/tool-output-contracts.md)。

### 可观测性：从一次回答追到具体请求

运行日志页面 `/logs` 可按会话、生成任务、状态和日期筛选，查看模型请求上下文与输出、工具参数与结果、重试、地图/API 调用、耗时及可用的 Token 用量。`run_id`、`job_id`、`plan_id` 和 `call_id` 用于关联不同层次的事件；请求和响应可分别展开。

[日志实现](service/utils/) 对常见凭据和认证信息脱敏，日志读取 API 限本机访问，并对读取范围和返回数量设限。模型输入、工具结果及旅行信息仍可能包含个人数据，请妥善保护本地日志。入站正文默认不记录；设置 `TRAVEL_LOG_HTTP_BODY=1` 可启用有限大小的正文诊断。

## 快速开始

### 环境准备

- Python 3.10+、[uv](https://docs.astral.sh/uv/)、可连接且有建库建表权限的 MySQL，以及可连接的 Redis。
- 网页端需要满足 Vite 7 要求的 Node.js（20.19+ 或 22.12+）和 npm。
- 模型服务需要支持所选模型及相应的工具调用、结构化输出；地图能力需要高德 Web 服务 Key。

```powershell
uv sync
Copy-Item .env.example .env
```

编辑项目根目录 `.env`，至少填写模型服务与地图密钥，例如：

```dotenv
LLM_PROVIDER=siliconflow
SILICONFLOW_BASE_URL=https://api.siliconflow.cn/v1
SILICONFLOW_API_KEY=your-siliconflow-api-key
AMAP_API_KEY=your-amap-web-service-key
AMAP_TIMEOUT_SECONDS=10
```

也支持通过 `LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_API_KEY` 配置其他受支持的服务。模型在网页生成界面选择；可选项以运行时 `/api/models` 返回为准。环境变量优先于 `.env` 中对应的配置。请勿提交密钥。

Langfuse 可观测性默认关闭；测试配置、采集范围及当前限制见[可观测性说明](docs/observability.md)。

在启动后端的 PowerShell 窗口中设置数据库连接：

```powershell
$env:TRAVEL_DB_HOST = "127.0.0.1"
$env:TRAVEL_DB_PORT = "3306"
$env:TRAVEL_DB_USER = "root"
$env:TRAVEL_DB_PASSWORD = "your-password"
$env:TRAVEL_DB_NAME = "custom_travel_planner"
```

API 和生成 Worker 启动时会先探测 Redis，再按需初始化数据库、行程基础表和三类小红书候选表。旧候选表缺少的非身份列和查询索引会增量补齐。缺少有效定位或有效期的旧行会保留，待重新定位并写入后才进入可复用候选池。遇到无法推断的旧身份或不兼容的列定义时，启动会报告对应表或列。请显式配置自己的数据库密码，并确认账号可建库、建表和增量迁移。

### 启动网页

```powershell
# 项目根目录：API
uv run python api_server.py
```

```powershell
# 另一个终端：攻略生成 Worker（使用与 API 相同的 TRAVEL_DB_* 环境变量）
uv run python -m service.travel.generation_worker
```

至少运行一个 Worker 才能处理攻略生成；需要故障接手时，在不同进程或机器运行至少两个 Worker，连接同一 MySQL。Worker 失联后约 30 秒可由其他 Worker 从最近阶段继续；正在执行的模型或地图请求可能重新调用并产生费用。MySQL 或外部服务不可用时任务不能保证立即继续。部署前请保护数据库中的攻略输入和图片；任务终止后会删除 Worker 输入记录。

### Redis 缓存与生成唤醒

API 和所有生成 Worker 需要可连接的 Redis。启动前在各进程的 `.env` 中填入同一组地址和键前缀。不同环境用不同的前缀，托管 Redis 可使用 `rediss://`。

```dotenv
TRAVEL_REDIS_URL=redis://127.0.0.1:6379/0
TRAVEL_REDIS_PREFIX=travel-planner
```

旧的 `TRAVEL_POI_REDIS_ENABLED` 和 `TRAVEL_GENERATION_QUEUE_ENABLED` 开关已移除。统一配置缺省时会读取旧地址和键前缀。两处旧地址不同时，需要用 `TRAVEL_REDIS_URL` 指定共用实例。

API 提交 MySQL 任务后通过 Redis 唤醒空闲 Worker，MySQL 继续负责领取任务、租约和检查点。Redis 最多保留 64 条唤醒信号，空闲 60 秒后过期。Worker 最多等待 3 秒就重新查 MySQL，运行中 Redis 连接失败时等待 1 秒后重查。每个 Worker 同时处理一个任务。

`TRAVEL_XHS_GENERATION=off` 停止接收新的自动任务并让已入队任务继续运行。`abort` 会在自动图的节点边界或提交前停止在途任务，保留原行程。采集和排程节点接入验收后，可以设为 `on` 开放入口。手动导入走原有生成入口。

升级时先停止所有旧版 API 进程并等待其后台生成任务退出，再启动新版 API 和 Worker；不要混用旧版进程和新版 Worker。旧版未完成任务会标记失败，需要重新提交。

```powershell
# 另一个终端：网页
cd frontend
npm ci
npm run dev
```

打开 Vite 输出的本地地址。API 默认端口为 `8788`；如修改后端地址，在启动前端前设置 `VITE_API_BASE`。本机启动默认开启审核页路线助手，可通过 `--no-review-assistant-local` 临时关闭。

审核页动态地图还需要在 `frontend/.env.local` 配置高德 **Web 端 JS API** Key：

```dotenv
VITE_AMAP_JS_KEY=your-js-api-key
VITE_AMAP_SECURITY_CODE=your-security-code
```

它与后端的 Web 服务 `AMAP_API_KEY` 不同。生产部署可按高德安全密钥代理方案设置 `VITE_AMAP_SERVICE_HOST`，由代理保存安全密钥。静态地图和地点缩略图仍由后端提供。

### 启用记忆与审核上下文压缩

审核助手从已保存的行程生成工作记忆；近期对话去重和过期工具结果折叠默认开启。设置
`TRAVEL_CONTEXT_COMPRESSION_ENABLED=0` 可关闭这两项压缩及滚动摘要。

- 需要跨行程学习偏好时，在 API 和记忆 Worker 中设置 `TRAVEL_MEMORY_ENABLED=1`，在
  `.env` 配置独立的 `MEMORY_LLM_*` 与 `MEMORY_EMBEDDING_*`，然后启动
  `uv run python -m service.travel.memory_worker`。编辑留痕也由该开关控制。
- 设置 `TRAVEL_MEMORY_READ_ENABLED=1` 后，审核搜索与编辑可读取同场景偏好。本机审核模式下创建的攻略生成任务在首次运行时冻结偏好快照。写入与读取可分别启停。
- 设置 `TRAVEL_SESSION_SUMMARY_ENABLED=1` 并配置专用记忆模型，可异步归纳较早的审核轮次。
  达到 10 个未归纳轮次时先归纳最早 6 轮，保留最近 4 轮。摘要未就绪时继续使用水位后的原文。

相关表由 MySQL 按需创建。关闭功能开关后保留已有数据。回放可使用离线快照或空记忆，访问不了外部记忆服务。

### 启动 MCP 服务

```powershell
uv run python server.py
```

这是 stdio 服务，由 MCP 客户端作为子进程启动。配置示例中的路径和环境变量应替换为自己的值：

```json
{
  "mcpServers": {
    "travel-planner": {
      "command": "uv",
      "args": ["--directory", "D:/path/to/Travel-Planner", "run", "python", "server.py"],
      "env": {
        "TRAVEL_DB_PASSWORD": "your-password",
        "AMAP_API_KEY": "your-amap-web-service-key"
      }
    }
  }
}
```

项目也声明 `travel-mcp` 和 `travel-api` 脚本入口。实际使用时还需向子进程提供所需的数据库及模型配置。

## 项目结构

```text
agent/
  planning/             LangGraph 规划入口、状态、节点与运行时
  chat/review/          审核助手、工具、模型适配、状态和检查点
  tools/                工具目录、Schema、注册、执行和领域实现
service/
  api/                  FastAPI、请求日志和小红书接口
  travel/               旅行规则、攻略、路线、审核与生成任务
  integrations/         高德服务集成
  storage/              MySQL 与审核、生成任务等存储
  utils/                模型客户端、日志和遥测
infrastructure/         数据库、仓储、模型和外部客户端适配
frontend/               React 页面、地图、审核交互及前端测试
tests/                  后端回归与浏览器场景
docs/                   契约、设计、验证报告和项目问题笔记
```

建议从 [Agent 目录说明](agent/README.md)、[规划图](agent/planning/runtime/agent_loop.py)、[审核工作流](agent/chat/review/workflow.py) 和 [工具目录](agent/tools/catalog.py) 开始阅读。仓库还包含独立的小红书文本与图片搜索接口，见 [接口实现](service/api/xiaohongshu.py)；它不是上述规划主链路的必要步骤。

## API 与验证

计划路径以下均以 `/api/plans/{plan_id}` 为前缀。往返交通通过
`POST /planning/transport-options/refresh` 和 `POST /planning/transport-options/select`
分别刷新候选及保存选择。审核使用 `POST /review/changes` 批量保存，
`POST /review/recalculate` 重算（`scope` 为 `routes` 或 `intercity_transport`），
`POST /review/optimize` 优化，以及 `POST /review/confirm` 确认。
已确认行程通过 `POST /purchases` 登记购买信息。
原同步动作路径继续兼容，攻略生成统一通过 `POST /generation` 提交任务。

主要入口包括 `GET /api/health`、`GET /api/models`、计划列表与详情、`POST /api/plans/{plan_id}/generation`、生成状态查询和 WebSocket 进度、规划操作、审核助手、行程单及本机运行日志。具体请求结构和约束以 [API 实现](service/api/server.py) 为准。

```powershell
# 安装开发依赖并运行后端测试（pytest 也能运行现有 unittest 用例）
uv sync --group dev
uv run python -m pytest

# 原有 unittest 入口仍可使用
uv run python -m unittest discover -s tests -v

# 前端逻辑测试与生产构建
cd frontend
node --test tests/*.test.js src/*.test.js
npm run build
```

后端用例位于 `tests/test_*.py`，pytest 只自动收集 `tests/`。常用选择方式：

```powershell
uv run python -m pytest tests/test_itinerary_schedule.py -v  # 单个模块
uv run python -m pytest -k "budget or schedule"              # 按名称筛选
uv run python -m pytest --continue-on-collection-errors      # 收集出错时继续执行其他用例
```

| 测试范围 | 代表文件 | 验证内容 |
| --- | --- | --- |
| 旅行规则 | `test_itinerary_schedule.py`、`test_budget_reporting.py` | 排程边界与已知、未知费用 |
| 规划与任务 | `test_guided_graph.py`、`test_guide_generation.py`、`test_planning_failover.py` | 编排、检查点和 Worker 接手 |
| 审核与接口 | `test_review_interaction.py`、`test_guided_api.py` | 审核交互和 HTTP 契约 |
| 外部边界 | `test_amap.py`、`test_model_client.py`、`test_mcp_contract.py` | 地图、模型与工具契约及失败处理 |

多数后端用例使用替身；部分 MySQL 用例仅在指定隔离数据库环境变量时启用，默认跳过。不要将这些变量指向生产库。`tests/travel_e2e.py` 等浏览器脚本不是 pytest 自动收集的用例，需要按照验证说明单独运行。

候选存储验收使用本机隔离实例。设置 `TRAVEL_STORAGE_TEST_MYSQL_PORT`、可选的 `TRAVEL_STORAGE_TEST_MYSQL_USER` 和 `TRAVEL_STORAGE_TEST_MYSQL_PASSWORD`，并设置 `TRAVEL_STORAGE_TEST_REDIS_URL`。然后运行 `uv run python -m pytest tests/test_xhs_candidate_storage.py -q`。测试会创建并删除随机命名的测试库。

自动攻略餐前阶段可运行 `uv run python -m pytest tests/test_xhs_pre_meal.py -q` 验收。用例通过小红书、高德和模型的录制回放运行到 `xhs_pre_meal_route_audit`，并检查火车与飞机的场站缓冲、酒店存取行李、营业时间、备选池和审核餐窗。正式生成任务会继续进入排餐阶段，完整图执行成功后才写入待审核计划。

自动攻略按午餐、晚餐顺序安排正餐。午餐插入后重算当天后续节点，再从新时间轴挑选晚餐锚点。阶段 3 可运行 `uv run python -m pytest tests/test_xhs_dining_photos.py -q` 验收，设置 `TRAVEL_STORAGE_TEST_REDIS_URL` 后也会执行多消费者测试。

自动计划提交后，同一个生成 Worker 会在后台补图。审核页优先显示本地实景图，未就绪时显示持久化的高德图片或占位图。补图队列和独立搜图接口共用 30 秒冷却，Cookie 风控会临时暂停搜图。图片文件写入 `data/photo_cache/`，API 与 Worker 分开运行时需要共享该目录；多实例必须接入同一 Redis 命名空间。

仓库仍有历史回归失败，涉及部分手动攻略旧断言和审核模块依赖边界。相关记录见 [项目问题与解决笔记](docs/项目问题与解决笔记.md)。定向回归的结果只覆盖对应测试范围。

浏览器端到端场景见 [frontend/tests](frontend/tests/) 和 [旅行规划验证说明](.agents/skills/verify-travel-planner/SKILL.md)。单元测试和替身不能代替 MySQL、模型供应商及高德的真实服务联调；真实服务测试的范围和限制见 [测试报告](docs/台湾行程真实API测试报告-2026-11-20.md)。
