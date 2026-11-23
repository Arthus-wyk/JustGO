import unittest
from unittest.mock import patch

from agent.chat.review.edit_tools import PreviewRequest, _prepare
from agent.chat.review.evidence import EvidenceLedger, ReviewScope
from service.travel.planning import create_draft
from service.travel.review import preview_review_action, save_review_action
from service.storage.planning_jobs import PlanConflict, fingerprint
from service.storage.review_undo import EditIntent
from tests.live_review_actions import public_review_plan




class ReviewAcceptanceTest(unittest.TestCase):
    def test_mixed_crud_uses_selected_poi_and_preserves_requested_return(self):
        """验证整组试算：真实候选引用、删除、预算和固定返程使用同一版基线。"""
        plan = public_review_plan("preview")
        plan["itinerary"][-1]["time_of_day"] = "15:00"
        version = fingerprint(plan)
        ledger = EvidenceLedger(ReviewScope("local", "preview", "conv", "run", version))
        ref = "pl_" + "a" * 32
        ledger.candidate_groups[ref] = {"category": "food", "anchor_item_id": "guided-1-wulin-square"}
        ledger.map_sources[ref] = "restaurant-id"
        request = PreviewRequest.model_validate({"plan_version": version, "keep_times": ["home-end"], "operations": [
            {"action": "remove_activity", "item_id": "guided-1-hangzhou-tower"},
            {"action": "review_place", "item_id": "guided-1-wulin-square", "place_id": ref,
             "category": "food", "duration_minutes": 60, "time_of_day": "11:30", "new_item_ref": "new_lunch"},
            {"action": "update_activity", "item_id": "new_lunch", "estimated_cost": 80},
            {"action": "update_activity", "item_id": "new_lunch", "visit_tips": "提前预约"},
            {"action": "update_budget", "budget": 6200},
        ]})
        place = {"place_id": "restaurant-id", "name": "公开测试餐厅", "address": "杭州",
                 "latitude": 30.27, "longitude": 120.16}
        with patch("service.travel.map_planning.lookup_review_place", return_value=place) as lookup, \
                patch("service.config.AMAP_API_KEY", ""):
            with self.assertRaisesRegex(ValueError, "先让用户"):
                _prepare(plan, ledger, frozenset(), request)
            lookup.assert_not_called()
            draft = _prepare(plan, ledger, frozenset({ref}), request)
        lookup.assert_called_once_with("restaurant-id")
        self.assertEqual(draft.updated["budget"], 6200)
        self.assertNotIn("hangzhou-tower", {stop.get("reference_id") for stop in draft.updated["itinerary"]})
        stop = next(stop for stop in draft.updated["itinerary"] if stop["category"] == "food")
        self.assertEqual((stop["time_of_day"], stop["duration_minutes"], stop["place"]["place_id"]),
                         ("11:30", 60, "restaurant-id"))
        self.assertEqual(stop["estimated_cost"], 80)
        self.assertEqual(stop["visit_tips"], "提前预约")
        self.assertIn(80, [change.get("after") for change in draft.block["changes"]])
        self.assertIn("提前预约", [change.get("after") for change in draft.block["changes"]])
        self.assertEqual(draft.updated["itinerary"][-1]["time_of_day"], "15:00")
        self.assertEqual(fingerprint(plan), version)

    def test_linked_activity_reschedules_only_legacy_tail_and_keeps_return(self):
        items = [
            {"day": 1, "item_id": "other-day", "time_of_day": "11:00", "duration_minutes": 30,
             "category": "attraction"},
            {"day": 2, "item_id": "101", "time_of_day": "09:30", "duration_minutes": 90,
             "reference_id": "visit", "category": "attraction"},
            {"day": 2, "item_id": "meal", "time_of_day": "11:07", "duration_minutes": 60,
             "category": "food"},
            {"day": 2, "item_id": "return", "time_of_day": "20:00", "duration_minutes": 0,
             "category": "hotel_anchor", "anchor_role": "end"},
        ]
        plan = {"plan_id": "plan", "budget": 10000, "itinerary": items, "routes": [
            {"origin_item_id": "101", "destination_item_id": "meal", "duration_minutes": 7},
            {"origin_item_id": "meal", "destination_item_id": "return", "duration_minutes": 15},
        ], "planning": {"stage": "review", "activities": [{"id": "visit", "duration_minutes": 90}]}}
        version = fingerprint(plan)
        intent = EditIntent("action", "local", "conversation", version, "activity", "visit")
        payload = {"plan_version": version, "operations": [{"action": "update_activity", "payload": {
            "activity_id": "visit", "duration_minutes": 120, "visit_tips": "", "estimated_cost": 0,
        }}]}
        manual_payload = {**payload, "operations": [
            {"action": "update_activity", "payload": {**payload["operations"][0]["payload"], "duration_minutes": 600}},
            *payload["operations"],
        ]}
        with patch("service.travel.review.audit_plan", return_value={"issues": []}), \
                patch("service.travel.review.run_planning_action") as global_reflow, \
                patch("service.travel.review.review_undo.save", side_effect=lambda _, __, saved: (saved, {})):
            saved = save_review_action(plan, "review_changes", payload, intent=intent)["plan"]
            preview = preview_review_action(plan, "review_changes", manual_payload)["plan"]
            mixed = preview_review_action(plan, "review_changes", {**manual_payload, "operations": [
                *manual_payload["operations"], {"action": "update_budget", "payload": {"budget": 0}},
            ]})["plan"]
            with self.assertRaisesRegex(ValueError, "固定的交通或返店时间"):
                preview_review_action(plan, "review_changes", {**payload, "operations": manual_payload["operations"][:1]})
            global_reflow.assert_not_called()
        self.assertEqual(saved, preview)
        self.assertEqual(mixed, {**preview, "budget": 0})
        self.assertEqual([stop["time_of_day"] for stop in saved["itinerary"]], ["11:00", "09:30", "11:37", "20:00"])
        self.assertEqual(saved["itinerary"][1]["duration_minutes"], 120)
        self.assertEqual(saved["routes"], plan["routes"])
        self.assertEqual(fingerprint(plan), version)

    def test_legacy_batch_rejects_crossing_a_fixed_return_at_the_same_clock_time(self):
        items = [{"day": 1, "item_id": str(index), "reference_id": str(index),
                  "category": "attraction", "time_of_day": time, "duration_minutes": 30}
                 for index, time in enumerate(("08:00", "09:00", "10:00", "15:30"))]
        items.append({"day": 1, "item_id": "return", "category": "hotel_anchor", "anchor_role": "end",
                      "time_of_day": "20:00", "duration_minutes": 0})
        plan = {"plan_id": "plan", "budget": 10000, "itinerary": items, "planning": {
            "stage": "review", "activities": [{"id": item["reference_id"]} for item in items[:-1]],
        }, "routes": [
            {"origin_item_id": origin["item_id"], "destination_item_id": destination["item_id"],
             "duration_minutes": 30}
            for origin, destination in zip(items, items[1:])
        ]}
        version = fingerprint(plan)
        payload = {"plan_version": version, "operations": [
            {"action": "update_activity", "payload": {"activity_id": str(index), "duration_minutes": 600,
                                                      "visit_tips": "", "estimated_cost": 0}}
            for index in range(3)
        ]}
        with patch("service.travel.review.audit_plan", return_value={}), \
                patch("service.travel.review.get_plan", return_value=(plan, None)), \
                patch("service.travel.review.planning_jobs.save_review_changes") as save:
            with self.assertRaisesRegex(ValueError, "固定的交通或返店时间"):
                save_review_action(plan, "review_changes", payload)
            save.assert_not_called()
        self.assertEqual(fingerprint(plan), version)

    def test_zero_budget_on_legacy_plan_only_changes_budget(self):
        plan = create_draft({"destination": "杭州", "departure_city": "上海", "start_date": "2026-12-01",
                             "trip_days": 2, "travelers": 1, "budget": 10000}, "plan")
        plan["planning"].update(stage="review", generation={"constraint_results": [{"cached": True}]})
        version = fingerprint(plan)
        payload = {"plan_version": version, "operations": [{"action": "update_budget", "payload": {"budget": 0}}]}
        manual_payload = {**payload, "operations": [
            {"action": "update_budget", "payload": {"budget": 9500}}, *payload["operations"],
        ]}
        expected = {**plan, "budget": 0}
        intent = EditIntent("action", "local", "conversation", version, "budget")
        with patch("service.travel.review.get_plan", return_value=(expected, None)), \
                patch("service.travel.review.planning_jobs.save_review_changes") as save, \
                patch("service.travel.review.review_undo.save", side_effect=lambda _, __, result: (result, {})):
            preview = preview_review_action(plan, "review_changes", manual_payload)
            manual = save_review_action(plan, "review_changes", manual_payload)
            linked = save_review_action(plan, "review_changes", payload, intent=intent)
            save.assert_called_once_with("plan", plan, expected, budget_only=True)
        self.assertEqual(preview["plan"], expected)
        self.assertEqual(manual["plan"], linked["plan"])
        self.assertEqual(manual["audit"], linked["audit"])
        self.assertEqual(fingerprint(plan), version)

    def test_linked_save_cannot_bypass_version_check(self):
        plan = {"plan_id": "plan", "budget": 10000, "planning": {"stage": "review"}}
        intent = EditIntent("action", "local", "conversation", fingerprint(plan), "budget")
        payload = {"plan_version": "old", "operations": [{"action": "update_budget", "payload": {"budget": 0}}]}
        with patch("service.travel.review.review_undo.save") as save:
            for link in (None, intent):
                with self.assertRaises(PlanConflict):
                    save_review_action(plan, "review_changes", payload, intent=link)
                with self.assertRaisesRegex(ValueError, "请选择列表中的模型"):
                    save_review_action(plan, "review_changes", {**payload, "plan_version": intent.plan_version,
                                                                "model": "unsupported"}, intent=link)
            save.assert_not_called()

    def test_new_high_issue_prevents_persistence(self):
        original = {"plan_id": "plan"}
        issue = {"type": "time_conflict", "severity": "high", "target": 1}
        outcome = {"plan": original, "audit": {"issues": [issue]}}
        with patch("service.travel.review.preview_review_action", return_value=outcome), patch(
            "service.travel.review.audit_plan", return_value={"issues": []}
        ), patch("service.travel.review.planning_jobs.save_review_changes") as save:
            result = save_review_action(original, "review_changes", {}, require_acceptance=True)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["blocking_issues"], [issue])
        save.assert_not_called()
