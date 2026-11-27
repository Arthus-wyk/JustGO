"""经过校验的公共 POI 数据缓存。"""
from __future__ import annotations

import json
import logging
from functools import lru_cache

import redis

from service.config import get_env_or_dotenv
from service.storage.redis_cache import connect_redis, redis_prefix
from service.utils.replay_hooks import amap_interceptor

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _client():
    # 启动阶段已统一校验 Redis，POI 请求仍沿用毫秒级预算，
    # Redis 运行中故障时交给现有 MySQL 或地图查询回退路径处理。
    try:
        timeout_ms = int(get_env_or_dotenv("TRAVEL_POI_REDIS_TIMEOUT_MS", "50"))
    except (ValueError, TypeError):
        timeout_ms = 50
    timeout = (timeout_ms if timeout_ms > 0 else 50) / 1000
    return connect_redis(timeout=timeout, connect_timeout=timeout)


def _key(kind, poi_id):
    prefix = redis_prefix("TRAVEL_POI_REDIS_PREFIX")
    return f"{prefix}:poi:v1:{kind}:{poi_id}"


def read_poi_cache(kind, poi_id):
    if amap_interceptor.get() is not None:
        return "bypass", None
    try:
        data = _client().get(_key(kind, poi_id))
    except (redis.RedisError, OSError, ValueError):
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
    try:
        _client().set(_key(kind, poi_id), json.dumps(value, ensure_ascii=False), ex=ttl_seconds)
    except (redis.RedisError, OSError, ValueError):
        logger.warning("POI Redis write failed")


def cache_ttl(name, default):
    try:
        return max(0, int(get_env_or_dotenv(name, str(default))))
    except ValueError:
        logger.warning("Invalid POI Redis TTL")
        return 0
