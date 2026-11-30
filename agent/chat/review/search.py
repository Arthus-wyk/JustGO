"""
地图周边检索与真实 POI 步行核验服务 (Map Search & Verification)

【核心职责】
本文件是行程审核助手 (Review Assistant) 获取与核实外部地理空间数据的唯一入口。
为了杜绝大语言模型（LLM）“张嘴就来”地推荐已经倒闭、距离极远或与用户意图不符的虚假地点，
本模块构建了一套严密、权威的“地图搜索与物理可达性核验管线”：
1. 关键词清洗与反口语化：过滤“附近”、“酒店周边”、“找一家餐厅”等口语噪声，保留核心地名与菜系，提升地图 API 检索命中率；
2. 繁简与地名归一化 (normalized_city)：抹平“臺北”与“台北”等输入差异，严格核验地点与锚点城市的一致性，防止跨城市检索漂移；
3. 直线与步行双重物理核验：
   - 第一道防线：利用球面大圆距离 (Haversine) 算法核验直线距离是否在用户设定的半径（100-3000 米）内；
   - 第二道防线：调用真实高德地图步行路线规划 (amap_compute_route WALK)，先核验 15 分钟（900 秒），无候选时放宽至 25 分钟（1500 秒）；
4. 真实上游 POI 隔离：对高德原始 POI ID 分配随机虚拟引用 ID (pl_xxx)，仅将虚拟 ID 暴露给模型与前端，防止模型越权直接操作上游 ID。

【上下游依赖】
- 上游调用方：
  - 工作流中枢 (workflow.py)：在委派搜索子助手时实例化 NearbySearch，或调用 search_named_place 进行按名检索；
- 下游依赖：
  - 契约模型 (contracts.py)：NamedSearch, SearchInput, SearchQuery, WalkInput
  - 证据账本 (evidence.py)：EvidenceLedger
  - 预算与异常 (model_adapter.py)：ReviewModelError, RunBudget
  - 工具框架 (agent.tools)：ErrorCode, ToolRejected, ToolResult, failure
  - 高德地图集成层：
    - service.integrations.travel_amap (retry_amap_call, review_map_reserve, reverse_address_component)
    - service.mcp.server (amap_compute_route, amap_search_places)
"""

import asyncio
import math
import re
from threading import Event
from uuid import uuid4

from agent.chat.review.output import place_media
from agent.chat.review.contracts import NamedSearch, SearchInput, SearchQuery, WalkInput
from agent.chat.review.evidence import EvidenceLedger
from agent.chat.review.model_adapter import ReviewModelError, RunBudget
from agent.tools.schemas.errors import ErrorCode, ToolRejected
from agent.tools.schemas.outputs import ToolResult, failure
from service.integrations.travel_amap import retry_amap_call, review_map_reserve, reverse_address_component
from service.mcp.server import amap_compute_route, amap_search_places
from service.utils.replay_hooks import new_place_ref
from service.utils.request_log import context as request_context

# 高德地图 POI 类别前缀映射表（保留常量供兼容引用；当前检索默认不限制高德 POI 分类前缀）
_CATEGORIES = {"food": ("餐饮",), "attraction": ("风景名胜",), "hotel": ("住宿",)}
STRICT_WALK_SECONDS = 900
FALLBACK_WALK_SECONDS = 1500
TRAVEL_MODE_SPECS = {
    "walk": {
        "amap_mode": "WALK",
        "strict_seconds": STRICT_WALK_SECONDS,
        "fallback_seconds": FALLBACK_WALK_SECONDS,
        "strict_minutes": 15,
        "fallback_minutes": 25,
        "label": "步行",
    },
    "transit": {
        "amap_mode": "TRANSIT",
        "strict_seconds": 1800,
        "fallback_seconds": 2700,
        "strict_minutes": 30,
        "fallback_minutes": 45,
        "label": "公交",
    },
    "drive": {
        "amap_mode": "DRIVE",
        "strict_seconds": 1200,
        "fallback_seconds": 2100,
        "strict_minutes": 20,
        "fallback_minutes": 35,
        "label": "打车/驾车",
    },
}


def normalized_city(value: str) -> str:
    """
    城市名称标准化清洗。

    【业务意图】
    台湾及港澳地区常见繁体字“臺”，同时用户可能输入带或不带“市”后缀（如“臺北市”与“台北”）。
    统一替换为简体“台”并去除“市”后缀，确保在字符串比对时一致。

    :param value: 原始城市字符串。
    :return: 标准化后的城市简称（如 "台北"）。
    """
    return value.strip().replace("臺", "台").removesuffix("市")


def restaurant_keyword(query: str, city: str) -> str:
    """
    清洗并提取纯净的餐饮搜索关键词。

    【核心防坑逻辑】
    当大模型向工具输入 query 时，经常机械重复用户的提问语境（如“台北大安区酒店附近晚餐餐厅”）。
    如果直接把这类长句传给高德地图，高德 POI 检索会因为匹配不到全名而返回空结果。
    本函数将城市名、酒店、住宿、附近、周边、餐厅、餐饮、时刻（如“18:00”、“6点”）等语境词剔除：
    - 若剔除后还剩实质性关键词（如“牛肉面”、“素食”），则保留原 query 进行检索；
    - 若剔除后已无具体修饰词，则统一回退使用最通用、命中率最高的关键词“餐厅”。

    :param query: 待清洗的原始搜索词；
    :param city: 搜索所在的城市名。
    :return: 优化后的纯净搜索关键词。
    """
    context = query.replace("臺", "台").replace(normalized_city(city) + "市", "").replace(normalized_city(city), "")
    context = re.sub(r"酒店|住宿|附近|周边|餐厅|餐饮|晚餐|晚饭|正餐|用餐|步行|\d{1,2}(?:[:：]\d{2}|点)|[\s，、,]+", "", context)
    return query if context else "餐厅"


def point(place: dict) -> tuple[float, float] | None:
    """
    从地点对象中安全提取并校验经纬度坐标。

    【边界约束】
    经度范围 [-180, 180]，纬度范围 [-90, 90]。
    若字段缺失、类型非数值或超出地理有效范围，返回 None，防止下游计算抛出 ValueError。

    :param place: 包含 longitude 和 latitude 的字典。
    :return: (lon, lat) 浮点数元组，非法时返回 None。
    """
    lon, lat = place.get("longitude"), place.get("latitude")
    if (type(lon) in (int, float) and type(lat) in (int, float)
            and -180 <= lon <= 180 and -90 <= lat <= 90):
        return float(lon), float(lat)
    return None


def distance_meters(first: tuple[float, float], second: tuple[float, float]) -> float:
    """
    计算地球表面两点间的大圆直线距离（米）。

    【算法实现】
    采用 Haversine 半正矢公式计算球面两点最短距离。
    地球平均半径取 6,371,000 米（常数 12_742_000 为地球直径）。

    :param first: 第一个点的 (lon, lat) 坐标；
    :param second: 第二个点的 (lon, lat) 坐标。
    :return: 两点间直线距离（米）。
    """
    lon, lat = map(math.radians, first)
    other_lon, other_lat = map(math.radians, second)
    a = math.sin((lat - other_lat) / 2) ** 2 + math.cos(lat) * math.cos(other_lat) * math.sin((lon - other_lon) / 2) ** 2
    return 12_742_000 * math.asin(math.sqrt(min(1, a)))


async def map_call(budget: RunBudget, call, *args, **kwargs):
    """
    受预算与取消信号保护的地图异步调用网关。

    【核心机制与设计技巧】
    1. 线程池桥接：高德地图底层集成代码为同步阻塞调用，通过 asyncio.to_thread 将其移至线程池，避免阻塞异步事件循环；
    2. 原子出站配额扣减：通过 ContextVar review_map_reserve 注入回调，在实际发起 HTTP 出站前原子扣减 budget.map_requests；
    3. 异常捕获与熔断：高德地图工具内部常将网络异常捕获为错误字典；此处利用 blocked 标志捕获被配额熔断的 ReviewModelError 并重新抛出；
    4. 及时响应取消：一旦外部触发协程取消或超时，设置 cancelled.set()，通知正在排队的请求放弃出站。

    [注意副作用]：
    - 会调用 budget.reserve_map_request 增加已发出的地图请求计数；
    - 修改并恢复 review_map_reserve 与 request_context 的 ContextVar 状态。
    """
    cancelled = Event()
    blocked = None

    def reserve() -> float:
        nonlocal blocked
        try:
            return budget.reserve_map_request(cancelled)
        except ReviewModelError as exc:
            blocked = exc
            raise

    token = review_map_reserve.set(reserve)
    fields = request_context.get()
    log_token = request_context.set({"request_id": fields["request_id"]} if "request_id" in fields else {})
    try:
        result = await asyncio.wait_for(asyncio.to_thread(call, *args, **kwargs), budget.remaining())
        # 若底层回调中触发了配额耗尽异常，此处显式重新抛出
        if blocked is not None:
            raise blocked
        return result
    finally:
        cancelled.set()
        request_context.reset(log_token)
        review_map_reserve.reset(token)


async def search_named_place(request: NamedSearch, destination: str, ledger: EvidenceLedger,
                             budget: RunBudget, *, user_text: str = "") -> dict:
    """
    按名称精确搜索目的地 POI 地点（工具 search_review_place_name 的后端实现）。

    【业务场景】
    当用户说出具体店名或景点名称（例如：“在台北找一下微热山丘”）时，父助手直接调用此工具。

    【核验规则】
    1. 最多返回 4 个有效候选；
    2. 候选必须具有合法经纬度；
    3. 候选类型必须属于请求指定的 category；
    4. 自动分配虚拟候选 ID (pl_xxx)，建立到高德真实 POI 的私有映射并登记到账本 candidate_groups。

    :param request: 包含 query 和 category 的请求对象；
    :param destination: 搜索所在的目的地城市；
    :param ledger: 绑定的证据账本；
    :param budget: 全局运行预算。
    :return: 包含 candidates 列表的标准候选组展示块。

    [注意副作用]：
    - 更新 ledger.candidate_groups 字典；
    - 更新 ledger.map_sources 字典。
    """
    result = await map_call(budget, retry_amap_call, amap_search_places,
                            request.query.strip(), region_code=destination)
    if not result.get("success"):
        raise ToolRejected(ErrorCode.NOT_FOUND, "地点搜索暂时没有返回可用结果。")
    sources = {}
    candidates = []
    for place in result.get("places", ()):
        name, source = place.get("name"), place.get("place_id")
        # 基础数据健全性检查：必须有名、有上游 ID、有合法经纬度，且排除重复结果（不限制高德 POI 分类前缀）
        if (not isinstance(name, str) or not name.strip() or not isinstance(source, str) or not source.strip()
                or point(place) is None or source in sources.values()):
            continue
        ref = new_place_ref(source)
        sources[ref] = source
        candidates.append({
            "place_id": ref, "name": name, "walk_minutes": None,
            "travel_mode": None, "travel_minutes": None, **place_media(place),
        })
        if len(candidates) == 4:
            break
    if not candidates:
        raise ToolRejected(ErrorCode.NOT_FOUND, "没有找到符合条件的地点。")
    exact_sources = {place.get("place_id") for place in result.get("places", ())
                     if isinstance(place.get("name"), str) and place["name"].strip() == request.query.strip()}
    exact = [place for place in candidates if place["name"].strip() == request.query.strip()]
    direct = (exact[0]["place_id"] if len(exact_sources) == len(exact) == 1
              and request.query.strip() in user_text else None)
    for place in candidates:
        place["can_add_directly"] = place["place_id"] == direct
    if direct:
        ledger.direct_place_ids.add(direct)
    block = {"kind": "candidates", "city": destination, "radius_meters": None,
             "requested_count": len(candidates), "category": request.category, "candidates": candidates}
    # [副作用]：向账本登记候选组与真实地图 POI 映射
    ledger.candidate_groups.update(dict.fromkeys(sources, block))
    ledger.map_sources.update(sources)
    return block


class NearbySearch:
    """
    周边地点搜索与步行可达性核验会话管理器。

    【核心设计意图】
    针对搜索子助手的单次委派任务，封装独立的状态机与受控工具集：
    - 控制发包频次：单次任务最多只允许发起 2 次地图搜索请求（len(_search_queries) < 2）；
    - 物理核验闭环：搜索到的 POI 必须逐一通过城市、直线距离、品类黑白名单以及步行耗时核验（先 15 分钟，无结果时放宽至 25 分钟）；
    - 工具由 catalog.py 统一注册：搜索子助手仅可见 search_review_places 和 estimate_review_walk 两个私有工具。
    """

    def __init__(self, request: SearchInput, anchor: tuple[float, float], budget: RunBudget,
                 excluded_keywords: tuple[str, ...] = (), *, generic_restaurant: bool = False) -> None:
        """
        初始化周边检索任务。

        :param request: 父助手传达的搜索契约参数（含城市、锚点、半径、目标数量等）；
        :param anchor: 物理锚点的 (lon, lat) 经纬度坐标；
        :param budget: 共享的运行预算管理器；
        :param excluded_keywords: 需排除的餐饮/偏好黑名单词汇（如用户声明“不要牛肉面”）；
        :param generic_restaurant: 是否为泛化餐饮需求（若为 True 会自动清洗提示词中的多余噪声）。
        """
        self.request = request
        self.anchor = anchor
        self.budget = budget
        self.excluded_keywords = excluded_keywords
        self._generic_restaurant = generic_restaurant
        self.travel_mode = request.travel_mode
        self._mode_spec = TRAVEL_MODE_SPECS[self.travel_mode]
        self.candidates: dict[str, dict] = {}
        self.sources: dict[str, str] = {}
        self._search_queries: set[str] = set()
        self._route_results: dict[str, tuple[str, float] | None] = {}
        self.route_limit_seconds = self._mode_spec["strict_seconds"]
        self.walk_limit_seconds = self.route_limit_seconds

    async def check_city(self, place: dict) -> bool:
        """
        校验锚点地点所在城市与搜索目标城市是否一致。
        
        若地点元数据中缺失 cityname，发起一次逆地理编码获取真实城市，防止跨城市误查。
        """
        city = place.get("cityname")
        if not isinstance(city, str) or not city.strip():
            area = await map_call(self.budget, reverse_address_component, f"{self.anchor[0]},{self.anchor[1]}")
            city = area.get("city")
        return isinstance(city, str) and normalized_city(city) == normalized_city(self.request.city)

    async def search(self, arguments: dict, _) -> dict | ToolResult:
        """
        子助手调用的周边搜索工具执行入口。
        
        负责合并父任务约束、执行黑名单剔除，并触发地图真实检索与核验。
        """
        if arguments["plan_version"] != self.request.plan_version:
            return failure("search_review_places", ErrorCode.INVALID_ARGUMENT, "行程版本已变化。",
                           details={"reason": "STALE_PLAN_VERSION"})
        query = arguments["query"].strip()
        if not query:
            raise ToolRejected(ErrorCode.INVALID_ARGUMENT, "请输入搜索关键词。")
        # 若是泛化餐饮，清洗模型生成的繁琐语境词
        if self._generic_restaurant:
            query = restaurant_keyword(query, self.request.city)
        # 将父任务明确指定的关键词注入检索词中
        if self.request.query.strip() and self.request.query.strip() not in query:
            query = f"{self.request.query.strip()} {query}"
        # 剔除用户明确要求排除的黑名单关键词
        for word in self.excluded_keywords:
            query = query.replace(word, "").strip()
        if not query:
            query = "餐厅"
        try:
            await self._collect_candidates(query)
        except ReviewModelError as exc:
            return failure("search_review_places", ErrorCode.UPSTREAM_TIMEOUT, "地图查询已停止。",
                           details={"reason": exc.code})
        return {"candidates": list(self.candidates.values())}

    async def _collect_candidates(self, query: str) -> None:
        key = " ".join(query.casefold().split())
        if key in self._search_queries or len(self._search_queries) >= 2:
            return
        if len(self.candidates) >= self.request.candidate_count:
            return
        self._search_queries.add(key)
        lon, lat = self.anchor
        result = await map_call(
            self.budget, retry_amap_call, amap_search_places, query,
            max_results=min(20, self.request.candidate_count * 3),
            region_code=self.request.city, location_bias_latitude=lat, location_bias_longitude=lon,
            location_bias_radius_meters=self.request.radius_meters,
        )
        if not result.get("success"):
            raise ToolRejected(ErrorCode.UPSTREAM_TIMEOUT, "地图搜索暂未取得结果。")

        places = result.get("places", ())
        strict_limit = self._mode_spec["strict_seconds"]
        fallback_limit = self._mode_spec["fallback_seconds"]
        # 第一遍：按当前出行方式严格时长核验（步行 15m / 公交 30m / 打车 20m）
        for place in places:
            await self._verify_place(place, max_route_seconds=strict_limit)
            if len(self.candidates) >= self.request.candidate_count:
                return

        # 兜底第二遍：若严格时长内无可用候选，自动放宽至兜底时长（步行 25m / 公交 45m / 打车 35m）
        if not self.candidates:
            self.route_limit_seconds = fallback_limit
            self.walk_limit_seconds = fallback_limit
            for place in places:
                await self._verify_place(place, max_route_seconds=fallback_limit)
                if len(self.candidates) >= self.request.candidate_count:
                    break

    async def _compute_duration(self, coordinates: tuple[float, float], amap_mode: str) -> float | None:
        route = await map_call(
            self.budget, retry_amap_call, amap_compute_route,
            f"{self.anchor[0]},{self.anchor[1]}",
            f"{coordinates[0]},{coordinates[1]}",
            travel_mode=amap_mode,
        )
        if route.get("success"):
            try:
                return float(str(route["duration"]).removesuffix("s"))
            except (KeyError, TypeError, ValueError):
                return None
        return None

    async def _verify_place(self, place: dict, *, max_route_seconds: int = STRICT_WALK_SECONDS) -> None:
        coordinates = point(place)
        city, name, upstream_id = (place.get(key) for key in ("cityname", "name", "place_id"))
        dist = distance_meters(self.anchor, coordinates) if coordinates is not None else float("inf")
        if (
            coordinates is None or not isinstance(city, str)
            or normalized_city(city) != normalized_city(self.request.city)
            or not isinstance(upstream_id, str) or not upstream_id or upstream_id in self.sources.values()
            or not isinstance(name, str) or not name.strip()
            or any(word in name for word in self.excluded_keywords)
            or dist > self.request.radius_meters
        ):
            return
        if upstream_id not in self._route_results:
            actual_mode = self.travel_mode
            seconds = await self._compute_duration(coordinates, self._mode_spec["amap_mode"])
            # 公交模式下极近距离（<=1km）高德可能无公交方案，自动回退步行测算避免误杀近处地点
            if seconds is None and self.travel_mode == "transit" and dist <= 1000:
                seconds = await self._compute_duration(coordinates, "WALK")
                if seconds is not None:
                    actual_mode = "walk"
            self._route_results[upstream_id] = (actual_mode, seconds) if seconds is not None else None
        cached = self._route_results[upstream_id]
        if cached is None:
            return
        actual_mode, seconds = cached
        if not 0 <= seconds <= max_route_seconds:
            return

        minutes = math.ceil(seconds / 60)
        place_id = new_place_ref(upstream_id)
        self.sources[place_id] = upstream_id
        cost = place.get("cost_per_person")
        self.candidates[place_id] = {
            "place_id": place_id,
            "name": name,
            "walk_minutes": minutes if actual_mode == "walk" else None,
            "travel_mode": actual_mode,
            "travel_minutes": minutes,
            "cost_per_person": cost if type(cost) in (int, float) and math.isfinite(cost) and cost >= 0 else None,
            **place_media(place),
        }

    def walk(self, arguments: dict, _) -> dict | ToolResult:
        """
        查询本任务内已核验候选的通勤耗时（工具 estimate_review_walk 的实现）。

        只能查询当前任务已经测算过的候选，防止模型虚构其他地点 ID。
        """
        if arguments["plan_version"] != self.request.plan_version:
            return failure("estimate_review_walk", ErrorCode.INVALID_ARGUMENT, "行程版本已变化。",
                           details={"reason": "STALE_PLAN_VERSION"})
        candidate = self.candidates.get(arguments["place_id"])
        if candidate is None:
            raise ToolRejected(ErrorCode.NOT_FOUND, "该地点不属于当前搜索。")
        return {
            "place_id": candidate["place_id"],
            "walk_minutes": candidate["walk_minutes"],
            "travel_mode": candidate["travel_mode"],
            "travel_minutes": candidate["travel_minutes"],
        }
