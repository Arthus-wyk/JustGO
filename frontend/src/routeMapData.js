/**
 * 审核页地图数据整理工具：将后端返回的坐标点、行程项元信息与路径折线归一化，
 * 供高德动态地图渲染分类坐标点、分交通方式样式路径及选中站点联动高亮。
 */

/**
 * 解析 "经度,纬度" 字符串为合法的 [lng, lat] 数值坐标对。
 * @param {string} value 原始坐标字符串
 * @returns {[number, number] | null} 有效坐标或 null
 */
export function parseCoordinate(value) {
  if (typeof value !== "string" || !/^\s*-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?\s*$/.test(value)) {
    return null;
  }
  const [lng, lat] = value.split(",").map(Number);
  if (!Number.isFinite(lng) || !Number.isFinite(lat)) return null;
  return Math.abs(lng) <= 180 && Math.abs(lat) <= 90 ? [lng, lat] : null;
}

/**
 * 将 "lng,lat;lng,lat;..." 折线串拆分为坐标点数组，过滤掉无效或不足两点的折线。
 * @param {string} polylineStr 分号分隔的折线字符串
 * @returns {Array<[number, number]>} 合法坐标数组
 */
export function parsePolylinePath(polylineStr) {
  if (typeof polylineStr !== "string" || !polylineStr.trim()) return [];
  const coords = polylineStr
    .split(";")
    .map(parseCoordinate)
    .filter(Boolean);
  return coords.length >= 2 ? coords : [];
}

/**
 * 递归提取高德路径 legs 中的折线字符串（规则与服务端 route_polylines 保持一致，公交仅取首方案）。
 * @param {unknown} value 路径 legs 或嵌套对象
 * @param {string[]} acc 收集数组
 * @returns {string[]} 折线字符串列表
 */
export function extractRoutePolylines(value, acc = []) {
  if (!value) return acc;
  if (Array.isArray(value)) {
    for (const child of value) extractRoutePolylines(child, acc);
    return acc;
  }
  if (typeof value === "object") {
    if (typeof value.polyline === "string" && value.polyline.trim()) {
      acc.push(value.polyline);
      return acc;
    }
    for (const [key, child] of Object.entries(value)) {
      if (key === "buslines" && Array.isArray(child)) {
        extractRoutePolylines(child.slice(0, 1), acc);
      } else {
        extractRoutePolylines(child, acc);
      }
    }
  }
  return acc;
}

/**
 * 根据地点类别返回统一视觉主题键，用于地图标记点着色与样式区分。
 * @param {string | undefined} category 行程项类别
 * @returns {"attraction" | "food" | "hotel" | "transport" | "default"} 视觉类别键
 */
export function mapPointKind(category) {
  if (category === "food") return "food";
  if (category === "hotel" || category === "hotel_anchor" || category === "hotel_arrival") return "hotel";
  if (category === "intercity_transport") return "transport";
  if (category === "attraction") return "attraction";
  return "default";
}

/**
 * 构建审核页动态地图所需的点位与路段视图模型。
 * 优先使用接口返回的 segments；若接口仅返回 paths，则结合当天 routes 补齐起终点关联与交通方式，
 * 并在缺少明细折线时自动降级到 data.paths，保证各类数据与测试替身均可正常绘制。
 *
 * @param {{ points?: Array<object>, paths?: string[], segments?: Array<object> } | null} data 地图接口数据
 * @param {Array<object>} items 当天行程卡片列表
 * @param {Array<object>} routes 行程全部路段列表
 * @returns {{ points: Array<object>, segments: Array<object>, usedModes: string[] }} 归一化后的地图模型
 */
export function buildRouteMapModel(data, items = [], routes = []) {
  const itemById = new Map((items || []).map((item) => [item.item_id, item]));
  const points = [];
  for (const rawPoint of data?.points || []) {
    const position = parseCoordinate(rawPoint?.location);
    if (!position) continue;
    const item = itemById.get(rawPoint.item_id);
    const number = points.length + 1;
    points.push({
      index: points.length,
      number,
      itemId: rawPoint.item_id,
      title: item?.hotel_name ? `${item.title} · ${item.hotel_name}` : rawPoint.title || item?.title || `站点 ${number}`,
      shortTitle: item?.hotel_name || rawPoint.title || item?.title || `站点 ${number}`,
      address: item?.location || "",
      time: item?.time_of_day || "",
      category: item?.category || "",
      kind: mapPointKind(item?.category),
      anchorRole: item?.anchor_role || "",
      position,
    });
  }

  const pointIds = new Set(points.map((point) => point.itemId));
  const segments = [];

  if (Array.isArray(data?.segments) && data.segments.length > 0) {
    data.segments.forEach((segment, index) => {
      const paths = (segment.paths || []).map(parsePolylinePath).filter((path) => path.length >= 2);
      if (!paths.length) return;
      segments.push({
        id: `${segment.origin_item_id || "seg"}-${segment.destination_item_id || index}-${index}`,
        originItemId: segment.origin_item_id || null,
        destinationItemId: segment.destination_item_id || null,
        mode: segment.mode || "ROUTE",
        paths,
      });
    });
  } else if (Array.isArray(routes) && routes.length > 0 && pointIds.size > 0) {
    routes.forEach((route, index) => {
      if (
        !pointIds.has(route.origin_item_id) ||
        !pointIds.has(route.destination_item_id) ||
        route.intercity ||
        route.source === "same_place"
      ) {
        return;
      }
      const rawPaths = extractRoutePolylines(route.legs || []);
      const paths = rawPaths.map(parsePolylinePath).filter((path) => path.length >= 2);
      if (!paths.length) return;
      segments.push({
        id: `${route.origin_item_id}-${route.destination_item_id}-${index}`,
        originItemId: route.origin_item_id,
        destinationItemId: route.destination_item_id,
        mode: route.travel_mode || "ROUTE",
        durationMinutes: route.duration_minutes ?? null,
        paths,
      });
    });
  }

  // 当 routes 中无折线数据（如草稿快照或精简接口响应）时，回退渲染 data.paths，避免丢失路线。
  if (!segments.length && Array.isArray(data?.paths) && data.paths.length > 0) {
    const fallbackPaths = data.paths.map(parsePolylinePath).filter((path) => path.length >= 2);
    if (fallbackPaths.length > 0) {
      segments.push({
        id: "fallback-day-route",
        originItemId: null,
        destinationItemId: null,
        mode: "ROUTE",
        paths: fallbackPaths,
      });
    }
  }

  const usedModes = [...new Set(segments.map((segment) => segment.mode).filter((mode) => mode && mode !== "ROUTE"))];
  return { points, segments, usedModes };
}

/**
 * 判断某条路线片段是否与当前选中的站点直接相连，用于在地图上高亮关联路段。
 * @param {{ originItemId?: string | null, destinationItemId?: string | null }} segment 路段对象
 * @param {string | null | undefined} selectedItemId 当前选中的站点 item_id
 * @returns {boolean} 是否为选中站点的入边或出边
 */
export function isSegmentAdjacentToItem(segment, selectedItemId) {
  if (!selectedItemId || !segment) return false;
  return segment.originItemId === selectedItemId || segment.destinationItemId === selectedItemId;
}
