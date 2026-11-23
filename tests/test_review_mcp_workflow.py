import os
from tempfile import TemporaryDirectory
from pathlib import Path
"""LLM Rewrite -> 父/子 MCP 工具 -> 直接提交的复合请求回归。"""
from copy import deepcopy
import json
import asyncio
from threading import Event
import unittest
from unittest.mock import patch

import httpx

from agent.chat.review.model_adapter import ModelAdapter
from agent.chat.review.workflow import ReviewWorkflow
from service.storage.planning_jobs import fingerprint
from service.utils.model_client import OpenAICompatibleClient
from tests.live_review_actions import public_review_plan


class ReviewMcpWorkflowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        environment = patch.dict(os.environ, {"REVIEW_HISTORY_DB_PATH": str(Path(folder.name) / "history.sqlite")})
        environment.start()
        self.addCleanup(environment.stop)

    async def test_budget_timeout_during_commit_returns_resolved_saved_version(self):
        from agent.chat.review.edit_tools import AppliedReview
        from agent.chat.review.model_adapter import ModelTurn
        persisted = public_review_plan("timeout-save")
        before = fingerprint(persisted)
        class Adapter:
            async def request(self, role, messages, tools, budget, **kwargs):
                if role == "rewriter":
                    return ModelTurn(json.dumps({"rewritten_prompt": "修改预算", "tasks": [
                        {"type": "edit", "goal": "修改预算"}]}), ())
                budget._deadline = budget._clock() + 0.6
                return ModelTurn("", ({"id": "commit", "type": "function", "function": {
                    "name": "apply_review_changes", "arguments": {"plan_version": before,
                        "operations": [{"action": "update_budget", "budget": 6200}]}}},))
            async def aclose(self):
                pass
        def commit(*args):
            Event().wait(1)
            persisted["budget"] = 6200
            return AppliedReview("commit", fingerprint(persisted), (), "review_changes", [],
                                 [{"kind": "commit", "commit_id": "a" * 32, "plan_version": fingerprint(persisted)}], deepcopy(persisted))
        workflow = ReviewWorkflow(Adapter, lambda _: (deepcopy(persisted), None))
        with patch("agent.chat.review.edit_tools._prepare_review_changes", return_value=None), \
             patch("agent.chat.review.edit_tools._commit_review_changes", side_effect=commit):
            result = await asyncio.wait_for(workflow.message("owner", persisted["plan_id"], {
                "conversation_id": "chat", "message_id": "m1", "plan_version": before, "text": "预算改为6200"}), 5)
        self.assertEqual(persisted["budget"], 6200, result)
        self.assertEqual(result["plan_version"], fingerprint(persisted), result)
        self.assertEqual(result["status"], "clarify", result)
        self.assertTrue(any(block["kind"] == "commit" and block["plan_version"] == result["plan_version"] for block in result["blocks"]))

    async def test_transaction_cancellation_status_and_replay_report_saved_result(self):
        from agent.chat.review.edit_tools import AppliedReview, apply_review_changes
        from agent.chat.review.runtime import ReviewRuntime
        persisted = public_review_plan("cancel-save")
        before = fingerprint(persisted)
        started, release = Event(), Event()
        def commit(*args):
            started.set()
            if not release.wait(3):
                raise TimeoutError("test transaction was not released")
            persisted["budget"] = 6200
            return AppliedReview("commit", fingerprint(persisted), (), "review_changes", [],
                                 [{"kind": "commit", "commit_id": "a" * 32, "plan_version": fingerprint(persisted)}], deepcopy(persisted))
        async def respond(run, plan, ledger):
            runtime = ReviewRuntime(run, plan, ledger, None)
            return await apply_review_changes(runtime, {"plan_version": run.version,
                "operations": [{"action": "update_budget", "budget": 6200}]}, runtime.context)
        workflow = ReviewWorkflow(lambda: None, lambda _: (deepcopy(persisted), None))
        payload = {"conversation_id": "chat", "message_id": "m1", "plan_version": before, "text": "预算改为6200"}
        with patch.object(workflow, "_respond", side_effect=respond), \
             patch("agent.chat.review.edit_tools._prepare_review_changes", return_value=None), \
             patch("agent.chat.review.edit_tools._commit_review_changes", side_effect=commit) as transaction:
            call = asyncio.create_task(workflow.message("owner", persisted["plan_id"], payload))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                call.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await call
            finally:
                release.set()
            status = await workflow.status("owner", persisted["plan_id"], "chat")
            self.assertEqual(status["plan_version"], fingerprint(persisted))
            self.assertEqual(status["status"], "clarify")
            self.assertTrue(any(block["kind"] == "commit" and block["plan_version"] == status["plan_version"] for block in status["blocks"]))
            replay = await workflow.message("owner", persisted["plan_id"], payload)
            self.assertEqual(replay, status)
            self.assertEqual(transaction.call_count, 1)

    async def test_error_after_commit_keeps_saved_version_and_reload(self):
        from agent.chat.review.edit_tools import AppliedReview
        from agent.chat.review.evidence import EvidenceLedger, ReviewScope
        from agent.chat.review.model_adapter import ReviewModelError
        from agent.chat.review.runtime import ReviewRun, ReviewRuntime
        plan = public_review_plan("saved-then-error")
        run = ReviewRun(fingerprint(plan), messages=["调整预算后读取"])
        ledger = EvidenceLedger(ReviewScope("owner", plan["plan_id"], "chat", run.run_id, run.version))
        runtime = ReviewRuntime(run, plan, ledger, None)
        updated = {**plan, "budget": 6200}
        runtime.accept_commit(AppliedReview("commit", fingerprint(updated), (), "review_changes", [],
                                           [{"kind": "commit", "commit_id": "a" * 32, "plan_version": fingerprint(updated)}], updated))
        from agent.chat.review.rewrite import RewrittenPlan
        rewrite = RewrittenPlan(rewritten_prompt="调整预算后读取", tasks=[{"type": "edit", "goal": "调整预算"}])
        workflow = ReviewWorkflow(lambda: None, lambda _: (updated, None))
        with patch("agent.chat.review.workflow.rewrite_user_intent", return_value=rewrite), \
             patch("agent.chat.review.workflow.run_agent", side_effect=ReviewModelError("STALE_PLAN_VERSION")):
            reply = await workflow._run_parent(runtime, None, True)
        self.assertEqual(reply["plan_version"], fingerprint(updated))
        self.assertEqual(reply["status"], "clarify")
        self.assertTrue(any(block["kind"] == "commit" and block["plan_version"] == reply["plan_version"] for block in reply["blocks"]))
        self.assertIn("已保存", reply["message"])

    async def test_rewrite_search_and_add_saves_without_second_selection(self):
        persisted = public_review_plan("mcp-compound")
        before = fingerprint(persisted)
        tools_seen = []
        tool_results = []
        def call(name, arguments):
            return {"tool_calls": [{"id": str(len(tools_seen)), "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments)}}]}
        def transport(request):
            wire = json.loads(request.content)
            messages = wire["messages"]
            names = {tool["function"]["name"] for tool in wire.get("tools", [])}
            tools_seen.append(names)
            last_tool = next((m for m in reversed(messages) if m["role"] == "tool"), None)
            if last_tool:
                tool_results.append(json.loads(last_tool["content"]))
            if not names:
                message = {"content": json.dumps({"rewritten_prompt": "搜索并新增第1天餐厅", "tasks": [
                    {"type": "search", "goal": "搜索餐厅", "day": 1, "category": "food", "query": "餐厅"},
                    {"type": "edit", "goal": "加入第一天", "day": 1, "category": "food"}]})}
            elif names == {"search_review_places", "estimate_review_walk"}:
                if last_tool:
                    candidate = json.loads(last_tool["content"])["data"]["candidates"][0]
                    message = {"content": json.dumps({"kind": "candidates", "refs": [candidate["place_id"]]})}
                else:
                    message = call("search_review_places", {"plan_version": before, "query": "餐厅"})
            elif last_tool is None:
                message = call("search_and_pick", {"plan_version": before, "city": "杭州",
                    "anchor_item_id": "guided-1-wulin-square", "radius_meters": 1000,
                    "category": "food", "candidate_count": 1, "query": "餐厅"})
            elif json.loads(last_tool["content"])["data"].get("kind") == "candidates":
                candidate = json.loads(last_tool["content"])["data"]["candidates"][0]
                message = call("apply_review_changes", {"plan_version": before, "operations": [
                    {"action": "review_place", "place_id": candidate["place_id"], "category": "food", "day": 1}]})
            else:
                message = {"content": json.dumps({"kind": "review", "tasks": [
                    {"kind": "edit", "label": "添加餐厅", "status": "done"}]})}
            return httpx.Response(200, json={"choices": [{"message": message,
                "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]})
        client = OpenAICompatibleClient("https://model.example", "fixture", transport=httpx.MockTransport(transport))
        workflow = ReviewWorkflow(lambda: ModelAdapter(client, "fixture"), lambda _: (deepcopy(persisted), None))
        place = {"place_id": "verified-poi", "name": "合成餐厅", "address": "杭州市", "cityname": "杭州市", "types": ["餐饮服务"],
                 "longitude": 120.1645, "latitude": 30.2725, "cost_per_person": 50}
        def commit(key, action, payload, updated, response, **kwargs):
            saved = deepcopy(updated)
            saved["updated_at"] = "2026-11-22T10:00:01"
            persisted.clear()
            persisted.update(saved)
            return {**response, "plan_version": fingerprint(saved)}, saved
        with patch("agent.chat.review.search.amap_search_places", return_value={"success": True, "places": [place]}), \
             patch("agent.chat.review.search.amap_compute_route", return_value={"success": True, "duration": "600s"}), \
             patch("service.travel.map_planning.lookup_review_place", return_value=place), \
             patch("agent.chat.review.edit_tools.commit_review_changes", side_effect=commit), \
             patch("service.config.AMAP_API_KEY", ""):
            reply = await workflow.message("owner", persisted["plan_id"], {
                "conversation_id": "compound", "message_id": "m1", "plan_version": before,
                "text": "找一家新餐厅加进第一天"})
        self.assertEqual(reply["status"], "done", reply)
        self.assertNotEqual(reply["plan_version"], before, tool_results)
        self.assertEqual(reply["plan_version"], fingerprint(persisted))
        food = next(item for item in persisted["itinerary"] if item["category"] == "food")
        self.assertEqual((food["day"], food["place"]["place_id"]), (1, "verified-poi"))
        self.assertIn({"search_review_places", "estimate_review_walk"}, tools_seen)
        self.assertFalse(any(block["kind"] in {"preview", "question"} for block in reply["blocks"]))
        self.assertTrue(any(block["kind"] == "commit" and block["plan_version"] == reply["plan_version"] for block in reply["blocks"]))
        status = await workflow.status("owner", persisted["plan_id"], "compound", reply["run_id"])
        self.assertEqual(status["plan_version"], reply["plan_version"])
        sends = len(tools_seen)
        replay = await workflow.message("owner", persisted["plan_id"], {
            "conversation_id": "compound", "message_id": "m1", "plan_version": before,
            "text": "找一家新餐厅加进第一天"})
        self.assertEqual(replay, reply, "网络重送应返回同一已提交回执")
        self.assertEqual(len(tools_seen), sends)
