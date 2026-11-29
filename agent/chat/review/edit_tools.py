"""
行程审核修改操作编译与直接事务提交引擎 (Edit Tools)
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import uuid4

from pydantic import Field, StringConstraints
from anyio import CancelScope

from agent.chat.review.contracts import VersionedInput
from agent.chat.review.evidence import EvidenceLedger, ReviewScope
from agent.chat.review.model_adapter import ReviewModelError
from agent.chat.review.search import map_call
from agent.tools.context import ToolContext
from agent.tools.schemas.errors import ErrorCode, ToolRejected
from agent.tools.schemas.inputs import ToolInput
from agent.tools.schemas.outputs import ToolResult, failure
from service.storage.planning_jobs import PlanConflict, fingerprint
from service.storage.review_checkpoints import ReviewCommitKey
from service.storage.review_undo import EditIntent
from service.travel.planning import MOVABLE_CATEGORIES
from service.travel.review import commit_review_changes, preview_review_action, review_acceptance

if TYPE_CHECKING:
    from agent.chat.review.runtime import ReviewRuntime

logger = logging.getLogger(__name__)

ItemID = Annotated[str, StringConstraints(min_length=1, max_length=191)]
Clock = Annotated[str, StringConstraints(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
Duration = Annotated[int, Field(ge=30, le=600)]
Money = Annotated[float, Field(ge=0)]
Note = Annotated[str, StringConstraints(max_length=500)]
PlaceID = Annotated[str, StringConstraints(pattern=r"^pl_[a-f0-9]{32}$")]
NewItemRef = Annotated[str, StringConstraints(pattern=r"^new_[A-Za-z0-9_]{1,32}$")]


class BudgetEdit(ToolInput):
    action: Literal["update_budget"]
    budget: Money


class ItemEdit(ToolInput):
    action: Literal["remove_activity", "complete_lodging"]
    item_id: ItemID


class MoveEdit(ToolInput):
    action: Literal["move_activity"]
    item_id: ItemID = Field(description="要移动的现有行程项 item_id")
    target_day: Annotated[int, Field(ge=1)] | None = Field(description="目标天数（1-based）")
    before_item_id: ItemID | None = Field(
        default=None,
        description="紧邻插入到该行程项之前；其余地点保持原有相对顺序",
    )

class DetailEdit(ToolInput):
    action: Literal["update_activity"]
    item_id: ItemID
    duration_minutes: Duration | None = None
    time_of_day: Clock | None = None
    estimated_cost: Money | None = None
    ticket_required: bool | None = None
    visit_tips: Note | None = None


class PlaceEdit(ToolInput):
    action: Literal["review_place"]
    place_id: PlaceID = Field(description="已通过检索工具核验返回的候选地点编号（pl_xxx）")
    category: Literal["food", "attraction", "hotel"] = Field(description="地点品类，须与检索时一致")
    day: Annotated[int, Field(ge=1)] | None = Field(default=None, description="新增地点时要加入的天数（1-based）")
    item_id: ItemID | None = Field(
        default=None,
        description="替换地点（replace=True）时必填被替换项的 item_id；新增地点时可留空或填同天参考项 ID",
    )
    replace: bool = Field(default=False, description="True 表示替换 item_id 对应地点，False 表示新增插入")
    duration_minutes: Duration | None = Field(default=None, description="停留时长（分钟），未指定则使用默认值")
    time_of_day: Clock | None = Field(
        default=None,
        description="仅当用户明确要求固定时刻（HH:MM）时填写；常规用餐与游览留空由排程器自动计算",
    )
    visit_tips: Note = Field(default="", description="游览或用餐备注")
    new_item_ref: NewItemRef | None = Field(
        default=None,
        description="可选临时别名（如 new_dinner），供同一批次后续 update_activity 继续修改该新增地点详情",
    )

class RouteEdit(ToolInput):
    action: Literal["route_mode"]
    origin_item_id: ItemID
    destination_item_id: ItemID
    travel_mode: Literal["WALK", "TRANSIT", "DRIVE"]


class TransportEdit(ToolInput):
    action: Literal["transport_stops"]
    item_id: ItemID
    departure_location: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    arrival_location: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class DepartureEdit(ToolInput):
    action: Literal["day_departure"]
    day: int = Field(ge=1)
    time: Clock


class PurchaseEdit(ToolInput):
    action: Literal["acknowledge_purchase"]
    reference_id: ItemID


class ReviewTransition(ToolInput):
    action: Literal["recalculate_routes", "optimize_routes", "confirm", "candidates"] = Field(
        description=(
            "全局状态跃迁（必须单独作为唯一操作提交，不可与地点增删改混用）："
            "recalculate_routes=重算路线耗时；optimize_routes=按路线最优重排顺序；"
            "confirm=确认最终行程单；candidates=重新比较大交通方案"
        )
    )

Operation = Annotated[
    BudgetEdit | ItemEdit | MoveEdit | DetailEdit | PlaceEdit | RouteEdit
    | TransportEdit | DepartureEdit | PurchaseEdit | ReviewTransition,
    Field(discriminator="action"),
]

class ApplyEditRequest(VersionedInput):
    operations: list[Operation] = Field(
        min_length=1,
        max_length=24,
        description="本轮所有明确的增删改操作列表，可合并为一批原子提交",
    )
    keep_times: list[ItemID] = Field(
        default_factory=list,
        max_length=24,
        description="仅当用户明确要求保持原时刻不变时，填入对应已有行程项的 item_id 列表",
    )

@dataclass(frozen=True)
class AppliedReview:
    """已持久化提交的修改回执。"""
    commit_id: str
    new_plan_version: str
    operations: tuple[dict, ...]
    action: str
    warnings: list[str]
    blocks: list[dict]
    updated_plan: dict


def _detail_values(plan: dict, item: dict, values: dict) -> dict:
    if item.get("category") not in MOVABLE_CATEGORIES or not item.get("reference_id"):
        raise ValueError("请选择可修改详情的行程地点。")
    activity_id = item["reference_id"]
    activity = next((entry for entry in plan["planning"].get("activities", ()) if entry["id"] == activity_id), {})
    result = {
        "activity_id": activity_id,
        "duration_minutes": item.get("duration_minutes", activity.get("duration_minutes")),
        "estimated_cost": item.get("estimated_cost", activity.get("estimated_cost")) or 0,
        "ticket_required": item.get("ticket_required", activity.get("ticket_required")),
        "visit_tips": item.get("visit_tips", activity.get("visit_tips")) or "",
    }
    if item.get("requested_time"):
        result["time_of_day"] = item["requested_time"]
    return {**result, **{field: value for field, value in values.items() if field != "item_id"}}


def _resolve_place_target_item(
    operation: PlaceEdit,
    items: dict[str, dict],
    group: dict,
) -> dict:
    """解析 PlaceEdit 对应的目标/基准行程项，消除新增地点时 item_id 传参歧义。"""
    if operation.replace:
        if not operation.item_id or operation.item_id not in items:
            raise ValueError("替换地点时必须指定有效的被替换行程项 item_id。")
        return items[operation.item_id]

    if operation.item_id and operation.item_id in items:
        item = items[operation.item_id]
        if operation.day is not None and item["day"] != operation.day:
            raise ValueError("指定地点与要加入的日期不一致。")
        return item

    anchor_id = group.get("anchor_item_id")
    anchor = items.get(anchor_id) if anchor_id else None
    target_day = operation.day or (anchor["day"] if anchor else None)
    if target_day is None:
        raise ValueError("请指定要加入的天数 day。")

    if anchor and anchor["day"] == target_day:
        return anchor

    day_items = [
        entry for entry in items.values()
        if entry.get("day") == target_day and entry.get("category") != "home_anchor"
    ]
    if not day_items:
        raise ValueError(f"第 {target_day} 天暂无可用的基准行程节点。")
    return day_items[-1]


def _place_values(
    operation: PlaceEdit,
    values: dict,
    item: dict,
    items: dict[str, dict],
    ledger: EvidenceLedger,
) -> dict:
    """核验地图候选真实性（不再强制要求用户二次勾选），并转换为底层排程载荷。"""
    place_id = operation.place_id
    group = ledger.candidate_groups.get(place_id)
    if not group or not ledger.map_sources.get(place_id):
        raise ValueError("该地点未经地图检索核验，请先调用搜索工具获取真实地点。")
    if group.get("category") != operation.category:
        raise ValueError("地点类型与检索时核验的类型不符。")
    anchor = items.get(group.get("anchor_item_id"))
    if anchor and anchor["day"] != item["day"]:
        raise ValueError("地点须添加到已核验候选对应的日期。")

    cleaned = {
        field: value for field, value in values.items()
        if field not in {"place_id", "new_item_ref", "day"}
    }
    cleaned["item_id"] = item["item_id"]
    return {
        **cleaned,
        "poi_id": ledger.map_sources[place_id],
        "activity_id": f"manual-{uuid4().hex}",
    }


def compile_review_operations(
    plan: dict,
    ledger: EvidenceLedger,
    request: ApplyEditRequest,
) -> tuple[str, dict]:
    if request.plan_version != ledger.scope.plan_version:
        raise PlanConflict("行程已更新，请重新读取后再修改。")
    if plan.get("planning", {}).get("stage") not in {"review", "confirmed"}:
        raise ValueError("当前行程不在审核阶段，无法修改。")

    items = {item["item_id"]: item for item in plan.get("itinerary", ())}
    pending = {
        item["item_id"]: item
        for item in plan["planning"].get("unscheduled_items", ())
        if item.get("manual_pending")
    }
    payload = {"plan_version": request.plan_version}
    if len(set(request.keep_times)) != len(request.keep_times) or any(ref not in items for ref in request.keep_times):
        raise ValueError("要保留时刻的地点须来自当前行程，且不能重复。")

    operations = []
    new_items: dict[str, dict] = {}
    details_by_activity: dict[str, dict] = {}

    for operation in request.operations:
        if isinstance(operation, ReviewTransition):
            if len(request.operations) != 1 or request.keep_times:
                raise ValueError("全局状态跃迁操作须单独执行。")
            return operation.action, payload

        values = operation.model_dump(exclude_unset=True, exclude={"action"})
        if isinstance(operation, PlaceEdit):
            group = ledger.candidate_groups.get(operation.place_id)
            if not group:
                raise ValueError("该地点未经地图检索核验，请先搜索获取真实地点。")
            item = _resolve_place_target_item(operation, items, group)
            values = _place_values(operation, values, item, items, ledger)
            if operation.new_item_ref:
                if operation.replace or operation.category == "hotel" or operation.new_item_ref in items or operation.new_item_ref in new_items:
                    raise ValueError("每个新增可编辑地点只能使用一个唯一引用。")
                new_items[operation.new_item_ref] = {
                    "category": operation.category,
                    "reference_id": values["activity_id"],
                    "duration_minutes": operation.duration_minutes or 60,
                    "visit_tips": operation.visit_tips,
                    "requested_time": operation.time_of_day,
                }
        elif isinstance(operation, (DetailEdit, ItemEdit, MoveEdit, TransportEdit)):
            item = items.get(operation.item_id) or (pending.get(operation.item_id) if isinstance(operation, MoveEdit) else None)
            if item is None and isinstance(operation, DetailEdit):
                item = new_items.get(operation.item_id)
            if not item:
                raise ValueError("请选择属于当前行程的地点。")
            if isinstance(operation, DetailEdit):
                if len(values) == 1:
                    raise ValueError("请提供要调整的地点详情。")
                previous = details_by_activity.get(item.get("reference_id"))
                values = (
                    {**previous, **{field: value for field, value in values.items() if field != "item_id"}}
                    if previous else _detail_values(plan, item, values)
                )
                details_by_activity[values["activity_id"]] = values
            elif operation.action == "complete_lodging":
                if item.get("category") not in {"hotel", "hotel_anchor", "hotel_arrival"} or not item.get("reference_id"):
                    raise ValueError("请选择行程中已选定的住宿。")
                values = {"activity_id": item["reference_id"]}

        operations.append({"action": operation.action, "payload": values})

    return "review_changes", {**payload, "operations": operations, "keep_times": request.keep_times}


def _verify_explicit_times(updated: dict, payload: dict) -> None:
    required = {}
    for operation in payload.get("operations", ()):
        values = operation["payload"]
        if operation["action"] in {"review_place", "update_activity"} and values.get("time_of_day"):
            required[values["activity_id"]] = values["time_of_day"]
    for activity_id, time in required.items():
        matches = [item for item in updated["itinerary"] if item.get("reference_id") == activity_id]
        if len(matches) != 1 or matches[0]["time_of_day"] != time or matches[0].get("day_offset", 0):
            raise ValueError("无法按指定时间安排所选地点，请调整时间或顺序。")


@dataclass(frozen=True)
class PreparedReview:
    action: str
    payload: dict
    updated: dict
    operations: tuple[dict, ...]
    warnings: list[str]


def _prepare_review_changes(
    plan: dict,
    ledger: EvidenceLedger,
    request: ApplyEditRequest,
) -> PreparedReview:
    """执行可取消的地图/排程校验；此阶段不写数据库。"""
    action, payload = compile_review_operations(plan, ledger, request)
    outcome = preview_review_action(plan, action, payload)
    updated = outcome["plan"]
    _verify_explicit_times(updated, payload)

    if request.keep_times:
        before = {item["item_id"]: (item.get("time_of_day"), item.get("day_offset", 0)) for item in plan["itinerary"]}
        after = {item["item_id"]: (item.get("time_of_day"), item.get("day_offset", 0)) for item in updated["itinerary"]}
        if any(before[ref] != after.get(ref) for ref in request.keep_times):
            raise ValueError("无法保留指定地点的原时刻，请调整修改范围。")

    acceptance = review_acceptance(plan, outcome)
    blockers = [issue for issue in acceptance["blocking_issues"] if issue["type"] != "budget_overrun"]
    if not outcome.get("optimization_applied", True):
        raise ValueError(outcome.get("optimization_message", "当前行程无法完成重排。"))
    if blockers and action != "candidates":
        raise ValueError("；".join(issue["message"] for issue in blockers[:4]))

    return PreparedReview(action, payload, updated,
                          tuple(op.model_dump(mode="json", exclude_unset=True) for op in request.operations),
                          [issue["message"] for issue in acceptance["blocking_issues"]])


def _commit_review_changes(scope: ReviewScope, prepared: PreparedReview) -> AppliedReview:
    """只执行短事务，返回实际保存的快照和回执。"""
    action, payload, updated = prepared.action, prepared.payload, prepared.updated

    commit_id = uuid4().hex
    key = ReviewCommitKey(commit_id, scope.plan_id, scope.actor_id, scope.conversation_id, scope.plan_version)
    operations_payload = payload.get("operations", ())
    intent = None
    if len(operations_payload) == 1:
        op = operations_payload[0]
        vals = op["payload"]
        if op["action"] == "update_budget":
            intent = EditIntent(uuid4().hex, scope.actor_id, scope.conversation_id, scope.plan_version, "budget")
        elif op["action"] == "update_activity" and "time_of_day" not in vals:
            intent = EditIntent(
                uuid4().hex, scope.actor_id, scope.conversation_id, scope.plan_version, "activity", vals["activity_id"]
            )

    ui_blocks = [{"kind": "commit", "commit_id": commit_id, "plan_version": fingerprint(updated)}]
    committed, saved = commit_review_changes(
        key,
        action,
        payload,
        updated,
        {"status": "done", "message": "已执行并保存行程修改。", "blocks": ui_blocks},
        intent=intent,
    )
    return AppliedReview(
        commit_id=commit_id,
        new_plan_version=committed["plan_version"],
        operations=prepared.operations,
        action=action,
        warnings=prepared.warnings,
        blocks=[{**block, "plan_version": committed["plan_version"]} for block in ui_blocks],
        updated_plan=saved,
    )


async def _commit_and_refresh(runtime: "ReviewRuntime", prepared: PreparedReview) -> AppliedReview:
    # 已开始的 SQL 事务不能靠取消线程回滚；先收取确定结果并同步版本。
    with CancelScope(shield=True):
        applied = await asyncio.to_thread(_commit_review_changes, runtime.ledger.scope, prepared)
        runtime.accept_commit(applied)
        return applied


async def apply_review_changes(runtime: "ReviewRuntime", arguments: dict, context: ToolContext) -> dict | ToolResult:
    """校验并直接提交；只有事务成功后才刷新请求与会话状态。"""
    runtime.authorize(arguments, context)
    if runtime.plan.get("planning", {}).get("stage") not in {"review", "confirmed"}:
        raise ToolRejected(ErrorCode.INVALID_ARGUMENT, "当前行程不可修改。")
    request = ApplyEditRequest.model_validate(arguments)
    commit_task = None
    try:
        prepared = await map_call(runtime.run.budget, _prepare_review_changes, runtime.plan, runtime.ledger, request)
        runtime.run.budget.remaining()
        commit_task = asyncio.create_task(_commit_and_refresh(runtime, prepared))
        applied = await asyncio.shield(commit_task)
    except asyncio.CancelledError:
        if commit_task is not None:
            with CancelScope(shield=True):
                outcome = (await asyncio.gather(commit_task, return_exceptions=True))[0]
                if isinstance(outcome, BaseException):
                    logger.warning("review.commit_cancelled_request_failed", extra={"error_class": type(outcome).__name__})
        raise
    except ReviewModelError as exc:
        return failure("apply_review_changes", ErrorCode.UPSTREAM_TIMEOUT, "修改执行达到调用上限。",
                       details={"reason": exc.code})
    except PlanConflict:
        return failure("apply_review_changes", ErrorCode.INVALID_ARGUMENT, "行程已更新，请重新读取后再修改。",
                       details={"reason": "STALE_PLAN_VERSION"})
    except ValueError as exc:
        raise ToolRejected(ErrorCode.INVALID_ARGUMENT, str(exc)) from None
    return {"status": "committed", "commit_id": applied.commit_id, "plan_version": applied.new_plan_version,
            "operation_count": len(applied.operations), "warnings": applied.warnings}
