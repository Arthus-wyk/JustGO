import React, { useEffect, useMemo, useRef, useState } from "react";
import { Crosshair, Maximize2 } from "lucide-react";
import { buildRouteMapModel, isSegmentAdjacentToItem } from "./routeMapData";

const ROUTE_STYLES = {
  WALK: {
    label: "步行",
    color: "#c25738",
    casing: "#fffaf6",
    strokeStyle: "dashed",
    dash: [9, 6],
  },
  TRANSIT: {
    label: "公交 / 地铁",
    color: "#1f6a56",
    casing: "#f6fbf9",
    strokeStyle: "solid",
  },
  DRIVE: {
    label: "驾车",
    color: "#265c9c",
    casing: "#f4f8fc",
    strokeStyle: "solid",
  },
  BICYCLE: {
    label: "骑行",
    color: "#874185",
    casing: "#faf5fa",
    strokeStyle: "dashed",
    dash: [4, 6],
  },
  ROUTE: {
    label: "规划路线",
    color: "#1f4e43",
    casing: "#faf8f4",
    strokeStyle: "solid",
  },
};

const KIND_LABELS = {
  attraction: "景点",
  food: "餐饮",
  hotel: "住宿",
  transport: "枢纽",
  default: "站点",
};

let loading;
function loadMap() {
  if (window.AMap) return Promise.resolve(window.AMap);
  if (loading) return loading;
  const key = import.meta.env.VITE_AMAP_JS_KEY;
  if (!key) return Promise.reject(new Error("请配置 VITE_AMAP_JS_KEY 和高德 JS API 安全密钥后重启前端。"));
  window._AMapSecurityConfig = import.meta.env.VITE_AMAP_SERVICE_HOST
    ? { serviceHost: import.meta.env.VITE_AMAP_SERVICE_HOST }
    : { securityJsCode: import.meta.env.VITE_AMAP_SECURITY_CODE };
  loading = new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = `https://webapi.amap.com/maps?v=2.0&key=${encodeURIComponent(key)}&plugin=AMap.ToolBar,AMap.Scale`;
    script.onload = () =>
      window.AMap ? resolve(window.AMap) : reject(new Error("高德地图加载失败，请检查 JS API 配置。"));
    script.onerror = () => {
      script.remove();
      reject(new Error("高德地图加载失败，请检查网络后重试。"));
    };
    document.head.appendChild(script);
  }).catch((error) => {
    loading = null;
    throw error;
  });
  return loading;
}

/**
 * 构建带分类色徽章、序号、站点名称气泡与脉冲定位环的自定义高德坐标点 DOM。
 * @param {object} point 归一化后的站点模型
 * @returns {HTMLDivElement} 自定义 Marker 节点
 */
function createPinElement(point) {
  const root = document.createElement("div");
  root.className = `rmap-pin rmap-pin--${point.kind}`;
  root.dataset.itemId = point.itemId || "";

  const beacon = document.createElement("span");
  beacon.className = "rmap-pin-beacon";
  beacon.setAttribute("aria-hidden", "true");

  const card = document.createElement("div");
  card.className = "rmap-pin-card";

  const title = document.createElement("span");
  title.className = "rmap-pin-title";
  title.textContent = point.shortTitle;
  card.appendChild(title);

  if (point.time) {
    const meta = document.createElement("span");
    meta.className = "rmap-pin-meta";
    meta.textContent = `${point.time} · ${KIND_LABELS[point.kind] || "站点"}`;
    card.appendChild(meta);
  }

  const badge = document.createElement("div");
  badge.className = "rmap-pin-badge";
  badge.textContent = String(point.number);

  const stem = document.createElement("span");
  stem.className = "rmap-pin-stem";
  stem.setAttribute("aria-hidden", "true");

  root.append(card, beacon, badge, stem);
  return root;
}

/**
 * 审核路线页动态地图组件：
 * - 渲染编辑级白描底图、双层描边方向箭头路线与分类编号坐标针；
 * - 响应左侧卡片点击，平滑缩放平移至目标站点并高亮关联路径；
 * - 支持点击地图坐标点反向联动左侧对应卡片。
 *
 * @param {object} props 组件参数
 * @param {object} props.data 后端当天地图数据
 * @param {Array<object>} [props.items] 当天行程项列表
 * @param {Array<object>} [props.routes] 全部路段列表
 * @param {string | null} [props.selectedItemId] 当前选中的卡片 item_id
 * @param {{ itemId: string, seq: number } | null} [props.focusRequest] 触发地图重新定位的请求对象
 * @param {(itemId: string) => void} [props.onSelectPoint] 点击地图点位时的回调
 * @param {() => void} [props.onResetFocus] 点击「显示全程」重置视角时的回调
 * @returns {React.ReactElement} 地图与控制栏视图
 */
export default function RouteMap({
  data,
  items = [],
  routes = [],
  selectedItemId = null,
  focusRequest = null,
  onSelectPoint,
  onResetFocus,
}) {
  const container = useRef(null);
  const instance = useRef(null);
  const markersRef = useRef(new Map());
  const segmentLinesRef = useRef([]);
  const onSelectRef = useRef(onSelectPoint);
  onSelectRef.current = onSelectPoint;

  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  const [mapReady, setMapReady] = useState(0);

  const rawModel = useMemo(() => buildRouteMapModel(data, items, routes), [data, items, routes]);
  // 按内容签名稳定模型引用，避免父组件因选中卡片等状态重渲染时销毁并重建高德地图实例。
  const modelKey = useMemo(() => JSON.stringify(rawModel), [rawModel]);
  const model = useMemo(() => rawModel, [modelKey]);

  // 初始化高德地图并绘制底层描边路线、彩色方向折线与自定义分类坐标针。
  useEffect(() => {
    let active = true;
    let map;
    const nextMarkers = new Map();
    const nextSegments = [];
    markersRef.current = nextMarkers;
    segmentLinesRef.current = nextSegments;
    setError("");

    loadMap()
      .then((AMap) => {
        if (!active || !container.current) return;
        map = new AMap.Map(container.current, {
          zoom: 12,
          resizeEnable: true,
          mapStyle: "amap://styles/whitesmoke",
          viewMode: "2D",
        });
        instance.current = map;

        const overlays = [];

        // 先绘制路线双层折线（白色柔边描边 + 彩色方向线），确保坐标针始终压在路线上层。
        if (typeof AMap.Polyline === "function") {
          for (const segment of model.segments) {
            const style = ROUTE_STYLES[segment.mode] || ROUTE_STYLES.ROUTE;
            const casings = [];
            const lines = [];
            for (const path of segment.paths) {
              const casing = new AMap.Polyline({
                path,
                strokeColor: style.casing,
                strokeWeight: 9,
                strokeOpacity: 0.92,
                lineJoin: "round",
                lineCap: "round",
                zIndex: 40,
              });
              const line = new AMap.Polyline({
                path,
                strokeColor: style.color,
                strokeWeight: 5,
                strokeOpacity: 0.94,
                strokeStyle: style.strokeStyle,
                strokeDasharray: style.dash,
                lineJoin: "round",
                lineCap: "round",
                showDir: true,
                dirColor: "#ffffff",
                zIndex: 50,
              });
              overlays.push(casing, line);
              casings.push(casing);
              lines.push(line);
            }
            nextSegments.push({ segment, casings, lines, style });
          }
        }

        // 绘制自定义编辑风坐标点，并绑定点击反向联动事件。
        for (const point of model.points) {
          const element = createPinElement(point);
          const marker = new AMap.Marker({
            position: point.position,
            title: `${point.number}. ${point.title}`,
            content: element,
            anchor: "bottom-center",
            offset: typeof AMap.Pixel === "function" ? new AMap.Pixel(0, 0) : undefined,
            zIndex: 100 + point.index,
            extData: { itemId: point.itemId },
          });
          if (typeof marker.on === "function") {
            marker.on("click", () => {
              onSelectRef.current?.(point.itemId);
            });
          }
          overlays.push(marker);
          nextMarkers.set(point.itemId, { marker, element, point });
        }

        if (overlays.length > 0 && typeof map.add === "function") {
          map.add(overlays);
        }
        if (typeof map.addControl === "function") {
          if (typeof AMap.ToolBar === "function") map.addControl(new AMap.ToolBar({ position: "RB" }));
          if (typeof AMap.Scale === "function") map.addControl(new AMap.Scale({ position: "LB" }));
        }
        if (typeof map.setFitView === "function") {
          map.setFitView(null, false, [64, 64, 64, 64], 16);
        }
        setMapReady((value) => value + 1);
      })
      .catch((cause) => {
        if (active) setError(cause.message);
      });

    return () => {
      active = false;
      instance.current = null;
      markersRef.current = new Map();
      segmentLinesRef.current = [];
      map?.destroy?.();
    };
  }, [model, revision]);

  // 根据选中的卡片实时更新坐标点高亮状态与关联路线权重，避免销毁重建地图。
  useEffect(() => {
    const markers = markersRef.current;
    const segments = segmentLinesRef.current;
    if (!markers.size && !segments.length) return;

    const hasMatchedSelection = Boolean(selectedItemId && markers.has(selectedItemId));

    markers.forEach(({ marker, element, point }, itemId) => {
      const isSelected = itemId === selectedItemId;
      element.classList.toggle("is-selected", isSelected);
      element.classList.toggle("is-dimmed", hasMatchedSelection && !isSelected);
      marker.setzIndex?.(isSelected ? 240 : 100 + point.index);
    });

    const hasExplicitEdges = segments.some(
      ({ segment }) => Boolean(segment.originItemId || segment.destinationItemId)
    );
    segments.forEach(({ segment, casings, lines }) => {
      const adjacent = isSegmentAdjacentToItem(segment, selectedItemId);
      const emphasize = !hasMatchedSelection || !hasExplicitEdges || adjacent;
      const lineOpacity = emphasize ? 0.98 : 0.3;
      const casingOpacity = emphasize ? 0.94 : 0.4;
      const lineWeight = hasMatchedSelection && adjacent ? 6.5 : 5;
      const zIndex = hasMatchedSelection && adjacent ? 75 : 50;
      casings.forEach((casing) => casing.setOptions?.({ strokeOpacity: casingOpacity, zIndex: zIndex - 10 }));
      lines.forEach((line) => line.setOptions?.({ strokeOpacity: lineOpacity, strokeWeight: lineWeight, zIndex }));
    });
  }, [selectedItemId, mapReady]);

  // 响应卡片点击产生的定位请求，平滑飞向目标坐标。
  useEffect(() => {
    const map = instance.current;
    if (!map || !focusRequest?.itemId) return;
    const entry = markersRef.current.get(focusRequest.itemId);
    if (!entry) return;
    const currentZoom = typeof map.getZoom === "function" ? Number(map.getZoom()) : 14;
    const targetZoom = Number.isFinite(currentZoom) ? Math.max(currentZoom, 15.2) : 15.2;
    if (typeof map.setZoomAndCenter === "function") {
      map.setZoomAndCenter(targetZoom, entry.point.position, false, 460);
    } else if (typeof map.panTo === "function") {
      map.panTo(entry.point.position);
    }
  }, [focusRequest, mapReady]);

  const focusedPoint = selectedItemId ? model.points.find((point) => point.itemId === selectedItemId) : null;
  const unlocatedSelection = Boolean(selectedItemId && !focusedPoint);

  function resetOverview() {
    instance.current?.setFitView?.(null, false, [64, 64, 64, 64], 16);
    onResetFocus?.();
  }

  return (
    <>
      <div ref={container} className="route-map" aria-label="可拖动和缩放的路线地图" />
      <div className="route-map-actions">
        {error ? (
          <p role="alert">
            {error}{" "}
            <button type="button" onClick={() => setRevision((value) => value + 1)}>
              重试地图
            </button>
          </p>
        ) : (
          <>
            <div className="route-map-status">
              {focusedPoint ? (
                <span className="route-map-focus-pill">
                  <Crosshair size={13} aria-hidden="true" />
                  已定位 #{focusedPoint.number} {focusedPoint.shortTitle}
                </span>
              ) : unlocatedSelection ? (
                <span className="route-map-focus-note">所选站点暂无定位坐标</span>
              ) : (
                <div className="route-map-legend" aria-label="路线图例">
                  {(model.usedModes.length ? model.usedModes : ["ROUTE"]).map((mode) => {
                    const style = ROUTE_STYLES[mode] || ROUTE_STYLES.ROUTE;
                    return (
                      <span key={mode} className="route-map-legend-item">
                        <span
                          className={`route-map-swatch ${style.strokeStyle === "dashed" ? "is-dashed" : ""}`}
                          style={{ "--swatch-color": style.color }}
                          aria-hidden="true"
                        />
                        {style.label}
                      </span>
                    );
                  })}
                </div>
              )}
            </div>
            <button type="button" className="route-map-fit-btn" onClick={resetOverview}>
              <Maximize2 size={12} aria-hidden="true" /> 显示全程
            </button>
          </>
        )}
      </div>
    </>
  );
}
