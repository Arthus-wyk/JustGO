import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowDown,
  ArrowLeft,
  BedDouble,
  CalendarDays,
  ChevronRight,
  Compass,
  MapPin,
  Maximize2,
  Minimize2,
  Printer,
  Sparkles,
  TrainFront,
  Users,
  WalletCards,
} from "lucide-react";
import PlacePhoto from "./PlacePhoto";
import RoadbookOverview from "./RoadbookOverview";
import SheetDayMap from "./SheetDayMap";
import { categoryLabels, isMovableStop, transportLabels } from "./planningLabels";
import { LoadError } from "./planningUi";
import { orderedSheetStops, routeInstructions, sheetRouteModes, sheetStopTime } from "./sheetRoutes";
import {
  clamp01,
  computeHeroProgress,
  computeSectionProgress,
  formatRoadbookDate,
  pickActiveAnchor,
  pickPhotoCandidates,
} from "./roadbookScroll";
import "./roadbook-scrolly.css";

const DAY_PALETTES = [
  { accent: "#1f4e43", wash: "linear-gradient(135deg, #16372f 0%, #24574a 52%, #192924 100%)" },
  { accent: "#a84a31", wash: "linear-gradient(135deg, #4b2117 0%, #8f3e29 52%, #291612 100%)" },
  { accent: "#24476e", wash: "linear-gradient(135deg, #162a42 0%, #274f7a 52%, #142030 100%)" },
  { accent: "#693f66", wash: "linear-gradient(135deg, #321d31 0%, #613a5e 52%, #1e141f 100%)" },
  { accent: "#7c531b", wash: "linear-gradient(135deg, #3b270d 0%, #754e1a 52%, #22180c 100%)" },
  { accent: "#195e66", wash: "linear-gradient(135deg, #0f363b 0%, #1d646d 52%, #102428 100%)" },
];

/**
 * 渐进降级摄影背景层：按优先级依次尝试真实景点/酒店照片，全部不可用时平滑呈现杂志风等高线渐变底图。
 * @param {{ candidates: string[], wash: string, className?: string }} props 背景参数
 * @returns {React.ReactElement} 视差摄影背景容器
 */
function ParallaxPhotoBackdrop({ candidates, wash, className = "" }) {
  const [index, setIndex] = useState(0);
  const candidateKey = candidates.join("|");
  useEffect(() => {
    setIndex(0);
  }, [candidateKey]);

  const src = candidates[index] || null;
  return (
    <div className={`scrolly-backdrop ${className}`} style={{ "--backdrop-wash": wash }} aria-hidden="true">
      <div className="scrolly-backdrop-wash" />
      {src && (
        <img
          key={src}
          className="scrolly-backdrop-photo"
          src={src}
          alt=""
          referrerPolicy="no-referrer"
          decoding="async"
          onError={() => setIndex((current) => current + 1)}
        />
      )}
      <div className="scrolly-backdrop-contours" />
      <div className="scrolly-backdrop-scrim" />
    </div>
  );
}

/**
 * 单段交通接驳卡片：展示交通方式、耗时、距离与逐步指引。
 * @param {{ route?: object, from: object, to: object }} props 路段参数
 * @returns {React.ReactElement} 路段视图
 */
function ScrollyLeg({ route, from, to }) {
  if (!route) return <p className="guided-note sheet-leg">这段路线待核对。</p>;
  if (route.source === "same_place") return <p className="guided-note sheet-leg">同一地点，继续下一项安排。</p>;
  if (route.source === "lodging_pending") return <p className="guided-note sheet-leg">住宿确定后可核对这段路线。</p>;

  const steps = routeInstructions(route);
  const estimated = route.source === "provisional_estimate";
  const distance = route.distance_meters;
  return (
    <div className="sheet-leg scrolly-leg">
      <p className="sheet-leg-heading">
        <strong>{sheetRouteModes[route.travel_mode] || "前往下一站"}</strong>
        {route.station_transfer && <span>车站 / 机场接驳</span>}
        {route.duration_minutes > 0 && <span>约 {route.duration_minutes} 分钟</span>}
        {distance > 0 && !estimated && (
          <span>{distance < 1000 ? `${distance} 米` : `${(distance / 1000).toFixed(1)} 公里`}</span>
        )}
        {estimated && <span className="sheet-leg-estimate">临时估算</span>}
      </p>
      <p className="guided-note">
        {route.origin || from.arrival_location || from.location} → {route.destination || to.location}
      </p>
      {steps.length > 0 ? (
        <ol className="sheet-directions">
          {steps.map((step, index) => (
            <li key={index}>{step}</li>
          ))}
        </ol>
      ) : (
        <p className="guided-note">{estimated ? "出发前请核对实时路线。" : "暂无逐步指引，出发前请查导航。"}</p>
      )}
    </div>
  );
}

/**
 * 单日滚动叙事章节：
 * - 上半部为大幅视差摄影转场封面与毛玻璃手账导语；
 * - 下半部为桌面端「左固定交互地图 + 右滚动毛玻璃行程卡片」的 Sticky 推进舞台，
 *   随滚动自动高亮地图上对应的打卡点与连线。
 */
function ScrollyDayChapter({
  api,
  planId,
  title,
  day,
  dayIndex,
  items,
  routes,
  date,
  summary,
  mapMounted,
  activeStop,
  onSelectStop,
  registerBannerRef,
  registerChapterRef,
  registerStopRef,
}) {
  const stops = useMemo(() => orderedSheetStops(items, routes), [items, routes]);
  const palette = DAY_PALETTES[dayIndex % DAY_PALETTES.length];
  const dayPhotoCandidates = useMemo(() => pickPhotoCandidates(items), [items]);
  const stopId = (index) => `sheet-day-${day}-stop-${index + 1}`;
  const movableCount = useMemo(() => stops.filter(({ item }) => isMovableStop(item)).length, [stops]);
  const activeNumber = activeStop || 1;
  const dayStepProgress = stops.length > 1 ? ((activeNumber - 1) / (stops.length - 1)) * 100 : 100;

  // 点击地图点位或站点索引时，同步高亮该站点、平滑滚入视图并展开详情。
  const openStation = useCallback(
    (number) => {
      onSelectStop(day, number);
      const details = document.getElementById(stopId(number - 1));
      if (details) {
        details.open = true;
        details.closest(".scrolly-stop-card")?.scrollIntoView({ behavior: "smooth", block: "center" });
        details.querySelector("summary")?.focus({ preventScroll: true });
      }
    },
    [day, onSelectStop]
  );

  return (
    <section
      id={`sheet-day-${day}`}
      ref={(node) => registerChapterRef(day, node)}
      className="scrolly-day-chapter"
      data-day={day}
      style={{ "--chapter-accent": palette.accent }}
    >
      {/* 章节切换视觉转场：视差摄影背景 + 巨型衬线序号 + 毛玻璃手账导语 */}
      <div
        className="scrolly-day-banner"
        ref={(node) => registerBannerRef(day, node)}
        data-reveal
      >
        <ParallaxPhotoBackdrop candidates={dayPhotoCandidates} wash={palette.wash} className="is-chapter" />
        <span className="scrolly-day-watermark" aria-hidden="true">
          {String(day).padStart(2, "0")}
        </span>
        <div className="scrolly-day-banner-inner">
          <span className="scrolly-chapter-kicker">
            CHAPTER {String(day).padStart(2, "0")} · {date}
          </span>
          <div className="scrolly-day-headline">
            <h3>
              第 {day} 天 <small>{date}</small>
            </h3>
            <div className="scrolly-day-chips">
              <span>{stops.length} 个行程节点</span>
              {movableCount > 0 && <span>{movableCount} 处核心打卡</span>}
            </div>
          </div>
          {summary && (
            <blockquote className="scrolly-day-quote">
              <Sparkles size={15} aria-hidden="true" />
              <p>{summary}</p>
            </blockquote>
          )}
        </div>
      </div>

      {/* 核心叙事舞台：固定地图舞台 + 滚动毛玻璃行程卡片流 */}
      <div className="scrolly-day-stage">
        {!stops.length ? (
          <div className="scrolly-empty-day">
            <p className="guided-note">当天暂无行程安排。</p>
          </div>
        ) : (
          <div className="scrolly-stage-grid">
            <aside className="scrolly-sticky-map-col">
              <div className="scrolly-map-frame">
                <div className="scrolly-map-progress-track" aria-hidden="true">
                  <span style={{ width: `${dayStepProgress}%` }} />
                </div>
                {mapMounted ? (
                  <SheetDayMap
                    api={api}
                    planId={planId}
                    day={day}
                    date={date}
                    title={title}
                    stops={stops}
                    activeStopNumber={activeNumber}
                    onStation={openStation}
                  />
                ) : (
                  <div className="scrolly-map-standby" role="status">
                    <Compass size={22} aria-hidden="true" />
                    <span>滚动至此自动加载第 {day} 天交互路线图…</span>
                  </div>
                )}
              </div>
            </aside>

            <ol className="scrolly-stops-stream sheet-route-timeline" aria-label={`第 ${day} 天行程与交通`}>
              {stops.map(({ item, route }, index) => {
                const stopNumber = index + 1;
                const next = stops[index + 1]?.item;
                const place = item.arrival_location ? `${item.location} → ${item.arrival_location}` : item.location;
                const isActive = stopNumber === activeNumber;
                return (
                  <li
                    key={item.item_id}
                    ref={(node) => registerStopRef(day, stopNumber, node)}
                    className={`scrolly-stop-card sheet-route-stop${isActive ? " is-active-stop" : ""}`}
                    data-reveal
                    style={{ "--reveal-delay": `${Math.min(index, 4) * 55}ms` }}
                    onClick={() => onSelectStop(day, stopNumber)}
                  >
                    <details id={stopId(index)} open={index === 0 || undefined}>
                      <summary className="scrolly-stop-summary sheet-stop-heading">
                        <div className="scrolly-stop-head-copy">
                          <div className="scrolly-stop-badges">
                            <span className="sheet-stop-number" aria-hidden="true">
                              {stopNumber}
                            </span>
                            <time>{sheetStopTime(item)}</time>
                            {categoryLabels[item.category] && (
                              <span className="scrolly-category-chip">{categoryLabels[item.category]}</span>
                            )}
                          </div>
                          <strong className="scrolly-stop-title">
                            {item.title}
                            {item.hotel_name && ` · ${item.hotel_name}`}
                          </strong>
                          {place && (
                            <span className="scrolly-stop-address">
                              <MapPin size={12} aria-hidden="true" />
                              {place}
                            </span>
                          )}
                        </div>
                        <div className="scrolly-stop-photo-wrap">
                          <PlacePhoto item={item} />
                        </div>
                      </summary>

                      <div className="scrolly-stop-detail sheet-stop-detail">
                        {item.arrival_location && !item.station_confirmed && (
                          <p className="guided-note">具体上下车地点待核对。</p>
                        )}
                        {isMovableStop(item) && (
                          <p className="guided-item-meta scrolly-stop-meta">
                            约 {item.duration_minutes || 90} 分钟 · {categoryLabels[item.category]}
                            {item.category === "attraction"
                              ? ` · 门票${item.ticket_required == null ? "待确认" : item.ticket_required ? "需要" : "无需"}`
                              : item.category === "food" && item.place?.cost_per_person != null
                                ? ` · 地图人均 ¥${item.place.cost_per_person}`
                                : ` · 费用${item.estimated_cost > 0 ? ` ¥${item.estimated_cost}` : "待定"}`}
                            {item.category === "attraction" &&
                              item.ticket_required &&
                              ` · 门票费用${item.estimated_cost > 0 ? ` ¥${item.estimated_cost}` : "待定"}`}
                          </p>
                        )}
                        {item.visit_tips && <p className="scrolly-stop-tip guided-item-tips">注意：{item.visit_tips}</p>}
                        {item.reason && <p className="scrolly-stop-reason guided-item-tips">安排理由：{item.reason}</p>}
                        {next && <ScrollyLeg route={route} from={item} to={next} />}
                      </div>
                    </details>
                  </li>
                );
              })}
            </ol>
          </div>
        )}
      </div>
    </section>
  );
}

/**
 * 沉浸式 Scrollytelling & Parallax 单页旅行路书视图。
 * 集成全屏视差封面、旅程总览、逐日视差转场与 Sticky 地图推进舞台、悬浮天数进度导航及行囊预算账本。
 */
export default function RoadbookScrolly({
  api,
  planId,
  sheet,
  summaries,
  summaryState,
  onRetrySummary,
  error,
  onRetryLoad,
  immersive = false,
  onToggleImmersive,
}) {
  const rootRef = useRef(null);
  const heroRef = useRef(null);
  const overviewRef = useRef(null);
  const epilogueRef = useRef(null);
  const chapterRefs = useRef(new Map());
  const bannerRefs = useRef(new Map());
  const stopRefs = useRef(new Map());

  const [scrollProgress, setScrollProgress] = useState(0);
  const [pastHero, setPastHero] = useState(false);
  const [activeSection, setActiveSection] = useState("overview");
  const [activeStopByDay, setActiveStopByDay] = useState({});
  const [mountedDays, setMountedDays] = useState(() =>
    sheet.days[0]?.day != null ? new Set([sheet.days[0].day]) : new Set()
  );

  // 每次切换不同行程单时重置首日默认挂载状态。
  useEffect(() => {
    setMountedDays(sheet.days[0]?.day != null ? new Set([sheet.days[0].day]) : new Set());
    setActiveStopByDay({});
  }, [planId, sheet.days.length]);

  const allItems = useMemo(() => sheet.days.flatMap((entry) => entry.items || []), [sheet.days]);
  const heroPhotos = useMemo(() => pickPhotoCandidates(allItems), [allItems]);
  const totalStops = useMemo(
    () => allItems.filter((item) => isMovableStop(item)).length || allItems.length,
    [allItems]
  );

  const registerChapterRef = useCallback((day, node) => {
    if (node) chapterRefs.current.set(day, node);
    else chapterRefs.current.delete(day);
  }, []);

  const registerBannerRef = useCallback((day, node) => {
    if (node) bannerRefs.current.set(day, node);
    else bannerRefs.current.delete(day);
  }, []);

  const registerStopRef = useCallback((day, stopNumber, node) => {
    const key = `${day}:${stopNumber}`;
    if (node) stopRefs.current.set(key, { day, stopNumber, node });
    else stopRefs.current.delete(key);
  }, []);

  const handleSelectStop = useCallback((day, stopNumber) => {
    setActiveStopByDay((current) =>
      current[day] === stopNumber ? current : { ...current, [day]: stopNumber }
    );
  }, []);

  // 按需挂载进入视口附近的每日路线图，避免长行程初次打开时并发拉取全部地图。
  useEffect(() => {
    if (typeof IntersectionObserver !== "function") {
      setMountedDays(new Set(sheet.days.map(({ day }) => day)));
      return undefined;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        const newlyVisible = [];
        for (const entry of entries) {
          if (entry.isIntersecting) {
            const day = Number(entry.target.dataset.day);
            if (Number.isInteger(day)) newlyVisible.push(day);
          }
        }
        if (newlyVisible.length) {
          setMountedDays((prev) => {
            if (newlyVisible.every((day) => prev.has(day))) return prev;
            const next = new Set(prev);
            newlyVisible.forEach((day) => next.add(day));
            return next;
          });
        }
      },
      { rootMargin: "320px 0px 320px 0px", threshold: 0.01 }
    );
    chapterRefs.current.forEach((node) => observer.observe(node));
    return () => observer.disconnect();
  }, [sheet.days]);

  // 滚动触发内容渐进浮现动画（Scroll-driven Reveal）。
  useEffect(() => {
    const root = rootRef.current;
    if (!root) return undefined;
    const targets = [...root.querySelectorAll("[data-reveal]")];
    if (typeof IntersectionObserver !== "function") {
      targets.forEach((el) => el.setAttribute("data-reveal", "visible"));
      return undefined;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            entry.target.setAttribute("data-reveal", "visible");
            observer.unobserve(entry.target);
          }
        }
      },
      { rootMargin: "0px 0px -8% 0px", threshold: 0.06 }
    );
    targets.forEach((el) => observer.observe(el));
    return () => observer.disconnect();
  }, [sheet.days, planId]);

  // 驱动视差变量、全页阅读进度、悬浮天数导航高亮及当前卡片对应的地图打卡点同步。
  useEffect(() => {
    let rafId = 0;

    const updateOnScroll = () => {
      rafId = 0;
      const vh = window.innerHeight || 800;
      const scrollY = window.scrollY || window.pageYOffset || 0;
      const maxScroll = Math.max(1, document.documentElement.scrollHeight - vh);
      setScrollProgress(clamp01(scrollY / maxScroll));

      // 更新首屏 Hero 视差与缩放进度
      const heroEl = heroRef.current;
      if (heroEl) {
        const heroHeight = heroEl.offsetHeight || vh;
        const heroP = computeHeroProgress(scrollY, heroHeight);
        heroEl.style.setProperty("--hero-p", heroP.toFixed(4));
        setPastHero(scrollY > heroHeight * 0.58);
      }

      // 更新各日章节转场横幅的视差缩放进度
      bannerRefs.current.forEach((bannerEl) => {
        const rect = bannerEl.getBoundingClientRect();
        const progress = computeSectionProgress(rect.top, rect.height, vh);
        bannerEl.style.setProperty("--chapter-p", progress.toFixed(4));
      });

      // 判定当前处于阅读基准线的章节（总览 / 第 N 天 / 行囊与预算）
      const sectionEntries = [];
      if (overviewRef.current) {
        sectionEntries.push({ id: "overview", top: overviewRef.current.getBoundingClientRect().top });
      }
      for (const { day } of sheet.days) {
        const el = chapterRefs.current.get(day);
        if (el) sectionEntries.push({ id: `day-${day}`, top: el.getBoundingClientRect().top });
      }
      if (epilogueRef.current) {
        sectionEntries.push({ id: "epilogue", top: epilogueRef.current.getBoundingClientRect().top });
      }
      const nextSection = pickActiveAnchor(sectionEntries, vh * 0.34);
      if (nextSection) setActiveSection(nextSection);

      // 针对屏幕可见的每一天，计算当前滚入阅读焦点的行程卡片以联动左侧固定地图高亮
      const stopsByDay = new Map();
      stopRefs.current.forEach(({ day, stopNumber, node }) => {
        const rect = node.getBoundingClientRect();
        if (rect.bottom < -vh || rect.top > vh * 2) return;
        const list = stopsByDay.get(day) || [];
        list.push({ id: stopNumber, top: rect.top });
        stopsByDay.set(day, list);
      });

      if (stopsByDay.size > 0) {
        setActiveStopByDay((prev) => {
          let changed = false;
          const next = { ...prev };
          stopsByDay.forEach((list, day) => {
            list.sort((a, b) => a.id - b.id);
            const activeNum = pickActiveAnchor(list, vh * 0.44);
            if (activeNum && next[day] !== activeNum) {
              next[day] = activeNum;
              changed = true;
            }
          });
          return changed ? next : prev;
        });
      }
    };

    const schedule = () => {
      if (!rafId) rafId = window.requestAnimationFrame(updateOnScroll);
    };

    updateOnScroll();
    window.addEventListener("scroll", schedule, { passive: true });
    window.addEventListener("resize", schedule, { passive: true });
    return () => {
      if (rafId) window.cancelAnimationFrame(rafId);
      window.removeEventListener("scroll", schedule);
      window.removeEventListener("resize", schedule);
    };
  }, [sheet.days]);

  function scrollToElement(element, targetSection, ensureDay = null) {
    if (ensureDay != null) {
      setMountedDays((prev) => (prev.has(ensureDay) ? prev : new Set([...prev, ensureDay])));
    }
    if (targetSection) setActiveSection(targetSection);
    element?.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function jumpToDay(day) {
    const el = chapterRefs.current.get(day) || document.getElementById(`sheet-day-${day}`);
    scrollToElement(el, `day-${day}`, day);
  }

  const activeDayNumber = activeSection.startsWith("day-") ? Number(activeSection.slice(4)) : null;
  const activeDayDate = activeDayNumber ? formatRoadbookDate(sheet.dates[0], activeDayNumber) : "";
  const activeBarLabel = activeDayNumber
    ? `第 ${activeDayNumber} 天 · ${activeDayDate}`
    : activeSection === "epilogue"
      ? "行囊与预算"
      : "旅程总览";
  const hotels = sheet.hotels ?? (sheet.hotel ? [sheet.hotel] : []);

  return (
    <div ref={rootRef} className="roadbook-scrolly guided-sheet">
      {/* 顶部细线阅读进度条 */}
      <div className="scrolly-top-progress" aria-hidden="true">
        <span style={{ transform: `scaleX(${scrollProgress})` }} />
      </div>

      {/* 顶部毛玻璃浮动控制栏 */}
      <div className={`scrolly-topbar${pastHero ? " is-solid" : ""}`}>
        <div className="scrolly-topbar-left">
          <Link className="scrolly-glass-btn" to={`/plans/${encodeURIComponent(planId)}/review`}>
            <ArrowLeft size={14} aria-hidden="true" />
            <span>返回审阅路线</span>
          </Link>
          {pastHero && (
            <span className="scrolly-topbar-chapter" aria-live="polite">
              <strong>{sheet.title}</strong>
              <ChevronRight size={13} aria-hidden="true" />
              <span>{activeBarLabel}</span>
            </span>
          )}
        </div>
        <div className="scrolly-topbar-actions">
          {onToggleImmersive && (
            <button
              type="button"
              className="scrolly-glass-btn scrolly-immersive-toggle"
              onClick={onToggleImmersive}
              aria-pressed={immersive}
            >
              {immersive ? <Minimize2 size={14} aria-hidden="true" /> : <Maximize2 size={14} aria-hidden="true" />}
              <span>{immersive ? "显示侧栏" : "沉浸全屏"}</span>
            </button>
          )}
          <button type="button" className="scrolly-glass-btn" onClick={() => window.print()}>
            <Printer size={14} aria-hidden="true" />
            <span>打印 / 保存为 PDF</span>
          </button>
        </div>
      </div>

      {/* 悬浮时间轴天数进度指示器（桌面端右侧悬浮，移动端底部胶囊） */}
      {sheet.days.length > 0 && (
        <nav className="scrolly-progress-nav sheet-day-nav" aria-label="选择行程日期">
          <div className="scrolly-progress-rail" aria-hidden="true">
            <span style={{ transform: `scaleY(${scrollProgress})` }} />
          </div>
          <button
            type="button"
            className="scrolly-nav-node"
            aria-pressed={activeSection === "overview"}
            onClick={() => scrollToElement(overviewRef.current, "overview")}
          >
            <span className="scrolly-nav-dot" aria-hidden="true" />
            <span className="scrolly-nav-label">总览</span>
          </button>
          {sheet.days.map(({ day, items }) => {
            const isCurrent = activeSection === `day-${day}`;
            const currentStop = activeStopByDay[day] || 1;
            return (
              <button
                key={day}
                type="button"
                className="scrolly-nav-node"
                aria-pressed={isCurrent}
                aria-controls={`sheet-day-${day}`}
                onClick={() => jumpToDay(day)}
              >
                <span className="scrolly-nav-dot" aria-hidden="true" />
                <span className="scrolly-nav-label">第 {day} 天</span>
                {isCurrent && items.length > 0 && (
                  <small className="scrolly-nav-sub">
                    {Math.min(currentStop, items.length)}/{items.length}
                  </small>
                )}
              </button>
            );
          })}
          <button
            type="button"
            className="scrolly-nav-node"
            aria-pressed={activeSection === "epilogue"}
            onClick={() => scrollToElement(epilogueRef.current, "epilogue")}
          >
            <span className="scrolly-nav-dot" aria-hidden="true" />
            <span className="scrolly-nav-label">预算</span>
          </button>
        </nav>
      )}

      {/* ==================== ACT 0 · 全幅视差摄影封面 ==================== */}
      <header ref={heroRef} className="scrolly-hero guided-header">
        <ParallaxPhotoBackdrop candidates={heroPhotos} wash={DAY_PALETTES[0].wash} className="is-hero" />
        <div className="scrolly-hero-inner">
          <span className="scrolly-hero-kicker">ROADBOOK · 专属沉浸路书</span>
          <h1 className="scrolly-hero-title">{sheet.title} · 路书</h1>
          <p className="scrolly-hero-lead">
            {sheet.destination ? `循着地图与时间轴，展开一场 ${sheet.destination} ` : "循着地图与时间轴，展开一场 "}
            {sheet.days.length} 日深度漫游。
          </p>

          <div className="scrolly-hero-glass-strip guided-head-meta">
            <div className="scrolly-hero-metric">
              <CalendarDays size={15} aria-hidden="true" />
              <div>
                <small>旅程日期</small>
                <span>{sheet.dates.join(" 至 ")}</span>
              </div>
            </div>
            <div className="scrolly-hero-metric">
              <Compass size={15} aria-hidden="true" />
              <div>
                <small>行程篇幅</small>
                <span>
                  {sheet.days.length} 天 · {totalStops} 站
                </span>
              </div>
            </div>
            <div className="scrolly-hero-metric">
              <Users size={15} aria-hidden="true" />
              <div>
                <small>同行人数</small>
                <span>{sheet.travelers} 人</span>
              </div>
            </div>
            <div className="scrolly-hero-metric">
              <WalletCards size={15} aria-hidden="true" />
              <div>
                <small>已知费用</small>
                <span>¥{sheet.budget.estimated_total}</span>
              </div>
            </div>
          </div>

          <button
            type="button"
            className="scrolly-scroll-cue"
            onClick={() => scrollToElement(overviewRef.current, "overview")}
          >
            <span>向下滚动，步入旅程</span>
            <ArrowDown size={16} aria-hidden="true" />
          </button>
        </div>
      </header>

      {error && (
        <div className="scrolly-inline-alert">
          <LoadError error={error} onRetry={onRetryLoad} />
        </div>
      )}

      {/* ==================== ACT 1 · 旅程总览图集 ==================== */}
      <section ref={overviewRef} id="roadbook-overview" className="scrolly-section scrolly-overview-section">
        <div className="scrolly-container">
          <div className="scrolly-section-head" data-reveal>
            <span className="editorial-kicker">PROLOGUE · 全程动线图集</span>
            <h2>旅程总览</h2>
            <p className="scrolly-section-lead">
              在展开逐日章节之前，先从全景视角鸟瞰整趟旅程的地理脉络与每日主题。点击地图数字或下方按钮即可直达对应天次。
            </p>
          </div>
          <div className="scrolly-glass-panel" data-reveal>
            <RoadbookOverview
              api={api}
              planId={planId}
              sheet={sheet}
              summaries={summaries}
              summaryState={summaryState}
              onRetrySummary={onRetrySummary}
              onDay={jumpToDay}
            />
          </div>
        </div>
      </section>

      {/* ==================== ACT 2 · 逐日滚动叙事章节 ==================== */}
      <div className="scrolly-chapters-stack">
        {sheet.days.map(({ day, items }, dayIndex) => (
          <ScrollyDayChapter
            key={day}
            api={api}
            planId={planId}
            title={sheet.title}
            day={day}
            dayIndex={dayIndex}
            items={items}
            routes={sheet.routes || []}
            date={formatRoadbookDate(sheet.dates[0], day)}
            summary={summaries?.[day]}
            mapMounted={mountedDays.has(day)}
            activeStop={activeStopByDay[day] || 1}
            onSelectStop={handleSelectStop}
            registerBannerRef={registerBannerRef}
            registerChapterRef={registerChapterRef}
            registerStopRef={registerStopRef}
          />
        ))}
      </div>

      {/* ==================== ACT 3 · 行囊、交通住宿与预算账本 ==================== */}
      <section ref={epilogueRef} id="roadbook-epilogue" className="scrolly-section scrolly-epilogue-section">
        <div className="scrolly-container">
          <div className="scrolly-section-head" data-reveal>
            <span className="editorial-kicker">EPILOGUE · 行囊清单与账本</span>
            <h2>交通住宿与预算记录</h2>
            <p className="scrolly-section-lead">出行关键凭证与实际支出随手核对，让每一次预订都有据可循。</p>
          </div>

          <div className="scrolly-epilogue-grid">
            <section className="scrolly-glass-panel scrolly-epilogue-card" data-reveal>
              <div className="scrolly-card-title-row">
                <TrainFront size={18} aria-hidden="true" />
                <h2>交通与住宿</h2>
              </div>
              <div className="scrolly-ticket-list">
                <div className="scrolly-ticket-row">
                  <span className="scrolly-ticket-tag">去程</span>
                  <p>
                    去程：{transportLabels[sheet.transport.outbound.kind] || sheet.transport.outbound.kind}{" "}
                    {sheet.transport.outbound.date} {sheet.transport.outbound.depart_time} 至{" "}
                    {sheet.transport.outbound.arrive_time}
                  </p>
                </div>
                <div className="scrolly-ticket-row">
                  <span className="scrolly-ticket-tag">返程</span>
                  <p>
                    返程：{transportLabels[sheet.transport.return.kind] || sheet.transport.return.kind}{" "}
                    {sheet.transport.return.date} {sheet.transport.return.depart_time} 至{" "}
                    {sheet.transport.return.arrive_time}
                  </p>
                </div>
                {hotels.map((hotel) => (
                  <div className="scrolly-ticket-row" key={hotel.id}>
                    <span className="scrolly-ticket-tag is-hotel">
                      <BedDouble size={12} aria-hidden="true" /> 住宿
                    </span>
                    <p>
                      酒店：{hotel.name} {hotel.location}
                      {hotel.nights > 0 && ` · ${hotel.nights} 晚`}
                    </p>
                  </div>
                ))}
                {!hotels.length && <p className="guided-note">一日行程，无住宿</p>}
              </div>
              <p className="guided-note">未知价格不计入合计；已购项目按记录的实际支付价格计算。</p>
            </section>

            <section className="scrolly-glass-panel scrolly-epilogue-card" data-reveal>
              <div className="scrolly-card-title-row">
                <WalletCards size={18} aria-hidden="true" />
                <h2>购买记录与预算</h2>
              </div>
              <div className="scrolly-budget-overview sheet-budget-summary">
                <div className="scrolly-budget-stat">
                  <small>已付金额</small>
                  <strong>
                    ¥<data value={sheet.budget.paid_total}>{sheet.budget.paid_total}</data>
                  </strong>
                </div>
                <div className="scrolly-budget-stat">
                  <small>已知费用合计</small>
                  <strong>
                    ¥<data value={sheet.budget.estimated_total}>{sheet.budget.estimated_total}</data>
                  </strong>
                </div>
                <div className="scrolly-budget-stat">
                  <small>{Number(sheet.budget_limit) > 0 ? `总预算 ¥${sheet.budget_limit} · 预计结余` : "预算上限"}</small>
                  <strong>
                    {Number(sheet.budget_limit) > 0 ? (
                      <>
                        ¥<data value={sheet.budget.remaining}>{sheet.budget.remaining}</data>
                      </>
                    ) : (
                      "总预算待定"
                    )}
                  </strong>
                </div>
              </div>
              <p className="guided-note">以上为当前行程的费用总览，不含尚未确定报价的项目。</p>
            </section>
          </div>
        </div>
      </section>
    </div>
  );
}
