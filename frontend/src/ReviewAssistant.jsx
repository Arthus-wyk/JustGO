import React, { useEffect, useId, useRef, useState } from "react";
import { ArrowUp, Clock3, Compass, Route, Wallet, X } from "lucide-react";
import { sheetRouteModes } from "./sheetRoutes.js";
import { apiUrl } from "./apiUrl.js";
import ReviewQuestion from "./ReviewQuestion.jsx";

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");

function conversationKey(planId) {
  const storageKey = `review-assistant:${planId}`;
  const value = newId();
  try {
    const existing = sessionStorage.getItem(storageKey);
    if (existing) return existing;
    sessionStorage.setItem(storageKey, value);
  } catch {
    // The editor still works when browser storage is unavailable.
  }
  return value;
}

const taskStatusLabels = {
  done: "已完成", clarify: "待补充", preview: "待确认", failed: "未完成",
};

function ReviewBlock({ block, onEdit, onSelect, onDecision, canConfirm, canCancel }) {
  if (block.kind === "question") return <p>{block.title}</p>;
  if (block.kind === "text") return <p>{block.text}</p>;
  if (block.kind === "budget") return <p>总预算 {block.budget} {block.currency}
    {block.estimated_total != null && ` · 预计费用 ${block.estimated_total} ${block.currency}`}</p>;
  if (block.kind === "guide") return <div><strong>第 {block.day} 天攻略原文</strong><p>{block.text}</p></div>;
  if (block.kind === "audit") return <div>
    <strong>审核结果</strong>
    {block.estimated_total != null && <p>预计费用 {block.estimated_total} {block.currency}
      {block.remaining != null && ` · 预算余额 ${block.remaining} ${block.currency || ""}`}</p>}
    {block.budget_items?.length > 0 && <details><summary>费用明细</summary><ul>
      {block.budget_items.map((item, index) => <li key={index}>
        {item.label} · {item.cost_unknown ? "费用未知" : `${item.counted_total} ${block.currency || ""}`}
        {item.source && ` · ${item.source}`}
      </li>)}
    </ul></details>}
    {block.issues?.length ? <ol>{block.issues.map((issue, index) => <li key={index}>{issue.message}</li>)}</ol>
      : <p>暂无审核提示</p>}
  </div>;
  if (block.kind === "day") return <div>
    <p>第 {block.day} 天</p>
    <ul>{block.items.map(item => <li key={item.item_id}>
      {item.time_of_day} {item.title}{item.duration_minutes != null && ` · 停留 ${item.duration_minutes} 分钟`}
    </li>)}</ul>
    {block.routes?.map(route => <p key={`${route.origin_item_id}:${route.destination_item_id}`}>
      {block.items.find(item => item.item_id === route.origin_item_id)?.title} → {block.items.find(item => item.item_id === route.destination_item_id)?.title}
      {route.duration_minutes != null && ` · ${route.duration_minutes} 分钟`}{route.source === "provisional_estimate" && " · 临时估算"}
      {route.options?.length > 0 && <small> · 可选 {route.options.map(option =>
        (sheetRouteModes[option.mode] || option.mode) + (option.minutes == null ? "" : ` ${option.minutes} 分钟`)).join("、")}</small>}
    </p>)}
  </div>;
  if (block.kind === "place_detail") return <div>
    <p>停留 {block.duration_minutes ?? "待确认"}{block.duration_minutes != null && " 分钟"} · {block.ticket_required == null ? "门票待确认" : block.ticket_required ? "需要门票" : "无需门票"}</p>
    <p>预计花费 {block.estimated_cost == null ? "待确认" : `${block.estimated_cost} ${block.currency || ""}`}</p>
    {block.visit_tips && <p>{block.visit_tips}</p>}
  </div>;
  if (block.kind === "candidates") return <section className="review-place-cards" aria-label="地点候选">
    <p>{block.city}{block.radius_meters != null && ` · 搜索半径 ${block.radius_meters} 米`}</p>
    {block.candidates.map(place => <PlaceCard key={place.place_id} place={place} />)}
    {block.warnings?.map(warning => <p key={warning}>{warning}</p>)}
  </section>;
  if (block.kind === "task_status") return <ul>
    {block.tasks.map((task, index) => <li key={index}>
      {task.label} · {taskStatusLabels[task.status] || task.status}{task.message && ` · ${task.message}`}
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
  return <article className="review-place-card">
    {place.image_url && !imageFailed
      ? <img src={apiUrl(place.image_url)} alt={place.name} loading="lazy" onError={() => setImageFailed(true)} />
      : <div className="review-place-image-placeholder">暂无图片</div>}
    <div><strong>{place.name}</strong>
      {place.address && <p>{place.address}</p>}
      <p>{place.walk_minutes == null ? "步行耗时未知" : `步行 ${place.walk_minutes} 分钟`}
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
  const [conversationId] = useState(() => conversationKey(planId));
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [turns, setTurns] = useState([]);
  const [reply, setReply] = useState(null);
  const [pending, setPending] = useState("");
  const [cards, setCards] = useState([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [questionIndex, setQuestionIndex] = useState(0);
  const request = useRef(null);
  const turnRevision = useRef(0);
  const launcher = useRef(null);
  const composer = useRef(null);
  const thread = useRef(null);
  const restoreFocus = useRef(false);
  const headingId = useId();
  const path = `/api/plans/${encodeURIComponent(planId)}/planning/assistant`;
  const isCurrent = reply?.plan_version === planVersion;
  // 历史卡片只保留结果。当前可操作的问题和草稿集中到输入区，随版本变更一起失效。
  const questions = isCurrent && reply.status === "waiting_user"
    ? (reply.blocks || []).filter(block => block.kind === "question") : [];
  const question = questions[Math.min(questionIndex, Math.max(questions.length - 1, 0))];
  const preview = isCurrent ? reply.blocks?.find(block => block.kind === "preview") : null;

  useEffect(() => {
    if (!open || busy) return;
    const revision = turnRevision.current;
    const controller = new AbortController();
    api(`${path}?conversation_id=${conversationId}`, { signal: controller.signal })
      .then(result => {
        if (controller.signal.aborted || revision !== turnRevision.current) return;
        setReply(result);
        applyCommit(result);
        if (result.status === "running") setError("请求仍在处理，请稍后重新打开聊天查看结果。");
        else setTurns(current => current.some(turn => turn.reply.run_id === result.run_id)
          ? current : [...current, { id: `restored-${result.run_id}`, text: "恢复上次对话", reply: result }]);
      })
      .catch(cause => { if (!controller.signal.aborted && cause.status !== 404 && cause.status !== 409) setError(cause.message); });
    return () => controller.abort();
  }, [api, conversationId, open, path, planVersion]);

  useEffect(() => {
    if (!open || !reply || !["waiting_user", "running"].includes(reply.status)) return;
    const revision = turnRevision.current;
    const controller = new AbortController();
    const expires = reply.blocks?.find(block => block.kind === "question")?.expires_at;
    const delay = reply.status === "running" ? 1000 : Math.max(100, (expires * 1000 || Date.now()) - Date.now() + 100);
    const timer = setTimeout(() => {
      api(`${path}?conversation_id=${conversationId}&run_id=${reply.run_id}`, { signal: controller.signal })
        .then(result => {
          if (controller.signal.aborted || revision !== turnRevision.current) return;
          setReply(result);
          applyCommit(result);
          if (result.status !== "running") {
            setError("");
            setTurns(current => [...current, { id: newId(), text: "更新执行状态", reply: result }]);
          }
        })
        .catch(cause => { if (!controller.signal.aborted) setError(cause.message); });
    }, delay);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [api, conversationId, open, path, reply]);

  useEffect(() => setQuestionIndex(0), [reply, planVersion]);

  useEffect(() => () => request.current?.abort(), []);
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    api(`${path}/undo?conversation_id=${conversationId}`, { signal: controller.signal })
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
        setText("");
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
    const labels = question.options.filter(option => optionIds.includes(option.id)).map(option => option.label);
    const message = [labels.length ? `选择 ${labels.join("、")}` : "", customText.trim()].filter(Boolean).join("。 ");
    void send(message, { question_id: question.question_id, option_ids: optionIds, custom_text: customText.trim() });
  }

  async function cancelQuestion() {
    if (busy || !reply) return;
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
            <p>{turn.reply.message}</p>
            {turn.reply.blocks?.map((block, index) => {
              const isCurrent = turn.reply === reply && reply.plan_version === planVersion;
              if (isCurrent && block.kind === "preview" && !question) return null;
              if (isCurrent && block.kind === "question") return null;
              const canAct = isCurrent && !busy;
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
