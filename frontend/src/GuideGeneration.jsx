import React, { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import {
  ArrowUp,
  Check,
  ChevronDown,
  CircleAlert,
  Compass,
  Paperclip,
  RotateCcw,
  SlidersHorizontal,
  Sparkles,
  X,
} from "lucide-react";
import ModelPicker from "./ModelPicker";
import { watchGenerationSocket } from "./generationSocket";

// 用持久化任务模式选择步骤，刷新或重连后仍显示同一张图。
const autoStages = {
  xhs_coordinator: "检查往返交通和旅行需求",
  xhs_harvest: "采集综合攻略",
  xhs_locate_places: "定位候选",
  xhs_cluster_and_order: "分配每日景点",
  xhs_select_hotels: "安排住宿",
  xhs_pre_meal_route_audit: "核对无餐路线",
  xhs_select_dining_anchors: "确定用餐锚点",
  xhs_mount_dining: "安排餐厅",
  xhs_final_audit: "复核日程和预算",
};

const steps = [
  "检查旅行需求",
  "识别攻略地点",
  "查找真实地点并匹配候选",
  "整理住宿与地点",
  "准备每日安排",
  "安排每日行程",
  "计算路线",
  "检查时间和预算",
];
const stages = {
  queued: "等待生成",
  starting: "准备生成",
  coordinator: steps[0],
  generate_guide: steps[1],
  guide_agent: steps[1],
  activity_agent: steps[1],
  search_places: steps[2],
  place_search_agent: steps[2],
  place_match_agent: steps[2],
  default_choices: steps[3],
  prepare_draft: steps[4],
  itinerary_agent: steps[5],
  route_agent: steps[6],
  schedule_agent: steps[6],
  audit_agent: steps[7],
};
const isRunning = (job) => ["queued", "running"].includes(job?.status);

function resolveJobStartMs(planId, job, fallbackMs) {
  const serverTime = job?.created_at ? Date.parse(job.created_at) : NaN;
  if (Number.isFinite(serverTime)) return serverTime;
  const key = job?.job_id ? `guide-job-start:${planId}:${job.job_id}` : null;
  if (key) {
    try {
      const stored = Number(sessionStorage.getItem(key));
      if (Number.isFinite(stored) && stored > 0) return stored;
      const start = fallbackMs || Date.now();
      sessionStorage.setItem(key, String(start));
      return start;
    } catch {
      // Fall through when browser storage is unavailable.
    }
  }
  return fallbackMs || Date.now();
}

function sampleGuidesFor(destination = "") {
  const city = destination.trim();
  const hangzhou = {
    label: "填入杭州 3 日漫游示例",
    text: "第一天上午游览西湖断桥残雪，中午去楼外楼吃杭帮菜，下午去雷峰塔看日落，住西湖湖畔酒店。\n第二天早上参观灵隐寺，下午逛法喜寺和龙井村喝茶。\n第三天上午逛河坊街和南宋御街，下午返程。",
  };
  const general = city
    ? {
        label: `填入${city}轻松游示例`,
        text: `第一天上午逛${city}市中心地标景点，中午找一家本地特色餐厅吃饭，下午去${city}博物馆，晚上住在交通方便的市中心酒店。\n第二天上午去${city}热门历史文化街区散步拍照，下午去口碑咖啡馆歇脚，晚上打卡夜市美食。`,
      }
    : null;
  if (!city || city.includes("杭州")) {
    return [
      hangzhou,
      {
        label: "填入 2 日轻食慢游示例",
        text: "第一天游览西湖，中午吃片儿川，下午去中国茶叶博物馆，住湖畔酒店。\n第二天参观灵隐寺和西溪湿地。",
      },
    ];
  }
  return [general, hangzhou];
}

export default function GuideGeneration({
  api,
  planId,
  destination = "",
  tripDays,
  initialPace,
  hasItinerary,
  initialJobId,
  text,
  onText,
  onAttachmentChange,
  onComplete,
  onNeedsInput,
  disabled,
  onRunning,
}) {
  const [connection, setConnection] = useState("connecting");
  const [elapsed, setElapsed] = useState(0);
  const [mode, setMode] = useState("manual");
  const [pace, setPace] = useState(initialPace || "moderate");
  const [hotelStrategy, setHotelStrategy] = useState("single");
  const [model, setModel] = useState("");
  const [modelError, setModelError] = useState("");
  const [file, setFile] = useState(null);
  const [job, setJob] = useState(() => (initialJobId ? { job_id: initialJobId, status: "queued", stage: "queued" } : null));
  const [error, setError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [retry, setRetry] = useState(0);
  const submittingRef = useRef(false);
  const watchedJobId = useRef(initialJobId);
  const submissionError = useRef("");
  const localStartMs = useRef(null);
  const fileInput = useRef(null);
  const callbacks = useRef({ onComplete, onRunning, onNeedsInput });
  callbacks.current = { onComplete, onRunning, onNeedsInput };
  const active = submitting || isRunning(job);

  useEffect(() => {
    callbacks.current.onRunning?.(active);
  }, [active]);

  useEffect(() => {
    onAttachmentChange(Boolean(file));
    return () => onAttachmentChange(false);
  }, [file, onAttachmentChange]);

  useEffect(() => {
    return watchGenerationSocket(
      planId,
      (next) => {
        // Keep the queued indicator until the socket reports a job.
        if (submittingRef.current || (!next && watchedJobId.current)) return;
        if (isRunning(next)) watchedJobId.current = next.job_id;
        setJob(next);
        if (next?.mode === "xhs_auto" && (isRunning(next) || next.status === "failed")) {
          setMode("xhs_auto");
        }
        if (next?.status === "needs_input" && watchedJobId.current === next.job_id) {
          watchedJobId.current = null;
          callbacks.current.onNeedsInput?.();
        }
        if (next?.status === "completed" && watchedJobId.current === next.job_id) {
          watchedJobId.current = null;
          callbacks.current.onComplete();
          return;
        }
        setError(
          isRunning(next)
            ? ""
            : submissionError.current || (["failed", "needs_input"].includes(next?.status) ? next.error : "")
        );
      },
      setConnection
    );
  }, [api, planId, retry]);

  useEffect(() => {
    if (!active) {
      localStartMs.current = null;
      return;
    }
    const startMs = resolveJobStartMs(planId, job, localStartMs.current);
    const updateElapsed = () => setElapsed(Math.max(0, Math.floor((Date.now() - startMs) / 1000)));
    updateElapsed();
    const timer = setInterval(updateElapsed, 1000);
    return () => clearInterval(timer);
  }, [active, planId, job?.job_id, job?.created_at]);

  async function generate(resume = false) {
    if (submittingRef.current || active) return;
    submittingRef.current = true;
    submissionError.current = "";
    localStartMs.current = Date.now();
    setSubmitting(true);
    setError("");
    try {
      await new Promise((resolve) => requestAnimationFrame(() => setTimeout(resolve, 0)));
      const payload = mode === "xhs_auto"
        ? { mode, model, pace, hotel_strategy: hotelStrategy }
        : { text, model };
      if (mode === "manual" && file) {
        const data = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(reader.result);
          reader.onerror = () => reject(new Error("图片读取失败"));
          reader.readAsDataURL(file);
        });
        payload.image_base64 = String(data).split(",")[1];
      }
      const { job_id } = await api(`/api/plans/${encodeURIComponent(planId)}/generation${resume ? "?retry=true" : ""}`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      watchedJobId.current = job_id;
      const createdAt = new Date(localStartMs.current).toISOString();
      setJob({ job_id, mode, status: "queued", stage: "queued", created_at: createdAt });
      setRetry((x) => x + 1);
    } catch (cause) {
      submissionError.current = cause.message;
      setError(cause.message);
      setRetry((x) => x + 1);
    } finally {
      submittingRef.current = false;
      setSubmitting(false);
    }
  }

  const failed = job?.status === "failed";
  const needsInput = job?.status === "needs_input";
  const retryOriginal = failed && mode === (job?.mode || "manual");
  const stageLabels = job?.mode === "xhs_auto" ? { ...stages, ...autoStages } : stages;
  const progressSteps = job?.mode === "xhs_auto" ? Object.values(autoStages) : steps;
  const current = submitting ? -1 : progressSteps.indexOf(stageLabels[job?.stage]);
  const canGenerate = Boolean(model) && !active && !disabled && (mode === "xhs_auto" || ((file || text.trim()) && text.length <= 20000));
  const samples = sampleGuidesFor(destination);

  return (
    <section className="guide-studio" aria-labelledby="guide-generation-title">
      <header className="guide-studio-heading">
        <div>
          <span className="editorial-kicker">CHAPTER 02 · 攻略生成</span>
          <h2 id="guide-generation-title">根据攻略生成每日行程</h2>
        </div>
        <p className="guide-studio-sub">粘贴游记片段或直接上传截图，自动核对地图地点与路线耗时</p>
      </header>
      <div className={`guide-composer ${active ? "is-working" : ""}`}>
        <div role="group" aria-label="攻略生成方式">
          {[["xhs_auto", "小红书自动生成"], ["manual", "手动导入攻略"]].map(([value, label]) => (
            <button key={value} type="button" aria-pressed={mode === value}
              disabled={active} onClick={() => setMode(value)}>{label}</button>
          ))}
        </div>
        {hasItinerary && <p className="guided-note">重新生成成功后将覆盖现有行程编辑并重置预算明细。</p>}
        {mode === "xhs_auto" && (
          <fieldset disabled={active || disabled}>
            <legend>旅行需求</legend>
            <p>{destination} · {tripDays} 天</p>
            <label>步调
              <select value={pace} onChange={(event) => setPace(event.target.value)}>
                <option value="relaxed">轻松</option><option value="moderate">标准</option><option value="active">紧凑</option>
              </select>
            </label>
            <label>住宿
              <select value={hotelStrategy} onChange={(event) => setHotelStrategy(event.target.value)}>
                <option value="single">单酒店</option><option value="multi">多酒店</option>
              </select>
            </label>
          </fieldset>
        )}
        <div hidden={mode !== "manual"}>
        <label className="guide-input-label" htmlFor="guide-input">
          攻略文字
        </label>
        <textarea
          id="guide-input"
          rows="5"
          disabled={active || disabled || Boolean(file)}
          value={text}
          onChange={(event) => onText(event.target.value)}
          placeholder={
            file
              ? "已添加攻略图片，将优先识别图片中的内容"
              : "粘贴你的旅行攻略…\n例如想去的景点、收藏的小店、想住的区域，或一段小红书笔记。"
          }
        />
        {!file && (
          <div className="guide-samples" aria-label="快捷示例攻略">
            <span className="guide-samples-label">手头暂无攻略？</span>
            {samples.map((sample) => (
              <button
                key={sample.label}
                type="button"
                className="guide-sample-chip"
                disabled={active || disabled}
                onClick={() => onText(sample.text)}
              >
                <Sparkles size={13} aria-hidden="true" />
                {sample.label}
              </button>
            ))}
          </div>
        )}
        {file && (
          <div className="guide-attachment">
            <Paperclip size={14} />
            <span>{file.name}</span>
            <button
              type="button"
              aria-label="移除图片"
              disabled={active || disabled}
              onClick={() => {
                setFile(null);
                fileInput.current.value = "";
              }}
            >
              <X size={14} />
            </button>
          </div>
        )}
        </div>
        <div className="guide-composer-toolbar">
          <input
            ref={fileInput}
            className="guide-file-input"
            type="file"
            aria-label="攻略图片"
            accept="image/*"
            disabled={active || disabled}
            onChange={(event) => {
              const next = event.target.files?.[0];
              if (next && (!next.type.startsWith("image/") || next.size > 10 * 1024 * 1024)) {
                setError("请选择不超过 10 MB 的图片");
                event.target.value = "";
                return;
              }
              setFile(next || null);
            }}
          />
          <button
            className="secondary-button"
            type="button"
            disabled={active || disabled}
            hidden={mode !== "manual"}
            onClick={() => fileInput.current.click()}
          >
            <Paperclip size={16} aria-hidden="true" />
            添加攻略图片
          </button>
          <button
            className="primary-button"
            type="button"
            disabled={!canGenerate}
            onClick={() => generate()}
            aria-label={failed || needsInput ? "重新识别并生成" : "生成每日行程"}
          >
            {active ? <span className="generation-spinner" /> : <ArrowUp size={16} aria-hidden="true" />}
            <span>{active ? "正在编排行程…" : failed || needsInput ? "重新生成" : "生成行程"}</span>
          </button>
        </div>
        <details className="guide-advanced" open={Boolean(modelError) || undefined}>
          <summary>
            <SlidersHorizontal size={13} aria-hidden="true" />
            {modelError
              ? "高级设置 · AI 模型加载失败"
              : model
                ? `高级设置 · AI 模型（${model.split("/").at(-1)}）`
                : "高级设置 · 正在加载 AI 模型…"}
          </summary>
          <ModelPicker api={api} model={model} onChange={setModel} onError={setModelError} disabled={active || disabled} />
        </details>
      </div>
      {modelError && (
        <p role="alert" className="guided-error">
          AI 模型列表加载失败（{modelError}），请刷新页面或检查后端服务后再生成。
        </p>
      )}
      <p className="guide-composer-hint">支持文字或图片（最大 10 MB） · 自动匹配地图地点、计算路程与核算预算</p>
      {job?.job_id && (
        <Link
          className="back-link"
          to={`/logs?job_id=${encodeURIComponent(job.job_id)}&run_id=${encodeURIComponent(job.job_id)}`}
        >
          查看本次生成日志
        </Link>
      )}
      {mode === "manual" && text.length > 20000 && (
        <p role="alert" className="guided-note">
          攻略文字超过 20,000 字，请精简后再生成。
        </p>
      )}
      {disabled && !active && <p className="guided-note">请先等待当前修改完成后再生成。</p>}
      {job?.warning && <p role="status" className="guided-note">{job.warning}</p>}
      {(active || error) && (
        <div className={`guide-response ${error && !active ? "has-error" : ""}`}>
          <span className="guide-response-avatar">
            {error && !active ? <CircleAlert size={18} /> : <Compass size={19} />}
          </span>
          <div className="guide-response-body">
            {active && (
              <>
                <div className="guide-status" role="status" aria-live="polite">
                  <strong className="guide-thinking">
                    {submitting ? "正在提交攻略" : stageLabels[job?.stage] || "正在处理攻略"}
                  </strong>
                  <span className="guide-pulse" aria-hidden="true" />
                </div>
                <p className="guide-status-meta">
                  已用时 {elapsed} 秒{!submitting && connection !== "connected" && " · 正在连接进度服务"}
                </p>
                <details className="guide-process">
                  <summary>
                    查看执行过程
                    <span className="guide-process-badge">
                      {current >= 0
                        ? `第 ${current + 1}/${progressSteps.length} 步 · ${progressSteps[current]}`
                        : submitting
                          ? "正在提交"
                          : stageLabels[job?.stage] || "准备中"}
                    </span>
                    <ChevronDown size={14} />
                  </summary>
                  {current < 0 && (
                    <p className="guide-process-preface">
                      {submitting
                        ? "正在提交攻略并创建后台任务…"
                        : job?.stage === "queued"
                          ? "任务已入队，正在等待后台 Worker 领取并开始第 1 步…"
                          : "正在初始化规划流程，即将进入第 1 步…"}
                    </p>
                  )}
                  <ol>
                    {progressSteps.map((label, index) => (
                      <li
                        key={label}
                        className={index < current ? "done" : index === current ? "current" : ""}
                        aria-current={index === current ? "step" : undefined}
                      >
                        <span className="guide-step-marker">{index < current ? <Check size={12} /> : index + 1}</span>
                        {label}
                        {index === current && <span className="guide-step-state">处理中</span>}
                      </li>
                    ))}
                  </ol>
                </details>
                <p className="guide-response-note">可以刷新页面，回来后会自动续接进度。</p>
              </>
            )}
            {error && !active && (
              <div role="alert">
                <strong>{needsInput ? "暂时无法生成行程" : "这次生成未能完成"}</strong>
                <p>
                  {needsInput
                    ? "可补充城市、区县或地点全名后重新生成。"
                    : mode === "xhs_auto"
                      ? "本次失败保留了原行程。重试会沿用上次设置，调整设置后请点击生成行程。"
                      : "你的攻略还在，原行程不会因本次失败被覆盖。可以重新尝试生成。"}
                </p>
                <details className="guide-error-detail">
                  <summary>查看错误详情</summary>
                  <p>{error}</p>
                  {job?.job_id && <small>任务编号：{job.job_id}</small>}
                </details>
                <div className="guide-recovery">
                  <button type="button" disabled={!canGenerate} onClick={() => generate(retryOriginal)}>
                    <RotateCcw size={14} />
                    {retryOriginal ? "重试生成" : "重新生成"}
                  </button>
                </div>
              </div>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
