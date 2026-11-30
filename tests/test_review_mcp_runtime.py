"""审核工具使用真实进程内 MCP；外部模型、地图与数据库在集成边界替换。"""
import asyncio
from copy import deepcopy
from threading import Event
import unittest
from unittest.mock import patch

from agent.chat.review.contracts import SearchInput
from agent.chat.review.evidence import EvidenceLedger, ReviewScope
from agent.chat.review.model_adapter import ModelTurn, RunBudget
from agent.chat.review.search import NearbySearch
from agent.tools.context import ToolContext
from agent.tools.dispatcher import ToolExecutor
from service.storage.planning_jobs import fingerprint


class ReviewMcpRuntimeTest(unittest.IsolatedAsyncioTestCase):
    def runtime(self, *, actor="owner", stage="review"):
        from agent.chat.review.runtime import ReviewRun, ReviewRuntime
        plan = {"plan_id": "plan", "destination": "杭州", "budget": 5000, "currency": "CNY",
                "planning": {"stage": stage, "guide_days": [{"day": 1, "text": "已导入攻略"}]}, "itinerary": [
                    {"day": 1, "item_id": "anchor", "title": "景点", "category": "attraction",
                     "place": {"longitude": 120.1, "latitude": 30.2, "cityname": "杭州市"}}]}
        run = ReviewRun(fingerprint(plan), messages=["查预算"])
        ledger = EvidenceLedger(ReviewScope(actor, "plan", "chat", run.run_id, run.version))
        return ReviewRuntime(run, plan, ledger, None)

    async def call(self, registry, name, args, actor="owner"):
        return await ToolExecutor(registry).execute(name, args, ToolContext(actor_id=actor), allowed=registry.names)

    async def test_parent_schemas_and_dispatch_use_mcp(self):
        runtime = self.runtime()
        from agent.chat.review.catalog import review_tool_session
        async with review_tool_session(runtime, "parent") as registry:
            self.assertIn("apply_review_changes", registry.names)
            self.assertNotIn("search_review_places", registry.names)
            self.assertTrue(all(spec.via_mcp for spec in registry.all()))
            result = await self.call(registry, "read_review_budget", {"plan_version": runtime.run.version})
            self.assertEqual(result.data["budget"], 5000)
            bad = await self.call(registry, "read_review_budget", {"plan_version": runtime.run.version, "extra": 1})
            self.assertFalse(bad.success)

    async def test_search_session_cannot_see_or_call_parent_tools(self):
        runtime = self.runtime()
        from agent.chat.review.catalog import review_tool_session
        task = NearbySearch(SearchInput(plan_version=runtime.run.version, city="杭州", anchor_item_id="anchor",
                                       category="food", radius_meters=1000, candidate_count=1, query="餐厅"),
                            (120.1, 30.2), runtime.run.budget)
        async with review_tool_session(runtime, "search", task=task) as registry:
            self.assertEqual(registry.names, {"search_review_places", "estimate_review_walk"})
            blocked = await self.call(registry, "apply_review_changes", {})
            self.assertFalse(blocked.success)

    async def test_server_authorization_and_runtime_isolation(self):
        first, second = self.runtime(), self.runtime(actor="other")
        from agent.chat.review.catalog import review_tool_session
        async with review_tool_session(first, "parent") as registry:
            # 客户端上下文不能覆盖服务端绑定身份。
            result = await self.call(registry, "read_review_budget", {"plan_version": first.run.version}, actor="other")
            self.assertTrue(result.success)
        self.assertEqual(second.ledger.facts, {})
        self.assertIsNot(first.pending, second.pending)
        self.assertIsNot(first.delegations, second.delegations)
        from agent.chat.review.catalog import review_registry
        unauthorized = await self.call(review_registry(first, "parent"), "read_review_budget",
                                       {"plan_version": first.run.version}, actor="other")
        self.assertEqual(unauthorized.error.code.value, "PERMISSION_DENIED")

    async def test_commit_refreshes_snapshot_scope_and_session_version(self):
        runtime = self.runtime()
        from agent.chat.review.catalog import review_tool_session
        from agent.chat.review.edit_tools import AppliedReview
        before = runtime.run.version
        updated = deepcopy(runtime.plan)
        updated["budget"] = 6200
        applied = AppliedReview("commit", fingerprint(updated), (), "review_changes", [], [], updated)
        async with review_tool_session(runtime, "parent") as registry:
            await self.call(registry, "read_review_budget", {"plan_version": before})
            with patch("agent.chat.review.edit_tools._prepare_review_changes", return_value=None), \
                 patch("agent.chat.review.edit_tools._commit_review_changes", return_value=applied):
                result = await self.call(registry, "apply_review_changes", {"plan_version": before,
                                         "operations": [{"action": "update_budget", "budget": 6200}]})
            self.assertTrue(result.success, result)
            self.assertEqual(runtime.run.version, fingerprint(updated))
            self.assertEqual(runtime.ledger.scope.plan_version, runtime.run.version)
            result = await self.call(registry, "read_review_budget", {"plan_version": runtime.run.version})
            self.assertEqual(result.data["budget"], 6200)
            stale = await self.call(registry, "read_review_budget", {"plan_version": before})
            self.assertEqual(stale.error.details["reason"], "STALE_PLAN_VERSION")
            with patch("agent.chat.review.edit_tools._prepare_review_changes") as commit:
                stale = await self.call(registry, "apply_review_changes", {"plan_version": before,
                                        "operations": [{"action": "update_budget", "budget": 1}]})
                self.assertFalse(stale.success)
                commit.assert_not_called()

    def test_rewrite_role_shares_run_budget(self):
        budget = RunBudget()
        budget.reserve_request("rewriter", new_round=True)
        self.assertEqual((budget.rounds, budget.requests), (1, 1))

    async def test_cancel_mcp_call_reaches_map_reservation(self):
        runtime = self.runtime()
        from agent.chat.review.catalog import review_tool_session
        from service.integrations.travel_amap import review_map_reserve
        started, stopped = Event(), Event()
        def slow_commit(*_):
            reserve = review_map_reserve.get()
            started.set()
            while not stopped.wait(0.01):
                try:
                    reserve()
                except Exception:
                    stopped.set()
                    raise
        async with review_tool_session(runtime, "parent") as registry:
            with patch("agent.chat.review.edit_tools._prepare_review_changes", side_effect=slow_commit):
                call = asyncio.create_task(self.call(registry, "apply_review_changes", {
                    "plan_version": runtime.run.version, "operations": [{"action": "update_budget", "budget": 1}]}))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    call.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await call
                    self.assertTrue(await asyncio.to_thread(stopped.wait, 2))
                finally:
                    stopped.set()

    async def test_walk_fallback_reuses_route_and_reports_actual_minutes(self):
        runtime = self.runtime()
        task = NearbySearch(SearchInput(plan_version=runtime.run.version, city="杭州", anchor_item_id="anchor",
                                       category="food", radius_meters=1000, candidate_count=1, query="餐厅"),
                            (120.1, 30.2), runtime.run.budget)
        places = {"success": True, "places": [{"name": "餐厅", "place_id": "real", "cityname": "杭州市",
                    "longitude": 120.1001, "latitude": 30.2001, "types": ["餐饮服务"]}]}
        with patch("agent.chat.review.search.amap_search_places", return_value=places), \
             patch("agent.chat.review.search.amap_compute_route", return_value={"success": True, "duration": "1200s"}) as route:
            result = await task.search({"plan_version": runtime.run.version, "query": "餐厅"}, runtime.context)
        self.assertEqual(result["candidates"][0]["walk_minutes"], 20)
        self.assertEqual(route.call_count, 1, "放宽时间阈值无需再次查询同一路线")
        self.assertEqual(task.walk_limit_seconds, 1500)

    async def test_raw_search_mcp_rejects_guessed_parent_tool_name(self):
        runtime = self.runtime()
        from agent.chat.review.catalog import review_registry
        from agent.tools.mcp import expose_tools
        from mcp.server.lowlevel import Server
        from mcp.shared.memory import create_connected_server_and_client_session
        task = NearbySearch(SearchInput(plan_version=runtime.run.version, city="杭州", anchor_item_id="anchor",
                                       category="food", radius_meters=1000, candidate_count=1, query="餐厅"),
                            (120.1, 30.2), runtime.run.budget)
        server = Server("role-isolation")
        expose_tools(server, review_registry(runtime, "search", task=task), runtime.context)
        async with create_connected_server_and_client_session(server) as session:
            result = await session.call_tool("apply_review_changes", {"plan_version": runtime.run.version,
                                            "operations": [{"action": "update_budget", "budget": 1}]})
        self.assertTrue(result.isError)
        self.assertEqual(runtime.plan["budget"], 5000)

    def test_read_delivery_uses_recorded_facts_without_draft_contract(self):
        runtime = self.runtime()
        from agent.chat.review.contracts import ParentDelivery
        from agent.chat.review.delivery import task_delivery
        runtime.ledger.facts["budget"] = {"kind": "budget", "ref": "budget", "budget": 5000}
        delivery = ParentDelivery(kind="review", tasks=[
            {"kind": "read", "label": "读取预算", "status": "done", "refs": ["budget"]}])
        result = task_delivery(delivery, runtime.ledger)
        self.assertEqual(result.blocks[-1]["budget"], 5000)

    def test_explicit_day_cannot_be_overridden_by_another_days_item(self):
        from agent.chat.review.edit_tools import ApplyEditRequest, compile_review_operations
        runtime = self.runtime()
        candidate = "pl_" + "b" * 32
        runtime.ledger.map_sources[candidate] = "real"
        runtime.ledger.candidate_groups[candidate] = {"category": "food", "anchor_item_id": "anchor"}
        with self.assertRaises(ValueError):
            compile_review_operations(runtime.plan, runtime.ledger, ApplyEditRequest(
                plan_version=runtime.run.version, operations=[{"action": "review_place", "category": "food",
                    "place_id": candidate, "item_id": "anchor", "day": 2}]))

    async def test_loop_timeout_cancels_tool_without_replay(self):
        runtime = self.runtime()
        from agent.chat.review.loop import run_agent
        from agent.chat.review.model_adapter import ReviewModelError
        from agent.tools.registry import ToolRegistry
        from agent.tools.schemas.inputs import ToolSpec
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def slow_tool(arguments, context):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        class Adapter:
            async def request(self, *args, **kwargs):
                return ModelTurn("", ({"id": "slow", "type": "function", "function": {"name": "slow", "arguments": {}}},))
        registry = ToolRegistry([ToolSpec("slow", "slow", {"type": "object"}, slow_tool)])
        runtime.run.budget._remaining = 0.15
        with self.assertRaises(ReviewModelError) as raised:
            await asyncio.wait_for(run_agent(Adapter(), "parent", [], registry, runtime.context, runtime.run.budget), 3)
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertTrue(started.is_set())
        self.assertTrue(cancelled.is_set())
        self.assertEqual(runtime.run.budget.tools, 1)

    def test_search_intents_match_day_and_do_not_reuse_completed_preferences(self):
        runtime = self.runtime()
        from agent.chat.review.rewrite import RewrittenPlan
        runtime.rewritten = RewrittenPlan(rewritten_prompt="第一天素食，第二天面馆", tasks=[
            {"type": "search", "goal": "素食", "day": 1, "category": "food", "preferred_keywords": ["素食"]},
            {"type": "search", "goal": "面馆", "day": 2, "category": "food", "preferred_keywords": ["面馆"]}])
        runtime.plan["itinerary"].append({"day": 2, "item_id": "day2"})
        request = SearchInput(plan_version=runtime.run.version, city="杭州", category="food", anchor_item_id="day2")
        index, intent = runtime.search_intent(request)
        self.assertEqual(intent.preferred_keywords, ["面馆"])
        runtime.completed_search_tasks.add(index)
        self.assertIsNone(runtime.search_intent(request))

    async def test_cancellation_during_transaction_still_syncs_committed_snapshot(self):
        runtime = self.runtime()
        from agent.chat.review.catalog import review_tool_session
        from agent.chat.review.edit_tools import AppliedReview
        started, release = Event(), Event()
        saved = {**runtime.plan, "budget": 6200}
        applied = AppliedReview("commit", fingerprint(saved), (), "review_changes", [], [], saved)
        def commit(*args):
            started.set()
            if not release.wait(3):
                raise TimeoutError("test transaction was not released")
            return applied
        async with review_tool_session(runtime, "parent") as registry:
            with patch("agent.chat.review.edit_tools._prepare_review_changes", return_value=None), \
                 patch("agent.chat.review.edit_tools._commit_review_changes", side_effect=commit):
                call = asyncio.create_task(self.call(registry, "apply_review_changes", {
                    "plan_version": runtime.run.version, "operations": [{"action": "update_budget", "budget": 6200}]}))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    call.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await call
                finally:
                    release.set()
        self.assertEqual(runtime.run.version, fingerprint(saved))
        self.assertEqual(runtime.plan["budget"], 6200)

    def test_commit_delivery_keeps_receipt_and_search_results_without_navigation(self):
        runtime = self.runtime()
        from agent.chat.review.workflow import ReviewWorkflow
        from agent.chat.review.edit_tools import AppliedReview
        saved = {**runtime.plan, "budget": 6200}
        runtime.accept_commit(AppliedReview("commit", fingerprint(saved), (), "review_changes", [],
                                           [{"kind": "commit", "commit_id": "a" * 32, "plan_version": fingerprint(saved)}], saved))
        ref = "pl_" + "b" * 32
        runtime.ledger.map_sources[ref] = "real"
        runtime.ledger.candidate_groups[ref] = {"kind": "candidates", "city": "杭州", "category": "food", "requested_count": 1,
            "candidates": [{"place_id": ref, "name": "餐厅", "walk_minutes": 10}]}
        reply = ReviewWorkflow(lambda: None, lambda _: (saved, None))._committed_reply(runtime)
        self.assertTrue(any(block["kind"] == "commit" for block in reply["blocks"]))
        self.assertFalse(any(block["kind"] == "ui" for block in reply["blocks"]))
        self.assertTrue(any(block["kind"] == "candidates" for block in reply["blocks"]))

    def test_commit_preserves_prior_delivery_without_reusing_search_authorization(self):
        runtime = self.runtime()
        from agent.chat.review.workflow import ReviewWorkflow
        from agent.chat.review.edit_tools import AppliedReview
        from agent.chat.review.tools import ReviewTools
        ReviewTools(runtime).read_place_detail({"plan_version": runtime.run.version, "day": 1, "item_id": "anchor"},
                                              runtime.context)
        runtime.ledger.facts["guide:1"] = {"kind": "guide", "ref": "guide:1", "day": 1, "text": "已导入攻略"}
        runtime.ledger.facts["budget"] = {"kind": "budget", "ref": "budget", "budget": 5000, "currency": "CNY"}
        ref = "pl_" + "b" * 32
        runtime.ledger.map_sources[ref] = "real"
        runtime.ledger.candidate_groups[ref] = {"kind": "candidates", "city": "杭州", "category": "food", "requested_count": 1,
            "candidates": [{"place_id": ref, "name": "餐厅", "walk_minutes": 10}]}
        saved = {**runtime.plan, "budget": 6200}
        runtime.accept_commit(AppliedReview("commit", fingerprint(saved), (), "review_changes", [],
                                           [{"kind": "commit", "commit_id": "a" * 32, "plan_version": fingerprint(saved)}], saved))
        reply = ReviewWorkflow(lambda: None, lambda _: (saved, None))._committed_reply(runtime)
        self.assertTrue(any(block.get("text") == "已导入攻略" for block in reply["blocks"]))
        self.assertTrue(any(block["kind"] == "place_detail" for block in reply["blocks"]))
        self.assertEqual(next(block for block in reply["blocks"] if block["kind"] == "budget")["budget"], 6200)
        candidate = next(block for block in reply["blocks"] if block["kind"] == "candidates")
        self.assertFalse(candidate.get("selectable", False))
        self.assertTrue(candidate["warnings"])
        self.assertNotIn(ref, runtime.ledger.map_sources)

    async def test_parent_edit_tool_registered_for_review_and_confirmed_only(self):
        from agent.chat.review.catalog import review_tool_session
        from agent.chat.review.edit_tools import AppliedReview

        for stage in ("review", "confirmed"):
            runtime = self.runtime(stage=stage)
            updated = deepcopy(runtime.plan)
            updated["budget"] = 5800
            applied = AppliedReview("commit", fingerprint(updated), (), "review_changes", [], [], updated)
            async with review_tool_session(runtime, "parent") as registry:
                self.assertIn("apply_review_changes", registry.names)
                with patch("agent.chat.review.edit_tools._prepare_review_changes", return_value=None), \
                     patch("agent.chat.review.edit_tools._commit_review_changes", return_value=applied):
                    result = await self.call(registry, "apply_review_changes", {
                        "plan_version": runtime.run.version,
                        "operations": [{"action": "update_budget", "budget": 5800}],
                    })
                self.assertTrue(result.success, f"stage={stage}: {result}")

        non_editable = self.runtime(stage="activities")
        async with review_tool_session(non_editable, "parent") as registry:
            self.assertNotIn("apply_review_changes", registry.names)


if __name__ == "__main__":
    unittest.main()
