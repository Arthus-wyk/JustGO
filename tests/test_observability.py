import unittest
import asyncio
from unittest.mock import AsyncMock, patch
from contextlib import nullcontext

from opentelemetry import trace

from observability import configure, span
from observability.sanitization import sanitize
from observability.context import create_trace_context, use_trace_context


class ObservabilityTests(unittest.TestCase):
    def tearDown(self):
        configure(None)

    def test_redaction_does_not_mutate_input(self):
        original = {"api_key": "secret", "nested": {"Authorization": "Bearer abc"}}
        result = sanitize(original, capture_content=True, max_length=100)
        self.assertEqual(result, {"api_key": "[REDACTED]", "nested": {"Authorization": "[REDACTED]"}})
        self.assertEqual(original["api_key"], "secret")

    def test_json_string_and_embedded_credentials_are_redacted(self):
        source = '{"headers":{"Authorization":"Bearer abc"},"url":"https://example.org/?api_key=private"}'
        result = sanitize(source, capture_content=True, max_length=500)
        self.assertNotIn("abc", result)
        self.assertNotIn("private", result)

    def test_nested_json_content_and_url_tokens_are_redacted(self):
        from observability.langfuse_backend import mask_exported_spans
        from types import SimpleNamespace
        import json
        value = json.dumps({"content": json.dumps({"password": "hidden-password", "token": "hidden-token"}),
                            "url": "https://example.org/?token=hidden-url-token"})
        data = SimpleNamespace(attributes={"langfuse.observation.input": value})
        result = mask_exported_spans(SimpleNamespace(spans={"span": data}), capture_content=True, max_length=1000)
        output = result.span_patches["span"].set_attributes["langfuse.observation.input"]
        self.assertNotIn("hidden-password", output)
        self.assertNotIn("hidden-token", output)
        self.assertNotIn("hidden-url-token", output)

    def test_known_configured_secret_is_removed_from_free_text(self):
        from observability.langfuse_backend import mask_exported_spans
        from types import SimpleNamespace
        data = SimpleNamespace(attributes={"langfuse.observation.input": '"unlabelled PRIVATE_KEY_VALUE in text"'})
        result = mask_exported_spans(SimpleNamespace(spans={"span": data}), capture_content=True,
                                     max_length=200, secret_values=("PRIVATE_KEY_VALUE",))
        self.assertNotIn("PRIVATE_KEY_VALUE", result.span_patches["span"].set_attributes["langfuse.observation.input"])

    def test_configured_secrets_include_environment_and_dotenv_without_unrelated_values(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from observability.sanitization import configured_secrets
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"LLM_API_KEY": "env-secret"}, clear=True):
            path = Path(directory) / ".env"
            path.write_text('LANGFUSE_SECRET_KEY="file-secret"\nREVIEW_CHILD_MAX_TOKENS=50\n', encoding="utf-8")
            values = configured_secrets(path)
        self.assertEqual(set(values), {"env-secret", "file-secret"})

    def test_usage_fields_accept_only_numeric_values(self):
        from observability.langfuse_backend import mask_exported_spans
        from types import SimpleNamespace
        import json
        data = SimpleNamespace(attributes={"langfuse.observation.usage_details":
                                           '{"input": 10, "output": 4, "untrusted": "SECRET_VALUE"}'})
        result = mask_exported_spans(SimpleNamespace(spans={"span": data}), capture_content=False, max_length=200,
                                     secret_values=("SECRET_VALUE",))
        value = result.span_patches["span"].set_attributes["langfuse.observation.usage_details"]
        self.assertEqual(json.loads(value), {"input": 10, "output": 4})

    def test_export_limits_the_entire_captured_payload(self):
        from observability.langfuse_backend import mask_exported_spans
        from types import SimpleNamespace
        import json
        payload = json.dumps({"messages": ["long message"] * 100})
        data = SimpleNamespace(attributes={"langfuse.observation.input": payload})
        result = mask_exported_spans(SimpleNamespace(spans={"span": data}), capture_content=True, max_length=80)
        output = result.span_patches["span"].set_attributes["langfuse.observation.input"]
        self.assertLessEqual(len(output), 80)
        json.loads(output)

    def test_export_mask_also_covers_callback_attributes(self):
        from types import SimpleNamespace
        from observability.langfuse_backend import mask_exported_spans

        span = SimpleNamespace(attributes={
            "langfuse.observation.input": '{"Authorization":"Bearer secret"}',
            "langfuse.observation.metadata.worker_id": '"worker-1"',
            "http.request.header.authorization": "Bearer secret",
        })
        result = mask_exported_spans(SimpleNamespace(spans={"span": span}),
                                     capture_content=False, max_length=200)
        patch = result.span_patches["span"]
        self.assertNotIn("secret", str(patch))
        self.assertIn("http.request.header.authorization", patch.delete_attributes)
        self.assertEqual(patch.set_attributes["langfuse.observation.metadata.worker_id"], '"worker-1"')

    def test_real_graph_callback_does_not_export_private_error(self):
        from uuid import uuid4
        from langfuse import Langfuse
        from langgraph.graph import StateGraph, START, END
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from observability.langfuse_backend import LangfuseBackend, mask_exported_spans

        exporter, provider = InMemorySpanExporter(), TracerProvider()
        backend = LangfuseBackend.__new__(LangfuseBackend)
        backend.public_key = uuid4().hex
        backend.client = Langfuse(public_key=backend.public_key, secret_key="test", tracer_provider=provider,
                                  span_exporter=exporter, flush_at=1,
                                  mask_otel_spans=lambda params: mask_exported_spans(
                                      params, capture_content=False, max_length=2000))
        def fail(state):
            raise ValueError("PRIVATE_SECRET_EXAMPLE")
        graph = StateGraph(dict).add_node("fail", fail).add_edge(START, "fail").add_edge("fail", END).compile()
        try:
            with self.assertRaises(ValueError):
                graph.invoke({}, config={"callbacks": [backend.callback()]})
            backend.flush()
            spans = exporter.get_finished_spans()
            self.assertTrue(spans)
            self.assertNotIn("PRIVATE_SECRET_EXAMPLE", repr([(dict(s.attributes), s.status.description,
                                                               [(e.name, dict(e.attributes or {})) for e in s.events])
                                                              for s in spans]))
        finally:
            provider.shutdown()

    def test_real_graph_callback_redacts_input_and_output_without_changing_result(self):
        from uuid import uuid4
        from langfuse import Langfuse
        from langgraph.graph import StateGraph, START, END
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from observability.langfuse_backend import LangfuseBackend, mask_exported_spans

        exporter, provider = InMemorySpanExporter(), TracerProvider()
        backend = LangfuseBackend.__new__(LangfuseBackend)
        backend.public_key = uuid4().hex
        backend.client = Langfuse(public_key=backend.public_key, secret_key="test", tracer_provider=provider,
                                  span_exporter=exporter, flush_at=1,
                                  mask_otel_spans=lambda params: mask_exported_spans(
                                      params, capture_content=False, max_length=2000))
        graph = StateGraph(dict).add_node("copy", lambda state: state).add_edge(START, "copy").add_edge("copy", END).compile()
        try:
            result = graph.invoke({"text": "PRIVATE_ADDRESS_EXAMPLE"}, config={"callbacks": [backend.callback()]})
            backend.flush()
            spans = exporter.get_finished_spans()
            self.assertEqual(result["text"], "PRIVATE_ADDRESS_EXAMPLE")
            self.assertGreaterEqual(len(spans), 2)
            self.assertNotIn("PRIVATE_ADDRESS_EXAMPLE", repr([dict(s.attributes) for s in spans]))
        finally:
            provider.shutdown()

    def test_langfuse_backend_reads_project_configuration(self):
        from observability.langfuse_backend import LangfuseBackend
        values = {"LANGFUSE_PUBLIC_KEY": "public", "LANGFUSE_SECRET_KEY": "secret",
                  "LANGFUSE_BASE_URL": "https://telemetry.example", "OBSERVABILITY_MAX_LENGTH": "100"}
        with patch("observability.langfuse_backend.get_env_or_dotenv", side_effect=lambda key, default="": values.get(key, default)), \
             patch("observability.langfuse_backend.Langfuse") as client:
            backend = LangfuseBackend()
        self.assertEqual(client.call_args.kwargs["public_key"], "public")
        self.assertEqual(client.call_args.kwargs["secret_key"], "secret")
        self.assertEqual(client.call_args.kwargs["base_url"], "https://telemetry.example")
        self.assertEqual(backend.max_length, 100)

    def test_planning_agent_passes_callback_and_records_output(self):
        from agent.planning.planner import run_planning_action

        class RecordingBackend:
            def __init__(self):
                self.records = []

            def callback(self):
                return "callback"

            def start(self, name, **kwargs):
                backend = self
                class Observation:
                    def __enter__(self):
                        backend.records.append((name, kwargs))
                        return self
                    def update(self, **values):
                        backend.records.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()

        class Graph:
            def invoke(self, initial, config=None):
                self.config = config
                return {**initial, "result": "done"}

        backend, graph = RecordingBackend(), Graph()
        configure(backend)
        with patch("agent.planning.planner.GRAPH", graph):
            result = run_planning_action({"name": "trip"}, "test", {})
        self.assertEqual(graph.config, {"callbacks": ["callback"]})
        self.assertEqual(backend.records[0][0], "planning_agent")
        self.assertEqual(backend.records[1]["output"], result)

    def test_tool_dispatch_records_validation_and_result(self):
        from agent.tools.context import ToolContext
        from agent.tools.dispatcher import ToolExecutor
        from agent.tools.registry import ToolRegistry
        from agent.tools.schemas.inputs import ToolSpec

        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        events.append((name, kwargs))
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()

        async def invoke():
            registry = ToolRegistry([ToolSpec("example", "example", {"type": "object"}, lambda *_: {"ok": True})])
            return await ToolExecutor(registry).execute("example", {}, ToolContext(), allowed={"example"})

        configure(Backend())
        result = asyncio.run(invoke())
        self.assertTrue(result.success)
        self.assertEqual(events[0][0], "example")
        self.assertEqual(events[0][1]["kind"], "tool")
        self.assertEqual(events[-1]["output"], result.to_dict())

    def test_tool_telemetry_serialization_cannot_fail_business_result(self):
        from agent.tools.context import ToolContext
        from agent.tools.dispatcher import ToolExecutor
        from agent.tools.registry import ToolRegistry
        from agent.tools.schemas.outputs import ToolResult

        result = ToolResult(status="success", data=object())
        executor = ToolExecutor(ToolRegistry([]))
        with patch.object(executor, "_execute", AsyncMock(return_value=result)):
            actual = asyncio.run(executor.execute("example", {}, ToolContext(), allowed={"example"}))
        self.assertIs(actual, result)

    def test_unknown_tool_name_is_not_exported(self):
        from agent.tools.context import ToolContext
        from agent.tools.dispatcher import ToolExecutor
        from agent.tools.registry import ToolRegistry
        records = []
        class Backend:
            def start(self, name, **kwargs):
                records.append(name)
                return nullcontext(type("Observation", (), {"update": lambda *args, **kwargs: None})())
        configure(Backend())
        asyncio.run(ToolExecutor(ToolRegistry([])).execute("private-user-text", {}, ToolContext(), allowed=set()))
        self.assertEqual(records, ["unknown_tool"])

    def test_private_mcp_records_one_logical_tool_call(self):
        from agent.tools.context import ToolContext
        from agent.tools.dispatcher import ToolExecutor
        from agent.tools.mcp import private_tool_session
        from agent.tools.registry import ToolRegistry
        from agent.tools.schemas.inputs import ToolSpec
        names = []
        class Backend:
            def start(self, name, **kwargs):
                names.append((name, kwargs["kind"]))
                return nullcontext(type("Observation", (), {"update": lambda *args, **kwargs: None})())
        async def run():
            registry = ToolRegistry([ToolSpec("example", "example", {"type": "object"}, lambda *_: {"ok": True})])
            async with private_tool_session(registry) as bound:
                return await ToolExecutor(bound).execute("example", {}, ToolContext(), allowed=bound.names)
        configure(Backend())
        result = asyncio.run(run())
        self.assertTrue(result.success)
        self.assertEqual([name for name, kind in names if kind == "tool"], ["example"])

    def test_private_mcp_propagates_parent_context_to_nested_work(self):
        from uuid import uuid4
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from observability.langfuse_backend import LangfuseBackend
        from agent.tools.context import ToolContext
        from agent.tools.dispatcher import ToolExecutor
        from agent.tools.mcp import private_tool_session
        from agent.tools.registry import ToolRegistry
        from agent.tools.schemas.inputs import ToolSpec
        exporter, provider = InMemorySpanExporter(), TracerProvider()
        backend = LangfuseBackend.__new__(LangfuseBackend)
        backend.client = Langfuse(public_key=uuid4().hex, secret_key="test", tracer_provider=provider,
                                  span_exporter=exporter, flush_at=1)
        async def nested(*args):
            with span("nested_agent", kind="agent"):
                return {"ok": True}
        async def run():
            registry = ToolRegistry([ToolSpec("delegate", "delegate", {"type": "object"}, nested)])
            with span("parent_agent", kind="agent"):
                async with private_tool_session(registry) as bound:
                    await ToolExecutor(bound).execute("delegate", {}, ToolContext(), allowed=bound.names)
        configure(backend)
        try:
            asyncio.run(run())
            backend.flush()
            spans = {item.name: item for item in exporter.get_finished_spans()}
            self.assertEqual(spans["nested_agent"].context.trace_id, spans["delegate"].context.trace_id)
            self.assertEqual(spans["nested_agent"].parent.span_id, spans["tool_attempt"].context.span_id)
        finally:
            provider.shutdown()

    def test_parallel_private_mcp_requests_keep_separate_parents(self):
        from uuid import uuid4
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from observability.langfuse_backend import LangfuseBackend
        from agent.tools.context import ToolContext
        from agent.tools.dispatcher import ToolExecutor
        from agent.tools.mcp import private_tool_session
        from agent.tools.registry import ToolRegistry
        from agent.tools.schemas.inputs import ToolSpec
        exporter, provider = InMemorySpanExporter(), TracerProvider()
        backend = LangfuseBackend.__new__(LangfuseBackend)
        backend.client = Langfuse(public_key=uuid4().hex, secret_key="test", tracer_provider=provider,
                                  span_exporter=exporter, flush_at=1)
        async def first(*args):
            await asyncio.sleep(0.01)
            with span("nested_first"):
                return {"ok": True}
        async def second(*args):
            await asyncio.sleep(0)
            with span("nested_second"):
                return {"ok": True}
        async def run():
            registry = ToolRegistry([ToolSpec("first", "first", {"type": "object"}, first),
                                     ToolSpec("second", "second", {"type": "object"}, second)])
            with span("parent_agent"):
                async with private_tool_session(registry) as bound:
                    executor = ToolExecutor(bound)
                    await asyncio.gather(*(executor.execute(name, {}, ToolContext(), allowed=bound.names)
                                           for name in ("first", "second")))
        configure(backend)
        try:
            asyncio.run(run())
            backend.flush()
            spans = list(exporter.get_finished_spans())
            by_id = {item.context.span_id: item for item in spans}
            nested = [item for item in spans if item.name.startswith("nested_")]
            self.assertEqual(len(nested), 2)
            for child in nested:
                attempt = by_id[child.parent.span_id]
                tool = by_id[attempt.parent.span_id]
                self.assertEqual(tool.name, child.name.removeprefix("nested_"))
        finally:
            provider.shutdown()

    def test_review_agent_records_failure_result(self):
        from agent.chat.review.workflow import ReviewWorkflow
        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        events.append((name, kwargs))
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()

        workflow = ReviewWorkflow.__new__(ReviewWorkflow)
        configure(Backend())
        with patch.object(workflow, "_message", AsyncMock(return_value={"status": "failed", "error": "FAILED"})), \
             patch("agent.chat.review.workflow.review_trace", return_value=nullcontext(None)), \
             patch("agent.chat.review.workflow.finish_review_trace"):
            result = asyncio.run(workflow.message("actor", "plan", {"conversation_id": "chat", "text": "help",
                                                                      "plan_version": "a" * 64, "message_id": "msg"}))
        self.assertEqual(events[0][0], "review_agent")
        self.assertEqual(events[-1]["level"], "ERROR")
        self.assertEqual(events[-1]["output"], result)

    def test_review_role_agent_records_input_and_output(self):
        from agent.chat.review.loop import run_agent
        from agent.chat.review.model_adapter import ModelTurn, RunBudget
        from agent.tools.context import ToolContext
        from agent.tools.registry import ToolRegistry
        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        events.append((name, kwargs))
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()
        adapter = type("Adapter", (), {})()
        adapter.request = AsyncMock(return_value=ModelTurn("done", [], False))
        configure(Backend())
        result = asyncio.run(run_agent(adapter, "search", [{"role": "user", "content": "find"}],
                                       ToolRegistry([]), ToolContext(), RunBudget()))
        self.assertEqual(result.content, "done")
        self.assertEqual(events[0][0], "review_search_agent")
        self.assertEqual(events[0][1]["kind"], "agent")
        self.assertEqual(events[-1]["output"]["content"], "done")

    def test_nonstream_model_call_records_actual_usage_once(self):
        from types import SimpleNamespace
        from observability.model import observe_model_call

        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        events.append((name, kwargs))
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()

        @observe_model_call
        async def chat(client, **kwargs):
            return SimpleNamespace(message=SimpleNamespace(content="answer", tool_calls=[]),
                                   prompt_eval_count=10, eval_count=3)

        configure(Backend())
        asyncio.run(chat(None, model="model", messages=[{"role": "user", "content": "hi"}], stream=False))
        self.assertEqual(events[0][1]["kind"], "generation")
        self.assertEqual(events[0][1]["model"], "model")
        self.assertEqual(events[-1]["usage_details"], {"input": 10, "output": 3})
        self.assertEqual(len(events), 2)

    def test_missing_provider_usage_is_not_recorded_as_zero(self):
        from observability.model import observe_model_call
        from service.utils.model_client import response_chunk
        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()
        @observe_model_call
        async def chat(client, **kwargs):
            return response_chunk({"content": "done"})
        configure(Backend())
        asyncio.run(chat(None, model="model", messages=[]))
        self.assertNotIn("usage_details", events[-1])

    def test_partial_provider_usage_does_not_invent_other_token_count(self):
        from observability.model import observe_model_call
        from service.utils.model_client import response_chunk
        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()
        @observe_model_call
        async def chat(client, **kwargs):
            return response_chunk({"content": "done"}, {"prompt_tokens": 12})
        configure(Backend())
        asyncio.run(chat(None, model="model", messages=[]))
        self.assertEqual(events[-1]["usage_details"], {"input": 12})

    def test_streaming_model_attempt_records_once_after_consumption(self):
        from types import SimpleNamespace
        from infrastructure.llm import request_model_with_retry, RetryConfig

        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        events.append((name, kwargs))
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()
        class Client:
            async def chat(self, **kwargs):
                async def chunks():
                    yield SimpleNamespace(message=SimpleNamespace(content="hello", tool_calls=[]),
                                          prompt_eval_count=4, eval_count=2, finish_reason="stop")
                return chunks()

        configure(Backend())
        with patch("infrastructure.llm.record_event"):
            response, _, error = asyncio.run(request_model_with_retry(
                ollama=Client(), model="model", messages=[], tools=[], use_streaming=True,
                config=RetryConfig(max_attempts=1)))
        self.assertIsNone(error)
        self.assertEqual(response.message.content, "hello")
        self.assertEqual([event[0] for event in events if isinstance(event, tuple)], ["model_request"])
        self.assertEqual(events[-1]["usage_details"], {"input": 4, "output": 2})

    def test_stream_without_usage_does_not_record_zero_tokens(self):
        from types import SimpleNamespace
        from infrastructure.llm import request_model_with_retry, RetryConfig
        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()
        class Client:
            async def chat(self, **kwargs):
                async def chunks():
                    yield SimpleNamespace(message=SimpleNamespace(content="answer", tool_calls=[]), finish_reason="stop")
                return chunks()
        configure(Backend())
        with patch("infrastructure.llm.record_event"):
            asyncio.run(request_model_with_retry(ollama=Client(), model="model", messages=[], tools=[],
                                               use_streaming=True, config=RetryConfig(max_attempts=1)))
        self.assertNotIn("usage_details", events[-1])

    def test_graph_node_retries_have_separate_attempt_spans(self):
        from langgraph.graph import StateGraph, START, END
        from langgraph.types import RetryPolicy
        from agent.planning.runtime.agent_loop import _logged_node
        records = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        records.append((name, kwargs))
                        return self
                    def update(self, **values):
                        records.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()
        calls = []
        def flaky(state):
            calls.append(True)
            if len(calls) == 1:
                raise RuntimeError("retry")
            return {"trace": ["done"]}
        configure(Backend())
        validator = type("Validator", (), {"iter_errors": lambda self, value: iter(())})()
        with patch("agent.planning.runtime.agent_loop.NODE_OUTPUT_VALIDATORS", {"test": validator}), \
             patch("service.utils.request_log.log_error"):
            graph = StateGraph(dict).add_node("test", _logged_node("test", flaky),
                        retry_policy=RetryPolicy(max_attempts=2, initial_interval=0.01, jitter=False,
                                                 retry_on=RuntimeError))
            result = graph.add_edge(START, "test").add_edge("test", END).compile().invoke({"plan": {}})
        attempts = [record[1]["metadata"]["attempt"] for record in records if isinstance(record, tuple)]
        self.assertEqual(attempts, [1, 2])
        self.assertEqual(result["trace"], ["done"])

    def test_conditional_route_records_chosen_destination(self):
        from agent.planning.runtime.agent_loop import _logged_route
        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()
        configure(Backend())
        route = _logged_route("coordinator", lambda state: "audit_agent")
        self.assertEqual(route({}), "audit_agent")
        self.assertEqual(events[0]["metadata"], {"stage": "coordinator", "route": "audit_agent"})

    def test_persisted_context_restores_same_trace(self):
        carrier = create_trace_context()
        with use_trace_context(carrier):
            first = trace.get_current_span().get_span_context().trace_id
        with use_trace_context(carrier):
            second = trace.get_current_span().get_span_context().trace_id
        self.assertNotEqual(first, 0)
        self.assertEqual(first, second)

    def test_parallel_contexts_are_isolated(self):
        async def run(carrier):
            with use_trace_context(carrier):
                await asyncio.sleep(0)
                return trace.get_current_span().get_span_context().trace_id

        async def both():
            return await asyncio.gather(run(create_trace_context()), run(create_trace_context()))

        first, second = asyncio.run(both())
        self.assertNotEqual(first, second)

    def test_agent_model_and_parallel_tools_share_trace_and_parent(self):
        from types import SimpleNamespace
        from uuid import uuid4
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from observability.langfuse_backend import LangfuseBackend
        from observability.model import observe_model_call
        from agent.tools.context import ToolContext
        from agent.tools.dispatcher import ToolExecutor
        from agent.tools.registry import ToolRegistry
        from agent.tools.schemas.inputs import ToolSpec

        exporter, provider = InMemorySpanExporter(), TracerProvider()
        backend = LangfuseBackend.__new__(LangfuseBackend)
        backend.client = Langfuse(public_key=uuid4().hex, secret_key="test", tracer_provider=provider,
                                  span_exporter=exporter, flush_at=1)
        configure(backend)
        @observe_model_call
        async def chat(client, **kwargs):
            return SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=[]),
                                   prompt_eval_count=1, eval_count=1)
        async def run():
            executor = ToolExecutor(ToolRegistry([ToolSpec("first", "first", {"type": "object"}, lambda *_: {"ok": 1}),
                                                  ToolSpec("second", "second", {"type": "object"}, lambda *_: {"ok": 2})]))
            with span("agent", kind="agent"):
                await chat(None, model="model", messages=[], stream=False)
                await asyncio.gather(executor.execute("first", {}, ToolContext(), allowed={"first", "second"}),
                                     executor.execute("second", {}, ToolContext(), allowed={"first", "second"}))
        asyncio.run(run())
        backend.flush()
        spans = {item.name: item for item in exporter.get_finished_spans()}
        self.assertTrue({"agent", "model_request", "first", "second"} <= spans.keys())
        parent = spans["agent"].context
        for name in ("model_request", "first", "second"):
            self.assertEqual(spans[name].parent.span_id, parent.span_id)
            self.assertEqual(spans[name].context.trace_id, parent.trace_id)
        self.assertNotEqual(spans["first"].context.span_id, spans["second"].context.span_id)
        provider.shutdown()

    def test_backend_failure_never_replaces_business_exception(self):
        class Broken:
            def start(self, *args, **kwargs):
                raise RuntimeError("monitoring")

        configure(Broken())
        with self.assertRaisesRegex(ValueError, "business"):
            with span("test"):
                raise ValueError("business")

    def test_expected_pause_does_not_mark_agent_failed(self):
        from agent.chat.review.questions import ReviewPaused
        events = []
        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        return self
                    def update(self, **values):
                        events.append(values)
                    def __exit__(self, *args):
                        pass
                return Observation()
        configure(Backend())
        with self.assertRaises(ReviewPaused):
            with span("review", expected_exceptions=(ReviewPaused,)):
                raise ReviewPaused()
        self.assertTrue(all(event.get("level") != "ERROR" for event in events))

    def test_sdk_export_failure_does_not_change_business_result(self):
        from uuid import uuid4
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
        from observability.langfuse_backend import LangfuseBackend

        class FailingExporter(SpanExporter):
            def export(self, spans):
                return SpanExportResult.FAILURE
            def shutdown(self):
                pass

        provider = TracerProvider()
        backend = LangfuseBackend.__new__(LangfuseBackend)
        backend.client = Langfuse(public_key=uuid4().hex, secret_key="test", tracer_provider=provider,
                                  span_exporter=FailingExporter(), flush_at=1)
        configure(backend)
        try:
            with span("operation"):
                value = "business result"
            backend.flush()
            self.assertEqual(value, "business result")
        finally:
            provider.shutdown()

    def test_api_shutdown_flushes_observability(self):
        from pathlib import Path
        from service.api.server import create_app
        app = create_app(Path("api_server.py"))
        async def lifecycle():
            async with app.router.lifespan_context(app):
                pass
        with patch("service.api.server.initialize_generation_storage"), \
             patch("service.api.server.flush_observability") as flush:
            asyncio.run(lifecycle())
        flush.assert_called_once_with()

    def test_disabled_backend_leaves_business_result_unchanged(self):
        configure(None)
        with span("test") as observation:
            observation.update(output={"answer": 42})
            result = 42
        self.assertEqual(result, 42)

    def test_monitoring_update_and_close_errors_do_not_escape(self):
        class BrokenManager:
            def __enter__(self):
                return self

            def update(self, **kwargs):
                raise RuntimeError("monitoring")

            def __exit__(self, *args):
                raise RuntimeError("monitoring")

        class Backend:
            def start(self, *args, **kwargs):
                return BrokenManager()

        configure(Backend())
        with self.assertRaisesRegex(ValueError, "business"):
            with span("test") as observation:
                observation.update(output="value")
                raise ValueError("business")

    def test_real_sdk_disables_media_upload_for_manual_spans_and_callbacks(self):
        # 复现并防护 P1：即使输入/输出含 data:<mime>;base64,...（如高德静态地图），
        # 手动 Span 与 LangGraph 回调都不得触发 Langfuse MediaManager 自动上传。
        from uuid import uuid4
        from langgraph.graph import END, START, StateGraph
        from langfuse._task_manager.media_manager import MediaManager
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from observability.langfuse_backend import LangfuseBackend

        png_uri = "data:image/png;base64,cG5nLWJ5dGVz"
        txt_uri = "data:text/plain;base64,c2VjcmV0LWNvbnRlbnQ="

        for capture in (False, True):
            exporter, provider = InMemorySpanExporter(), TracerProvider()
            with patch.dict("os.environ", {"LANGFUSE_MEDIA_UPLOAD_ENABLED": "true"}, clear=False):
                backend = LangfuseBackend(
                    public_key=uuid4().hex,
                    secret_key="test",
                    capture_content=capture,
                    max_length=2000,
                    secret_values=(),
                    tracer_provider=provider,
                    span_exporter=exporter,
                    flush_at=1,
                )
            configure(backend)
            try:
                resources = backend.client._resources
                self.assertFalse(resources._media_upload_enabled)
                self.assertFalse(resources._media_manager._enabled)
                self.assertEqual(resources._media_upload_consumers, [])

                graph = StateGraph(dict).add_node("echo", lambda state: {"image": png_uri, "note": txt_uri}) \
                    .add_edge(START, "echo").add_edge("echo", END).compile()

                with patch.object(MediaManager, "_process_media", side_effect=AssertionError("media upload must stay disabled")):
                    with span("manual_media_test", input={"image_data_url": png_uri}) as observation:
                        observation.update(output={"secret_data_url": txt_uri})
                    graph.invoke({"image_data_url": png_uri}, config={"callbacks": [backend.callback()]})
                    backend.flush()

                self.assertTrue(resources._media_upload_queue.empty())
                spans = exporter.get_finished_spans()
                self.assertTrue(spans)
                exported = repr([dict(item.attributes) for item in spans])
                self.assertNotIn("@@@langfuseMedia:", exported)
                if not capture:
                    self.assertNotIn("cG5nLWJ5dGVz", exported)
                    self.assertNotIn("c2VjcmV0LWNvbnRlbnQ=", exported)
                    self.assertIn("[CONTENT OMITTED]", exported)
            finally:
                configure(None)
                provider.shutdown()

    def test_metadata_whitelist_rejects_nested_suffix_spoofing(self):
        # 复现并防护 P2：仅允许顶层白名单元数据键，拒绝 metadata.xxx.status 等嵌套后缀匹配。
        from types import SimpleNamespace
        from observability.langfuse_backend import mask_exported_spans

        span_data = SimpleNamespace(attributes={
            "langfuse.observation.metadata.status": '"ok"',
            "langfuse.observation.metadata.worker_id": '"worker-1"',
            "langfuse.observation.metadata.nested.status": '"leaked"',
            "langfuse.observation.metadata.user.role": '"private-role"',
        })
        result = mask_exported_spans(SimpleNamespace(spans={"s": span_data}),
                                     capture_content=False, max_length=200)
        patch_data = result.span_patches["s"]
        self.assertIn("langfuse.observation.metadata.status", patch_data.set_attributes)
        self.assertIn("langfuse.observation.metadata.worker_id", patch_data.set_attributes)
        self.assertIn("langfuse.observation.metadata.nested.status", patch_data.delete_attributes)
        self.assertIn("langfuse.observation.metadata.user.role", patch_data.delete_attributes)

    def test_configured_secrets_skip_comments_and_short_placeholders(self):
        # 防护 P3 #1：跳过 .env 注释行以及过短占位符，避免破坏正常文本或模型名。
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from observability.sanitization import configured_secrets

        with TemporaryDirectory() as directory, patch.dict(
            "os.environ", {"LLM_API_KEY": "env-secret", "TEST_TOKEN": "1"}, clear=True
        ):
            path = Path(directory) / ".env"
            path.write_text(
                '# LLM_API_KEY="commented-secret"\n'
                'SHORT_API_KEY="abc"\n'
                'LANGFUSE_SECRET_KEY="file-secret"\n',
                encoding="utf-8",
            )
            values = configured_secrets(path)
        self.assertEqual(set(values), {"env-secret", "file-secret"})

    def test_expected_exception_uses_caller_status_without_hardcoding_domain(self):
        # 防护 P3 #2：通用 span() 不硬编码审核业务状态，按调用方传入的 expected_status 记录。
        class CustomPause(Exception):
            pass

        events = []

        class Backend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        return self

                    def update(self, **values):
                        events.append(values)

                    def __exit__(self, *args):
                        pass
                return Observation()

        configure(Backend())
        with self.assertRaises(CustomPause):
            with span("generic", expected_exceptions=(CustomPause,)):
                raise CustomPause()
        self.assertEqual(events, [])

        with self.assertRaises(CustomPause):
            with span("review", expected_exceptions=(CustomPause,), expected_status="waiting_user"):
                raise CustomPause()
        self.assertEqual(events, [{"metadata": {"status": "waiting_user"}}])

    def test_generation_job_records_lease_lost_in_exception_handlers(self):
        # 防护 P3 #3：在 GuideNeedsInput 或普通异常写库期间遇到 LeaseLost 时，也统一标记 lease_lost。
        from service.storage import planning_jobs as store
        from service.travel import generation_jobs
        from service.travel.guide import GuideNeedsInput

        updates = []

        class Recorder:
            def update(self, **kwargs):
                updates.append(kwargs)

        plan = {"plan_id": "p1", "planning": {"status": "draft"}}
        lease = {"job_id": "j1", "plan_id": "p1", "worker_id": "w1", "lease_version": 1}

        # 1) GuideNeedsInput 无 partial plan，update_job 抛出 LeaseLost
        with patch.object(store, "read_checkpoint", return_value=None), \
             patch.object(store, "update_job", side_effect=[None, store.LeaseLost()]), \
             patch.object(generation_jobs, "run_planning_action", side_effect=GuideNeedsInput("need city")):
            generation_jobs.execute_job("p1", "j1", plan, {}, retry=False, lease=lease, _observation=Recorder())
        self.assertIn({"level": "WARNING", "metadata": {"status": "lease_lost"}}, updates)

        # 2) 普通异常，update_job 抛出 LeaseLost
        updates.clear()
        with patch.object(store, "read_checkpoint", return_value=None), \
             patch.object(store, "update_job", side_effect=[None, store.LeaseLost()]), \
             patch.object(generation_jobs, "run_planning_action", side_effect=RuntimeError("boom")):
            generation_jobs.execute_job("p1", "j1", plan, {}, retry=False, lease=lease, _observation=Recorder())
        self.assertIn({"level": "WARNING", "metadata": {"status": "lease_lost"}}, updates)

    def test_xhs_generation_passes_callback_and_records_agent_node_and_route_spans(self):
        from agent.planning.runtime import xhs_graph
        from agent.planning.runtime.context import generation_job_id
        from service.utils.request_log import context as log_context

        records = []
        observed_contexts = []

        class RecordingBackend:
            def callback(self):
                return "xhs-callback"

            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        records.append((name, kwargs))
                        return self

                    def update(self, **values):
                        records.append((f"{name}:update", values))

                    def __exit__(self, *args):
                        pass
                return Observation()

        class SpyGraph:
            def __init__(self, inner):
                self.inner = inner
                self.config = None

            def stream(self, state, stream_mode="values", config=None):
                self.config = config
                return self.inner.stream(state, stream_mode=stream_mode)

        def capture_stage(name):
            def handler(state):
                observed_contexts.append((name, dict(log_context.get())))
                if name == "xhs_pre_meal_route_audit" and not state.get("cache_hit"):
                    return {"refresh_harvest": True, "cache_hit": True}
                if name == "xhs_harvest" and state.get("refresh_harvest"):
                    return {"refresh_harvest": False}
                return {}
            return handler

        handlers = {stage: capture_stage(stage) for stage in xhs_graph.XHS_STAGES[1:]}
        spy = SpyGraph(xhs_graph.build_xhs_graph(handlers))
        configure(RecordingBackend())
        progress_events = []
        job_token = generation_job_id.set("job-xhs-1")
        try:
            with patch.object(xhs_graph, "XHS_GRAPH", spy):
                result = xhs_graph.run_xhs_generation(
                    {"plan_id": "plan-xhs-1"},
                    {},
                    progress=lambda stage, state: progress_events.append(stage),
                    resume={
                        "plan": {"plan_id": "plan-xhs-1"},
                        "trace": ["xhs_coordinator"],
                        "resume_stage": "xhs_pre_meal_route_audit",
                    },
                    stop_after="xhs_pre_meal_route_audit",
                )
        finally:
            generation_job_id.reset(job_token)

        self.assertEqual(spy.config, {"callbacks": ["xhs-callback"]})
        self.assertEqual(log_context.get(), {})
        self.assertIn(("xhs_pre_meal_route_audit", {"stage": "xhs_pre_meal_route_audit", "job_id": "job-xhs-1", "plan_id": "plan-xhs-1"}),
                      observed_contexts)
        self.assertEqual(records[0][0], "xhs_planning_agent")
        self.assertEqual(records[0][1]["kind"], "agent")
        self.assertEqual(records[0][1]["metadata"], {"task_id": "job-xhs-1", "plan_id": "plan-xhs-1"})
        route_updates = [values["metadata"] for event, values in records if event == "graph_route:update"]
        self.assertIn({"stage": "start", "route": "xhs_pre_meal_route_audit"}, route_updates)
        self.assertIn({"stage": "xhs_pre_meal_route_audit", "route": "xhs_harvest"}, route_updates)
        self.assertIn({"stage": "xhs_pre_meal_route_audit", "route": "__end__"}, route_updates)
        node_stages = [kwargs["metadata"]["stage"] for event, kwargs in records if event == "node_attempt"]
        self.assertIn("xhs_pre_meal_route_audit", node_stages)
        self.assertIn("xhs_harvest", node_stages)
        self.assertEqual(records[-1][0], "xhs_planning_agent:update")
        self.assertEqual(records[-1][1]["output"], result)
        self.assertEqual(records[-1][1]["metadata"], {"status": "completed"})
        self.assertEqual(progress_events[-1], "xhs_pre_meal_route_audit")

    def test_xhs_graph_node_failure_logs_error_and_marks_spans_without_hiding_exception(self):
        from agent.planning.runtime import xhs_graph
        from service.utils.request_log import context as log_context

        updates = []

        class RecordingBackend:
            def start(self, name, **kwargs):
                class Observation:
                    def __enter__(self):
                        return self

                    def update(self, **values):
                        updates.append((name, values))

                    def __exit__(self, *args):
                        pass
                return Observation()

        def failing(state):
            raise ValueError("PRIVATE_XHS_ERROR")

        handlers = {stage: (failing if stage == "xhs_mount_dining" else lambda state: {})
                    for stage in xhs_graph.XHS_STAGES[1:]}
        configure(RecordingBackend())
        with patch.object(xhs_graph, "XHS_GRAPH", xhs_graph.build_xhs_graph(handlers)), \
             patch("service.utils.request_log.log_error") as mock_log_error:
            with self.assertRaisesRegex(ValueError, "PRIVATE_XHS_ERROR"):
                xhs_graph.run_xhs_generation(
                    {"plan_id": "plan-err"},
                    {},
                    progress=lambda *_: None,
                    resume={"plan": {"plan_id": "plan-err"}, "trace": [], "resume_stage": "xhs_mount_dining"},
                )

        self.assertEqual(log_context.get(), {})
        mock_log_error.assert_called_once()
        self.assertIn(("node_attempt", {"level": "ERROR", "status_message": "ValueError"}), updates)
        self.assertIn(("xhs_planning_agent", {"level": "ERROR", "status_message": "ValueError"}), updates)

    def test_xhs_graph_fail_open_when_monitoring_backend_breaks(self):
        from agent.planning.runtime import xhs_graph

        class BrokenBackend:
            def callback(self):
                raise RuntimeError("callback offline")

            def start(self, *args, **kwargs):
                raise RuntimeError("span offline")

        handlers = {stage: lambda state: {} for stage in xhs_graph.XHS_STAGES[1:]}
        configure(BrokenBackend())
        events = []
        with patch.object(xhs_graph, "XHS_GRAPH", xhs_graph.build_xhs_graph(handlers)):
            result = xhs_graph.run_xhs_generation(
                {"plan_id": "plan-ok"},
                {},
                progress=lambda stage, state: events.append(stage),
                resume={"plan": {"plan_id": "plan-ok"}, "trace": [], "resume_stage": "xhs_final_audit"},
            )
        self.assertEqual(events, ["xhs_final_audit"])
        self.assertEqual(result["trace"], ["xhs_final_audit"])

    def test_xhs_graph_real_langfuse_trace_links_nested_model_and_masks_content(self):
        from types import SimpleNamespace
        from uuid import uuid4
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from agent.planning.runtime import xhs_graph
        from observability.langfuse_backend import LangfuseBackend, mask_exported_spans
        from observability.model import observe_model_call

        exporter, provider = InMemorySpanExporter(), TracerProvider()
        backend = LangfuseBackend.__new__(LangfuseBackend)
        backend.public_key = uuid4().hex
        backend.capture_content = False
        backend.client = Langfuse(
            public_key=backend.public_key,
            secret_key="test",
            tracer_provider=provider,
            span_exporter=exporter,
            flush_at=1,
            mask_otel_spans=lambda params: mask_exported_spans(params, capture_content=False, max_length=2000),
        )

        @observe_model_call
        async def fake_chat(client, **kwargs):
            return SimpleNamespace(
                message=SimpleNamespace(content="PRIVATE_NOTE_CONTENT", tool_calls=[]),
                prompt_eval_count=11,
                eval_count=5,
            )

        def harvest_with_model(state):
            asyncio.run(fake_chat(None, model="test-model", messages=[{"role": "user", "content": "PRIVATE_PROMPT"}]))
            return {"harvested": [{"name": "PRIVATE_SPOT"}]}

        handlers = {stage: (harvest_with_model if stage == "xhs_harvest" else lambda state: {})
                    for stage in xhs_graph.XHS_STAGES[1:]}
        configure(backend)
        try:
            with patch.object(xhs_graph, "XHS_GRAPH", xhs_graph.build_xhs_graph(handlers)):
                xhs_graph.run_xhs_generation(
                    {"plan_id": "plan-trace"},
                    {},
                    progress=lambda *_: None,
                    resume={"plan": {"plan_id": "plan-trace"}, "trace": [], "resume_stage": "xhs_harvest"},
                    stop_after="xhs_pre_meal_route_audit",
                )
            backend.flush()
            spans = list(exporter.get_finished_spans())
            by_name = {}
            for item in spans:
                by_name.setdefault(item.name, []).append(item)
            self.assertIn("xhs_planning_agent", by_name)
            self.assertIn("node_attempt", by_name)
            self.assertIn("graph_route", by_name)
            self.assertIn("model_request", by_name)
            agent_span = by_name["xhs_planning_agent"][0]
            model_span = by_name["model_request"][0]
            self.assertEqual(model_span.context.trace_id, agent_span.context.trace_id)
            exported = repr([dict(item.attributes) for item in spans])
            self.assertNotIn("PRIVATE_NOTE_CONTENT", exported)
            self.assertNotIn("PRIVATE_PROMPT", exported)
            self.assertNotIn("PRIVATE_SPOT", exported)
        finally:
            provider.shutdown()
