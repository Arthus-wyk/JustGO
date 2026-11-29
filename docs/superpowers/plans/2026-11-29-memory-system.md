# 短期工作记忆与长期偏好记忆开发计划

> 分任务实施并逐项验收。本次仅落盘实施计划，不改动业务代码；后续编码完成后需按 `REVIEW.md` 进行独立只读审查，提交与发布须另有授权。

## 目标与架构总览

为 Travel Planner 构建分层记忆系统，打通“极简短期工作记忆 + 异步长期偏好沉淀 + 手动修改留痕”，同时严守本项目的 MySQL 唯一事实源、版本指纹并发锁、隐私脱敏与离线回放隔离规范：

1. **短期记忆（工作记忆）**：直连 MySQL 读取最新 `travel_plans` 主键快照（**不使用 Redis 缓存行程**），仅投影极简白名单字段，作为独立 `system` 消息注入 Review Agent（不破坏静态 `PARENT_PROMPT` 的 Prefix Cache），单轮保存新版本后同步刷新。
2. **长期记忆（显式对话偏好）**：在 Review 对话**持久化落库之后**执行优化后的规则门禁 → 写入 MySQL Outbox 异步任务表（按 `message_id` 幂等）→ 独立后台 Worker 使用 `.env` 专用抽取模型按严格白名单 Schema 提取 → 过滤 `is_temporary=true` 与 `confidence < 80` → **所有筛选通过的记忆强制进入去重流水线**（无哈希碰撞，OpenAI/Ollama 兼容 Embedding 计算同场景余弦相似度，阈值 `0.9`；全部 `< 0.9` 则 `ADD`，存在 `>= 0.9` 则由去重 LLM 判定 `NOOP / UPDATE / ADD`）→ 通过 **MySQL 行锁 + 乐观版本号** 保证同用户同场景严格串行写入。
3. **场景隔离**：完全由程序根据当前行程的 **旅行人数 × 出行天数 × 单/多酒店策略** 确定性生成，禁止 LLM 自由分类。
4. **手动修改存档（面向后续隐式偏好）**：旁路记录审核页与助手的所有行程修改及撤回标记，当前阶段只存不提偏好，为后续隐式行为记忆预留原始数据。

---

## 核心设计口径

### 1. 极简短期工作记忆（控制上下文体积）

每次从 MySQL 直读 `travel_plans` 后，通过纯函数 `build_working_memory(plan, *, rewritten_plan, already_saved)` 仅投影以下白名单字段（单次行程典型体积约 200～500 tokens，较原完整计划 JSON 压缩 95% 以上）：

```json
{
  "plan_version": "<64-hex>",
  "stage": "review",
  "can_edit": true,
  "trip": {
    "destination": "杭州",
    "days": 3,
    "travelers": 2,
    "pace": "moderate",
    "hotel_mode": "single",
    "budget": 5000
  },
  "days": [
    {
      "day": 1,
      "items": [
        {"item_id": "item_1", "title": "西湖", "category": "attraction", "time": "09:30"}
      ]
    }
  ],
  "pending_items": [
    {"item_id": "item_9", "title": "雷峰塔", "category": "attraction"}
  ],
  "already_saved": []
}
```

- **显式剔除（绝不进入工作记忆）**：`visit_tips`、`notes`、`guide_text`、`routes`、`route_options`、`legs`、`place` 坐标/营业原文/照片、`recommendations`、`budget_items`、`audit` 全量详情。需要某天或某地详情时，由 Review Agent 按需调用现有只读工具查询。
- **注入方式**：`messages[0]` 保持静态 `PARENT_PROMPT` 不变；工作记忆与 `rewritten_plan` 放在独立 `system` 消息中。若同一轮 `apply_review_changes` 提交成功，立即按新落盘快照刷新该消息。
- **超长保护**：对极端长行程（如 > 14 天或 > 120 项）做上限截断并附带 `"truncated": true`，防止撑爆上下文窗口。

### 2. 确定性场景隔离规则（不用 LLM 生成）

由纯函数 `derive_scenario(plan)` 从行程确定性字段计算：

| 维度 | 计算规则 | 枚举值 |
| --- | --- | --- |
| `party_tier`（人数） | `travelers == 1` → `solo`；`== 2` → `pair`；`>= 3` → `group` | `solo` \| `pair` \| `group` |
| `duration_tier`（天数） | `trip_days <= 2` → `short`；`3 <= trip_days <= 5` → `medium`；`>= 6` → `long` | `short` \| `medium` \| `long` |
| `hotel_mode`（住宿） | 优先取 `planning.get("hotel_strategy")`（`single`/`multi`）；缺失时按 `len(selected_hotel) > 1` 判 `multi`，否则 `single` | `single` \| `multi` |

- 组合场景键：`scenario_key = f"{party_tier}:{duration_tier}:{hotel_mode}"`（例如 `group:medium:single`）。
- 三维独立列与 `scenario_key` 同步入库，长期记忆检索、去重和写入串行锁均严格按 `(actor_id, scenario_key)` 隔离。

### 3. 优化后的规则门禁（在对话落库后触发）

`should_extract_memory(query: str) -> tuple[bool, str]` 三段式判定：

1. **长度与噪音过滤**：去除空白与标点后长度 `< 6`，或仅命中纯确认/纯指令（`好的/收到/确认/取消/撤回/重算路线/优化路线`）→ 拒绝。
2. **偏好/忌口/习惯触发词（命中任一组进入第 3 步）**：
   - 显式记忆：`记住`、`记下来`、`以后都`、`下次也`、`一直都`、`默认`、`长期`、`以后按`
   - 正向偏好：`我喜欢`、`我偏向`、`更喜欢`、`偏爱`、`更倾向`、`我习惯`、`平时都`、`通常都`、`优先选`
   - 否定/忌口/禁忌：`不吃`、`不爱吃`、`忌口`、`过敏`、`不能吃`、`讨厌`、`不喜欢`、`别安排`、`不要安排`、`不想去`、`晕车`、`恐高`、`不坐`
   - 作息与体能：`起不来`、`不想早起`、`晚点出发`、`走不了`、`走不动`、`懒得走`、`别太赶`、`慢一点`、`紧凑一点`、`多待一会`、`逛得久`
   - 交通/住宿/预算：`直接打车`、`宁愿打车`、`不想换酒店`、`少换酒店`、`住好一点`、`性价比`、`经济实惠`、`别太贵`
3. **精准排除纯假设问句（不误杀条件偏好）**：
   - 仅当包含 `假设/假如/如果/要是` **且** 为试探问句（以 `? / ？ / 吗 / 怎么样 / 会怎样 / 怎么办 / 省多久` 结尾）**且** 不含强个人偏好词（`记住/以后/平时/习惯/偏向/过敏/忌口`）时拒绝；
   - 条件型稳定偏好（如“我偏向如果步行超过 15 分钟就打车”）放行给抽取模型判定 `is_temporary`。

### 4. 严格白名单 Schema（Pydantic V2 + JSON Schema 双重校验）

**固定 7 类 `category` 白名单（拒绝模型自由发挥）**：

| `category` 枚举值 | 涵盖范围 |
| --- | --- |
| `dietary_restriction` | 饮食忌口、过敏、宗教饮食限制 |
| `dining_preference` | 餐饮口味、风格、排队容忍度、餐厅档次 |
| `pace_and_schedule` | 作息习惯与每日节奏（早晚起、快慢节奏） |
| `local_transport` | 市内出行方式、步行上限、晕车等交通偏好 |
| `lodging_preference` | 住宿位置、安静度、星级/性价比、换酒店态度 |
| `attraction_preference` | 景点类型偏好与避雷项（博物馆、古建、避商场等） |
| `budget_and_accessibility` | 预算倾向、老人/儿童/无障碍等体能与特殊约束 |

- **抽取输出契约**：`{"memories": [...]}`（`additionalProperties: false`，`maxItems: 5`），每项必填且强类型校验：
  - `category`: 上述 7 枚举之一
  - `content`: 字符串，长度 `4..120`，抽取提示词明令拒收系统指令绕过与 PII（手机号、身份证、住址、密码）
  - `is_temporary`: 严格 `bool`
  - `confidence`: 严格 `int`（`0..100`）
- **后置筛选与不可跳过约束**：过滤 `is_temporary is True` 或 `confidence < 80`；**剩余每一条必须依次经过 Embedding 向量检索与去重裁决，严禁任何路径跳过直接入库**。

### 5. 向量去重与 LLM 裁决（无哈希碰撞，阈值 `0.9`）

1. 对每条通过筛选的 `candidate.content` 调用统一 Embedding 客户端计算向量并 L2 归一化。
2. 查询同 `(actor_id, scenario_key)` 下 `status='active'` 且 `embedding_model`、`embedding_dim` 一致的记忆向量，计算余弦相似度，筛出 `similarity >= MEMORY_SIMILARITY_THRESHOLD`（默认 `0.9`）的已有记忆，按相似度降序取 Top-5。
3. **固定决策分支**：
   - 无 `>= 0.9` 命中 → 决策 `ADD`；
   - 存在 `>= 0.9` 命中 → 调用专用去重 LLM，严格按 Schema 返回 `decision ∈ {"NOOP", "UPDATE", "ADD"}`、`target_memory_id`（`UPDATE` 时必须属于候选 Top-5）、`merged_content`：
     - `NOOP`：不新增，仅更新命中记忆的 `last_seen_at` 与 `seen_count`；
     - `UPDATE`：更新目标记忆的 `content`、`confidence` 并**重算更新其 `embedding_json`**；
     - `ADD`：新增一条活跃记忆。

### 6. MySQL 行锁 + 乐观锁并发串行控制（无 Redis 分布式锁）

1. **任务领取串行**：Worker 通过 MySQL `SELECT ... FOR UPDATE SKIP LOCKED` 领取 `memory_extraction_jobs`，并确保同一 `(actor_id, scenario_key)` 最多只有 1 条未过期租约的 `running` 任务。
2. **锁外执行耗时 I/O**：短读事务读取 `memory_scope_versions.version`（记为 `base_version`）和该作用域活跃记忆列表后立刻释放事务，在锁外完成 LLM 抽取、Embedding 和 LLM 去重。
3. **短事务提交（行锁 + 乐观锁双校验）**：
   - `SELECT version FROM memory_scope_versions WHERE actor_id=%s AND scenario_key=%s FOR UPDATE`；
   - 比对 `current_version == base_version`（若为 `UPDATE` 同时校验目标记录 `row_version` 未变）；
   - 一致则写入变更并递增 `version = version + 1`，标记任务 `completed`；
   - 冲突则回滚，基于最新快照重试去重提交（最多 3 次），超过上限标记任务 `failed` 留待排查。

---

## 环境配置清单（`.env.example`）

| 环境变量 | 默认值与说明 |
| --- | --- |
| `TRAVEL_MEMORY_ENABLED` | `0`，总开关（设为 `1` 启用长期记忆入队、Worker 提取与手动修改存档） |
| `MEMORY_LLM_PROVIDER` | `siliconflow`（支持 `siliconflow` / `openai` / `ollama`） |
| `MEMORY_LLM_BASE_URL` | 空（回退对应供应商地址） |
| `MEMORY_LLM_API_KEY` | 空，不提交真实密钥 |
| `MEMORY_LLM_MODEL` | 专用轻量抽取与去重模型名 |
| `MEMORY_LLM_TIMEOUT_SECONDS` | `20` |
| `MEMORY_EMBEDDING_PROVIDER` | `openai`（支持 `openai` / `siliconflow` / `ollama`） |
| `MEMORY_EMBEDDING_BASE_URL` | OpenAI 兼容示例 `https://api.siliconflow.cn/v1`；Ollama 示例 `http://127.0.0.1:11434` |
| `MEMORY_EMBEDDING_API_KEY` | OpenAI 兼容远程服务必填；本地 Ollama 可留空 |
| `MEMORY_EMBEDDING_MODEL` | Embedding 模型名（如 `BAAI/bge-m3` 或 `nomic-embed-text`） |
| `MEMORY_EMBEDDING_TIMEOUT_SECONDS` | `15` |
| `MEMORY_SIMILARITY_THRESHOLD` | `0.9` |

---

## MySQL 表结构设计（`service/storage/memory.py`）

沿用仓库 `InnoDB` + `utf8mb4_bin` / `VARBINARY` 精确键与按需建表校验范式，新增 4 张表：

1. **`user_long_term_memories`**
   - 列：`memory_id CHAR(32) PK`、`actor_id VARBINARY(512)`、`scenario_key VARCHAR(64)`、`party_tier VARCHAR(16)`、`duration_tier VARCHAR(16)`、`hotel_mode VARCHAR(16)`、`category VARCHAR(64)`、`content VARCHAR(255)`、`confidence TINYINT UNSIGNED`、`embedding_model VARCHAR(128)`、`embedding_dim SMALLINT UNSIGNED`、`embedding_json LONGTEXT`、`source_plan_id VARBINARY(764)`、`source_message_id VARBINARY(128)`、`seen_count INT UNSIGNED DEFAULT 1`、`status VARCHAR(16) DEFAULT 'active'`、`row_version BIGINT UNSIGNED DEFAULT 1`、`last_seen_at DATETIME(6)`、`created_at DATETIME(6)`、`updated_at DATETIME(6)`
   - 索引：`idx_memory_scope_active (actor_id, scenario_key, status, category)`
2. **`memory_scope_versions`**
   - 列：`actor_id VARBINARY(512)`、`scenario_key VARCHAR(64)`、`version BIGINT UNSIGNED NOT NULL DEFAULT 0`、`updated_at DATETIME(6)`
   - 主键：`PRIMARY KEY (actor_id, scenario_key)`
3. **`memory_extraction_jobs`**
   - 列：`job_id CHAR(32) PK`、`actor_id VARBINARY(512)`、`plan_id VARBINARY(764)`、`conversation_id VARBINARY(128)`、`message_id VARBINARY(128)`、`scenario_key VARCHAR(64)`、`payload_json LONGTEXT`、`status VARCHAR(16)`（`queued/running/completed/failed`）、`lease_token VARBINARY(32)`、`lease_expires_at DATETIME(6)`、`attempts TINYINT UNSIGNED DEFAULT 0`、`last_error TEXT NULL`、`created_at DATETIME(6)`、`updated_at DATETIME(6)`
   - 唯一键：`uq_memory_job_msg (actor_id, plan_id, conversation_id, message_id)`
   - 索引：`idx_memory_job_claim (status, lease_expires_at, created_at)`、`idx_memory_job_scope (actor_id, scenario_key, status)`
4. **`plan_manual_edit_logs`**
   - 列：`event_id CHAR(32) PK`、`actor_id VARBINARY(512)`、`plan_id VARBINARY(764)`、`source VARCHAR(32)`（`review_ui/review_assistant/review_undo`）、`action VARCHAR(64)`、`base_version CHAR(64)`、`new_version CHAR(64)`、`commit_ref VARCHAR(64) NULL`、`scenario_key VARCHAR(64)`、`operations_json LONGTEXT`、`diff_json LONGTEXT`、`undone TINYINT(1) DEFAULT 0`、`created_at DATETIME(6)`
   - 索引：`idx_manual_edit_plan (plan_id, created_at)`、`idx_manual_edit_commit (actor_id, commit_ref)`

---

## 分阶段实施任务清单

### 任务 1 · 基础设施与配置（模型、Embedding、回放钩子与存储）

修改 `.env.example`、`service/utils/replay_hooks.py`；新增 `service/utils/embedding_client.py`、`service/storage/memory.py`、`evals/memory_store.py`、`tests/test_memory_storage.py`、`tests/test_embedding_client.py`。

- [ ] 实现 `service/utils/embedding_client.py`：
  - OpenAI 兼容分支：`POST {base_url}/embeddings`（`{"model": ..., "input": [...]}`），按 `index` 排序提取向量；
  - Ollama 兼容分支：`POST {base_url}/api/embed`（`{"model": ..., "input": [...]}`），解析 `embeddings`，旧版 Ollama 404 时兼容回退 `/api/embeddings`；
  - 严格校验返回向量非空、全部元素为有限浮点数并执行 L2 归一化；接入 `replay_hooks.memory_interceptor`。
- [ ] 实现 `service/storage/memory.py`：完成 4 张 InnoDB 表的按需创建与列校验、任务入队（幂等忽略重复 `message_id`）、按 `(actor_id, scenario_key)` 排他租约领取、带行锁 + 乐观版本号的原子提交（`ADD / UPDATE / NOOP`）与 `plan_manual_edit_logs` 写入/撤回标记。
- [ ] 实现 `evals/memory_store.py`（`OfflineMemoryStore`）并在 `service/utils/replay_hooks.py` 新增 `memory_interceptor`，确保既有离线回放零外部调用、零回归。
- [ ] 单测覆盖：OpenAI/Ollama 协议解析与错误分类、向量归一化与维度校验、MySQL 乐观锁冲突检测与行锁串行性、重复 `message_id` 幂等拦截。

### 任务 2 · 核心领域逻辑（精简工作记忆、规则门禁、场景隔离与严格 Schema）

新增 `service/travel/memory.py`、`service/travel/plan_diff.py`、`tests/test_memory_rules.py`。

- [ ] 实现 `build_working_memory(plan, *, already_saved)`：严格白名单裁剪极简工作记忆并做超长截断，单元测试断言不包含 `visit_tips`、`notes`、`guide_text`、`routes`、`legs` 及经纬度等冗余字段。
- [ ] 实现 `derive_scenario(plan)`：覆盖单人/双人/多人、短途/中途/长途、单酒店/多酒店（含手动模式回退判定）全部组合边界。
- [ ] 实现 `should_extract_memory(query)`：覆盖长度阈值、5 组触发词（正向 + 忌口/否定/体能/习惯）、纯假设问句拒绝与条件型偏好放行。
- [ ] 定义严格 Pydantic V2 与 JSON Schema 契约（7 类 `category` 白名单、`is_temporary`、`confidence`、`additionalProperties: false`）以及去重决策契约（`NOOP / UPDATE / ADD` + `target_memory_id` 合法性校验）。
- [ ] 实现轻量 `compute_manual_edit_diff(before_plan, after_plan, action, operations)`，用于 `plan_manual_edit_logs` 留痕。
- [ ] 单测覆盖：非法 `category` / 多余字段 / 非法 `confidence` 全部拒绝；`is_temporary=True` 与 `confidence < 80` 全部过滤；余弦相似度 `< 0.9` 与 `>= 0.9` 分流逻辑。

### 任务 3 · 接入 Review 短期记忆刷新、落库后入队与手动修改留痕

修改 `agent/chat/review/workflow.py`、`service/travel/review.py`、`service/storage/review_undo.py`、`tests/test_review_interaction.py`（及新增 `tests/test_memory_hooks.py`）。

- [ ] 在 `workflow.py` 中用 `build_working_memory` 替换当前 `_parent_context` 的行程裁剪片段，直连 MySQL 读取最新计划；保持 `PARENT_PROMPT` 静态置顶，本轮提交成功后立即刷新动态工作记忆消息。
- [ ] 在 `workflow.py._message()` 执行 `self._store.complete(...)` **之后**调用规则门禁；当 `TRAVEL_MEMORY_ENABLED=1` 且门禁通过时，携带脱敏对话历史与 `scenario_key` 幂等写入 `memory_extraction_jobs`（写队列失败仅记录告警，绝不阻塞或弄失败用户的审核回复）。
- [ ] 在 `service/travel/review.py`（`save_review_action` 与 `commit_review_changes`）成功后旁路记录 `plan_manual_edit_logs`；在 `service/storage/review_undo.py`（`undo`）成功后更新对应 `commit_ref` 的 `undone=1`。此步骤仅存档，不触发偏好提取。
- [ ] 回归测试验证：开关关闭时与原行为完全一致；409 版本冲突、取消请求和重复 `message_id` 不会重复入队；`evals/` 黄金磁带回放全绿。

### 任务 4 · 长期记忆异步 Worker（抽取 + 0.9 向量去重 + 乐观锁落盘）

新增 `service/travel/memory_worker.py`、`tests/test_memory_worker.py`。

- [ ] 实现专用抽取模型客户端（读取 `MEMORY_LLM_*`，复用现有结构化输出校验与超时/重试控制，接入 `replay_hooks`）。
- [ ] 实现 `process_one_memory_job(store, llm_client, embedding_client)` 固定流水线：
  1. 领取任务（同 `(actor_id, scenario_key)` 租约排他）；
  2. 读 `base_version` 与同作用域活跃记忆快照后结束读事务；
  3. 锁外调用抽取 LLM → 严格 Schema 校验 → 过滤 `is_temporary=True` 和 `confidence < 80`；
  4. 对每条保留项强制执行：Embedding 向量化 → 与同作用域活跃记忆计算余弦相似度 → `< 0.9` 判 `ADD`，`>= 0.9` 调去重 LLM 判 `NOOP / UPDATE / ADD`（`UPDATE` 重算新向量）；
  5. 短事务行锁校验 `memory_scope_versions.version == base_version`（及目标 `row_version`）并原子提交；遇并发冲突自动基于最新快照重试去重（最多 3 次）。
- [ ] 提供独立运行入口 `uv run python -m service.travel.memory_worker`（支持优雅退出与租约续期/超时回收，并可选复用 Redis 唤醒信号，无 Redis 唤醒时自动低频轮询 MySQL）。
- [ ] 单测 + 隔离 MySQL 并发集成测试：覆盖 `NOOP` / `UPDATE`（验证向量同步更新）/ `ADD`、两并发 Worker 竞争同一 `(actor_id, scenario_key)` 场景下的串行化与乐观锁重试、Embedding 模型切换时维度不匹配的安全隔离。

---

## 验收标准与回滚策略

- **验收标准**：
  1. 短期记忆直连 MySQL，单次工作记忆 JSON 精简且不含任何私人备注或路由明细，不破坏 `PARENT_PROMPT` 静态前缀；
  2. 规则门禁、确定性场景键、7 类白名单 Schema、`is_temporary` / `confidence < 80` 筛选、0.9 向量去重与 LLM 裁决均有确定性单测覆盖；
  3. 隔离 MySQL 并发测试证明同 `(actor_id, scenario_key)` 无重复写入、无丢失更新、无长事务锁表；
  4. 手动修改与撤回全部准确记入 `plan_manual_edit_logs` 且不触发偏好提取；
  5. `uv run python -m pytest` 新增用例全绿，既有 `evals/` 离线回放无漂移。
- **回滚策略**：将 `TRAVEL_MEMORY_ENABLED` 置为 `0` 并停止 `memory_worker` 即可完全关闭长期记忆与手动编辑存档写入；新增 4 张表为增量表，不影响现有 `travel_plans` 与 `review_conversations` 业务运行。
