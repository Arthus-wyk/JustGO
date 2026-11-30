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


_ROUTE_MODE_LABELS = {
    "WALK": "步行",
    "TRANSIT": "公交",
    "DRIVE": "驾车/打车",
}


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    cleaned = str(text).strip()
    if not cleaned:
        return None
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def _format_money(amount, currency: str | None) -> str:
    if amount is None:
        return "待确认"
    number = int(amount) if isinstance(amount, float) and amount.is_integer() else amount
    unit = (currency or "元").strip()
    return f"{number} {unit}" if unit and not unit.startswith("元") else f"{number}{unit or '元'}"


def _position_clause(day_items: list[dict], item_id: str, before_item_id: str | None = None) -> str:
    index = next((idx for idx, entry in enumerate(day_items) if entry.get("item_id") == item_id), None)
    if index is None:
        return ""
    prev_item = day_items[index - 1] if index > 0 else None
    next_item = day_items[index + 1] if index + 1 < len(day_items) else None
    if before_item_id and next_item and next_item.get("item_id") == before_item_id and next_item.get("title"):
        return f"「{next_item['title']}」之前"
    if prev_item and prev_item.get("title"):
        return f"「{prev_item['title']}」之后"
    if next_item and next_item.get("title"):
        return f"「{next_item['title']}」之前"
    return ""


def _add_change(changes: list[dict], kind: str, summary: str, *, day: int | None = None,
                before: str | None = None, after: str | None = None) -> None:
    if len(changes) >= 32:
        return
    clipped_summary = _clip(summary, 240)
    if not clipped_summary:
        return
    entry: dict = {"kind": kind, "summary": clipped_summary}
    if isinstance(day, int) and day >= 1:
        entry["day"] = day
    clipped_before = _clip(before, 120)
    clipped_after = _clip(after, 120)
    if clipped_before is not None:
        entry["before"] = clipped_before
    if clipped_after is not None:
        entry["after"] = clipped_after
    changes.append(entry)


def summarize_commit_changes(original: dict, updated: dict, action: str, payload: dict) -> list[dict]:
    """根据前后行程快照与执行的操作生成面向用户的真实变更清单。"""
    changes: list[dict] = []
    orig_itinerary = [item for item in original.get("itinerary", ()) if isinstance(item, dict)]
    next_itinerary = [item for item in updated.get("itinerary", ()) if isinstance(item, dict)]
    orig_items = {item["item_id"]: item for item in orig_itinerary if item.get("item_id")}
    next_items = {item["item_id"]: item for item in next_itinerary if item.get("item_id")}
    orig_pending = {
        item["item_id"]: item
        for item in (original.get("planning") or {}).get("unscheduled_items", ())
        if isinstance(item, dict) and item.get("item_id")
    }
    orig_by_ref = {item["reference_id"]: item for item in orig_itinerary if item.get("reference_id")}
    next_by_ref = {item["reference_id"]: item for item in next_itinerary if item.get("reference_id")}
    next_by_day: dict[int, list[dict]] = {}
    for item in next_itinerary:
        if isinstance(item.get("day"), int):
            next_by_day.setdefault(item["day"], []).append(item)
    currency = updated.get("currency") or original.get("currency") or "元"

    if action != "review_changes":
        if action == "optimize_routes":
            orig_by_day: dict[int, list[str]] = {}
            for item in orig_itinerary:
                if isinstance(item.get("day"), int) and item.get("title"):
                    orig_by_day.setdefault(item["day"], []).append(item["title"])
            for day_num, items in sorted(next_by_day.items()):
                new_titles = [item["title"] for item in items if item.get("title")]
                if orig_by_day.get(day_num) != new_titles:
                    _add_change(changes, "move", f"已按路线最优重排第 {day_num} 天游览顺序", day=day_num)
            if not changes:
                _add_change(changes, "move", "已优化行程游览顺序")
        elif action == "recalculate_routes":
            _add_change(changes, "route", "已重新计算路线与通勤耗时")
        elif action == "confirm":
            _add_change(changes, "schedule", "已确认最终行程单")
        elif action == "candidates":
            _add_change(changes, "route", "已刷新大交通方案")
        return changes

    for operation in payload.get("operations", ()):
        op_action = operation.get("action")
        vals = operation.get("payload") or {}
        if op_action == "review_place":
            activity_id = vals.get("activity_id")
            new_item = next_by_ref.get(activity_id)
            old_item = orig_items.get(vals.get("item_id"))
            day_num = (new_item or old_item or {}).get("day")
            new_title = (new_item or {}).get("title") or "新地点"
            if vals.get("replace"):
                old_title = (old_item or {}).get("title") or "原地点"
                _add_change(
                    changes, "replace",
                    f"第 {day_num} 天替换行程地点" if day_num else "替换行程地点",
                    day=day_num, before=old_title, after=new_title,
                )
            else:
                pos = _position_clause(next_by_day.get(day_num, []), new_item["item_id"]) if new_item and day_num else ""
                day_prefix = f"第 {day_num} 天" if day_num else "行程"
                summary = f"「{new_title}」加入{day_prefix}{pos}" if pos else f"「{new_title}」加入{day_prefix}"
                _add_change(changes, "add", summary, day=day_num, after=(new_item or {}).get("time_of_day"))
        elif op_action == "remove_activity":
            old_item = orig_items.get(vals.get("item_id"))
            old_title = (old_item or {}).get("title") or "原地点"
            day_num = (old_item or {}).get("day")
            summary = f"从第 {day_num} 天移除「{old_title}」" if day_num else f"移除「{old_title}」"
            _add_change(changes, "remove", summary, day=day_num, before=old_title)
        elif op_action == "move_activity":
            item_id = vals.get("item_id")
            old_item = orig_items.get(item_id) or orig_pending.get(item_id)
            new_item = next_items.get(item_id)
            if new_item is None and old_item and old_item.get("reference_id"):
                new_item = next_by_ref.get(old_item["reference_id"])
            title = (new_item or old_item or {}).get("title") or "地点"
            old_day = (old_item or {}).get("day")
            new_day = (new_item or {}).get("day") or vals.get("target_day")
            pos = _position_clause(
                next_by_day.get(new_day, []),
                new_item["item_id"],
                before_item_id=vals.get("before_item_id"),
            ) if new_item and new_day else ""
            if old_day and new_day and old_day != new_day:
                summary = f"「{title}」从第 {old_day} 天移至第 {new_day} 天{pos}"
                _add_change(
                    changes, "move", summary, day=new_day,
                    before=f"第 {old_day} 天",
                    after=f"第 {new_day} 天{(' ' + new_item['time_of_day']) if new_item and new_item.get('time_of_day') else ''}",
                )
            elif pos:
                old_time = (old_item or {}).get("time_of_day")
                new_time = (new_item or {}).get("time_of_day")
                diff_time = old_time and new_time and old_time != new_time
                _add_change(
                    changes, "move", f"「{title}」调至{pos}", day=new_day,
                    before=old_time if diff_time else None,
                    after=new_time if diff_time else None,
                )
            else:
                _add_change(changes, "move", f"已调整「{title}」行程顺序", day=new_day)
        elif op_action == "update_activity":
            activity_id = vals.get("activity_id")
            old_item = orig_by_ref.get(activity_id)
            new_item = next_by_ref.get(activity_id)
            title = (new_item or old_item or {}).get("title") or "地点"
            day_num = (new_item or old_item or {}).get("day")
            recorded = 0
            old_dur = (old_item or {}).get("duration_minutes")
            new_dur = (new_item or {}).get("duration_minutes")
            if new_dur != old_dur and new_dur is not None:
                _add_change(changes, "update", f"调整「{title}」停留时长", day=day_num,
                            before=f"{old_dur} 分钟" if old_dur is not None else "未设置", after=f"{new_dur} 分钟")
                recorded += 1
            old_time = (old_item or {}).get("time_of_day")
            new_time = (new_item or {}).get("time_of_day")
            if vals.get("time_of_day") and new_time != old_time:
                _add_change(changes, "schedule", f"调整「{title}」到访时间", day=day_num,
                            before=old_time or "自动安排", after=new_time or vals.get("time_of_day"))
                recorded += 1
            old_cost = (old_item or {}).get("estimated_cost")
            new_cost = (new_item or {}).get("estimated_cost")
            if new_cost != old_cost and new_cost is not None:
                _add_change(changes, "budget", f"调整「{title}」预计花费", day=day_num,
                            before=_format_money(old_cost, currency), after=_format_money(new_cost, currency))
                recorded += 1
            old_ticket = (old_item or {}).get("ticket_required")
            new_ticket = (new_item or {}).get("ticket_required")
            if new_ticket != old_ticket and new_ticket is not None:
                _add_change(
                    changes, "update", f"更新「{title}」门票要求", day=day_num,
                    before="需要门票" if old_ticket else ("无需门票" if old_ticket is False else "待确认"),
                    after="需要门票" if new_ticket else "无需门票",
                )
                recorded += 1
            if (old_item or {}).get("visit_tips") != (new_item or {}).get("visit_tips"):
                _add_change(changes, "update", f"已更新「{title}」游览备注", day=day_num)
                recorded += 1
            if not recorded:
                _add_change(changes, "update", f"已更新「{title}」详情", day=day_num)
        elif op_action == "update_budget":
            _add_change(
                changes, "budget", "调整总预算",
                before=_format_money(original.get("budget"), currency),
                after=_format_money(updated.get("budget"), currency),
            )
        elif op_action == "route_mode":
            origin = next_items.get(vals.get("origin_item_id")) or orig_items.get(vals.get("origin_item_id")) or {}
            dest = next_items.get(vals.get("destination_item_id")) or orig_items.get(vals.get("destination_item_id")) or {}
            old_route = next(
                (r for r in original.get("routes", ())
                 if r.get("origin_item_id") == vals.get("origin_item_id")
                 and r.get("destination_item_id") == vals.get("destination_item_id")),
                None,
            )
            old_mode = _ROUTE_MODE_LABELS.get(str((old_route or {}).get("travel_mode") or "").upper())
            new_mode = _ROUTE_MODE_LABELS.get(str(vals.get("travel_mode") or "").upper(), str(vals.get("travel_mode") or ""))
            _add_change(
                changes, "route",
                f"「{origin.get('title') or '起点'} → {dest.get('title') or '终点'}」通勤方式",
                day=origin.get("day") or dest.get("day"),
                before=old_mode, after=new_mode,
            )
        elif op_action == "day_departure":
            day_num = vals.get("day")
            old_dep = ((original.get("planning") or {}).get("day_departures") or {}).get(str(day_num))
            _add_change(changes, "schedule", f"调整第 {day_num} 天出发时间", day=day_num,
                        before=old_dep, after=vals.get("time"))
        elif op_action == "transport_stops":
            item = next_items.get(vals.get("item_id")) or orig_items.get(vals.get("item_id")) or {}
            _add_change(
                changes, "route", f"更新「{item.get('title') or '大交通'}」起终点", day=item.get("day"),
                after=f"{vals.get('departure_location', '')} → {vals.get('arrival_location', '')}",
            )
        elif op_action == "complete_lodging":
            _add_change(changes, "schedule", "已补全行程住宿安排")
        elif op_action == "acknowledge_purchase":
            _add_change(changes, "update", "已确认预订项目")

    return changes


def _commit_review_changes(scope: ReviewScope, prepared: PreparedReview, original: dict) -> AppliedReview:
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

    commit_changes = summarize_commit_changes(original, updated, action, payload)
    ui_blocks = [{"kind": "commit", "commit_id": commit_id, "plan_version": fingerprint(updated), "changes": commit_changes}]
    committed, saved = commit_review_changes(
        key,
        action,
        payload,
        updated,
        {"status": "done", "message": "已执行并保存行程修改。", "blocks": ui_blocks},
        intent=intent, original=original,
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
        applied = await asyncio.to_thread(_commit_review_changes, runtime.ledger.scope, prepared, runtime.plan)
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
