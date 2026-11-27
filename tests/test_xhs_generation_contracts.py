"""阶段 1 的生成入口、节点恢复和录制回放验收。"""

from pathlib import Path
from unittest.mock import patch

import pytest

from agent.planning.runtime import xhs_graph
from evals.player import CassettePlayer
from evals.recorder import CassetteRecorder
from service.api import server
from service.integrations.xiaohongshu import search_xhs_text
from service.travel import planning
from service.utils.replay_hooks import activate_replay_hooks
from test_xhs_candidate_storage import isolated_db


def trip():
    return {"destination": "上海", "departure_city": "杭州",
            "start_date": "2026-11-28", "end_date": "2026-11-30"}


def test_transport_selection_accepts_only_rail_air_and_valid_times():
    plan = planning.build_candidates(trip())
    candidates = plan["planning"]["transport_candidates"]
    assert {item["kind"] for item in candidates} == {"train", "flight"}
    ids = {direction: next(item["id"] for item in candidates if item["direction"] == direction)
           for direction in ("outbound", "return")}
    chosen = planning.select_candidates(plan, {**ids, "arrive_time": "11:00", "depart_time": "18:00"})
    picked = {item["direction"]: item for item in chosen["planning"]["transport_candidates"]
              if item["id"] in ids.values()}
    assert picked["outbound"]["arrive_time"] == "11:00"
    assert picked["return"]["depart_time"] == "18:00"
    assert xhs_graph.coordinate({"plan": chosen}) == {"trip_days": 3}
    with pytest.raises(ValueError, match="HH:MM"):
        planning.select_candidates(plan, {**ids, "arrive_time": "24:00"})


def test_auto_graph_restores_dining_node_without_replaying_anchor(monkeypatch):
    # 用无外部副作用的节点替身验证 LangGraph 的真实入口和恢复顺序。
    stages = xhs_graph.XHS_STAGES
    handlers = {stage: lambda state: {} for stage in stages[1:]}
    monkeypatch.setattr(xhs_graph, "XHS_GRAPH", xhs_graph.build_xhs_graph(handlers))
    events = []
    def record(stage, state):
        events.append(stage)

    anchor = stages.index("xhs_select_dining_anchors")
    result = xhs_graph.run_xhs_generation(trip(), {}, progress=record, resume={
        "plan": trip(), "trace": list(stages[:anchor + 1]),
        "resume_stage": "xhs_mount_dining",
    })
    assert events == ["xhs_mount_dining", "xhs_final_audit"]
    assert result["trace"] == list(stages)


def test_generation_api_sends_legacy_and_explicit_modes_to_storage(monkeypatch):
    app = server.create_app(Path("api_server.py"))
    submit = next(route.endpoint for route in app.routes if route.path.endswith("/generation")
                  and "POST" in route.methods)
    monkeypatch.setenv("TRAVEL_XHS_GENERATION", "on")
    auto = {"mode": "xhs_auto", "model": server.AVAILABLE_MODELS[0],
            "pace": "moderate", "hotel_strategy": "multi"}
    with patch.object(server.planning_jobs, "create_job", return_value=("job", None)) as create:
        submit("plan", {"image_base64": "YWJj"}, retry=False)
        submit("plan", {"text": "西湖"}, retry=False)
        submit("plan", auto, retry=False)
    assert [call.args[1] for call in create.call_args_list] == [
        {"image_base64": "YWJj"}, {"text": "西湖"}, auto,
    ]


def test_xhs_list_and_detail_replay_has_no_native_client():
    recorder = CassetteRecorder()
    search = {"data": {"items": [{"model_type": "note", "id": "example", "xsec_token": "test-only"}]}}
    detail = {"data": {"items": [{"note_card": {"title": "攻略", "desc": "介绍"}}]}}
    recorder.handle_xhs("search", ["杭州", 1, 0], lambda: search)
    recorder.handle_xhs("detail", ["example"], lambda: detail)
    assert "xsec_token" not in recorder.xhs[0]["response"]["data"]["items"][0]
    player = CassettePlayer({"interactions": {"xhs": recorder.xhs}})
    with activate_replay_hooks(xhs=player), patch(
        "service.integrations.xiaohongshu.get_xhs_client", side_effect=AssertionError("应离线回放")
    ):
        result = search_xhs_text("杭州")
    assert result.results[0].text == "介绍"


def test_auto_task_retry_and_success_commit_in_mysql(isolated_db, monkeypatch):
    from service.storage import planning_jobs, review_checkpoints, travel_db
    from service.travel import generation_jobs

    _, connect, _ = isolated_db
    monkeypatch.setattr(planning_jobs, "connect", connect)
    planning_jobs.ensure_jobs.cache_clear()
    review_checkpoints.ensure_review_checkpoints.cache_clear()
    plan_id = "test-generation-contract"
    source = planning.create_draft({**trip(), "travelers": 1, "budget": 500}, plan_id)
    source["itinerary"] = [{"item_id": "old", "day": 1, "category": "attraction"}]
    source["budget_items"] = [{"amount": 100}]
    source["planning"].update(stage="review", purchases=[{"amount": 100}], roadbook={"old": True})
    payload = {"mode": "xhs_auto", "pace": "active", "hotel_strategy": "multi"}
    try:
        travel_db.save_plan(source)
        review_checkpoints.offer("old-card", plan_id, "test", {})
        job_id, original = planning_jobs.create_job(plan_id, payload)
        assert planning_jobs.read_job(plan_id)["mode"] == "xhs_auto"
        lease = planning_jobs.claim_job("worker")
        planning_jobs.update_job(plan_id, job_id, "failed", "failed", lease=lease)
        assert travel_db.get_plan(plan_id)[0]["budget_items"] == [{"amount": 100}]
        retry_id, _ = planning_jobs.create_job(plan_id, {**payload, "pace": "relaxed"}, retry=True)
        lease = planning_jobs.claim_job("worker")
        assert lease["payload"] == payload
        generated = {**original, "planning": {**original["planning"], "generation_warnings": ["地图兜底"]}}
        with patch.object(xhs_graph, "run_xhs_generation", return_value={"plan": generated}):
            generation_jobs.execute_claimed_job(lease)
        job = planning_jobs.read_job(plan_id)
        saved, error = travel_db.get_plan(plan_id)
        assert not error and job["job_id"] == retry_id and job["status"] == "completed"
        assert job["warning"] == "地图兜底"
        assert saved["pace"] == "active" and saved["budget"] == 500
        assert saved["budget_items"] == saved["planning"]["purchases"] == []
        assert saved["planning"]["hotel_strategy"] == "multi"
        assert "roadbook" not in saved["planning"]
        with connect() as conn, conn.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) AS count FROM review_checkpoints WHERE plan_id=%s", (plan_id,))
            assert cursor.fetchone()["count"] == 0
    finally:
        planning_jobs.ensure_jobs.cache_clear()
        review_checkpoints.ensure_review_checkpoints.cache_clear()
