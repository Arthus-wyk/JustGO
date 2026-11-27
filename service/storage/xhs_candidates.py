"""小红书候选的 MySQL 存储。只接收已定位数据，采集、定位和下载均由调用方完成。"""

from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from hashlib import sha256
from typing import Any
from unicodedata import normalize
from urllib.parse import urlsplit

from service.integrations.travel_amap import coordinates, poi_photo_url
from service.storage import travel_db

_TABLES = {"spot": "xhs_spot_candidates", "hotel": "xhs_hotel_candidates",
           "restaurant": "xhs_restaurant_candidates"}
_IDENTITY = {"city": "VARCHAR(128) NOT NULL", "poi_id": "VARCHAR(64) NOT NULL"}
_COMMON_COLUMNS = {
    "name": "VARCHAR(255) NULL",
    "location": "VARCHAR(32) NULL",
    "address": "VARCHAR(512) NULL",
    "cityname": "VARCHAR(128) NULL",
    "citycode": "VARCHAR(16) NULL",
    "adcode": "VARCHAR(16) NULL",
    "poi_type": "VARCHAR(255) NULL",
    "summary": "TEXT NULL",
    "sources_json": "JSON NULL",
    "opentime_today": "TEXT NULL",
    "opentime_week": "TEXT NULL",
    "rating": "DECIMAL(3,2) NULL",
    "cost": "DECIMAL(12,2) NULL",
    "amap_photo_urls_json": "JSON NULL",
    "expires_at": "DATETIME(6) NULL",
}
_CATEGORY_COLUMNS = {
    "spot": {"duration_minutes": "SMALLINT UNSIGNED NULL", "reservation_hint": "TEXT NULL",
             "photo_cache_key": "TEXT NULL", "photo_fetched_at": "DATETIME(6) NULL"},
    "hotel": {"area_hint": "TEXT NULL"},
    "restaurant": {"cuisine_hint": "TEXT NULL", "reservation_hint": "TEXT NULL"},
}


def _with_utf8mb4(definition: str) -> str:
    """为字符串列定义显式补上 utf8mb4_bin，避免旧表新增列继承 utf8mb3。"""
    null_clause = " NOT NULL" if definition.endswith(" NOT NULL") else " NULL"
    sql_type = definition.removesuffix(null_clause)
    if sql_type.upper().startswith(("VARCHAR(", "TEXT")):
        return f"{sql_type} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin{null_clause}"
    return definition


def _ensure_table(cursor, category: str) -> None:
    """创建指定类别的表，或在保留旧行的前提下补齐列、字符集和索引。"""
    table = _TABLES[category]
    identity = {**_IDENTITY, "trip_days": "INT UNSIGNED NOT NULL"} if category == "spot" else _IDENTITY
    columns = {**_COMMON_COLUMNS, **_CATEGORY_COLUMNS[category]}
    # 主键按同城的高德 POI 去重，景点额外按天数隔离。同名分店的 POI ID 不同，
    # 因此不会相互覆盖。查池索引先限定城市和天数，再按有效期做范围扫描。
    pool = ("city", "trip_days", "expires_at") if category == "spot" else ("city", "expires_at")
    definitions = ", ".join(f"`{name}` {definition}" for name, definition in (identity | columns).items())
    cursor.execute(
        f"CREATE TABLE IF NOT EXISTS `{table}` ({definitions}, "
        f"PRIMARY KEY ({', '.join(identity)}), INDEX idx_xhs_pool ({', '.join(pool)})) "
        "ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
    )
    cursor.execute("SHOW TABLE STATUS WHERE Name=%s", (table,))
    status = cursor.fetchone()
    if status["Engine"] != "InnoDB":
        raise RuntimeError(f"{table} 必须使用 InnoDB 才能按行合并并发写入。")
    cursor.execute(f"SHOW FULL COLUMNS FROM `{table}`")
    existing = {row["Field"]: row for row in cursor.fetchall()}
    if not identity.keys() <= existing.keys():
        raise RuntimeError(f"{table} 缺少候选身份列，无法推断历史记录所属的城市、POI 或天数。")
    for name in existing.keys() - identity.keys() - columns.keys():
        column = existing[name]
        extra = column["Extra"].lower()
        if column["Null"] == "NO" and column["Default"] is None and not (
            "auto_increment" in extra or "generated" in extra
        ):
            # 保留历史扩展列，但遇到没有默认值的必填列时在启动阶段报错，
            # 避免候选表通过校验后第一次写入才失败。
            raise RuntimeError(f"{table}.{name} 是候选契约之外的必填列，需先调整旧表。")
    # 仅改默认字符集而不使用 CONVERT TO，防止 MySQL 将旧表 TEXT 列静默升格为 MEDIUMTEXT 破坏契约校验。
    additions: list[str] = []
    if status["Collation"] != "utf8mb4_bin":
        additions.append("DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
    # 新列允许 NULL，旧记录没有有效期或坐标证据时保留原行，等下一次有效定位再进入候选池。
    additions.extend(
        f"ADD COLUMN `{name}` {_with_utf8mb4(definition)}"
        for name, definition in columns.items() if name not in existing
    )
    for name, definition in (identity | columns).items():
        if name not in existing:
            continue
        expected = definition.removesuffix(" NOT NULL").removesuffix(" NULL").lower()
        column = existing[name]
        # 旧版 MySQL 会显示整数宽度，它不改变可存的数值范围。其余类型按契约校验，
        # 避免同名文本列被误作时间或 JSON，导致查池和更新在启动后才报错。
        actual = re.sub(r"^(int|smallint)\(\d+\)", r"\1", column["Type"].lower())
        if actual != expected or (name in identity and column["Null"] != "NO") or (
            name not in identity and name != "name" and column["Null"] != "YES"
        ):
            raise RuntimeError(f"{table}.{name} 的列定义与候选存储契约不一致，预期为 {definition}。")
        collation = column["Collation"]
        if name in _IDENTITY and collation != "utf8mb4_bin":
            # 旧表可能继承大小写不敏感的排序规则或 utf8mb3。切换到 utf8mb4_bin 以保留 POI ID 原始身份。
            sql_type = definition.removesuffix(" NOT NULL")
            additions.append(f"MODIFY COLUMN `{name}` {sql_type} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL")
        elif name not in _IDENTITY and collation is not None and not collation.startswith("utf8mb4_"):
            # 旧表非主键文本列若为 utf8mb3/latin1，显式按原类型升级为 utf8mb4，既支持 4 字节字符又不改变 TEXT 列型。
            sql_type = definition.removesuffix(" NOT NULL").removesuffix(" NULL")
            null_clause = "NOT NULL" if column["Null"] == "NO" else "NULL"
            additions.append(f"MODIFY COLUMN `{name}` {sql_type} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin {null_clause}")
    cursor.execute(f"SHOW INDEX FROM `{table}`")
    indexes: dict[str, dict[int, str]] = {}
    for row in cursor.fetchall():
        indexes.setdefault(row["Key_name"], {})[row["Seq_in_index"]] = row["Column_name"]
        # 额外唯一索引会改变 ON DUPLICATE KEY 的冲突身份，例如把同名分店合并。
        if row["Key_name"] != "PRIMARY" and row["Non_unique"] == 0:
            raise RuntimeError(f"{table} 存在额外的唯一索引 {row['Key_name']}，请检查候选去重身份。")
        if row["Key_name"] in {"PRIMARY", "idx_xhs_pool", "idx_xhs_poi"} and row["Sub_part"] is not None:
            raise RuntimeError(f"{table} 的 {row['Key_name']} 必须索引完整字段。")
    for name, fields, clause in (
        ("PRIMARY", tuple(identity), "ADD PRIMARY KEY"),
        ("idx_xhs_pool", pool, "ADD INDEX idx_xhs_pool"),
        ("idx_xhs_poi", ("poi_id",), "ADD INDEX idx_xhs_poi"),
    ):
        current = indexes.get(name)
        if current is None:
            additions.append(f"{clause} ({', '.join(fields)})")
        elif tuple(value for _, value in sorted(current.items())) != fields:
            raise RuntimeError(f"{table} 的 {name} 索引与候选存储契约不一致。")
    if additions:
        cursor.execute(f"ALTER TABLE `{table}` " + ", ".join(additions))


@lru_cache(maxsize=1)
def ensure_schema() -> None:
    """串行初始化基础库和候选表。只有所有校验通过才缓存成功。"""
    if travel_db.DB_CHARSET != "utf8mb4":
        raise RuntimeError("小红书候选存储要求 TRAVEL_DB_CHARSET=utf8mb4，以完整保存特殊字符和 emoji。")
    # MySQL 命名锁可跨 API / Worker 进程，且不依赖目标数据库已存在。
    # DDL 会隐式提交，不能用事务锁包住整次迁移。关闭连接时 MySQL 自动释放命名锁。
    lock_name = "travel:xhs:" + sha256(travel_db.DB_NAME.encode()).hexdigest()[:48]
    with travel_db.connect(database=None) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT GET_LOCK(%s, %s) AS acquired",
                       (lock_name, max(0, travel_db.DB_CONNECT_TIMEOUT_SECONDS - 1)))
        if cursor.fetchone()["acquired"] != 1:
            raise RuntimeError("无法获取候选表初始化锁，请重试启动。")
        travel_db.ensure_schema()
        conn.select_db(travel_db.DB_NAME)
        for category in _TABLES:
            _ensure_table(cursor, category)


def _normalize_city(city: str) -> str:
    """统一大小写、全半角、空白和「市」后缀，城市别名由上游地理解析处理。"""
    if not isinstance(city, str):
        raise ValueError("候选城市必须是城市名称。")
    city = " ".join(normalize("NFKC", city).casefold().split())
    if len(city) > 1:
        city = city.removesuffix("市").rstrip()
    if not city or len(city) > 128:
        raise ValueError("候选城市不能为空且最多 128 个字符。")
    return city


def _candidate_pool(category: str, city: str, trip_days: int | None) -> tuple[str, dict[str, str | int]]:
    """建立复用身份。仅景点池的身份包含旅行天数。"""
    if category not in _TABLES:
        raise ValueError("候选类别必须是 spot、hotel 或 restaurant。")
    scope: dict[str, str | int] = {"city": _normalize_city(city)}
    if category == "spot":
        if type(trip_days) is not int or not 1 <= trip_days <= 4294967295:
            raise ValueError("景点池需要正整数 trip_days（MySQL INT UNSIGNED）。")
        scope["trip_days"] = trip_days
    return _TABLES[category], scope


def _text(value: Any, limit: int) -> str | None:
    return (value.strip() or None) if isinstance(value, str) and len(value.strip()) <= limit else None


def _location(value: Any) -> str | None:
    try:
        return coordinates(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _number(value: Any, maximum: Decimal | int) -> Decimal | None:
    if type(value) not in (str, int, float, Decimal):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if not number.is_finite() or not 0 <= number <= maximum:
        return None
    # 对齐 MySQL 两位小数，避免极长的小数在数据库驱动序列化时被展开。
    return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _web_url(value: Any) -> str | None:
    url = _text(value, 4096)
    if url:
        try:
            parsed = urlsplit(url)
            if parsed.scheme in ("http", "https") and parsed.hostname:
                return url
        except ValueError:
            return None
    return None


def upsert_candidate(category: str, city: str, amap_poi: dict, *,
                     trip_days: int | None = None, notes: dict | None = None) -> bool:
    """写入一个已定位候选并刷新 365 天有效期。无有效 ID、名称或坐标时返回 False。

    amap_poi 接收高德 v5 原始 POI。notes 包含游玩建议及以来源 URL 为键的摘要和锚点记录。
    数据库错误向调用方传播，便于区分无候选与提交失败。
    """
    table, scope = _candidate_pool(category, city, trip_days)
    poi_id = _text(amap_poi.get("id"), 64)
    location = _location(amap_poi.get("location"))
    notes = notes or {}
    name = _text(notes.get("name"), 255) or _text(amap_poi.get("name"), 255)
    if not poi_id or not location or not name:
        return False

    # 明确分开小红书描述和高德权威字段。空数组、空字符串或无法解析的数值视为缺项，
    # 同一 POI 的部分更新会保留已有权威属性，也不会误信笔记中提到的营业时间或价格。
    business = amap_poi.get("business")
    if not isinstance(business, dict):
        business = {}
    photos = amap_poi.get("photos")
    urls = [url for photo in photos if (url := poi_photo_url([photo]))] if isinstance(photos, list) else []
    sources = {}
    if isinstance(notes.get("sources"), dict):
        for link, info in notes["sources"].items():
            url = _web_url(link)
            if url and isinstance(info, dict):
                sources[url] = {key: value for key, limit in (("summary", 8192), ("anchor_poi_id", 64))
                                if (value := _text(info.get(key), limit))}
    fields = {
        **scope, "poi_id": poi_id, "name": name, "location": location,
        "address": _text(amap_poi.get("address"), 512), "summary": _text(notes.get("summary"), 8192),
        "cityname": _text(amap_poi.get("cityname"), 128),
        "citycode": _text(amap_poi.get("citycode"), 16),
        "adcode": _text(amap_poi.get("adcode"), 16),
        "poi_type": _text(amap_poi.get("type"), 255),
        "sources_json": json.dumps(sources, ensure_ascii=False),
        "opentime_today": _text(business.get("opentime_today"), 8192),
        "opentime_week": _text(business.get("opentime_week"), 8192),
        "rating": _number(business.get("rating"), 5),
        "cost": _number(business.get("cost"), Decimal("9999999999.99")),
        "amap_photo_urls_json": json.dumps(list(dict.fromkeys(urls)), ensure_ascii=False) if urls else None,
    }
    for hint in ("reservation_hint", "area_hint", "cuisine_hint"):
        if hint in _CATEGORY_COLUMNS[category]:
            fields[hint] = _text(notes.get(hint), 8192)
    if category == "spot":
        duration = notes.get("duration_minutes")
        fields["duration_minutes"] = duration if type(duration) is int and 1 <= duration <= 1440 else None

    # 由单条 SQL 在 InnoDB 行锁内合并，每个来源链接保留各自的摘要。
    # 候选写入和补图回写更新不同列，并发时既不丢来源，也不覆盖已落盘的补图状态。
    updates = [f"`{key}`=COALESCE(VALUES(`{key}`), `{key}`)"
               for key in fields if key not in {*scope, "poi_id", "sources_json"}]
    updates.extend((
        "sources_json=JSON_MERGE_PATCH(COALESCE(sources_json, JSON_OBJECT()), VALUES(sources_json))",
        "expires_at=VALUES(expires_at)",
    ))
    column_names = ", ".join(f"`{key}`" for key in fields)
    values = ", ".join(["%s"] * len(fields))
    ensure_schema()
    with travel_db.connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO `{table}` ({column_names}, expires_at) "
            f"VALUES ({values}, UTC_TIMESTAMP(6) + INTERVAL 365 DAY) "
            f"ON DUPLICATE KEY UPDATE {', '.join(updates)}",
            tuple(fields.values()),
        )
    return True


def list_candidates(category: str, city: str, *, trip_days: int | None = None) -> list[dict]:
    """读取已定位且有效的候选。酒店和餐厅整城共享，由消费方按需筛选距离。"""
    table, scope = _candidate_pool(category, city, trip_days)
    condition = " AND ".join(f"`{key}`=%s" for key in scope)
    columns = ", ".join([*scope, "poi_id", *_COMMON_COLUMNS, *_CATEGORY_COLUMNS[category]])
    ensure_schema()
    with travel_db.connect() as conn, conn.cursor() as cursor:
        cursor.execute(
            f"SELECT {columns} "
            f"FROM `{table}` WHERE {condition} "
            "AND expires_at > UTC_TIMESTAMP(6) AND expires_at <= UTC_TIMESTAMP(6) + INTERVAL 365 DAY "
            "AND location IS NOT NULL AND name IS NOT NULL ORDER BY poi_id",
            tuple(scope.values()),
        )
        rows = cursor.fetchall()
    # 迁移保留旧列原值，旧行仍需通过相同的定位、名称校验才能参与排程。
    result = []
    for row in rows:
        if not (_location(row["location"]) and _text(row["name"], 255) and _text(row["poi_id"], 64)):
            continue
        row["sources"] = json.loads(row.pop("sources_json") or "{}")
        row["amap_photo_urls"] = json.loads(row.pop("amap_photo_urls_json") or "[]")
        result.append(row)
    return result


def record_spot_photo(city: str, poi_id: str, cache_key: str) -> bool:
    """字节成功落盘后记录缓存键和 UTC 抓取时刻。返回是否找到匹配的景点。"""
    city = _normalize_city(city)
    poi_id = _text(poi_id, 64)
    cache_key = _text(cache_key, 8192)
    if not poi_id or not cache_key:
        raise ValueError("回写景点图片需要有效的 POI ID 和缓存键。")
    ensure_schema()
    # 同城市同一 POI 的图片可用于不同天数的候选，仅更新补图列，以免延长结构化候选有效期。
    with travel_db.connect() as conn, conn.cursor() as cursor:
        return bool(cursor.execute(
            "UPDATE xhs_spot_candidates SET photo_cache_key=%s, photo_fetched_at=UTC_TIMESTAMP(6) "
            "WHERE city=%s AND poi_id=%s",
            (cache_key, city, poi_id),
        ))


def persisted_amap_photo(poi_id: str) -> str | None:
    """按 POI 索引查三类候选的最近高德图片，Redis 短期缓存失效时仍能直接使用。"""
    ensure_schema()
    # 图片查询只收到 POI ID。用独立索引查找，避免为每次审核页加载扫描同城候选池。
    branches = [
        f"SELECT amap_photo_urls_json, expires_at FROM `{table}` WHERE poi_id=%s AND amap_photo_urls_json IS NOT NULL"
        for table in _TABLES.values()
    ]
    with travel_db.connect() as conn, conn.cursor() as cursor:
        cursor.execute(" UNION ALL ".join(branches) + " ORDER BY expires_at DESC LIMIT 1",
                       (poi_id,) * len(branches))
        row = cursor.fetchone()
    if not row:
        return None
    photos = json.loads(row["amap_photo_urls_json"])
    return poi_photo_url([{"url": url} for url in photos]) if isinstance(photos, list) else None
