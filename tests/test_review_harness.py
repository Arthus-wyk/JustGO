from dataclasses import replace
import unittest

from agent.chat.review.evidence import EvidenceLedger, ReviewScope
from agent.chat.review.catalog import review_registry
from agent.chat.review.runtime import ReviewRun, ReviewRuntime
from agent.tools.registry import ToolRegistry
from agent.tools.context import ToolContext
from agent.tools.dispatcher import ToolExecutor
from service.storage.planning_jobs import fingerprint


def build_review_registry(role, plan, ledger):
    run = ReviewRun(ledger.scope.plan_version, run_id=ledger.scope.run_id)
    runtime = ReviewRuntime(run, plan, ledger, None)
    registry = review_registry(runtime, "parent")
    return ToolRegistry(spec for spec in registry.all()
                        if role == "parent" and spec.name == "read_review_place_detail")


class ReviewDetailTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plan = {
            "plan_id": "plan", "currency": "TWD",
            "itinerary": [
                {"day": 1, "item_id": "first", "title": "Taipei 101", "reference_id": "a",
                 "duration_minutes": 90, "ticket_required": False, "estimated_cost": 0,
                 "visit_tips": "Private address and phone"},
                {"day": 2, "item_id": "second", "title": "Taipei 101", "reference_id": "a"},
                {"day": 2, "item_id": "old", "title": "Legacy place"},
                {"day": 2, "item_id": "mcp-place", "notes": "Private MCP note", "booking_required": True},
                {"day": 2, "item_id": "pending", "lodging_pending": True, "estimated_cost": 0},
            ],
            "planning": {"activities": [{"id": "a", "duration_minutes": 120,
                                         "ticket_required": True, "estimated_cost": 600,
                                         "note": "Private fallback note"}]},
        }
        self.scope = ReviewScope("owner", "plan", "chat", "run", fingerprint(self.plan))
        self.ledger = EvidenceLedger(self.scope)
        self.registry = build_review_registry("parent", self.plan, self.ledger)

    async def call(self, item_id="first", day=1, **overrides):
        actor_id = overrides.pop("actor_id", "owner")
        args = {"day": day, "item_id": item_id, "plan_version": self.scope.plan_version, **overrides}
        return await ToolExecutor(self.registry).execute(
            "read_review_place_detail", args, ToolContext(actor_id=actor_id), allowed=self.registry.names,
        )

    async def test_existing_values_and_private_notes(self):
        result = await self.call()
        self.assertTrue(result.success)
        self.assertEqual(result.data["duration_minutes"], 90)
        self.assertIs(result.data["ticket_required"], False)
        self.assertEqual(result.data["estimated_cost"], 0)
        self.assertEqual(result.data["currency"], "TWD")
        self.assertNotIn("Private", str(result.to_dict()))
        self.assertEqual(self.ledger.place_detail(self.scope, "first").visit_tips,
                         "Private address and phone")

    async def test_fallback_and_unknown_fields(self):
        result = await self.call("second", 2)
        self.assertEqual(result.data["duration_minutes"], 120)
        self.assertIs(result.data["ticket_required"], True)
        self.assertEqual(result.data["estimated_cost"], 600)
        self.assertEqual(self.ledger.place_detail(self.scope, "second").visit_tips,
                         "Private fallback note")
        old = await self.call("old", 2)
        for field in ("duration_minutes", "ticket_required", "estimated_cost"):
            self.assertIsNone(old.data[field])

    async def test_wrong_day_unknown_item_stale_version_and_unknown_arguments(self):
        for result in (await self.call(day=2), await self.call("fake")):
            self.assertEqual(result.error.details["reason"], "ITEM_NOT_FOUND")
        result = await self.call(plan_version="0" * 64)
        self.assertEqual(result.error.details["reason"], "STALE_PLAN_VERSION")
        self.assertFalse((await self.call(notes=True)).success)
        self.assertFalse((await self.call(day=True)).success)
        self.assertIsNone(self.ledger.place_detail(self.scope, "first"))

    async def test_scope_and_registry_block_unauthorized_access(self):
        self.assertFalse((await self.call(actor_id="other")).success)
        self.assertTrue((await self.call()).success)
        for field, value in (("actor_id", "other"), ("plan_id", "another"), ("conversation_id", "another"),
                             ("run_id", "another"), ("plan_version", "0" * 64)):
            self.assertIsNone(self.ledger.place_detail(replace(self.scope, **{field: value}), "first"))
        child = build_review_registry("search", self.plan, self.ledger)
        self.assertEqual(child.names, set())
        self.assertEqual(self.registry.names, {"read_review_place_detail"})
        for name in ("save_review_changes", "preview_budget_change", "update_itinerary_item"):
            result = await ToolExecutor(self.registry).execute(
                name, {}, ToolContext(actor_id="owner"), allowed={name},
            )
            self.assertFalse(result.success)

    async def test_registry_uses_a_snapshot_and_rejects_a_mismatched_baseline(self):
        self.plan["itinerary"][0]["duration_minutes"] = 180
        self.assertEqual((await self.call()).data["duration_minutes"], 90)
        with self.assertRaises(ValueError):
            build_review_registry("parent", self.plan, self.ledger)

    async def test_legacy_notes_booking_and_unresolved_lodging(self):
        result = await self.call("mcp-place", 2)
        self.assertTrue(result.success)
        self.assertIsNone(result.data["ticket_required"])
        self.assertEqual(self.ledger.place_detail(self.scope, "mcp-place").visit_tips, "Private MCP note")
        result = await self.call("pending", 2)
        self.assertEqual(result.error.details["reason"], "ITEM_NOT_FOUND")
        self.assertIsNone(self.ledger.place_detail(self.scope, "pending"))

    async def test_currency_is_preserved_as_stored(self):
        self.plan["currency"] = "twd"
        self.scope = replace(self.scope, plan_version=fingerprint(self.plan))
        self.ledger = EvidenceLedger(self.scope)
        self.registry = build_review_registry("parent", self.plan, self.ledger)
        self.assertEqual((await self.call()).data["currency"], "twd")
