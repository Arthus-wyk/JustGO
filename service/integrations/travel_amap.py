"""Amap Web Service adapter; coordinates use GCJ-02, longitude first."""
from __future__ import annotations

import base64
import json
import logging
import math
import urllib.error
import urllib.parse
import urllib.request
from contextvars import ContextVar
from email.utils import parsedate_to_datetime
from hashlib import sha256
from typing import Any, Callable
from datetime import datetime, timedelta, timezone
from random import uniform
from threading import Lock
from time import monotonic, perf_counter, sleep
from uuid import uuid4
from service.utils.replay_hooks import amap_interceptor, fast_retry_sleep
from service.utils.request_log import write_event, log_error, body_value

from service import config
from service.config import AMAP_API_KEY, AMAP_TIMEOUT_SECONDS
from service.storage.travel_db import read_map_cache, read_map_cache_with_lifetime, write_map_cache
from service.storage import poi_cache

logger = logging.getLogger(__name__)
review_map_reserve: ContextVar[Callable[[], float] | None] = ContextVar("review_map_reserve", default=None)


def amap_available() -> bool:
    """Return True when a live AMap key is configured or an offline replay stub is active."""
    return bool(config.AMAP_API_KEY) or amap_interceptor.get() is not None


class _NoMapRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def cache_key(path: str, params: dict) -> str:
    return sha256(json.dumps([path, params], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


QPS_CODES = {"10014", "10015", "10019", "10020", "10021"}
DAILY_CODES = {"10003", "10044", "10045"}
# shortcut: cooldown is process-local, share state if multiple workers use the account.
_cooldowns = {}
_cooldown_lock = Lock()


class AmapRequestError(RuntimeError):
    def __init__(self, code, info):
        self.code = str(code)
        self.info = str(info)
        reason = "接口请求过于频繁，请稍后重试" if self.code in QPS_CODES | {"10004"} else (
            "日调用额度已用尽" if self.code in DAILY_CODES else "请求失败")
        super().__init__(f"高德{reason}（{self.code} {self.info}）")


class AmapHttpError(RuntimeError):
    def __init__(self, status, retry_after):
        self.status = status
        self.retry_after = None
        if status == 429 and retry_after:
            try:
                self.retry_after = max(0, int(retry_after))
            except ValueError:
                try:
                    self.retry_after = max(0, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    pass
        super().__init__(f"高德请求失败（HTTP {status}）")


def amap_error(exc: Exception) -> dict[str, Any]:
    message = str(exc).replace(AMAP_API_KEY, "[redacted]") if AMAP_API_KEY else str(exc)
    if isinstance(exc, AmapHttpError):
        return {"success": False, "message": message, "http_status": exc.status, "retry_after": exc.retry_after}
    if isinstance(exc, AmapRequestError):
        return {"success": False, "message": message, "infocode": exc.code}
    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(cause, TimeoutError):
        return {"success": False, "message": "Amap request timed out.", "error_type": "upstream_timeout"}
    if isinstance(exc, (ConnectionError, urllib.error.URLError)):
        return {"success": False, "message": "Amap network request failed.", "error_type": "upstream_unavailable"}
    return {"success": False, "message": f"Amap API error: {type(exc).__name__}: {message}"}


def retry_amap_call(call, *args, **kwargs):
    for attempt in range(3):
        retry_after = None
        try:
            result = call(*args, **kwargs)
        except (TimeoutError, ConnectionError):
            if attempt == 1:
                raise
        else:
            code = result.get("infocode")
            message = str(result.get("message", "")).lower()
            status = result.get("http_status")
            retry_after = result.get("retry_after")
            transient = status in {429, 500, 502, 503, 504} or code in QPS_CODES | {"10016"} or (not code and any(marker in message for marker in (
                "timeout", "timed out", "network request failed", "http 429",
                "http 500", "http 502", "http 503", "http 504",
            )))
            last_attempt = 2 if code in QPS_CODES | {"10016"} or status == 429 else 1
            if result.get("success") or not transient or attempt >= last_attempt or (retry_after or 0) > 2:
                return result
        if not fast_retry_sleep.get():
            sleep(max(retry_after or 0, (0.5, 1.5)[attempt] + uniform(0, 0.2)))


def _wait_for_amap(path):
    deadline = monotonic() + 2
    while True:
        with _cooldown_lock:
            cooldown = _cooldowns.get(path)
            if cooldown is None:
                return
            until, pace_until, error = cooldown
            now = monotonic()
            if now >= pace_until:
                _cooldowns.pop(path)
                return
            if until <= now:
                _cooldowns[path] = (now + 0.2, pace_until, error)
                return
            if until > deadline:
                raise AmapRequestError(error.code, error.info)
        sleep(max(0, until - now))


def _record_amap_limit(path, error):
    if error.code in QPS_CODES:
        delay, pacing = 0.5, 5
    elif error.code in DAILY_CODES | {"10004"}:
        now = datetime.now(timezone(timedelta(hours=8)))
        reset = (now.replace(second=0, microsecond=0) + timedelta(minutes=1)
                 if error.code == "10004" else
                 now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
        delay, pacing = (reset - now).total_seconds(), 0
    else:
        return
    with _cooldown_lock:
        now = monotonic()
        if now + delay >= _cooldowns.get(path, (0,))[0]:
            _cooldowns[path] = (now + delay, now + delay + pacing, error)


def request_amap(path: str, params: dict, image: bool = False, *, keep_cached: bool = False, refresh: bool = False, on_cache_lifetime=None):
    key = cache_key(path, params)
    interceptor = amap_interceptor.get()
    if interceptor is not None and getattr(interceptor, "is_replay", False):
        reserve = review_map_reserve.get()
        if reserve is not None:
            reserve()
        return interceptor.replay_amap(
            path, params, image=image, cache_key=key, keep_cached=keep_cached, refresh=refresh,
        )
    if interceptor is not None and getattr(interceptor, "is_record", False):
        return interceptor.record_amap(
            lambda: _request_amap_live(path, params, key, image=image, keep_cached=keep_cached, refresh=refresh),
            path=path,
            params=params,
            image=image,
            cache_key=key,
        )
    return _request_amap_live(path, params, key, image=image, keep_cached=keep_cached, refresh=refresh, on_cache_lifetime=on_cache_lifetime)


def _request_amap_live(
    path: str,
    params: dict,
    key: str,
    *,
    image: bool = False,
    keep_cached: bool = False,
    refresh: bool = False,
    on_cache_lifetime=None,
):
    if on_cache_lifetime is not None and not refresh and not keep_cached:
        started = monotonic()
        cached, remaining = read_map_cache_with_lifetime(key)
        if cached is not None:
            on_cache_lifetime(started + remaining)
    else:
        cached = None if refresh else read_map_cache(key, allow_expired=True) if keep_cached else read_map_cache(key)
    if cached is not None:
        return cached
    if not AMAP_API_KEY:
        raise RuntimeError("Set AMAP_API_KEY in .env before using Amap tools.")
    _wait_for_amap(path)
    url = "https://restapi.amap.com" + path + "?" + urllib.parse.urlencode({**params, "key": AMAP_API_KEY})
    reserve = review_map_reserve.get()
    details = {"call_id": uuid4().hex, "method": "GET", "url": "https://restapi.amap.com" + path,
               "direction": "outbound"}
    if reserve is None:
        details["params"] = params

    def report_error(exc, **fields):
        if reserve is None:
            log_error(exc, **details, **fields)
        else:
            write_event("errors", {**details, "error_type": type(exc).__name__})

    opener = urllib.request.build_opener(_NoMapRedirect()).open if reserve is not None else urllib.request.urlopen
    started = perf_counter()
    write_event("api.requests", details)
    timeout = min(AMAP_TIMEOUT_SECONDS, reserve()) if reserve is not None else AMAP_TIMEOUT_SECONDS
    try:
        with opener(url, timeout=timeout) as response:
            body = response.read()
            mime = response.headers.get_content_type()
            payload_log = {} if reserve is not None else {"headers": dict(response.headers), "body": body_value(body)}
            write_event("api.responses", {**details, **payload_log, "status": getattr(response, "status", 200),
                        "duration_ms": round((perf_counter() - started) * 1000, 2)})
    except urllib.error.HTTPError as exc:
        payload_log = {} if reserve is not None else {"body": body_value(exc.read())}
        result = {**details, **payload_log, "status": exc.code,
                  "duration_ms": round((perf_counter() - started) * 1000, 2)}
        write_event("api.responses", result)
        report_error(exc, **payload_log, status=exc.code, duration_ms=result["duration_ms"])
        if reserve is not None:
            exc.close()
        raise AmapHttpError(exc.code, exc.headers.get("Retry-After") if exc.headers else None) from None
    except Exception as exc:
        report_error(exc)
        if isinstance(exc, urllib.error.URLError):
            raise RuntimeError("Amap network request failed") from None
        raise
    if image and mime in {"image/png", "image/jpeg", "image/gif"}:
        data = f"data:{mime};base64," + base64.b64encode(body).decode("ascii")
        write_map_cache(key, data, 30 * 86400)
        return data
    try:
        data = json.loads(body)
    except ValueError as exc:
        report_error(exc)
        raise
    if str(data.get("status")) != "1":
        if path == "/v3/staticmap" and reserve is None:
            logger.error("Amap static map failed: infocode=%s info=%s params=%s url_length=%d",
                         data.get("infocode"), data.get("info"), params, len(url))
        error = AmapRequestError(data.get("infocode"), data.get("info", "Request failed"))
        _record_amap_limit(path, error)
        report_error(error, body=data)
        raise error
    if image:
        raise RuntimeError("Amap did not return a map image")
    # Empty results may be transient; never persist failures or empty searches.
    route = data.get("route")
    nonempty = route.get("paths", route.get("transits")) if isinstance(route, dict) else data.get("pois", data.get("geocodes", [True]))
    if nonempty or keep_cached:
        ttl = 86400 if "/direction/" in path else 30 * 86400
        started = monotonic()
        write_map_cache(key, data, ttl)
        if on_cache_lifetime is not None:
            on_cache_lifetime(started + ttl)
    return data


_photo_locks = tuple(Lock() for _ in range(32))


def cached_place_photo_url(poi_id: str) -> str | None:
    """从已有的 Redis 或高德详情缓存读取照片，不进行高德网络回源。"""
    status, saved = poi_cache.read_poi_cache("photo", poi_id)
    if status == "hit" and (url := poi_photo_url([{"url": saved}])):
        return url
    # 兼容以前已写入地图缓存的详情图。补图读取接口只消耗本地数据。
    key = cache_key("/v5/place/detail", {"id": poi_id, "show_fields": "photos"})
    data = read_map_cache(key, allow_expired=True)
    if isinstance(data, dict):
        for poi in data.get("pois") or []:
            if isinstance(poi, dict) and poi.get("id") == poi_id:
                return poi_photo_url(poi.get("photos"))
    return None


def place_photo_url(poi_id: str) -> str | None:
    status, cached = poi_cache.read_poi_cache("photo", poi_id)
    if status == "hit" and isinstance(cached, str) and cached.startswith("https://"):
        return cached
    with _photo_locks[hash(poi_id) % len(_photo_locks)]:
        data = request_amap("/v5/place/detail", {"id": poi_id, "show_fields": "photos"}, keep_cached=True)
    for poi in data.get("pois") or []:
        if poi.get("id") != poi_id:
            continue
        for photo in poi.get("photos") or []:
            url = photo.get("url")
            if isinstance(url, str) and url.startswith("https://"):
                if status not in {"error", "bypass"}:
                    poi_cache.write_poi_cache("photo", poi_id, url, ttl_seconds=poi_cache.cache_ttl("TRAVEL_POI_PHOTO_TTL_SECONDS", 3600))
                return url
    return None


def coordinates(value: str) -> str:
    lon, lat = (float(part) for part in value.split(","))
    if not (math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90):
        raise ValueError("Invalid longitude/latitude")
    return f"{lon:.6f},{lat:.6f}"


def geocode(address: str, city: str = "") -> list[dict]:
    if not address or not address.strip():
        raise ValueError("address must not be empty")
    params = {"address": address.strip()}
    if city:
        params["city"] = city
    return request_amap("/v3/geocode/geo", params).get("geocodes", [])


def reverse_address_component(location: str) -> dict:
    """Read the administrative area for a verified GCJ-02 coordinate."""
    return request_amap("/v3/geocode/regeo", {"location": location}).get("regeocode", {}).get("addressComponent", {})


def resolve_location(value: str) -> dict:
    if not value or not value.strip():
        raise ValueError("Location must not be empty")
    try:
        return {"location": coordinates(value)}
    except ValueError:
        if "," in value and all(part.strip().replace(".", "").replace("-", "").isdigit() for part in value.split(",")):
            raise ValueError("Invalid longitude/latitude")
    matches = geocode(value)
    if not matches:
        matches = search_places({"keywords": value, "offset": 1, "extensions": "all"})
    if not matches:
        raise ValueError(f"No location found for {value}")
    match = matches[0]
    return {**match, "location": coordinates(match["location"])}


def build_places_payload(query, max_results, language_code, region_code,
                         location_bias_latitude, location_bias_longitude, location_bias_radius_meters):
    try:
        if not query or not query.strip():
            raise ValueError("query must not be empty")
        if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results < 1:
            raise ValueError("max_results must be a positive integer")
        payload = {"keywords": query.strip(), "offset": min(max_results, 20), "extensions": "all"}
        if region_code:
            payload["city"] = region_code
            city = str(region_code).strip()
            city_name = city.removesuffix("市") or city
            if city_name and not city.isdecimal() and not payload["keywords"].startswith(city_name):
                payload["keywords"] = f"{city} {payload['keywords']}"
        if location_bias_latitude is not None or location_bias_longitude is not None:
            if location_bias_latitude is None or location_bias_longitude is None:
                raise ValueError("latitude and longitude must be provided together")
            payload["location"] = coordinates(f"{location_bias_longitude},{location_bias_latitude}")
            if isinstance(location_bias_radius_meters, bool) or not isinstance(location_bias_radius_meters, (int, float)) or not 1 <= location_bias_radius_meters <= 50000:
                raise ValueError("radius must be between 1 and 50000 meters")
            payload["radius"] = int(location_bias_radius_meters)
        return payload, None
    except (ValueError, TypeError) as exc:
        return None, {"success": False, "message": str(exc)}


def search_places(payload: dict) -> list[dict]:
    endpoint = "around" if "location" in payload else "text"
    # 调用方仍可传旧参数，转换只发生在高德适配层。
    aliases = {"city": "region", "citylimit": "city_limit", "offset": "page_size", "page": "page_num"}
    params = {aliases.get(key, key): value for key, value in payload.items() if key != "extensions"}
    params["show_fields"] = "business,photos"
    return request_amap(f"/v5/place/{endpoint}", params).get("pois") or []


def poi_photo_url(photos) -> str | None:
    for photo in photos if isinstance(photos, list) else []:
        url = photo.get("url") if isinstance(photo, dict) else None
        if isinstance(url, str):
            try:
                parsed = urllib.parse.urlsplit(url)
                if parsed.scheme == "https" and parsed.hostname and not parsed.username:
                    return url
            except ValueError:
                continue
    return None


def _poi_number(value, maximum):
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if not isinstance(value, bool) and 0 <= number <= maximum else None


def place_summary(place: dict) -> dict:
    lon, lat = coordinates(place["location"]).split(",")
    # 旧版详情响应仍可能带 biz_ext；v5 响应一律以 business 为准。
    business = place.get("business", place.get("biz_ext"))
    business = business if isinstance(business, dict) else {}
    per_person = _poi_number(business.get("cost"), 9999999999.99)
    def raw_text(value):
        return value.strip() or None if isinstance(value, str) else None
    return {"place_id": place.get("id"), "name": place.get("name"),
            "address": "".join(raw_text(place.get(key)) or "" for key in ("pname", "cityname", "adname", "address")) or place.get("name"),
            "latitude": float(lat), "longitude": float(lon), "coordinate_system": "GCJ-02",
            "cityname": raw_text(place.get("cityname")), "province": raw_text(place.get("pname")),
            "citycode": raw_text(place.get("citycode")), "adcode": raw_text(place.get("adcode")),
            "rating": _poi_number(business.get("rating"), 5),
            "cost_per_person": per_person,
            "opentime_today": raw_text(business.get("opentime_today")),
            "opentime_week": raw_text(business.get("opentime_week")),
            "amap_photo_url": poi_photo_url(place.get("photos")),
            "user_rating_count": None, "price_level": None, "business_status": None,
            "types": (raw_text(place.get("type")) or "").split(";"),
            "amap_uri": "https://uri.amap.com/marker?" + urllib.parse.urlencode({"position": f"{lon},{lat}", "name": place.get("name", "")})}


def build_route_payload(origin, destination, travel_mode, language_code, units,
                        avoid_tolls, avoid_highways, avoid_ferries):
    mode, units = travel_mode.upper(), units.upper()
    try:
        if mode not in {"DRIVE", "WALK", "BICYCLE", "TWO_WHEELER", "TRANSIT"}:
            raise ValueError("Unsupported travel_mode")
        if units not in {"METRIC", "IMPERIAL"}:
            raise ValueError("units must be METRIC or IMPERIAL")
        if not origin or not origin.strip() or not destination or not destination.strip():
            raise ValueError("Route waypoint addresses must not be empty")
        if avoid_ferries:
            raise ValueError("Amap does not support avoid_ferries in this adapter")
        if mode != "DRIVE" and (avoid_tolls or avoid_highways):
            raise ValueError("Road avoidance options require DRIVE")
        return {"origin": origin.strip(), "destination": destination.strip(), "travel_mode": mode,
                "strategy": 43 if avoid_tolls and avoid_highways else 41 if avoid_tolls else 40 if avoid_highways else 32}, None, mode, units
    except ValueError as exc:
        return None, {"success": False, "message": str(exc)}, mode, units


def compute_route(payload: dict) -> list[dict]:
    origin, destination = resolve_location(payload["origin"]), resolve_location(payload["destination"])
    mode = payload["travel_mode"]
    endpoint = {"DRIVE": "driving", "WALK": "walking", "BICYCLE": "bicycling",
                "TWO_WHEELER": "electrobike", "TRANSIT": "transit/integrated"}[mode]
    params = {"origin": origin["location"], "destination": destination["location"], "show_fields": "cost,polyline"}
    if mode == "DRIVE":
        params["strategy"] = payload["strategy"]
    if mode == "TRANSIT":
        for point, city_key in ((origin, "city1"), (destination, "city2")):
            if not point.get("citycode"):
                component = reverse_address_component(point["location"])
                point["citycode"] = component.get("citycode")
            if not point.get("citycode"):
                raise ValueError("Could not determine citycode for transit route")
            params[city_key] = point["citycode"]
    refresh = {"refresh": True} if payload.get("refresh") else {}
    data = request_amap("/v5/direction/" + endpoint, params, **refresh).get("route") or {}
    paths = data.get("transits" if mode == "TRANSIT" else "paths") or []
    result = []
    for path in paths:
        duration = (path.get("cost") or {}).get("duration", path.get("duration"))
        if duration in (None, "", []):
            raise ValueError("Amap route is missing duration")
        fare = (path.get("cost") or {}).get("transit_fee") if mode == "TRANSIT" else data.get("taxi_cost") if mode == "DRIVE" else None
        if fare in (None, "", []):
            fare = (path.get("cost") or {}).get("taxi_fee") if mode == "DRIVE" else None
        if fare in (None, "", []) and mode == "TRANSIT":
            segment_fares = [(segment.get("cost") or {}).get("transit_fee") for segment in path.get("segments", [])]
            if segment_fares and all(value not in (None, "", []) for value in segment_fares):
                try:
                    fare = sum(float(value) for value in segment_fares)
                except (TypeError, ValueError):
                    fare = None
        try:
            fare = float(fare)
            if not math.isfinite(fare) or fare < 0:
                fare = None
        except (TypeError, ValueError):
            fare = None
        result.append({"distanceMeters": int(float(path["distance"])),
                       "duration": f"{int(float(duration))}s", "legs": path.get("segments", path.get("steps", [])),
                       "source": "高德地图", "amap_route": path,
                       "fare": fare})
    return result


def static_map(center: str, zoom: int = 13, width: int = 600, height: int = 400,
               markers: list[str] | None = None, paths: list[str] | None = None) -> dict:
    for name, value, maximum in (("zoom", zoom, 17), ("width", width, 1024), ("height", height, 1024)):
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
            raise ValueError(f"{name} must be an integer from 1 to {maximum}")
    if markers is not None and (not isinstance(markers, list) or len(markers) > 10):
        raise ValueError("markers must be a list of at most 10 locations")
    location = resolve_location(center)["location"]
    params = {"location": location, "zoom": zoom, "size": f"{width}*{height}"}
    if markers:
        params["markers"] = "|".join(f"mid,0xFF0000,{index}:" + resolve_location(item)["location"] for index, item in enumerate(markers, 1))
    if paths:
        if len(paths) > 4:
            raise ValueError("At most four map paths are supported")
        params["paths"] = "|".join("5,0x4F46E5,1,,0:" + ";".join(coordinates(p) for p in path.split(";")) for path in paths)
    return {"success": True, "center": location, "coordinate_system": "GCJ-02",
            "image_data_url": request_amap("/v3/staticmap", params, image=True),
            "image_cache_key": cache_key("/v3/staticmap", params)}
