"""景点补图队列及所有搜图入口共用的 Redis 节流。"""

import json
from functools import lru_cache
from uuid import uuid4

from service.storage.redis_cache import connect_redis, redis_prefix


COOLDOWN_SECONDS = 30
_LEASE_SECONDS = 120
_PAUSE_SECONDS = 300
_QUEUE_LIMIT = 4096

_ENQUEUE = """
local id, payload, scheduled, capacity = ARGV[1], ARGV[2], ARGV[3], tonumber(ARGV[4])
if redis.call('SISMEMBER', KEYS[3], id) == 1 then
    if scheduled == '1' and redis.call('LREM', KEYS[2], 1, id) == 1 then
        redis.call('RPUSH', KEYS[1], id)
    end
    return 0
end
if redis.call('SCARD', KEYS[3]) >= capacity then return -1 end
redis.call('SADD', KEYS[3], id)
redis.call('HSET', KEYS[4], id, payload)
local queue = scheduled == '1' and KEYS[1] or KEYS[2]
redis.call('RPUSH', queue, id)
return 1
"""

_CLAIM = """
if redis.call('EXISTS', KEYS[5], KEYS[6], KEYS[7]) ~= 0 then return false end
local id = redis.call('LINDEX', KEYS[1], 0) or redis.call('LINDEX', KEYS[2], 0)
if not id then return false end
local payload = redis.call('HGET', KEYS[4], id)
if not payload then return false end
redis.call('SET', KEYS[5], ARGV[1], 'EX', ARGV[2])
return payload
"""

_FINISH = """
if redis.call('GET', KEYS[5]) ~= ARGV[1] then return 0 end
local id, outcome = ARGV[2], ARGV[3]
if outcome == 'done' then
    redis.call('LREM', KEYS[1], 1, id)
    redis.call('LREM', KEYS[2], 1, id)
    redis.call('SREM', KEYS[3], id)
    redis.call('HDEL', KEYS[4], id)
elseif outcome == 'retry' then
    redis.call('HSET', KEYS[4], id, ARGV[4])
end
redis.call('DEL', KEYS[5])
return 1
"""

_RESERVE_SEARCH = """
if redis.call('EXISTS', KEYS[2]) == 1 then return false end
return redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2])
"""

_COOL_DOWN = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], 'cooldown', 'EX', ARGV[2])
return 1
"""


class PhotoSearchBusy(RuntimeError):
    """全局搜图窗口正在节流，或渠道处于暂停期。"""


@lru_cache(maxsize=1)
def _connection():
    """复用必开的 Redis 实例，补图与普通任务用独立键和连接池。"""
    client = connect_redis(timeout=1, connect_timeout=1)
    prefix = redis_prefix("TRAVEL_GENERATION_QUEUE_PREFIX") + ":xhs:photos:v1"
    fields = ("scheduled", "pending", "seen", "payloads", "lease", "search", "paused")
    return client, tuple(f"{prefix}:{field}" for field in fields)


def enqueue(jobs):
    """批量登记补图，按排程优先级排队并用 POI Set 原子去重。返回因容量推迟的任务数。"""
    client, keys = _connection()
    with client.pipeline(transaction=False) as pipeline:
        for job in jobs:
            pipeline.eval(_ENQUEUE, 4, *keys[:4], job["poi_id"], json.dumps(job, ensure_ascii=False),
                          int(job["scheduled"]), _QUEUE_LIMIT)
        return pipeline.execute().count(-1)


def claim():
    """有任务且搜图未暂停时领取一条，并保留队列记录直到确认，进程中断后可重领。"""
    client, keys = _connection()
    token = uuid4().hex
    value = client.eval(_CLAIM, len(keys), *keys, token, _LEASE_SECONDS)
    return (token, json.loads(value)) if value else None


def finish(token, job, outcome):
    """凭租约确认完成、登记一次重取或释放任务。旧 Worker 无法确认新租约。"""
    client, keys = _connection()
    client.eval(_FINISH, len(keys), *keys, token, job["poi_id"], outcome, json.dumps(job, ensure_ascii=False))


def pause():
    """Cookie 故障时让所有 Worker 暂停一段时间，保留待消费任务。"""
    client, keys = _connection()
    client.set(keys[6], "1", ex=_PAUSE_SECONDS)


def run_search(search):
    """持有全局搜图租约执行一次列表请求，完成后保留 30 秒冷却。"""
    client, keys = _connection()
    token = uuid4().hex
    if not client.eval(_RESERVE_SEARCH, 2, keys[5], keys[6], token, _LEASE_SECONDS):
        raise PhotoSearchBusy("小红书图片搜索正在节流或暂停")
    # 先持有请求中的独占租约，再从请求结束计算冷却，避免并发 Worker 或手动搜图打破间隔。
    try:
        return search()
    finally:
        client.eval(_COOL_DOWN, 1, keys[5], token, COOLDOWN_SECONDS)
