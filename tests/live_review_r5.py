"""Opt-in R5 checks against real providers and a disposable MySQL schema."""

import argparse
import json
import os
import socket
from hashlib import sha256
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import httpx
import uvicorn

from tests.travel_e2e import ROOT


def synthetic_plan():
    """Invent a Taiwanese itinerary with public anchors and no user data."""
    from service.travel.planning import create_draft

    plan = create_draft({"destination": "台湾", "departure_city": "上海", "start_date": "2027-01-01",
                         "trip_days": 3, "travelers": 2, "budget": 10000}, "placeholder")
    plan["planning"] = {"stage": "review"}
    ximen = {"latitude": 25.042, "longitude": 121.508, "cityname": "台北市"}
    public_anchor = {"latitude": 25.0478, "longitude": 121.517, "cityname": "台北市"}
    stops = [
        (1, "ximen", "西门町", "attraction", "16:00", 90, ximen),
        (2, "start", "酒店出发", "hotel_anchor", "08:00", 0, None),
        (2, "101", "台北101", "attraction", "10:00", 90, None),
        (2, "end", "返回酒店", "hotel_anchor", "20:00", 0, None),
        (3, "public-hotel-start", "酒店出发", "hotel_anchor", "08:00", 0, public_anchor),
        (3, "public-hotel-end", "返回酒店", "hotel_anchor", "20:00", 0, public_anchor),
    ]
    plan["itinerary"] = [{"day": day, "item_id": key, "title": title, "category": category,
                          "time_of_day": time, "duration_minutes": minutes, "place": place}
                         for day, key, title, category, time, minutes, place in stops]
    plan["routes"] = [
        {"origin_item_id": "start", "destination_item_id": "101", "duration_minutes": 25, "source": "provisional_estimate"},
        {"origin_item_id": "101", "destination_item_id": "end", "duration_minutes": 30, "source": "provisional_estimate"},
    ]
    return plan


def evaluate(case_id, result, plan):
    blocks = result.get("blocks", [])
    if result.get("status") != "done":
        return False
    if case_id == "TW-07":
        days = [block for block in blocks if block["kind"] == "day" and block["day"] == 2]
        budgets = [block for block in blocks if block["kind"] == "budget"]
        expected = [item for item in plan["itinerary"] if item["day"] == 2]
        ids = {item["item_id"] for item in expected}
        routes = [route for route in plan["routes"]
                  if route["origin_item_id"] in ids and route["destination_item_id"] in ids]
        fields = ("item_id", "time_of_day", "duration_minutes")
        return (len(days) == 1 and len(budgets) == 1
                and all(budgets[0][key] == plan[key] for key in ("budget", "currency"))
                and [tuple(item.get(key) for key in fields) for item in days[0]["items"]]
                == [tuple(item.get(key) for key in fields) for item in expected]
                and days[0]["routes"] == routes and result["usage"]["map_requests"] == 0
                and not any(block["kind"] == "edit" for block in blocks))
    groups = [block for block in blocks if block["kind"] == "candidates"]
    if len(groups) != 1 or not result["usage"]["map_requests"]:
        return False
    group = groups[0]
    candidates = group["candidates"]
    return (group["city"].replace("臺", "台").removesuffix("市") == "台北"
            and 100 <= group["radius_meters"] <= 3000
            and 0 < len(candidates) == group["matched_count"] <= group["requested_count"] <= 8
            and len({place["place_id"] for place in candidates}) == len(candidates)
            and all(place["place_id"].startswith("pl_") and 0 <= place["walk_minutes"] <= 15 for place in candidates)
            and any(block["kind"] == "edit" for block in blocks) == (case_id == "TW-11"))


def check_cases(app, database, fixture, cases, report):
    from service.storage.planning_jobs import fingerprint

    source_id = "source-" + uuid4().hex
    database.save_plan({**fixture, "plan_id": source_id})

    def read(plan_id):
        plan, error = database.get_plan(plan_id)
        if error or plan is None:
            raise RuntimeError("isolated plan unavailable")
        return plan

    source_version = fingerprint(read(source_id))
    passed = True
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False, proxy_headers=False))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        deadline = monotonic() + 15
        try:
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.05)
            if not server.started:
                raise RuntimeError("isolated API startup failed")
            origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            with httpx.Client(base_url=origin, timeout=200, trust_env=False) as client:
                for case in cases:
                    plan_id = "case-" + uuid4().hex
                    database.save_plan({**fixture, "plan_id": plan_id})
                    before = read(plan_id)
                    version = fingerprint(before)
                    started = monotonic()
                    row = {"case": case["id"]}
                    try:
                        reply = client.post(f"/api/plans/{plan_id}/planning/assistant", params={"stream": "true"},
                                            json={"conversation_id": uuid4().hex, "message_id": uuid4().hex,
                                                  "plan_version": version, "text": case["message"]})
                        events = [json.loads(line) for line in reply.text.splitlines() if line]
                        result = events[-1].get("data", {}) if reply.is_success and events else {}
                        row.update(http=reply.status_code, status=result.get("status"), error=result.get("error"),
                                   run_id=result.get("run_id"), usage=result.get("usage"),
                                   passed=evaluate(case["id"], result, before))
                        row["candidates"] = [{"count": block["matched_count"], "radius_meters": block["radius_meters"]}
                                             for block in result.get("blocks", []) if block["kind"] == "candidates"]
                    except (KeyError, TypeError, ValueError, httpx.HTTPError) as exc:
                        row.update(error=type(exc).__name__, passed=False)
                    row.update(seconds=round(monotonic() - started, 2), copy_unchanged=version == fingerprint(read(plan_id)))
                    report(row)
                    passed = passed and row["passed"]
                    if not row["copy_unchanged"]:
                        raise AssertionError("read-only case changed its copy")
        finally:
            server.should_exit = True
            thread.join(timeout=15)
    result = source_version == fingerprint(read(source_id))
    report({"SOURCE_PLAN_UNCHANGED": result})
    if not result:
        raise AssertionError("read-only source changed")
    return passed


def check_tool_choice(client_config, model, report):
    from service.utils.model_client import OpenAICompatibleClient

    if not isinstance(client_config, OpenAICompatibleClient):
        raise RuntimeError("ABBA requires an OpenAI-compatible provider")
    payload = {"model": model, "temperature": 0, "stream": False,
               "messages": [{"role": "system", "content": "Use the provided read-only tool to check day 2."},
                            {"role": "user", "content": "查询第二天的行程。"}],
               "tools": [{"type": "function", "function": {"name": "read_review_day", "description": "Read a saved day",
                          "parameters": {"type": "object", "properties": {"day": {"type": "integer"}},
                                         "required": ["day"], "additionalProperties": False}}}]}
    invariant = sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    complete = True
    with httpx.Client(timeout=35, transport=httpx.HTTPTransport(retries=0),
                      headers={"Authorization": f"Bearer {client_config.api_key}"}) as client:
        for choice in ("auto", "required", "required", "auto"):
            started = monotonic()
            row = {"tool_choice": choice, "invariant_sha256": invariant}
            try:
                response = client.post(f"{client_config.base_url}/chat/completions", json={**payload, "tool_choice": choice})
                row["http"] = response.status_code
                body = response.json()
                choices = body.get("choices") if isinstance(body, dict) else None
                row["choices"] = len(choices) if isinstance(choices, list) else None
                row["tool_call"] = bool(isinstance(choices, list) and choices and
                                        isinstance(choices[0], dict) and
                                        (choices[0].get("message") or {}).get("tool_calls"))
            except (ValueError, httpx.HTTPError) as exc:
                row["error"] = type(exc).__name__
            complete = complete and "error" not in row and row.get("choices") is not None
            report({**row, "seconds": round(monotonic() - started, 2)})
    return complete


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model")
    args = parser.parse_args()
    required = ("TRAVEL_DB_HOST", "TRAVEL_DB_PORT", "TRAVEL_DB_USER", "TRAVEL_DB_PASSWORD")
    if (any(name not in os.environ for name in required) or os.environ["TRAVEL_DB_HOST"] != "127.0.0.1"
            or os.environ["TRAVEL_DB_PORT"] == "3306"):
        raise SystemExit("Use a disposable loopback MySQL instance on its own port.")
    cases = [item for item in json.loads((ROOT / "tests/taiwan_review_cases.json").read_text(encoding="utf-8"))
             if item["id"] in {"TW-07", "TW-08", "TW-11"}]
    assert len(cases) == 3
    schema = f"travel_e2e_live_{uuid4().hex}"
    os.environ.update(TRAVEL_DB_NAME=schema, TRAVEL_LOG_HTTP_BODY="0")
    from service.api.server import create_app
    from service.storage import travel_db
    from service.utils.model_client import create_model_client, get_model, validate_model
    from service.config import AMAP_API_KEY

    if not AMAP_API_KEY:
        raise SystemExit("Amap credentials are not configured.")
    model = validate_model(args.model) if args.model else get_model()
    client = create_model_client()
    fixture = synthetic_plan()
    with args.output.open("x", encoding="utf-8") as output:
        def report(row):
            line = json.dumps(row, ensure_ascii=False)
            output.write(line + "\n")
            output.flush()
            print(line, flush=True)

        with travel_db.connect(database=None) as conn, conn.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{schema}`")
        try:
            travel_db.ensure_schema()
            report({"model": model, "fixture": "synthetic-public-anchors"})
            cases_passed = check_cases(create_app(ROOT / "mcp_server.py", model, review_enabled=True),
                                       travel_db, fixture, cases, report)
            comparison_complete = check_tool_choice(client, model, report)
        finally:
            with travel_db.connect(database=None) as conn, conn.cursor() as cursor:
                cursor.execute(f"DROP DATABASE `{schema}`")
    if not cases_passed or not comparison_complete:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
