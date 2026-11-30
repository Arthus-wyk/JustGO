"""每轮审核的显式运行状态与搜索委派；不保存全局请求数据。"""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import dataclass, field
from uuid import uuid4

from agent.chat.review.contracts import Delivery, NamedSearch, SearchInput, ViewerPlaceDetail
from agent.chat.review.edit_tools import AppliedReview
from agent.chat.review.evidence import EvidenceLedger
from agent.chat.review.history import HistoryTurn
from agent.chat.review.guards import delivery_blocks
from agent.chat.review.loop import run_agent
from agent.chat.review.model_adapter import ModelAdapter, ReviewModelError, RunBudget
from agent.chat.review.prompts import SEARCH_PROMPT
from agent.chat.review.rewrite import RewrittenPlan, SubTaskIntent
from agent.chat.review.search import NearbySearch, TRAVEL_MODE_SPECS, point, restaurant_keyword, search_named_place
from agent.tools.context import ToolContext
from agent.tools.schemas.errors import ErrorCode, ToolRejected
from agent.tools.schemas.outputs import ToolResult, failure
from service.storage.planning_jobs import fingerprint
from service.utils.request_log import write_event


@dataclass
class ReviewRun:
    version: str
    run_id: str = field(default_factory=lambda: uuid4().hex)
    budget: RunBudget = field(default_factory=RunBudget)
    messages: list[str] = field(default_factory=list, repr=False)
    history: list[HistoryTurn] = field(default_factory=list, repr=False)
    session_summary: dict | None = field(default=None, repr=False)
    summary_watermark: int = 0
    memory_read: dict | None = field(default=None, repr=False)
    memory_metrics: dict = field(default_factory=dict, repr=False)
    tool_events: list[dict] = field(default_factory=list, repr=False)
    last_rewritten: str | None = None
    replies: dict[str, tuple[str, dict]] = field(default_factory=dict)
    latest: dict | None = None
    running: bool = False
    evidence: EvidenceLedger | None = None
    parent_messages: list[dict] = field(default_factory=list, repr=False)
    saved_runtime: dict | None = field(default=None, repr=False)
    question: dict | None = None
    state: str = "running"
    expires_at: float | None = None

    def __post_init__(self) -> None:
        self.budget.run_id = self.run_id


@dataclass
class ReviewRuntime:
    """绑定一个已授权快照、MCP 工具实例和本轮模型执行状态。"""
    run: ReviewRun
    plan: dict
    ledger: EvidenceLedger
    adapter: ModelAdapter | None
    rewritten: RewrittenPlan | None = None
    pending: list[NearbySearch] = field(default_factory=list)
    delegations: dict[str, dict | ToolResult] = field(default_factory=dict)
    commits: list[AppliedReview] = field(default_factory=list)
    completed_search_tasks: set[int] = field(default_factory=set)
    candidate_deliveries: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.plan = deepcopy(self.plan)
        scope = self.ledger.scope
        if not scope.actor_id or self.plan.get("plan_id") != scope.plan_id or fingerprint(self.plan) != scope.plan_version:
            raise ValueError("Review scope does not match its plan snapshot.")
        if self.run.version != scope.plan_version or self.run.run_id != scope.run_id:
            raise ValueError("Review run does not match its evidence scope.")

    def ask_question(self, arguments: dict, context: ToolContext) -> dict:
        """Return a validated question block with host ID; workflow adds expiry on pause."""
        from agent.chat.review.contracts import AskReviewQuestion
        from agent.chat.review.questions import question_block
        self.authorize(arguments, context)
        block = question_block(AskReviewQuestion.model_validate(arguments).question)
        if block is None:
            raise ToolRejected(ErrorCode.INVALID_ARGUMENT, "问题选项无效，请提供2至3个不同选项。")
        self.run.question = block
        return block

    @property
    def context(self) -> ToolContext:
        return ToolContext(actor_id=self.ledger.scope.actor_id)

    @property
    def applied(self) -> AppliedReview | None:
        return self.commits[-1] if self.commits else None

    def authorize(self, arguments: dict, context: ToolContext) -> None:
        if context.actor_id != self.ledger.scope.actor_id:
            raise ToolRejected(ErrorCode.PERMISSION_DENIED, "此操作不属于当前会话。")
        if arguments.get("plan_version") != self.run.version:
            raise ToolRejected(ErrorCode.INVALID_ARGUMENT, "行程版本已变化。",
                               details={"reason": "STALE_PLAN_VERSION"})

    def accept_commit(self, applied: AppliedReview) -> None:
        facts = list(self.ledger.facts.values())
        details = self.ledger.place_details(self.ledger.scope)
        groups: dict[int, list[str]] = {}
        for ref, group in self.ledger.candidate_groups.items():
            groups.setdefault(id(group), []).append(ref)
        for refs in groups.values():
            for block in delivery_blocks(Delivery(kind="candidates", refs=refs), self.ledger) or ():
                self.candidate_deliveries.append({**deepcopy(block), "selectable": False,
                    "warnings": [*block.get("warnings", []), "这是修改前的搜索结果，后续添加需重新检索核验。"]})
        self.plan = deepcopy(applied.updated_plan)
        self.run.version = applied.new_plan_version
        self.ledger.advance_version(applied.new_plan_version)
        self.delegations.clear()
        self.pending.clear()
        self.commits.append(applied)
        self._refresh_read_results(facts, details)

    def _refresh_read_results(self, facts: list[dict], details: tuple[ViewerPlaceDetail, ...]) -> None:
        """旧查询按已保存快照重新投影，避免查询丢失或显示过期预算。"""
        from agent.chat.review.tools import ReviewTools

        reads = ReviewTools(self)
        handlers = {
            "day": reads.read_day,
            "budget": reads.read_budget,
            "audit": reads.read_audit,
            "guide": reads.read_guide,
        }
        for fact in facts:
            handler = handlers.get(fact["kind"])
            if handler is None:
                continue
            arguments: dict = {"plan_version": self.run.version}
            if "day" in fact:
                arguments["day"] = fact["day"]
            try:
                handler(arguments, self.context)
            except ToolRejected as exc:
                if exc.error.code != ErrorCode.NOT_FOUND:
                    raise

        current_days = {
            item["item_id"]: item["day"]
            for item in self.plan.get("itinerary", ())
            if item.get("item_id") and item.get("day") is not None
        }
        for detail in details:
            # 跨天移动后 item_id 的 day 已更新，优先按 item_id 解析最新所在天数
            target_day = current_days.get(detail.item_id, detail.day)
            reads.read_place_detail(
                {
                    "plan_version": self.run.version,
                    "day": target_day,
                    "item_id": detail.item_id,
                },
                self.context,
            )
    def search_intent(self, request: SearchInput) -> tuple[int, SubTaskIntent] | None:
        """按改写任务顺序匹配当前搜索，避免多日/多口味请求复用第一项偏好。"""
        if self.rewritten is None:
            return None
        anchor_day = next((item["day"] for item in self.plan.get("itinerary", ())
                           if item["item_id"] == request.anchor_item_id), None)
        matches = [(index, task) for index, task in enumerate(self.rewritten.tasks)
                   if task.type == "search" and index not in self.completed_search_tasks
                   and task.category in {None, request.category}
                   and (anchor_day is None or task.day in {None, anchor_day})]
        return next((match for match in matches if match[1].query == request.query.strip()),
                    matches[0] if matches else None)

    async def search_and_pick(self, arguments: dict, context: ToolContext) -> dict | ToolResult:
        self.authorize(arguments, context)
        request = SearchInput.model_validate(arguments)
        key = request.model_copy(update={"query": request.query.strip()}).model_dump_json()
        if key in self.delegations:
            return self.delegations[key]
        outcome = await self._delegate(request)
        # 仅缓存成功的核验结果；失败结果不写入 runtime 缓存，避免阻塞重试或换参。
        if isinstance(outcome, dict):
            self.delegations[key] = outcome
        return outcome

    async def search_named(self, arguments: dict, context: ToolContext) -> dict:
        self.authorize(arguments, context)
        request = NamedSearch.model_validate(arguments)
        return await search_named_place(request, self.plan["destination"], self.ledger, self.run.budget,
                                       user_text=self.run.messages[-1])

    async def _delegate(self, request: SearchInput) -> dict | ToolResult:
        """委派地图搜索子助手执行周边检索，移除正则约束校验与逐字原话校验。"""
        run, plan, ledger = self.run, self.plan, self.ledger
        pending = self.pending
        if request.plan_version != run.version:
            return failure("search_and_pick", ErrorCode.INVALID_ARGUMENT, "行程版本已变化。",
                           details={"reason": "STALE_PLAN_VERSION"})

        # 提取 Rewrite 结果中的搜索任务辅助参数（若有）
        intent = self.search_intent(request)
        search_task = intent[1] if intent else None
        preferred = search_task.preferred_keywords if (search_task and request.category == "food") else []
        excluded = search_task.excluded_keywords if (search_task and request.category == "food") else []

        # 定位有效坐标锚点：优先使用父助手传入的 anchor_item_id，否则自动按 day 兜底
        valid_items = [
            item for item in plan.get("itinerary", ())
            if item.get("category") != "home_anchor" and not item.get("lodging_pending") and point(item.get("place") or {})
        ]
        item = next((entry for entry in valid_items if entry["item_id"] == request.anchor_item_id), None)
        if item is None and search_task and search_task.day is not None:
            day_items = [entry for entry in valid_items if entry.get("day") == search_task.day]
            if day_items:
                item = day_items[-1]
                request = request.model_copy(update={"anchor_item_id": item["item_id"]})

        place = (item.get("place") or {}) if item else {}
        anchor = point(place)
        if anchor is None:
            raise ToolRejected(ErrorCode.INVALID_ARGUMENT, "所选日期内没有带有效地图坐标的基准地点。")

        query = request.query.strip()
        if request.category == "food" and not preferred:
            cleaned = restaurant_keyword(query, request.city)
            if cleaned == "餐厅":
                query = ""
        for word in excluded:
            query = query.replace(word, "").strip()
        keywords = " ".join(dict.fromkeys([query, *preferred])).strip() or ("餐厅" if request.category == "food" else query)
        request = request.model_copy(update={"query": keywords})

        task = NearbySearch(
            request,
            anchor,
            run.budget,
            tuple(excluded),
            generic_restaurant=(request.category == "food" and not preferred),
        )
        messages = [
            {"role": "system", "content": SEARCH_PROMPT},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "plan_version": run.version,
                        "city": request.city,
                        "category": request.category,
                        "travel_mode": request.travel_mode,
                        "radius_meters": request.radius_meters,
                        "candidate_count": request.candidate_count,
                        "query": request.query,
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        try:
            if not await task.check_city(place):
                raise ToolRejected(ErrorCode.INVALID_ARGUMENT, "搜索城市与行程锚点城市不一致。")
            pending.append(task)
            try:
                refs = await self._search_refs(task, messages)
            except asyncio.CancelledError:
                raise
            except Exception:
                pending.remove(task)
                raise
            else:
                pending.remove(task)
        except ReviewModelError as exc:
            if exc.code in {"STALE_PLAN_VERSION", "PERMISSION_DENIED", "MAP_CANCELLED"}:
                code = ErrorCode.PERMISSION_DENIED if exc.code == "PERMISSION_DENIED" else ErrorCode.INVALID_ARGUMENT
                return failure("search_and_pick", code, "搜索已停止。", details={"reason": exc.code})
            if exc.code in {"BUDGET_EXHAUSTED", "MAP_BUDGET_EXHAUSTED"}:
                if task.candidates:
                    self.record_search(task, list(task.candidates))
                # 若仅搜索子助手 8 轮配额用尽而父助手仍有全局预算，返回非致命错误让父助手优雅向用户说明
                if exc.code == "BUDGET_EXHAUSTED":
                    try:
                        parent_has_budget = (
                            run.budget.rounds < 14
                            and run.budget.requests < 22
                            and run.budget.remaining() > 5
                        )
                    except ReviewModelError:
                        parent_has_budget = False
                    if parent_has_budget:
                        return failure(
                            "search_and_pick",
                            ErrorCode.UPSTREAM_TIMEOUT,
                            "地点搜索次数已达本轮上限，请基于已有结果向用户说明已尝试的范围和出行方式，并给出建议。",
                            details={"reason": "SEARCH_BUDGET_EXHAUSTED"},
                        )
                return failure("search_and_pick", ErrorCode.UPSTREAM_TIMEOUT, "搜索已达到调用上限。",
                               details={"reason": exc.code})
            if not exc.allows_evidence_fallback or not task.candidates:
                return failure("search_and_pick", ErrorCode.NOT_FOUND, "搜索子助手暂时无法交付候选。",
                               details={"reason": "DELEGATION_FAILED", "role": "search", "code": exc.code})
            refs = []

        if not refs and task.candidates:
            refs = list(task.candidates)[: request.candidate_count]
        if not refs:
            spec = TRAVEL_MODE_SPECS[request.travel_mode]
            hint = (
                "可尝试将 travel_mode 切换为 transit（公交，最大15公里）或 drive（打车，最大20公里）并适当放大 radius_meters，或更换锚点/关键词。"
                if request.travel_mode == "walk"
                else "可尝试切换出行方式（transit/drive）、增大搜索半径或更换区域/关键词。"
            )
            return failure(
                "search_and_pick",
                ErrorCode.NOT_FOUND,
                f"在{spec['label']}可达范围内（约{spec['fallback_minutes']}分钟内、半径{request.radius_meters}米）没有找到符合条件的候选地点。",
                details={"reason": "INSUFFICIENT_EVIDENCE", "hint": hint},
            )
        if intent:
            self.completed_search_tasks.add(intent[0])
        return self.record_search(task, refs)

    def record_search(self, task: NearbySearch, refs: list[str]) -> dict:
        run, ledger = self.run, self.ledger
        request = task.request
        spec = TRAVEL_MODE_SPECS[request.travel_mode]
        strict_min = spec["strict_minutes"]
        fallback_min = spec["fallback_minutes"]
        label = spec["label"]
        exceeded = any(
            (task.candidates[ref].get("travel_minutes") or task.candidates[ref].get("walk_minutes") or 0) > strict_min
            for ref in refs
        )
        block = {
            "kind": "candidates",
            "city": request.city,
            "travel_mode": request.travel_mode,
            "radius_meters": request.radius_meters,
            "requested_count": request.candidate_count,
            "category": request.category,
            "anchor_item_id": request.anchor_item_id,
            "candidates": [task.candidates[ref] for ref in refs],
            "warnings": (
                [f"{strict_min}分钟{label}范围内无候选，已放宽至{fallback_min}分钟；以下为实际{label}耗时。"]
                if exceeded else []
            ),
        }
        ledger.candidate_groups.update(dict.fromkeys(refs, block))
        ledger.map_sources.update({ref: task.sources[ref] for ref in refs})
        write_event("review.events", {"run_id": run.run_id, "event": "search_evidence_verified", "count": len(refs)})
        return block

    async def _search_refs(self, task: NearbySearch, messages: list[dict]) -> list[str]:
        from agent.chat.review.catalog import review_tool_session

        async with review_tool_session(self, "search", task=task) as registry:
            return await self._collect_search_refs(registry, task, messages)

    async def _collect_search_refs(self, registry, task: NearbySearch, messages: list[dict]) -> list[str]:
        adapter, run, context = self.adapter, self.run, self.context
        for attempt in range(2):
            if attempt and run.budget._role_rounds["search"] > 6:
                break
            answer = await run_agent(
                adapter,
                "search",
                messages,
                registry,
                context,
                run.budget,
                schema=Delivery.model_json_schema(),
                required_tool="search_review_places" if attempt and not task.candidates else None,
                final_only=bool(attempt and task.candidates),
                tool_events=run.tool_events,
                isolate_tool_retry=False,
            )
            result = Delivery.model_validate_json(answer.content)
            refs = result.refs
            if (
                result.kind == "candidates"
                and 0 < len(refs) <= task.request.candidate_count
                and len(refs) == len(set(refs))
                and all(ref in task.candidates for ref in refs)
            ):
                return refs
            if answer.corrected_final:
                break
            if not attempt:
                correction = (
                    "从已有搜索结果重选真实 place_id，只提交清单。"
                    if task.candidates
                    else "当前没有通过核验的候选。换一个关键词补搜一次，提交真实 place_id。"
                )
                messages.append({"role": "system", "content": correction})
        return []

