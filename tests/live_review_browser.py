"""Run TW-07 through TW-11 in Edge against isolated API and database state."""

import argparse
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import uvicorn
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from tests.live_review_r5 import synthetic_plan
from tests.travel_e2e import DIST, ROOT


def read_development():
    from service.storage import travel_db

    with travel_db.connect() as conn, conn.cursor() as cursor:
        cursor.execute("SELECT * FROM travel_plans WHERE destination IN (%s,%s)", ("台湾", "台灣"))
        rows = cursor.fetchall()
    if len(rows) != 1:
        raise RuntimeError("Expected one Taiwan development plan")
    plan = travel_db.row_to_plan(rows[0])
    print(json.dumps(plan, ensure_ascii=True, default=str))


def development_snapshot():
    env = {key: value for key, value in os.environ.items() if not key.startswith("TRAVEL_DB_")}
    result = subprocess.run([sys.executable, "-m", "tests.live_review_browser", "--read-development"],
                            cwd=ROOT, env=env, capture_output=True, check=True, timeout=20)
    return json.loads(result.stdout)


def run_browser(app, cases, output):
    app.mount("/assets", StaticFiles(directory=DIST / "assets"))
    app.add_api_route("/plans/{path:path}", lambda: FileResponse(DIST / "index.html"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False,
                                               proxy_headers=False, timeout_graceful_shutdown=5))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 15
            while not server.started and thread.is_alive() and monotonic() < deadline:
                sleep(0.05)
            if not server.started:
                raise RuntimeError("Browser test server did not start")
            return subprocess.run(
                ["node", "frontend/tests/reviewLive.e2e.mjs", f"http://127.0.0.1:{port}", str(output),
                 json.dumps(cases)], cwd=ROOT, check=False, timeout=620,
            ).returncode == 0
        finally:
            server.should_exit = True
            thread.join(timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--read-development", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.read_development:
        return read_development()
    if not args.output or args.output.exists() or not (DIST / "index.html").is_file():
        parser.error("Build the browser test frontend and provide a new --output file.")
    required = ("TRAVEL_DB_HOST", "TRAVEL_DB_PORT", "TRAVEL_DB_USER", "TRAVEL_DB_PASSWORD")
    if (any(key not in os.environ for key in required) or os.environ["TRAVEL_DB_HOST"] != "127.0.0.1"
            or os.environ["TRAVEL_DB_PORT"] == "3306"):
        parser.error("Use a separate loopback MySQL test server.")
    source = development_snapshot()
    schema = f"travel_e2e_live_{uuid4().hex}"
    os.environ.update(TRAVEL_DB_NAME=schema, TRAVEL_LOG_HTTP_BODY="0")
    from service.api.server import create_app
    from service.config import AMAP_API_KEY
    from service.storage import travel_db
    from service.storage.planning_jobs import fingerprint
    from service.utils.model_client import get_model

    if not AMAP_API_KEY:
        raise RuntimeError("Amap credentials are required")
    model = get_model()
    args.output.write_text(json.dumps({"model": model, "browser": os.getenv("TRAVEL_E2E_BROWSER", "chromium"),
                                      "external_input": "synthetic-public-anchors"}) + "\n", encoding="utf-8")

    def copies(fixture, ids):
        result = {}
        for case in ids:
            plan_id = f"{case.lower()}-{uuid4().hex}"
            travel_db.save_plan({**fixture, "plan_id": plan_id})
            result[case] = plan_id
        return result

    with travel_db.connect(database=None) as conn, conn.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE `{schema}`")
    try:
        travel_db.ensure_schema()
        with patch("service.api.server.place_photo_url", return_value=None):
            with patch("service.api.server.create_model_client", side_effect=AssertionError("Unexpected outbound model call")), \
                    patch("service.integrations.travel_amap.request_amap", return_value={"status": "1"}), \
                    patch("service.travel.map_planning.request_amap", return_value={"status": "1"}):
                edits = run_browser(create_app(ROOT / "mcp_server.py", model, review_enabled=True),
                                    copies(source, ("TW-09", "TW-10")), args.output)
            live = run_browser(create_app(ROOT / "mcp_server.py", model, review_enabled=True),
                               copies(synthetic_plan(), ("TW-07", "TW-08", "TW-11")), args.output)
    finally:
        with travel_db.connect(database=None) as conn, conn.cursor() as cursor:
            cursor.execute(f"DROP DATABASE `{schema}`")
        unchanged = fingerprint(source) == fingerprint(development_snapshot())
        with args.output.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"development_source_unchanged": unchanged}) + "\n")
    if not (edits and live and unchanged):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
