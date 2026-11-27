import unittest
from pathlib import Path
from unittest.mock import patch
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from planning_fixtures import located_plan, mock_itinerary_proposal

from service.api import server


FORM = {"destination": "杭州", "departure_city": "上海", "start_date": "2026-11-06",
        "end_date": "2026-11-08", "travelers": 2, "budget": 5000}


class GuidedApiTests(unittest.TestCase):
    def setUp(self):
        self.plans = {}
        self.patches = [
            patch.object(server, "initialize_generation_storage"),
            patch.object(server, "save_plan", side_effect=self.save_plan),
            patch.object(server, "get_plan", side_effect=lambda plan_id: (self.plans.get(plan_id), None if plan_id in self.plans else {"message": "Travel plan not found."})),
            patch("service.travel.review.get_plan", side_effect=lambda plan_id: server.get_plan(plan_id)),
            patch.object(server.planning_jobs, "save_review_changes",
                         side_effect=lambda _, original, result: self.save_plan(
                             result, expected_version=server.planning_jobs.fingerprint(original))),
            patch("agent.planning.implementations.candidates._hotel_places", return_value=[]),
            patch("service.config.AMAP_API_KEY", ""),
            patch("agent.planning.implementations.itinerary_nodes.generate_itinerary_proposal", side_effect=mock_itinerary_proposal),
        ]
        for item in self.patches:
            item.start()
        self.addCleanup(lambda: [item.stop() for item in reversed(self.patches)])
        self.client = TestClient(server.create_app(Path("mcp_server.py"), "test"))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def save_plan(self, plan, *, expected_version=None):
        if expected_version is not None:
            self.assertEqual(expected_version, server.planning_jobs.fingerprint(self.plans[plan["plan_id"]]))
        self.plans[plan["plan_id"]] = plan

    def request(self, path, payload):
        response = self.client.post(path, json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def get(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_reorder_requires_current_version_and_preserves_plan_on_failure(self):
        plan_id = self.request("/api/plans/drafts", FORM)["plan"]["plan_id"]
        plan = self.plans[plan_id]
        plan["planning"]["stage"] = "review"
        plan["planning"]["generation"] = {"constraint_results": [{"old": True}]}
        path = f"/api/plans/{plan_id}"
        version = self.get(path)["plan_version"]
        with patch.object(server.planning_jobs, "save_review_changes") as save:
            stale = self.client.post(f"{path}/review/optimize", json={"plan_version": "stale"})
            self.assertEqual(stale.status_code, 409)
            result = self.request(f"{path}/review/optimize", {"plan_version": version})
            save.assert_not_called()
        self.assertIn("已保留原行程", result["optimization_message"])
        self.assertEqual(result["plan_version"], version)

    def test_form_and_candidate_actions_persist_plan(self):
        created = self.request("/api/plans/drafts", FORM)
        self.assertTrue(created["success"])
        plan_id = created["plan"]["plan_id"]
        candidates = self.request(f"/api/plans/{plan_id}/planning/candidates", {})
        self.assertEqual(candidates["trace"], ["coordinator", "transport_agent"])
        self.assertEqual(self.plans[plan_id]["planning"]["stage"], "candidates")

    def test_draft_form_accepts_trip_days(self):
        form = {key: value for key, value in FORM.items() if key != "end_date"}
        created = self.request("/api/plans/drafts", {**form, "trip_days": 3})
        self.assertEqual(created["plan"]["end_date"], "2026-11-08")

    def test_audit_is_readable_after_reload_and_sheet_requires_confirmation(self):
        created = self.request("/api/plans/drafts", {**FORM, "budget": 1})
        plan_id = created["plan"]["plan_id"]
        self.request(f"/api/plans/{plan_id}/planning/candidates", {})
        candidates = self.plans[plan_id]["planning"]["transport_candidates"]
        hotel = self.plans[plan_id]["planning"]["hotel_candidates"][0]
        self.request(f"/api/plans/{plan_id}/planning/choose_candidates", {
            "outbound": next(x["id"] for x in candidates if x["direction"] == "outbound"),
            "return": next(x["id"] for x in candidates if x["direction"] == "return"),
            "hotel": hotel["id"],
        })
        self.request(f"/api/plans/{plan_id}/planning/add_activity", {"name": "西湖"})
        self.plans[plan_id]["budget_items"].append({"description": "已知费用", "amount": 100})
        self.plans[plan_id] = located_plan(self.plans[plan_id])
        self.request(f"/api/plans/{plan_id}/planning/draft", {})
        self.assertTrue(self.get(f"/api/plans/{plan_id}/planning/audit")["audit"]["success"])
        self.assertEqual(self.client.get(f"/api/plans/{plan_id}/sheet").status_code, 400)
        self.request(f"/api/plans/{plan_id}/planning/confirm", {})
        sheet = self.get(f"/api/plans/{plan_id}/sheet")["sheet"]
        self.assertIn("budget_overrun", {issue["type"] for issue in sheet["audit"]["issues"]})

    def test_confirmed_sheet_records_actual_purchase_price(self):
        created = self.request("/api/plans/drafts", FORM)
        plan_id = created["plan"]["plan_id"]
        self.request(f"/api/plans/{plan_id}/planning/candidates", {})
        transport = self.plans[plan_id]["planning"]["transport_candidates"]
        outbound = next(x for x in transport if x["direction"] == "outbound")
        self.request(f"/api/plans/{plan_id}/planning/choose_candidates", {
            "outbound": outbound["id"],
            "return": next(x["id"] for x in transport if x["direction"] == "return"),
            "hotel": self.plans[plan_id]["planning"]["hotel_candidates"][0]["id"],
        })
        self.request(f"/api/plans/{plan_id}/planning/add_activity", {"name": "西湖"})
        self.plans[plan_id] = located_plan(self.plans[plan_id])
        self.request(f"/api/plans/{plan_id}/planning/draft", {})
        self.request(f"/api/plans/{plan_id}/planning/confirm", {})
        before = self.get(f"/api/plans/{plan_id}/sheet")["sheet"]["budget"]["estimated_total"]
        self.request(f"/api/plans/{plan_id}/purchases", {
            "reference_id": outbound["id"], "actual_total": 80,
        })
        sheet = self.get(f"/api/plans/{plan_id}/sheet")["sheet"]
        self.assertEqual(sheet["budget"]["estimated_total"], before + 80)
        self.assertEqual(sheet["purchases"][0]["actual_total"], 80)

    def test_fast_guide_choose_candidates_skips_unused_hotel_and_activity_searches(self):
        plan_id = self.request("/api/plans/drafts", FORM)["plan"]["plan_id"]
        self.request(f"/api/plans/{plan_id}/planning/candidates", {})
        candidates = self.plans[plan_id]["planning"]["transport_candidates"]
        with patch("agent.planning.implementations.candidates._hotel_places") as hotel_search, patch(
            "agent.planning.implementations.candidates._activity_places"
        ) as activity_search:
            chosen = self.request(f"/api/plans/{plan_id}/planning/choose_candidates", {
                "outbound": next(x["id"] for x in candidates if x["direction"] == "outbound"),
                "return": next(x["id"] for x in candidates if x["direction"] == "return"),
                "fast_guide": True,
            })
        hotel_search.assert_not_called()
        activity_search.assert_not_called()
        self.assertEqual(chosen["trace"], ["coordinator"])
        self.assertEqual(chosen["plan"]["planning"]["stage"], "activities")

    def test_budget_repair_persists_and_returns_new_audit(self):
        plan_id = self.request("/api/plans/drafts", FORM)["plan"]["plan_id"]
        updated = self.request(f"/api/plans/{plan_id}/planning/update_budget", {"budget": 6000})
        self.assertEqual(updated["plan"]["budget"], 6000)
        self.assertIn("audit", updated)
        self.assertEqual(self.get(f"/api/plans/{plan_id}")["plan"]["budget"], 6000)
        invalid = self.client.post(f"/api/plans/{plan_id}/planning/update_budget", json={"budget": -1})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(self.plans[plan_id]["budget"], 6000)


if __name__ == "__main__":
    unittest.main()


def test_migrated_endpoints_have_chinese_openapi_summaries():
    paths = server.create_app(Path('mcp_server.py')).openapi()['paths']
    endpoints = {
        '/planning/transport-options/refresh': '刷新往返交通候选',
        '/planning/transport-options/select': '保存往返交通选择',
        '/review/changes': '批量保存审核修改',
        '/review/recalculate': '重算审核路线或大交通',
        '/review/optimize': '优化审核行程顺序',
        '/review/confirm': '确认行程',
        '/purchases': '记录购买信息',
    }
    for suffix, summary in endpoints.items():
        assert paths['/api/plans/{plan_id}' + suffix]['post']['summary'] == summary


@pytest.mark.parametrize(('name', 'stage', 'payload', 'action', 'review'), [
    ('refresh_transport_options', 'requirements', {}, 'candidates', False),
    ('select_transport_options', 'candidates', {}, 'choose_candidates', False),
    ('save_itinerary_changes', 'review', {'operations': []}, 'review_changes', True),
    ('recalculate_itinerary', 'review', {'scope': 'routes'}, 'recalculate_routes', True),
    ('recalculate_itinerary', 'review', {'scope': 'intercity_transport'}, 'candidates', True),
    ('optimize_itinerary', 'review', {}, 'optimize_routes', True),
    ('confirm_itinerary', 'review', {}, 'confirm', True),
    ('record_itinerary_purchase', 'confirmed', {}, 'purchase', False),
])
def test_migrated_endpoints_reuse_existing_use_cases(name, stage, payload, action, review):
    plan = {'plan_id': 'migration', 'planning': {'stage': stage}}
    outcome = {'plan': plan, 'trace': [], 'optimization_message': '完成'}
    endpoint = next(route.endpoint for route in server.create_app(Path('mcp_server.py')).routes if route.name == name)
    with patch.object(server, 'get_plan', return_value=(plan, None)), patch.object(server, 'save_plan'), \
         patch.object(server, 'save_review_action', return_value=outcome) as save, \
         patch.object(server, 'run_planning_action', return_value=outcome) as graph:
        response = endpoint('migration', None, payload, True)
    (save if review else graph).assert_called_once_with(plan, action, {
        key: value for key, value in payload.items() if key != 'scope'
    })
    (graph if review else save).assert_not_called()
    assert response['plan_version'] == server.planning_jobs.fingerprint(plan)


@pytest.mark.parametrize(('name', 'stage', 'payload', 'status'), [
    ('refresh_transport_options', 'review', {}, 409),
    ('recalculate_itinerary', 'requirements', {'scope': 'intercity_transport'}, 409),
    ('recalculate_itinerary', 'review', {'scope': []}, 422),
])
def test_migrated_endpoints_reject_invalid_stage_or_scope(name, stage, payload, status):
    plan = {'plan_id': 'migration', 'planning': {'stage': stage}}
    endpoint = next(route.endpoint for route in server.create_app(Path('mcp_server.py')).routes if route.name == name)
    with patch.object(server, 'get_plan', return_value=(plan, None)), \
         patch.object(server, 'run_planning_action') as graph, \
         patch.object(server, 'save_review_action') as save, pytest.raises(HTTPException) as error:
        endpoint('migration', None, payload)
    assert error.value.status_code == status
    graph.assert_not_called()
    save.assert_not_called()


@pytest.mark.parametrize(('action', 'message'), [
    ('generate_from_guide', '/generation'),
    ('unpublished_graph_action', 'Unknown planning action'),
])
def test_legacy_route_rejects_actions_outside_public_sync_contract(action, message):
    app = server.create_app(Path('mcp_server.py'))
    endpoint = next(route.endpoint for route in app.routes if route.name == 'planning_action')
    with patch.object(server, 'run_planning_action') as graph, pytest.raises(HTTPException) as error:
        endpoint('migration', action, None, {'text': '攻略'})
    assert error.value.status_code == 400
    assert message in error.value.detail
    graph.assert_not_called()
