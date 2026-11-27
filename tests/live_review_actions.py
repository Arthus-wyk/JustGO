"""R9 手动启动的浏览器验收入口。

使用当前源码启动 API 和 Vite，只向已配置的模型与高德发送公开合成行程。
每次测试创建专用 MySQL schema，结束后清理并保留脱敏验收输出。
"""

import argparse
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx

from tests.travel_e2e import ROOT


def public_review_plan(plan_id: str) -> dict:
    """构造包含可删除地点和真实地图锚点的合成行程，覆盖查询与批量编辑。"""
    from service.travel.planning import build_candidates, create_draft

    plan = build_candidates(create_draft({
        "title": "杭州公开合成验证行程", "destination": "杭州", "departure_city": "杭州",
        "home_location": "杭州剧院",
        "start_date": "2027-01-10", "trip_days": 1, "travelers": 2, "budget": 5000,
    }, plan_id))
    spots = [
        ("wulin-square", "武林广场", 120.1644, 30.2724, "10:00"),
        ("hangzhou-tower", "杭州大厦", 120.1630, 30.2742, "11:00"),
    ]
    planning = plan["planning"]
    planning["selected_transport"] = {
        direction: next(candidate["id"] for candidate in planning["transport_candidates"]
                        if candidate["direction"] == direction and candidate["kind"] == "train")
        for direction in ("outbound", "return")
    }
    planning.update(stage="review", day_departures={"1": "09:45"}, activities=[
        {"id": ref, "name": name, "category": "attraction", "choice": "optional", "duration_minutes": 30}
        for ref, name, *_ in spots
    ])
    plan["itinerary"] = [
        {"day": 1, "item_id": f"guided-1-{ref}", "reference_id": ref, "title": name, "location": name,
         "category": "attraction", "time_of_day": clock, "duration_minutes": 30,
         "place": {"name": name, "longitude": lon, "latitude": lat, "cityname": "杭州市"}}
        for ref, name, lon, lat, clock in spots
    ]
    anchors = [{
        "day": 1, "item_id": f"home-{role}", "title": title, "location": "杭州剧院",
        "category": "home_anchor", "anchor_role": role, "time_of_day": clock, "duration_minutes": 0,
        "place": {"name": "杭州剧院", "longitude": 120.1643, "latitude": 30.2708, "cityname": "杭州市"},
    } for role, title, clock in (("start", "出发", "09:45"), ("end", "返程", "12:00"))]
    plan["itinerary"] = [anchors[0], *plan["itinerary"], anchors[1]]
    plan["routes"] = [{
        "origin_item_id": before["item_id"], "destination_item_id": after["item_id"],
        "origin": before["location"], "destination": after["location"], "travel_mode": "WALK",
        "duration_minutes": duration, "source": "provisional_estimate",
    } for before, after, duration in zip(plan["itinerary"], plan["itinerary"][1:], [15, 30, 30])]
    return plan


def loopback_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_ready(process: subprocess.Popen, url: str) -> None:
    deadline = monotonic() + 22
    while process.poll() is None and monotonic() < deadline:
        try:
            if httpx.get(url, timeout=1, trust_env=False).status_code == 200:
                return
        except httpx.TransportError:
            pass
        sleep(0.2)
    raise RuntimeError("The application did not start. See the .app.log file")


def report(output: Path, data: dict) -> None:
    with output.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(data, ensure_ascii=False) + "\n")


def run_app(output: Path, plan_id: str, scenario: str = "mixed") -> None:
    """使用仓库正常入口启动前后端，并在 Playwright 完成或失败后关闭进程。"""
    api_port, web_port = loopback_port(), loopback_port()
    api, web = f"http://127.0.0.1:{api_port}", f"http://127.0.0.1:{web_port}"
    processes = []
    with output.with_suffix(".app.log").open("xb") as log:
        try:
            processes.append(subprocess.Popen(
                [sys.executable, "api_server.py", "--port", str(api_port)], cwd=ROOT, stdout=log,
                stderr=subprocess.STDOUT,
            ))
            wait_ready(processes[0], f"{api}/api/health")
            processes.append(subprocess.Popen(
                ["node", "node_modules/vite/bin/vite.js", "--host", "127.0.0.1", "--port", str(web_port), "--strictPort"],
                cwd=ROOT / "frontend", stdout=log, stderr=subprocess.STDOUT,
                env={**os.environ, "VITE_API_BASE": api},
            ))
            wait_ready(processes[1], web)
            subprocess.run(["node", "frontend/tests/reviewActions.e2e.mjs", web, api, plan_id, str(output), scenario],
                           cwd=ROOT, check=True, timeout=580)
        finally:
            for process in reversed(processes):
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=8)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--scenario", choices=("mixed", "focused"), default="mixed")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists() or output.with_suffix(".app.log").exists() or not output.parent.is_dir():
        parser.error("Provide a new output path inside an existing directory.")
    required = ("TRAVEL_DB_HOST", "TRAVEL_DB_PORT", "TRAVEL_DB_USER", "TRAVEL_DB_PASSWORD")
    if any(key not in os.environ for key in required) or os.environ["TRAVEL_DB_HOST"] != "127.0.0.1":
        parser.error("Use a disposable MySQL server at 127.0.0.1 and set all TRAVEL_DB connection variables.")
    if os.environ["TRAVEL_DB_PORT"] == "3306":
        parser.error("Use a separate MySQL test port; the normal development instance is not used.")

    schema = f"travel_e2e_r9_{uuid4().hex}"
    os.environ.update(TRAVEL_DB_NAME=schema, TRAVEL_LOG_HTTP_BODY="0", TRAVEL_LOG_MODEL_BODY="0")
    from service.config import AMAP_API_KEY, get_env_or_dotenv
    from service.storage import travel_db
    from service.storage.planning_jobs import fingerprint
    from service.utils.model_client import get_model

    report(output, {"case": "r9", "external_inputs": "public Hangzhou waypoints and synthetic plan",
                    "model": get_model(), "provider": get_env_or_dotenv("LLM_PROVIDER"),
                    "browser": os.getenv("TRAVEL_E2E_BROWSER", "chromium")})
    if not AMAP_API_KEY or not get_env_or_dotenv("LLM_PROVIDER"):
        report(output, {"phase": "config", "passed": False, "error": "Amap and configured model required"})
        raise SystemExit("Amap and model configuration are required")
    with travel_db.connect(database=None) as connection, connection.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE `{schema}`")
    try:
        source_id = "r9-source-" + uuid4().hex
        plan_id = "r9-case-" + uuid4().hex
        source = public_review_plan(source_id)
        travel_db.save_plan(source)
        travel_db.save_plan({**source, "plan_id": plan_id})
        source_version = fingerprint(travel_db.get_plan(source_id)[0])
        run_app(output, plan_id, args.scenario)
        rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        expected = next(row for row in rows if row.get("phase") == "confirmed")
        saved, error = travel_db.get_plan(plan_id)
        if error or not saved or fingerprint(saved) != expected["version"]:
            raise AssertionError("Direct MySQL version did not match the browser result")
        matches = [item for item in saved["itinerary"] if item.get("title") == expected["selected"]
                   and item.get("category") == ("food" if args.scenario == "mixed" else "attraction") and item.get("day") == 1]
        if (saved["budget"] != (6200 if args.scenario == "mixed" else 5000) or len(matches) != 1
                or (args.scenario == "mixed" and any(item.get("reference_id") == "hangzhou-tower" for item in saved["itinerary"]))
                or fingerprint(travel_db.get_plan(source_id)[0]) != source_version):
            raise AssertionError("Direct MySQL CRUD readback did not match the requested batch")
        report(output, {"phase": "mysql", "passed": True, "version": expected["version"],
                        "selected_poi": matches[0]["place"]["place_id"], "source_unchanged": True})
    except Exception as exc:
        report(output, {"phase": "runner", "passed": False, "error": type(exc).__name__})
        raise
    finally:
        with travel_db.connect(database=None) as connection, connection.cursor() as cursor:
            cursor.execute(f"DROP DATABASE `{schema}`")


if __name__ == "__main__":
    main()
