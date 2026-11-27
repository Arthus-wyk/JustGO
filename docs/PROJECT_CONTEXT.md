# Travel Planner 项目上下文

本文记录仓库当前可核实的开发信息，供维护者和 Agent 快速定位；具体行为以代码和测试为准。项目规则见 [AGENTS.md](../AGENTS.md) 和 [工程规范](ENGINEERING.md)。

长期演进目标与近期工程收口事项见 [项目路线图](code_artifact.md)。路线图中的规划不代表功能已经实现；实际进度以代码、测试和用户最新要求为准。

## 项目概览

Travel Planner 是旅行规划助手：用户输入行程需求和攻略，系统识别地点、查询地图、生成并审核日程，最后生成行程单。网页提供完整流程，MCP stdio 服务为兼容客户端提供旅行和地图工具。模型结果需要经过结构和业务校验，地点、路线与价格不能仅凭模型输出认定。

- 后端：Python 3.10+（`.python-version` 为 3.10）、FastAPI、LangGraph、Pydantic、MCP、MySQL；地图使用高德，图片识别使用 RapidOCR，路线优化使用 OR-Tools。依赖见 [pyproject.toml](../pyproject.toml)。
- 前端：React 19、Vite 7；依赖和脚本见 [package.json](../frontend/package.json)。Node 版本要求见 [README](../README.md)。
- 运行形态：本地开发时分别启动 API、生成 Worker 和前端；MCP 使用独立 stdio 入口。具体生产部署形态尚未在仓库中统一规定。

## 目录与调用边界

| 路径 | 职责 |
| --- | --- |
| `api_server.py`、`service/api/` | FastAPI 入口、HTTP / WebSocket 适配和请求日志。 |
| `frontend/src/` | 页面、交互与 API 调用；前端通过 HTTP / WebSocket 访问后端。 |
| `agent/planning/` | 规划状态、节点与 LangGraph 编排；图定义见 `runtime/agent_loop.py`。 |
| `agent/chat/review/` | 审核助手工作流、模型适配、工具及契约。 |
| `agent/tools/`、`service/mcp/`、`server.py` | 工具目录、执行与 MCP 服务；领域能力复用旅行服务。 |
| `service/travel/` | 攻略、路线、排程、审核、生成任务等旅行领域逻辑。`generation_worker.py` 独立领取并执行任务。 |
| `service/integrations/` | 高德等外部服务适配。 |
| `service/storage/`、`infrastructure/` | 计划、任务及检查点存储，数据库、仓储和外部客户端适配。 |
| `service/utils/`、`observability/` | 模型客户端、运行日志及可观测性支持。 |
| `tests/`、`frontend/tests/` | 后端回归、浏览器场景和前端逻辑测试。 |
| `docs/` | 项目规范、问题笔记与设计资料。 |

主要流程：网页 → FastAPI → 规划或审核工作流 → 旅行服务 → 地图、模型和存储。攻略生成由 API 创建任务，独立 Worker 领取后执行规划图；租约、续租和检查点涉及 `service/storage/planning_jobs.py` 和 `service/travel/generation_jobs.py`。审核对话历史与待续答状态由 `service/storage/review_conversations.py` 写入 MySQL。规划节点输出使用 `agent/planning/schemas/` 中的契约校验；审核契约见 `agent/chat/review/contracts.py`，HTTP 请求结构以 `service/api/server.py` 为准。

遵循 `AGENTS.md` 的分层约定：HTTP 和 UI 负责入口与展示，编排控制流程，旅行服务处理业务规则，外部服务和存储通过对应模块访问。生成目录和本地数据（如 `.venv/`、`frontend/node_modules/`、`frontend/dist/`、`data/`、`logs/`、`.uv-cache/`）不是源码；不要提交 `.env`、`frontend/.env.local` 或凭据。

## 开发命令

以下使用 PowerShell；除标明外，工作目录均为仓库根目录。需要 Python、uv、Node.js/npm 及可连接的 MySQL；实际模型和地图功能还需要相应服务配置。

| 用途 | 命令 / 说明 |
| --- | --- |
| 安装后端依赖 | `uv sync --group dev`；复制配置样例：`Copy-Item .env.example .env`。 |
| 启动 API | `uv run python api_server.py`，默认端口 8788。 |
| 启动生成 Worker | `uv run python -m service.travel.generation_worker`；需与 API 使用相同的数据库配置，至少启动一个才能处理生成任务。 |
| 启动前端 | 在 `frontend/` 执行 `npm ci`、`npm run dev`。 |
| 启动 MCP | `uv run python server.py`；它是供客户端启动的 stdio 服务。 |
| 后端测试 | `uv run python -m unittest discover -s tests -v`；也可使用 `uv run python -m pytest` 或指定测试文件。 |
| 前端逻辑测试 | 在 `frontend/` 执行 `node --test tests/*.test.js src/*.test.js`。 |
| 前端构建 | 在 `frontend/` 执行 `npm run build`。 |
| 浏览器主链路 | 修改相关流程时，按 [验证技能](../.agents/skills/verify-travel-planner/SKILL.md) 准备隔离环境并运行；不是普通单元测试的替代品。 |
| 格式 / 类型检查 | 当前 `pyproject.toml` 和 `frontend/package.json` 未定义统一的 lint、格式或类型检查脚本；按改动范围检查，不假设存在命令。 |
| 数据库初始化 / 迁移 | 存储代码按需建库建表并包含兼容处理；未发现统一的独立迁移命令。涉及 schema 变更须检查已有数据和兼容性。 |

更完整的安装、配置和启动步骤见 [README](../README.md)。该文件关于任务重启恢复的部分描述与 Worker 实现有冲突，排查时以代码及[项目问题笔记](项目问题与解决笔记.md)为准。

## 项目约定与配置

- Python 使用 `snake_case`、类使用 `PascalCase`；前端沿用现有组件与命名。公共接口和重要数据使用明确类型，边界处校验外部数据。
- HTTP 错误转换在 API 边界处理；工具及模型结果需保留明确的成功或失败信息。日志和追踪应关联请求、任务等标识，避免记录密钥和敏感内容。
- 后端回归沿用 unittest，前端逻辑沿用 Node 原生测试，关键浏览器流程使用 Playwright；外部模型、地图和数据库在单元测试中使用替身或隔离环境。
- 环境变量名称和示例见 [`.env.example`](../.env.example)；数据库通过 `TRAVEL_DB_HOST`、`TRAVEL_DB_PORT`、`TRAVEL_DB_USER`、`TRAVEL_DB_PASSWORD`、`TRAVEL_DB_NAME` 配置。前端使用 `VITE_API_BASE`、`VITE_AMAP_JS_KEY`、`VITE_AMAP_SECURITY_CODE` 或 `VITE_AMAP_SERVICE_HOST`。不要在文档中填写真实值。
- API 版本兼容和数据库迁移没有单独的统一政策文档；变更时检查调用方、已有数据和测试，不应假定可直接破坏兼容。
- 完成编码后按 [REVIEW.md](../REVIEW.md) 提交限定任务范围及验证证据，进行独立只读审查。生产发布、真实环境专属操作及对外发送信息须取得明确授权。

## 已知限制

- README 记录全量后端测试存在收集错误；[项目问题笔记](项目问题与解决笔记.md)还记录了其他历史失败。本次文档整理未重跑测试，不能据此判断当前全量结果。
- 单元测试中的替身不能证明真实 MySQL、高德或模型服务可用；相关改动应评估隔离数据库测试、浏览器主链路和真实服务 smoke。
- 可观测性接入仍有待验证事项；`.env.example` 默认关闭，状态和证据见项目问题笔记。日志和追踪可能涉及旅行信息，使用时注意保护数据。
