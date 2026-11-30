"""用结构化 LLM 输出消解指代并拆解有序子任务，不使用正则识别意图。"""

from typing import Literal
from pydantic import Field

from agent.chat.review.contracts import ReviewQuestion
from agent.chat.review.prompts import REWRITE_PROMPT
from agent.chat.review.loop import run_agent
from agent.chat.review.model_adapter import ModelAdapter, RunBudget
from agent.tools.context import ToolContext
from agent.tools.registry import ToolRegistry
from agent.tools.schemas.inputs import ToolInput
from service.travel.memory import build_working_memory
from service.utils.replay_hooks import review_rewrite_interceptor


class SubTaskIntent(ToolInput):
    """LLM 拆解后的单个原子子任务。"""
    type: Literal["read", "search", "edit"] = Field(
        description="任务类型：read=查询行程/预算，search=地图检索地点，edit=增删改行程，ui=打开界面视图"
    )
    goal: str = Field(description="清晰、无歧义的原子任务描述")
    day: int | None = Field(default=None, ge=1, description="目标天数（1-based），未指定则为 None")
    category: Literal["food", "attraction", "hotel"] | None = Field(
        default=None, description="涉及的地点品类，非地点操作则为 None"
    )
    anchor_hint: str | None = Field(
        default=None, description="搜索基准点名称（如某景点名或'酒店'），用户未指定具体地点时为 None"
    )
    query: str | None = Field(
        default=None, description="纯净地图搜索关键词（如'餐厅'、'牛肉面'），去掉'附近/找一家'等口语"
    )
    radius_meters: int | None = Field(default=None, ge=100, le=20000, description="用户明确指定或需要放大的搜索半径（米）")
    travel_mode: Literal["walk", "transit", "drive"] | None = Field(
        default=None,
        description="出行方式：walk=步行，transit=公交地铁，drive=打车/驾车；用户要求扩大范围、不限附近、坐公交或打车时填写 transit 或 drive",
    )
    candidate_count: int | None = Field(default=None, ge=1, le=8, description="期望候选数量，默认不填")
    preferred_keywords: list[str] = Field(default_factory=list, description="正向餐饮/地点偏好词")
    excluded_keywords: list[str] = Field(default_factory=list, description="反向排除词（如不要辣/不要牛肉面）")
    target_item_title: str | None = Field(default=None, description="要修改/删除/移动的已有行程项名称")
    explicit_time: str | None = Field(
        default=None, pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$",
        description="仅当用户明确指定了几点几分（HH:MM）时填写，否则必须为 None"
    )


class RewrittenPlan(ToolInput):
    """用户请求的结构化改写与任务拆分结果。"""
    rewritten_prompt: str = Field(description="结合上下文消解指代后的完整执行指令")
    tasks: list[SubTaskIntent] = Field(min_length=1, description="按执行先后顺序排列的原子子任务列表")
    needs_clarification: bool = Field(
        default=False,
        description="仅当缺少无法推断的关键信息（如完全未说明哪一天且无法根据上下文确定）时为 True"
    )
    question: ReviewQuestion | None = None
    clarification_question: str | None = Field(default=None, description="需要向用户澄清的问题")





async def rewrite_user_intent(
    adapter: ModelAdapter,
    dialogue: list[dict[str, str]],
    plan: dict,
    budget: RunBudget,
) -> RewrittenPlan:
    """使用 LLM 对用户对话进行指代消解与子任务拆分。"""
    import json

    working_memory = build_working_memory(plan)
    messages = [
        {"role": "system", "content": REWRITE_PROMPT},
        {
            "role": "system",
            "content": json.dumps(
                {"destination": working_memory["trip"]["destination"], "itinerary": working_memory["anchors"]},
                ensure_ascii=False,
            ),
        },
        *dialogue,
    ]
    async def _run_live() -> RewrittenPlan:
        answer = await run_agent(
            adapter,
            "rewriter",
            messages,
            ToolRegistry([]),
            ToolContext(actor_id="system"),
            budget,
            schema=RewrittenPlan.model_json_schema(),
            final_only=True,
        )
        return RewrittenPlan.model_validate_json(answer.content)

    interceptor = review_rewrite_interceptor.get()
    if interceptor is not None:
        return await interceptor.handle_rewrite(dialogue, plan, budget, _run_live)
    return await _run_live()
