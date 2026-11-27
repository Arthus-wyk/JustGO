"""查询与视图业务处理；工具定义和角色策略统一放在 catalog.py。"""
from typing import TYPE_CHECKING, Any

from agent.chat.review.contracts import PlaceDetail, ViewerPlaceDetail
from agent.tools.context import ToolContext
from agent.tools.schemas.errors import ErrorCode, ToolRejected
from agent.tools.schemas.outputs import ToolResult, failure
from service.travel.itinerary_audit import audit_plan
from service.travel.guide import split_guide_days

if TYPE_CHECKING:
    from agent.chat.review.runtime import ReviewRuntime


class ReviewTools:
    def __init__(self, runtime: "ReviewRuntime") -> None:
        self.runtime = runtime

    def _read(self, record: dict | None) -> dict:
        if record is None:
            raise ToolRejected(ErrorCode.NOT_FOUND, "该日没有已保存的行程。")
        self.runtime.ledger.facts[record["ref"]] = record
        return {key: value for key, value in record.items() if key != "text"} if record["kind"] == "guide" else record

    def read_day(self, arguments: dict, _: ToolContext) -> dict:
        return self._read(self.day_summary(arguments))

    def read_budget(self, arguments: dict, _: ToolContext) -> dict:
        return self._read({"kind": "budget", "ref": "budget", "budget": self.runtime.plan.get("budget"),
                           "currency": self.runtime.plan.get("currency")})

    def read_audit(self, arguments: dict, _: ToolContext) -> dict:
        return self._read(self.audit_summary(arguments))

    def read_guide(self, arguments: dict, _: ToolContext) -> dict:
        return self._read(self.guide_summary(arguments))

    def read_place_detail(self, arguments: dict[str, Any], context: ToolContext) -> ToolResult[PlaceDetail]:
        """
        读取指定天数和地点项详情的受控工具执行函数。
        """
        name = "read_review_place_detail"
        scope = self.runtime.ledger.scope
        # 租户隔离校验：严防非当前操作者越权读取他人行程详情
        if not scope.actor_id or context.actor_id != scope.actor_id:
            return failure(name, ErrorCode.PERMISSION_DENIED, "无权读取此行程详情。")
        # 版本乐观锁校验：版本发生变化时提示客户端刷新
        if arguments["plan_version"] != scope.plan_version:
            return failure(name, ErrorCode.INVALID_ARGUMENT, "行程版本已变化。",
                           details={"reason": "STALE_PLAN_VERSION", "hint": "刷新行程后重试。"})

        day, item_id = arguments["day"], arguments["item_id"]
        # 定位目标行程项；注意：若地点为待定住宿（lodging_pending），视为尚未确定的地点，不允许读取详情
        item = next((row for row in self.runtime.plan.get("itinerary", [])
                     if row["day"] == day and row["item_id"] == item_id), None)
        if item is None or item.get("lodging_pending"):
            return failure(name, ErrorCode.NOT_FOUND, "当天没有这个已确定地点。",
                           details={"reason": "ITEM_NOT_FOUND", "hint": "用该日已确定地点的 item_id。"})

        # 若行程项本身缺失字段，向前兼容回退到 planning.activities 底层候选池中读取
        reference_id = item.get("reference_id")
        activity = next((row for row in (self.runtime.plan.get("planning") or {}).get("activities", [])
                         if reference_id and row.get("id") == reference_id), {})
        fallback_note = activity.get("visit_tips", activity.get("note"))
        # 组装供前端授权用户查看的完整对象（包含敏感私人笔记）
        detail = ViewerPlaceDetail(
            day=day,
            item_id=item_id,
            duration_minutes=item.get("duration_minutes", activity.get("duration_minutes")),
            ticket_required=item.get("ticket_required", activity.get("ticket_required")),
            estimated_cost=item.get("estimated_cost", activity.get("estimated_cost")),
            currency=self.runtime.plan.get("currency"),
            visit_tips=item.get("visit_tips", item.get("note", item.get("notes", fallback_note))),
        )
        # [核心隐私边界]：将完整详情登记到账本供前端投影；向模型返回时物理剔除 visit_tips
        self.runtime.ledger.record_place_detail(detail)
        data = PlaceDetail.model_validate(detail.model_dump(exclude={"visit_tips"}))
        return ToolResult[PlaceDetail](status="success", data=data)

    def day_summary(self, arguments):
        """提取指定天的行程项列表与站点间路线交通信息。"""
        day = arguments["day"]
        # 精简投影：仅保留 item_id, title, time_of_day, duration_minutes 等核心展示字段
        items = [{key: item[key] for key in ("item_id", "title", "time_of_day", "duration_minutes") if key in item}
                 for item in self.runtime.plan.get("itinerary", ()) if item["day"] == day]
        ids = {item["item_id"] for item in items}
        if not items:
            return None
        # 仅筛选两端起点与终点均在当天已安排地点中的路线
        routes = [{key: route[key] for key in ("origin_item_id", "destination_item_id", "duration_minutes", "travel_mode", "source", "fare")
                   if key in route} for route in self.runtime.plan.get("routes", ())
                  if route["origin_item_id"] in ids and route["destination_item_id"] in ids]
        known_routes = {(route["origin_item_id"], route["destination_item_id"]): route for route in self.runtime.plan.get("routes", ())}
        for route in routes:
            pair = route["origin_item_id"], route["destination_item_id"]
            # 交通备选只发送已保存的耗时和费用，不把几何路径或完整地图响应放入模型上下文。
            route["options"] = [{"mode": mode, "minutes": option.get("duration_minutes"), "fare": option.get("fare")}
                                for mode, option in (known_routes[pair].get("route_options") or {}).items()
                                if option.get("success")]
        return {"kind": "day", "ref": f"day:{day}", "day": day, "items": items, "routes": routes}

    def audit_summary(self, _):
        """读取共享审核结果，提供有限的费用明细和可定位的问题序号。"""
        audit = audit_plan(self.runtime.plan)
        budget = audit.get("budget", {})
        # 控制返回问题规模（最多 40 条），防止极端情况下超长问题列表击穿模型 Token 限制
        return {"kind": "audit", "ref": "audit", "estimated_total": budget.get("estimated_total"),
                "currency": self.runtime.plan.get("currency"), "remaining": budget.get("remaining"),
                "budget_items": [{key: item[key] for key in ("label", "source", "counted_total", "cost_unknown") if key in item}
                                 for item in budget.get("items", ())[:40]],
                "issues": [{"index": index, **{key: issue[key] for key in ("type", "message", "severity")}}
                           for index, issue in enumerate(audit["issues"][:40], 1)]}

    def guide_summary(self, arguments):
        """按天提取初始导入的旅行攻略文本切片。"""
        day = arguments["day"]
        planning = self.runtime.plan.get("planning", {})
        guide_days = planning.get("guide_days")
        if guide_days is None:
            guide_days, _ = split_guide_days(planning.get("guide_text") or "")
        excerpt = next((entry["text"] for entry in guide_days if entry["day"] == day), None)
        return {"kind": "guide", "ref": f"guide:{day}", "day": day, "text": excerpt} if excerpt else None

