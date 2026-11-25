"""Run durable generation jobs independently from the HTTP process."""
import logging
import threading
from uuid import uuid4

from service.storage import generation_queue, planning_jobs
from service.travel.generation_jobs import execute_claimed_job
from observability import flush, span
from observability.context import use_trace_context

logger = logging.getLogger(__name__)


def _heartbeat(lease, stop):
    while not stop.wait(10):
        try:
            if not planning_jobs.renew_lease(lease):
                with use_trace_context(lease.get('trace_context') or {}):
                    with span("lease_renewal_failed", metadata={"task_id": lease['job_id'],
                              "worker_id": lease['worker_id'], "fencing_token": lease['lease_version']}) as observation:
                        observation.update(level="WARNING", metadata={"status": "lease_lost"})
                return
        except Exception:
            logger.exception('generation lease renewal failed job_id=%s', lease['job_id'])
            with use_trace_context(lease.get('trace_context') or {}):
                with span("lease_renewal_failed", metadata={"task_id": lease['job_id'],
                          "worker_id": lease['worker_id'], "fencing_token": lease['lease_version']}) as observation:
                    observation.update(level="ERROR", metadata={"status": "error"})


def run_worker(stop=None):
    stop = stop or threading.Event()
    worker_id = uuid4().hex
    try:
        _run_worker_loop(stop, worker_id)
    finally:
        flush()


def _run_worker_loop(stop, worker_id):
    while not stop.is_set():
        try:
            lease = planning_jobs.claim_job(worker_id)
            if lease is None:
                generation_queue.wait_for_work(stop)
                continue
            done = threading.Event()
            heartbeat = threading.Thread(target=_heartbeat, args=(lease, done), daemon=True)
            heartbeat.start()
            try:
                execute_claimed_job(lease)
            finally:
                done.set()
                heartbeat.join()
        except Exception:
            logger.exception('generation worker failed worker_id=%s', worker_id)
            stop.wait(2)


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    run_worker()
