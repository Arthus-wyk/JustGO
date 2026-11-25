# POI Redis 缓存开发计划

> 分任务实施并逐项验收。项目规则要求独立只读审查，提交和发布需另有授权。

**目标**是在现有高德查询之前，为 POI 照片链接和已校验的 POI 基础详情增加可关闭的 Redis 读缓存，并通过对照实验判断两条路径各自是否提速。

**架构**采用旁路缓存。Redis 命中时返回已校验的数据，未命中时执行现有 MySQL → 高德逻辑，成功后尽力回填。Redis 故障时依旧由原查询决定响应和错误。技术栈沿用 Python、FastAPI、MySQL，新增 Python 客户端 `redis`（redis-py）。

**需求依据**是 2026-11-25 已确认的两类 POI 查询、环境配置和响应时间对照。第一版部署默认关闭。

## 范围和方案选择

| 方案 | 权衡 |
| --- | --- |
| 在照片链接和基础详情的读取边界缓存已校验结果 | **采用**。只覆盖两类调用，保留原有 MySQL 缓存、照片重定向和详情字段契约。 |
| 在通用高德适配器缓存原始响应 | 集中接入，但需要额外限制允许缓存的调用和字段，也更容易影响离线回放及其他地图请求。 |
| 用 Redis 替换 MySQL 地图缓存 | 可以去除一层缓存，但会改变故障回退和已有图片引用的读取语义，迁移范围更大。 |

照片入口为 `GET /api/maps/place-photos/{poi_id}`，后端经 `place_photo_url` 调用高德 `/v5/place/detail`。基础详情入口为 `lookup_review_place`，经 `/v3/place/detail` 取得并校验 `place_summary`，供审核选择地点使用。保留 HTTP 重定向、404、502、浏览器缓存头及详情字段和异常。搜索、路线、静态地图、任务队列和前端代码均在本次范围之外。

## 任务 1 · Redis 配置与访问

修改 `service/config.py`、`.env.example`、`pyproject.toml`、`uv.lock`。新增 `service/storage/poi_cache.py` 和 `tests/test_poi_cache.py`。

| 环境变量 | 初始值和用途 |
| --- | --- |
| `TRAVEL_POI_REDIS_ENABLED` | `0`，置为 `1` 启用 |
| `TRAVEL_POI_REDIS_URL` | 空，启用时配置连接 URL。本地示例 `redis://127.0.0.1:6379/0`，托管 TLS 使用 `rediss://` |
| `TRAVEL_POI_REDIS_PREFIX` | `travel-planner`，共享实例按环境配置不同前缀 |
| `TRAVEL_POI_REDIS_TIMEOUT_MS` | `50`，分别用作连接和读写超时，单次 Redis 操作关闭自动重试 |
| `TRAVEL_POI_PHOTO_TTL_SECONDS` | `3600`，照片链接的 Redis 最长驻留时间 |
| `TRAVEL_POI_DETAIL_TTL_SECONDS` | `86400`，基础详情的 Redis 最长驻留时间，另受原记录剩余有效期约束 |

- [ ] 先写配置与客户端测试。覆盖系统环境变量优先于 `.env`、默认关闭且不连接、启用但配置无效时跳过 Redis、连接失败时回退。诊断只记录分类，不写连接 URL、密钥或响应载荷。
- [ ] 用 `get_env_or_dotenv` 读取配置，按进程延迟创建有界连接池，关闭 Redis 时无需连接服务。选定与 Python 3.10 兼容的客户端版本并用 uv 生成锁文件，核对依赖差异。
- [ ] 提供 `read_poi_cache(kind, poi_id) -> (status, value)`，状态为 `bypass`、`hit`、`miss` 或 `error`，值为 `str | dict | None`。提供 `write_poi_cache(kind, poi_id, value, *, ttl_seconds) -> None`。键格式为 `<prefix>:poi:v1:<photo|detail>:<poi_id>`。使用 JSON，写入时原子设置 TTL。格式损坏的值作为可回填的 miss，连接或命令错误走 error 并跳过本次回填。Redis 写失败保留原查询结果。仅捕获 Redis 和缓存解码相关异常。
- [ ] 执行 `uv run python -m pytest tests/test_poi_cache.py -q`，确认默认关闭和故障降级用例通过。

## 任务 2 · 接入照片和详情

修改 `service/integrations/travel_amap.py`、`service/travel/map_planning.py` 和 `service/storage/travel_db.py`，扩展 `tests/test_poi_cache.py`。API 路由沿用现有调用。

- [ ] 先写回归用例。照片命中时不调用旧查询，空照片或非法链接不写 Redis，MySQL 过期照片仍能按现有规则返回。详情命中时返回原有字段，错误 POI ID、非法坐标、空名称和缺字段的缓存值回退原查询。覆盖 Redis 超时、坏 JSON、写入失败、键隔离、原查询错误及两个并发冷读。
- [ ] 在 `place_photo_url` 优先读取照片键，命中时校验 URL。未命中继续执行原有进程内锁及 `keep_cached=True` 逻辑，仅将匹配 POI ID 的有效 HTTPS 链接回填。Redis 到期后重新执行原查询，已有 MySQL 照片容错语义继续适用。
- [ ] 在 `lookup_review_place` 优先读取详情键。复用当前地点校验，保留完整的 `place_summary` 字段与返回类型。给 `request_amap` 增加可选的过期元数据回调 `on_cache_lifetime: Callable[[float], None] | None`，传入以 `monotonic()` 表示的保守过期时刻。MySQL 命中时，从读取 payload 的同一行按数据库 UTC 时钟算出剩余秒数，按查询开始时的本地单调时钟折算。高德成功并写入 MySQL 时，以写库开始时的单调时钟加该次 MySQL 写入 TTL 折算。Redis 回填取配置 TTL 与来源剩余有效期的较小值，向下取整。来源过期时间未知或剩余不足一秒时跳过回填。旧调用沿用原读缓存接口和返回形状。
- [ ] 录制和回放模式全程绕过新增 Redis 读写，保留现有高德调用序列。写回归测试确认 Redis 中即使存在有效值，回放依旧由 fixture 决定。
- [ ] 执行 `uv run python -m pytest tests/test_poi_cache.py tests/test_amap.py tests/test_replay_hooks.py tests/test_replay_planning.py tests/test_map_review.py -q`。再用隔离 Redis 与 MySQL 验证键实际过期、断连与恢复，检查照片 HTTP 状态和 `Location`、详情字段一致。业务请求日志不添加 POI ID、照片链接或完整详情作为指标标签。

## 任务 3 · 与原查询做性能对照

新增 `tests/benchmark_poi_cache.py`，作为显式运行的性能脚本。更新 `README.md` 的配置和复测说明。

- [ ] 脚本以隔离的真实 Redis 和 MySQL 为后端，用同一批固定 POI 数据预填现有 MySQL 缓存。用测试替身阻止高德外呼并记录触发次数，避免网络波动、费用或真实数据干扰。禁止清空整个 Redis 实例，冷测使用各轮独立前缀。
- [ ] 分别测**原路径**（Redis 关闭、MySQL 已热）、**Redis 热命中**（先预热再计时）、**Redis 冷 miss**（MySQL 同样已热，逐键只测首读）和**Redis 不可用**（用可控连接故障验证回退）。照片通过 HTTP 测到 302，关闭客户端缓存并禁止跟随重定向。详情直接测 `lookup_review_place`，将该结果标为查询耗时。各自使用相同请求顺序和并发度，分别以并发 1 与 8 重复三轮，每轮每路径至少 200 次请求。
- [ ] 计划命令为 `uv run python tests/benchmark_poi_cache.py --samples 200 --rounds 3 --concurrency 1 8`。每轮记录 P50、P95、错误数、Redis 命中率、MySQL 缓存读取次数、高德调用次数及结果等价性，注明 Redis/MySQL 与应用的部署位置。性能脚本需提供隔离配置检查和 `--help`。
- [ ] **判断是否提速**。分别报告两条路径的 `(原路径 P95 - Redis P95) / 原路径 P95` 与绝对毫秒差。首轮启用门槛采用建议值，各并发度三轮中至少两轮热命中 P95 降幅达到 10%，并且缓存命中避免 MySQL 读取、响应等价、错误率没有上升。单独披露冷读和断连代价。若只有热命中改善，用实测命中率和混合流量复测整体 P95。无代表性流量或收益不足时，保留默认关闭。
- [ ] README 说明环境变量、隔离复测、如何解释结果及如何关闭开关回滚。完成后审查 diff，运行 `git diff --check` 并按 `REVIEW.md` 准备独立审查证据。

## 风险和回滚

- 照片 URL 的实际可用期取决于上游，Redis TTL 只约束缓存驻留时间。详情的 Redis 有效期受 MySQL 来源记录约束，同时沿用已有高德数据校验。
- 超时值和 TTL 是实施初值。发布前结合 Redis 与应用的网络位置及冷读、断连实测评估。通过 `TRAVEL_POI_REDIS_ENABLED=0` 并重启应用回退，无需清理 MySQL 或迁移业务数据。
- 依赖接口参考 [redis-py 连接参数](https://redis.readthedocs.io/en/stable/connections.html)。本计划尚无压测结果。
