"""审核工具的唯一定义目录：角色、Schema、受控处理器与 MCP 会话。"""
from contextlib import asynccontextmanager
from dataclasses import dataclass
import inspect
from typing import Literal

from pydantic import BaseModel

from agent.chat.review.contracts import (
    DayInput, NamedSearch, PlaceDetail, ReadPlaceDetailInput, AskReviewQuestion, SearchInput, SearchQuery,
    VersionedInput, WalkInput,
)
from agent.chat.review.edit_tools import ApplyEditRequest, apply_review_changes
from agent.chat.review.runtime import ReviewRuntime
from agent.chat.review.search import NearbySearch
from agent.chat.review.tools import ReviewTools
from agent.tools.context import ToolContext
from agent.tools.mcp import private_tool_session
from agent.tools.registry import ToolRegistry
from agent.tools.schemas.errors import ErrorCode, ToolRejected
from agent.tools.schemas.inputs import ToolInput, ToolSpec

ToolRole = Literal["parent", "search"]


@dataclass(frozen=True)
class ReviewTool:
    name: str
    description: str
    contract: type[ToolInput]
    owner: Literal["read", "runtime", "edit", "search"]
    method: str
    roles: frozenset[ToolRole]
    output_model: type[BaseModel] | None = None


PARENT: frozenset[ToolRole] = frozenset({"parent"})
SEARCH: frozenset[ToolRole] = frozenset({"search"})
REVIEW_TOOLS = (
    ReviewTool("read_review_place_detail", "读取指定日期和行程项的已保存停留时长、门票要求和预计花费。",
               ReadPlaceDetailInput, "read", "read_place_detail", PARENT, PlaceDetail),
    ReviewTool("read_review_day", "读取指定日的已保存日程和现有交通耗时。", DayInput, "read", "read_day", PARENT),
    ReviewTool("read_review_budget", "读取当前行程总预算与币种。", VersionedInput, "read", "read_budget", PARENT),
    ReviewTool("read_review_audit", "读取行程费用合计和审核问题及序号。", VersionedInput, "read", "read_audit", PARENT),
    ReviewTool("read_review_guide", "读取指定日期的攻略原文，仅向用户显示。", DayInput, "read", "read_guide", PARENT),
    ReviewTool("ask_review_question", "必要信息缺失或需要用户决策时提出一个问题，提供2至3个明确选项。调用后立即暂停，等待用户回答。",
               AskReviewQuestion, "runtime", "ask_question", PARENT),
    ReviewTool("search_and_pick", "在某天已有基准地点（anchor_item_id）周边检索核验真实候选（返回 pl_xxx）。"
               "支持选择 travel_mode：walk（步行，<=3km）、transit（公交地铁，<=15km）、drive（打车/驾车，<=20km），不限制高德 POI 分类。"
               "用户要求扩大范围或不限附近时，可优先使用 transit 或 drive 并放大 radius_meters。",
               SearchInput, "runtime", "search_and_pick", PARENT),
    ReviewTool("search_review_place_name", "按具体名称在目的地城市检索真实地点（返回 pl_xxx）。"
               "当用户直接说出具体名称，或通过历史候选指代消解得到明确名称时使用；必须重新搜索核验。", NamedSearch, "runtime", "search_named", PARENT),
    ReviewTool("apply_review_changes", "校验排程约束并将本轮修改直接保存入库，返回新的 plan_version。"
               "新增/替换前须检索取得真实 place_id；新增可按 day 或搜索锚点定位，无需二次勾选。"
               "同批次可用 new_item_ref 引用新增地点继续修改详情。", ApplyEditRequest, "edit", "", PARENT),
    ReviewTool("search_review_places", "在锁定城市、锚点与指定出行方式（walk/transit/drive）范围内检索真实候选，"
               "自动核验对应通勤耗时（无结果时自动放宽阈值）；query只填写核心地点类型或菜系。", SearchQuery, "search", "search", SEARCH),
    ReviewTool("estimate_review_walk", "读取当前任务已核验候选 place_id 的真实通勤耗时分钟数。",
               WalkInput, "search", "walk", SEARCH),
)


@dataclass
class ReviewToolHandler:
    runtime: ReviewRuntime
    definition: ReviewTool
    task: NearbySearch | None

    async def __call__(self, arguments: dict, context: ToolContext):
        self.runtime.authorize(arguments, context)
        tool = self.definition
        if tool.owner == "edit":
            return await apply_review_changes(self.runtime, arguments, context)
        if tool.owner == "search":
            if self.task is None or self.task.request.plan_version != self.runtime.run.version:
                raise ToolRejected(ErrorCode.INVALID_ARGUMENT, "搜索任务已过期。", details={"reason": "STALE_PLAN_VERSION"})
            owner = self.task
        else:
            owner = ReviewTools(self.runtime) if tool.owner == "read" else self.runtime
        result = getattr(owner, tool.method)(arguments, context)
        return await result if inspect.isawaitable(result) else result


def review_registry(runtime: ReviewRuntime, role: ToolRole, *, task: NearbySearch | None = None) -> ToolRegistry:
    """先过滤再向 MCP 注册；不可见工具在服务端同样不可调用。"""
    if role not in {"parent", "search"}:
        raise ValueError("Unknown review tool role.")
    if role == "search" and (task is None or task.budget is not runtime.run.budget):
        raise ValueError("Search tools require this runtime's search task.")
    return ToolRegistry(
        ToolSpec(
            tool.name,
            tool.description,
            tool.contract,
            ReviewToolHandler(runtime, tool, task),
            output_model=tool.output_model,
            replay_safe=(tool.owner in {"read", "search"} or tool.name in {"search_and_pick", "search_review_place_name"}),
        )
        for tool in REVIEW_TOOLS if role in tool.roles
        and (tool.owner != "edit" or runtime.plan.get("planning", {}).get("stage") in {"review", "confirmed"})
    )


@asynccontextmanager
async def review_tool_session(runtime: ReviewRuntime, role: ToolRole, *, task: NearbySearch | None = None):
    """每个父/搜索角色绑定独立的请求内 MCP 服务与可信身份。"""
    async with private_tool_session(review_registry(runtime, role, task=task), runtime.context) as registry:
        yield registry
