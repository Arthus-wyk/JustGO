"""Run the browser planning flow against Uvicorn and a disposable MySQL schema."""

import asyncio
import json
import os
import socket
import subprocess
import unittest
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import uvicorn
import httpx
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / ".uv-cache" / "travel-e2e-dist"
PLACES = {
    name: {"place_id": f"e2e-{index}", "name": name, "address": f"杭州市{name}",
           "longitude": 120.13 + index * 0.002, "latitude": 30.25, "types": [kind]}
    for index, (name, kind) in enumerate(
        [("西湖", "风景名胜"), ("灵隐寺", "风景名胜"), ("湖畔酒店", "住宿服务")]
    )
}
def guide_result(text: str) -> dict:
    places = [{"id": point["place_id"], "name": name,
               "category": "hotel" if name == "湖畔酒店" else "attraction"}
              for name, point in PLACES.items() if name in text]
    return {"text": text, "places": places, "constraints": []}


def map_search(query: str, **kwargs) -> dict:
    return {"success": True, "places": [point for name, point in PLACES.items() if name in query]}


def map_route(*args, travel_mode: str, **kwargs) -> dict:
    duration = "600s" if travel_mode == "TRANSIT" else "900s"
    return {"success": True, "duration": duration, "distance_meters": 800, "fare": 12}


def review_model_client():
    from service.utils.model_client import OpenAICompatibleClient

    def respond(request):
        messages = json.loads(request.content)["messages"]
        if "意图改写与任务拆解器" in messages[0]["content"]:
            text = next(message["content"] for message in reversed(messages) if message["role"] == "user")
            rewrite = {"rewritten_prompt": text, "tasks": [
                {"type": "edit" if "改" in text else "read", "goal": text, "day": 1}]}
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(rewrite)}, "finish_reason": "stop"}]})
        context = next(json.loads(message["content"]) for message in messages
                       if message["role"] == "system" and message["content"].startswith('{"plan_version"'))
        item = next(anchor for anchor in context["anchors"] if anchor["title"] == "西湖")
        user_text = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        tool_result = next((message for message in reversed(messages) if message["role"] == "tool"), None)
        if tool_result:
            if "改" in user_text:
                delivery = {"kind": "review", "tasks": [{"kind": "edit", "label": "编辑行程", "status": "done"}]}
            else:
                delivery = {"kind": "facts", "refs": [item["item_id"]]}
            message = {"content": json.dumps(delivery)}
            finish = "stop"
        else:
            name = "read_review_place_detail"
            arguments = {"plan_version": context["plan_version"], "item_id": item["item_id"], "day": item["day"]}
            if "改" in user_text:
                name = "apply_review_changes"
                operation = ({"action": "update_budget", "budget": 4900} if "预算" in user_text else
                             {"action": "update_activity", "item_id": item["item_id"], "duration_minutes": 120,
                              "estimated_cost": 88})
                arguments = {"plan_version": context["plan_version"], "operations": [operation]}
            message = {"tool_calls": [{"id": name, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments),
            }}]}
            finish = "tool_calls"
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": finish}]})

    return OpenAICompatibleClient("https://review.example", "fixture", transport=httpx.MockTransport(respond))


async def check_public_stdio() -> None:
    from agent.tools.context import ToolContext
    from agent.tools.dispatcher import ToolExecutor
    from infrastructure.mcp import connect_tools

    async with connect_tools(ROOT / "mcp_server.py") as registry:
        assert len(registry.names) == 26
        result = await ToolExecutor(registry).execute("list_travel_plans", {}, ToolContext(),
                                                     allowed={"list_travel_plans"})
        assert result.status == "success" and isinstance(result.data["plans"], list), result
    print("PASS public MCP stdio tool call")


def browser_flow(app) -> None:
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="e2e-assets")
    app.add_api_route("/plans/{path:path}", lambda: FileResponse(DIST / "index.html"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=5))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.05)
            if not server.started:
                raise RuntimeError("E2E API did not start")
            subprocess.run(
                ["node", str(ROOT / "frontend/tests/travelFlow.e2e.mjs"), f"http://127.0.0.1:{port}"],
                cwd=ROOT, check=True, timeout=120,
            )
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("E2E API did not shut down")


def main() -> None:
    required = ("TRAVEL_DB_HOST", "TRAVEL_DB_PORT", "TRAVEL_DB_USER", "TRAVEL_DB_PASSWORD")
    if any(key not in os.environ for key in required) or os.environ["TRAVEL_DB_HOST"] != "127.0.0.1":
        raise SystemExit("Set all TRAVEL_DB connection variables for a local disposable MySQL server.")
    if not (DIST / "index.html").is_file():
        raise SystemExit("Build the E2E frontend first. See Verify Skill.")
    # Import configuration only after selecting a schema owned by this run.
    schema = f"travel_e2e_{uuid4().hex}"
    os.environ.update(TRAVEL_DB_NAME=schema, AMAP_API_KEY="", TRAVEL_LOG_HTTP_BODY="0")
    from service.api import server
    from service.storage import travel_db
    from tests.planning_fixtures import mock_itinerary_proposal

    with travel_db.connect(database=None) as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{schema}`")
    try:
        travel_db.ensure_schema()
        asyncio.run(check_public_stdio())
        r4 = unittest.defaultTestLoader.loadTestsFromName("tests.test_review_assistant_storage.ReviewUndoMySQLTest")
        if not unittest.TextTestRunner(verbosity=2).run(r4).wasSuccessful():
            raise RuntimeError("R4 isolated MySQL checks failed")
        fixtures = {
            "service.travel.planning.analyze_guide": guide_result,
            "agent.planning.implementations.itinerary_nodes.generate_itinerary_proposal": mock_itinerary_proposal,
            "service.travel.place_matching.amap_search_places": map_search,
            "agent.planning.implementations.routes.amap_compute_route": map_route,
            "service.api.server.place_photo_url": lambda *args: None,
            "service.api.server.create_model_client": review_model_client,
            "service.api.server.generate_roadbook":
                lambda snapshot, model: {str(day): "、".join(stops) for day, stops in snapshot["days"].items()},
        }
        with ExitStack() as stack:
            for target, replacement in fixtures.items():
                stack.enter_context(patch(target, replacement))
            stack.enter_context(patch("service.config.AMAP_API_KEY", "fixture"))
            from service.travel.generation_worker import run_worker
            stop_worker = Event()
            worker = Thread(target=run_worker, args=(stop_worker,), daemon=True)
            worker.start()
            try:
                browser_flow(server.create_app(ROOT / "mcp_server.py", review_enabled=True))
            finally:
                stop_worker.set()
                worker.join(timeout=15)
                if worker.is_alive():
                    raise RuntimeError("E2E generation worker did not shut down")
        print("PASS travel planning browser flow")
    finally:
        with travel_db.connect(database=None) as conn:
            with conn.cursor() as cursor:
                cursor.execute(f"DROP DATABASE `{schema}`")


if __name__ == "__main__":
    main()
