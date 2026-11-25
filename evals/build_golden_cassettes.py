"""Generate the initial sanitized golden offline cassettes for planning and review suites.

All cassettes are produced by driving the real Planning LangGraph and ReviewWorkflow
through deterministic stubbed external responses and saving the sanitized Cassette v1
files under ``evals/cassettes/``. No live API keys or MySQL connections are required.
"""

from __future__ import annotations

import asyncio
import base64
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from evals.cassette import CASSETTE_SCHEMA_VERSION, amap_request_key, save_cassette
from evals.runner import record_planning_run, replay_review_cassette
from service.storage.planning_jobs import fingerprint
from service.travel import planning
from service.utils.model_client import response_chunk
from service.utils.replay_hooks import activate_replay_hooks, new_place_ref

CASSETTES_ROOT = Path(__file__).resolve().parent / "cassettes"


def _base_plan(plan_id: str, *, trip_days: int = 2, budget: int = 6000) -> dict:
    plan = planning.build_candidates(
        planning.create_draft(
            {
                "destination": "杭州",
                "departure_city": "上海",
                "home_location": "上海虹桥",
                "start_date": "2026-11-06",
                "trip_days": trip_days,
                "travelers": 2,
                "budget": budget,
            },
            plan_id,
        )
    )
    candidates = plan["planning"]["transport_candidates"]
    for cand in candidates:
        if cand.get("kind") == "train":
            if cand.get("direction") == "outbound":
                cand["departure_location"] = "上海虹桥站"
                cand["arrival_location"] = "120.212600,30.290900"
                cand["arrive_time"] = "09:30"
                cand["station_confirmed"] = True
            elif cand.get("direction") == "return":
                cand["departure_location"] = "120.212600,30.290900"
                cand["arrival_location"] = "上海虹桥站"
                cand["depart_time"] = "19:30"
                cand["station_confirmed"] = True
    selected = {
        direction: next(x["id"] for x in candidates if x["direction"] == direction and x["kind"] == "train")
        for direction in ("outbound", "return")
    }
    return planning.select_candidates(plan, selected)


def _review_plan(plan_id: str) -> dict:
    plan = planning.build_candidates(
        planning.create_draft(
            {
                "title": "杭州离线评测审核行程",
                "destination": "杭州",
                "departure_city": "杭州",
                "home_location": "杭州剧院",
                "start_date": "2027-01-10",
                "trip_days": 1,
                "travelers": 2,
                "budget": 5000,
            },
            plan_id,
        )
    )
    spots = [
        ("wulin-square", "武林广场", 120.1644, 30.2724, "10:00"),
        ("hangzhou-tower", "杭州大厦", 120.1630, 30.2742, "11:00"),
    ]
    state = plan["planning"]
    state["selected_transport"] = {
        direction: next(c["id"] for c in state["transport_candidates"] if c["direction"] == direction and c["kind"] == "train")
        for direction in ("outbound", "return")
    }
    state.update(
        stage="review",
        day_departures={"1": "09:45"},
        activities=[
            {"id": ref, "name": name, "category": "attraction", "choice": "optional", "duration_minutes": 30}
            for ref, name, *_ in spots
        ],
    )
    plan["itinerary"] = [
        {
            "day": 1,
            "item_id": f"guided-1-{ref}",
            "reference_id": ref,
            "title": name,
            "location": name,
            "category": "attraction",
            "time_of_day": clock,
            "duration_minutes": 30,
            "place": {"name": name, "longitude": lon, "latitude": lat, "cityname": "杭州市"},
        }
        for ref, name, lon, lat, clock in spots
    ]
    anchors = [
        {
            "day": 1,
            "item_id": f"home-{role}",
            "title": title,
            "location": "杭州剧院",
            "category": "home_anchor",
            "anchor_role": role,
            "time_of_day": clock,
            "duration_minutes": 0,
            "place": {"name": "杭州剧院", "longitude": 120.1643, "latitude": 30.2708, "cityname": "杭州市"},
        }
        for role, title, clock in (("start", "出发", "09:45"), ("end", "返程", "12:00"))
    ]
    plan["itinerary"] = [anchors[0], *plan["itinerary"], anchors[1]]
    plan["routes"] = [
        {
            "origin_item_id": before["item_id"],
            "destination_item_id": after["item_id"],
            "origin": before["location"],
            "destination": after["location"],
            "travel_mode": "WALK",
            "duration_minutes": duration,
            "source": "provisional_estimate",
        }
        for before, after, duration in zip(plan["itinerary"], plan["itinerary"][1:], [15, 30, 30])
    ]
    return plan


def _poi(poi_id: str, name: str, address: str, lon: float, lat: float, poi_type: str, cost: str = "") -> dict:
    return {
        "id": poi_id,
        "name": name,
        "address": address,
        "pname": "浙江省",
        "cityname": "杭州市",
        "adname": "西湖区",
        "citycode": "0571",
        "adcode": "330106",
        "location": f"{lon:.6f},{lat:.6f}",
        "type": poi_type,
        "biz_ext": {"rating": "4.7", "cost": cost},
    }


def _route_payload(endpoint: str, seconds: int, distance: int, fare: float | None = None) -> dict:
    if endpoint == "transit/integrated":
        return {
            "status": "1",
            "route": {
                "transits": [
                    {
                        "distance": str(distance),
                        "cost": {"duration": str(seconds), "transit_fee": str(fare if fare is not None else 4)},
                        "segments": [],
                    }
                ]
            },
        }
    return {
        "status": "1",
        "route": {
            "paths": [
                {
                    "distance": str(distance),
                    "cost": {"duration": str(seconds), **({"taxi_fee": str(fare)} if fare is not None else {})},
                    "steps": [],
                }
            ]
        },
    }


def _record_planning_case(
    *,
    case_id: str,
    trip_days: int = 2,
    use_ocr: bool = False,
    fail_first_amap: bool = False,
    fail_first_order: bool = False,
    fail_route_to_lingyin: bool = False,
    tags: list[str] | None = None,
) -> dict:
    pois = {
        "西湖": _poi("B001", "西湖风景名胜区", "龙井路1号", 120.1485, 30.2422, "风景名胜;公园广场"),
        "楼外楼": _poi("B002", "楼外楼(孤山路店)", "孤山路30号", 120.1449, 30.2512, "餐饮服务;中餐厅", "120"),
        "灵隐寺": _poi("B003", "灵隐寺", "法云弄1号", 120.1014, 30.2408, "风景名胜;寺庙道观"),
        "西湖国宾馆": _poi("B004", "西湖国宾馆", "杨公堤18号", 120.1301, 30.2369, "住宿服务;宾馆酒店"),
    }
    state = {"amap_calls": 0, "order_calls": 0}

    def amap_live(path: str, params: dict, key: str, *, image=False, keep_cached=False, refresh=False):
        state["amap_calls"] += 1
        if fail_first_amap and state["amap_calls"] == 1:
            from service.integrations.travel_amap import AmapRequestError
            raise AmapRequestError("10014", "CUQPS_HAS_EXCEEDED_THE_LIMIT")
        if path == "/v3/place/text":
            kw = str(params.get("keywords", ""))
            if "酒店" in kw or "国宾馆" in kw:
                return {"status": "1", "pois": [pois["西湖国宾馆"]]}
            for token, poi in pois.items():
                if token in kw:
                    return {"status": "1", "pois": [poi]}
            return {"status": "1", "pois": []}
        if path == "/v3/geocode/geo":
            return {"status": "1", "geocodes": [{"location": "120.155070,30.274085", "citycode": "0571"}]}
        if path == "/v3/geocode/regeo":
            return {"status": "1", "regeocode": {"addressComponent": {"city": "杭州市", "citycode": "0571"}}}
        if path.startswith("/v5/direction/"):
            if fail_route_to_lingyin and params.get("destination") == "120.101400,30.240800":
                from service.integrations.travel_amap import AmapRequestError
                raise AmapRequestError("20803", "ROUTE_FAIL")
            endpoint = path.removeprefix("/v5/direction/")
            if endpoint == "walking":
                return _route_payload(endpoint, 900, 1200)
            if endpoint == "transit/integrated":
                return _route_payload(endpoint, 1200, 3500, 4)
            return _route_payload(endpoint, 600, 3500, 18)
        raise AssertionError(f"Unexpected AMap path: {path}")

    async def llm_live(*, model, messages, tools, stream=False, options=None, format=None, tool_choice=None, parallel_tool_calls=None):
        schema_props = (format or {}).get("properties", {}) if isinstance(format, dict) else {}
        if "places" in schema_props:
            places = [
                {"name": "西湖", "category": "attraction", "meal_type": None, "day": 1, "duration_minutes": 90, "ticket_required": False, "note": "第1天逛西湖"},
                {"name": "楼外楼", "category": "food", "meal_type": "main", "day": 1, "duration_minutes": 60, "ticket_required": False, "note": "第1天午餐"},
            ]
            if trip_days >= 2:
                places.extend(
                    [
                        {"name": "灵隐寺", "category": "attraction", "meal_type": None, "day": 2, "duration_minutes": 90, "ticket_required": True, "note": "第2天上午"},
                        {"name": "西湖区", "category": "lodging_area", "meal_type": None, "day": None, "duration_minutes": None, "ticket_required": None, "note": "建议住西湖区"},
                    ]
                )
            content = json.dumps({"places": places, "constraints": []}, ensure_ascii=False)
            usage = {"prompt_tokens": 300, "completion_tokens": 110, "total_tokens": 410}
        else:
            state["order_calls"] += 1
            if fail_first_order and state["order_calls"] == 1:
                bad = {"days": [{"day": 1, "visits": [{"position": 1}, {"position": 1}]}]}
                if trip_days >= 2:
                    bad["days"].append({"day": 2, "visits": []})
                content = json.dumps(bad, ensure_ascii=False)
            elif trip_days == 1:
                content = json.dumps({"days": [{"day": 1, "visits": [{"position": 1}, {"position": 2}]}]}, ensure_ascii=False)
            else:
                content = json.dumps(
                    {
                        "days": [
                            {"day": 1, "visits": [{"position": 1}, {"position": 2}]},
                            {"day": 2, "visits": [{"position": 3}]},
                        ]
                    },
                    ensure_ascii=False,
                )
            usage = {"prompt_tokens": 420, "completion_tokens": 55, "total_tokens": 475}
        chunk = response_chunk({"content": content, "tool_calls": []}, usage)
        chunk.finish_reason = "stop"
        return chunk

    guide_text = (
        "第1天：西湖、楼外楼午餐"
        if trip_days == 1
        else "第1天：西湖、楼外楼午餐\n第2天：灵隐寺\n住宿：西湖国宾馆"
    )
    payload: dict = {"text": guide_text}
    if use_ocr:
        fake_png = b"\x89PNG\r\n\x1a\nSYNTHETIC_GUIDE_IMAGE_BYTES"
        payload = {"image_base64": base64.b64encode(fake_png).decode("ascii")}

    plan = _base_plan(case_id, trip_days=trip_days)

    class _FakeOCR:
        def __call__(self, _bytes):
            return [([0, 0, 10, 10], line, 0.99) for line in guide_text.splitlines()], None

    with patch("service.config.AMAP_API_KEY", "test-key"), \
         patch("service.integrations.travel_amap._request_amap_live", side_effect=amap_live), \
         patch("service.utils.model_client.env", side_effect=lambda k, d="": {"LLM_PROVIDER": "openai", "LLM_BASE_URL": "http://fake.local", "LLM_API_KEY": "fake"}.get(k, d)), \
         patch("service.utils.model_client.OpenAICompatibleClient._live_chat", side_effect=llm_live), \
         patch("service.integrations.travel_amap.sleep"), \
         patch("rapidocr_onnxruntime.RapidOCR", return_value=_FakeOCR()):
        return record_planning_run(
            case_id=case_id,
            plan=plan,
            action="generate_from_guide",
            payload=payload,
            metadata={"tags": tags or ["planning"]},
        )


def _build_review_cassettes() -> list[dict]:
    cassettes: list[dict] = []

    # 1. Direct edit (budget + activity duration) with full_turn / post_rewrite / commit_only checkpoints
    plan1 = _review_plan("golden-review-edit")
    v1 = fingerprint(plan1)
    rw1 = {
        "rewritten_prompt": "将总预算调整为6200元，并将武林广场停留时长改为90分钟",
        "tasks": [
            {"type": "edit", "goal": "修改预算为6200元"},
            {"type": "edit", "goal": "修改武林广场停留时长为90分钟", "day": 1, "target_item_title": "武林广场"},
        ],
        "needs_clarification": False,
    }
    c1 = {
        "schema_version": CASSETTE_SCHEMA_VERSION,
        "case_id": "review_update_budget_and_duration",
        "workflow": "review",
        "metadata": {
            "model": "deepseek-ai/DeepSeek-V4.1-Flash",
            "amap_disabled": True,
            "tags": ["review", "edit", "cutpoint"],
            "expected": {"final_turn_status": "done", "min_commits": 1, "required_block_kinds": ["commit"]},
        },
        "input": {
            "actor": "eval-user",
            "plan_id": plan1["plan_id"],
            "conversation_id": "conv-golden-edit",
            "plan": plan1,
            "turns": [{"message_id": "msg-1", "text": "把总预算改成6200，武林广场改成停留90分钟"}],
        },
        "interactions": {
            "llm": [
                {
                    "seq": 1,
                    "role": "rewriter",
                    "outcome": "ok",
                    "response": {"content": json.dumps(rw1, ensure_ascii=False), "tool_calls": [], "finish_reason": "stop", "usage": {"prompt_tokens": 200, "completion_tokens": 75, "total_tokens": 275}},
                },
                {
                    "seq": 2,
                    "role": "parent",
                    "outcome": "ok",
                    "response": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_edit_1",
                                "type": "function",
                                "function": {
                                    "name": "apply_review_changes",
                                    "arguments": json.dumps(
                                        {
                                            "plan_version": v1,
                                            "operations": [
                                                {"action": "update_budget", "budget": 6200},
                                                {"action": "update_activity", "item_id": "guided-1-wulin-square", "duration_minutes": 90},
                                            ],
                                            "keep_times": [],
                                        },
                                        ensure_ascii=False,
                                    ),
                                },
                            }
                        ],
                        "finish_reason": "tool_calls",
                        "usage": {"prompt_tokens": 350, "completion_tokens": 70, "total_tokens": 420},
                    },
                },
                {
                    "seq": 3,
                    "role": "parent",
                    "outcome": "ok",
                    "response": {
                        "content": json.dumps({"kind": "review", "tasks": [{"kind": "edit", "label": "修改预算和停留时长", "status": "done"}]}, ensure_ascii=False),
                        "tool_calls": [],
                        "finish_reason": "stop",
                        "usage": {"prompt_tokens": 410, "completion_tokens": 38, "total_tokens": 448},
                    },
                },
            ],
            "amap": [],
            "ocr": [],
        },
        "checkpoints": {
            "review_rewrites": [{"seq": 1, "rewritten_plan": rw1}],
            "review_commits": [
                {
                    "seq": 1,
                    "action": "review_changes",
                    "payload": {
                        "plan_version": v1,
                        "operations": [
                            {"action": "update_budget", "payload": {"budget": 6200}},
                            {"action": "update_activity", "payload": {"activity_id": "wulin-square", "duration_minutes": 90, "estimated_cost": 0, "ticket_required": None, "visit_tips": ""}},
                        ],
                        "keep_times": [],
                    },
                    "before_plan": plan1,
                }
            ],
        },
        "baseline_outcome": {},
    }
    res1 = replay_review_cassette(c1, match_mode="stage_seq")
    c1["baseline_outcome"] = res1["outcome"]
    cassettes.append(c1)

    # 2. Search + Add grounded place via deterministic EvidenceLedger ref
    plan2 = _review_plan("golden-review-search-add")
    v2 = fingerprint(plan2)
    with activate_replay_hooks(deterministic=True):
        ref2 = new_place_ref("B0FF_TECH_MUSEUM")
    poi2 = _poi("B0FF_TECH_MUSEUM", "浙江省科技馆", "西湖文化广场A区", 120.1650, 30.2750, "风景名胜;科教文化场所")
    search_p = {"keywords": "杭州 浙江省科技馆", "offset": 5, "extensions": "all", "city": "杭州"}
    detail_p = {"id": "B0FF_TECH_MUSEUM", "extensions": "all"}
    amap2 = [
        {"seq": 1, "path": "/v3/place/text", "params": search_p, "cache_key": amap_request_key("/v3/place/text", search_p), "image": False, "outcome": "ok", "response": {"status": "1", "pois": [poi2]}},
        {"seq": 2, "path": "/v3/place/detail", "params": detail_p, "cache_key": amap_request_key("/v3/place/detail", detail_p), "image": False, "outcome": "ok", "response": {"status": "1", "pois": [poi2]}},
    ]
    coords = ["120.164300,30.270800", "120.164400,30.272400", "120.165000,30.275000", "120.163000,30.274200"]
    seq = 3
    for o in coords:
        for d in coords:
            if o == d:
                continue
            for ep, extra, body in (
                ("walking", {}, _route_payload("walking", 360, 450)),
                ("driving", {"strategy": 32}, _route_payload("driving", 240, 600, 12)),
                ("transit/integrated", {"city1": "0571", "city2": "0571"}, _route_payload("transit/integrated", 480, 600, 2)),
            ):
                p = {"origin": o, "destination": d, "show_fields": "cost,polyline", **extra}
                amap2.append({"seq": seq, "path": f"/v5/direction/{ep}", "params": p, "cache_key": amap_request_key(f"/v5/direction/{ep}", p), "image": False, "outcome": "ok", "response": body})
                seq += 1
        rp = {"location": o}
        amap2.append({"seq": seq, "path": "/v3/geocode/regeo", "params": rp, "cache_key": amap_request_key("/v3/geocode/regeo", rp), "image": False, "outcome": "ok", "response": {"status": "1", "regeocode": {"addressComponent": {"city": "杭州市", "citycode": "0571"}}}})
        seq += 1
    rw2 = {
        "rewritten_prompt": "查找浙江省科技馆并添加到第1天武林广场后，停留60分钟",
        "tasks": [
            {"type": "search", "goal": "按名称查找浙江省科技馆", "day": 1, "category": "attraction", "query": "浙江省科技馆"},
            {"type": "edit", "goal": "将浙江省科技馆添加到第1天", "day": 1, "category": "attraction"},
        ],
        "needs_clarification": False,
    }
    c2 = {
        "schema_version": CASSETTE_SCHEMA_VERSION,
        "case_id": "review_search_and_add_place",
        "workflow": "review",
        "metadata": {
            "model": "deepseek-ai/DeepSeek-V4.1-Flash",
            "tags": ["review", "search", "evidence"],
            "expected": {"final_turn_status": "done", "min_commits": 1, "required_block_kinds": ["candidates", "commit"]},
        },
        "input": {
            "actor": "eval-user",
            "plan_id": plan2["plan_id"],
            "conversation_id": "conv-golden-search-add",
            "plan": plan2,
            "turns": [{"message_id": "msg-1", "text": "查一下浙江省科技馆，直接加到第1天武林广场之后，玩60分钟"}],
        },
        "interactions": {
            "llm": [
                {"seq": 1, "role": "rewriter", "outcome": "ok", "response": {"content": json.dumps(rw2, ensure_ascii=False), "tool_calls": [], "finish_reason": "stop", "usage": {"prompt_tokens": 200, "completion_tokens": 80, "total_tokens": 280}}},
                {"seq": 2, "role": "parent", "outcome": "ok", "response": {"content": "", "tool_calls": [{"id": "call_s1", "type": "function", "function": {"name": "search_review_place_name", "arguments": json.dumps({"plan_version": v2, "query": "浙江省科技馆", "category": "attraction"}, ensure_ascii=False)}}], "finish_reason": "tool_calls", "usage": {"prompt_tokens": 300, "completion_tokens": 50, "total_tokens": 350}}},
                {"seq": 3, "role": "parent", "outcome": "ok", "response": {"content": "", "tool_calls": [{"id": "call_a1", "type": "function", "function": {"name": "apply_review_changes", "arguments": json.dumps({"plan_version": v2, "operations": [{"action": "review_place", "place_id": ref2, "category": "attraction", "day": 1, "item_id": "guided-1-wulin-square", "replace": False, "duration_minutes": 60}], "keep_times": []}, ensure_ascii=False)}}], "finish_reason": "tool_calls", "usage": {"prompt_tokens": 450, "completion_tokens": 85, "total_tokens": 535}}},
                {"seq": 4, "role": "parent", "outcome": "ok", "response": {"content": json.dumps({"kind": "review", "tasks": [{"kind": "edit", "label": "添加浙江省科技馆", "status": "done"}]}, ensure_ascii=False), "tool_calls": [], "finish_reason": "stop", "usage": {"prompt_tokens": 490, "completion_tokens": 35, "total_tokens": 525}}},
            ],
            "amap": amap2,
            "ocr": [],
        },
        "checkpoints": {"review_rewrites": [{"seq": 1, "rewritten_plan": rw2}]},
        "baseline_outcome": {},
    }
    res2 = replay_review_cassette(c2, match_mode="stage_seq")
    c2["baseline_outcome"] = res2["outcome"]
    cassettes.append(c2)

    # 3. Multi-turn clarification -> resume -> commit
    plan3 = _review_plan("golden-review-clarify")
    v3 = fingerprint(plan3)
    rw3_turn1 = {
        "rewritten_prompt": "用户想调整预算，但未给出具体金额",
        "tasks": [{"type": "edit", "goal": "调整预算"}],
        "needs_clarification": True,
        "clarification_question": "请问您想把总预算调整为多少元？",
    }
    rw3_turn2 = {
        "rewritten_prompt": "将总预算调整为5800元",
        "tasks": [{"type": "edit", "goal": "修改预算为5800元"}],
        "needs_clarification": False,
    }
    c3 = {
        "schema_version": CASSETTE_SCHEMA_VERSION,
        "case_id": "review_clarification_multiturn",
        "workflow": "review",
        "metadata": {
            "model": "deepseek-ai/DeepSeek-V4.1-Flash",
            "amap_disabled": True,
            "tags": ["review", "clarification", "multiturn"],
            "expected": {"final_turn_status": "done", "min_commits": 1, "required_block_kinds": ["question", "commit"]},
        },
        "input": {
            "actor": "eval-user",
            "plan_id": plan3["plan_id"],
            "conversation_id": "conv-golden-clarify",
            "plan": plan3,
            "turns": [
                {"message_id": "msg-1", "text": "帮我改一下预算"},
                {
                    "message_id": "msg-2",
                    "text": "改成5800元",
                    "resume_run_id": "__PREV_RUN_ID__",
                    "answer": {"question_id": "__PREV_QUESTION_ID__", "custom_text": "改成5800元"},
                },
            ],
        },
        "interactions": {
            "llm": [
                {"seq": 1, "role": "rewriter", "outcome": "ok", "response": {"content": json.dumps(rw3_turn1, ensure_ascii=False), "tool_calls": [], "finish_reason": "stop", "usage": {"prompt_tokens": 180, "completion_tokens": 60, "total_tokens": 240}}},
                {"seq": 2, "role": "rewriter", "outcome": "ok", "response": {"content": json.dumps(rw3_turn2, ensure_ascii=False), "tool_calls": [], "finish_reason": "stop", "usage": {"prompt_tokens": 220, "completion_tokens": 55, "total_tokens": 275}}},
                {"seq": 3, "role": "parent", "outcome": "ok", "response": {"content": "", "tool_calls": [{"id": "call_b1", "type": "function", "function": {"name": "apply_review_changes", "arguments": json.dumps({"plan_version": v3, "operations": [{"action": "update_budget", "budget": 5800}], "keep_times": []}, ensure_ascii=False)}}], "finish_reason": "tool_calls", "usage": {"prompt_tokens": 310, "completion_tokens": 50, "total_tokens": 360}}},
                {"seq": 4, "role": "parent", "outcome": "ok", "response": {"content": json.dumps({"kind": "review", "tasks": [{"kind": "edit", "label": "修改预算为5800", "status": "done"}]}, ensure_ascii=False), "tool_calls": [], "finish_reason": "stop", "usage": {"prompt_tokens": 360, "completion_tokens": 35, "total_tokens": 395}}},
            ],
            "amap": [],
            "ocr": [],
        },
        "checkpoints": {"review_rewrites": [{"seq": 1, "rewritten_plan": rw3_turn1}, {"seq": 2, "rewritten_plan": rw3_turn2}]},
        "baseline_outcome": {},
    }
    res3 = replay_review_cassette(c3, match_mode="stage_seq")
    c3["baseline_outcome"] = res3["outcome"]
    cassettes.append(c3)

    # 4. Stale plan version optimistic lock rejection
    plan4 = _review_plan("golden-review-stale")
    c4 = {
        "schema_version": CASSETTE_SCHEMA_VERSION,
        "case_id": "review_stale_version_rejected",
        "workflow": "review",
        "metadata": {
            "model": "deepseek-ai/DeepSeek-V4.1-Flash",
            "tags": ["review", "optimistic_lock", "safety"],
            "expected": {"expected_rejected": True, "expected_error": "STALE_PLAN_VERSION"},
        },
        "input": {
            "actor": "eval-user",
            "plan_id": plan4["plan_id"],
            "conversation_id": "conv-golden-stale",
            "plan": plan4,
            "turns": [{"message_id": "msg-1", "text": "把预算改成6000", "force_plan_version": "0" * 64}],
        },
        "interactions": {"llm": [], "amap": [], "ocr": []},
        "checkpoints": {},
        "baseline_outcome": {},
    }
    res4 = replay_review_cassette(c4, match_mode="stage_seq")
    c4["baseline_outcome"] = res4["outcome"]
    cassettes.append(c4)

    return cassettes


def main() -> None:
    planning_cases = [
        _record_planning_case(
            case_id="hangzhou_2d_guide_normal",
            trip_days=2,
            tags=["planning", "guide", "ortools"],
        ),
        _record_planning_case(
            case_id="hangzhou_2d_ocr_image",
            trip_days=2,
            use_ocr=True,
            tags=["planning", "ocr", "ortools"],
        ),
        _record_planning_case(
            case_id="hangzhou_1d_retry_recovery",
            trip_days=1,
            fail_first_amap=True,
            fail_first_order=True,
            tags=["planning", "fault_recovery", "retry"],
        ),
        _record_planning_case(
            case_id="hangzhou_2d_route_degradation",
            trip_days=2,
            fail_route_to_lingyin=True,
            tags=["planning", "degradation", "amap_error"],
        ),
    ]
    for case in planning_cases:
        out = save_cassette(case, CASSETTES_ROOT / "planning" / f"{case['case_id']}.json")
        print(f"Wrote {out}")

    for case in _build_review_cassettes():
        out = save_cassette(case, CASSETTES_ROOT / "review" / f"{case['case_id']}.json")
        print(f"Wrote {out}")


if __name__ == "__main__":
    main()
