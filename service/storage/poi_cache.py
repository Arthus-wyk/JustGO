"""Optional Redis cache for validated public POI data."""
from __future__ import annotations

import json
import logging
from functools import lru_cache
from urllib.parse import urlsplit

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from service.config import get_env_or_dotenv
from service.utils.replay_hooks import amap_interceptor

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _client():
    if get_env_or_dotenv("TRAVEL_POI_REDIS_ENABLED", "0") != "1":
        return None
    url = get_env_or_dotenv("TRAVEL_POI_REDIS_URL", "")
    try:
        timeout = int(get_env_or_dotenv("TRAVEL_POI_REDIS_TIMEOUT_MS", "50")) / 1000
        if not url.startswith(("redis://", "rediss://")) or urlsplit(url).query or timeout <= 0:
            raise ValueError("invalid cache settings")
        return redis.Redis.from_url(url, socket_timeout=timeout, socket_connect_timeout=timeout,
                                    max_connections=32, retry=Retry(NoBackoff(), 0))
    except (ValueError, TypeError):
        logger.warning("Invalid POI Redis configuration")
        return None


def _key(kind, poi_id):
    prefix = get_env_or_dotenv("TRAVEL_POI_REDIS_PREFIX", "travel-planner")
    return f"{prefix}:poi:v1:{kind}:{poi_id}"


def read_poi_cache(kind, poi_id):
    if amap_interceptor.get() is not None:
        return "bypass", None
    client = _client()
    if client is None:
        return "bypass", None
    try:
        data = client.get(_key(kind, poi_id))
    except redis.RedisError:
        logger.warning("POI Redis read failed")
        return "error", None
    if data is None:
        return "miss", None
    try:
        return "hit", json.loads(data)
    except (ValueError, UnicodeDecodeError, TypeError):
        return "miss", None


def write_poi_cache(kind, poi_id, value, *, ttl_seconds):
    if amap_interceptor.get() is not None or ttl_seconds <= 0:
        return
    client = _client()
    if client is None:
        return
    try:
        client.set(_key(kind, poi_id), json.dumps(value, ensure_ascii=False), ex=ttl_seconds)
    except redis.RedisError:
        logger.warning("POI Redis write failed")


def cache_ttl(name, default):
    try:
        return max(0, int(get_env_or_dotenv(name, str(default))))
    except ValueError:
        logger.warning("Invalid POI Redis TTL")
        return 0
