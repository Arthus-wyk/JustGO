import React, { useEffect, useRef, useState } from "react";
import { Link, Navigate, Route, Routes, useLocation, useNavigate, useParams } from "react-router-dom";
import {
  Activity,
  ArrowLeft,
  ArrowRight,
  CalendarDays,
  ChevronRight,
  Compass,
  Menu,
  Plus,
  Sparkles,
  Trash2,
  Users,
  WalletCards,
  X,
} from "lucide-react";
import RuntimeLogs from "./RuntimeLogs";
import { NewTripForm, PlanningPage, SheetPage } from "./GuidedPlanner";
import ReviewPage from "./ReviewPage";
import { api, refreshAfterCommit } from "./api";
import { ConfirmDialog, LoadError } from "./planningUi";

const STAGE_META = {
  requirements: { label: "待选交通", cta: "选择往返交通", suffix: "/planning" },
  candidates: { label: "待选交通", cta: "选择往返交通", suffix: "/planning" },
  activities: { label: "待填攻略", cta: "粘贴攻略生成", suffix: "/planning" },
  review: { label: "路线审阅中", cta: "继续审阅路线", suffix: "/review" },
  confirmed: { label: "已出路书", cta: "打开专属路书", suffix: "/sheet" },
};

function planStage(plan) {
  return plan?.stage || plan?.planning?.stage || "requirements";
}

function planEntryPath(plan) {
  const stage = planStage(plan);
  const meta = STAGE_META[stage] || STAGE_META.requirements;
  return `/plans/${encodeURIComponent(plan.plan_id)}${meta.suffix}`;
}

function planDateRange(plan) {
  if (plan.start_date && plan.end_date) return `${plan.start_date} 至 ${plan.end_date}`;
  if (plan.start_date) return plan.start_date;
  if (typeof plan.dates === "string" && plan.dates.trim()) return plan.dates.replace(" to ", " 至 ");
  return "";
}

function cardToneIndex(id = "") {
  let hash = 0;
  for (let i = 0; i < id.length; i += 1) hash = (hash * 31 + id.charCodeAt(i)) % 4;
  return hash;
}

function formatBudget(budget) {
  const amount = Number(budget);
  if (!Number.isFinite(amount) || amount <= 0) return "预算待定";
  return `¥${amount.toLocaleString("zh-CN")}`;
}

function usePlans() {
  const [plans, setPlans] = useState([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const refresh = async () => {
    setLoading(true);
    setError("");
    try {
      const data = await api("/api/plans");
      setPlans(data.plans || []);
    } catch (cause) {
      setError(cause.message);
      throw cause;
    } finally {
      setLoading(false);
    }
  };
  useEffect(() => {
    refresh().catch(() => {});
  }, []);
  return { plans, refresh, error, loading };
}

function ScopedPage({ component: Component, ...props }) {
  const { planId } = useParams();
  return <Component key={planId} {...props} />;
}

function App() {
  const { plans, refresh, error, loading } = usePlans();
  const location = useLocation();
  const isRoadbookRoute = /^\/plans\/[^/]+\/sheet\/?$/.test(location.pathname);
  const [roadbookImmersive, setRoadbookImmersive] = useState(false);

  // 离开路书页面时自动恢复侧边栏显示。
  useEffect(() => {
    if (!isRoadbookRoute) setRoadbookImmersive(false);
  }, [isRoadbookRoute]);

  return (
    <div className={`app-shell${isRoadbookRoute ? " is-roadbook-mode" : ""}${roadbookImmersive ? " is-immersive" : ""}`}>
      <Sidebar plans={plans} error={error} loading={loading} refresh={refresh} />
      <main className={`main-area${isRoadbookRoute ? " is-roadbook-mode" : ""}`}>
        <Routes>
          <Route path="/logs" element={<RuntimeLogs api={api} />} />
          <Route path="/" element={<WorkspacePage plans={plans} />} />
          <Route path="/plans/new" element={<NewTripForm api={api} refreshPlans={refresh} />} />
          <Route path="/plans/:planId/planning" element={<ScopedPage component={PlanningPage} api={api} refreshPlans={refresh} />} />
          <Route path="/plans/:planId/review" element={<ScopedPage component={ReviewPage} api={api} refreshPlans={refresh} />} />
          <Route
            path="/plans/:planId/sheet"
            element={
              <ScopedPage
                component={SheetPage}
                api={api}
                immersive={roadbookImmersive}
                onToggleImmersive={() => setRoadbookImmersive((value) => !value)}
              />
            }
          />
          <Route path="/plans/:planId" element={<ScopedPage component={PlanDetailPage} plans={plans} refreshPlans={refresh} />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </main>
    </div>
  );
}

function Sidebar({ plans, error, loading, refresh }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [deleting, setDeleting] = useState("");
  const [pendingDelete, setPendingDelete] = useState(null);
  const [deleteError, setDeleteError] = useState("");
  const navigate = useNavigate();
  const location = useLocation();
  const toggle = useRef(null);
  useEffect(() => {
    setMenuOpen(false);
  }, [location.key]);

  function closeMenu() {
    setMenuOpen(false);
    toggle.current?.focus();
  }

  async function confirmRemovePlan() {
    if (!pendingDelete || deleting) return;
    const plan = pendingDelete;
    setDeleting(plan.plan_id);
    setDeleteError("");
    try {
      await api(`/api/plans/${encodeURIComponent(plan.plan_id)}`, { method: "DELETE" });
      setPendingDelete(null);
      const planPath = `/plans/${encodeURIComponent(plan.plan_id)}`;
      if (location.pathname === planPath || location.pathname.startsWith(`${planPath}/`)) navigate("/");
      await refreshAfterCommit(refresh, setDeleteError);
    } catch (cause) {
      setDeleteError(cause.message);
      setPendingDelete(null);
    } finally {
      setDeleting("");
    }
  }

  return (
    <aside
      className="sidebar"
      onKeyDown={(event) => {
        if (event.key === "Escape" && menuOpen) closeMenu();
      }}
    >
      {pendingDelete && (
        <ConfirmDialog
          title="删除行程"
          message={`确定删除「${pendingDelete.title || `${pendingDelete.destination} 行程`}」吗？删除后无法恢复。`}
          confirmLabel={deleting ? "正在删除…" : "确认删除"}
          danger
          busy={Boolean(deleting)}
          onCancel={() => setPendingDelete(null)}
          onConfirm={confirmRemovePlan}
        />
      )}
      <div className="sidebar-top">
        <Link className="brand" to="/">
          <span className="brand-mark" aria-hidden="true">
            <Compass size={17} />
          </span>
          <span className="brand-copy">
            <span className="brand-name">Travel Studio</span>
            <span className="brand-sub">旅行手账与路线志</span>
          </span>
        </Link>
        <button
          ref={toggle}
          type="button"
          className="sidebar-toggle secondary-button"
          aria-controls="sidebar-body"
          aria-expanded={menuOpen}
          onClick={() => setMenuOpen((open) => !open)}
        >
          {menuOpen ? <X size={16} aria-hidden="true" /> : <Menu size={16} aria-hidden="true" />} 导航
        </button>
      </div>
      <div id="sidebar-body" className={`sidebar-body${menuOpen ? " is-open" : ""}`}>
        <nav aria-label="工作区">
          <Link className="new-chat" to="/plans/new" aria-current={location.pathname === "/plans/new" ? "page" : undefined}>
            <Plus size={16} aria-hidden="true" /> 新建行程
          </Link>
        </nav>
        <div className="side-section-title">我的行程</div>
        <nav className="plan-nav" aria-label="我的行程">
          {loading && <p role="status">正在读取行程…</p>}
          {error && <LoadError error={error} onRetry={() => refresh().catch(() => {})} />}
          {deleteError && (
            <p role="alert" className="delete-plan-error">
              {deleteError}
            </p>
          )}
          {plans.map((plan) => {
            const basePath = `/plans/${encodeURIComponent(plan.plan_id)}`;
            const entryPath = planEntryPath(plan);
            const current = location.pathname === entryPath
              ? "page"
              : location.pathname === basePath || location.pathname.startsWith(`${basePath}/`)
                ? "location"
                : undefined;
            const stageInfo = STAGE_META[planStage(plan)] || STAGE_META.requirements;
            const title = plan.title || `${plan.destination} 行程`;
            return (
              <div key={plan.plan_id} className="plan-nav-group">
                <div className="plan-nav-row">
                  <Link to={entryPath} className="plan-link" aria-current={current}>
                    <CalendarDays size={15} aria-hidden="true" />
                    <span className="plan-link-meta">
                      <span className="plan-link-title">{title}</span>
                      <span className="plan-link-stage">{stageInfo.label}</span>
                    </span>
                  </Link>
                  <button
                    type="button"
                    className="delete-plan"
                    aria-label={`删除${title}`}
                    title="删除行程"
                    disabled={Boolean(deleting)}
                    onClick={() => setPendingDelete(plan)}
                  >
                    <Trash2 size={14} />
                  </button>
                </div>
              </div>
            );
          })}
          {!loading && !error && !plans.length && (
            <div className="empty-side">还没有行程，点击上方按钮或体验示例开启第一趟旅程。</div>
          )}
        </nav>
        <div className="sidebar-footer">
          <Link
            className="sidebar-utility-link"
            to="/logs"
            aria-current={location.pathname === "/logs" ? "page" : undefined}
          >
            <Activity size={14} aria-hidden="true" />
            <span>开发者工具 · 运行日志</span>
          </Link>
        </div>
      </div>
    </aside>
  );
}

function WorkspacePage({ plans }) {
  return (
    <div className="welcome-page">
      <header className="workspace-cover">
        <span className="editorial-kicker">TRAVEL STUDIO · EDITORIAL PLANNER</span>
        <h1>{plans.length ? "你的旅行手账与路线志" : "把零散攻略，编成一本可出发的路书"}</h1>
        <p className="workspace-cover-lead">
          {plans.length
            ? "点击任意旅程直达当前进度，或新建一趟行程继续整理路线与路书。"
            : "粘贴小红书攻略文字或上传截图，自动核对地图地点、编排每日时间轴，一键导出可打印的精致路书。"}
        </p>
        <div className="workspace-cover-actions">
          <Link className="primary-button" to="/plans/new">
            <Plus size={17} aria-hidden="true" /> 新建行程
          </Link>
          <Link className="secondary-button" to="/plans/new?preset=hangzhou">
            <Sparkles size={16} aria-hidden="true" /> 体验示例：杭州 3 日漫游
          </Link>
        </div>
        <div className="workspace-steps" aria-label="使用步骤">
          <div className="workspace-step">
            <span className="workspace-step-num">STEP 01</span>
            <strong>填写目的地与日期</strong>
            <span>只需 4 项核心信息，5 秒开启计划并选好往返交通。</span>
          </div>
          <div className="workspace-step">
            <span className="workspace-step-num">STEP 02</span>
            <strong>粘贴攻略或上传截图</strong>
            <span>没有现成攻略也没关系，支持一键填入示例快速体验。</span>
          </div>
          <div className="workspace-step">
            <span className="workspace-step-num">STEP 03</span>
            <strong>边看地图边调路线</strong>
            <span>自由拖拽顺路重排、问路线助手，定稿即得杂志风路书。</span>
          </div>
        </div>
      </header>

      {plans.length > 0 && (
        <section className="workspace-trips" aria-labelledby="workspace-trips-title">
          <div className="workspace-trips-head">
            <h2 id="workspace-trips-title">我的行程</h2>
            <span className="workspace-trips-count">{plans.length} 份旅行手账</span>
          </div>
          <ul className="workspace-trip-grid">
            {plans.map((plan) => {
              const stage = planStage(plan);
              const meta = STAGE_META[stage] || STAGE_META.requirements;
              const dateRange = planDateRange(plan);
              const tone = cardToneIndex(plan.plan_id);
              const title = plan.title || `${plan.destination} 行程`;
              return (
                <li key={plan.plan_id} className="trip-card-item">
                  <Link className="trip-card" to={planEntryPath(plan)}>
                    <div className={`trip-card-banner tone-${tone}`}>
                      <span className="trip-card-monogram">{plan.destination || "旅程"}</span>
                      <span className={`trip-stage-badge ${stage === "confirmed" ? "is-confirmed" : ""}`}>
                        {meta.label}
                      </span>
                    </div>
                    <div className="trip-card-body">
                      <strong>{title}</strong>
                      <div className="trip-card-meta">
                        {dateRange && (
                          <span>
                            <CalendarDays size={13} aria-hidden="true" />
                            <time>{dateRange}</time>
                          </span>
                        )}
                        {plan.travelers > 0 && (
                          <span>
                            <Users size={13} aria-hidden="true" />
                            {plan.travelers} 人
                          </span>
                        )}
                        <span>
                          <WalletCards size={13} aria-hidden="true" />
                          {formatBudget(plan.budget)}
                        </span>
                      </div>
                      <span className="trip-card-cta">
                        <span>{meta.cta}</span>
                        <ArrowRight size={14} aria-hidden="true" />
                      </span>
                    </div>
                  </Link>
                </li>
              );
            })}
          </ul>
        </section>
      )}
    </div>
  );
}

function PlanDetailPage() {
  const { planId } = useParams();
  const [plan, setPlan] = useState(null);
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setPlan(null);
    setError("");
    api(`/api/plans/${encodeURIComponent(planId)}`, { signal: controller.signal })
      .then((data) => setPlan(data.plan))
      .catch((cause) => {
        if (!controller.signal.aborted) setError(cause.message);
      });
    return () => controller.abort();
  }, [planId, revision]);

  if (!plan) return error ? <LoadError error={error} onRetry={() => setRevision((x) => x + 1)} /> : <Loading />;

  const stage = planStage(plan);
  const meta = STAGE_META[stage] || STAGE_META.requirements;
  return (
    <div className="detail-page">
      <PageHeader
        title={plan.title || `${plan.destination} 行程`}
        backHref="/"
        action={
          <div className="guided-actions">
            <Link className="primary-button" to={planEntryPath(plan)}>
              {meta.cta}
            </Link>
            {stage === "confirmed" && (
              <Link className="secondary-button" to={`/plans/${encodeURIComponent(planId)}/review`}>
                调整路线
              </Link>
            )}
          </div>
        }
      />
      {error && <LoadError error={error} onRetry={() => setRevision((x) => x + 1)} />}
      <div className="plan-overview">
        <p>
          {plan.destination} · {plan.travelers} 人
        </p>
        <span>
          <CalendarDays size={15} aria-hidden="true" />
          {plan.start_date} 至 {plan.end_date}
        </span>
        <span>
          <WalletCards size={15} aria-hidden="true" />
          {formatBudget(plan.budget)}
        </span>
      </div>
      <div className="detail-grid">
        <section className="detail-card">
          <h2>行程安排</h2>
          {(plan.itinerary || []).length ? (
            <ItineraryTimeline itinerary={plan.itinerary} routes={plan.routes || []} />
          ) : (
            <EmptyState text="还没有具体安排，点击上方按钮继续整理攻略并生成路线。" />
          )}
        </section>
        <aside className="detail-card detail-aside">
          <h2>当前状态</h2>
          <p>{meta.label}</p>
          {(plan.recommendations || []).length > 0 && (
            <>
              <h2 className="section-gap">推荐地点</h2>
              {plan.recommendations.map((item) => (
                <div className="recommendation-row" key={item.recommendation_id}>
                  <strong>{item.name}</strong>
                  <span>
                    {item.category} · {item.priority}
                  </span>
                </div>
              ))}
            </>
          )}
        </aside>
      </div>
    </div>
  );
}

function minutesFromTime(value) {
  if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(value || "")) return null;
  const [hour, minute] = value.split(":").map(Number);
  return hour * 60 + minute;
}

function ItineraryTimeline({ itinerary, routes = [] }) {
  const byDay = itinerary.reduce((groups, item) => {
    (groups[item.day] ||= []).push(item);
    return groups;
  }, {});
  return (
    <div className="day-timelines">
      {Object.entries(byDay)
        .sort(([a], [b]) => Number(a) - Number(b))
        .map(([day, rawItems]) => {
          const items = [...rawItems].sort(
            (a, b) => (minutesFromTime(a.time_of_day) ?? 1440) - (minutesFromTime(b.time_of_day) ?? 1440)
          );
          return (
            <details className="day-timeline" key={day} open={Number(day) === 1 || undefined}>
              <summary className="day-heading">
                <strong>第 {day} 天</strong>
                <small>{items.length} 个安排</small>
                <ChevronRight size={16} aria-hidden="true" />
              </summary>
              {items.map((item, index) => {
                const currentStart = minutesFromTime(item.time_of_day);
                const previous = items[index - 1];
                const previousStart = previous && minutesFromTime(previous.time_of_day);
                const previousEnd =
                  previousStart != null && previous.duration_minutes ? previousStart + previous.duration_minutes : null;
                const connectionMinutes = currentStart != null && previousEnd != null ? currentStart - previousEnd : null;
                const nextItem = items[index + 1];
                const route =
                  nextItem &&
                  routes.find(
                    (candidate) =>
                      candidate.origin_item_id === item.item_id && candidate.destination_item_id === nextItem.item_id
                  );
                const routeDistance =
                  route?.localized_values?.distance?.text ||
                  (route?.distance_meters != null ? `${(route.distance_meters / 1000).toFixed(1)} 公里` : null);
                const routeDuration = route?.localized_values?.duration?.text || route?.duration || null;
                const routeSummary = route ? [routeDistance, routeDuration].filter(Boolean).join(" · ") : null;
                return (
                  <React.Fragment key={item.item_id}>
                    <article className="itinerary-row timeline-activity">
                      <strong>{item.time_of_day || "待定"}</strong>
                      <div>
                        <h3>{item.title}</h3>
                        <p>{item.location}</p>
                        <small>{item.duration_minutes ? `游玩 ${item.duration_minutes} 分钟` : "时长待确认"}</small>
                      </div>
                      <span>{item.estimated_cost > 0 ? `¥${item.estimated_cost}` : "—"}</span>
                    </article>
                    {index < items.length - 1 && (
                      <div className="route-connector">
                        <span className="route-line" />
                        <div>
                          <strong>
                            {item.location} → {nextItem.location}
                          </strong>
                          <p>
                            {routeSummary
                              ? `交通：${routeSummary}`
                              : connectionMinutes != null && connectionMinutes >= 0
                                ? `间隔 ${connectionMinutes} 分钟`
                                : "交通时间待查询"}
                          </p>
                        </div>
                      </div>
                    )}
                  </React.Fragment>
                );
              })}
            </details>
          );
        })}
    </div>
  );
}

function PageHeader({ title, action, backHref }) {
  return (
    <header className="page-header">
      {backHref && (
        <Link to={backHref} className="back-link">
          <ArrowLeft size={15} /> 返回首页
        </Link>
      )}
      <h1>{title}</h1>
      {action}
    </header>
  );
}

function EmptyState({ text }) {
  return <div className="empty-state">{text}</div>;
}

function Loading() {
  return <div className="loading">正在加载…</div>;
}

export default App;
