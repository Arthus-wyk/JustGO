"""Run durable generation jobs independently from the HTTP process."""
import logging
import threading
from uuid import uuid4

from service.storage import generation_queue, planning_jobs
from service.storage.travel_db import initialize_generation_storage
from service.travel.generation_jobs import execute_claimed_job
from service.travel.xhs_photos import run_photo_consumer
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
    """校验基础设施后并行启动生成和补图，退出时通知后台线程停止领取。"""
    stop = stop or threading.Event()
    worker_id = uuid4().hex
    photo_stop = threading.Event()
    photo_thread = None
    try:
        # 领取任务前与 API 做同样的检查。启动异常直接退出，避免落入循环不断重试。
        initialize_generation_storage()
        # 图片网络请求可能比停止等待长，守护线程离开后 Redis 租约负责未完成任务的恢复。
        photo_thread = threading.Thread(target=run_photo_consumer, args=(photo_stop,), daemon=True,
                                        name="xhs-photo-consumer")
        photo_thread.start()
        _run_worker_loop(stop, worker_id)
    finally:
        photo_stop.set()
        if photo_thread is not None and photo_thread.ident is not None:
            photo_thread.join(timeout=2)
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
