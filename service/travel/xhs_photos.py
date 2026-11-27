"""生成后补图的业务编排，独立搜图接口共享同一下载与节流。"""

import logging
import re

from pymysql import MySQLError
from redis import RedisError

from service.config import get_env_or_dotenv, get_xhs_cookie
from service.integrations.xiaohongshu import XHSCookieExpiredError, XHSFetchError, search_xhs_attractions_images
from service.integrations.xhs_images import ImageDownloadError, TTL_SECONDS, cache_token, fetch_cover, read_cached_image, store_image
from service.storage import poi_cache, xhs_candidates, xhs_photo_queue
from service.utils.replay_hooks import xhs_interceptor


logger = logging.getLogger(__name__)


def _spot_token(poi_id):
    """同一高德景点跨城市别名、旅行天数及任务复用一份图片。"""
    return cache_token(f"spot:{poi_id}")


def read_spot_image(poi_id):
    """只读景点现有字节缓存，请求图片时无需触发小红书搜索。"""
    return read_cached_image(_spot_token(poi_id))


def enqueue_plan_photos(plan):
    """为已提交的计划筛出未补图的景点，按日程、备选池顺序登记 Redis。"""
    city = xhs_candidates._normalize_city(plan["destination"])
    jobs = []
    seen = set()
    for scheduled, items in ((True, plan.get("itinerary", [])),
                             (False, plan["planning"].get("unscheduled_items", []))):
        for item in items:
            place = item.get("place") or {}
            poi_id, name = place.get("place_id"), place.get("name")
            if (item.get("category") != "attraction" or not isinstance(poi_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", poi_id)
                    or not isinstance(name, str) or not name.strip() or poi_id in seen):
                continue
            seen.add(poi_id)
            if read_spot_image(poi_id) is None:
                jobs.append({"poi_id": poi_id, "city": city, "name": name[:200], "scheduled": scheduled,
                             "attempt": 0})
    if jobs and xhs_photo_queue.enqueue(jobs):
        logger.warning("小红书补图队列已满，部分景点继续使用高德图片")


def _search_and_download(keyword):
    """先串行取得一张封面，再立即下载。遇到 Cookie 风控时暂停公共搜图队列。"""
    hook = xhs_interceptor.get()
    replaying = hook is not None and getattr(hook, "is_replay", False)
    try:
        # 离线磁带已经记录调用顺序，回放不接触正在控频的实时 Redis 队列。
        cover = (search_xhs_attractions_images(keyword) if replaying else
                 xhs_photo_queue.run_search(lambda: search_xhs_attractions_images(keyword)))
    except XHSCookieExpiredError:
        if not replaying:
            xhs_photo_queue.pause()
        raise
    return fetch_cover(keyword, cover) if cover else None


def keyword_image(keyword):
    """读取或即时生成独立搜图接口使用的唯一图片，返回缓存令牌和公开来源。"""
    keyword = keyword.strip()
    token = cache_token(f"search:{keyword}")
    image = read_cached_image(token)
    if image is None:
        image = _search_and_download(keyword)
        if image:
            store_image(token, image)
    return token, image


def _process_job(job):
    """有持久图则修复映射，否则搜图并落盘。仅在字节持久化后发布 MySQL 和 Redis 状态。"""
    poi_id = job["poi_id"]
    token = _spot_token(poi_id)
    image = read_cached_image(token)
    if image is None:
        image = _search_and_download(f"{job['city']} {job['name']}")
        if image is None:
            return
        store_image(token, image)
    # 映射写入失败会重领同一任务，但已有磁盘字节可复用，不再请求图源。
    xhs_candidates.record_spot_photo(job["city"], poi_id, token)
    poi_cache.write_poi_cache("xhs-photo", poi_id, token, ttl_seconds=TTL_SECONDS)


def consume_one():
    """消费至多一个任务，处理一次 CDN 直链重取、渠道暂停及可恢复的存储错误。"""
    claimed = xhs_photo_queue.claim()
    if not claimed:
        return False
    token, job = claimed
    outcome = "release"
    try:
        _process_job(job)
        outcome = "done"
    except (XHSCookieExpiredError, xhs_photo_queue.PhotoSearchBusy):
        # 队列仍持有该景点，更新 Cookie 并度过冷却后可继续处理。
        pass
    except (ImageDownloadError, XHSFetchError):
        if job["attempt"] == 0:
            job["attempt"] = 1
            outcome = "retry"
        else:
            outcome = "done"
            logger.info("景点补图两次失败，保留高德图片 poi_id=%s", job["poi_id"])
    finally:
        # 重试也经过下一次全局搜图租约，403 后不会立即发第二个搜索请求。
        xhs_photo_queue.finish(token, job, outcome)
    return True


def run_photo_consumer(stop):
    """在 Worker 生命周期内轮询队列，Cookie 缺失、紧急熔断或基础设施暂时不可用时等待。"""
    while not stop.is_set():
        try:
            configured = get_xhs_cookie().strip() and get_env_or_dotenv("TRAVEL_XHS_GENERATION", "off") != "abort"
            if configured and consume_one():
                continue
        except (RedisError, MySQLError, OSError, ValueError, RuntimeError):
            logger.warning("景点补图暂未完成，已保留队列记录")
        stop.wait(3)
