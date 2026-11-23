"""Regression checks for generation worker ownership."""
import unittest
import os
import subprocess
import sys
import time
from uuid import uuid4
from unittest.mock import MagicMock, patch

from service.travel import generation_jobs
from service.storage import travel_db
from service.storage import planning_jobs


class PlanningFailoverTests(unittest.TestCase):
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
        self.assertEqual(planning_jobs.read_checkpoint(self.plan_id, digest), {'step': 1})
        with self.assertRaises(planning_jobs.LeaseLost):
            planning_jobs.save_checkpoint(self.plan_id, digest, {'step': 2}, job_id=job_id, lease=old)
        with self.assertRaises(planning_jobs.LeaseLost):
            planning_jobs.commit_result(self.plan_id, job_id, plan, plan, lease=old)
        planning_jobs.commit_result(self.plan_id, job_id, plan, plan, lease=new)
        self.assertEqual(planning_jobs.read_job(self.plan_id)['status'], 'completed')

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

