"""
行程审核强类型数据契约定义 (Contracts)

【核心职责】
本文件是审核助手 (Review Assistant) 的“数据契约中枢”，统一声明了全流程所依赖的强类型 Pydantic 模型与类型约束。
在面对多次迭代、复杂的多阶段交互场景下，本文件通过显式的类型与字段校验，达成以下目标：
1. 乐观版本锁控制：所有涉及行程读取与修改的请求均强制携带 64 位 SHA-256 版本指纹 (plan_version)，防御并发脏写；
2. 权限与脱敏边界：严格划分“模型可见字段”与“前端用户可见字段”，防止行程中包含的私人敏感备注泄露给 LLM；
3. 结构化交付契约：规范父子 Agent 的最终交付结构 (Delivery / ParentDelivery) 以及多任务进度拆解 (ReviewTask)；
4. 交互式确认契约：定义试算草稿决策 (DraftDecision)、撤回关联 (EditLink / UndoRequest) 及界面导航 (ReviewView)。

【上下游依赖】
- 上游调用方：
  - API 路由层 (service/api/server.py)：接收客户端 HTTP POST 消息并反序列化为 ReviewMessage / DraftDecision。
  - 工作流中枢 (workflow.py)：驱动父子 Agent 消息流转并校验输入输出。
  - 交付与守卫层 (delivery.py / guards.py)：校验模型交付的引用是否符合契约规范。
  - 私有工具集 (tools.py / edit_tools.py / search.py)：绑定工具的 input_contract 与 output_model。
- 下游依赖：
  - Pydantic V2 (BaseModel, ConfigDict, Field, StringConstraints)
  - 系统底层工具入参抽象 (agent.tools.schemas.inputs.ToolInput)
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from agent.tools.schemas.inputs import ToolInput

TravelMode = Literal["walk", "transit", "drive"]
_TRAVEL_MODE_MAX_RADIUS = {"walk": 3000, "transit": 15000, "drive": 20000}


class VersionedInput(ToolInput):
    """
    带版本指纹的工具与请求基类。

    【业务意图】
    行程审核过程中，用户的任何操作（读取、搜索、试算草稿、保存）都必须基于特定版本的行程快照。
    通过校验 64 位十六进制 SHA-256 哈希值，确保在多人协作或多端操作时，若行程已被其他人更新，
    系统能及时拦截陈旧请求（返回 STALE_PLAN_VERSION），防止基于脏数据做出错误的推荐或修改。
    """
    plan_version: str = Field(
        pattern=r"^[a-f0-9]{64}$", description="Fingerprint of the current plan snapshot."
    )


class DayInput(VersionedInput):
    """
    按天查询或操作的通用入参。
    
    【边界条件】
    day >= 1：系统内部行程天数采用自然计数（1-based），第一天为 day=1。
    """
    day: int = Field(ge=1, description="One-based itinerary day.")


class ReadPlaceDetailInput(DayInput):
    """
    读取特定行程地点已保存详情的工具入参契约。

    【高复用场景与注意事项】
    item_id 必须是行程中真实已存在的行程项 ID（如 itinerary[].item_id），
    绝对不能是高德地图的 POI ID (poi_id)、临时生成的候选 ID (pl_xxx) 或规划底层的活动 ID (activity_id)。
    """
    item_id: str = Field(min_length=1, description="Existing itinerary item ID, not a map POI or activity ID.")


class PlaceDetail(BaseModel):
    """
    模型可见的地点详情输出模型（脱敏安全投影）。

    【核心设计意图 - 隐私安全底线】
    本模型专门用于向 LLM 工具调用返回地点详情。
    通过配置 extra='forbid' 严禁任何额外字段透传，并且显式去除了用户的自由文本备注 (visit_tips / note)。
    因为用户在行程备注中可能记录了私人联系方式、家庭住址、门锁密码或隐私偏好，
    这些信息属于敏感数据，必须在边界处进行过滤脱敏，不能直接作为普通上下文喂给大语言模型。
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    day: int
    item_id: str
    duration_minutes: int | None = Field(ge=0)
    ticket_required: bool | None
    estimated_cost: float | None = Field(ge=0, allow_inf_nan=False)
    currency: str | None = Field(max_length=16)


class ViewerPlaceDetail(PlaceDetail):
    """
    授权用户可见的完整地点详情（包含私人备注）。

    【核心设计意图】
    本类继承自 PlaceDetail，专供已授权的当前操作者（前端用户）查看。
    通过将 visit_tips 字段的 repr 设置为 False，防止在常规调试日志打印时泄露敏感备注文本。
    该对象保存在内存证据账本 (EvidenceLedger) 中，仅在前端渲染地点详情卡时安全投影给用户。
    """

    visit_tips: str | None = Field(repr=False)


# 通用安全标识符约束：仅允许英文字母、数字、下划线及短横线，长度 1-128，防止命令注入、路径遍历与异常字符破坏
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]

# 地图候选虚拟引用 ID 格式约束：以 'pl_' 开头后接 32 位十六进制 UUID，由搜索子助手安全分配，用于隔离上游真实 POI ID
PlaceRef = Annotated[str, StringConstraints(pattern=r"^pl_[a-f0-9]{32}$")]


class QuestionAnswer(ToolInput):
    """只回答当前会话展示的问题。空选项允许用户通过正文自由补充。"""
    question_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    option_ids: list[Identifier] = Field(default_factory=list, max_length=3)
    custom_text: str = Field(default="", max_length=4000)


class ReviewMessage(VersionedInput):
    """
    审核助手接收的用户聊天消息 DTO。

    【核心字段与交互场景】
    - conversation_id: 审核会话唯一标识符；
    - message_id: 客户端生成的消息幂等键，防止网络重发导致重复处理；
    - resume_run_id: 当之前回合等待用户回答（status='waiting_user'）时，前端继续补充输入时传入，用于接续同一 Run 的配额与上下文；
    - text: 用户的自然语言输入内容，限制最大 4000 字符。
    """
    conversation_id: Identifier
    message_id: Identifier
    resume_run_id: Identifier | None = None
    text: str = Field(default="", max_length=4000)
    answer: QuestionAnswer | None = None


class EditLink(ToolInput):
    """
    聊天消息与手动编辑器的关联凭证。

    【业务意图】
    当用户在聊天中表达修改意图但模型无法完全自主处理时，系统生成一个绑定该会话与版本的 action_id，
    前端引导用户打开手动编辑器，手动保存成功后将携带此 action_id 生成撤回卡。
    """
    conversation_id: Identifier
    action_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class UndoRequest(VersionedInput, EditLink):
    """
    撤回操作请求 DTO。
    用户在聊天界面点击撤回卡上的「撤回」按钮时提交，由后端原子回滚该次手动保存。
    """
    pass


class DraftDecision(VersionedInput):
    """
    用户对 Agent 试算出的修改草稿 (Draft) 的确认/取消决策 DTO。

    【核心业务规则】
    Agent 试算出的增删改只是内存草稿，绝不直接入库。
    用户必须显式发送 decision='confirm' 才能触发底层真实事务提交；若发送 'cancel' 则丢弃草稿保持原样。
    """
    conversation_id: Identifier
    draft_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    decision: Literal["confirm", "cancel"]


class SearchInput(VersionedInput):
    """
    父助手向地图搜索子助手委派周边检索任务时的入参契约。

    【设计与防幻觉约束】
    - anchor_item_id: 周边检索的物理锚点地点 ID，必须在当前行程中且具备真实经纬度；
    - city: 检索所在的目标城市，后端会核验锚点与该城市的一致性；
    - category: 标识目标行程归类（'food'、'attraction'、'hotel'），底层地图检索不再按高德分类前缀硬过滤；
    - query: 经过脱敏后的纯净关键词（如“酒吧”、“咖啡馆”、“牛肉面”），禁止包含“附近”、“推荐”等口语噪声；
    - travel_mode: 出行方式，支持 'walk'（步行，默认，半径 <= 3000m）、'transit'（公交地铁，半径 <= 15000m）、'drive'（打车/驾车，半径 <= 20000m）；
    - radius_meters: 搜索半径，下限 100 米，上限随出行方式放宽（步行 3000 米 / 公交 15000 米 / 打车 20000 米）；
    - candidate_count: 期望返回的候选数量，最少 1 个，最多 8 个（默认 4 个）。
    """
    anchor_item_id: str = Field(min_length=1, max_length=191)
    city: str = Field(min_length=1, max_length=32)
    category: Literal["food", "attraction", "hotel"]
    query: str = Field(default="", max_length=100, description="Optional public keywords such as cuisine or venue type.")
    travel_mode: TravelMode = Field(
        default="walk",
        description="Travel mode for reachability check: walk (<=3000m), transit (<=15000m), or drive (<=20000m).",
    )
    radius_meters: int = Field(default=1000, ge=100, le=20000)
    candidate_count: int = Field(default=4, ge=1, le=8)

    @model_validator(mode="after")
    def _validate_radius_for_mode(self) -> "SearchInput":
        limit = _TRAVEL_MODE_MAX_RADIUS[self.travel_mode]
        if self.radius_meters > limit:
            raise ValueError(
                f"{self.travel_mode} 模式搜索半径上限为 {limit} 米；更大范围请将 travel_mode 设为 transit（公交）或 drive（打车）。"
            )
        return self


class SearchQuery(VersionedInput):
    """
    子助手调用底层地图周边检索工具 search_review_places 的入参契约。
    """
    query: str = Field(min_length=1, max_length=100)


class NamedSearch(SearchQuery):
    """
    按名称精确搜索目的地 POI 的入参契约（工具 search_review_place_name）。
    """
    category: Literal["food", "attraction", "hotel"]


class WalkInput(VersionedInput):
    """
    查询候选地点从锚点出发步行耗时的工具入参契约（工具 estimate_review_walk）。
    """
    place_id: str = Field(pattern=r"^pl_[a-f0-9]{32}$")


class Delivery(ToolInput):
    """
    地图搜索子助手的最终交付结构契约（JSON Schema 目标模型）。

    【职能】
    - kind='facts': 单纯的事实回显；
    - kind='candidates': 交付通过程序真实核验（包括城市、半径及真实步行时长，默认15分钟、无结果放宽至25分钟）的地点候选 ID 列表；
    - kind='clarify': 搜索信息不全或无法搜到符合条件的地点，需要用户进一步澄清。
    """
    kind: Literal["facts", "candidates", "clarify"]
    refs: list[str] = Field(max_length=16)


class QuestionOption(ToolInput):
    id: Identifier
    label: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=200)


class ReviewQuestion(ToolInput):
    """模型提供问题内容，问题 ID 及其有效期由宿主绑定当前版本。"""
    title: str = Field(min_length=1, max_length=200)
    multiple: bool = False
    options: list[QuestionOption] = Field(min_length=2, max_length=3)
    recommended_ids: list[Identifier] = Field(default_factory=list, max_length=8)


class ReviewTask(ToolInput):
    """
    多任务复合审核场景下的单一子任务状态描述项。

    【核心场景】
    当用户在一句话中提出多项诉求（例如：“查一下第2天下午安排，并在住宿附近找一家牛肉面馆加入行程”）时，
    父助手将诉求拆解为多个 Task（如读取任务、搜索任务、编辑任务），并在界面上呈现任务清单与执行状态。
    """
    kind: Literal["read", "search", "edit"]
    label: str = Field(min_length=1, max_length=100)
    status: Literal["done", "clarify", "failed"]
    refs: list[str] = Field(default_factory=list, max_length=8)
    message: str | None = Field(default=None, max_length=200)
    question: ReviewQuestion | None = None


class ParentDelivery(ToolInput):
    """
    父助手的最终交付结构契约（JSON Schema 目标模型）。

    【多任务 vs 单任务模式】
    - 当用户提出单项查询时，可直接通过 kind='facts' / 'candidates' / 'clarify' 配合 refs 交付；
    - 当涉及修改或复合诉求时，必须输出 kind='review'，并在 tasks 中完整汇报所有子任务状态。
    """
    kind: Literal["facts", "candidates", "clarify", "review"]
    refs: list[str] = Field(default_factory=list, max_length=16)
    tasks: list[ReviewTask] = Field(default_factory=list, max_length=10)


class AskReviewQuestion(VersionedInput):
    question: ReviewQuestion


class CancelReviewRun(VersionedInput):
    conversation_id: Identifier
    run_id: Identifier
