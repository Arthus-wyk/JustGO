"""Verify the retained route assistant endpoint while the agent is offline."""

import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from service.api.server import create_app, main
from service.storage.planning_jobs import fingerprint


class ReviewAssistantHttpTest(unittest.TestCase):
    def test_cli_enables_assistant_on_loopback_by_default(self):
        for arguments, enabled in (
            ([], True),
            (["--host", "::1"], True),
            (["--no-review-assistant-local"], False),
            (["--host", "0.0.0.0"], False),
        ):
            with self.subTest(arguments=arguments), patch("sys.argv", ["api_server.py", *arguments]), \
                    patch("service.api.server.planning_jobs.recover_jobs"), \
                    patch("service.api.server.create_app") as factory, patch("service.api.server.uvicorn.run") as start:
                main()
                self.assertIs(factory.call_args.kwargs["review_enabled"], enabled)
                self.assertIs(start.call_args.kwargs["proxy_headers"], not enabled)

    def test_cli_rejects_explicit_local_assistant_on_non_loopback(self):
        with patch("sys.argv", ["api_server.py", "--host", "0.0.0.0", "--review-assistant-local"]), \
                patch("service.api.server.planning_jobs.recover_jobs") as recover:
            with self.assertRaisesRegex(SystemExit, "requires a loopback host"):
                main()
        recover.assert_not_called()

    def test_json_and_stream_report_agent_unavailable(self):
        endpoint = "/api/plans/test/planning/assistant"
        expected = {"status": "failed", "message": "路线助手暂未开放。", "blocks": []}
        client = TestClient(create_app(Path("mcp_server.py")))

        reply = client.post(endpoint, json={"message": "改预算"})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json(), expected)

        reply = client.post(endpoint, params={"stream": "true"}, json={"action_id": "old-preview"})
        self.assertEqual(reply.status_code, 200)
        self.assertIn("application/x-ndjson", reply.headers["content-type"])
        self.assertEqual(reply.json(), {"type": "result", "data": expected})

    def test_expired_edit_link_falls_back_to_manual_save_without_logging_body(self):
        plan = {"plan_id": "test", "planning": {"stage": "review"}, "routes": [], "budget": 10000}
        operations = [{"action": "update_activity", "payload": {"visit_tips": "PRIVATE_REVIEW_NOTE"}}]
        payload = {"plan_version": fingerprint(plan), "operations": operations,
                   "edit_link": {"conversation_id": "forgotten", "action_id": "f" * 32}}
        with patch("service.api.server.get_plan", return_value=(plan, None)), \
                patch("service.api.server.save_review_action", return_value={"plan": plan, "trace": []}) as save, \
                patch("service.api.request_logging.get_env_or_dotenv", return_value="1"), \
                patch("service.api.request_logging.write_event") as logs:
            client = TestClient(create_app(Path("mcp_server.py"), review_enabled=True),
                                base_url="http://127.0.0.1", client=("127.0.0.1", 8000))
            reply = client.post("/api/plans/test/planning/review_changes", json=payload)
        self.assertEqual(reply.status_code, 200)
        self.assertIs(reply.json()["undo_unavailable"], True)
        self.assertNotIn("undo_card", reply.json())
        save.assert_called_once_with(plan, "review_changes", payload)
        self.assertNotIn("PRIVATE_REVIEW_NOTE", str(logs.call_args_list))

    def test_link_rejects_another_activity_or_an_unsupported_field(self):
        plan = {"plan_id": "test", "planning": {"stage": "review"}, "routes": [],
                "itinerary": [{"item_id": "stop", "reference_id": "target"}]}
        version = fingerprint(plan)
        endpoint = "/api/plans/test/planning/review_changes"
        with patch("service.api.server.get_plan", return_value=(plan, None)), \
                patch("agent.chat.review.workflow.ReviewWorkflow.edit_block",
                      return_value={"edit_kind": "activity", "item_id": "stop"}), \
                patch("service.api.server.save_review_action") as save:
            client = TestClient(create_app(Path("mcp_server.py"), review_enabled=True),
                                base_url="http://127.0.0.1", client=("127.0.0.1", 8000))
            for details in ({"activity_id": "other"}, {"activity_id": "target", "time_of_day": "15:00"}):
                reply = client.post(endpoint, json={"plan_version": version,
                    "operations": [{"action": "update_activity", "payload": details}],
                    "edit_link": {"conversation_id": "chat", "action_id": "a" * 32}})
                self.assertEqual(reply.status_code, 409)
        save.assert_not_called()

    def test_recalculate_and_confirm_use_shared_review_service(self):
        plan = {"plan_id": "test", "planning": {"stage": "review"}, "routes": []}
        payload = {"plan_version": fingerprint(plan)}
        with patch("service.api.server.get_plan", return_value=(plan, None)), \
                patch("service.api.server.save_review_action", return_value={"plan": plan, "trace": []}) as save, \
                patch("service.api.server.run_planning_action") as generic_action:
            client = TestClient(create_app(Path("mcp_server.py")))
            for action in ("recalculate_routes", "confirm"):
                reply = client.post(f"/api/plans/test/planning/{action}?include_version=true", json=payload)
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertEqual(reply.json()["plan_version"], payload["plan_version"])
                save.assert_called_with(plan, action, payload)
        generic_action.assert_not_called()
