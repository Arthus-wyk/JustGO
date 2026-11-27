"""POI 缓存和任务唤醒共用的 Redis 连接配置及启动检查。"""

from functools import lru_cache
from urllib.parse import urlsplit

from redis import Redis, RedisError
from redis.backoff import NoBackoff
from redis.retry import Retry

from service.config import get_env_or_dotenv


@lru_cache(maxsize=1)
def _redis_url() -> str:
    # 升级时沿用旧地址配置。两处旧地址不一致时显式要求选定共用实例，
    # 避免 POI 缓存和 Worker 唤醒在迁移后悄悄连到不同实例。
    url = get_env_or_dotenv("TRAVEL_REDIS_URL").strip()
    if not url:
        legacy_urls = {
            get_env_or_dotenv(name).strip()
            for name in ("TRAVEL_GENERATION_QUEUE_REDIS_URL", "TRAVEL_POI_REDIS_URL")
        } - {""}
        if len(legacy_urls) > 1:
            raise ValueError("旧 Redis 地址不一致，请设置统一的 TRAVEL_REDIS_URL。")
        url = next(iter(legacy_urls), "redis://127.0.0.1:6379/0")
    parsed = urlsplit(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname or parsed.query:
        raise ValueError("TRAVEL_REDIS_URL 必须使用 redis:// 或 rediss://，且不能包含查询参数。")
    return url


def redis_prefix(legacy_setting: str) -> str:
    """优先使用统一命名空间，升级时允许继续读取已有 Redis 键。"""
    prefix = get_env_or_dotenv("TRAVEL_REDIS_PREFIX").strip()
    return prefix or get_env_or_dotenv(legacy_setting).strip() or "travel-planner"


def connect_redis(*, timeout: float, connect_timeout: float) -> Redis:
    """按调用场景设定读取超时，避免短缓存请求和阻塞唤醒互相牵制。"""
    return Redis.from_url(
        _redis_url(), socket_timeout=timeout, socket_connect_timeout=connect_timeout,
        max_connections=32, retry=Retry(NoBackoff(), 0),
    )


def check_redis_on_startup() -> None:
    """在开放 API 或领取任务前执行 PING，错误消息只给出配置名。"""
    try:
        with connect_redis(timeout=2, connect_timeout=2) as client:
            if not client.ping():
                raise RedisError("PING failed")
    except (RedisError, OSError, ValueError):
        # Redis 异常可能携带地址等连接信息，启动日志只显示排查步骤。
        raise RuntimeError(
            "必需的 Redis 未就绪。请启动 Redis 并检查 TRAVEL_REDIS_URL、认证及网络连接。"
        ) from None
