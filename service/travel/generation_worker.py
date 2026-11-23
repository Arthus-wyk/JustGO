"""Run durable generation jobs independently from the HTTP process."""
import logging
import threading
from uuid import uuid4

from service.storage import planning_jobs
from service.travel.generation_jobs import execute_claimed_job

logger = logging.getLogger(__name__)


def _heartbeat(lease, stop):
    while not stop.wait(10):
        try:
            if not planning_jobs.renew_lease(lease):
                return
        except Exception:
            logger.exception('generation lease renewal failed job_id=%s', lease['job_id'])


def run_worker(stop=None):
    stop = stop or threading.Event()
    worker_id = uuid4().hex
    while not stop.is_set():
        try:
            lease = planning_jobs.claim_job(worker_id)
            if lease is None:
                stop.wait(1)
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
