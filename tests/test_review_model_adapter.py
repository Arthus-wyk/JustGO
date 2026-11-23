import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from agent.chat.review.loop import run_agent
from agent.chat.review import model_adapter
from agent.chat.review.contracts import Delivery
from agent.chat.review.model_adapter import ModelAdapter, RunBudget, ReviewModelError
from agent.tools.context import ToolContext
from agent.tools.registry import ToolRegistry
from agent.tools.schemas.inputs import ToolInput, ToolSpec
from service.utils.model_client import OllamaClient, OpenAICompatibleClient
from service.utils import request_log


def reply(content="done", calls=None, finish="stop", usage=None):
    message = {"content": content, "reasoning_content": "PRIVATE_REASONING"}
    if calls is not None:
        message["tool_calls"] = calls
    return {"choices": [{"message": message, "finish_reason": finish}], "usage": usage}


def call(call_id="c1", name="lookup", arguments="{}"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


class ReviewModelAdapterTest(unittest.IsolatedAsyncioTestCase):
    async def test_final_schema_repair_reuses_history_and_disables_tools(self):
        adapter = self.make_adapter(
            reply(calls=[call()], finish="tool_calls"),
            reply('{"kind":"bad","refs":[]}'),
            reply('{"kind":"facts","refs":["budget"]}'),
        )
        executed = []
        budget = RunBudget()
        result = await run_agent(adapter, "parent", [], self.registry(lambda a, c: executed.append(a) or {}),
                                 ToolContext(), budget, schema=Delivery.model_json_schema())
        self.assertEqual(json.loads(result.content)["refs"], ["budget"])
        self.assertTrue(result.corrected_final)
        self.assertEqual(len(executed), 1)
        self.assertEqual((budget.rounds, budget.requests), (2, 3))
        self.assertFalse(self.requests[2].get("tools"))
        self.assertIn("$.kind", self.requests[2]["messages"][-1]["content"])
        self.assertTrue(any(m.get("tool_call_id") == "c1" for m in self.requests[2]["messages"]))

    async def test_final_correction_rejects_unrequested_tool_and_stops_after_three_sends(self):
        adapter = self.make_adapter(503, reply('{"kind":"bad","refs":[]}'),
                                    reply(calls=[call()], finish="tool_calls"))
        executed = []
        budget = RunBudget()
        with self.assertRaisesRegex(ReviewModelError, "MODEL_TOOL_CALL_INVALID"):
            await run_agent(adapter, "parent", [], self.registry(lambda a, c: executed.append(a)),
                            ToolContext(), budget, schema=Delivery.model_json_schema())
        self.assertEqual(executed, [])
        self.assertEqual((budget.rounds, budget.requests), (1, 3))

    async def test_invalid_unicode_is_corrected_before_delivery_parser(self):
        adapter = self.make_adapter(
            reply(r'{"kind":"candidates","refs":["\ud800"]}'),
            reply('{"kind":"clarify","refs":[]}'),
        )
        turn = await adapter.request("parent", [], [], RunBudget(), schema=Delivery.model_json_schema())
        self.assertTrue(turn.corrected_final)
        self.assertEqual(Delivery.model_validate_json(turn.content).kind, "clarify")

    async def test_retry_after_is_honored_only_within_remaining_budget(self):
        response = httpx.Response(429, headers={"Retry-After": "2"}, json={})
        adapter = self.make_adapter(response, reply())
        with patch("agent.chat.review.model_adapter.asyncio.sleep") as sleep:
            await adapter.request("parent", [], [], RunBudget())
        sleep.assert_awaited_once_with(2)

        adapter = self.make_adapter(httpx.Response(429, headers={"Retry-After": "181"}, json={}))
        with patch("agent.chat.review.model_adapter.asyncio.sleep") as sleep:
            with self.assertRaisesRegex(ReviewModelError, "MODEL_UNAVAILABLE"):
                await adapter.request("parent", [], [], RunBudget())
        sleep.assert_not_awaited()
        self.assertEqual(len(self.requests), 1)

    async def test_required_parameter_rejection_preserves_format_and_restricted_tool(self):
        adapter = self.make_adapter(self.unsupported("tool_choice"),
                                    reply(calls=[call()], finish="tool_calls"), supports_required=True)
        registry = self.registry()
        registry.register(ToolSpec("other", "Another read", ToolInput, lambda a, c: {}))
        await adapter.request("search", [], registry.ollama_schemas(), RunBudget(),
                              schema=Delivery.model_json_schema(), required_tool="lookup")
        self.assertEqual([x["tool_choice"] for x in self.requests], ["required", "auto"])
        self.assertEqual(self.requests[0]["response_format"], self.requests[1]["response_format"])
        self.assertEqual([x["function"]["name"] for x in self.requests[1]["tools"]], ["lookup"])

    async def test_invalid_tool_inputs_get_one_correction_without_reaching_handler(self):
        executed = []
        adapter = self.make_adapter(
            reply(calls=[call(arguments='{"bad":1}')], finish="tool_calls"),
            reply(calls=[call("c2", arguments='{"bad":2}')], finish="tool_calls"),
        )
        with self.assertRaisesRegex(ReviewModelError, "TOOL_ARGUMENT_INVALID"):
            await run_agent(adapter, "parent", [], self.registry(lambda a, c: executed.append(a)),
                            ToolContext(), RunBudget())
        self.assertEqual(executed, [])
        answer = json.loads(next(m["content"] for m in self.requests[1]["messages"] if m["role"] == "tool"))
        self.assertTrue(answer["error"]["hint"])
        self.assertNotIn("bad", str(answer))

    def make_adapter(self, *responses, supports_required=False):
        self.requests = []

        async def handle(request):
            self.requests.append(json.loads(request.content))
            response = responses[len(self.requests) - 1]
            if isinstance(response, Exception):
                raise response
            if isinstance(response, int):
                return httpx.Response(response, json={"error": "PRIVATE_PROVIDER_ERROR"})
            if isinstance(response, httpx.Response):
                return response
            return httpx.Response(200, json=response)

        client = OpenAICompatibleClient("https://model.example", "PRIVATE_KEY", transport=httpx.MockTransport(handle))
        return ModelAdapter(client, "test-model", supports_required=supports_required)

    async def test_retry_then_degrade_and_keep_schema_validation(self):
        schema = {"type": "object", "required": ["ok"]}
        adapter = self.make_adapter({"choices": []}, {"choices": []}, reply('{"ok":true}'))
        budget = RunBudget()
        turn = await adapter.request("parent", [], [], budget, schema=schema)
        self.assertEqual(turn.content, '{"ok":true}')
        self.assertEqual((budget.rounds, budget.requests), (1, 3))
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertNotIn("response_format", self.requests[2])
        self.assertIn("JSON Schema", self.requests[2]["messages"][-1]["content"])
        adapter = self.make_adapter(self.unsupported("response_format"), reply("{}"), reply("{}"))
        with self.assertRaisesRegex(ReviewModelError, "MODEL_SCHEMA_INVALID"):
            await adapter.request("parent", [], [], RunBudget(), schema=schema)
        self.assertEqual(len(self.requests), 3)

    @staticmethod
    def unsupported(param):
        return httpx.Response(400, json={"error": {"code": "unsupported_parameter", "param": param}})

    async def test_required_is_used_once_and_falls_back(self):
        adapter = self.make_adapter({"choices": []}, reply(calls=[call()], finish="tool_calls"),
                                    reply(calls=[call("c2")], finish="tool_calls"), supports_required=True)
        budget = RunBudget()
        tools = self.registry().ollama_schemas()
        for _ in range(2):
            await adapter.request("parent", [], tools, budget, required_tool="lookup")
        self.assertEqual([x["tool_choice"] for x in self.requests], ["required", "auto", "auto"])
        self.assertEqual(budget.requests, 3)

    async def test_retry_timeout_5xx_and_fail_fast_on_auth_or_bad_shape(self):
        for first in (httpx.ReadTimeout("PRIVATE_TIMEOUT"), 503, {"choices": []}, reply("")):
            adapter = self.make_adapter(first, reply())
            budget = RunBudget()
            await adapter.request("parent", [], [], budget)
            self.assertEqual(budget.requests, 2)
        for response, code in ((401, "MODEL_REJECTED"), (400, "MODEL_REJECTED"), (422, "MODEL_REJECTED")):
            adapter = self.make_adapter(response)
            with self.assertRaisesRegex(ReviewModelError, code):
                await adapter.request("parent", [], [], RunBudget(), schema=Delivery.model_json_schema())
            self.assertEqual(len(self.requests), 1)

    async def test_identifies_boundary_for_invalid_model_responses(self):
        cases = [
            ("response envelope", {"choices": [{}]}, False, KeyError, "message", "MODEL_ENVELOPE_INVALID"),
            ("JSON decoding", reply("plain text with no JSON"), False, ValueError, "invalid_json", "MODEL_JSON_INVALID"),
            ("result schema", reply('{"kind":"unknown","refs":[]}'), False, ValueError, "invalid_schema", "MODEL_SCHEMA_INVALID"),
            ("truncated response", reply("{}", finish="length"), False, ValueError, "truncated_output", "MODEL_OUTPUT_TRUNCATED"),
            ("missing tool payload", reply(finish="tool_calls"), False, ValueError, "invalid_tool_response", "MODEL_TOOL_CALL_INVALID"),
            ("invalid tool arguments", reply(calls=[call(arguments="not json")], finish="tool_calls"),
             False, ValueError, "invalid_tool_response", "MODEL_TOOL_CALL_INVALID"),
            ("duplicate tool ID", reply(calls=[call(), call()], finish="tool_calls"),
             True, ValueError, "invalid_tool_response", "MODEL_TOOL_CALL_INVALID"),
        ]
        for boundary, response, normalized, error_type, detail, code in cases:
            with self.subTest(boundary=boundary):
                adapter = self.make_adapter(response, response)
                tools = self.registry().ollama_schemas()
                with patch.object(adapter, "_normalize", wraps=adapter._normalize) as normalize, \
                        patch.object(model_adapter, "_classify", wraps=model_adapter._classify) as classify:
                    with self.assertRaisesRegex(ReviewModelError, code):
                        await adapter.request("search", [], tools, RunBudget(), schema=Delivery.model_json_schema())
                self.assertEqual(classify.call_count, 2)
                cause = classify.call_args.args[0]
                self.assertIsInstance(cause, error_type)
                self.assertIn(detail, str(getattr(cause, "code", cause)))
                self.assertEqual(normalize.called, normalized)
                self.assertEqual(len(self.requests), 2)

    async def test_parent_child_and_resume_share_rounds(self):
        now = [0.0]
        budget = RunBudget(clock=lambda: now[0])
        adapter = self.make_adapter(*[reply() for _ in range(14)])
        for _ in range(8):
            await adapter.request("parent", [], [], budget)
        now[0] += 300
        for _ in range(6):
            await adapter.request("search", [], [], budget)
        with self.assertRaisesRegex(ReviewModelError, "BUDGET_EXHAUSTED"):
            await adapter.request("search", [], [], budget)
        self.assertEqual((budget.rounds, budget.requests, len(self.requests)), (14, 14, 14))

    async def test_per_role_and_physical_request_limits(self):
        adapter = self.make_adapter(*[reply() for _ in range(8)])
        budget = RunBudget()
        for _ in range(8):
            await adapter.request("search", [], [], budget)
        with self.assertRaisesRegex(ReviewModelError, "BUDGET_EXHAUSTED"):
            await adapter.request("search", [], [], budget)
        self.assertEqual(len(self.requests), 8)
        adapter = self.make_adapter(*([{"choices": []}, reply()] * 11))
        budget = RunBudget()
        for role in ["parent"] * 6 + ["search"] * 5:
            await adapter.request(role, [], [], budget)
        with self.assertRaisesRegex(ReviewModelError, "BUDGET_EXHAUSTED"):
            await adapter.request("search", [], [], budget)
        self.assertEqual(len(self.requests), 22)

    def registry(self, handler=lambda a, c: {"found": True}):
        return ToolRegistry([ToolSpec("lookup", "Read a value", ToolInput, handler)])

    async def test_loop_passes_tool_ids_and_rejects_incomplete_batches(self):
        executed = []
        registry = self.registry(lambda a, c: executed.append(a) or {"found": True})
        adapter = self.make_adapter(reply(calls=[call("c1"), call("c2", arguments="{}")], finish="tool_calls"), reply())
        budget = RunBudget()
        answer = await run_agent(adapter, "parent", [], registry, ToolContext(), budget)
        self.assertEqual(answer.content, "done")
        self.assertEqual(len(executed), 2)
        self.assertEqual([m["tool_call_id"] for m in self.requests[1]["messages"] if m["role"] == "tool"], ["c1", "c2"])
        self.assertEqual(budget.tools, 2)

        invalid = reply(calls=[call(), call()], finish="tool_calls")
        adapter = self.make_adapter(invalid, invalid)
        with self.assertRaisesRegex(ReviewModelError, "MODEL_TOOL_CALL_INVALID"):
            await run_agent(adapter, "parent", [], registry, ToolContext(), RunBudget())
        self.assertEqual(len(executed), 2)

    async def test_nested_loop_completes_more_than_six_rounds(self):
        adapter = self.make_adapter(reply(calls=[call()], finish="tool_calls"),
                                    *[reply(calls=[call(f"child-{i}")], finish="tool_calls") for i in range(5)],
                                    reply("child done"), reply("parent done"))
        budget = RunBudget()

        async def delegate(arguments, context):
            result = await run_agent(adapter, "search", [], self.registry(), context, budget)
            return {"result": result.content}

        result = await run_agent(adapter, "parent", [], self.registry(delegate), ToolContext(), budget)
        self.assertEqual(result.content, "parent done")
        self.assertEqual((budget.rounds, budget.requests, budget.tools), (8, 8, 6))
        self.assertIn("child done", self.requests[-1]["messages"][-1]["content"])

    async def test_rejected_tool_calls_count_and_stop_at_limit(self):
        adapter = self.make_adapter(reply(calls=[call(f"c{i}", "unknown") for i in range(25)], finish="tool_calls"))
        budget = RunBudget()
        with self.assertRaisesRegex(ReviewModelError, "BUDGET_EXHAUSTED"):
            await run_agent(adapter, "parent", [], self.registry(), ToolContext(), budget)
        self.assertEqual((budget.tools, len(self.requests)), (24, 1))

    async def test_active_time_survives_resume_and_caps_individual_attempt(self):
        now = [0.0]
        budget = RunBudget(clock=lambda: now[0])
        adapter = self.make_adapter(reply(), reply())
        with budget.active():
            now[0] += 170
            self.assertEqual(budget.remaining(), 10)
            await adapter.request("parent", [], [], budget)
        now[0] += 1000
        self.assertEqual(budget.remaining(), 10)
        with budget.active():
            now[0] += 10
            with self.assertRaisesRegex(ReviewModelError, "BUDGET_EXHAUSTED"):
                await adapter.request("search", [], [], budget)
        self.assertEqual(len(self.requests), 1)

        original_wait = asyncio.wait_for
        with patch("agent.chat.review.model_adapter.asyncio.wait_for", wraps=original_wait) as wait:
            await adapter.request("parent", [], [], RunBudget())
            self.assertEqual(wait.call_args.args[1], 25)

    async def test_ollama_tool_pairing_without_openai_tool_choice(self):
        requests = []

        async def handle(request):
            requests.append(json.loads(request.content))
            message = {"role": "assistant", "content": "done"}
            if len(requests) == 1:
                message = {"role": "assistant", "content": "", "tool_calls": [
                    {"function": {"name": "lookup", "arguments": {}}},
                ]}
            return httpx.Response(200, json={"done": True, "done_reason": "stop", "message": message})

        client = OllamaClient(host="http://model.example", transport=httpx.MockTransport(handle))
        try:
            budget = RunBudget()
            answer = await run_agent(ModelAdapter(client, "test-model", supports_required=True),
                                     "parent", [], self.registry(), ToolContext(), budget, required_tool="lookup")
        finally:
            await client._client.aclose()
        self.assertEqual(answer.content, "done")
        self.assertEqual(budget.requests, 2)
        self.assertNotIn("tool_choice", requests[0])
        self.assertEqual(requests[1]["messages"][-1]["tool_name"], "lookup")

    async def test_ollama_invalid_json_gets_a_controlled_correction(self):
        requests = []

        async def handle(request):
            requests.append(json.loads(request.content))
            content = '{"kind":"clarify","refs":[],}' if len(requests) == 1 else '{"kind":"clarify","refs":[]}'
            return httpx.Response(200, json={"done": True, "done_reason": "stop",
                                            "message": {"role": "assistant", "content": content}})

        client = OllamaClient(host="http://model.example", transport=httpx.MockTransport(handle))
        adapter = ModelAdapter(client, "test-model")
        try:
            result = await adapter.request("search", [], self.registry().ollama_schemas(), RunBudget(),
                                           schema=Delivery.model_json_schema())
        finally:
            await adapter.aclose()
        self.assertTrue(result.corrected_final)
        self.assertEqual(len(requests), 2)
        self.assertFalse(requests[-1].get("tools"))

    async def test_review_wire_logs_contain_metadata_only(self):
        adapter = self.make_adapter(reply())
        with patch("service.utils.request_log.write_event") as wire:
            await adapter.request("parent", [{"role": "user", "content": "PRIVATE_ADDRESS"}], [], RunBudget())
        self.assertIn("PRIVATE_ADDRESS", str(self.requests))
        records = wire.call_args_list
        self.assertEqual([record.args[0] for record in records], ["model.requests", "model.responses"])
        self.assertEqual(records[0].args[1]["call_id"], records[1].args[1]["call_id"])
        self.assertNotIn("PRIVATE_", str(records))

    async def test_review_failure_logs_exclude_private_context_and_error_bodies(self):
        adapter = self.make_adapter(httpx.ReadTimeout("PRIVATE_EXCEPTION"), 401)
        token = request_log.context.set({"request_id": "safe-id", "note": "PRIVATE_CONTEXT"})
        try:
            with TemporaryDirectory() as folder, patch.object(request_log, "LOG_DIR", Path(folder)), \
                    patch.object(request_log, "_handlers", {}):
                try:
                    with self.assertRaisesRegex(ReviewModelError, "MODEL_REJECTED"):
                        await adapter.request("parent", [{"role": "user", "content": "PRIVATE_ADDRESS"}], [], RunBudget())
                    records = "".join(path.read_text(encoding="utf-8") for path in Path(folder).glob("*.log"))
                finally:
                    request_log.close_handlers()
        finally:
            request_log.context.reset(token)
        self.assertIn("safe-id", records)
        self.assertIn("MODEL_TIMEOUT", records)
        self.assertIn("MODEL_REJECTED", records)
        self.assertNotIn("PRIVATE_", records)

    async def test_concurrent_correction_uses_required_then_auto(self):
        adapter = self.make_adapter(reply(calls=[call()], finish="tool_calls"),
                                    reply(calls=[call("c2")], finish="tool_calls"), supports_required=True)
        budget = RunBudget()
        tools = self.registry().ollama_schemas()
        await asyncio.gather(*(adapter.request("parent", [], tools, budget, required_tool="lookup") for _ in range(2)))
        self.assertEqual([x["tool_choice"] for x in self.requests], ["required", "auto"])
        self.assertEqual((budget.rounds, budget.requests), (2, 2))

    async def test_downgraded_output_rejects_non_json_numbers(self):
        schema = {"type": "object", "properties": {"amount": {"type": "number"}}}
        for value in ("NaN", "Infinity", "-Infinity"):
            invalid = reply('{"amount":' + value + '}')
            adapter = self.make_adapter(self.unsupported("response_format"), invalid, invalid)
            with self.assertRaisesRegex(ReviewModelError, "MODEL_JSON_INVALID"):
                await adapter.request("parent", [], [], RunBudget(), schema=schema)

    async def test_non_function_call_does_not_dispatch(self):
        invalid = {**call("wrong"), "type": "custom"}
        invalid_reply = reply(calls=[invalid], finish="tool_calls")
        adapter = self.make_adapter(invalid_reply, invalid_reply)
        executed = []
        with self.assertRaisesRegex(ReviewModelError, "MODEL_TOOL_CALL_INVALID"):
            await run_agent(adapter, "parent", [], self.registry(lambda a, c: executed.append(a)),
                            ToolContext(), RunBudget())
        self.assertEqual(executed, [])

    async def test_shared_client_logs_do_not_include_review_usage_payload(self):
        client_reply = reply(finish="length", usage={"private": "PRIVATE_USAGE"})
        adapter = self.make_adapter(client_reply, client_reply)
        with self.assertLogs("service.utils.model_client", level="INFO") as logger:
            with self.assertRaisesRegex(ReviewModelError, "MODEL_OUTPUT_TRUNCATED"):
                await adapter.request("parent", [], [], RunBudget(), schema={"type": "object"})
        self.assertNotIn("PRIVATE_USAGE", str(logger.output))

        invalid = reply('{"ok":true}', finish="PRIVATE_FINISH_REASON", usage={"private": "PRIVATE_USAGE"})
        adapter = self.make_adapter(invalid, invalid)
        with self.assertNoLogs("service.utils.model_client", level="INFO"):
            with self.assertRaisesRegex(ReviewModelError, "MODEL_ENVELOPE_INVALID"):
                await adapter.request("parent", [], [], RunBudget(), schema={"type": "object"})
