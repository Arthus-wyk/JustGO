"""
请求作用域证据账本 (Evidence Ledger)

【核心职责】
本文件是行程审核智能助手落实「无证据不交付 (Evidence-First)」核心架构原则的物理载体。
在大语言模型（LLM）对话过程中，模型容易产生幻觉（编造不存在的地点、虚构营业时间、编造预算费用或捏造 ID）。
为了杜绝这一风险，系统设计了内存级请求隔离证据账本 (EvidenceLedger)：
1. 真实性锚定：只有经过程序自身从数据库中读取的真实行程数据，或者经地图 API 真实检索且核验通过的 POI，才有资格登记入账；
2. 权限与多租户隔离：每一个账本实例都绑定唯一的 ReviewScope（包含操作者、行程、会话、Run 及版本指纹），严格防止越权与串标；
3. 模型引用校验：模型在最终回复时只能提交账本内登记过的引用 ID（如 day:1, budget, pl_xxx），交由守卫层从账本置换真实数据。

【上下游依赖】
- 上游调用方：
  - 工作流中枢 (workflow.py)：每个新 Run 均实例化独立的账本对象，贯穿父子 Agent 生命周期；
  - 私有读取工具 (tools.py)：将从数据库加载的日程、预算、审核报告、脱敏详情写入账本；
  - 地图检索服务 (search.py)：将高德地图真实检索并测算过步行时长的候选登记入账；
  - 交付与安全守卫 (guards.py / delivery.py)：依据账本数据核实模型交付的引用有效性，组装最终渲染卡片。
- 下游依赖：
  - 数据契约 (agent.chat.review.contracts.ViewerPlaceDetail)
"""

from dataclasses import dataclass, replace

from agent.chat.review.contracts import ViewerPlaceDetail


@dataclass(frozen=True, slots=True)
class ReviewScope:
    """
    行程审核安全边界五元组作用域。

    【业务意图】
    为了防止分布式或多会话环境下的越权访问、会话串扰及并发修改导致的脏读脏写，
    通过 frozen=True 和 slots=True 构造不可变的强隔离范围标识：
    - actor_id: 当前发起请求的用户身份唯一标识；
    - plan_id: 正在被审核的目标行程唯一标识；
    - conversation_id: 当前关联的前端聊天会话 ID；
    - run_id: 对应当前轮次单次端到端推理过程的唯一追踪 ID；
    - plan_version: 当前操作基于的行程 64 位 SHA-256 快照版本指纹。
    """
    actor_id: str
    plan_id: str
    conversation_id: str
    run_id: str
    plan_version: str


class EvidenceLedger:
    """
    请求生命周期内的私有证据账本。

    【实现细节与状态说明】
    - _details: 缓存经过授权的地点私有详情（包含未脱敏的用户笔记），仅允许按合法作用域读取；
    - facts: 登记只读行程事实块（如日程天数卡 'day:1'、预算卡 'budget'、审核问题 'audit'）；
    - candidate_groups: 登记按虚拟候选 ID ('pl_xxx') 索引的完整地图候选组数据（供前端渲染可选择卡片）；
    - map_sources: 维护虚拟候选 ID 到底层真实地图提供商（如高德地图 POI ID）的单向私有映射，防止上游真实 POI 暴露导致模型直接拼接调用；
    """

    def __init__(self, scope: ReviewScope) -> None:
        """
        初始化独立请求作用域的证据账本。

        :param scope: 绑定的不可变租户与版本边界对象。
        """
        self._scope = scope
        self._details: dict[str, ViewerPlaceDetail] = {}
        self.facts: dict[str, dict] = {}
        self.candidate_groups: dict[str, dict] = {}
        self.map_sources: dict[str, str] = {}
        self.direct_place_ids: set[str] = set()

    @property
    def scope(self) -> ReviewScope:
        """获取当前账本所属的租户与版本作用域。"""
        return self._scope

    def advance_version(self, plan_version: str) -> None:
        """提交后废弃旧快照证据，保留同一操作者、会话和运行边界。"""
        self._scope = replace(self._scope, plan_version=plan_version)
        self._details.clear()
        self.facts.clear()
        self.candidate_groups.clear()
        self.map_sources.clear()
        self.direct_place_ids.clear()

    def place_details(self, scope: ReviewScope) -> tuple[ViewerPlaceDetail, ...]:
        """只向同一作用域返回已查询详情，供提交后刷新交付结果。"""
        return tuple(self._details.values()) if scope == self.scope else ()

    def record_place_detail(self, detail: ViewerPlaceDetail) -> None:
        """
        登记经过授权检验的地点完整详情（包含私人备注）。

        【职能与场景】
        当父助手调用 read_review_place_detail 读取某地点时调用。
        该方法将详情缓存于账本中，供后续前端根据授权身份生成卡片展示。

        :param detail: 包含 visit_tips 的授权地点详情对象。
        [注意副作用]：直接修改内部字典 self._details，以 item_id 为键覆盖写入。
        """
        self._details[detail.item_id] = detail

    def place_detail(self, scope: ReviewScope, item_id: str) -> ViewerPlaceDetail | None:
        """
        安全检索经过验证的地点详情。

        【职能与安全边界】
        仅当调用方出示的 scope 与当前账本实例绑定的 _scope 完全一致时才允许读取。
        任何跨用户（actor_id 不符）、跨行程（plan_id 不符）或跨版本（plan_version 改变）
        的读取尝试都会被严格拒绝并返回 None，从而杜绝越权访问与陈旧快照泄露风险。

        :param scope: 调用方出示的作用域凭证。
        :param item_id: 行程项 ID。
        :return: 匹配成功返回 ViewerPlaceDetail，否则返回 None。
        """
        if scope != self._scope:
            return None
        return self._details.get(item_id)
