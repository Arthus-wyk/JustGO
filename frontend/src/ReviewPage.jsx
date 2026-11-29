import {
  applyReviewEdit,
  canSetDeparture,
  lodgingCompletionOffer,
  overnightMismatch,
  previewSchedule,
  rebaseReviewAdditions,
  resolveSavedItemId,
} from "./reviewDraft";
import ReviewPlaceDialog from "./ReviewPlaceDialog";
import ReviewAssistant from "./ReviewAssistant";
import RouteMap from "./RouteMap";
import PlacePhoto from "./PlacePhoto";
import React, { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ActivityDetailsEditor } from "./GuidedPlanner";
import {
  ArrowUp,
  BookmarkMinus,
  CalendarDays,
  ChevronDown,
  Clock3,
  GripVertical,
  Plus,
  RefreshCw,
  Route,
  Trash2,
  Users,
  Wallet,
} from "lucide-react";
import "./guided-planner.css";
import { apiUrl } from "./apiUrl";
import { categoryLabels, isMovableStop, transportLabels } from "./planningLabels";
import { refreshAfterCommit } from "./api";
import { auditDestination } from "./auditActions";
import { validMoney, focusIssue } from "./planningValidation";
import { BusyStatus, ConfirmDialog, LoadError, useUnsavedChanges } from "./planningUi";

const encode = encodeURIComponent;
const modes = { WALK: "步行", TRANSIT: "公交", DRIVE: "驾车" };
const PHOTO_CATEGORIES = new Set(["attraction", "food", "hotel", "hotel_anchor", "hotel_arrival"]);
// 隐藏门票/酒店/餐饮/交通价格未知等预算补充提示，仅保留真实冲突与超预算告警。
const HIDDEN_AUDIT_ISSUE_TYPES = new Set([
  "unknown_ticket_cost",
  "unknown_hotel_cost",
  "unknown_food_cost",
  "unknown_transport_cost",
]);

function LodgingCompletionDialog({ hotel, busy, error, onClose, onConfirm }) {
  const dialog = useRef(null);
  useEffect(() => {
    dialog.current.showModal();
  }, []);
  return (
    <dialog
      ref={dialog}
      className="review-place-dialog"
      aria-labelledby="lodging-completion-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onClose();
      }}
    >
      <h2 id="lodging-completion-title">自动补全住宿</h2>
      <p>
        目前只在第 {hotel.day} 天 {hotel.time_of_day} 选择了「{hotel.hotel_name || hotel.title}」。是否用这家酒店补全行程单里的住宿起终点？
      </p>
      <p className="guided-note">确认后会更新其他日期不一致的住宿起终点，并保存修改、重新计算路线和时间。</p>
      {error && (
        <p className="guided-error" role="alert">
          {error}
        </p>
      )}
      <BusyStatus task={busy ? "正在补全住宿并重新计算路线" : ""} />
      <div className="guided-actions">
        <button type="button" disabled={busy} onClick={onClose}>
          暂不补全
        </button>
        <button type="button" className="primary-button" disabled={busy} onClick={onConfirm}>
          补全并保存
        </button>
      </div>
    </dialog>
  );
}

// ============ 管理审核页行程与待保存草稿 ============
export default function ReviewPage({ api, refreshPlans }) {
  const { planId } = useParams();
  const navigate = useNavigate();
  const activitiesUrl = `/plans/${encode(planId)}/planning?step=activities`;
  const [plan, setPlan] = useState(null);
  const [audit, setAudit] = useState(null);
  const [edits, setEdits] = useState([]);
  const pendingEdits = useRef([]);
  const queuedSave = useRef(null);
  const failedBatch = useRef(null);
  const editLink = useRef(null);
  const [undoCard, setUndoCard] = useState(null);
  const [retryDraftId, setRetryDraftId] = useState(null);
  const savedVersion = useRef(null);
  const savedPlan = useRef(null);
  const draftRevision = useRef(0);
  const [draftMaps, setDraftMaps] = useState(null);
  const [formDrafts, setFormDrafts] = useState({});
  const invalidDraft = Object.values(formDrafts).some((form) => form.invalid);
  const [editorVersion, setEditorVersion] = useState(0);
  useUnsavedChanges(edits.length > 0 || invalidDraft);
  const [day, setDay] = useState(1);
  const [map, setMap] = useState(null);
  const [mapError, setMapError] = useState("");
  const [mapBusy, setMapBusy] = useState(false);
  const [selectedStopId, setSelectedStopId] = useState(null);
  const [mapFocus, setMapFocus] = useState(null);
  const focusSeq = useRef(0);
  const [busy, setBusy] = useState(false);
  const requestBusy = useRef(false);
  const reloadLock = useRef(false);
  const [error, setError] = useState("");
  const [activeIssue, setActiveIssue] = useState(null);
  const [dragged, setDragged] = useState(null);
  const [target, setTarget] = useState(null);
  const [revision, setRevision] = useState(0);
  const [mapRevision, setMapRevision] = useState(0);
  const [notice, setNotice] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const [budget, setBudget] = useState("");
  const [focusTarget, setFocusTarget] = useState(null);
  const [placeEditor, setPlaceEditor] = useState(null);
  const [pendingDeleteItem, setPendingDeleteItem] = useState(null);
  const [dismissedHotel, setDismissedHotel] = useState(null);
  const [preferredHotelItem, setPreferredHotelItem] = useState(null);
  const [pendingOpen, setPendingOpen] = useState(false);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (focusTarget) {
      focusIssue(focusTarget.id, focusTarget.field);
      setFocusTarget(null);
    }
  }, [focusTarget, day]);

  useEffect(() => {
    let active = true;
    setError("");
    Promise.all([api(`/api/plans/${encode(planId)}`), api(`/api/plans/${encode(planId)}/planning/audit`)])
      .then(([data, check]) => {
        if (!active) return;
        if (!["review", "confirmed"].includes(data.plan.planning?.stage)) {
          navigate(`/plans/${encode(planId)}/planning`, { replace: true });
          return;
        }
        savedVersion.current = data.plan_version;
        savedPlan.current = data.plan;
        draftRevision.current += 1;
        setDraftMaps(null);
        pendingEdits.current = [];
        failedBatch.current = null;
        editLink.current = null;
        setUndoCard(null);
        setRetryDraftId(null);
        setEdits([]);
        setFormDrafts({});
        setEditorVersion((value) => value + 1);
        setDismissedHotel(null);
        setPreferredHotelItem(null);
        setPlan(data.plan);
        setBudget(data.plan.budget);
        setAudit(check.audit);
        setDay(1);
        setUncertain(false);
      })
      .catch((cause) => {
        if (active) setError(cause.message);
      })
      .finally(() => {
        if (active && reloadLock.current) {
          reloadLock.current = false;
          requestBusy.current = false;
          setBusy(false);
        }
      });
    return () => {
      active = false;
    };
  }, [api, planId, navigate, revision]);

  useEffect(() => {
    setSelectedStopId(null);
    setMapFocus(null);
  }, [day]);

  useEffect(() => {
    if (savedVersion.current === null) return;
    let active = true;
    setMap(null);
    setMapError("");
    setMapBusy(true);
    api(`/api/plans/${encode(planId)}/planning/map?day=${day}`)
      .then((data) => {
        if (active) setMap(data);
      })
      .catch((cause) => {
        if (active) setMapError(cause.message);
      })
      .finally(() => {
        if (active) setMapBusy(false);
      });
    return () => {
      active = false;
    };
  }, [api, planId, day, mapRevision, editorVersion]);

  // ============ 编辑页面草稿或调用已有保存入口 ============
  async function action(name, payload = {}, { quiet = false } = {}) {
    if (uncertain || reloadLock.current) return null;
    setActiveIssue(null);
    if (
      [
        "move_activity",
        "update_activity",
        "route_mode",
        "transport_stops",
        "update_budget",
        "acknowledge_purchase",
        "day_departure",
        "review_place",
      ].includes(name)
    ) {
      try {
        const next = applyReviewEdit(plan, name, payload);
        const serialized = JSON.stringify(next);
        if (serialized === JSON.stringify(plan)) return { success: true };
        setPlan(next);
        pendingEdits.current =
          !requestBusy.current && serialized === JSON.stringify(savedPlan.current)
            ? []
            : [...pendingEdits.current, { action: name, payload }];
        setEdits(pendingEdits.current);
        draftRevision.current += 1;
        setDraftMaps(null);
        setNotice(pendingEdits.current.length ? "有待同步的修改" : "");
        setError("");
        return { success: true };
      } catch (cause) {
        setError(cause.message);
        return null;
      }
    }
    if (requestBusy.current) return null;
    if ((pendingEdits.current.length || invalidDraft) && name !== "review_changes") {
      setError("请先完成或保存当前修改");
      return null;
    }
    requestBusy.current = true;
    if (!quiet) setBusy(true);
    setError("");
    const path = `/api/plans/${encode(planId)}`;
    function post(values) {
      const body =
        name === "review_changes"
          ? {
              ...values,
              operations: values.operations.map((edit) => {
                if (edit.action !== "review_place") return edit;
                const { place, ...details } = edit.payload;
                return { ...edit, payload: details };
              }),
            }
          : values;
      const link = editLink.current;
      if (name === "review_changes" && link?.planVersion === values.plan_version) {
        const last = body.operations.at(-1);
        const expected = link.kind === "budget" ? "update_budget" : "update_activity";
        const sameEditor =
          last && body.operations.every((edit) => edit.action === expected && edit.payload.activity_id === last.payload.activity_id);
        if (sameEditor && (!link.activityId || last.payload.activity_id === link.activityId)) {
          body.operations = [last];
          body.edit_link = { action_id: link.actionId, conversation_id: link.conversationId };
        }
      }
      if (name === "confirm") body.plan_version = savedVersion.current;
      const endpoints = {
        review_changes: "review/changes",
        optimize_routes: "review/optimize",
        confirm: "review/confirm",
        recalculate_routes: "review/recalculate",
        candidates: ["review", "confirmed"].includes(plan?.planning?.stage)
          ? "review/recalculate"
          : "planning/transport-options/refresh",
      };
      if (name === "recalculate_routes") body.scope = "routes";
      if (name === "candidates" && endpoints.candidates === "review/recalculate") body.scope = "intercity_transport";
      const endpoint = endpoints[name] ?? `planning/${name}`;
      return api(`${path}/${endpoint}?include_version=true`, { method: "POST", body: JSON.stringify(body) });
    }
    try {
      let data;
      try {
        data = await post(payload);
      } catch (cause) {
        if (
          cause.status !== 409 ||
          name !== "review_changes" ||
          !mounted.current ||
          payload.operations.some((edit) => edit.action !== "review_place" || edit.payload.replace)
        ) {
          throw cause;
        }
        const latest = await api(path);
        if (!mounted.current) return null;
        const operations = rebaseReviewAdditions(savedPlan.current, latest.plan, payload.operations);
        if (!operations || !latest.plan_version) throw cause;
        if (operations.length) {
          setNotice("已读取最新行程，正在重新保存新增地点…");
          data = await post({ operations, plan_version: latest.plan_version });
        } else {
          const { audit: latestAudit } = await api(`${path}/planning/audit`);
          data = { ...latest, audit: latestAudit };
        }
      }
      if (!mounted.current) return data;
      const remainder = name === "review_changes" ? pendingEdits.current.slice(payload.operations.length) : [];
      editLink.current = null;
      if (data.undo_card) setUndoCard(data.undo_card);
      failedBatch.current = null;
      applySavedPlan(data, remainder);
      if (!quiet && !remainder.length) setFormDrafts({});
      setNotice(
        data.undo_unavailable
          ? "修改已保存。聊天编辑关联已失效，此次无法撤回。"
          : data.optimization_message || "修改已保存"
      );
      void refreshAfterCommit(refreshPlans, setNotice);
      return data;
    } catch (cause) {
      if (mounted.current) {
        setError(cause.message);
        setUncertain(Boolean(cause.uncertain || cause.status === 409));
        if (name === "review_changes") failedBatch.current = payload.operations;
      }
      return null;
    } finally {
      requestBusy.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  // ============ 应用已保存的新版本并重放在途期间的手动编辑 ============
  function applySavedPlan(data, remaining) {
    savedVersion.current = data.plan_version;
    savedPlan.current = data.plan;
    pendingEdits.current = remaining;
    setEdits(remaining);
    draftRevision.current += 1;
    setDraftMaps(remaining.length ? null : (data.maps ?? null));
    setAudit(data.audit || null);
    setMapRevision((value) => value + 1);
    let displayed;
    try {
      displayed = remaining.reduce((current, edit) => applyReviewEdit(current, edit.action, edit.payload), data.plan);
    } catch {
      setUncertain(true);
      setError("行程已更新，部分待保存编辑需要重新核对。");
      displayed = data.plan;
    }
    setPlan(displayed);
    setBudget(displayed.budget);
    if (!remaining.length) setEditorVersion((value) => value + 1);
  }

  function startChatEdit(block, conversationId, planVersion) {
    if (requestBusy.current || pendingEdits.current.length || invalidDraft || uncertain) {
      setError("请等待当前修改保存完成。");
      return;
    }
    if (planVersion !== savedVersion.current || !["review", "confirmed"].includes(plan?.planning?.stage)) {
      setError("行程已更新，请重新向路线助手发起编辑。");
      return;
    }
    const activityId = plan.itinerary.find((item) => item.item_id === block.item_id)?.reference_id;
    editLink.current = { actionId: block.action_id, kind: block.edit_kind, conversationId, planVersion, activityId };
    const isBudget = block.edit_kind === "budget";
    if (!isBudget && block.day) setDay(block.day);
    setFocusTarget({
      id: isBudget ? "review-budget" : block.item_id ? `review-${block.item_id}` : "review-today",
      field: isBudget ? "budget" : block.item_id ? "duration_minutes" : undefined,
    });
    setNotice("完成编辑并保存后，可在路线助手中撤回。");
  }

  // 确认与撤回共享页面写入锁。响应丢失后只允许重试同一份草稿，避免再次提交不同改动。
  async function submitChatEdit(endpoint, payload) {
    const path = `/api/plans/${encode(planId)}`;
    const post = () => api(`${path}/planning/assistant/${endpoint}`, { method: "POST", body: JSON.stringify(payload) });
    if (payload.decision === "cancel") return post();
    const retry = endpoint === "draft" && retryDraftId === payload.draft_id;
    if (requestBusy.current || pendingEdits.current.length || invalidDraft || (uncertain && !retry)) {
      throw new Error("请先保存或核实当前修改。");
    }
    requestBusy.current = true;
    setBusy(true);
    let committed = false;
    try {
      const result = await post();
      if (result.status === "failed") return result;
      committed = true;
      const [data, check] = await Promise.all([api(path), api(`${path}/planning/audit`)]);
      if (!mounted.current) return result;
      editLink.current = null;
      setUndoCard(result.undo_card ?? null);
      setRetryDraftId(null);
      setFormDrafts({});
      applySavedPlan({ ...data, audit: check.audit }, []);
      setUncertain(false);
      setNotice(endpoint === "undo" ? "已撤回修改" : "助手修改已保存");
      void refreshAfterCommit(refreshPlans, setNotice);
      return result;
    } catch (cause) {
      if (mounted.current) {
        const recoverable = committed || cause.uncertain || cause.status >= 500;
        if (endpoint === "undo" || recoverable || cause.status === 409) setUncertain(true);
        if (endpoint === "draft") setRetryDraftId(recoverable ? payload.draft_id : null);
      }
      if (committed) throw new Error("修改已保存，页面更新失败。可重试确认以核实结果，或刷新最新行程。");
      throw cause;
    } finally {
      requestBusy.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  // ============ 保存当前队列中的一批操作 ============
  async function saveChanges({ quiet = false } = {}) {
    if (queuedSave.current) return await queuedSave.current;
    if (!pendingEdits.current.length || requestBusy.current || uncertain) return null;
    if (quiet && failedBatch.current === pendingEdits.current) return null;
    if (invalidDraft) {
      if (!quiet) setError("请返回对应日期修正尚未填写完整的调整项");
      return null;
    }
    const saving = action(
      "review_changes",
      { operations: pendingEdits.current, plan_version: savedVersion.current },
      { quiet }
    );
    queuedSave.current = saving;
    try {
      return await saving;
    } finally {
      queuedSave.current = null;
    }
  }

  // 在执行删除、重排、确认前自动先把待保存的小改动存好，消除“按钮和自动保存打架”。
  async function ensureSaved() {
    setError("");
    if (uncertain || reloadLock.current) {
      setError("请先刷新最新行程。");
      setFocusTarget({ id: "review-reload" });
      return false;
    }
    const invalid = Object.entries(formDrafts).find(([, form]) => form.invalid);
    if (invalid) {
      const [id, form] = invalid;
      setError("请补全或修正标出的输入后再继续。");
      if (form.day) setDay(form.day);
      const targetId = id === "budget" ? "review-budget" : id.startsWith("day-departure-") ? id : `review-${id}`;
      setActiveIssue({ id: targetId, message: "请补全或修正此处输入。" });
      setFocusTarget({ id: targetId, field: form.field });
      return false;
    }
    for (let attempt = 0; attempt < 3 && pendingEdits.current.length > 0; attempt += 1) {
      const result = await saveChanges();
      if (!result) {
        if (!uncertain) setError((current) => current || "修改尚未保存完成，请稍候重试。");
        return false;
      }
    }
    if (pendingEdits.current.length > 0) {
      setError("仍有待保存的修改，请稍候重试。");
      return false;
    }
    return true;
  }

  // ============ 定时检查并静默保存有效编辑 ============
  const saveOnTimer = useRef(saveChanges);
  saveOnTimer.current = saveChanges;
  useEffect(() => {
    const timer = setInterval(() => {
      void saveOnTimer.current({ quiet: true });
    }, 2500);
    return () => clearInterval(timer);
  }, []);

  async function move(id, targetDay, before = null) {
    setDragged(null);
    setTarget(null);
    if (formDrafts[id]?.invalid) {
      setError("请先修正该地点的停留信息");
      return;
    }
    if (!busy && (await action("move_activity", { item_id: id, target_day: targetDay, before_item_id: before }))) {
      setFormDrafts((current) => {
        const next = { ...current };
        delete next[id];
        return next;
      });
    }
  }

  function dropProps(targetDay, before = null) {
    const key = `${targetDay}:${before || "end"}`;
    return {
      onDragOver: (event) => {
        if (!dragged || busy || uncertain) return;
        event.preventDefault();
        event.stopPropagation();
        event.dataTransfer.dropEffect = "move";
        setTarget(key);
      },
      onDragLeave: () => setTarget((current) => (current === key ? null : current)),
      onDrop: (event) => {
        event.preventDefault();
        event.stopPropagation();
        if (dragged && !busy && !uncertain && dragged !== before) move(dragged, targetDay, before);
      },
    };
  }

  if (!plan) {
    return (
      <div className="guided-page">
        {error ? <LoadError error={error} onRetry={() => setRevision((x) => x + 1)} /> : <p role="status">正在加载路线与预算审阅…</p>}
      </div>
    );
  }

  const state = plan.planning || {};
  const hotelIds = Array.isArray(state.selected_hotel) ? state.selected_hotel : [state.selected_hotel];
  const selectedHotels = hotelIds.map((id) => (state.hotel_candidates || []).find((hotel) => hotel.id === id)?.name).filter(Boolean);
  // 已确认生成路书的行程也允许在审核页继续修改，修改后路书自动同步最新安排。
  const editable = ["review", "confirmed"].includes(state.stage);
  const isConfirmed = state.stage === "confirmed";
  const days =
    Math.round((new Date(`${plan.end_date}T00:00:00Z`) - new Date(`${plan.start_date}T00:00:00Z`)) / 86400000) + 1;
  const lodgingOffer =
    !placeEditor && !invalidDraft && !uncertain && lodgingCompletionOffer(plan, days, edits.length ? preferredHotelItem : null);
  const editsTimetable = edits.some((edit) => !["update_budget", "acknowledge_purchase"].includes(edit.action));
  const items =
    !draftMaps && (editsTimetable || (state.day_departures && !state.optimized_timetable)) && plan.itinerary?.length
      ? previewSchedule(plan, day)
      : (plan.itinerary || []).filter((item) => item.day === day);
  const departureForm = `day-departure-${day}`;
  const previousEnd = plan.itinerary?.findLast((item) => item.day === day - 1);
  const mismatched = overnightMismatch(previousEnd, items[0]);
  const pending = (state.unscheduled_items || []).filter((item) =>
    item.pending_source || item.manual_pending || item.unscheduled_source === "system");
  // 小红书自动生成的行程采用最新规则，不显示旧规则提醒。
  const legacy = state.generation_mode !== "xhs_auto" && state.generation?.contract_version !== 3;
  const costs = audit?.budget;
  const guideText = state.guide_days?.find((section) => section.day === day)?.text;
  const mapHasDraftChanges = edits.some((edit) =>
    ["move_activity", "route_mode", "transport_stops", "review_place"].includes(edit.action)
  );
  const routeFrom = (id) => {
    const index = items.findIndex((item) => item.item_id === id);
    return (plan.routes || []).find(
      (route) => route.origin_item_id === id && route.destination_item_id === items[index + 1]?.item_id
    );
  };
  function selectRoute(route, mode) {
    action("route_mode", {
      origin_item_id: route.origin_item_id,
      destination_item_id: route.destination_item_id,
      travel_mode: mode,
    });
  }

  function editPlaces() {
    navigate(activitiesUrl);
  }

  function reloadPlan() {
    if (requestBusy.current) return;
    if ((pendingEdits.current.length || invalidDraft) && !window.confirm("刷新最新行程会放弃尚未保存的修改，是否继续？")) {
      return;
    }
    reloadLock.current = true;
    requestBusy.current = true;
    setBusy(true);
    setRevision((value) => value + 1);
  }

  function applyChatCommit(receipt) {
    if (!mounted.current || receipt.plan_version === savedVersion.current) return;
    if (pendingEdits.current.length || invalidDraft) {
      throw new Error("行程已保存，请先处理页面上的未保存修改后刷新。");
    }
    reloadPlan();
  }

  const issues = (audit?.issues || [])
    .filter((issue) => !HIDDEN_AUDIT_ISSUE_TYPES.has(issue.type))
    .map((issue, index) => ({ ...auditDestination(issue, plan), message: issue.message, index }));
  const isOnRoute = (issue) => issue.day >= 1 && issue.day <= days;
  function issueHints(matches) {
    return issues
      .filter(matches)
      .map((issue) => (
        <p className="review-issue-hint" key={issue.index} id={`review-issue-${issue.index}`} tabIndex={-1}>
          {issue.message}
        </p>
      ));
  }
  function issueAt(id) {
    return activeIssue?.id === id && <p className="review-issue-hint">{activeIssue.message}</p>;
  }

  async function confirmRemoveStop() {
    if (!pendingDeleteItem) return;
    const item = pendingDeleteItem;
    setPendingDeleteItem(null);
    if (!(await ensureSaved())) return;
    const targetItemId = resolveSavedItemId(savedPlan.current, item);
    if (!targetItemId) {
      setError("行程已更新，未找到对应地点，请刷新核对。");
      return;
    }
    void action("review_changes", {
      plan_version: savedVersion.current,
      operations: [{ action: "remove_activity", payload: { item_id: targetItemId } }],
    });
  }

  async function runOptimizeRoutes() {
    if (!(await ensureSaved())) return;
    if (!savedVersion.current) return;
    await action("optimize_routes", { plan_version: savedVersion.current });
  }

  async function runRecalculateRoutes() {
    if (!(await ensureSaved())) return;
    await action("recalculate_routes");
  }

  async function confirmItinerary() {
    if (!(await ensureSaved())) return;
    if (!audit) {
      setError("暂无审核结果，请刷新最新行程。");
      setFocusTarget({ id: "review-reload" });
      return;
    }
    if (await action("confirm")) navigate(`/plans/${encode(planId)}/sheet`);
  }

  function slot(before = null) {
    return (
      editable && (
        <div
          className={`review-drop-slot ${dragged ? "available" : ""} ${target === `${day}:${before || "end"}` ? "target" : ""}`}
          {...dropProps(day, before)}
        >
          {dragged ? "放在这里" : ""}
        </div>
      )
    );
  }

  function editTransportStops(event) {
    event.preventDefault();
    const form = event.currentTarget;
    if (!form.checkValidity()) return;
    const values = new FormData(form);
    const departure = values.get("departure_location").trim();
    const arrival = values.get("arrival_location").trim();
    if (departure && arrival) {
      action("transport_stops", {
        item_id: form.dataset.reviewForm,
        departure_location: departure,
        arrival_location: arrival,
      });
    }
  }

  // 点击左侧行程卡片时通知地图定位到该点，忽略卡片内按钮、表单与拖拽手柄操作。
  function handleStopCardClick(event, item, isPending) {
    if (isPending) return;
    if (event.target.closest("button, a, input, select, textarea, summary, label, form, .review-drag-handle")) {
      return;
    }
    if (window.getSelection?.()?.toString().trim()) return;
    setSelectedStopId(item.item_id);
    focusSeq.current += 1;
    setMapFocus({ itemId: item.item_id, seq: focusSeq.current });
  }

  // 点击地图上的坐标点时同步高亮并滚动到对应行程卡片。
  function handleSelectMapPoint(itemId) {
    setSelectedStopId(itemId);
    focusSeq.current += 1;
    setMapFocus({ itemId, seq: focusSeq.current });
    const cardNode = document.getElementById(`review-${itemId}`);
    if (cardNode) {
      cardNode.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  const activeMapData = draftMaps ? (draftMaps[day]?.points ? draftMaps[day] : null) : map?.points && !mapError ? map : null;

  function card(item, isPending = false) {
    const movable = editable && isMovableStop(item);
    const lodging = ["hotel", "hotel_anchor", "hotel_arrival"].includes(item.category);
    const meal = item.category === "food" && state.activities?.find((activity) => activity.id === item.reference_id)?.meal_type;
    const category =
      item.category === "food"
        ? { main: "正餐", dessert: "甜点" }[meal] || "餐饮（暂按正餐排程）"
        : categoryLabels[item.category];
    const reason = item.reason || state.generation?.stops?.find((stop) => stop.activity_id === item.reference_id)?.reason;
    const index = activeMapData?.points?.findIndex((p) => p.item_id === item.item_id) ?? -1;
    const hasThumb = PHOTO_CATEGORIES.has(item.category);
    const movableStops = items.filter((x) => isMovableStop(x));
    const movableIndex = movableStops.findIndex((x) => x.item_id === item.item_id);
    const isSelected = !isPending && selectedStopId === item.item_id;

    return (
      <article
        key={item.item_id}
        id={`review-${item.item_id}`}
        tabIndex={-1}
        onClick={(event) => handleStopCardClick(event, item, isPending)}
        className={`review-stop ${movable ? "movable" : "fixed"} ${dragged === item.item_id ? "dragging" : ""} ${!isPending && index >= 0 ? "is-locatable" : ""} ${isSelected ? "is-selected" : ""}`}
      >
        <div className="review-stop-main">
          <div className="review-stop-content">
            <div className="review-stop-heading">
              <span className="stop-number">{index >= 0 ? index + 1 : movable ? "⠿" : "•"}</span>
              <div>
                <strong>
                  {item.title}
                  {item.hotel_name && ` · ${item.hotel_name}`}
                </strong>
                <small>{item.location}</small>
              </div>
              {isPending && <small>{item.pending_source === "manual" || item.manual_pending
                ? "手动暂存" : item.pending_reason || item.unscheduled_reason || "系统备选"}</small>}
              <time>{isPending ? "备选池" : `${item.day_offset ? `次日+${item.day_offset} ` : ""}${item.time_of_day}`}</time>
              {editable && !isPending && !["end", "checkout"].includes(item.anchor_role) && !item.item_id.endsWith("-return") && (
                <button
                  type="button"
                  className="review-add-stop"
                  disabled={uncertain}
                  title={`在${item.title}后添加行程`}
                  aria-label={`在${item.title}后添加行程`}
                  onClick={() => setPlaceEditor({ item, replace: false })}
                >
                  <Plus size={15} aria-hidden="true" />
                </button>
              )}
              {movable && !busy && !uncertain && (
                <span
                  className="review-drag-handle"
                  draggable
                  title="拖动调整顺序"
                  onDragStart={(event) => {
                    event.dataTransfer.setData("text/plain", item.item_id);
                    event.dataTransfer.effectAllowed = "move";
                    event.dataTransfer.setDragImage(event.currentTarget.closest(".review-stop"), 24, 24);
                    setDragged(item.item_id);
                  }}
                  onDragEnd={() => {
                    setDragged(null);
                    setTarget(null);
                  }}
                >
                  <GripVertical size={17} aria-hidden="true" />
                </span>
              )}
            </div>

            {mismatched && item.item_id === items[0].item_id && (
              <p className="review-issue-hint" role="status">
                前一天结束地点（{previousEnd.hotel_name || previousEnd.arrival_location || previousEnd.location}）与今天出发地点不同，请核对衔接安排。
              </p>
            )}

            {editable && lodging && (
              <div>
                <button
                  type="button"
                  className="secondary-button"
                  style={{ minHeight: "32px", padding: "4px 12px", fontSize: "var(--text-xs)" }}
                  disabled={uncertain}
                  onClick={() => setPlaceEditor({ item, replace: true })}
                >
                  {item.lodging_pending ? "选择住宿" : "修改酒店"}
                </button>
              </div>
            )}

            {issueAt(`review-${item.item_id}`)}
            {issueHints((issue) => (issue.kind === "item" || issue.kind === "pending") && issue.id === item.item_id)}

            <p className="guided-item-meta">
              {[
                item.duration_minutes ? `约 ${item.duration_minutes} 分钟` : item.anchor_role && "起终点",
                category,
                item.category === "attraction"
                  ? item.ticket_required === false
                    ? "免票"
                    : item.estimated_cost > 0
                      ? `门票参考 ¥${item.estimated_cost}`
                      : "门票待定"
                  : null,
                item.category === "food"
                  ? item.place?.cost_per_person != null
                    ? `地图人均 ¥${item.place.cost_per_person}`
                    : "人均待定"
                  : null,
              ]
                .filter(Boolean)
                .join(" · ")}
            </p>

            {reason && reason !== "按每日顺序安排" && <p className="guided-item-tips">安排理由：{reason}</p>}
            {item.visit_tips && <p className="review-visit-note">注意事项：{item.visit_tips}</p>}

            {item.category === "intercity_transport" && (
              <>
                <p className="guided-note">
                  {transportLabels[(state.transport_candidates || []).find((candidate) => candidate.id === item.reference_id)?.kind] ||
                    "城际交通"}{" "}
                  · 出发：{item.location} → 到达：{item.arrival_location || "待确认"}
                  {!item.station_confirmed && " · 请确认实际车站 / 机场"}
                </p>
                {editable && (
                  <details className="guided-item-editor">
                    <summary>设置车站 / 机场接驳地点</summary>
                    <form
                      key={editorVersion}
                      data-review-form={item.item_id}
                      onChange={editTransportStops}
                      onSubmit={editTransportStops}
                    >
                      <label>
                        出发站 / 机场
                        <input
                          name="departure_location"
                          defaultValue={formDrafts[item.item_id]?.values.departure_location ?? (item.station_confirmed ? item.location : "")}
                          required
                          maxLength={200}
                          disabled={uncertain}
                          placeholder="例如：上海虹桥站"
                        />
                      </label>
                      <label>
                        到达站 / 机场
                        <input
                          name="arrival_location"
                          defaultValue={
                            formDrafts[item.item_id]?.values.arrival_location ?? (item.station_confirmed ? item.arrival_location : "")
                          }
                          required
                          maxLength={200}
                          disabled={uncertain}
                          placeholder="例如：杭州东站"
                        />
                      </label>
                      <button disabled={busy || uncertain}>应用接驳地点</button>
                    </form>
                  </details>
                )}
              </>
            )}

            {item.place?.image_cache_key && (
              <details className="review-place-map">
                <summary>查看地点地图</summary>
                <img src={apiUrl(`/api/maps/images/${item.place.image_cache_key}`)} alt={`${item.title}的位置地图`} loading="lazy" />
              </details>
            )}
          </div>

          {hasThumb && (
            <div className="review-stop-thumb">
              <PlacePhoto item={item} />
            </div>
          )}
        </div>

        {movable && !isPending && (
          <ActivityDetailsEditor
            key={`${item.item_id}-${editorVersion}`}
            item={item}
            draft={formDrafts[item.item_id]}
            busy={busy || uncertain}
            live
            onEdit={(id, details) => action("update_activity", { activity_id: id, ...details })}
          />
        )}

        {movable && (
          <div className="review-card-controls">
            {isPending ? (
              <button type="button" disabled={busy || uncertain} onClick={() => move(item.item_id, day)}>
                加入第 {day} 天
              </button>
            ) : (
              <>
                {movableIndex > 0 && (
                  <button
                    type="button"
                    disabled={busy || uncertain}
                    onClick={() => move(item.item_id, day, movableStops[movableIndex - 1].item_id)}
                  >
                    <ArrowUp size={12} aria-hidden="true" /> 上移
                  </button>
                )}
                <select
                  aria-label={`移动${item.title}至其他日期`}
                  value=""
                  disabled={busy || uncertain}
                  onChange={(e) => {
                    if (e.target.value) move(item.item_id, Number(e.target.value));
                  }}
                >
                  <option value="">移到其他天…</option>
                  {Array.from({ length: days }, (_, n) => n + 1)
                    .filter((n) => n !== day)
                    .map((n) => (
                      <option key={n} value={n}>
                        第 {n} 天
                      </option>
                    ))}
                </select>
                <button type="button" disabled={busy || uncertain} onClick={() => move(item.item_id, null)}>
                  <BookmarkMinus size={12} aria-hidden="true" /> 移至备选池
                </button>
                {!item.anchor_role && !state.purchases?.some((record) => record.reference_id === item.reference_id) && (
                  <button
                    type="button"
                    className="is-danger-action"
                    disabled={busy || uncertain || invalidDraft}
                    onClick={() => setPendingDeleteItem(item)}
                  >
                    <Trash2 size={12} aria-hidden="true" /> 删除地点
                  </button>
                )}
              </>
            )}
          </div>
        )}
      </article>
    );
  }

  return (
    <div
      className="guided-page review-page"
      aria-busy={busy}
      onChangeCapture={(event) => {
        if (reloadLock.current) return;
        const form = event.target.closest("form");
        if (form?.dataset.reviewForm) {
          const values = Object.fromEntries(new FormData(form));
          const invalid =
            !form.checkValidity() ||
            (form.id === "review-budget" && !validMoney(values.budget)) ||
            (Object.hasOwn(values, "departure_location") &&
              (!values.departure_location.trim() || !values.arrival_location.trim()));
          const field = [...form.elements].find((input) => input.validity && !input.validity.valid)?.name || event.target.name;
          setFormDrafts((current) => ({ ...current, [form.dataset.reviewForm]: { values, invalid, field, day } }));
        }
      }}
    >
      <fieldset disabled={busy} className="review-fieldset">
      {selectedHotels.length > 0 && <p className="guided-note">住宿 · {selectedHotels.join("、")}</p>}
      {(state.generation_warnings || []).map((warning) => (
        <p key={warning} className="guided-note" role="status">{warning}</p>
      ))}
      <div className="review-workspace">
        {pendingDeleteItem && (
          <ConfirmDialog
            title="删除地点"
            message={`确定从行程中移除「${pendingDeleteItem.title}」吗？移除后会重新计算当日路线与时间。`}
            confirmLabel="确认删除"
            danger
            busy={busy}
            onCancel={() => setPendingDeleteItem(null)}
            onConfirm={confirmRemoveStop}
          />
        )}
        {placeEditor && (
          <ReviewPlaceDialog
            {...placeEditor}
            planId={planId}
            api={api}
            onClose={() => setPlaceEditor(null)}
            onApply={async (payload) => {
              if (!(await action("review_place", payload))) return;
              if (payload.category === "hotel") {
                setPreferredHotelItem(payload.replace ? payload.item_id : `guided-${placeEditor.item.day}-${payload.activity_id}`);
              }
              setPlaceEditor(null);
            }}
          />
        )}
        {lodgingOffer && dismissedHotel !== lodgingOffer.reference_id && (
          <LodgingCompletionDialog
            key={lodgingOffer.reference_id}
            hotel={lodgingOffer}
            busy={busy}
            error={error}
            onClose={() => setDismissedHotel(lodgingOffer.reference_id)}
            onConfirm={async () => {
              const completion = { action: "complete_lodging", payload: { activity_id: lodgingOffer.reference_id } };
              if (
                await action("review_changes", {
                  operations: [...edits, completion],
                  plan_version: savedVersion.current,
                })
              ) {
                setDismissedHotel(lodgingOffer.reference_id);
              }
            }}
          />
        )}

        <div className="review-top-bar">
          <header className="guided-header">
            <Link to="/">← 返回首页</Link>
            <span className="editorial-kicker">CHAPTER 03 · 路线审阅</span>
            <h1>{plan.destination} · 路线与预算审核</h1>
            <p className="guided-head-meta">
              <span>
                <CalendarDays size={13} aria-hidden="true" />
                {plan.start_date} 至 {plan.end_date}
              </span>
              <span>
                <Users size={13} aria-hidden="true" />
                {plan.travelers} 人
              </span>
            </p>
          </header>
          <div className="review-top-actions">
            {!isConfirmed ? (
              <button type="button" className="primary-button" disabled={busy} onClick={confirmItinerary}>
                确认并生成行程单
              </button>
            ) : state.needs_replan ? null : (
              <Link className="primary-button" to={`/plans/${encode(planId)}/sheet`}>
                查看行程单
              </Link>
            )}
          </div>
        </div>

        <nav className="guided-steps" aria-label="规划步骤">
          <button
            type="button"
            className="complete"
            disabled={busy || uncertain || !state.selected_transport?.outbound}
            onClick={editPlaces}
          >
            ✓ 2 选活动与攻略
          </button>
          <button type="button" className="active" aria-current="step">
            3 审核路线
          </button>
        </nav>

        <ReviewAssistant
          key={planId}
          api={api}
          planId={planId}
          planVersion={savedVersion.current}
          destination={plan.destination}
          day={day}
          undoCard={undoCard}
          disabled={busy || uncertain || edits.length > 0 || invalidDraft || !editable}
          retryDraftId={retryDraftId}
          onEdit={startChatEdit}
          onUndo={(payload) => submitChatEdit("undo", payload)}
          onDraft={(payload) => submitChatEdit("draft", payload)}
          onCommit={applyChatCommit}
        />

        {editable && (
          <div className="review-save-bar" role="status">
            <span className="review-save-status">
              <span className={`review-save-dot ${edits.length || invalidDraft ? "is-dirty" : ""}`} aria-hidden="true" />
              <span>{edits.length || invalidDraft ? "修改将自动保存，或点击右侧立即同步。" : "所有修改已保存"}</span>
            </span>
            <div className="review-save-controls">
              <button
                id="review-save"
                type="button"
                className="secondary-button"
                disabled={busy || uncertain || !edits.length}
                onClick={() => saveChanges()}
              >
                立即保存
              </button>
            </div>
          </div>
        )}

        {issueHints((issue) => !isOnRoute(issue) && issue.kind !== "pending" && (issue.kind !== "purchase" || !editable))}
        {error && (
          <p className="guided-error" role="alert">
            {error}
          </p>
        )}
        {(state.activities || [])
          .filter((item) => item.choice !== "exclude" && item.place_error)
          .map((item) => (
            <p key={item.id} className="guided-note" role="status">
              {item.name}：{item.place_error}
            </p>
          ))}
        {Object.entries(state.lodging_search_errors || {}).map(([area, reason]) => (
          <p key={area} className="guided-note" role="status">
            {area}住宿查询失败：{reason}
          </p>
        ))}
        {notice && (
          <p role="status" className="guided-note">
            {notice}
            {notice.includes("列表") && (
              <button type="button" onClick={() => refreshAfterCommit(refreshPlans, setNotice)}>
                刷新列表
              </button>
            )}
          </p>
        )}
        <BusyStatus task={busy ? "正在保存、计算路线与更新审核" : ""} />
        {(uncertain || !audit) && (
          <div id="review-reload" className="guided-error">
            <p>行程状态需要同步，请先刷新最新行程。</p>
            <button type="button" onClick={reloadPlan}>
              刷新最新行程
            </button>
          </div>
        )}
        {legacy && (
          <p className="guided-error">
            这是旧规则生成的行程，可能包含重复地点或旧分类。重新生成将按最新规则整理。
          </p>
        )}

        <div className="review-day-toolbar">
          <nav className="review-day-nav" aria-label="选择行程日期">
            {Array.from({ length: days }, (_, n) => n + 1).map((n) => {
              const count = issues.filter((issue) => issue.day === n).length;
              return (
                <button key={n} type="button" aria-pressed={day === n} onClick={() => setDay(n)}>
                  第 {n} 天{count > 0 && <small> · {count} 提示</small>}
                </button>
              );
            })}
          </nav>
          <details id="review-costs" className="review-costs">
            <summary>
              <Wallet size={15} aria-hidden="true" />
              预计费用 {costs && <strong>¥{costs.estimated_total}</strong>}
            </summary>
            <div className="review-cost-popover">
              {issueAt("review-budget")}
              <p className="guided-note">已知费用及实际支出，不含价格待定项。</p>
              {costs && (
                <>
                  <div className="review-cost-table">
                    <table>
                      <thead>
                        <tr>
                          <th>项目</th>
                          <th>计价依据</th>
                          <th>来源</th>
                          <th>金额（元）</th>
                        </tr>
                      </thead>
                      <tbody>
                        {costs.items.map((item, index) => (
                          <tr key={`${item.reference_id}-${index}`}>
                            <td>
                              {item.label}
                              {item.retained_expense && "（已支付，已移出行程）"}
                            </td>
                            <td>{item.basis || "—"}</td>
                            <td>{item.purchased ? "实际支付" : item.source || "用户记录"}</td>
                            <td>
                              {item.purchased
                                ? item.actual_total
                                : item.cost_unknown
                                  ? "未知 · 不计入"
                                  : item.counted_total}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  <p>
                    <strong>已知费用合计 ¥{costs.estimated_total}</strong> ·{" "}
                    {Number(plan.budget) > 0 ? `总预算 ¥${plan.budget}` : "总预算待定"}
                  </p>
                </>
              )}
              {editable && (
                <form
                  id="review-budget"
                  data-review-form="budget"
                  className="review-budget-form"
                  onSubmit={(event) => {
                    event.preventDefault();
                    if (validMoney(budget)) action("update_budget", { budget: Number(budget) });
                  }}
                >
                  <label>
                    调整总预算（元）
                    <input
                      name="budget"
                      type="number"
                      min="0"
                      step="0.01"
                      required
                      value={budget}
                      disabled={uncertain}
                      onChange={(event) => {
                        setBudget(event.target.value);
                        if (validMoney(event.target.value)) action("update_budget", { budget: Number(event.target.value) });
                      }}
                    />
                  </label>
                  <button disabled={busy || uncertain || !validMoney(budget)}>应用预算调整</button>
                </form>
              )}
            </div>
          </details>
        </div>

        {/* 核心工作区：左时间轴 + 右固定吸顶地图 */}
        <div className="review-split">
          <div className="review-main-col">
            <div className="review-day-overview">
              <strong>第 {day} 天</strong>
              <span>{items.filter(isMovableStop).length} 个停留地点</span>
              <span>活动 {items.filter(isMovableStop).reduce((sum, x) => sum + (x.duration_minutes || 0), 0)} 分钟</span>
              <span>
                交通{" "}
                {(plan.routes || [])
                  .filter((r) => items.some((x) => x.item_id === r.origin_item_id))
                  .reduce((sum, r) => sum + (r.duration_minutes || 0), 0)}{" "}
                分钟
              </span>
            </div>

            {issueHints((issue) => issue.kind === "day" && issue.day === day)}

            {editable && canSetDeparture(items[0]) && (
              <form
                className="review-departure"
                id={departureForm}
                key={`${departureForm}-${editorVersion}`}
                data-review-form={departureForm}
                onSubmit={(event) => event.preventDefault()}
              >
                <label>
                  <span>
                    <Clock3 size={16} aria-hidden="true" />
                    当天出发时间
                  </span>
                  <input
                    name="time"
                    type="time"
                    required
                    disabled={uncertain}
                    defaultValue={formDrafts[departureForm]?.values.time ?? items[0].time_of_day}
                    onChange={(event) => {
                      if (event.target.validity.valid) action("day_departure", { day, time: event.target.value });
                    }}
                  />
                </label>
                {issueAt(departureForm)}
              </form>
            )}

            {guideText && (
              <blockquote className="review-guide-excerpt">
                <strong>当天攻略原文</strong>
                <p>{guideText}</p>
              </blockquote>
            )}

            <section className="review-today" id="review-today" tabIndex={-1}>
              <h2>
                当天行程 <small>{items.filter((x) => isMovableStop(x)).length} 个停留地点</small>
              </h2>
              {busy && (
                <p role="status" className="guided-note">
                  正在保存、计算路线与更新审核…
                </p>
              )}
              <div className="review-day-list">
                {items.map((item) => {
                  const route = routeFrom(item.item_id);
                  return (
                    <React.Fragment key={item.item_id}>
                      {isMovableStop(item) && slot(item.item_id)}
                      {card(item)}
                      {route && (
                        <div className="review-route-leg">
                          <span>↓ {route.station_transfer ? "车站 / 机场接驳" : "前往下一站"}</span>
                          <select
                            aria-label={`${item.title}至下一站的交通方式`}
                            value={route.travel_mode || "TRANSIT"}
                            disabled={busy || uncertain || !editable}
                            onChange={(e) => selectRoute(route, e.target.value)}
                          >
                            {Object.entries(modes).map(([value, label]) => (
                              <option key={value} value={value} disabled={!route.route_options?.[value]?.success}>
                                {label}
                                {route.route_options?.[value]?.success
                                  ? ` · ${
                                      route.route_options[value].duration_minutes ??
                                      Math.ceil(parseFloat(route.route_options[value].duration) / 60)
                                    } 分钟 · ${route.route_options[value].fare == null ? "费用未知" : `¥${route.route_options[value].fare}`}`
                                  : " · 暂无路线"}
                              </option>
                            ))}
                          </select>
                          <small>
                            {route.duration_minutes} 分钟
                            {route.distance_meters != null && ` · ${(route.distance_meters / 1000).toFixed(1)} 公里`}
                            {route.fare != null && route.source === "高德地图" && ` · 参考费用 ¥${route.fare}`}
                            {route.source === "provisional_estimate" && " · 临时估算"}
                          </small>
                          {route.error ? (
                            <p role="status">{route.error}</p>
                          ) : (
                            Object.entries(route.route_options || {})
                              .filter(([, option]) => !option.success && option.message)
                              .map(([mode, option]) => (
                                <small key={mode}>
                                  {modes[mode]}：{option.message}
                                </small>
                              ))
                          )}
                        </div>
                      )}
                    </React.Fragment>
                  );
                })}
                {slot()}
              </div>
            </section>

            <aside
              className={`review-pending ${pendingOpen ? "is-open" : "is-collapsed"} ${target === "null:end" ? "target" : ""}`}
              {...(editable ? dropProps(null) : {})}
            >
              <div className="review-pending-header">
                <h2 className="review-pending-heading">
                  <button
                    type="button"
                    className="review-pending-toggle"
                    aria-expanded={pendingOpen}
                    aria-controls="review-pending-body"
                    onClick={() => setPendingOpen((open) => !open)}
                  >
                    <span className="review-pending-title">
                      <span>备选池</span>
                      <small>{pending.length}</small>
                    </span>
                    <span className="review-pending-toggle-hint">
                      <span>{dragged ? "拖放至此暂存" : pendingOpen ? "收起" : "展开"}</span>
                      <ChevronDown size={16} aria-hidden="true" className="review-pending-chevron" />
                    </span>
                  </button>
                </h2>
              </div>
              {pendingOpen && (
                <div id="review-pending-body" className="review-pending-body">
                  <p className="guided-note">暂时不去的地点可以先放在这里，切换日期后随时加回行程。</p>
                  {pending.length ? (
                    <div className="review-pending-list">{pending.map((item) => card(item, true))}</div>
                  ) : (
                    <div className="review-pending-empty">暂无备选地点 · 可把卡片拖拽或移至此处暂存</div>
                  )}
                </div>
              )}
            </aside>
          </div>

          <aside className="review-map-col">
            <section className="review-map-panel" aria-label={`第${day}天的路线地图`}>
              <div className="review-map-caption">
                <strong>第 {day} 天行程路线图</strong>
                <span>点击左侧卡片可定位站点</span>
              </div>
              {draftMaps ? (
                draftMaps[day]?.points ? (
                  <RouteMap
                    data={draftMaps[day]}
                    items={items}
                    routes={plan.routes || []}
                    selectedItemId={selectedStopId}
                    focusRequest={mapFocus}
                    onSelectPoint={handleSelectMapPoint}
                    onResetFocus={() => {
                      setSelectedStopId(null);
                      setMapFocus(null);
                    }}
                  />
                ) : (
                  <div className="review-map-placeholder">当天草稿暂无可用地图</div>
                )
              ) : mapBusy ? (
                <div className="review-map-placeholder" role="status">
                  正在读取当天路线地图…
                </div>
              ) : map?.points && !mapError ? (
                <RouteMap
                  data={map}
                  items={items}
                  routes={plan.routes || []}
                  selectedItemId={selectedStopId}
                  focusRequest={mapFocus}
                  onSelectPoint={handleSelectMapPoint}
                  onResetFocus={() => {
                    setSelectedStopId(null);
                    setMapFocus(null);
                  }}
                />
              ) : (
                <div className="review-map-placeholder" role="status">
                  {mapError || "确认地点后显示路线地图"}
                </div>
              )}
              {mapHasDraftChanges && <p className="guided-note">当前地图显示已保存的路线，保存后自动更新。</p>}
              {mapError && (
                <button type="button" disabled={mapBusy} onClick={() => setMapRevision((x) => x + 1)}>
                  重试当天地图
                </button>
              )}
              {map?.warnings?.map((warning) => (
                <p key={warning} className="guided-note">
                  {warning}
                </p>
              ))}
            </section>
          </aside>
        </div>

        <section className="review-footer">
          {!editable && (
            <div id="confirmed-repair">
              <button type="button" disabled={busy} onClick={editPlaces}>
                返回编辑行程
              </button>
            </div>
          )}
          {editable && (
            <>
              <div id="review-route-tools" className="guided-actions">
                <button
                  type="button"
                  className="secondary-button"
                  disabled={busy || uncertain || invalidDraft || !savedVersion.current}
                  onClick={runOptimizeRoutes}
                >
                  <Route size={14} aria-hidden="true" /> 按高德耗时重排行程
                </button>
                <button
                  type="button"
                  className="secondary-button"
                  disabled={busy || uncertain || invalidDraft}
                  onClick={runRecalculateRoutes}
                >
                  <RefreshCw size={14} aria-hidden="true" /> 重新计算路线与审核
                </button>
                <span className="guided-note">重排只优化当天顺路顺序，保留固定班次与饭点约束。</span>
              </div>

              <details id="review-replan-tools" className="review-more-tools">
                <summary>更多操作：补充攻略、重新生成或重选交通</summary>
                <div className="guided-actions">
                  <button type="button" className="secondary-button" disabled={busy || uncertain} onClick={editPlaces}>
                    补充攻略地点或住宿
                  </button>
                  <button
                    type="button"
                    className="secondary-button"
                    disabled={busy || uncertain || invalidDraft}
                    onClick={() => navigate(activitiesUrl)}
                  >
                    按攻略重新匹配并生成
                  </button>
                  <button
                    type="button"
                    className="secondary-button"
                    disabled={busy || uncertain}
                    onClick={async () => {
                      if (await action("candidates")) navigate(`/plans/${encode(planId)}/planning`);
                    }}
                  >
                    重新比较交通
                  </button>
                </div>
              </details>

              {issues
                .filter((issue) => issue.kind === "purchase")
                .map((issue) => {
                  const record = (state.purchases || []).find((purchase) => purchase.reference_id === issue.id);
                  if (!record) return null;
                  return (
                    <div key={issue.index} id={`review-issue-${issue.index}`} className="guided-issues">
                      <p>
                        {record.label} 已支付 ¥{record.actual_total}，当前已不在行程中。可确认保留该笔支出，此操作不办理退票或退款。
                      </p>
                      <button
                        type="button"
                        disabled={busy || uncertain}
                        onClick={() => action("acknowledge_purchase", { reference_id: record.reference_id })}
                      >
                        确认变更并保留支出
                      </button>
                      <button type="button" disabled={busy || uncertain} onClick={editPlaces}>
                        返回重新选择
                      </button>
                    </div>
                  );
                })}
            </>
          )}

          <div className="guided-primary-actions">
            <span className="guided-note">
              {!isConfirmed
                ? "路线满意后点击页首「确认并生成行程单」，即可获得可打印、可查看的沉浸式路书。"
                : "行程已生成路书，仍可随时在此调整并保存，修改会自动同步到路书。"}
            </span>
          </div>
        </section>
      </div>
      </fieldset>
    </div>
  );
}
