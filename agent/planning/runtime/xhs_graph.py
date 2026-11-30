"""小红书自动图，餐前校验结果可在独立检查点恢复。"""

from copy import deepcopy
from datetime import date
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from agent.planning.runtime.context import generation_job_id
from observability import graph_config, span
from service.travel.planning import _validate_clock
from agent.planning.implementations.xhs_dining import mount_dining, select_dining_anchors
from agent.planning.implementations.xhs_harvest import harvest
from agent.planning.implementations.xhs_lodging import final_audit, pre_meal_audit, select_hotels
from agent.planning.implementations.xhs_places import locate_places
from service.travel.xhs_schedule import cluster_and_order


XHS_STAGES = (
    "xhs_coordinator", "xhs_harvest", "xhs_locate_places", "xhs_cluster_and_order",
    "xhs_select_hotels", "xhs_pre_meal_route_audit", "xhs_select_dining_anchors",
    "xhs_mount_dining", "xhs_final_audit",
)


class XhsState(TypedDict, total=False):
    plan: dict
    payload: dict
    memory_snapshot: list[dict[str, str]]
    trace: list[str]
    resume_stage: str
    trip_days: int
    candidates: dict
    harvested: list
    unresolved_spots: list
    xhs_status: str
    cache_hit: bool
    refresh_harvest: bool
    spot_groups: list
    stays: list
    stations: dict
    generation_warnings: list
    audit: dict
    pre_meal_timetable: dict
    stop_after: str
    dining_anchors: dict


def coordinate(state: XhsState) -> dict:
    plan = state["plan"]
    days = (date.fromisoformat(plan["end_date"]) - date.fromisoformat(plan["start_date"])).days + 1
    if not plan.get("destination", "").strip() or days < 1:
        raise ValueError("请确认目的地和旅行日期")
    planning = plan.get("planning") or {}
    for direction in ("outbound", "return"):
        selected = (planning.get("selected_transport") or {}).get(direction)
        candidate = next((item for item in planning.get("transport_candidates", [])
                          if item["id"] == selected and item["direction"] == direction), {})
        if candidate.get("kind") not in {"train", "flight"}:
            raise ValueError("请先选择往返火车或飞机")
        for field in ("depart_time", "arrive_time"):
            _validate_clock(candidate.get(field))
        if candidate["arrive_time"] <= candidate["depart_time"]:
            raise ValueError("到达时刻必须晚于出发时刻")
    return {"trip_days": days}


def next_xhs_stage(stage: str, state=None) -> str:
    if stage == "xhs_pre_meal_route_audit" and state and state.get("refresh_harvest"):
        return "xhs_harvest"
    index = XHS_STAGES.index(stage) + 1
    return XHS_STAGES[index] if index < len(XHS_STAGES) else "done"


def _stage_node(name, handler):
    def run(state):
        from service.utils.request_log import context, log_error
        try:
            from langgraph.runtime import get_runtime
            info = get_runtime().execution_info
            attempt = info.node_attempt if info else 1
        except Exception:
            attempt = 1
        plan_id = (state.get("plan") or {}).get("plan_id")
        token = context.set({**context.get(), "stage": name, "job_id": generation_job_id.get(),
                             "plan_id": plan_id})
        try:
            with span("node_attempt", input=state, metadata={"stage": name, "attempt": attempt}) as observation:
                # 尚未接入的节点显式失败，确保 Worker 从不提交半成品行程。
                if handler is None:
                    raise RuntimeError(f"自动生成步骤尚未接入：{name}")
                result = handler(deepcopy(state))
                if not isinstance(result, dict):
                    raise ValueError(f"自动生成步骤输出必须是对象：{name}")
                update = {**result, "trace": [*state.get("trace", []), name]}
                observation.update(output=update, metadata={"stage": name, "attempt": attempt, "status": "success"})
                return update
        except Exception as exc:
            log_error(exc)
            raise
        finally:
            context.reset(token)
    return run


def _logged_route(name, route):
    def run(state):
        with span("graph_route", metadata={"stage": name}) as observation:
            destination = route(state)
            observation.update(metadata={"stage": name, "route": destination})
            return destination
    return run


def build_xhs_graph(handlers):
    """注册自动图的各节点，并让餐前复核、定锚点和抓餐分别拥有恢复入口。"""
    graph = StateGraph(XhsState)
    for stage in XHS_STAGES:
        handler = coordinate if stage == XHS_STAGES[0] else handlers.get(stage)
        graph.add_node(stage, _stage_node(stage, handler))
        following = next_xhs_stage(stage)
        if stage == "xhs_pre_meal_route_audit":
            graph.add_conditional_edges(
                stage,
                _logged_route(
                    stage,
                    lambda state: "xhs_harvest" if state.get("refresh_harvest")
                    else END if state.get("stop_after") == "xhs_pre_meal_route_audit" else "xhs_select_dining_anchors",
                ),
                {END: END, following: following, "xhs_harvest": "xhs_harvest"})
        else:
            graph.add_edge(stage, END if following == "done" else following)
    graph.add_conditional_edges(
        START,
        _logged_route("start", lambda state: state.get("resume_stage") or XHS_STAGES[0]),
        {stage: stage for stage in XHS_STAGES})
    return graph.compile()


XHS_GRAPH = build_xhs_graph({
    "xhs_harvest": harvest,
    "xhs_locate_places": locate_places,
    "xhs_cluster_and_order": cluster_and_order,
    "xhs_select_hotels": select_hotels,
    "xhs_pre_meal_route_audit": pre_meal_audit,
    "xhs_select_dining_anchors": select_dining_anchors,
    "xhs_mount_dining": mount_dining,
    "xhs_final_audit": final_audit,
})


def run_xhs_generation(plan, payload, *, progress, resume=None, stop_after=None):
    """从起点或持久化检查点运行自动图，每完成一个节点就报告可恢复的状态。"""
    from service.utils.model_client import get_model, selected_model, validate_model

    # 自动图使用独立的恢复入口，恢复时重新注入任务原始参数。
    state = deepcopy(resume) if resume else {"plan": deepcopy(plan), "trace": []}
    state["payload"] = payload
    # 离线验收可止于餐前检查点；Worker 仍须走完完整图才会提交审核中的计划。
    state["stop_after"] = stop_after
    if state.get("resume_stage") == "done":
        return state
    trace = state.get("trace", [])
    token = selected_model.set(validate_model(payload["model"]) if "model" in payload else get_model())
    try:
        with span(
            "xhs_planning_agent",
            kind="agent",
            input=state,
            metadata={"task_id": generation_job_id.get(), "plan_id": (state.get("plan") or {}).get("plan_id")},
        ) as observation:
            config = graph_config()
            options = {"config": config} if config else {}
            for state in XHS_GRAPH.stream(state, stream_mode="values", **options):
                updated_trace = state.get("trace", [])
                if len(updated_trace) > len(trace):
                    progress(updated_trace[-1], state)
                    trace = updated_trace
            observation.update(output=state, metadata={"status": "completed"})
            return state
    finally:
        selected_model.reset(token)
