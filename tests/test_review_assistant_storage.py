import asyncio
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from unittest.mock import patch
from threading import Barrier
from time import time
from uuid import uuid4

from agent.chat.review.runtime import ReviewRun
from agent.chat.review.workflow import ReviewWorkflow
from service.storage.review_conversations import MySQLReviewStore
from tests.test_review_interaction import Adapter, PLAN, VERSION

from service.storage import planning_jobs, review_checkpoints, review_undo
from service.travel.review import save_review_action


class MemoryDatabase:
    def __init__(self):
        self.row = {"plan_id": "tw", "budget": 10000, "itinerary": "[]", "routes": "[]",
                    "planning": {"stage": "review"}, "updated_at": 0}
        self.actions = {}
        self.fail_insert = False

    @contextmanager
    def transaction(self):
        old = deepcopy((self.row, self.actions))
        try:
            yield self
        except Exception:
            self.row, self.actions = old
            raise

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, args=()):
        self.result = None
        if sql.startswith("SELECT * FROM travel_plans"):
            self.result = deepcopy(self.row)
        elif sql.startswith("UPDATE travel_plans SET "):
            columns = sql.split(" SET ")[1].split(",updated_at=")[0].split(",")
            for column, value in zip(columns, args):
                self.row[column.split("=")[0]] = value
            self.row["updated_at"] += 1
        elif sql.startswith("INSERT INTO review_checkpoints"):
            if self.fail_insert:
                raise RuntimeError("fixture insert failure")
            action_id, plan_id, conversation_id, state = args
            self.actions[action_id] = {"status": "undo_ready", "state_json": state,
                                       "plan_id": plan_id, "conversation_id": conversation_id}
        elif sql.startswith("SELECT status,state_json"):
            action = self.actions.get(args[0])
            if action and (action["plan_id"], action["conversation_id"]) == args[1:]:
                self.result = deepcopy(action)
        elif sql.startswith("UPDATE review_checkpoints"):
            state, action_id = args
            self.actions[action_id].update(status="undo_done", state_json=state)
        elif sql.startswith("DELETE FROM review_checkpoints"):
            pass
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.result


class ReviewUndoStorageTest(unittest.TestCase):
    def setUp(self):
        self.db = MemoryDatabase()
        for mock in (patch.object(review_undo, "transaction", self.db.transaction),
                     patch.object(review_undo, "row_to_plan", deepcopy),
                     patch.object(review_undo, "ensure_review_checkpoints")):
            mock.start()
            self.addCleanup(mock.stop)
        self.original = deepcopy(self.db.row)
        self.version = planning_jobs.fingerprint(self.original)
        self.intent = review_undo.EditIntent("a" * 32, "local", "chat", self.version, "budget")

    def save(self):
        return review_undo.save("tw", self.intent, {**self.original, "budget": 10500})

    def test_atomic_budget_save_and_replay(self):
        self.assertEqual(self.db.actions, {})
        result, card = self.save()
        self.assertEqual(result["budget"], 10500)
        self.assertEqual(result["itinerary"], self.original["itinerary"])
        receipt = review_undo.undo("tw", "local", "chat", self.intent.action_id, card["plan_version"])
        self.assertEqual(self.db.row["budget"], 10000)
        self.assertNotEqual(receipt["plan_version"], self.version)
        before = deepcopy(self.db.row)
        self.assertEqual(review_undo.undo("tw", "local", "chat", self.intent.action_id, card["plan_version"]), receipt)
        self.assertEqual(self.db.row, before)

    def test_manual_budget_save_writes_no_other_business_columns(self):
        plan = {**self.original, "itinerary": [], "routes": []}
        payload = {"plan_version": planning_jobs.fingerprint(plan), "operations": [
            {"action": "update_budget", "payload": {"budget": 10500}},
        ]}
        with patch.object(planning_jobs, "transaction", self.db.transaction), \
                patch.object(planning_jobs, "row_to_plan", return_value=plan), \
                patch("service.travel.review.audit_plan", return_value={}), \
                patch("service.travel.review.get_plan", return_value=({**plan, "budget": 10500}, None)):
            save_review_action(plan, "review_changes", payload)
        self.assertEqual(self.db.row, {**self.original, "budget": 10500, "updated_at": 1})

    def test_manual_budget_noop_keeps_the_version(self):
        with patch.object(planning_jobs, "transaction", self.db.transaction), \
                patch.object(planning_jobs, "row_to_plan", deepcopy):
            planning_jobs.save_review_changes("tw", self.original, self.original, budget_only=True)
        self.assertEqual(self.db.row, self.original)

    def test_manual_activity_noop_keeps_the_version(self):
        plan = {**self.original, "itinerary": [{
            "day": 1, "item_id": "stop", "reference_id": "visit", "category": "attraction",
            "time_of_day": "09:30", "duration_minutes": 90, "estimated_cost": 0,
            "ticket_required": False, "visit_tips": "",
        }], "routes": [], "planning": {"stage": "review", "activities": [{
            "id": "visit", "duration_minutes": 90, "estimated_cost": 0,
            "ticket_required": False, "visit_tips": "",
        }]}}
        details = {"activity_id": "visit", "duration_minutes": 90, "estimated_cost": 0,
                   "ticket_required": False, "visit_tips": ""}
        payload = {"plan_version": planning_jobs.fingerprint(plan), "operations": [
            {"action": "update_activity", "payload": {**details, "duration_minutes": 120}},
            {"action": "update_activity", "payload": details},
        ]}
        with patch.object(planning_jobs, "transaction", self.db.transaction), \
                patch.object(planning_jobs, "row_to_plan", return_value=plan), \
                patch.object(review_undo, "row_to_plan", return_value=plan), \
                patch("service.travel.review.audit_plan", return_value={}), \
                patch("service.travel.review.get_plan", return_value=(plan, None)):
            save_review_action(plan, "review_changes", payload)
            self.assertEqual(self.db.row, self.original)
            intent = review_undo.EditIntent("b" * 32, "local", "chat", payload["plan_version"], "activity", "visit")
            linked = save_review_action(plan, "review_changes", {**payload, "operations": payload["operations"][1:]},
                                        intent=intent)
            self.assertIsNone(linked["undo_card"])
        self.assertEqual(self.db.row, self.original)

    def test_record_failure_rolls_back_plan(self):
        self.db.fail_insert = True
        with self.assertRaisesRegex(RuntimeError, "insert failure"):
            self.save()
        self.assertEqual(self.db.row, self.original)
        self.assertEqual(self.db.actions, {})

    def test_raced_edit_or_publish_invalidates_action(self):
        for field, value in (("budget", 11000), ("planning", {"stage": "confirmed"})):
            self.db.row = deepcopy(self.original)
            card = self.save()[1]
            self.db.row[field] = value
            before = deepcopy(self.db.row)
            with self.assertRaises(planning_jobs.PlanConflict):
                review_undo.undo("tw", "local", "chat", self.intent.action_id, card["plan_version"])
            self.assertEqual(self.db.row, before)


@unittest.skipUnless(os.environ.get("TRAVEL_DB_HOST") == "127.0.0.1"
                     and os.environ.get("TRAVEL_DB_NAME", "").startswith("travel_e2e_"),
                     "requires the isolated MySQL schema from tests.travel_e2e")
class ReviewUndoMySQLTest(unittest.TestCase):
    def setUp(self):
        from service.storage import travel_db
        from service.travel.planning import create_draft

        self.db = travel_db
        self.plan_id = uuid4().hex
        self.plan = create_draft({"destination": "台湾", "departure_city": "上海", "start_date": "2027-01-01",
                                  "trip_days": 3, "travelers": 2, "budget": 10000}, self.plan_id)
        self.plan["planning"]["stage"] = "review"
        self.plan["planning"]["day_departures"] = {"1": "08:00"}
        travel_db.save_plan(self.plan)
        self.plan = travel_db.get_plan(self.plan_id)[0]
        self.intent = review_undo.EditIntent(uuid4().hex, "local", "chat", planning_jobs.fingerprint(self.plan), "budget")

    def get_plan(self):
        return self.db.get_plan(self.plan_id)[0]

    def save(self):
        return review_undo.save(self.plan_id, self.intent, {**self.plan, "budget": 10500})

    def test_confirmed_draft_receipt_replays_after_storage_reload(self):
        """新版本与回执须一同持久化，重送旧版本不能再改一次预算。"""
        key = review_checkpoints.ReviewCommitKey(uuid4().hex, self.plan_id, "local", "chat",
                                                  planning_jobs.fingerprint(self.plan))
        response = {"status": "done", "blocks": []}
        updated = {**self.plan, "budget": 10500}
        receipt = review_checkpoints.commit_review_preview(key, updated, response, budget_only=True, intent=self.intent)
        self.assertEqual(review_checkpoints.completed_review(key), receipt)
        self.assertEqual(review_checkpoints.commit_review_preview(key, {**updated, "budget": 1}, response,
                                                                  budget_only=True), receipt)
        saved = self.get_plan()
        self.assertEqual(saved["budget"], 10500)
        self.assertEqual(planning_jobs.fingerprint(saved), receipt["plan_version"])
        foreign = review_checkpoints.ReviewCommitKey(key.draft_id, key.plan_id, "other", key.conversation_id, key.plan_version)
        with self.assertRaises(planning_jobs.PlanConflict):
            review_checkpoints.completed_review(foreign)
        wrong_case = review_checkpoints.ReviewCommitKey(key.draft_id, key.plan_id, key.actor_id, "Chat", key.plan_version)
        self.assertIsNone(review_checkpoints.completed_review(wrong_case))

    def test_rollback_if_undo_card_insert_fails(self):
        from pymysql import IntegrityError
        from service.storage.review_checkpoints import offer

        offer(self.intent.action_id, self.plan_id, self.intent.conversation_id, {})
        with self.assertRaises(IntegrityError):
            self.save()
        self.assertEqual(self.get_plan(), self.plan)
        self.assertEqual(review_undo.cards(self.plan_id, "local", "chat"), [])

    def test_undo_and_publish_compete_for_same_snapshot(self):
        saved, card = self.save()
        expected = card["plan_version"]
        barrier = Barrier(2)

        def undo():
            barrier.wait(10)
            return review_undo.undo(self.plan_id, "local", "chat", self.intent.action_id, expected)

        def publish():
            barrier.wait(10)
            published = {**saved, "planning": {**saved["planning"], "stage": "confirmed"}}
            self.db.save_plan(published, expected_version=expected)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [pool.submit(undo), pool.submit(publish)]
            statuses = []
            for result in outcomes:
                try:
                    result.result(timeout=15)
                    statuses.append("ok")
                except planning_jobs.PlanConflict:
                    statuses.append("conflict")
        self.assertCountEqual(statuses, ["ok", "conflict"])
        plan = self.get_plan()
        if statuses[0] == "ok":
            self.assertEqual((plan["planning"]["stage"], plan["budget"]), ("review", 10000))
        else:
            self.assertEqual((plan["planning"]["stage"], plan["budget"]), ("confirmed", 10500))

    def test_scope_restore_and_replay_use_the_original_receipt(self):
        saved, card = self.save()
        expected = card["plan_version"]
        self.assertEqual(review_undo.cards(self.plan_id, "local", "chat"), [card])
        self.assertEqual(review_undo.cards(self.plan_id, "other", "chat"), [])
        with self.assertRaises(planning_jobs.PlanConflict):
            review_undo.undo(self.plan_id, "local", "other", self.intent.action_id, expected)
        receipt = review_undo.undo(self.plan_id, "local", "chat", self.intent.action_id, expected)
        self.assertEqual(review_undo.undo(self.plan_id, "local", "chat", self.intent.action_id, expected), receipt)
        restored = self.get_plan()
        self.assertEqual({**restored, "updated_at": self.plan["updated_at"]}, self.plan)
        self.assertNotEqual(planning_jobs.fingerprint(restored), planning_jobs.fingerprint(saved))
        self.assertEqual(review_undo.cards(self.plan_id, "local", "chat")[0]["status"], "undone")

    def test_expired_card_does_not_restore(self):
        saved, card = self.save()
        with planning_jobs.transaction() as conn, conn.cursor() as cursor:
            cursor.execute("UPDATE review_checkpoints SET expires_at=UTC_TIMESTAMP() WHERE checkpoint_id=%s",
                           (self.intent.action_id,))
        self.assertEqual(review_undo.cards(self.plan_id, "local", "chat"), [])
        with self.assertRaises(planning_jobs.PlanConflict):
            review_undo.undo(self.plan_id, "local", "chat", self.intent.action_id, card["plan_version"])
        self.assertEqual(self.get_plan(), saved)

    def test_manual_save_before_undo_invalidates_card(self):
        saved, card = self.save()
        planning_jobs.save_review_changes(self.plan_id, saved, {**saved, "budget": 11000})
        with self.assertRaises(planning_jobs.PlanConflict):
            review_undo.undo(self.plan_id, "local", "chat", self.intent.action_id, card["plan_version"])
        self.assertEqual(self.get_plan()["budget"], 11000)
        self.assertEqual(review_undo.cards(self.plan_id, "local", "chat")[0]["status"], "stale")

    def test_undo_before_manual_save_invalidates_editor_snapshot(self):
        saved, card = self.save()
        review_undo.undo(self.plan_id, "local", "chat", self.intent.action_id, card["plan_version"])
        with self.assertRaises(planning_jobs.PlanConflict):
            planning_jobs.save_review_changes(self.plan_id, saved, {**saved, "budget": 11000})
        self.assertEqual(self.get_plan()["budget"], 10000)

    def test_mcp_edit_taken_from_pre_undo_snapshot_cannot_overwrite_restore(self):
        from service.mcp.server import update_travel_profile

        _, card = self.save()

        def save_after_undo(plan, **options):
            review_undo.undo(self.plan_id, "local", "chat", self.intent.action_id, card["plan_version"])
            return self.db.save_plan(plan, **options)

        with patch("service.mcp.server.save_plan", side_effect=save_after_undo):
            result = update_travel_profile(self.plan_id, {"pace": "slow"})
        self.assertFalse(result["success"])
        self.assertEqual(self.get_plan()["budget"], 10000)


class ReviewStorageWiringTest(unittest.TestCase):
    def test_runtime_uses_mysql_storage(self):
        workflow = ReviewWorkflow(lambda: None, lambda _: (None, None))
        self.assertIsInstance(workflow._store, MySQLReviewStore)


@unittest.skipUnless(os.getenv('TRAVEL_DB_HOST') == '127.0.0.1'
                     and os.getenv('TRAVEL_DB_NAME', '').startswith('travel_e2e_'),
                     'requires isolated MySQL')
class MySQLReviewStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = MySQLReviewStore()
        self.key = ('actor', uuid4().hex, 'Chat')
        self.run = ReviewRun('version')
        self.run.messages = ['你好']

    def test_workflow_resumes_and_replays_across_instances(self):
        async def scenario():
            adapter = Adapter()
            first = ReviewWorkflow(lambda: adapter, lambda _: (PLAN, None))
            next_worker = ReviewWorkflow(lambda: adapter, lambda _: (PLAN, None))
            actor = uuid4().hex
            payload = {'conversation_id': 'Chat', 'message_id': 'first', 'plan_version': VERSION, 'text': '核对预算'}
            paused = await first.message(actor, 'plan', payload)
            self.assertEqual(paused['status'], 'waiting_user')
            self.assertEqual(await next_worker.status(actor, 'plan', 'Chat'), paused)
            self.assertEqual(await next_worker.message(actor, 'plan', payload), paused)
            answer = {**payload, 'message_id': 'answer', 'resume_run_id': paused['run_id'],
                      'answer': {'question_id': paused['blocks'][-1]['question_id'], 'option_ids': ['day2']}}
            done = await next_worker.message(actor, 'plan', answer)
            self.assertEqual(done['status'], 'done')
            num_calls = len(adapter.calls)
            self.assertEqual(await first.message(actor, 'plan', answer), done)
            self.assertEqual(len(adapter.calls), num_calls)

        asyncio.run(scenario())

    def test_persisted_reply_is_replayed_after_another_run_starts(self):
        self.assertIsNone(self.store.start(self.key, self.run.run_id, self.run.run_id, 'version', 'Message', 'digest'))
        answer = {'status': 'completed', 'run_id': self.run.run_id, 'message': '已完成', 'blocks': []}
        self.store.complete(self.key, self.run.run_id, None, answer,
                            {'request_id': 'Message', 'digest': 'digest'}, '你好', {})
        with self.assertRaisesRegex(ValueError, 'REVIEW_RUN_CONFLICT'):
            self.store.save(self.key, self.run.run_id, None, {'status': 'failed'}, {})
        self.assertEqual(self.store.get(self.key)[2], answer)
        self.store.start(self.key, uuid4().hex, uuid4().hex, 'version', 'next', 'next-digest')
        self.assertEqual(type(self.store)().find_reply(self.key, 'Message'), ('digest', answer))
        self.assertEqual(self.store.start(self.key, uuid4().hex, uuid4().hex, 'version', 'Message', 'digest'), answer)
        self.assertIsNone(self.store.find_reply(self.key, 'message'))
        self.assertIsNone(self.store.get((*self.key[:2], 'chat')))
        self.assertEqual(self.store.recent(self.key), [('你好', '已完成', {})])

    def test_concurrent_start_and_resume_each_have_one_winner(self):
        def compete(action):
            gate = Barrier(2)

            def attempt(index):
                gate.wait(timeout=5)
                try:
                    action(type(self.store)(), index)
                except ValueError as exc:
                    self.assertEqual(str(exc), 'REVIEW_RUN_CONFLICT')
                    return False
                return True

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sorted(pool.map(attempt, range(2))), [False, True])

        runs = [self.run, ReviewRun('version')]
        compete(lambda store, index: store.start(self.key, runs[index].run_id, runs[index].run_id,
                                                 'version', f'msg{index}', 'digest'))
        run_id = self.store.get(self.key)[2]['run_id']
        winner = next(run for run in runs if run.run_id == run_id)
        winner.expires_at = time() + 60
        self.store.save(self.key, winner.run_id, winner.expires_at,
                        {'status': 'waiting_user', 'run_id': run_id, 'blocks': []},
                        {'question': {'question_id': 'question'}})
        with self.assertRaisesRegex(ValueError, 'REVIEW_RUN_CONFLICT'):
            self.store.claim(self.key, run_id, 'wrong-question', uuid4().hex)
        compete(lambda store, _: store.claim(self.key, run_id, 'question', uuid4().hex))
        with self.assertRaisesRegex(ValueError, 'REVIEW_RUN_CONFLICT'):
            self.store.save(self.key, winner.run_id, None, {'status': 'failed'}, {})
        self.assertEqual(self.store.get(self.key)[0], 'running')

    def test_expiry_and_late_writes_cannot_replace_newer_run(self):
        self.store.start(self.key, self.run.run_id, self.run.run_id, 'version', 'old', 'digest')
        reply = {'status': 'waiting_user', 'blocks': [{'kind': 'question'}]}
        self.run.expires_at = time() - 1
        self.store.save(self.key, self.run.run_id, self.run.expires_at, reply, {})
        status, _, expired = self.store.get(self.key)
        self.assertEqual((status, expired['error'], expired['blocks']), ('expired', 'REVIEW_QUESTION_EXPIRED', []))
        with self.assertRaisesRegex(ValueError, 'REVIEW_RUN_CONFLICT'):
            self.store.save(self.key, self.run.run_id, None, {'status': 'failed'}, {})
        newer = ReviewRun('version')
        self.store.start(self.key, newer.run_id, newer.run_id, 'version', 'new', 'new-digest')
        with self.assertRaisesRegex(ValueError, 'REVIEW_RUN_CONFLICT'):
            self.store.complete(self.key, self.run.run_id, None, reply,
                                {'request_id': 'old', 'digest': 'digest'}, '你好', {})
        self.assertEqual(self.store.get(self.key)[2]['run_id'], newer.run_id)
        self.assertIsNone(self.store.find_reply(self.key, 'old'))
