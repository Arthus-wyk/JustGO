# 05 · 生成后 Redis 30s 异步补图与防盗链图片代理

## 修改方向

将小红书景点搜图彻底移出主生成关键路径，改为**所有计划生成落库完成后推入必开 Redis 消息队列，由 `generation_worker` 内置守护线程按每 `30` 秒一次慢速拉取并预取字节落盘**。图片防盗链与时效签名处理直接复用 `service/xhs_service.py` 的服务端代理预取方案，**不做图文相关性核对**。

- **两阶段图片供给与兜底优先级**：
  1. **生成期间零小红书搜图开销**：[04](04-node-search-places.md) 高德 2.0 定位时已顺带获取并持久化高德 POI `photos` URL。计划刚生成进入审核页时，未完成小红书补图的景点直接展示高德持久化图片（高德无图则由 `PlacePhoto.jsx` 显示分类占位图）；
  2. **入队规则**：`commit_result` 成功后，按「已排入日程的景点优先、备选池景点次之」将尚未拥有未过期小红书落盘图的景点（`poi_id` + 规范城市 + 景点名）推入 Redis 队列，并用 Redis Set 对在途 `poi_id` 去重；
  3. **读取优先级**：`/api/maps/place-photos/{poi_id}` 优先检查该 `poi_id` 是否已有未过期的小红书本地落盘图片字节缓存，命中则直接输出字节流；未命中则回退已持久化的高德图片，再无则返回 `404` 触发前端占位图。
- **`generation_worker` 后台守护线程 + `30s` 全局锁**：
  - 在 `service/travel/generation_worker.py` 启动时拉起一个轻量后台守护线程消费 Redis 补图队列，无需额外部署新进程；
  - 每次消费前先尝试获取 Redis 全局节流锁（如 `SET travel:xhs:photo_cooldown 1 NX EX 30`），保证即使启动多个 Worker 实例，全系统请求小红书搜图严格满足**每间隔 `30` 秒至多 1 次**；
  - 若检测到小红书 Cookie 未配置、过期或处于风控熔断状态，自动暂停队列消费并降级保留高德图片兜底，不报错阻断任何业务。
- **防盗链绕过与限时直链即时落盘（参考 `service/xhs_service.py`）**：
  - 按关键词检索最新笔记（`sort_type=1`）提取首图 URL，严格校验域名白名单（`.xiaohongshu.com`、`.xhscdn.com`）与最大体积（`10MB`）防止 SSRF；
  - 鉴于小红书 `sns-webpic-*` 直链带约 1 分钟时效签名且 `sns-img-*` 校验 `Referer`，守护线程在拿到直链瞬间附带小红书 `Referer` 与 `User-Agent` 下载图片二进制内容，原子写入 `data/photo_cache/`（含 `.img` 与 `.meta` Content-Type）并在 MySQL/Redis 记录映射状态；直链下载失败时自动重取一次。
- **独立小红书图片接口兼容**：`/api/xiaohongshu/search/images` 保持契约兼容，复用同一防盗链代理与录制回放拦截层。

## 验收

- 计划刚生成完打开审核页立即显示高德持久化图片或占位图，无小红书搜图阻塞；后台守护线程每隔 `30s` 完成一个景点落盘后，刷新或再次访问该 `poi_id` 自动切换为小红书实景图字节响应。
- 多 Worker 并发运行时，Redis `30s` 全局锁确保实际小红书搜图间隔不小于 `30` 秒，同一 `poi_id` 不重复抓取。
- 验证非白名单域名拦截、直链 403 重试、以及 Cookie 未配置/过期/风控时平滑降级高德图片或占位图。

涉及 `service/xhs_service.py`、`service/integrations/xiaohongshu.py`、`service/travel/generation_worker.py`、`service/api/server.py` 及 `frontend/src/PlacePhoto.jsx`。
