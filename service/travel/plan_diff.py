"""为编辑留痕生成紧凑的数据投影，避免重复存放私人备注与路线详情。"""

from __future__ import annotations

from service.travel.planning import selected_hotel_ids

_ITEM_FIELDS = ("category", "day", "time_of_day", "duration_minutes", "estimated_cost",
                "ticket_required", "choice", "manual_pending")
_OPERATION_FIELDS = ("action", "item_id", "activity_id", "day", "target_day", "budget",
                     "duration_minutes", "estimated_cost", "ticket_required", "time_of_day")


def safe_manual_operations(operations) -> list[dict]:
    """保留操作类型、引用及标量变化；自由文本仅作变更标记。"""
    safe = []
    for op in operations or ():
        if not isinstance(op, dict):
            continue
        payload = op.get("payload")
        source = {**payload, **op} if isinstance(payload, dict) else op
        values = {key: source[key] for key in _OPERATION_FIELDS
                  if key in source and (source[key] is None or type(source[key]) in (str, bool, int, float))}
        for key in ("visit_tips", "note"):
            if key in source:
                values[f"{key}_changed"] = True
        safe.append(values)
    return safe


def _changes(before: dict, after: dict, names: tuple[str, ...]) -> dict:
    return {key: {"before": before.get(key), "after": after.get(key)}
            for key in names if before.get(key) != after.get(key)}


def _item_diff(before, after, id_key: str = "item_id") -> dict:
    index = []
    for items in (before, after):
        index.append({item[id_key]: item for item in (items or ())
                      if isinstance(item, dict) and item.get(id_key)})
    old_items, new_items = index
    changed = []
    for item_id, new_item in new_items.items():
        old_item = old_items.get(item_id)
        if old_item is None:
            continue
        fields = _changes(old_item, new_item, _ITEM_FIELDS)
        for key in ("title", "name", "note", "visit_tips", "place"):
            if old_item.get(key) != new_item.get(key):
                fields[f"{key}_changed"] = True
        if fields:
            changed.append({id_key: item_id, "fields": fields})
    return {
        "added": [item_id for item_id in new_items if item_id not in old_items],
        "removed": [item_id for item_id in old_items if item_id not in new_items],
        "updated": changed,
    }


def compute_manual_edit_diff(before_plan: dict, after_plan: dict, action: str, operations) -> dict:
    """记录人工编辑的行程增删改与概要变化，敏感字段只保留变化状态。"""
    old, new = (plan.get("planning") or {} for plan in (before_plan, after_plan))
    fields = _changes(before_plan, after_plan, ("budget",))
    fields.update(_changes(old, new, ("stage", "hotel_strategy")))
    if selected_hotel_ids(old) != selected_hotel_ids(new):
        fields["selected_hotel"] = {"before": selected_hotel_ids(old), "after": selected_hotel_ids(new)}
    return {
        "action": action,
        "operation_count": len(operations or ()),
        "fields": fields,
        "itinerary": _item_diff(before_plan.get("itinerary"), after_plan.get("itinerary")),
        "unscheduled_items": _item_diff(old.get("unscheduled_items"), new.get("unscheduled_items")),
        "activities": _item_diff(old.get("activities"), new.get("activities"), id_key="id"),
        "routes_changed": before_plan.get("routes") != after_plan.get("routes"),
    }
