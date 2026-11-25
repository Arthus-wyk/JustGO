"""Redis wake-up signals for generation jobs durably stored in MySQL."""

import logging
from functools import lru_cache
from threading import Event
from urllib.parse import urlsplit

from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

from service.config import get_env_or_dotenv

logger = logging.getLogger(__name__)

_WAIT_SECONDS = 3
_IO_TIMEOUT_SECONDS = 0.1
_MAX_SIGNALS = 64
_SIGNAL_TTL_SECONDS = 60


@lru_cache(maxsize=2)
def _client(*, blocking: bool) -> tuple[Redis, str] | None:
    if get_env_or_dotenv("TRAVEL_GENERATION_QUEUE_ENABLED", "0") != "1":
        return None
    url = get_env_or_dotenv("TRAVEL_GENERATION_QUEUE_REDIS_URL", "redis://127.0.0.1:6379/0")
    prefix = get_env_or_dotenv("TRAVEL_GENERATION_QUEUE_PREFIX", "travel-planner").strip()
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname or parsed.query or not prefix:
            raise ValueError("invalid queue configuration")
        client = Redis.from_url(
            url,
            socket_timeout=_WAIT_SECONDS + 1 if blocking else _IO_TIMEOUT_SECONDS,
            socket_connect_timeout=_IO_TIMEOUT_SECONDS,
            max_connections=32,
            retry=Retry(NoBackoff(), 0),
        )
    except ValueError:
        logger.warning("Invalid generation Redis queue configuration")
        return None
    return client, f"{prefix}:generation:wakeup:v1"


def notify_worker() -> None:
    """Signal after the caller commits a new job."""
    connection = _client(blocking=False)
    if connection is None:
        return
    client, key = connection
    try:
        with client.pipeline(transaction=True) as transaction:
            transaction.lpush(key, "1")
            transaction.ltrim(key, 0, _MAX_SIGNALS - 1)
            transaction.expire(key, _SIGNAL_TTL_SECONDS)
            transaction.execute()
    except (RedisError, UnicodeError):
        logger.debug("Unable to publish generation wake-up signal")


def wait_for_work(stop: Event) -> None:
    """Return on a signal or timeout so the worker can check MySQL again."""
    if stop.is_set():
        return
    connection = _client(blocking=True)
    if connection is not None:
        client, key = connection
        try:
            client.blpop(key, timeout=_WAIT_SECONDS)
            return
        except (RedisError, UnicodeError):
            logger.debug("Unable to wait for generation wake-up signal")
    stop.wait(1)
