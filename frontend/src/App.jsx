import React from "react";
import { useEffect, useRef, useState } from "react";
import { Link, Navigate, Route, Routes, useLocation, useNavigate, useParams } from "react-router-dom";
import { Activity, ArrowLeft, CalendarDays, ChevronRight, Compass, Menu, Plus, Trash2, WalletCards, X } from "lucide-react";
import RuntimeLogs from "./RuntimeLogs";
import { NewTripForm, PlanningPage, SheetPage } from "./GuidedPlanner";
import ReviewPage from "./ReviewPage";
import { api, refreshAfterCommit } from "./api";
import { LoadError } from "./planningUi";

function usePlans() {
  const [plans, setPlans] = useState([]);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const refresh = async () => {
    setLoading(true); setError("");
    try { const data = await api("/api/plans"); setPlans(data.plans || []); }
    catch (cause) { setError(cause.message); throw cause; }
    finally { setLoading(false); }
  };
  useEffect(() => { refresh().catch(() => {}); }, []);
  return { plans, refresh, error, loading };
}
function ScopedPage({ component: Component, ...props }) {
  const { planId } = useParams();
  return <Component key={planId} {...props} />;
}

function App() {
  const { plans, refresh, error, loading } = usePlans();
  return (
    <div className="app-shell">
      <Sidebar plans={plans} error={error} loading={loading} refresh={refresh} />
      <main className="main-area">
        <Routes>
          <Route path="/logs" element={<RuntimeLogs api={api} />} />
          <Route path="/" element={<WorkspacePage plans={plans} />} />
          <Route path="/plans/new" element={<NewTripForm api={api} refreshPlans={refresh} />} />
          <Route path="/plans/:planId/planning" element={<ScopedPage component={PlanningPage} api={api} refreshPlans={refresh} />} />
          <Route path="/plans/:planId/review" element={<ScopedPage component={ReviewPage} api={api} refreshPlans={refresh} />} />
          <Route path="/plans/:planId/sheet" element={<ScopedPage component={SheetPage} api={api} />} />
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
  const [deleteError, setDeleteError] = useState("");
  const navigate = useNavigate();
  const location = useLocation();
  const toggle = useRef(null);
  useEffect(() => { setMenuOpen(false); }, [location.key]);
  function closeMenu() {
    setMenuOpen(false);
    toggle.current?.focus();
  }
  async function removePlan(plan) {
    if (deleting || !window.confirm(`确定删除“${plan.title || `${plan.destination} 行程`}”吗？`)) return;
    setDeleting(plan.plan_id); setDeleteError("");
    try {
      await api(`/api/plans/${encodeURIComponent(plan.plan_id)}`, { method: "DELETE" });
      const planPath = `/plans/${encodeURIComponent(plan.plan_id)}`;
      if (location.pathname === planPath || location.pathname.startsWith(`${planPath}/`)) navigate("/");
      await refreshAfterCommit(refresh, setDeleteError);
    } catch (cause) { setDeleteError(cause.message); }
    finally { setDeleting(""); }
  }
  return (
    <aside className="sidebar" onKeyDown={event => {
      if (event.key === "Escape" && menuOpen) closeMenu();
    }}>
      <div className="sidebar-top">
        <Link className="brand" to="/"><Compass size={19} aria-hidden="true" /> Travel Studio</Link>
        <button ref={toggle} type="button" className="sidebar-toggle secondary-button" aria-controls="sidebar-body" aria-expanded={menuOpen} onClick={() => setMenuOpen(open => !open)}>
          {menuOpen ? <X size={16} aria-hidden="true" /> : <Menu size={16} aria-hidden="true" />} 导航
        </button>
      </div>
      <div id="sidebar-body" className={`sidebar-body${menuOpen ? " is-open" : ""}`}>
        <nav aria-label="工作区">
          <Link className="new-chat" to="/plans/new" aria-current={location.pathname === "/plans/new" ? "page" : undefined}><Plus size={17} aria-hidden="true" /> 新建行程</Link>
          <Link className="plan-link" to="/logs" aria-current={location.pathname === "/logs" ? "page" : undefined}><Activity size={16} aria-hidden="true" /><span>运行日志</span></Link>
        </nav>
        <div className="side-section-title">我的行程</div>
        <nav className="plan-nav" aria-label="我的行程">
          {loading && <p role="status">正在读取行程…</p>}
          {error && <LoadError error={error} onRetry={() => refresh().catch(() => {})} />}
          {deleteError && <p role="alert" className="delete-plan-error">{deleteError}</p>}
          {plans.map((plan) => {
            const path = `/plans/${encodeURIComponent(plan.plan_id)}`;
            const current = location.pathname === path ? "page" : location.pathname.startsWith(`${path}/`) ? "location" : undefined;
            return (
              <div key={plan.plan_id} className="plan-nav-group">
                <div className="plan-nav-row"><Link to={path} className="plan-link" aria-current={current}>
                  <CalendarDays size={16} aria-hidden="true" /><span>{plan.title || `${plan.destination} 行程`}</span>
                </Link><button type="button" className="delete-plan" aria-label={`删除${plan.title || `${plan.destination} 行程`}`} title="删除行程" disabled={Boolean(deleting)} onClick={() => removePlan(plan)}><Trash2 size={15} /></button></div>
              </div>
            );
          })}
          {!loading && !error && !plans.length && <div className="empty-side">还没有行程，先创建旅行计划。</div>}
        </nav>
      </div>
    </aside>
  );
}

function WorkspacePage({ plans }) {
  return <div className="welcome-page">
    <header className="workspace-cover">
      <h1>{plans.length ? "旅行工作区" : "从填写旅行需求开始"}</h1>
      {!plans.length && <p>选择交通和酒店，整理攻略与想去的地方，再生成可检查的行程单。</p>}
      <Link className="primary-button" to="/plans/new"><Plus size={18} aria-hidden="true" /> 新建行程</Link>
    </header>
    {plans.length > 0 && <section className="workspace-trips" aria-labelledby="workspace-trips-title">
      <h2 id="workspace-trips-title">我的行程</h2>
      <ul>{plans.map(plan => <li key={plan.plan_id}><Link to={`/plans/${encodeURIComponent(plan.plan_id)}`}>
        <CalendarDays size={18} aria-hidden="true" />
        <span><strong>{plan.title || `${plan.destination} 行程`}</strong>
          {plan.start_date && <small><time dateTime={plan.start_date}>{plan.start_date}</time>{plan.end_date && <> 至 <time dateTime={plan.end_date}>{plan.end_date}</time></>}</small>}</span>
        <ChevronRight size={16} aria-hidden="true" />
      </Link></li>)}</ul>
    </section>}
  </div>;
}

function PlanDetailPage({ plans, refreshPlans }) {
  const { planId } = useParams();
  const [plan, setPlan] = useState(null);
  const navigate = useNavigate();
  const [error, setError] = useState("");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController(); setPlan(null); setError("");
    api(`/api/plans/${encodeURIComponent(planId)}`, { signal: controller.signal }).then(data => setPlan(data.plan)).catch(cause => { if (!controller.signal.aborted) setError(cause.message); });
    return () => controller.abort();
  }, [planId, revision]);
  if (!plan) return error ? <LoadError error={error} onRetry={() => setRevision(x => x + 1)} /> : <Loading />;
  return <div className="detail-page"><PageHeader title={plan.title || `${plan.destination} 行程`} action={<div className="guided-actions"><Link className="primary-button" to={`/plans/${encodeURIComponent(planId)}/planning`}>规划向导</Link>{plan.planning?.stage === "confirmed" && <Link className="secondary-button" to={`/plans/${encodeURIComponent(planId)}/sheet`}>行程单</Link>}</div>} />
    {error && <LoadError error={error} onRetry={() => setRevision(x => x + 1)} />}<div className="plan-overview"><p>{plan.destination}，{plan.travelers} 人{plan.travel_style && `，${plan.travel_style}`}</p><span><CalendarDays size={16} aria-hidden="true" />{plan.start_date} 至 {plan.end_date}</span><span><WalletCards size={16} aria-hidden="true" />预算 {plan.budget} {plan.currency}</span></div>
    <div className="detail-grid"><section className="detail-card"><h2>行程安排</h2>{(plan.itinerary || []).length ? <ItineraryTimeline itinerary={plan.itinerary} routes={plan.routes || []} currency={plan.currency} /> : <EmptyState text="还没有具体安排，可以进入规划向导生成。" />}</section><aside className="detail-card detail-aside"><h2>旅行偏好</h2>{[...(plan.interests || []), ...(plan.constraints || [])].length ? <div className="tag-cloud">{[...(plan.interests || []), ...(plan.constraints || [])].map((item) => <span key={item}>{item}</span>)}</div> : <p className="aside-empty">还没有添加偏好。</p>}<h2 className="section-gap">推荐地点</h2>{(plan.recommendations || []).length ? (plan.recommendations || []).map((item) => <div className="recommendation-row" key={item.recommendation_id}><strong>{item.name}</strong><span>{item.category} · {item.priority}</span></div>) : <p className="aside-empty">规划时会在这里整理值得去的地点。</p>}</aside></div>
  </div>;
}

function minutesFromTime(value) {
  if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(value || "")) return null;
  const [hour, minute] = value.split(":").map(Number);
  return hour * 60 + minute;
}

function displayTime(minutes) {
  if (minutes == null) return "时间待确认";
  return `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
}

function ItineraryTimeline({ itinerary, routes = [], currency }) {
  const byDay = itinerary.reduce((groups, item) => {
    (groups[item.day] ||= []).push(item);
    return groups;
  }, {});
  return <div className="day-timelines">{Object.entries(byDay).sort(([a], [b]) => Number(a) - Number(b)).map(([day, rawItems]) => {
    const items = [...rawItems].sort((a, b) => (minutesFromTime(a.time_of_day) ?? 1440) - (minutesFromTime(b.time_of_day) ?? 1440));
    return <details className="day-timeline" key={day} open={Number(day) === 1 || undefined}><summary className="day-heading"><strong>第 {day} 天</strong><small>{items.length} 个安排</small><ChevronRight size={16} aria-hidden="true" /></summary>{items.map((item, index) => {
      const currentStart = minutesFromTime(item.time_of_day);
      const previous = items[index - 1];
      const previousStart = previous && minutesFromTime(previous.time_of_day);
      const previousEnd = previousStart != null && previous.duration_minutes ? previousStart + previous.duration_minutes : null;
      const connectionMinutes = currentStart != null && previousEnd != null ? currentStart - previousEnd : null;
      const nextItem = items[index + 1];
      const route = nextItem && routes.find((candidate) => candidate.origin_item_id === item.item_id && candidate.destination_item_id === nextItem.item_id);
      const routeDistance = route?.localized_values?.distance?.text || (route?.distance_meters != null ? `${(route.distance_meters / 1000).toFixed(1)} 公里` : null);
      const routeDuration = route?.localized_values?.duration?.text || route?.duration || null;
      const routeSummary = route ? [routeDistance, routeDuration].filter(Boolean).join(" · ") : null;
      return <React.Fragment key={item.item_id}><article className="itinerary-row timeline-activity"><strong>{item.time_of_day || "待定"}</strong><div><h3>{item.title}</h3><p>{item.location}</p><small>{item.duration_minutes ? `游玩 ${item.duration_minutes} 分钟` : "时长待确认"}</small></div><span>{item.estimated_cost || 0} {currency}</span></article>{index < items.length - 1 && <div className="route-connector"><span className="route-line" /><div><strong>{item.location} → {nextItem.location}</strong><p>{routeSummary ? `交通：${routeSummary}` : (connectionMinutes != null && connectionMinutes >= 0 ? `间隔 ${connectionMinutes} 分钟` : "交通时间待查询")}</p></div></div>}</React.Fragment>;
    })}</details>;
  })}</div>;
}

function PageHeader({ title, action, backHref }) { return <header className="page-header">{backHref && <Link to={backHref} className="back-link"><ArrowLeft size={17} /> 返回</Link>}<h1>{title}</h1>{action}</header>; }
function EmptyState({ text }) { return <div className="empty-state">{text}</div>; }
function Loading() { return <div className="loading">正在加载…</div>; }

export default App;
