"""FastAPI HTTP adapter for the travel planner API."""
from __future__ import annotations

import asyncio
import json
import logging
import argparse
import traceback
import uuid
import base64
import re
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from fastapi import WebSocket, WebSocketDisconnect, Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import ValidationError

from agent.planning.planner import run_planning_action
from agent.chat.review.contracts import DraftDecision, EditLink, Identifier, UndoRequest
from agent.chat.review.model_adapter import ModelAdapter
from agent.chat.review.workflow import ReviewWorkflow
from agent.planning.implementations.roadbook import generate_roadbook, roadbook_signature, roadbook_snapshot
from service.runtime_logs import event_entries, list_runs, read_run
from service.storage.travel_db import (
    delete_plan, get_plan, initialize_generation_storage,
    list_plan_summaries, save_plan,
)
from service.travel.itinerary_audit import audit_plan
from service.travel.guide import split_guide_days
from service.travel.planning import create_draft, itinerary_sheet
from service.travel.map_planning import day_map, roadbook_map
from service.storage import generation_queue, planning_jobs, review_undo
from service.travel.review import REVIEW_ACTIONS, save_review_action
from service.integrations.travel_amap import cached_place_photo_url, retry_amap_call
from service.mcp.server import amap_search_places
from service.storage.travel_db import read_map_cache
from service.utils.model_client import AVAILABLE_MODELS, create_model_client, validate_model
from observability import flush as flush_observability


# 兼容入口只开放已发布的同步动作，规划图新增的内部动作不会自动成为 HTTP 接口。
LEGACY_PLANNING_ACTIONS = frozenset({
    "acknowledge_purchase", "activities", "add_activity", "candidates", "choose_activities",
    "choose_candidates", "confirm", "day_departure", "draft", "edit_places", "exclude_activity", "guide",
    "move_activity", "optimize_routes", "purchase", "recalculate_routes", "resolve_place", "review_changes", "route_mode", "route_modes",
    "transport_stops", "update_activity", "update_budget",
})


def _public_plan(plan):
    planning = plan.get("planning") or {}
    if planning.get("guide_text") and "guide_days" not in planning:
        days, _ = split_guide_days(planning["guide_text"])
        plan = {**plan, "planning": {**planning, "guide_days": days}}
    if "routes" not in plan:
        return plan
    routes = []
    for route in plan.get("routes") or []:
        item = {key: value for key, value in route.items() if key not in {"legs", "route_options", "route_options_key"}}
        if route.get("route_options"):
            item["route_options"] = {
                mode: {key: option[key] for key in ("success", "duration", "duration_minutes", "fare",
                                                   "distance_meters", "message", "source") if key in option}
                for mode, option in route["route_options"].items() if isinstance(option, dict)
            }
        routes.append(item)
    return {**plan, "routes": routes}


def _result(data, error=None, error_status=500):
    return JSONResponse({"success": False, **error}, status_code=error_status) if error else {"success": True, **data}


def _require_local_log_request(request: Request) -> None:
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    origin = request.headers.get("origin", "")
    origin_host = origin.split("//")[-1].split(":")[0]
    if (not request.client or request.client.host not in local_hosts
            or request.url.hostname not in local_hosts
            or (origin and origin_host not in local_hosts)):
        raise HTTPException(status_code=403, detail="Runtime logs are available only on localhost.")


def _is_local_review_request(request: Request | None) -> bool:
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    if request is None:
        return False
    origin = request.headers.get("origin")
    try:
        return bool(request.client and request.client.host in local_hosts and request.url.hostname in local_hosts
                    and not any(name == "forwarded" or name.startswith("x-forwarded-") for name in request.headers)
                    and (not origin or urlsplit(origin).hostname in local_hosts))
    except ValueError:
        return False


def _require_local_review(request: Request) -> None:
    if not _is_local_review_request(request):
        raise HTTPException(status_code=403, detail="路线助手仅供本机开发联调。")


def create_app(server_file: Path, model: str = AVAILABLE_MODELS[0], *, review_enabled: bool = False,
               recover_jobs_on_startup: bool = False) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        try:
            # 建库、迁移和 Redis 探测都是同步 I/O，放到线程中执行，失败则中止应用启动。
            await asyncio.to_thread(initialize_generation_storage)
            # 命令行启动也要先验证依赖，确保 Redis 未就绪时不会提前修改中断任务的状态。
            if recover_jobs_on_startup:
                await asyncio.to_thread(planning_jobs.recover_jobs)
            yield
        finally:
            flush_observability()

    app = FastAPI(title="Travel Planner API", version="0.1", lifespan=lifespan)
    from service.api.request_logging import RequestLoggingMiddleware
    from service.api.xiaohongshu import router as xiaohongshu_router
    review = ReviewWorkflow(lambda: ModelAdapter(create_model_client(), model), get_plan) if review_enabled else None

    @app.middleware("http")
    async def api_headers(request: Request, call_next):
        if int(request.headers.get("content-length", "0") or 0) > 15 * 1024 * 1024:
            return JSONResponse({"success": False, "message": "Request body exceeds 15 MB"}, status_code=400)
        response = await call_next(request)
        response.headers["Access-Control-Allow-Methods"] = "GET,POST,DELETE,OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        if request.url.path.startswith("/api/logs/"):
            origin = request.headers.get("origin", "")
            if origin.split("//")[-1].split(":")[0] in {"127.0.0.1", "localhost", "::1"}:
                response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
            response.headers["Cache-Control"] = "no-store"
        else:
            response.headers["Access-Control-Allow-Origin"] = "*"
        return response

    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError):
        return JSONResponse({"success": False, "message": str(exc)}, status_code=400)

    @app.exception_handler(HTTPException)
    async def http_error_handler(request: Request, exc: HTTPException):
        return JSONResponse({"success": False, "message": str(exc.detail)}, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(Exception)
    async def server_error_handler(request: Request, exc: Exception):
        traceback.print_exc()
        return JSONResponse({"success": False, "message": str(exc)}, status_code=500)

    @app.options("/{path:path}")
    async def options():
        return {"ok": True}

    @app.get("/api/health")
    async def health():
        return {"ok": True, "model": model, "routes": ["plans", "planning"]}

    @app.get("/api/plans")
    def plans():
        data, error = list_plan_summaries()
        return _result({"plans": data}, error)

    @app.get("/api/plans/{plan_id}")
    def plan_detail(plan_id: str):
        data, error = get_plan(plan_id)
        return _result({"plan": _public_plan(data), "plan_version": planning_jobs.fingerprint(data)} if data is not None else {},
                       error, 404 if error and error.get("message") == "Travel plan not found." else 500)

    @app.delete("/api/plans/{plan_id}")
    def remove_plan(plan_id: str):
        deleted, error = delete_plan(plan_id)
        if error:
            return _result({}, error)
        if not deleted:
            raise HTTPException(status_code=404, detail="Travel plan not found.")
        return {"success": True}

    @app.post("/api/plans/drafts")
    def plan_draft(payload: dict = Body(...)):
        plan = create_draft(payload, uuid.uuid4().hex)
        save_plan(plan)
        return {"success": True, "plan": plan}


    @app.get("/api/plans/{plan_id}/planning/audit")
    def plan_audit(plan_id: str):
        plan, error = get_plan(plan_id)
        if error or plan is None:
            raise HTTPException(status_code=404, detail=(error or {}).get("message", "Plan not found"))
        return {"success": True, "audit": audit_plan(plan)}

    @app.post("/api/plans/{plan_id}/planning/places/search")
    def place_search(plan_id: str, payload: dict = Body(...)):
        plan, error = get_plan(plan_id)
        if error or plan is None:
            raise HTTPException(status_code=404, detail="Plan not found")
        query = payload.get("query")
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 100:
            raise ValueError("请输入 1–100 字的地点名称")
        result = retry_amap_call(amap_search_places, query.strip(), region_code=plan["destination"])
        if not result.get("success"):
            raise HTTPException(status_code=502, detail=result.get("message", "地点搜索失败"))
        return {"success": True, "places": result["places"]}

    @app.get("/api/plans/{plan_id}/planning/map")
    def plan_day_map(plan_id: str, day: int = 1, sheet: bool = False):
        plan, error = get_plan(plan_id)
        if error or plan is None:
            raise HTTPException(status_code=404, detail="Plan not found")
        return day_map(plan, day, include_sheet=True) if sheet else day_map(plan, day)

    @app.post("/api/plans/{plan_id}/planning/assistant")
    async def review_assistant(plan_id: str, request: Request, payload: dict = Body(...), stream: bool = False):
        async def reply() -> dict:
            if review is None:
                return {"status": "failed", "message": "路线助手暂未开放。", "blocks": []}
            try:
                return await review.message("local", plan_id, payload)
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None
            except ValueError as exc:
                if str(exc) in {"STALE_PLAN_VERSION", "REVIEW_RUN_CONFLICT"}:
                    raise HTTPException(status_code=409, detail=str(exc)) from None
                raise HTTPException(status_code=422, detail="路线助手请求格式无效。") from None

        if review is not None:
            _require_local_review(request)
        if not stream:
            return await reply()

        async def events():
            if review is not None:
                yield '{"type":"progress","data":{"status":"running"}}\n'
            try:
                result = await reply()
            except HTTPException as exc:
                result = {"status": "failed", "message": exc.detail, "blocks": [], "http_status": exc.status_code}
            yield json.dumps({"type": "result", "data": result}, ensure_ascii=False) + "\n"

        return StreamingResponse(events(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/plans/{plan_id}/planning/assistant/cancel")
    async def cancel_review_assistant(plan_id: str, request: Request, payload: dict = Body(...)):
        if review is None:
            raise HTTPException(status_code=404, detail="路线助手暂未开放。")
        _require_local_review(request)
        try:
            return await review.cancel("local", plan_id, payload)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            code = 409 if str(exc) in {"STALE_PLAN_VERSION", "REVIEW_RUN_CONFLICT"} else 422
            raise HTTPException(status_code=code, detail="问题已失效或请求格式无效。") from None

    @app.get("/api/plans/{plan_id}/planning/assistant")
    async def review_assistant_status(plan_id: str, request: Request, conversation_id: str, run_id: str | None = None):
        if review is None:
            raise HTTPException(status_code=404, detail="路线助手暂未开放。")
        _require_local_review(request)
        try:
            return await review.status("local", plan_id, conversation_id, run_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.get("/api/plans/{plan_id}/planning/assistant/history")
    async def review_assistant_history(plan_id: str, request: Request, conversation_id: Identifier | None = None):
        if review is None:
            raise HTTPException(status_code=404, detail="路线助手暂未开放。")
        _require_local_review(request)
        try:
            return await review.history("local", plan_id, conversation_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @app.post("/api/plans/{plan_id}/planning/assistant/draft")
    async def review_draft(plan_id: str, request: Request, payload: DraftDecision):
        """接收用户对已有草稿的决策。提交内容由会话取回，HTTP 请求只传草稿引用。"""
        if review is None:
            raise HTTPException(status_code=404, detail="路线助手暂未开放。")
        _require_local_review(request)
        try:
            return await review.decide("local", plan_id, payload)
        except planning_jobs.PlanConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None

    @app.get("/api/plans/{plan_id}/planning/assistant/undo")
    def review_undo_cards(plan_id: str, request: Request, conversation_id: Identifier):
        if review is None:
            raise HTTPException(status_code=404, detail="路线助手暂未开放。")
        _require_local_review(request)
        try:
            return {"cards": review_undo.cards(plan_id, "local", conversation_id)}
        except planning_jobs.PlanConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.post("/api/plans/{plan_id}/planning/assistant/undo")
    def undo_review_edit(plan_id: str, request: Request, payload: UndoRequest):
        if review is None:
            raise HTTPException(status_code=404, detail="路线助手暂未开放。")
        _require_local_review(request)
        try:
            return review_undo.undo(plan_id, "local", payload.conversation_id, payload.action_id, payload.plan_version)
        except planning_jobs.PlanConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    def confirmed_roadbook_plan(plan_id):
        plan, error = get_plan(plan_id)
        if error or plan is None:
            raise HTTPException(status_code=404, detail="Plan not found")
        planning = plan.get("planning") or {}
        if planning.get("stage") != "confirmed" or planning.get("needs_replan"):
            raise HTTPException(status_code=409, detail="请先确认行程")
        return plan

    @app.get("/api/plans/{plan_id}/roadbook/map")
    def plan_roadbook_map(plan_id: str):
        return roadbook_map(confirmed_roadbook_plan(plan_id))

    @app.post("/api/plans/{plan_id}/roadbook")
    def plan_roadbook(plan_id: str):
        plan = confirmed_roadbook_plan(plan_id)
        planning = plan["planning"]
        snapshot = roadbook_snapshot(plan)
        signature = roadbook_signature(snapshot)
        saved = planning.get("roadbook") or {}
        route_model = (planning.get("generation") or {}).get("model")
        if route_model not in AVAILABLE_MODELS:
            route_model = model
        if saved.get("signature") == signature and saved.get("model") == route_model:
            return {"summaries": saved["summaries"]}
        try:
            summaries = generate_roadbook(snapshot, route_model)
        except Exception as exc:
            logging.getLogger(__name__).warning("路书概述生成失败", exc_info=True)
            raise HTTPException(status_code=502, detail="路书概述生成失败，请重试。") from exc
        result = {**plan, "planning": {**planning, "roadbook": {
            "signature": signature, "model": route_model, "summaries": summaries,
        }}}
        try:
            planning_jobs.save_review_changes(plan_id, plan, result)
        except planning_jobs.PlanConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"summaries": summaries}

    @app.get("/api/maps/images/{image_key}")
    def map_image(image_key: str):
        if not re.fullmatch(r"[0-9a-f]{64}", image_key):
            raise HTTPException(status_code=404, detail="Map image not found")
        data = read_map_cache(image_key, allow_expired=True)
        if not isinstance(data, str) or not data.startswith("data:image/"):
            raise HTTPException(status_code=404, detail="Map image expired; reload its preview")
        header, body = data.split(",", 1)
        return Response(base64.b64decode(body), media_type=header[5:].split(";")[0], headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/maps/place-photos/{poi_id}")
    def place_photo(poi_id: str):
        """优先返回本地实景图字节，再读持久化高德图；缓存均缺失时返回 404。"""
        from pymysql import MySQLError
        from service.storage.xhs_candidates import persisted_amap_photo
        from service.travel.xhs_photos import read_spot_image

        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", poi_id):
            raise HTTPException(status_code=404, detail="Place photo not found")
        image = read_spot_image(poi_id)
        if image:
            return Response(image.content, media_type=image.media_type,
                            headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"})
        try:
            url = persisted_amap_photo(poi_id)
        except (MySQLError, OSError, ValueError, RuntimeError):
            url = None  # 候选存储暂时不可用时，仍可使用其他已保存的高德图片缓存。
        try:
            # 加载审核页不触发地图网络查图；无本地图时让前端直接使用占位。
            url = url or cached_place_photo_url(poi_id)
        except (MySQLError, OSError, RuntimeError, ValueError):
            url = None
        if not url:
            raise HTTPException(status_code=404, detail="Place photo not found", headers={"Cache-Control": "no-store"})
        # 避免缓存高德重定向，刷新审核页时才能立即看到后台产生的小红书字节。
        return RedirectResponse(url, headers={"Cache-Control": "private, no-cache"})

    @app.get("/api/plans/{plan_id}/sheet")
    def plan_sheet(plan_id: str):
        plan, error = get_plan(plan_id)
        if error or plan is None:
            raise HTTPException(status_code=404, detail=(error or {}).get("message", "Plan not found"))
        planning = plan.get("planning") or {}
        if planning.get("stage") != "confirmed" or planning.get("needs_replan"):
            raise HTTPException(status_code=400, detail="Confirm the itinerary before opening its sheet")
        return {"success": True, "sheet": itinerary_sheet(_public_plan(plan))}

    @app.websocket("/api/plans/{plan_id}/generation/ws")
    async def generation_socket(websocket: WebSocket, plan_id: str):
        await websocket.accept()
        previous = None
        try:
            while True:
                job = await asyncio.to_thread(planning_jobs.read_job, plan_id)
                packet = {"type": "generation_status", "job": job}
                if packet != previous:
                    await websocket.send_json(packet)
                    previous = packet
                else:
                    await websocket.send_json({"type": "heartbeat"})
                await asyncio.sleep(1)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            from service.utils.request_log import log_error
            log_error(exc, plan_id=plan_id, stage="generation_websocket")
            logging.getLogger(__name__).exception("generation websocket failed plan_id=%s", plan_id)
            try:
                await websocket.close(code=1011, reason="无法读取生成状态")
            except Exception:
                pass

    @app.get("/api/models")
    def models():
        return {"models": AVAILABLE_MODELS, "default": AVAILABLE_MODELS[0]}

    @app.post("/api/plans/{plan_id}/generation")
    def generate_from_guide(plan_id: str, payload: dict = Body(...), retry: bool = False,
                            request: Request = None):
        from service.config import get_env_or_dotenv

        mode = payload.get("mode", "manual")
        if mode not in ("manual", "xhs_auto"):
            raise ValueError("不支持的攻略生成模式")
        if mode == "xhs_auto":
            # 默认停接自动任务，待后续采集和排程节点接入并验收后再开启。
            if get_env_or_dotenv("TRAVEL_XHS_GENERATION", "off") != "on":
                raise HTTPException(503, "小红书自动生成暂未开放")
            if payload.get("pace") not in ("relaxed", "moderate", "active"):
                raise ValueError("请选择有效的步调")
            if payload.get("hotel_strategy") not in ("single", "multi"):
                raise ValueError("请选择有效的住宿策略")
            validate_model(payload.get("model"))
            payload = {key: payload[key] for key in ("mode", "model", "pace", "hotel_strategy")}
        else:
            if not isinstance(payload.get("text", ""), str) or len(payload.get("text", "")) > 20000:
                raise ValueError("攻略文字最长 20000 字")
            if not payload.get("image_base64") and not payload.get("text", "").strip():
                raise ValueError("请上传攻略图片或填写攻略文字")
            if "model" in payload:
                validate_model(payload["model"])
            # 显式 manual 和旧客户端省略 mode 的请求共用原任务指纹。
            payload = {key: value for key, value in payload.items() if key not in {"mode", "actor_id", "memory_actor_id"}}
        # Current Review preferences belong to the same loopback-only scope as their source.
        local_scope = ({"memory_actor_id": "local"} if review is not None and _is_local_review_request(request)
                       and get_env_or_dotenv("TRAVEL_MEMORY_READ_ENABLED", "0") == "1" else {})
        job_id, created_plan = planning_jobs.create_job(plan_id, payload, retry=retry, **local_scope)
        if created_plan is not None:
            generation_queue.notify_worker()
        return {"success": True, "job_id": job_id}

    @app.get("/api/plans/{plan_id}/generation")
    def generation_status(plan_id: str):
        return {"success": True, "job": planning_jobs.read_job(plan_id)}

    def execute_plan_action(plan_id: str, action: str, request: Request, payload: dict, include_version: bool,
                            *, review_stage: bool | None = None):
        """同步执行一次行程操作并保存。

        规划页和审核页的按钮都打到这里：选交通、填攻略、改顺序、改交通、
        优化路线、确认行程。耗时的攻略生成不走本接口，而由
        ``POST /generation`` 写入任务，交给独立 Worker，避免把长请求堵在 HTTP 上。

        ``action`` 决定规划图从协调节点进入哪条分支。本接口只负责三件
        HTTP 层做得到、图节点做不到的事：

        * 乐观并发。客户端带着上次读到的 ``plan_version`` 再提交。指纹对不上
          就返回 409，让审核页重新读取，而不是用旧页面盖掉另一处刚保存的编辑。
          指纹在保存事务里再比对一次，挡住读完到写入之间插入的并发修改。
        * 审核阶段改走共享审核事务。拖拽、路线优化、确认和审核页上的交通复比
          必须和路线助手看到同一份试算结果再落盘；初次规划的候选选择仍直接跑规划图。
        * 本机路线助手的撤销关联。``edit_link`` 把这一次保存绑回某条助手编辑，
          只为预算和地点详情记撤销卡片。关联对不上时仍保存修改，但明确告诉前端无法撤回。

        ``include_version=true`` 时，响应带上保存后的指纹，供下一次提交继续做版本检查。
        """
        plan, error = get_plan(plan_id)
        if error or plan is None:
            raise HTTPException(status_code=404, detail=(error or {}).get("message", "Plan not found"))
        # 已确认生成路书的行程同样允许在审核页继续调整并保存。
        in_review = (plan.get("planning") or {}).get("stage") in {"review", "confirmed"}
        if review_stage is not None and in_review != review_stage:
            raise HTTPException(status_code=409, detail="当前行程阶段不支持此交通操作。")
        # 版本是整份计划的内容指纹，不是自增序号。字段顺序和数据库归一化都会改变它，
        # 所以后面需要版本的路径会在写入后重新读取，再用读回的计划计算指纹。
        scope_version = planning_jobs.fingerprint(plan)
        if "plan_version" in payload and payload["plan_version"] != scope_version:
            raise HTTPException(status_code=409, detail="行程已更新，请重新读取行程。")
        intent = None
        undo_unavailable = False
        # 只有审核页从路线助手打开的编辑才会带 edit_link。普通拖拽不走这段。
        # 必须同时满足：动作是 review_changes、版本与当前计划一致、请求来自本机。
        # 助手本身只在回环地址开启，撤销记录不能被转发后的外部请求伪造。
        if "edit_link" in payload:
            if action != "review_changes" or payload.get("plan_version") != scope_version:
                raise HTTPException(status_code=409, detail="此编辑关联已失效。")
            _require_local_review(request)
            try:
                link = EditLink.model_validate(payload["edit_link"])
            except ValidationError:
                raise HTTPException(status_code=422, detail="编辑关联格式无效。") from None
            edit_block = review.edit_block("local", plan_id, link.conversation_id, link.action_id, scope_version) if review else None
            kind = edit_block["edit_kind"] if edit_block else None
            # 撤销只覆盖可精确还原的两类：整笔预算，或单个地点的详情字段。
            # 顺序、交通和路线优化会牵动后续排程，不在这里发撤销卡片。
            operation = {"budget": "update_budget", "activity": "update_activity"}.get(kind)
            operations = payload.get("operations")
            if operation and (not isinstance(operations, list) or len(operations) != 1
                    or not isinstance(operations[0], dict) or operations[0].get("action") != operation
                    or not isinstance(operations[0].get("payload"), dict)):
                raise HTTPException(status_code=409, detail="只支持撤回一笔关联的预算或地点详情修改。")
            if operation:
                values = operations[0]["payload"]
                activity_id = values.get("activity_id") if kind == "activity" else None
                if kind == "activity":
                    # 地点详情只允许停留、费用、门票和游玩提示。多出来的字段说明
                    # 客户端改的已经不是当初关联的那次编辑，拒绝以免撤回到错误快照。
                    allowed_fields = {"activity_id", "duration_minutes", "estimated_cost", "ticket_required", "visit_tips"}
                    item_id = edit_block.get("item_id")
                    if (not isinstance(activity_id, str) or not activity_id or values.keys() - allowed_fields
                            or (item_id and not any(item["item_id"] == item_id and item.get("reference_id") == activity_id
                                                   for item in plan.get("itinerary", ())))):
                        raise HTTPException(status_code=409, detail="关联地点或详情字段不符，请重新打开编辑。")
                intent = review_undo.EditIntent(link.action_id, "local", link.conversation_id, scope_version, kind, activity_id)
            else:
                # 关联过期或不是可撤销类型时，修改本身仍然有效，只是不能提供撤回。
                undo_unavailable = True
        # 审核中的修改先试算再按试算结果提交，保证落盘的就是用户刚看到的行程。
        # 审核页重新比较交通也走这条，因为此时计划已在 review，不能再按初次选候选的方式覆盖。
        # 规划页尚未进入审核时的 candidates 留在下面的规划图分支。
        if action in REVIEW_ACTIONS or (action == "candidates" and in_review):
            try:
                outcome = save_review_action(plan, action, payload, intent=intent) if intent else save_review_action(plan, action, payload)
            except planning_jobs.PlanConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
        else:
            outcome = run_planning_action(plan, action, payload)
            try:
                # expected_version 让保存事务在行锁内再比一次指纹。试算期间若有另一处写入，这里失败而不是覆盖。
                save_plan(outcome["plan"], expected_version=scope_version)
            except planning_jobs.PlanConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            if include_version:
                # 入库时会压缩路线等字段，内存里的计划指纹和库中不一致。
                # 读回再计算版本，客户端下一笔请求才不会被自己的上一次保存误判为冲突。
                saved, saved_error = get_plan(plan_id)
                if saved_error or saved is None:
                    raise HTTPException(status_code=500, detail='修改已保存，但读取结果失败，请重新读取核实')
                outcome['plan'] = saved
        # 路线的腿和全部备选不返回给页面，只留时长、费用和是否成功，避免响应携带导航明细。
        response = {"success": True, "plan": _public_plan(outcome["plan"]), "trace": outcome["trace"]}
        if action in {'review_changes', 'optimize_routes'} or include_version:
            response["plan_version"] = planning_jobs.fingerprint(outcome["plan"])
        if outcome.get("audit"):
            response["audit"] = outcome["audit"]
        if outcome.get("undo_card"):
            response["undo_card"] = outcome["undo_card"]
        if undo_unavailable:
            response["undo_unavailable"] = True
        if action == 'optimize_routes':
            response['optimization_message'] = outcome['optimization_message']
        return response

    @app.post("/api/plans/{plan_id}/planning/transport-options/refresh", summary="刷新往返交通候选")
    def refresh_transport_options(plan_id: str, request: Request, payload: dict = Body(...), include_version: bool = False):
        """在初次规划阶段查询或刷新去程与回程的交通候选。"""
        return execute_plan_action(plan_id, "candidates", request, payload, include_version, review_stage=False)

    @app.post("/api/plans/{plan_id}/planning/transport-options/select", summary="保存往返交通选择")
    def select_transport_options(plan_id: str, request: Request, payload: dict = Body(...), include_version: bool = False):
        """保存用户选中的去程与回程，并推进初次规划。"""
        return execute_plan_action(plan_id, "choose_candidates", request, payload, include_version, review_stage=False)

    @app.post("/api/plans/{plan_id}/review/changes", summary="批量保存审核修改")
    def save_itinerary_changes(plan_id: str, request: Request, payload: dict = Body(...), include_version: bool = False):
        """以同一行程版本批量试算和保存修改，可关联本机助手的撤销记录。"""
        return execute_plan_action(plan_id, "review_changes", request, payload, include_version)

    @app.post("/api/plans/{plan_id}/review/recalculate", summary="重算审核路线或大交通")
    def recalculate_itinerary(plan_id: str, request: Request, payload: dict = Body(...), include_version: bool = False):
        """按范围重算行程内路线，或重新比较往返大交通候选。"""
        scope = payload.get("scope")
        if scope == "routes":
            action = "recalculate_routes"
        elif scope == "intercity_transport":
            action = "candidates"
        else:
            raise HTTPException(status_code=422, detail="scope 必须为 routes 或 intercity_transport。")
        values = {key: value for key, value in payload.items() if key != "scope"}
        return execute_plan_action(plan_id, action, request, values, include_version, review_stage=True)

    @app.post("/api/plans/{plan_id}/review/optimize", summary="优化审核行程顺序")
    def optimize_itinerary(plan_id: str, request: Request, payload: dict = Body(...), include_version: bool = False):
        """试算更优的游览顺序和路线，仅在优化通过时保存。"""
        return execute_plan_action(plan_id, "optimize_routes", request, payload, include_version)

    @app.post("/api/plans/{plan_id}/review/confirm", summary="确认行程")
    def confirm_itinerary(plan_id: str, request: Request, payload: dict = Body(...), include_version: bool = False):
        """核对提交版本和确认条件，保存后开放行程单。"""
        return execute_plan_action(plan_id, "confirm", request, payload, include_version)

    @app.post("/api/plans/{plan_id}/purchases", summary="记录购买信息")
    def record_itinerary_purchase(plan_id: str, request: Request, payload: dict = Body(...), include_version: bool = False):
        """为已确认行程登记实际购买信息，供行程单展示。"""
        return execute_plan_action(plan_id, "purchase", request, payload, include_version)

    @app.post("/api/plans/{plan_id}/planning/{action}")
    def planning_action(plan_id: str, action: str, request: Request, payload: dict = Body(...), include_version: bool = False):
        """执行常规规划操作，并兼容迁移前的同步接口地址。"""
        if action == "generate_from_guide":
            raise HTTPException(status_code=400, detail="请通过 /generation 提交攻略生成任务。")
        if action not in LEGACY_PLANNING_ACTIONS:
            raise HTTPException(status_code=400, detail="Unknown planning action")
        return execute_plan_action(plan_id, action, request, payload, include_version)

    @app.get("/api/logs/runs")
    def runtime_runs(
        request: Request,
        conversation_id: str = "",
        job_id: str = "",
        status: str = "",
        since: str = "",
        until: str = "",
        page: int = Query(1, ge=1),
        page_size: int = Query(20, ge=1, le=100),
    ):
        _require_local_log_request(request)
        return {"success": True, **list_runs(Path.cwd(), conversation_id=conversation_id, job_id=job_id,
                                             status=status, since=since, until=until, page=page, page_size=page_size)}

    @app.get("/api/logs/runs/{run_id}")
    def runtime_run(request: Request, run_id: str, conversation_id: str = "", view: str = "", search: str = ""):
        _require_local_log_request(request)
        data = read_run(Path.cwd(), run_id, conversation_id=conversation_id)
        if data is None:
            raise HTTPException(status_code=404, detail="Run log not found.")
        if view == "timeline":
            events = [summary for summary, _, _ in event_entries(data["events"], search)]
            return {"success": True, **data, "events": events}
        return {"success": True, **data}

    @app.get("/api/logs/runs/{run_id}/events/{event_id}")
    def runtime_event(request: Request, run_id: str, event_id: str, conversation_id: str = ""):
        _require_local_log_request(request)
        data = read_run(Path.cwd(), run_id, conversation_id=conversation_id)
        if data:
            for summary, event, paired_request in event_entries(data["events"]):
                if summary["eventId"] == event_id:
                    return {"success": True, "event": event, "request": paired_request}
        raise HTTPException(status_code=404, detail="Event log not found.")

    app.include_router(xiaohongshu_router)
    app.add_middleware(RequestLoggingMiddleware)
    return app


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="FastAPI server for the travel planner.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--server", type=Path, default=Path(__file__).resolve().parents[2] / "mcp_server.py")
    parser.add_argument("--review-assistant-local", action=argparse.BooleanOptionalAction,
                        help="Enable the route assistant on loopback (enabled by default on loopback).")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    is_loopback = args.host in {"127.0.0.1", "localhost", "::1"}
    if args.review_assistant_local and not is_loopback:
        raise SystemExit("The local review assistant requires a loopback host.")
    review_enabled = is_loopback and args.review_assistant_local is not False
    uvicorn.run(create_app(args.server.resolve(), review_enabled=review_enabled, recover_jobs_on_startup=True),
                host=args.host, port=args.port, proxy_headers=not review_enabled)


if __name__ == "__main__":
    main()
