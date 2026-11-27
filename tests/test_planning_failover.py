"""Regression checks for generation worker ownership."""
import unittest
import os
import subprocess
import sys
import time
import json
from contextlib import contextmanager
from uuid import uuid4
from unittest.mock import MagicMock, patch

from service.travel import generation_jobs
from service.storage import travel_db
from service.storage import planning_jobs
from observability.context import create_trace_context
from opentelemetry import trace


class PlanningFailoverTests(unittest.TestCase):
    def test_context_is_written_and_restored_from_lease(self):
        cur = MagicMock()
        planning_jobs._save_trace_context(cur, "p", "j")
        update = next(call for call in cur.execute.call_args_list if "SET trace_context" in call.args[0])
        stored = json.loads(update.args[1][0])
        self.assertEqual(stored["job_id"], "j")
        self.assertIn("traceparent", stored["carrier"])
        self.assertIsInstance(stored["queued_at"], (int, float))

        cur.fetchone.return_value = {"plan_id": "p", "job_id": "j", "plan_json": "{}", "payload_json": "{}",
                                    "retry_requested": False, "lease_version": 1,
                                    "trace_context": json.dumps(stored)}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        @contextmanager
        def transaction():
            yield conn
        with patch.object(planning_jobs, "ensure_jobs"), patch.object(planning_jobs, "transaction", transaction):
            lease = planning_jobs.claim_job("w")
        self.assertEqual(lease["trace_context"], stored["carrier"])
        self.assertEqual(lease["trace_queued_at"], stored["queued_at"])
        self.assertEqual(lease["lease_version"], 2)

    def test_context_write_failure_is_isolated_by_savepoint(self):
        cur = MagicMock()
        def execute(sql, *args):
            if "SET trace_context" in sql:
                raise RuntimeError("monitoring storage unavailable")
        cur.execute.side_effect = execute
        planning_jobs._save_trace_context(cur, "p", "j")
        self.assertTrue(any("ROLLBACK TO SAVEPOINT" in call.args[0] for call in cur.execute.call_args_list))

    def test_stale_context_from_previous_job_is_not_reused(self):
        cur = MagicMock()
        cur.fetchone.return_value = {"plan_id": "p", "job_id": "new", "plan_json": "{}", "payload_json": "{}",
                                    "retry_requested": False, "lease_version": 0,
                                    "trace_context": json.dumps({"job_id": "old", "carrier": create_trace_context()})}
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        @contextmanager
        def transaction():
            yield conn
        with patch.object(planning_jobs, "ensure_jobs"), patch.object(planning_jobs, "transaction", transaction):
            lease = planning_jobs.claim_job("w")
        self.assertEqual(lease["trace_context"], {})
        self.assertIsNone(lease["trace_queued_at"])

    def test_completed_attempt_records_total_task_duration(self):
        lease = {"plan_id": "p", "job_id": "j", "worker_id": "w", "lease_version": 2,
                 "plan": {}, "payload": {}, "retry": False, "trace_queued_at": 100.0}
        observation = MagicMock()
        with patch.object(generation_jobs.store, "read_checkpoint", return_value=None), \
             patch.object(generation_jobs.store, "update_job"), \
             patch.object(generation_jobs.store, "commit_result"), \
             patch.object(generation_jobs, "run_planning_action", return_value={"plan": {"planning": {}}}), \
             patch("service.travel.generation_jobs.time.time", return_value=105.0):
            generation_jobs.execute_job("p", "j", {}, {}, retry=True, lease=lease, _observation=observation)
        observation.update.assert_any_call(metadata={"status": "completed", "task_duration_ms": 5000.0})

    def test_failed_job_duration_is_recorded_after_status_write(self):
        lease = {"plan_id": "p", "job_id": "j", "worker_id": "w", "lease_version": 1,
                 "plan": {}, "payload": {}, "trace_queued_at": 100.0}
        observation = MagicMock()
        with patch.object(generation_jobs.store, "read_checkpoint", return_value=None), \
             patch.object(generation_jobs.store, "update_job") as update, \
             patch.object(generation_jobs, "run_planning_action", side_effect=ValueError("failure")), \
             patch("service.utils.request_log.log_error"), \
             patch("service.travel.generation_jobs.time.time", return_value=105.0):
            generation_jobs.execute_job("p", "j", {}, {}, retry=True, lease=lease, _observation=observation)
        self.assertEqual(update.call_args.args[2], "failed")
        observation.update.assert_any_call(level="ERROR", metadata={"status": "failed", "task_duration_ms": 5000.0})

    def test_worker_restores_persisted_trace_for_each_attempt(self):
        carrier = create_trace_context()
        lease = {"plan_id": "p", "job_id": "j", "worker_id": "w", "lease_version": 2,
                 "plan": {}, "payload": {}, "retry": False, "trace_context": carrier}
        seen = []
        def execute(*args, **kwargs):
            seen.append(trace.get_current_span().get_span_context().trace_id)
        with patch.object(generation_jobs, "execute_job", side_effect=execute):
            generation_jobs.execute_claimed_job(lease)
            generation_jobs.execute_claimed_job({**lease, "worker_id": "next", "lease_version": 3})
        self.assertNotEqual(seen[0], 0)
        self.assertEqual(seen[0], seen[1])

    def test_bad_monitoring_context_does_not_stop_worker(self):
        lease = {"plan_id": "p", "job_id": "j", "worker_id": "w", "lease_version": 1,
                 "plan": {}, "payload": {}, "retry": False, "trace_context": {"traceparent": 3}}
        with patch.object(generation_jobs, "execute_job") as execute:
            generation_jobs.execute_claimed_job(lease)
        execute.assert_called_once()

    def test_delete_plan_also_removes_durable_job_input(self):
        conn = MagicMock()
        conn.__enter__.return_value = conn
        cur = conn.cursor.return_value.__enter__.return_value
        cur.execute.return_value = 1
        with patch.object(travel_db, 'ensure_schema'), patch.object(generation_jobs.store, 'ensure_jobs'), \
             patch.object(generation_jobs.store, 'connect', return_value=conn):
            self.assertEqual(travel_db.delete_plan('p'), (1, None))
        queries = [call.args[0] for call in cur.execute.call_args_list]
        self.assertTrue(any('DELETE FROM planning_job_leases' in query for query in queries))
        conn.commit.assert_called_once()

    def test_worker_restarts_from_checkpoint(self):
        lease = {"plan_id": "p", "job_id": "j", "worker_id": "w", "lease_version": 2,
                 "plan": {}, "payload": {"text": "guide"}, "retry": False}
        checkpoint = {"schema_version": generation_jobs.CHECKPOINT_SCHEMA_VERSION,
                      "resume_stage": "route_agent", "plan": {}, "trace": []}
        with patch.object(generation_jobs.store, "read_checkpoint", return_value=checkpoint), \
             patch.object(generation_jobs.store, "update_job"), \
             patch.object(generation_jobs.store, "commit_result"), \
             patch.object(generation_jobs, "run_planning_action", return_value={"plan": {"planning": {}}}) as run:
            generation_jobs.execute_claimed_job(lease)
        self.assertEqual(run.call_args.kwargs["resume"]["resume_stage"], "route_agent")

    def test_restored_checkpoint_is_recorded_on_worker_attempt(self):
        lease = {"plan_id": "p", "job_id": "j", "worker_id": "w", "lease_version": 2,
                 "plan": {}, "payload": {}, "retry": False}
        checkpoint = {"schema_version": generation_jobs.CHECKPOINT_SCHEMA_VERSION,
                      "resume_stage": "route_agent", "plan": {}, "trace": []}
        observation = MagicMock()
        with patch.object(generation_jobs.store, "read_checkpoint", return_value=checkpoint), \
             patch.object(generation_jobs.store, "update_job"), patch.object(generation_jobs.store, "commit_result"), \
             patch.object(generation_jobs, "run_planning_action", return_value={"plan": {"planning": {}}}):
            generation_jobs.execute_job("p", "j", {}, {}, retry=True, lease=lease, _observation=observation)
        observation.update.assert_any_call(metadata={"checkpoint_id": "p"})

    def test_expired_lease_stops_without_marking_job_failed(self):
        lease = {"plan_id": "p", "job_id": "j", "worker_id": "old", "lease_version": 1,
                 "plan": {}, "payload": {}, "retry": False}
        with patch.object(generation_jobs.store, "read_checkpoint", return_value=None), \
             patch.object(generation_jobs.store, "update_job", side_effect=generation_jobs.store.LeaseLost) as update:
            generation_jobs.execute_claimed_job(lease)
        self.assertEqual(update.call_count, 1)


@unittest.skipUnless(os.getenv('TRAVEL_FAILOVER_TEST') == '1', 'requires isolated MySQL')
class PlanningFailoverMySQLTests(unittest.TestCase):
    def setUp(self):
        from service.config import DB_NAME
        from service.travel.planning import create_draft
        if not DB_NAME.startswith('travel_failover_test_'):
            self.fail('Refusing to run against a non-test database')
        self.plan_id = uuid4().hex
        plan = create_draft({'destination': '杭州', 'departure_city': '上海',
            'start_date': '2027-01-01', 'trip_days': 2, 'travelers': 1, 'budget': 5000}, self.plan_id)
        travel_db.save_plan(plan)
        self.addCleanup(travel_db.delete_plan, self.plan_id)

    def test_expired_worker_cannot_write_after_takeover(self):
        job_id, plan = planning_jobs.create_job(self.plan_id, {'text': '西湖'})
        old = planning_jobs.claim_job('a' * 32)
        self.assertIsNone(planning_jobs.claim_job('b' * 32))
        digest = planning_jobs.fingerprint({'plan': plan, 'payload': {'text': '西湖'}})
        planning_jobs.save_checkpoint(self.plan_id, digest, {'step': 1}, job_id=job_id, lease=old)
        with planning_jobs.connect() as conn, conn.cursor() as cur:
            cur.execute('UPDATE planning_job_leases SET lease_expires_at=UTC_TIMESTAMP()-INTERVAL 1 SECOND WHERE plan_id=%s', (self.plan_id,))
        new = planning_jobs.claim_job('b' * 32)
        self.assertEqual(new['lease_version'], old['lease_version'] + 1)
        self.assertIn('traceparent', old['trace_context'])
        self.assertEqual(new['trace_context'], old['trace_context'])
        self.assertEqual(planning_jobs.read_checkpoint(self.plan_id, digest), {'step': 1})
        with self.assertRaises(planning_jobs.LeaseLost):
            planning_jobs.save_checkpoint(self.plan_id, digest, {'step': 2}, job_id=job_id, lease=old)
        with self.assertRaises(planning_jobs.LeaseLost):
            planning_jobs.commit_result(self.plan_id, job_id, plan, plan, lease=old)
        planning_jobs.commit_result(self.plan_id, job_id, plan, plan, lease=new)
        self.assertEqual(planning_jobs.read_job(self.plan_id)['status'], 'completed')

    def test_worker_attempt_spans_survive_real_lease_takeover(self):
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from observability import configure
        from observability.langfuse_backend import LangfuseBackend

        exporter, provider = InMemorySpanExporter(), TracerProvider()
        backend = LangfuseBackend.__new__(LangfuseBackend)
        backend.client = Langfuse(public_key=uuid4().hex, secret_key="test", tracer_provider=provider,
                                  span_exporter=exporter, flush_at=1)
        configure(backend)
        try:
            planning_jobs.create_job(self.plan_id, {"text": "西湖"})
            old = planning_jobs.claim_job("a" * 32)
            with planning_jobs.connect() as conn, conn.cursor() as cur:
                cur.execute("UPDATE planning_job_leases SET lease_expires_at=UTC_TIMESTAMP()-INTERVAL 1 SECOND WHERE plan_id=%s", (self.plan_id,))
            new = planning_jobs.claim_job("b" * 32)
            with patch.object(generation_jobs, "execute_job"):
                generation_jobs.execute_claimed_job(old)
                generation_jobs.execute_claimed_job(new)
            backend.flush()
            attempts = [item for item in exporter.get_finished_spans() if item.name == "worker_attempt"]
            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0].context.trace_id, attempts[1].context.trace_id)
            self.assertNotEqual(attempts[0].context.span_id, attempts[1].context.span_id)
        finally:
            configure(None)
            provider.shutdown()

    def test_existing_lease_table_is_upgraded_for_trace_context(self):
        planning_jobs.ensure_jobs()
        with planning_jobs.connect() as conn, conn.cursor() as cur:
            cur.execute("ALTER TABLE planning_job_leases DROP COLUMN trace_context")
        planning_jobs.ensure_jobs.cache_clear()
        try:
            planning_jobs.ensure_jobs()
            with planning_jobs.connect() as conn, conn.cursor() as cur:
                cur.execute("SHOW COLUMNS FROM planning_job_leases LIKE 'trace_context'")
                self.assertIsNotNone(cur.fetchone())
            planning_jobs.create_job(self.plan_id, {"text": "西湖"})
            self.assertIn("traceparent", planning_jobs.claim_job("a" * 32)["trace_context"])
        finally:
            planning_jobs.ensure_jobs.cache_clear()
            planning_jobs.ensure_jobs()

    def test_delete_cancels_queued_job_and_clears_input(self):
        planning_jobs.create_job(self.plan_id, {'text': '西湖'})
        self.assertEqual(travel_db.delete_plan(self.plan_id), (1, None))
        self.assertIsNone(planning_jobs.claim_job('c' * 32))
        with planning_jobs.connect() as conn, conn.cursor() as cur:
            cur.execute('SELECT * FROM planning_job_leases WHERE plan_id=%s', (self.plan_id,))
            self.assertIsNone(cur.fetchone())

    def test_killed_claimant_is_replaced_after_lease_expiry(self):
        planning_jobs.create_job(self.plan_id, {'text': '西湖'})
        code = ("from service.storage.planning_jobs import claim_job; import time; "
                "claim_job('d'*32, lease_seconds=2); print('claimed', flush=True); time.sleep(30)")
        process = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), 'claimed')
            process.kill()
            process.wait(timeout=5)
            time.sleep(3)
            lease = planning_jobs.claim_job('e' * 32)
            self.assertIsNotNone(lease)
            self.assertEqual(lease['lease_version'], 2)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()

