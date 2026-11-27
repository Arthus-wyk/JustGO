"""Redis wake-up signals for generation jobs durably stored in MySQL."""

import logging
from functools import lru_cache
from threading import Event

from redis import Redis, RedisError
from service.storage.redis_cache import connect_redis, redis_prefix

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3
_IO_TIMEOUT_SECONDS = 0.1
_MAX_SIGNALS = 64
_SIGNAL_TTL_SECONDS = 60


@lru_cache(maxsize=2)
def _client(*, blocking: bool) -> tuple[Redis, str]:
    # 与 POI 缓存共享实例，但阻塞等待需要独立连接池和更长的读取超时。
    client = connect_redis(timeout=_WAIT_SECONDS + 1 if blocking else _IO_TIMEOUT_SECONDS,
                           connect_timeout=_IO_TIMEOUT_SECONDS)
    prefix = redis_prefix("TRAVEL_GENERATION_QUEUE_PREFIX")
    return client, f"{prefix}:generation:wakeup:v1"


def notify_worker() -> None:
    """Signal after the caller commits a new job."""
    try:
        client, key = _client(blocking=False)
        with client.pipeline(transaction=True) as transaction:
            transaction.lpush(key, "1")
            transaction.ltrim(key, 0, _MAX_SIGNALS - 1)
            transaction.expire(key, _SIGNAL_TTL_SECONDS)
            transaction.execute()
    except (RedisError, OSError, ValueError):
        # 任务在发信号前已提交 MySQL，运行中的 Redis 故障只影响唤醒延迟。
        logger.debug("Unable to publish generation wake-up signal")


def wait_for_work(stop: Event) -> None:
    """Return on a signal or timeout so the worker can check MySQL again."""
    if stop.is_set():
        return
    try:
        client, key = _client(blocking=True)
        client.blpop(key, timeout=_WAIT_SECONDS)
        return
    except (RedisError, OSError, ValueError):
        logger.debug("Unable to wait for generation wake-up signal")
    stop.wait(1)
