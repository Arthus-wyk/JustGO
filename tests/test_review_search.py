import json
import io
import asyncio
import unittest
from email.message import Message
from threading import Event, Lock
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

from agent.chat.review.contracts import DraftDecision, ParentDelivery, QuestionAnswer, SearchInput
from agent.chat.review.delivery import task_delivery
from agent.chat.review.evidence import EvidenceLedger, ReviewScope
from agent.chat.review.questions import answer_text, user_text
from agent.chat.review.model_adapter import ModelAdapter, ReviewModelError, RunBudget
from agent.chat.review.guards import required_facts, required_targets, search_constraints
from agent.chat.review.search import NearbySearch, map_call, restaurant_keyword
from agent.chat.review.workflow import ReviewWorkflow
from service.storage.planning_jobs import PlanConflict, fingerprint
from service.travel.planning import create_draft
from service.api.server import create_app
from service.integrations import travel_amap
from service.utils.model_client import OpenAICompatibleClient
from tests.live_review_actions import public_review_plan

CASES = {row["id"]: row["message"] for row in json.loads(
    Path("tests/taiwan_review_cases.json").read_text(encoding="utf-8")
)}


def tool(name, arguments):
    return {"id": name, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


class ReviewSearchTest(unittest.IsolatedAsyncioTestCase):
    async def test_structured_question_is_bound_to_latest_run_and_has_no_write_permission(self):
        """点击回答只接续原请求，过期和伪造选项不能改变会话。"""
        question = {"title": "想修改哪一天？", "options": [
            {"id": "day1", "label": "第1天"}, {"id": "day2", "label": "第2天"}]}
        reply = {"kind": "review", "tasks": [{"kind": "edit", "label": "调整顺序", "status": "clarify",
                                              "message": "选择后调用 preview_review_changes 试算。", "question": question}]}
        workflow = self.workflow(reply, reply)
        first = await workflow.message("local", "tw", self.payload("调整一下"))
        card = next(block for block in first["blocks"] if block["kind"] == "question")
        self.assertNotIn("preview_review_changes", str(first))
        answer = {"question_id": card["question_id"], "option_ids": ["day2"]}
        with self.assertRaisesRegex(ValueError, "REVIEW_RUN_CONFLICT"):
            await workflow.message("local", "tw", self.payload("第2天", "bad", resume_run_id=first["run_id"],
                                   answer={**answer, "option_ids": ["fake"]}))
        second = await workflow.message("local", "tw", self.payload("保留其他地点", "m2", resume_run_id=first["run_id"], answer=answer))
        self.assertIn("第2天", self.requests[-1]["messages"][-1]["content"])
        with self.assertRaisesRegex(ValueError, "REVIEW_RUN_CONFLICT"):
            await workflow.message("local", "tw", self.payload("第2天", "old", resume_run_id=second["run_id"], answer=answer))
        self.assertEqual(fingerprint(self.plan), self.version)

    def test_question_validation_and_display_terms(self):
        question = {"kind": "review", "tasks": [{"kind": "edit", "label": "选择地点", "status": "clarify",
                    "question": {"title": "选择地点", "multiple": False, "options": [
                        {"id": "a", "label": "甲"}, {"id": "a", "label": "乙"}]}}]}
        ledger = EvidenceLedger(ReviewScope("local", "tw", "conv", "run", self.version))
        self.assertIsNone(task_delivery(ParentDelivery.model_validate(question), ledger, None, frozenset()))
        self.assertEqual(user_text("preview_review_changes 试算"), "生成修改预览 预览")

    async def test_answering_one_question_keeps_others_and_cancel_discards_choices(self):
        """部分回答不能跳过其他问题；取消只结束当前修改，不触发模型或写库。"""
        def task(title):
            return {"kind": "edit", "label": title, "status": "clarify", "question": {
                "title": title, "options": [{"id": "a", "label": "第1天"}, {"id": "b", "label": "第2天"}]}}
        workflow = self.workflow({"kind": "review", "tasks": [task("哪天用餐？"), task("哪天游览？")]},
                                 {"kind": "clarify", "refs": []})
        first = await workflow.message("local", "tw", self.payload("调整用餐和游览"))
        questions = [block for block in first["blocks"] if block["kind"] == "question"]
        second = await workflow.message("local", "tw", self.payload("第1天", "m2", resume_run_id=first["run_id"],
            answer={"question_id": questions[0]["question_id"], "option_ids": ["a"]}))
        remaining = [block for block in second["blocks"] if block["kind"] == "question"]
        self.assertEqual(remaining, questions[1:])
        cancelled = await workflow.message("local", "tw", self.payload("取消本次修改", "cancel", resume_run_id=first["run_id"]))
        self.assertEqual(cancelled["status"], "done")
        self.assertFalse(cancelled["blocks"])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(fingerprint(self.plan), self.version)

    async def test_unnecessary_order_clarification_gets_one_tool_correction(self):
        """明确插到某站之前时，先纠正多余追问，实际预览仍交给共享移动操作。"""
        self.plan = public_review_plan("tw")
        self.version = fingerprint(self.plan)
        def finish(wire):
            last = next(message for message in reversed(wire["messages"]) if message["role"] == "tool")
            ref = json.loads(last["content"])["data"]["draft_id"]
            return {"kind": "review", "tasks": [{"kind": "edit", "label": "调整顺序", "status": "preview", "refs": [ref]}]}
        workflow = self.workflow({"kind": "review", "tasks": [{"kind": "edit", "label": "调整顺序", "status": "clarify",
                                  "message": "要保留原来时间吗？"}]},
                                 [tool("preview_review_changes", {"plan_version": self.version, "operations": [
                                     {"action": "move_activity", "item_id": "guided-1-hangzhou-tower", "target_day": 1,
                                      "before_item_id": "guided-1-wulin-square"}]})], finish)
        with patch("service.config.AMAP_API_KEY", ""):
            result = await workflow.message("local", "tw", self.payload("把杭州大厦提前到武林广场之前"))
        self.assertEqual(result["status"], "preview")
        self.assertEqual(len(self.requests), 3)
        self.assertTrue(result["blocks"][-1]["changes"])
        order = next(change for change in result["blocks"][-1]["changes"] if change["label"] == "第 1 天顺序")
        self.assertLess(order["after"].index("杭州大厦"), order["after"].index("武林广场"))
        self.assertEqual(fingerprint(self.plan), self.version)

    def test_named_edit_targets_require_each_unique_stop_and_clarify_duplicates(self):
        stops = [{"item_id": "a", "day": 1, "title": "西湖"}, {"item_id": "b", "day": 2, "title": "西湖"},
                 {"item_id": "c", "day": 2, "title": "孤山"}]
        targets, ambiguous = required_targets("删除西湖和孤山", stops)
        self.assertEqual(set(targets), {("remove_activity", "c")})
        self.assertEqual(ambiguous, {"西湖"})
        targets, ambiguous = required_targets("删除西湖和孤山", stops, followup_day=2)
        self.assertEqual(set(targets), {("remove_activity", "b"), ("remove_activity", "c")})
        self.assertFalse(ambiguous)
        targets, ambiguous = required_targets("删除第1天西湖和第2天西湖", stops)
        self.assertEqual(set(targets), {("remove_activity", "a"), ("remove_activity", "b")})
        self.assertFalse(ambiguous)

    def test_each_named_target_keeps_its_own_date_across_clauses_and_turns(self):
        """同句中的两个日期分别生效，后续日期也不能过滤上一轮的唯一地点。"""
        stops = [{"item_id": "west", "day": 1, "title": "西湖"},
                 {"item_id": "hill", "day": 2, "title": "孤山"}]
        expected = {("remove_activity", "west"), ("remove_activity", "hill")}
        for text, followup in (("删除第1天的西湖和第2天的孤山", None),
                               ("删除西湖和第2天的孤山", None),
                               ("删除西湖\n也删除第2天孤山", 2)):
            with self.subTest(text=text):
                targets, ambiguous = required_targets(text, stops, followup_day=followup)
                self.assertEqual(set(targets), expected)
                self.assertFalse(ambiguous)
        moves, ambiguous = required_targets("把西湖移到第2天，把孤山移到第3天", stops)
        self.assertEqual(set(moves), {("move_activity", "west"), ("move_activity", "hill")})
        self.assertFalse(ambiguous)
        self.assertEqual(required_facts("查询第1天和第2天的行程，再把预算改成10500"), {"day:1", "day:2"})
        targets, _ = required_targets("删除西湖和别府公园", [*stops, {"item_id": "park", "day": 2, "title": "别府公园"}])
        self.assertEqual(set(targets), {("remove_activity", "west"), ("remove_activity", "park")})

    def setUp(self):
        self.plan = {
            "plan_id": "tw", "destination": "台湾", "budget": 10000, "currency": "TWD",
            "itinerary": [
                {"day": 1, "item_id": "x", "title": "西门町", "place":
                 {"latitude": 25.04, "longitude": 121.50, "cityname": "臺北市"}},
                {"day": 2, "item_id": "hotel-start", "title": "酒店出发", "time_of_day": "08:00"},
                {"day": 2, "item_id": "101", "title": "台北101", "duration_minutes": 90},
                {"day": 2, "item_id": "hotel-end", "title": "返回酒店", "time_of_day": "20:00"},
                {"day": 3, "item_id": "hotel", "title": "酒店", "category": "hotel_anchor", "place":
                 {"latitude": 25.04, "longitude": 121.50, "cityname": "台北市"}},
            ],
            "routes": [{"origin_item_id": "hotel-start", "destination_item_id": "101",
                        "duration_minutes": 25, "source": "provisional_estimate"}],
        }
        self.version = fingerprint(self.plan)

    def workflow(self, *steps):
        self.requests = []

        async def respond(request):
            wire = json.loads(request.content)
            step = steps[len(self.requests)]
            self.requests.append(wire)
            output = step(wire) if callable(step) else step
            message = {"tool_calls": output} if isinstance(output, list) else {"content": json.dumps(output)}
            return httpx.Response(200, json={"choices": [{"message": message,
                "finish_reason": "tool_calls" if isinstance(output, list) else "stop"}]})

        client = OpenAICompatibleClient("https://model.example", "test-key", transport=httpx.MockTransport(respond))
        return ReviewWorkflow(lambda: ModelAdapter(client, "test"), lambda _: (self.plan, None))

    def payload(self, case, message_id="m1", **fields):
        return {"conversation_id": "conv", "message_id": message_id, "plan_version": self.version,
                "text": CASES.get(case, case), **fields}

    async def test_tw07_facts_come_from_baseline(self):
        workflow = self.workflow([tool("read_review_day", {"plan_version": self.version, "day": 2}),
                                  tool("read_review_budget", {"plan_version": self.version})],
                                 {"kind": "facts", "refs": ["day:2", "budget"]})
        result = await workflow.message("local", "tw", self.payload("TW-07"))
        self.assertEqual(result["status"], "done")
        day, budget = result["blocks"]
        self.assertEqual([x["item_id"] for x in day["items"]], ["hotel-start", "101", "hotel-end"])
        self.assertEqual(day["routes"][0]["duration_minutes"], 25)
        self.assertEqual(day["routes"][0]["source"], "provisional_estimate")
        self.assertEqual(budget["budget"], 10000)
        self.assertEqual(fingerprint(self.plan), self.version)

    async def test_clear_day_and_budget_use_saved_facts_when_model_asks_for_clarification(self):
        workflow = self.workflow({"kind": "clarify", "refs": []})
        result = await workflow.message("local", "tw", self.payload("TW-07"))
        self.assertEqual(result["status"], "done")
        self.assertEqual([block["kind"] for block in result["blocks"]], ["day", "budget"])
        self.assertEqual(result["blocks"][0]["day"], 2)
        self.assertEqual(result["blocks"][1]["budget"], self.plan["budget"])

    async def test_unique_named_search_anchor_does_not_require_a_date(self):
        clarification = {"kind": "clarify", "refs": []}
        workflow = self.workflow(clarification, clarification, clarification)
        await workflow.message("local", "tw", self.payload("找西门町附近的餐厅"))
        self.assertEqual([entry["function"]["name"] for entry in self.requests[1]["tools"]], ["search_and_pick"])

    async def test_tw08_and_tw11_ground_candidates_in_city_radius_and_walk(self):
        for case, anchor in (("TW-08", "x"), ("TW-11", "hotel")):
            self.plan["planning"] = {"stage": "review"}
            self.version = fingerprint(self.plan)
            def shortlist(wire):
                last_tool = next(message for message in reversed(wire["messages"]) if message["role"] == "tool")
                candidates = json.loads(last_tool["content"])["data"]["candidates"]
                self.assertEqual([x["name"] for x in candidates], ["合格餐厅"])
                return {"kind": "candidates", "refs": [candidates[0]["place_id"]]}

            def accept_delegation(wire):
                if case == "TW-11":
                    shortlist(wire)
                    return {"kind": "invalid_final_format", "refs": []}
                return shortlist(wire)

            workflow = self.workflow(
                [tool("search_and_pick", {"plan_version": self.version, "anchor_item_id": anchor,
                                          "city": "台北市", "category": "food", "radius_meters": 1000,
                                          "candidate_count": 3})],
                [tool("search_review_places", {"plan_version": self.version, "query": "餐厅"})],
                {"kind": "candidates", "refs": ["pl_fake"]},
                shortlist, accept_delegation, accept_delegation,
            )
            place = {"name": "合格餐厅", "cityname": "臺北市", "latitude": 25.041,
                     "longitude": 121.501, "types": ["餐饮服务"], "place_id": "amap-1"}
            pois = [place, {**place, "place_id": "amap-2", "cityname": "新北市"},
                    {**place, "place_id": "amap-3", "types": ["购物服务"]},
                    {**place, "place_id": "amap-4", "latitude": 25.3},
                    {**place, "place_id": "amap-5", "name": "走路太远", "longitude": 121.502}]
            walk = Mock(side_effect=lambda _, end, **kw: {
                "success": True, "duration": "1300s" if end.startswith("121.502") else "420s"})
            with patch("agent.chat.review.search.amap_search_places", return_value={"success": True, "places": pois}) as search, \
                    patch("agent.chat.review.search.amap_compute_route", walk):
                result = await workflow.message("local", "tw", self.payload(case))
            self.assertEqual(result["status"], "clarify" if case == "TW-11" else "done")
            block = result["blocks"][0]
            self.assertEqual(block["kind"], "candidates")
            self.assertEqual(block["radius_meters"], 1000)
            self.assertEqual([(p["name"], p["walk_minutes"]) for p in block["candidates"]], [("合格餐厅", 7)])
            self.assertEqual(search.call_count, 1)
            self.assertFalse(self.requests[3].get("tools"))
            self.assertEqual(search.call_args.kwargs["region_code"], "台北市")
            self.assertNotIn("pl_fake", str(result))
            self.assertTrue(block["selectable"])
            self.assertFalse(any(b["kind"] == "preview" for b in result["blocks"]))
            self.assertEqual(fingerprint(self.plan), self.version)

    async def test_parent_guard_requests_search_after_unbacked_mixed_answer(self):
        args = {"plan_version": self.version, "anchor_item_id": "hotel", "city": "台北市", "category": "food",
                "query": "酒店周边18点晚餐"}
        query = {"plan_version": self.version, "query": "台北酒店附近晚餐"}

        def shortlist(wire):
            tool_result = next(m for m in reversed(wire["messages"]) if m["role"] == "tool")
            candidates = json.loads(tool_result["content"])["data"]["candidates"]
            return {"kind": "candidates", "refs": [candidates[0]["place_id"]]}

        workflow = self.workflow({"kind": "clarify", "refs": []}, [tool("search_and_pick", args)],
                                 [tool("search_review_places", query)], shortlist, shortlist)
        place = {"name": "餐厅", "cityname": "臺北市", "latitude": 25.041, "longitude": 121.501,
                 "types": ["餐饮服务"], "place_id": "test"}
        with patch("agent.chat.review.search.amap_search_places", return_value={"success": True, "places": [place]}) as search, \
                patch("agent.chat.review.search.amap_compute_route", return_value={"success": True, "duration": "420s"}):
            result = await workflow.message("local", "tw", self.payload("TW-11"))
        self.assertEqual(result["status"], "done")
        self.assertEqual([tool["function"]["name"] for tool in self.requests[1]["tools"]], ["search_and_pick"])
        self.assertEqual(search.call_args.args[0], "餐厅")

    async def test_unconfigured_model_offers_manual_editor_without_saving(self):
        self.plan["planning"] = {"stage": "review"}
        self.version = fingerprint(self.plan)
        workflow = ReviewWorkflow(Mock(side_effect=ValueError("unconfigured")), lambda _: (self.plan, None))
        for case in ("TW-09", "TW-10"):
            result = await workflow.message("local", "tw", self.payload(case, case))
            self.assertEqual(result["blocks"][0]["kind"], "edit")
        self.assertEqual(fingerprint(self.plan), self.version)

    async def test_mixed_query_and_edit_preview_requires_current_user_confirmation(self):
        """同一条消息交付查与改，只有用户确认的草稿进入提交工具。"""
        self.plan = public_review_plan("tw")
        self.version = fingerprint(self.plan)

        def deliver(wire):
            evidence = [json.loads(message["content"])["data"] for message in wire["messages"] if message["role"] == "tool"]
            return {"kind": "review", "tasks": [
                {"kind": "read", "label": "查询总预算", "status": "done", "refs": ["budget"]},
                {"kind": "edit", "label": "修改总预算", "status": "preview", "refs": [evidence[-1]["draft_id"]]},
            ]}

        workflow = self.workflow([tool("read_review_budget", {"plan_version": self.version}),
                                  tool("preview_review_changes", {"plan_version": self.version, "operations": [
                                      {"action": "update_budget", "budget": 10500}], "keep_times": ["home-end"]})], deliver,
                                 [tool("preview_review_changes", {"plan_version": self.version, "operations": [
                                     {"action": "update_budget", "budget": 10600}]})], deliver)
        result = await workflow.message("local", "tw", self.payload("查总预算，再把预算改成10500"))
        self.assertEqual(result["status"], "preview")
        self.assertEqual([block["kind"] for block in result["blocks"]], ["task_status", "budget", "preview"])
        self.assertEqual(self.plan["budget"], 5000)
        self.assertNotIn("commit_review_draft", [tool["function"]["name"] for tool in self.requests[0]["tools"]])
        old_request = DraftDecision(conversation_id="conv", plan_version=self.version,
                                draft_id=result["blocks"][-1]["draft_id"], decision="confirm")
        revised = await workflow.message("local", "tw", self.payload("改成10600", "m2", resume_run_id=result["run_id"]))
        self.assertEqual(revised["status"], "preview")
        request = old_request.model_copy(update={"draft_id": revised["blocks"][-1]["draft_id"]})

        def save(prepared, _):
            self.assertEqual(prepared.payload["keep_times"], ["home-end"])
            self.plan = prepared.updated
            return {"status": "done", "plan_version": fingerprint(self.plan), "blocks": []}

        with patch("agent.chat.review.edit_tools.replay_prepared_review", return_value=None), \
                patch("agent.chat.review.edit_tools.commit_prepared_review", side_effect=save) as store:
            with self.assertRaises(PlanConflict):
                await workflow.decide("other", "tw", request)
            with self.assertRaises(PlanConflict):
                await workflow.decide("local", "tw", old_request)
            receipt = await workflow.decide("local", "tw", request)
            self.assertEqual(await workflow.decide("local", "tw", request), receipt)
            store.assert_called_once()
        self.assertEqual(self.plan["budget"], 10600)

    async def test_valid_preview_for_one_intent_cannot_hide_another_edit(self):
        """即使模型交付一个真实草稿，也不能自动略过用户同时要求的删除。"""
        self.plan = create_draft({"destination": "杭州", "departure_city": "上海", "start_date": "2027-01-10",
                                  "trip_days": 2, "travelers": 1, "budget": 10000}, "tw")
        self.plan["planning"]["stage"] = "review"
        self.version = fingerprint(self.plan)

        def deliver_only_budget(wire):
            last_tool = next(message for message in reversed(wire["messages"]) if message["role"] == "tool")
            ref = json.loads(last_tool["content"])["data"]["draft_id"]
            return {"kind": "review", "tasks": [{"kind": "edit", "label": "修改预算", "status": "preview", "refs": [ref]}]}

        workflow = self.workflow([tool("preview_review_changes", {"plan_version": self.version,
                                 "operations": [{"action": "update_budget", "budget": 10500}]})], deliver_only_budget,
                                 {"kind": "clarify", "refs": []})
        result = await workflow.message("local", "tw", self.payload("查询总预算；把预算改成10500；删除那个商场"))
        self.assertEqual(result["status"], "clarify")
        self.assertIn("删除地点", [task["label"] for task in result["blocks"][0]["tasks"]])
        self.assertIn("查询总预算", [task["label"] for task in result["blocks"][0]["tasks"]])
        self.assertFalse(result["blocks"][-1]["can_confirm"])
        continued = await workflow.message("local", "tw", self.payload("商场指哪一站？", "m2", resume_run_id=result["run_id"]))
        self.assertEqual(continued["blocks"][-1]["draft_id"], result["blocks"][-1]["draft_id"])
        request = DraftDecision(conversation_id="conv", plan_version=self.version,
                                draft_id=continued["blocks"][-1]["draft_id"], decision="confirm")
        with patch("agent.chat.review.edit_tools.commit_prepared_review") as commit:
            with self.assertRaisesRegex(PlanConflict, "未完成"):
                await workflow.decide("local", "tw", request)
            commit.assert_not_called()

    async def test_failed_followup_keeps_disabled_draft_and_failure_status(self):
        self.plan = public_review_plan("tw")
        self.version = fingerprint(self.plan)
        workflow = self.workflow([tool("preview_review_changes", {"plan_version": self.version,
            "operations": [{"action": "update_budget", "budget": 10500}]})],
            {"kind": "review", "tasks": [{"kind": "edit", "label": "调整预算", "status": "preview"}]},
            {"kind": "review", "tasks": [{"kind": "edit", "label": "继续调整预算", "status": "failed"}]})
        first = await workflow.message("local", "tw", self.payload("把预算改成10500"))
        second = await workflow.message("local", "tw", self.payload("再改成10600", "m2", resume_run_id=first["run_id"]))
        self.assertEqual(second["status"], "failed")
        self.assertFalse(next(b for b in second["blocks"] if b["kind"] == "preview")["can_confirm"])

    async def test_budget_failure_preserves_preview_and_explicit_retry_gets_fresh_budget(self):
        self.plan = public_review_plan("tw")
        self.version = fingerprint(self.plan)
        recovering = False
        def drive(wire):
            calls = [m for m in wire["messages"] if m["role"] == "tool"]
            if recovering and calls:
                return {"kind": "review", "tasks": [{"kind": "edit", "label": "调整预算", "status": "preview"}]}
            if recovering or len(self.requests) == 1:
                return [tool("preview_review_changes", {"plan_version": self.version,
                    "operations": [{"action": "update_budget", "budget": 10500}]})]
            return [tool("read_review_budget", {"plan_version": self.version})]
        workflow = self.workflow(*([drive] * 35))
        first = await workflow.message("local", "tw", self.payload("把预算改成10500"))
        self.assertEqual((first["status"], first["error"]), ("failed", "BUDGET_EXHAUSTED"))
        preview = next(b for b in first["blocks"] if b["kind"] == "preview")
        self.assertFalse(preview["can_confirm"])
        recovering = True
        second = await workflow.message("local", "tw", self.payload("重新生成完整预览", "m2", resume_run_id=first["run_id"]))
        self.assertEqual(second["status"], "preview")
        self.assertLess(second["usage"]["model_requests"], first["usage"]["model_requests"])

    async def test_malformed_parent_search_without_evidence_still_fails(self):
        malformed = {"kind": "invalid_final_format", "refs": []}
        workflow = self.workflow(malformed, malformed)
        result = await workflow.message("local", "tw", self.payload("TW-11"))
        self.assertEqual((result["status"], result["error"], result["blocks"]), ("failed", "MODEL_SCHEMA_INVALID", []))

    async def test_child_and_parent_failed_format_repairs_keep_verified_search_evidence(self):
        malformed = {"kind": "invalid_final_format", "refs": []}
        child_inputs, parent_inputs = [], []

        def last_tool(wire):
            return json.loads(next(message["content"] for message in reversed(wire["messages"])
                                   if message["role"] == "tool"))

        def child_finishes(wire):
            child_inputs.append(last_tool(wire))
            return malformed

        def parent_finishes(wire):
            parent_inputs.append(last_tool(wire))
            return malformed

        flow = self.workflow(
            [tool("search_and_pick", {"plan_version": self.version, "anchor_item_id": "x",
                                     "city": "台北市", "category": "food"})],
            [tool("search_review_places", {"plan_version": self.version, "query": "餐厅"})],
            child_finishes, child_finishes, parent_finishes, parent_finishes,
        )
        place = {"name": "餐厅", "cityname": "臺北市", "latitude": 25.041, "longitude": 121.501,
                 "types": ["餐饮服务"], "place_id": "test"}
        with patch("agent.chat.review.search.amap_search_places", return_value={"success": True, "places": [place]}) as search, \
                patch("agent.chat.review.search.amap_compute_route", return_value={"success": True, "duration": "420s"}) as walk, \
                patch("agent.chat.review.model_adapter.record_event") as model_events:
            result = await flow.message("local", "tw", self.payload("TW-08"))
        search.assert_called_once()
        walk.assert_called_once()
        self.assertEqual(child_inputs[0]["data"]["candidates"][0]["walk_minutes"], 7)
        self.assertTrue(parent_inputs[0]["ok"])
        self.assertEqual(parent_inputs[0]["data"]["candidates"], child_inputs[0]["data"]["candidates"])
        self.assertEqual([(payload["role"], payload["code"])
                          for event, payload in (call.args for call in model_events.call_args_list)
                          if event == "review_model_error"],
                         [("search", "MODEL_SCHEMA_INVALID")] * 2 + [("parent", "MODEL_SCHEMA_INVALID")] * 2)
        self.assertEqual((result["status"], result["error"]), ("done", None))
        self.assertEqual(result["blocks"][0]["matched_count"], 1)
        self.assertTrue(result["blocks"][0]["warnings"])
        self.assertEqual(result["usage"]["model_requests"], 6)
        for index in (3, 5):
            self.assertFalse(self.requests[index].get("tools"))
            self.assertIn("$.kind", self.requests[index]["messages"][-1]["content"])

    async def test_child_without_evidence_reports_exact_failure_to_parent(self):
        failures = []

        def parent(wire):
            failures.extend(json.loads(m["content"])["error"] for m in wire["messages"] if m["role"] == "tool")
            return {"kind": "clarify", "refs": []}

        malformed = {"kind": "bad", "refs": []}
        flow = self.workflow(
            [tool("search_and_pick", {"plan_version": self.version, "anchor_item_id": "x",
                                     "city": "台北市", "category": "food"})],
            malformed, malformed,
            [tool("search_and_pick", {"plan_version": self.version, "anchor_item_id": "x",
                                     "city": "台北市", "category": "food", "query": " "})], parent,
        )
        with patch("agent.chat.review.search.amap_search_places") as search:
            result = await flow.message("local", "tw", self.payload("TW-08"))
        search.assert_not_called()
        self.assertEqual((result["status"], result["blocks"]), ("clarify", []))
        self.assertEqual(failures[0]["code"], "DELEGATION_FAILED")
        self.assertEqual(failures[0]["cause"], {"role": "search", "stage": "final_output", "code": "MODEL_SCHEMA_INVALID"})
        self.assertEqual(failures, [failures[0], failures[0]])
        self.assertEqual(result["usage"]["model_requests"], 5)

    async def test_stale_child_tool_version_stops_entire_run(self):
        flow = self.workflow(
            [tool("search_and_pick", {"plan_version": self.version, "anchor_item_id": "x",
                                     "city": "台北市", "category": "food"})],
            [tool("search_review_places", {"plan_version": "0" * 64, "query": "餐厅"})],
        )
        with patch("agent.chat.review.search.amap_search_places") as search:
            result = await flow.message("local", "tw", self.payload("TW-08"))
        search.assert_not_called()
        self.assertEqual((result["status"], result["error"], result["blocks"]), ("failed", "STALE_PLAN_VERSION", []))
        self.assertEqual(result["usage"]["model_requests"], 2)

    async def test_final_correction_with_fabricated_refs_does_not_reopen_search(self):
        malformed = {"kind": "bad", "refs": []}
        fabricated = {"kind": "candidates", "refs": ["pl_fake"]}
        args = {"plan_version": self.version, "anchor_item_id": "x", "city": "台北市", "category": "food"}
        for steps in ((malformed, fabricated), ([tool("search_and_pick", args)], malformed, fabricated, malformed, fabricated)):
            workflow = self.workflow(*steps)
            with patch("agent.chat.review.search.amap_search_places") as search:
                result = await workflow.message("local", "tw", self.payload("TW-08"))
            search.assert_not_called()
            self.assertEqual((result["status"], result["blocks"]), ("failed", []))
            self.assertEqual(result["usage"]["model_requests"], len(steps))

    async def test_map_budget_preserves_verified_result_and_stops_parent_without_another_send(self):
        args = {"plan_version": self.version, "anchor_item_id": "x", "city": "台北市", "category": "food"}
        query = {"plan_version": self.version, "query": "餐厅"}
        flow = self.workflow([tool("search_and_pick", args)], [tool("search_review_places", query)],
                             [tool("search_review_places", {**query, "query": "简餐"})])
        place = {"name": "餐厅", "cityname": "臺北市", "latitude": 25.041, "longitude": 121.501,
                 "types": ["餐饮服务"], "place_id": "test"}

        def search_or_exceed(keyword, **kwargs):
            if keyword == "餐厅":
                return {"success": True, "places": [place]}
            try:
                reserve = travel_amap.review_map_reserve.get()
                for _ in range(25):
                    reserve()
            except ReviewModelError as exc:
                return travel_amap.amap_error(exc)

        with patch("agent.chat.review.search.amap_search_places", side_effect=search_or_exceed), \
                patch("agent.chat.review.search.amap_compute_route", return_value={"success": True, "duration": "420s"}):
            result = await flow.message("local", "tw", self.payload("TW-08"))
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["blocks"][0]["matched_count"], 1)
        self.assertEqual(result["usage"]["map_requests"], 24)
        self.assertEqual(result["usage"]["model_requests"], 3)

    async def test_parent_format_failure_does_not_guess_between_verified_groups(self):
        args = {"plan_version": self.version, "anchor_item_id": "x", "city": "台北市", "category": "food"}
        query = {"plan_version": self.version, "query": "餐厅"}

        def shortlist(wire):
            tool_result = next(m for m in reversed(wire["messages"]) if m["role"] == "tool")
            candidates = json.loads(tool_result["content"])["data"]["candidates"]
            return {"kind": "candidates", "refs": [candidates[0]["place_id"]]}

        malformed = {"kind": "bad", "refs": []}
        flow = self.workflow(
            [{**tool("search_and_pick", {**args, "query": word}), "id": str(i)}
             for i, word in enumerate(("餐厅", "简餐"))],
            [tool("search_review_places", query)], shortlist,
            [tool("search_review_places", query)], shortlist, malformed, malformed,
        )
        place = {"name": "餐厅", "cityname": "臺北市", "latitude": 25.041, "longitude": 121.501,
                 "types": ["餐饮服务"], "place_id": "test"}
        with patch("agent.chat.review.search.amap_search_places", return_value={"success": True, "places": [place]}) as search, \
                patch("agent.chat.review.search.amap_compute_route", return_value={"success": True, "duration": "420s"}):
            result = await flow.message("local", "tw", self.payload("TW-08"))
        self.assertEqual(search.call_count, 2)
        self.assertEqual((result["status"], result["error"], result["blocks"]), ("failed", "MODEL_SCHEMA_INVALID", []))

    async def test_resume_keeps_original_run_and_budget(self):
        workflow = self.workflow({"kind": "clarify", "refs": []}, {"kind": "clarify", "refs": []})
        first = await workflow.message("local", "tw", self.payload("找附近餐厅"))
        second = await workflow.message("local", "tw", self.payload("想吃晚餐", "m2", resume_run_id=first["run_id"]))
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual(second["usage"]["rounds"], 2)
        with self.assertRaisesRegex(ValueError, "REVIEW_RUN_CONFLICT"):
            await workflow.message("different", "tw", self.payload("西门町", "m3", resume_run_id=first["run_id"]))

    async def test_old_message_replay_does_not_replace_latest_run(self):
        workflow = self.workflow({"kind": "clarify", "refs": []}, {"kind": "clarify", "refs": []})
        first = await workflow.message("local", "tw", self.payload("第一个问题"))
        second = await workflow.message("local", "tw", self.payload("第二个问题", "m2"))
        with self.assertRaisesRegex(ValueError, "REVIEW_RUN_CONFLICT"):
            await workflow.message("local", "tw", self.payload("改写第一个问题"))
        self.assertEqual(await workflow.message("local", "tw", self.payload("第一个问题")), first)
        self.assertEqual(await workflow.status("local", "tw", "conv"), second)
        self.assertEqual(len(self.requests), 2)

    async def test_fabricated_parent_refs_and_mismatched_requested_day_are_blocked(self):
        for reply in ({"kind": "candidates", "refs": ["pl_fake"]}, {"kind": "facts", "refs": ["day:1"]}):
            workflow = self.workflow([tool("read_review_day", {"plan_version": self.version, "day": 1})],
                                     reply, reply)
            result = await workflow.message("local", "tw", self.payload("TW-07"))
            self.assertEqual(result["error"], "UNVERIFIED_RESULT")
            self.assertEqual(result["blocks"], [])
            self.assertEqual(len(self.requests), 3)

    async def test_search_cannot_change_explicit_category_radius_or_count(self):
        base = {"plan_version": self.version, "anchor_item_id": "x", "city": "台北市",
                "category": "food", "radius_meters": 500, "candidate_count": 3}
        for wrong in ({"category": "hotel"}, {"radius_meters": 3000}, {"candidate_count": 7}):
            workflow = self.workflow([tool("search_and_pick", {**base, **wrong})], {"kind": "clarify", "refs": []})
            with patch("agent.chat.review.search.amap_search_places") as search:
                result = await workflow.message("local", "tw", self.payload("第一天在西门町找餐厅，半径500米，给我三个候选。"))
            search.assert_not_called()
            self.assertEqual(result["status"], "clarify")

    async def test_child_search_preserves_explicit_food_keywords(self):
        args = {"plan_version": self.version, "anchor_item_id": "x", "city": "台北市", "category": "food"}
        search_calls = [tool("search_review_places", {"plan_version": self.version, "query": "餐厅"})]
        workflow = self.workflow([tool("search_and_pick", args)], search_calls, {"kind": "candidates", "refs": []},
                                 search_calls, {"kind": "candidates", "refs": []}, {"kind": "clarify", "refs": []})
        with patch("agent.chat.review.search.amap_search_places", return_value={"success": True, "places": []}) as search:
            await workflow.message("local", "tw", self.payload("第一天找西门町附近的纯素餐厅。"))
        self.assertEqual([call.args[0] for call in search.call_args_list], ["纯素 餐厅"])

        wrong = [tool("search_review_places", {"plan_version": self.version, "query": "素食"})]
        workflow = self.workflow([tool("search_and_pick", {**args, "query": "素食"})], wrong,
                                 {"kind": "candidates", "refs": []}, wrong,
                                 {"kind": "candidates", "refs": []}, {"kind": "clarify", "refs": []})
        with patch("agent.chat.review.search.amap_search_places", return_value={"success": True, "places": []}) as search:
            await workflow.message("local", "tw", self.payload("第一天在西门町找餐厅，不要素食。"))
        self.assertEqual([call.args[0] for call in search.call_args_list], ["餐厅"])
        self.assertGreater(search_constraints("半径" + "9" * 310 + "米")[1], 3000)

    async def test_search_task_allows_only_one_supplement_with_different_keywords(self):
        request = SearchInput(plan_version=self.version, anchor_item_id="x", city="台北市", category="food")
        search_task = NearbySearch(request, (121.50, 25.04), RunBudget())
        with patch("agent.chat.review.search.amap_search_places", return_value={"success": True, "places": []}) as search:
            for query in ("餐厅", "简餐", "台式小吃"):
                result = await search_task.search({"plan_version": self.version, "query": query}, None)
                self.assertEqual(result, {"candidates": []})
        self.assertEqual([call.args[0] for call in search.call_args_list], ["餐厅", "简餐"])

    def test_generic_restaurant_keyword_only_discards_context(self):
        self.assertEqual(restaurant_keyword("臺北市酒店周边18:00晚餐", "台北市"), "餐厅")
        self.assertEqual(restaurant_keyword("露台 儿童餐", "台北市"), "露台 儿童餐")

    async def test_map_send_cap_cache_and_metadata_only(self):
        budget = RunBudget()
        body = b'{"status":"1","pois":[],"hidden":"PRIVATE_MAP_RESPONSE"}'
        sent = []
        lock = Lock()

        def send(url, timeout):
            with lock:
                sent.append(timeout)
            response = io.BytesIO(body)
            response.headers = Message()
            response.status = 200
            return response

        with patch.object(travel_amap, "AMAP_API_KEY", "test"), \
                patch.object(travel_amap.urllib.request, "build_opener", return_value=Mock(open=send)), \
                patch.object(travel_amap, "read_map_cache", return_value=None) as cached, \
                patch.object(travel_amap, "write_map_cache"), patch.object(travel_amap, "write_event") as logs:
            with budget.active():
                results = await asyncio.gather(*(map_call(budget, travel_amap.request_amap, "/v3/place/around",
                    {"keywords": "PRIVATE_MAP_QUERY", "offset": index}) for index in range(25)), return_exceptions=True)
                self.assertEqual(sum(isinstance(value, dict) for value in results), 24)
                self.assertEqual(sum(str(value) == "MAP_BUDGET_EXHAUSTED" for value in results), 1)
                cached.return_value = {"status": "1"}
                self.assertEqual(await map_call(budget, travel_amap.request_amap, "/v3/place/around", {}), {"status": "1"})
        self.assertEqual((len(sent), budget.map_requests), (24, 24))
        self.assertNotIn("PRIVATE_", str(logs.call_args_list))

    async def test_cancelled_map_request_does_not_dispatch_after_logging(self):
        budget = RunBudget()
        entered, release, finished = Event(), Event(), Event()

        def log(*_):
            entered.set()
            release.wait(5)

        def invoke():
            try:
                travel_amap.request_amap("/v3/place/around", {})
            finally:
                finished.set()

        with patch.object(travel_amap, "AMAP_API_KEY", "test"), \
                patch.object(travel_amap.urllib.request, "build_opener") as opener, \
                patch.object(travel_amap, "read_map_cache", return_value=None), \
                patch.object(travel_amap, "write_event", side_effect=log), budget.active():
            task = asyncio.create_task(map_call(budget, invoke))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
                self.assertTrue(await asyncio.to_thread(finished.wait, 5))
            opener.return_value.open.assert_not_called()
        self.assertEqual(budget.map_requests, 0)

    async def test_local_http_stream_status_and_no_body_logging(self):
        workflow = self.workflow({"kind": "clarify", "refs": []}, {"kind": "clarify", "refs": []})
        endpoint = "/api/plans/tw/planning/assistant"
        with patch("service.api.server.ReviewWorkflow", return_value=workflow), \
                patch("service.api.request_logging.get_env_or_dotenv", return_value="1"), \
                patch("service.api.request_logging.write_event") as logs:
            app = create_app(Path("mcp_server.py"), review_enabled=True)
            with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 5555)) as client:
                payload = self.payload("PRIVATE_INBOUND")
                self.assertEqual(client.post(endpoint, json=payload, headers={"Origin": "https://other.example"}).status_code, 403)
                self.assertEqual(client.post(endpoint, json=payload, headers={"X-Forwarded-For": "127.0.0.1"}).status_code, 403)
                first = client.post(endpoint, json=payload, params={"stream": "true"})
                self.assertEqual(first.status_code, 200)
                lines = [json.loads(line) for line in first.iter_lines()]
                self.assertEqual([line["type"] for line in lines], ["progress", "result"])
                first = lines[-1]["data"]
                self.assertEqual(client.post(endpoint, json=payload).json(), first)
                resumed = client.post(endpoint, json=self.payload("想吃晚餐", "m2", resume_run_id=first["run_id"])).json()
                self.assertEqual(resumed["usage"]["rounds"], 2)
                status = client.get(endpoint, params={"conversation_id": "conv", "run_id": first["run_id"]})
                self.assertEqual(status.json(), resumed)
                self.plan["budget"] = 10001
                self.assertEqual(client.get(endpoint, params={"conversation_id": "conv"}).status_code, 409)
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("PRIVATE_INBOUND", str(logs.call_args_list))
        self.assertNotIn("'body':", str(logs.call_args_list))

    async def test_ndjson_produces_progress_and_disconnect_cancels_pending_work(self):
        started, progress, disconnect, cancelled = (asyncio.Event() for _ in range(4))
        workflow = self.workflow()

        async def wait_for_model(*_):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        given = False

        async def receive():
            nonlocal given
            if not given:
                given = True
                return {"type": "http.request", "body": json.dumps(self.payload("找餐厅")).encode(), "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and b'"type":"progress"' in message["body"]:
                progress.set()

        path = "/api/plans/tw/planning/assistant"
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http", "path": path,
                 "root_path": "", "query_string": b"stream=true", "server": ("127.0.0.1", 80),
                 "client": ("127.0.0.1", 5000), "headers": [(b"content-type", b"application/json")]}
        with patch("service.api.server.ReviewWorkflow", return_value=workflow), \
                patch.object(workflow, "message", side_effect=wait_for_model):
            app = create_app(Path("mcp_server.py"), review_enabled=True)
            task = asyncio.create_task(app(scope, receive, send))
            try:
                await asyncio.wait_for(started.wait(), 5)
                await asyncio.wait_for(progress.wait(), 5)
            finally:
                disconnect.set()
                await asyncio.wait_for(task, 5)
        self.assertTrue(cancelled.is_set())
