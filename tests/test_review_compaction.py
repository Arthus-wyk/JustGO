import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier

import pytest
from pydantic import ValidationError

from agent.chat.review.history import HistoryTurn
from test_xhs_candidate_storage import isolated_db  # noqa: F401 (pytest fixture)


def test_history_preserves_text_and_two_newest_candidate_references():
    from agent.chat.review.history import project_history

    context = {
        "status": "done",
        "resolved_intent": "找餐厅",
        "plan_version_at_reply": "old-version",
        "blocks": [
            {"kind": "day", "day": 1, "items": [{"title": "西湖"}]},
            {"kind": "question", "options": [{"index": 1, "label": "附近"}]},
        ],
        "tool_events": [
            {"tool": "search_and_pick", "result": {
                "category": "food", "candidates": [
                    {"index": 1, "name": "第一家"},
                    {"index": 2, "name": "第二家", "place_id": "pl_stale", "walk_minutes": 12},
                ],
            }},
        ],
    }
    turns = [HistoryTurn(f"用户 {idx}", f"回答 {idx}", context, idx) for idx in (5, 9, 12)]
    projected = project_history(turns)
    assert [(t.user, t.assistant, t.turn_id) for t in projected] == [
        ("用户 5", "回答 5", 5), ("用户 9", "回答 9", 9), ("用户 12", "回答 12", 12),
    ]
    assert projected[0].context == {"status": "done", "resolved_intent": "找餐厅"}
    for turn in projected[1:]:
        assert "tool_events" not in turn.context
        assert "plan_version_at_reply" not in turn.context
        question, candidates = turn.context["blocks"]
        assert question["options"] == [{"index": 1, "label": "附近"}]
        assert candidates["candidates"][1] == {
            "index": 2, "name": "第二家", "walk_minutes": 12, "category": "food",
        }
    assert len(turns[0].context["blocks"]) == 2


def _transcript():
    entries = [
        ("read_review_day", {"ok": True, "data": {"items": ["x"] * 20}}),
        ("search_and_pick", {"ok": True, "data": {"candidates": ["pl_" + "a" * 32]}}),
        ("read_review_day", {"ok": False, "error": {"hint": "检查日期"}}),
        ("ask_review_question", {"ok": True, "data": {"title": "继续？"}}),
        ("apply_review_changes", {"ok": True, "data": {"status": "committed", "plan_version": "v2"}}),
        ("read_review_day", {"ok": True, "data": {"items": ["当前版本"]}}),
        ("search_and_pick", {"ok": True, "data": {"candidates": ["pl_" + "b" * 32]}}),
    ]
    messages = [{"role": "system", "content": "static prompt"}]
    for index, (name, payload) in enumerate(entries):
        tool_id = str(index)
        messages.extend([
            {"role": "assistant", "tool_calls": [{"id": tool_id, "function": {"name": name}}]},
            {"role": "tool", "tool_name": name, "tool_call_id": tool_id, "content": json.dumps(payload)},
        ])
    return messages


def test_micro_compaction_preserves_tool_protocol_and_current_evidence(monkeypatch):
    from agent.chat.review.compaction import compact_loop_messages

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    messages = _transcript()
    original = [message.copy() for message in messages]
    assert compact_loop_messages(messages, version_advanced=True) == 2
    assert messages[0] == original[0]
    for idx in range(1, len(messages), 2):
        call, result = messages[idx:idx + 2]
        assert call == original[idx]
        assert call["tool_calls"][0]["id"] == result["tool_call_id"]
        if idx in {1, 3}:
            assert json.loads(result["content"]) == {
                "ok": True, "compacted": True, "tool": result["tool_name"], "stale": True,
            }
        else:
            assert result == original[idx + 1]
    assert compact_loop_messages(messages, version_advanced=True) == 0


def test_micro_compaction_skips_recent_results_and_failed_commits(monkeypatch):
    from agent.chat.review.compaction import compact_loop_messages

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("REVIEW_LOOP_TOOL_COMPACT_COUNT", "1")
    messages = _transcript()
    assert compact_loop_messages(messages[:3], version_advanced=True) == 0
    two_recent = [*messages[:3], *messages[9:11]]
    assert compact_loop_messages(two_recent, version_advanced=True) == 0
    messages[10]["content"] = '{"ok": false, "error": {"hint": "保存失败"}}'
    original = [message.copy() for message in messages]
    assert compact_loop_messages(messages, version_advanced=False) == 0
    assert messages == original


def test_micro_compaction_character_limit_keeps_two_latest_tools(monkeypatch):
    from agent.chat.review.compaction import compact_loop_messages

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("REVIEW_LOOP_TOOL_COMPACT_COUNT", "100")
    monkeypatch.setenv("REVIEW_LOOP_MAX_CHARS", "100")
    transcript = _transcript()
    messages = [*transcript[:5], *transcript[9:11]]
    protected = [message.copy() for message in messages[-4:]]
    assert compact_loop_messages(messages, version_advanced=False) == 1
    assert json.loads(messages[2]["content"])["stale"] is True
    assert protected == messages[-4:]


def test_tool_loop_refreshes_context_and_compacts_before_waiting(monkeypatch):
    from agent.chat.review.loop import run_agent
    from agent.chat.review.model_adapter import ModelTurn, RunBudget
    from agent.chat.review.questions import ReviewPaused
    from agent.tools.context import ToolContext
    from agent.tools.registry import ToolRegistry
    from agent.tools.schemas.inputs import ToolSpec

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")

    def call(index, name):
        return {"id": str(index), "function": {"name": name, "arguments": {"plan_version": "old"}}}

    turns = iter([
        ModelTurn("", tuple(call(i, "read_review_day") for i in range(3))),
        ModelTurn("", (call(3, "apply_review_changes"), call(4, "ask_review_question"))),
    ])

    class Adapter:
        async def request(self, role, messages, tools, budget, **options):
            return next(turns)

    results = {
        "read_review_day": {"kind": "day", "items": ["x"] * 40},
        "apply_review_changes": {"status": "committed", "plan_version": "new"},
        "ask_review_question": {"title": "范围"},
    }
    registry = ToolRegistry(
        ToolSpec(name, "", {"type": "object"}, lambda args, context, value=value: value, via_mcp=True)
        for name, value in results.items()
    )
    messages = [{"role": "system", "content": "static"}, {"role": "system", "content": "old"}]

    def refresh():
        messages[1]["content"] = "new"

    with pytest.raises(ReviewPaused):
        asyncio.run(run_agent(Adapter(), "parent", messages, registry, ToolContext(), RunBudget(),
                              refresh_context=refresh))
    tool_results = [message for message in messages if message["role"] == "tool"]
    assert messages[:2] == [{"role": "system", "content": "static"}, {"role": "system", "content": "new"}]
    assert [entry["tool_call_id"] for entry in tool_results] == ["0", "1", "2", "3", "4"]
    assert all(json.loads(entry["content"])["stale"] for entry in tool_results[:3])
    assert json.loads(tool_results[3]["content"])["data"]["plan_version"] == "new"
    assert json.loads(tool_results[4]["content"])["data"]["title"] == "范围"


class Timeline:
    def __init__(self):
        self.turns = []
        self.summary = None
        self.requests = []

    def append(self, count):
        start = len(self.turns) + 1
        self.turns.extend((f"要求 {index}", f"回答 {index}", {}, index * 3)
                          for index in range(start, start + count))

    def recent(self, key, limit=8, after_id=0, *, oldest=False):
        rows = [row for row in self.turns if row[3] > after_id]
        return rows if limit is None else (rows[:limit] if oldest else rows[-limit:])

    def get_summary(self, key):
        return self.summary

    def upsert_summary(self, key, up_to_turn_id, summary):
        assert up_to_turn_id > (self.summary[0] if self.summary else 0)
        self.summary = up_to_turn_id, summary

    def request(self, kind, payload, schema):
        assert kind == "review_summary"
        self.requests.append(payload)
        return schema(task_goal="优化行程", completed_actions=[], session_constraints=["优先室内"],
                      rejected_options=[], next_steps=[])


def test_summary_rolls_at_10_and_16_and_keeps_every_unsummarized_turn(monkeypatch):
    from agent.chat.review.compaction import load_history, update_session_summary

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_SESSION_SUMMARY_ENABLED", "1")
    timeline = Timeline()
    key = ("actor", "plan", "chat")
    timeline.append(9)
    for count in range(1, 10):
        original = timeline.turns
        timeline.turns = original[:count]
        update_session_summary(timeline, key, model=timeline)
        assert timeline.requests == []
        assert len(load_history(timeline, key)[2]) == count
        timeline.turns = original
    timeline.append(1)
    assert len(load_history(timeline, key)[2]) == 10
    update_session_summary(timeline, key, model=timeline)
    summary, mark, turns = load_history(timeline, key)
    assert summary["session_constraints"] == ["优先室内"]
    assert mark == 18 and [t.turn_id for t in turns] == [21, 24, 27, 30]
    assert timeline.requests[0]["prior_summary"] is None
    assert [t["user_text"] for t in timeline.requests[0]["turns"]] == [
        "要求 1", "要求 2", "要求 3", "要求 4", "要求 5", "要求 6",
    ]
    timeline.append(5)
    update_session_summary(timeline, key, model=timeline)
    assert len(timeline.requests) == 1 and len(load_history(timeline, key)[2]) == 9
    timeline.append(1)
    update_session_summary(timeline, key, model=timeline)
    assert timeline.requests[1]["prior_summary"] == summary
    assert [t["user_text"] for t in timeline.requests[1]["turns"]] == [
        "要求 7", "要求 8", "要求 9", "要求 10", "要求 11", "要求 12",
    ]
    _, mark, turns = load_history(timeline, key)
    assert mark == 36 and [t.turn_id for t in turns] == [39, 42, 45, 48]


def test_failed_summary_preserves_original_turns(monkeypatch):
    from agent.chat.review.compaction import load_history, update_session_summary

    class Unavailable:
        def request(self, kind, payload, schema):
            raise TimeoutError("hidden service details")

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_SESSION_SUMMARY_ENABLED", "1")
    timeline = Timeline()
    timeline.append(10)
    key = ("actor", "plan", "chat")
    update_session_summary(timeline, key, model=Unavailable())
    summary, mark, turns = load_history(timeline, key)
    assert summary is None and mark == 0
    assert [t.turn_id for t in turns] == [3, 6, 9, 12, 15, 18, 21, 24, 27, 30]


def test_empty_summary_does_not_retire_dialogue(monkeypatch):
    from agent.chat.review.compaction import load_history, update_session_summary

    class EmptySummary:
        def request(self, kind, payload, schema):
            return schema(task_goal="pl_" + "a" * 32, completed_actions=[], session_constraints=[],
                          rejected_options=[], next_steps=[])

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_SESSION_SUMMARY_ENABLED", "1")
    timeline = Timeline()
    timeline.append(10)
    key = ("actor", "plan", "chat")
    update_session_summary(timeline, key, model=EmptySummary())
    summary, watermark, turns = load_history(timeline, key)
    assert (summary, watermark) == (None, 0)
    assert len(turns) == 10


def test_summary_catches_up_when_six_more_turns_arrive_during_model_call(monkeypatch):
    from agent.chat.review.compaction import load_history, update_session_summary

    class BusyTimeline(Timeline):
        def request(self, kind, payload, schema):
            if not self.requests:
                self.append(6)
            return super().request(kind, payload, schema)

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_SESSION_SUMMARY_ENABLED", "1")
    timeline = BusyTimeline()
    timeline.append(10)
    key = ("actor", "plan", "chat")
    update_session_summary(timeline, key, model=timeline)
    assert len(timeline.requests) == 2
    _, watermark, turns = load_history(timeline, key)
    assert watermark == 36 and [turn.turn_id for turn in turns] == [39, 42, 45, 48]


def test_summary_input_redacts_secrets_and_offline_uses_recorded_watermark(monkeypatch):
    from agent.chat.review.compaction import load_history, update_session_summary
    from service.utils.replay_hooks import activate_replay_hooks

    monkeypatch.setenv("TRAVEL_CONTEXT_COMPRESSION_ENABLED", "1")
    monkeypatch.setenv("TRAVEL_SESSION_SUMMARY_ENABLED", "1")
    timeline = Timeline()
    timeline.append(10)
    timeline.turns[0] = ("请优化路线。密码：trip-secret。", "检查 pl_" + "a" * 32, {}, 3)
    key = ("actor", "plan", "chat")
    update_session_summary(timeline, key, model=timeline)
    prompt = json.dumps(timeline.requests[0], ensure_ascii=False)
    assert "trip-secret" not in prompt and "pl_" + "a" * 32 not in prompt
    assert "请优化路线" in prompt

    recorded = timeline.summary
    timeline.append(6)
    timeline.get_summary = lambda key: pytest.fail("replay cannot query the live summary store")

    class Replay:
        def get_summary(self, current_key):
            assert current_key == key
            return recorded

    with activate_replay_hooks(memory=Replay()):
        update_session_summary(timeline, key, model=timeline)
        summary, mark, turns = load_history(timeline, key)
    assert (mark, summary) == recorded
    assert turns[0].turn_id == 21
    assert len(timeline.requests) == 1


def test_summary_validation_redacts_identifiers_and_respects_json_budget():
    from agent.chat.review.compaction import SessionHandoffSummary, clean_summary

    reference = "pl_" + "b" * 32
    version = "2a" * 32
    payload = dict(task_goal=f"{reference} 用户电话 13800138000，优化行程",
                   completed_actions=[version[:14] + "完成" * 18] * 6,
                   session_constraints=["尽量选择室内"],
                   rejected_options=["雨天不要去" * 8] * 8,
                   next_steps=["确认回程时间" * 8] * 4)
    with pytest.raises(ValidationError):
        SessionHandoffSummary.model_validate({**payload, "unexpected": True})
    with pytest.raises(ValidationError):
        SessionHandoffSummary.model_validate({**payload, "next_steps": [True]})
    summary = SessionHandoffSummary.model_validate(payload)
    summary = summary.model_copy(update={"task_goal": f"{version} {summary.task_goal}"})
    result = clean_summary(summary, max_chars=400)
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    assert len(encoded) <= 400
    assert reference not in encoded and version not in encoded and "13800138000" not in encoded
    assert result["session_constraints"] == ["尽量选择室内"]
    assert "优化行程" in result["task_goal"]
    assert not result["next_steps"]


def test_summary_queries_request_oldest_and_keep_turn_ids(monkeypatch):
    from service.storage import review_conversations

    class Cursor:
        def execute(self, query, args):
            assert "id > %s" in query
            assert "ORDER BY id ASC" in query
            assert args == ("actor", "plan", "chat", 18, 10)

        def fetchall(self):
            return [{"id": 24, "user_text": "近况", "assistant_text": "回答", "context_json": "{}"}]

    @contextmanager
    def cursor():
        yield Cursor()

    monkeypatch.setattr(review_conversations, "_cursor", cursor)
    assert review_conversations.MySQLReviewStore().recent(
        ("actor", "plan", "chat"), 10, 18, oldest=True,
    ) == [("近况", "回答", {}, 24)]


def test_mysql_summary_watermark_is_monotonic_under_concurrent_writes(isolated_db, monkeypatch):
    from service.storage import planning_jobs, review_conversations

    _, connect, _ = isolated_db
    monkeypatch.setattr(planning_jobs, "connect", connect)
    review_conversations.ensure_review_conversations.cache_clear()
    review_conversations.ensure_review_conversation_summaries.cache_clear()
    store = review_conversations.MySQLReviewStore()
    key = ("actor", "plan", "chat")
    pair = [(6, {"task_goal": "旧摘要"}), (12, {"task_goal": "新摘要"})]
    try:
        review_conversations.ensure_review_conversation_summaries()
        barrier = Barrier(2, timeout=5)

        def write(mark_and_summary):
            barrier.wait()
            store.upsert_summary(key, *mark_and_summary)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(write, pair))

        assert store.get_summary(key) == pair[1]
        store.upsert_summary(key, 12, {"task_goal": "同水位不能覆盖"})
        assert store.get_summary(key) == pair[1]
        assert store.get_summary(("other", "plan", "chat")) is None
    finally:
        review_conversations.ensure_review_conversations.cache_clear()
        review_conversations.ensure_review_conversation_summaries.cache_clear()
