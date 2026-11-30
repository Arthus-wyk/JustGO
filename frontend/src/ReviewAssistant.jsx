import React, { useEffect, useId, useMemo, useRef, useState } from "react";
import {
  ArrowRight,
  ArrowUp,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock3,
  Compass,
  Route,
  Wallet,
  X,
} from "lucide-react";
import { sheetRouteModes } from "./sheetRoutes.js";
import { apiUrl } from "./apiUrl.js";
import ReviewQuestion from "./ReviewQuestion.jsx";
import {
  isLongNarrativeMessage,
  mergeRestoredTurns,
  mergeStatusTurn,
  parseAssistantMessage,
  parseInlineTokens,
} from "./reviewMessageFormat.js";

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");

function storageKeyFor(planId) {
  return `review-assistant:${planId}`;
}

function readConversationId(planId) {
  const key = storageKeyFor(planId);
  try {
    const persisted = localStorage.getItem(key);
    if (persisted) return persisted;
    const legacy = sessionStorage.getItem(key);
    if (legacy) {
      localStorage.setItem(key, legacy);
      return legacy;
    }
    const created = newId();
    localStorage.setItem(key, created);
    return created;
  } catch {
    try {
      const legacy = sessionStorage.getItem(key);
      if (legacy) return legacy;
      const created = newId();
      sessionStorage.setItem(key, created);
      return created;
    } catch {
      return newId();
    }
  }
}

function saveConversationId(planId, value) {
  const key = storageKeyFor(planId);
  try {
    localStorage.setItem(key, value);
  } catch {
    // Ignore storage write errors in restricted browsing contexts.
  }
  try {
    sessionStorage.setItem(key, value);
  } catch {
    // Ignore sessionStorage write errors.
  }
}

const taskStatusLabels = {
  done: "已完成", clarify: "待补充", preview: "待确认", failed: "未完成",
};

const travelModeLabels = {
  walk: "步行",
  transit: "公交",
  drive: "打车/驾车",
};

const commitKindLabels = {
  add: "加入",
  remove: "移除",
  replace: "替换",
  move: "调序",
  update: "修改",
  budget: "预算",
  route: "交通",
  schedule: "排程",
};

const TABLE_PREVIEW_ROWS = 5;
const SCHEDULE_PREVIEW_ITEMS = 6;
const CANDIDATES_PREVIEW_COUNT = 3;

function formatRadius(meters) {
  if (meters == null) return "";
  return meters >= 1000 && meters % 1000 === 0 ? `${meters / 1000} 公里` : `${meters} 米`;
}

function InlineText({ text }) {
  const tokens = parseInlineTokens(text);
  return tokens.map((token, index) => {
    if (token.type === "strong") return <strong key={index}>{token.text}</strong>;
    if (token.type === "code") return <code key={index} className="review-inline-code">{token.text}</code>;
    return <React.Fragment key={index}>{token.text}</React.Fragment>;
  });
}

function MarkdownTableCard({ block }) {
  const [expanded, setExpanded] = useState(false);
  const canCollapse = block.rows.length > TABLE_PREVIEW_ROWS;
  const visibleRows = canCollapse && !expanded ? block.rows.slice(0, TABLE_PREVIEW_ROWS) : block.rows;
  return <div className="review-table-card">
    <div className="review-table-scroll">
      <table className="review-data-table">
        <thead>
          <tr>
            {block.headers.map((header, index) => (
              <th key={index} style={{ textAlign: block.alignments?.[index] || "left" }}>
                <InlineText text={header} />
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {visibleRows.map((row, rowIndex) => (
            <tr key={rowIndex}>
              {row.map((cell, colIndex) => (
                <td key={colIndex} style={{ textAlign: block.alignments?.[colIndex] || "left" }}>
                  <InlineText text={cell} />
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
    {canCollapse && <button type="button" className="review-collapse-toggle" onClick={() => setExpanded(value => !value)}>
      {expanded ? <>收起表格<ChevronUp size={14} aria-hidden="true" /></>
        : <>展开全部 {block.rows.length} 项<ChevronDown size={14} aria-hidden="true" /></>}
    </button>}
  </div>;
}

function ScheduleTimelineCard({ heading, items, routes = [] }) {
  const [expanded, setExpanded] = useState(false);
  const canCollapse = items.length > SCHEDULE_PREVIEW_ITEMS;
  const visibleItems = canCollapse && !expanded ? items.slice(0, SCHEDULE_PREVIEW_ITEMS) : items;
  const times = items.map(item => item.time_of_day || item.time).filter(Boolean);
  const timeSpan = times.length >= 2 ? `${times[0]} – ${times[times.length - 1]}` : times[0] || "";

  const routeByPair = new Map();
  for (const route of routes) {
    routeByPair.set(`${route.origin_item_id}:${route.destination_item_id}`, route);
  }
  const usedPairs = new Set();
  for (let i = 0; i < items.length - 1; i += 1) {
    const key = `${items[i].item_id}:${items[i + 1].item_id}`;
    if (routeByPair.has(key)) usedPairs.add(key);
  }
  const extraRoutes = routes.filter(route => !usedPairs.has(`${route.origin_item_id}:${route.destination_item_id}`));
  const itemTitles = new Map(items.map(item => [item.item_id, item.title]));

  return <section className="review-schedule-card" aria-label={heading || "行程安排"}>
    <header className="review-schedule-header">
      <span className="review-schedule-badge">{heading || "行程清单"}</span>
      <span className="review-schedule-meta">
        共 {items.length} 站{timeSpan ? ` · ${timeSpan}` : ""}
      </span>
    </header>
    <ol className="review-schedule-list">
      {visibleItems.map((item, index) => {
        const timeText = item.time_of_day || item.time || "--:--";
        const isAnchor = item.duration_minutes === 0;
        const nextItem = visibleItems[index + 1];
        const route = nextItem && item.item_id && nextItem.item_id
          ? routeByPair.get(`${item.item_id}:${nextItem.item_id}`)
          : null;
        return <li key={item.item_id || `${timeText}-${index}`} className="review-schedule-row">
          <div className="review-schedule-stop">
            <span className="review-schedule-time">{timeText}</span>
            <span className={`review-schedule-dot${isAnchor ? " is-anchor" : ""}`} aria-hidden="true" />
            <div className="review-schedule-body">
              <span className="review-schedule-title"><InlineText text={item.title || ""} /></span>
              {item.meta && <span className="review-schedule-submeta"><InlineText text={item.meta} /></span>}
            </div>
            {item.duration_minutes != null && (
              <span className={`review-schedule-duration${isAnchor ? " is-zero" : ""}`}>
                停留 {item.duration_minutes} 分钟
              </span>
            )}
          </div>
          {route && <div className="review-schedule-transit">
            <span>
              {route.travel_mode ? `${sheetRouteModes[route.travel_mode] || route.travel_mode} ` : "通勤 "}
              {route.duration_minutes != null ? `${route.duration_minutes} 分钟` : "耗时待定"}
              {route.source === "provisional_estimate" && " · 临时估算"}
            </span>
            {route.options?.length > 0 && <small>
              可选 {route.options.map(option =>
                (sheetRouteModes[option.mode] || option.mode) + (option.minutes == null ? "" : ` ${option.minutes} 分钟`)).join(" / ")}
            </small>}
          </div>}
        </li>;
      })}
    </ol>
    {extraRoutes.length > 0 && <details className="review-schedule-extra-routes">
      <summary>其他路段耗时（{extraRoutes.length} 段）</summary>
      <ul>
        {extraRoutes.map(route => (
          <li key={`${route.origin_item_id}:${route.destination_item_id}`}>
            {itemTitles.get(route.origin_item_id) || "起点"} → {itemTitles.get(route.destination_item_id) || "终点"}
            {route.duration_minutes != null && ` · ${route.duration_minutes} 分钟`}
            {route.source === "provisional_estimate" && " · 临时估算"}
          </li>
        ))}
      </ul>
    </details>}
    {canCollapse && <button type="button" className="review-collapse-toggle" onClick={() => setExpanded(value => !value)}>
      {expanded ? <>收起部分日程<ChevronUp size={14} aria-hidden="true" /></>
        : <>展开全部 {items.length} 站<ChevronDown size={14} aria-hidden="true" /></>}
    </button>}
  </section>;
}

function AssistantMessageText({ text }) {
  const [expanded, setExpanded] = useState(false);
  const blocks = useMemo(() => parseAssistantMessage(text), [text]);
  const collapsible = useMemo(() => isLongNarrativeMessage(blocks, text), [blocks, text]);
  if (!blocks.length) return null;

  const content = <div className="review-message-rich">
    {blocks.map((block, index) => {
      if (block.type === "table") return <MarkdownTableCard key={index} block={block} />;
      if (block.type === "schedule") return <ScheduleTimelineCard key={index} heading={block.heading} items={block.items} />;
      if (block.type === "heading") {
        return <p key={index} className={`review-md-heading level-${block.level}`}><InlineText text={block.text} /></p>;
      }
      if (block.type === "quote") {
        return <blockquote key={index} className="review-md-quote"><InlineText text={block.text} /></blockquote>;
      }
      if (block.type === "divider") return <hr key={index} className="review-md-divider" />;
      if (block.type === "list") {
        const ListTag = block.ordered ? "ol" : "ul";
        return <ListTag key={index} className="review-md-list">
          {block.items.map((item, itemIndex) => <li key={itemIndex}><InlineText text={item} /></li>)}
        </ListTag>;
      }
      return <p key={index} className="review-md-paragraph">
        {block.text.split("\n").map((line, lineIndex) => (
          <React.Fragment key={lineIndex}>
            {lineIndex > 0 && <br />}
            <InlineText text={line} />
          </React.Fragment>
        ))}
      </p>;
    })}
  </div>;

  if (!collapsible) return content;
  return <div className="review-message-collapsible">
    <div className={expanded ? "review-message-body is-expanded" : "review-message-body is-collapsed"}>
      {content}
    </div>
    <button type="button" className="review-collapse-toggle" onClick={() => setExpanded(value => !value)}>
      {expanded ? <>收起长回复<ChevronUp size={14} aria-hidden="true" /></>
        : <>展开完整回复<ChevronDown size={14} aria-hidden="true" /></>}
    </button>
  </div>;
}

function CommitChangesCard({ block }) {
  const changes = block.changes || [];
  if (!changes.length) return null;
  return <section className="review-commit-card" aria-label="行程变更记录">
    <header className="review-commit-header">
      <CheckCircle2 size={15} aria-hidden="true" />
      <strong>行程已更新</strong>
      <span className="review-commit-count">{changes.length} 项变更</span>
    </header>
    <ul className="review-commit-list">
      {changes.map((change, index) => {
        const showBoth = change.before && change.after;
        const showAfterOnly = !change.before && change.after && change.kind !== "add";
        const showAddTime = !change.before && change.after && change.kind === "add";
        return <li key={index} className={`review-commit-item is-${change.kind}`}>
          <span className={`review-change-badge is-${change.kind}`}>
            {commitKindLabels[change.kind] || "变更"}
          </span>
          <div className="review-commit-detail">
            <div className="review-commit-summary-row">
              {change.day != null && <span className="review-change-day">第 {change.day} 天</span>}
              <span className="review-commit-summary">{change.summary}</span>
            </div>
            {showBoth && <div className="review-diff-pill">
              <span className="review-diff-before">{change.before}</span>
              <ArrowRight size={12} aria-hidden="true" />
              <span className="review-diff-after">{change.after}</span>
            </div>}
            {showAfterOnly && <div className="review-diff-pill">
              <span className="review-diff-after">{change.after}</span>
            </div>}
            {showAddTime && <div className="review-diff-pill">
              <span className="review-diff-meta">预计时刻 {change.after}</span>
            </div>}
          </div>
        </li>;
      })}
    </ul>
  </section>;
}

function CandidatesCard({ block }) {
  const [expanded, setExpanded] = useState(false);
  const canCollapse = block.candidates.length > CANDIDATES_PREVIEW_COUNT;
  const visible = canCollapse && !expanded ? block.candidates.slice(0, CANDIDATES_PREVIEW_COUNT) : block.candidates;
  return <section className="review-place-cards" aria-label="地点候选">
    <p className="review-place-cards-meta">
      {block.city}
      {block.travel_mode && ` · ${travelModeLabels[block.travel_mode] || block.travel_mode}`}
      {block.radius_meters != null && ` · 搜索半径 ${formatRadius(block.radius_meters)}`}
    </p>
    {visible.map(place => <PlaceCard key={place.place_id} place={place} />)}
    {canCollapse && <button type="button" className="review-collapse-toggle" onClick={() => setExpanded(value => !value)}>
      {expanded ? <>收起候选地点<ChevronUp size={14} aria-hidden="true" /></>
        : <>展开全部 {block.candidates.length} 个候选<ChevronDown size={14} aria-hidden="true" /></>}
    </button>}
    {block.warnings?.map(warning => <p key={warning} className="review-card-warning">{warning}</p>)}
  </section>;
}

function ReviewBlock({ block, onDecision, canConfirm, canCancel }) {
  if (block.kind === "question") return <p className="review-inline-question">{block.title}</p>;
  if (block.kind === "text") return <AssistantMessageText text={block.text} />;
  if (block.kind === "commit") return <CommitChangesCard block={block} />;
  if (block.kind === "budget") return <div className="review-stat-card">
    <div className="review-stat-item">
      <span>总预算</span>
      <strong>{block.budget} {block.currency}</strong>
    </div>
    {block.estimated_total != null && <div className="review-stat-item">
      <span>预计费用</span>
      <strong>{block.estimated_total} {block.currency}</strong>
    </div>}
  </div>;
  if (block.kind === "guide") return <details className="review-subcard review-guide-card">
    <summary>第 {block.day} 天攻略原文</summary>
    <p>{block.text}</p>
  </details>;
  if (block.kind === "audit") return <div className="review-subcard review-audit-card">
    <strong className="review-subcard-title">审核结果</strong>
    {block.estimated_total != null && <p className="review-subcard-meta">预计费用 {block.estimated_total} {block.currency}
      {block.remaining != null && ` · 预算余额 ${block.remaining} ${block.currency || ""}`}</p>}
    {block.budget_items?.length > 0 && <details className="review-audit-details"><summary>费用明细</summary><ul>
      {block.budget_items.map((item, index) => <li key={index}>
        {item.label} · {item.cost_unknown ? "费用未知" : `${item.counted_total} ${block.currency || ""}`}
        {item.source && ` · ${item.source}`}
      </li>)}
    </ul></details>}
    {block.issues?.length ? <ol className="review-audit-issues">{block.issues.map((issue, index) => <li key={index}>{issue.message}</li>)}</ol>
      : <p className="review-subcard-meta">暂无审核提示</p>}
  </div>;
  if (block.kind === "day") {
    return <ScheduleTimelineCard heading={`第 ${block.day} 天`} items={block.items || []} routes={block.routes || []} />;
  }
  if (block.kind === "place_detail") return <div className="review-subcard review-detail-card">
    <p>停留 {block.duration_minutes ?? "待确认"}{block.duration_minutes != null && " 分钟"} · {block.ticket_required == null ? "门票待确认" : block.ticket_required ? "需要门票" : "无需门票"}</p>
    <p>预计花费 {block.estimated_cost == null ? "待确认" : `${block.estimated_cost} ${block.currency || ""}`}</p>
    {block.visit_tips && <p className="review-detail-tips">{block.visit_tips}</p>}
  </div>;
  if (block.kind === "candidates") return <CandidatesCard block={block} />;
  if (block.kind === "task_status") return <ul className="review-task-status-list">
    {block.tasks.map((task, index) => <li key={index}>
      <span className={`review-task-pill is-${task.status}`}>{taskStatusLabels[task.status] || task.status}</span>
      <span>{task.label}{task.message && ` · ${task.message}`}</span>
    </li>)}
  </ul>;
  if (block.kind === "preview") return <section aria-label="行程修改预览">
    <strong>待确认的行程修改</strong>
    <ul>{block.changes.map((change, index) => <li key={index}>{change.label}
      {(Object.hasOwn(change, "before") || Object.hasOwn(change, "after"))
        && ` · ${change.before ?? "无"} → ${change.after ?? "无"}`}
    </li>)}</ul>
    {block.warnings?.map(warning => <p key={warning}>{warning}</p>)}
    {onDecision && <div className="guided-actions">
      <button type="button" disabled={!canConfirm} onClick={() => onDecision(block, "confirm")}>确认保存</button>
      <button type="button" disabled={!canCancel} onClick={() => onDecision(block, "cancel")}>取消草稿</button>
    </div>}
  </section>;
  return null;
}

function PlaceCard({ place }) {
  const [imageFailed, setImageFailed] = useState(false);
  const minutes = place.travel_minutes ?? place.walk_minutes;
  const modeLabel = travelModeLabels[place.travel_mode] || "步行";
  return <article className="review-place-card">
    {place.image_url && !imageFailed
      ? <img src={apiUrl(place.image_url)} alt={place.name} loading="lazy" onError={() => setImageFailed(true)} />
      : <div className="review-place-image-placeholder">暂无图片</div>}
    <div><strong>{place.name}</strong>
      {place.address && <p>{place.address}</p>}
      <p>{minutes == null ? `${modeLabel}耗时未知` : `${modeLabel} ${minutes} 分钟`}
        {place.duration_minutes != null && ` · 建议停留 ${place.duration_minutes} 分钟`}</p>
      <p>{place.cost_per_person == null ? "费用未知" : `人均估算 ${place.cost_per_person}${place.currency ? ` ${place.currency}` : "（币种待确认）"}`}</p>
      {place.opening_hours && <p>{place.opening_hours}</p>}
      <small>来源：高德地图 · 图片仅供参考</small>
    </div>
  </article>;
}

export default function ReviewAssistant({
  api, planId, planVersion, destination, day, undoCard, disabled, retryDraftId, onEdit, onUndo, onDraft, onCommit,
}) {
  const [conversationId, setConversationId] = useState(() => readConversationId(planId));
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [turns, setTurns] = useState([]);
  const [reply, setReply] = useState(null);
  const [pending, setPending] = useState("");
  const [cards, setCards] = useState([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [questionIndex, setQuestionIndex] = useState(0);
  const [dismissedQuestionId, setDismissedQuestionId] = useState(null);
  const request = useRef(null);
  const turnRevision = useRef(0);
  const launcher = useRef(null);
  const composer = useRef(null);
  const thread = useRef(null);
  const restoreFocus = useRef(false);
  const headingId = useId();
  const path = `/api/plans/${encodeURIComponent(planId)}/planning/assistant`;
  const isCurrent = reply?.plan_version === planVersion;
  // 历史卡片只保留结果。当前可操作的问题和草稿集中到输入区，随版本变更或用户提交一起失效。
  const questions = isCurrent && reply.status === "waiting_user"
    ? (reply.blocks || []).filter(block => block.kind === "question" && block.question_id !== dismissedQuestionId) : [];
  const question = questions[Math.min(questionIndex, Math.max(questions.length - 1, 0))];
  const preview = isCurrent ? reply.blocks?.find(block => block.kind === "preview") : null;

  useEffect(() => {
    if (!open || busy) return;
    const revision = turnRevision.current;
    const controller = new AbortController();
    api(`${path}/history?conversation_id=${encodeURIComponent(conversationId)}`, { signal: controller.signal })
      .then(data => {
        if (controller.signal.aborted || revision !== turnRevision.current) return;
        if (data?.conversation_id && data.conversation_id !== conversationId && data.turns?.length) {
          saveConversationId(planId, data.conversation_id);
          setConversationId(data.conversation_id);
        }
        if (data?.turns?.length) {
          setTurns(current => mergeRestoredTurns(current, data.turns));
        }
      })
      .catch(() => {});

    api(`${path}?conversation_id=${encodeURIComponent(conversationId)}`, { signal: controller.signal })
      .then(result => {
        if (controller.signal.aborted || revision !== turnRevision.current) return;
        setReply(result);
        applyCommit(result);
        if (result.status === "running") setError("请求仍在处理，请稍后重新打开聊天查看结果。");
        else setTurns(current => mergeStatusTurn(current, result));
      })
      .catch(cause => { if (!controller.signal.aborted && cause.status !== 404 && cause.status !== 409) setError(cause.message); });
    return () => controller.abort();
  }, [api, conversationId, open, path, planId, planVersion]);

  useEffect(() => {
    if (!open || !reply || !["waiting_user", "running"].includes(reply.status)) return;
    const revision = turnRevision.current;
    const controller = new AbortController();
    const expires = reply.blocks?.find(block => block.kind === "question")?.expires_at;
    const delay = reply.status === "running" ? 1000 : Math.max(100, (expires * 1000 || Date.now()) - Date.now() + 100);
    const timer = setTimeout(() => {
      api(`${path}?conversation_id=${encodeURIComponent(conversationId)}&run_id=${encodeURIComponent(reply.run_id)}`, { signal: controller.signal })
        .then(result => {
          if (controller.signal.aborted || revision !== turnRevision.current) return;
          setReply(result);
          applyCommit(result);
          if (result.status !== "running") {
            setError("");
            setTurns(current => mergeStatusTurn(current, result));
          }
        })
        .catch(cause => { if (!controller.signal.aborted) setError(cause.message); });
    }, delay);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [api, conversationId, open, path, reply]);

  useEffect(() => {
    setQuestionIndex(0);
    setDismissedQuestionId(null);
  }, [reply, planVersion]);

  useEffect(() => () => request.current?.abort(), []);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    api(`${path}/undo?conversation_id=${encodeURIComponent(conversationId)}`, { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted) setCards(data.cards); })
      .catch(cause => {
        if (!controller.signal.aborted && cause.status !== 404) setError(cause.message);
      });
    return () => controller.abort();
  }, [api, conversationId, open, path, planVersion, undoCard]);
  useEffect(() => {
    if (undoCard) setCards(current => [undoCard, ...current.filter(card => card.action_id !== undoCard.action_id)]);
  }, [undoCard]);
  useEffect(() => {
    if (open) composer.current?.focus({ preventScroll: true });
    else if (restoreFocus.current) {
      launcher.current?.focus({ preventScroll: true });
      restoreFocus.current = false;
    }
  }, [open]);
  useEffect(() => {
    if (thread.current) thread.current.scrollTop = thread.current.scrollHeight;
  }, [open, turns, pending, cards]);

  async function send(message, answer) {
    if ((!message.trim() && !answer) || busy || request.current || !planVersion || retryDraftId || reply?.status === "running") return;
    setError("");
    if (!answer) setText("");
    turnRevision.current += 1;
    setBusy(true);
    const controller = new AbortController();
    request.current = controller;
    const payload = { conversation_id: conversationId, message_id: newId(), plan_version: planVersion, text: message };
    if (answer) payload.answer = answer;
    setPending(message);
    if (answer && reply?.status === "waiting_user") payload.resume_run_id = reply.run_id;
    try {
      const result = await api(`${path}?stream=true`, {
        method: "POST", body: JSON.stringify(payload), signal: controller.signal, onProgress: () => {},
      });
      if (controller.signal.aborted) return;
      setReply(result);
      if (result.status === "failed") {
        setError(result.message);
      }
      if (result.status !== "failed" || result.blocks?.length) {
        setTurns(current => [...current, { id: payload.message_id, text: message, reply: result }]);
      }
      applyCommit(result);
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause.message);
    } finally {
      request.current = null;
      setPending("");
      setBusy(false);
    }
  }

  function applyCommit(result) {
    const receipt = [...(result.blocks || [])].reverse().find(block => block.kind === "commit");
    if (receipt) onCommit?.(receipt);
  }

  function answerQuestion(optionIds, customText = "") {
    if (!question) return;
    const currentQuestion = question;
    setDismissedQuestionId(currentQuestion.question_id);
    const labels = currentQuestion.options.filter(option => optionIds.includes(option.id)).map(option => option.label);
    const message = [labels.length ? `选择 ${labels.join("、")}` : "", customText.trim()].filter(Boolean).join("。 ");
    void send(message, { question_id: currentQuestion.question_id, option_ids: optionIds, custom_text: customText.trim() });
  }

  async function cancelQuestion() {
    if (busy || !reply) return;
    if (question) setDismissedQuestionId(question.question_id);
    turnRevision.current += 1;
    setBusy(true);
    setError("");
    try {
      const result = await api(`${path}/cancel`, { method: "POST", body: JSON.stringify({
        conversation_id: conversationId, run_id: reply.run_id, plan_version: planVersion,
      }) });
      setReply(result);
      setTurns(current => [...current, { id: newId(), text: "取消后续操作", reply: result }]);
    } catch (cause) { setError(cause.message); }
    finally { setBusy(false); }
  }

  async function decide(block, decision) {
    if (busy || (decision === "cancel" && retryDraftId)
      || (decision === "confirm" && (block.can_confirm === false || (disabled && retryDraftId !== block.draft_id)))) return;
    turnRevision.current += 1;
    setBusy(true);
    setError("");
    try {
      const result = await onDraft({
        conversation_id: conversationId, plan_version: reply.plan_version, draft_id: block.draft_id, decision,
      });
      if (result.status === "failed") {
        setError(result.message);
        return;
      }
      setReply(result);
      setTurns(current => [...current, {
        id: newId(), text: decision === "confirm" ? "确认保存" : "取消草稿", reply: result,
      }]);
      applyCommit(result);
    } catch (cause) {
      setError(cause.message);
    } finally {
      setBusy(false);
    }
  }

  async function undo(card) {
    turnRevision.current += 1;
    setBusy(true);
    setError("");
    try {
      await onUndo({ conversation_id: conversationId, action_id: card.action_id, plan_version: card.plan_version });
      setCards(current => current.map(entry => entry.action_id === card.action_id ? { ...entry, status: "undone" } : entry));
    } catch (cause) {
      setError(cause.message);
    } finally {
      setBusy(false);
    }
  }

  if (!open) return <button ref={launcher} className="review-assistant-launcher" type="button" onClick={() => setOpen(true)}>
    <Compass size={18} aria-hidden="true" />路线助手
  </button>;
  return <section className="review-assistant" aria-labelledby={headingId}>
    <header className="review-assistant-header">
      <Compass className="review-assistant-icon" size={22} aria-hidden="true" />
      <div><h2 id={headingId}>路线助手</h2><p>{destination} · 第 {day} 天</p></div>
      <button className="review-assistant-icon-button" type="button" aria-label="关闭聊天" title="关闭聊天" onClick={() => {
        restoreFocus.current = true;
        setOpen(false);
      }}><X size={18} aria-hidden="true" /></button>
    </header>
    <div className="review-assistant-thread" ref={thread}>
      {!turns.length && !pending && <div className="review-assistant-empty">
        <h3>想怎么安排这趟旅行？</h3>
        <div className="review-assistant-prompts">
          {[[Route, "查看当天路线", `帮我看看第 ${day} 天的路线。`],
            [Wallet, "核对旅行预算", "帮我核对这趟旅行的预算和预计费用。"]].map(([Icon, label, prompt]) => (
            <button type="button" key={label} disabled={!planVersion || busy} onClick={() => {
              setText(prompt);
              composer.current?.focus();
            }}><Icon size={16} aria-hidden="true" />{label}</button>
          ))}
        </div>
      </div>}
      <div role="log" aria-label="路线对话">
        {turns.map(turn => <div className="review-assistant-turn" key={turn.id}>
          <p className="review-assistant-question">{turn.text}</p>
          <div className="review-assistant-answer">
            <AssistantMessageText text={turn.reply.message} />
            {turn.reply.blocks?.map((block, index) => {
              const isCurrentTurn = Boolean(reply) && (turn.reply === reply || turn.reply?.run_id === reply.run_id)
                && reply.plan_version === planVersion;
              if (isCurrentTurn && block.kind === "preview" && !question) return null;
              if (isCurrentTurn && block.kind === "question") return null;
              const canAct = isCurrentTurn && !busy;
              return <ReviewBlock key={index} block={block}
                onEdit={canAct && !disabled ? item => onEdit(item, conversationId, reply.plan_version) : undefined}
              />;
            })}
          </div>
        </div>)}
        {pending && <div className="review-assistant-turn">
          <p className="review-assistant-question">{pending}</p>
          <p className="review-assistant-wait" role="status"><Clock3 size={15} aria-hidden="true" />正在处理你的请求…</p>
        </div>}
      </div>
      {cards.map(card => <article key={card.action_id} className="review-undo-card">
        <strong>{card.kind === "budget" ? "预算修改" : "地点详情修改"}</strong>
        {card.changes?.map(change => <span key={change.field}>{change.field}
          {Object.hasOwn(change, "before") && ` ${change.before ?? "未知"} → ${change.after ?? "未知"}`}
        </span>)}
        {card.status === "undone" ? <span>已撤回</span> : card.status !== "ready" || card.plan_version !== planVersion
          ? <span>行程已更新，此卡已失效</span>
          : <button type="button" disabled={disabled || busy} onClick={() => undo(card)}>撤回</button>}
      </article>)}
    </div>
    <form className="review-assistant-composer" onSubmit={event => {
      event.preventDefault();
      if (question) answerQuestion([]);
      else void send(text);
    }}>
      {error && <p className="review-assistant-error" role="alert">{error}</p>}
      {questions.map((entry, index) => <div key={entry.question_id} hidden={entry !== question}>
        <ReviewQuestion question={entry}
        position={index} count={questions.length} hasText={Boolean(text.trim())}
        disabled={busy || Boolean(retryDraftId)} onContinue={answerQuestion}
        onPrevious={() => setQuestionIndex(index => Math.max(0, index - 1))}
        onNext={() => setQuestionIndex(index => Math.min(questions.length - 1, index + 1))}
        onCancel={cancelQuestion} />
      </div>)}
      {preview && !question && <div className="review-composer-preview"><ReviewBlock block={preview}
        onDecision={!busy ? decide : undefined}
        canConfirm={preview.can_confirm !== false && (!disabled || retryDraftId === preview.draft_id)}
        canCancel={!retryDraftId} /></div>}
      {!question && <div className="review-assistant-input">
        <textarea ref={composer} aria-label="输入路线问题"
          placeholder={question ? "补充要求，或直接输入回答…" : preview ? "还想怎么调整？" : "询问路线、地点或预算…"} value={text}
          onKeyDown={event => {
            // 中文输入法确认候选字时不能触发消息提交，Shift+Enter 始终换行。
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
              event.preventDefault();
              if (text.trim()) { if (question) answerQuestion([]); else void send(text); }
            }
          }}
          onChange={event => setText(event.target.value)} readOnly={Boolean(pending)} rows={2} maxLength={4000} />
        <button type="submit" aria-label="发送" title="发送" disabled={busy || reply?.status === "running" || Boolean(retryDraftId) || !text.trim() || !planVersion}>
          <ArrowUp size={20} aria-hidden="true" />
        </button>
      </div>}
    </form>
  </section>;
}
