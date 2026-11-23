import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from service.utils.model_client import OpenAICompatibleClient, StructuredOutputError
from agent.tools.dispatcher import ToolExecutor
from agent.tools.context import ToolContext
from agent.tools.schemas.outputs import ToolResult, legacy_result


def delegate(task_id, *, refs=(), scope=None):
    args = {"task_id": task_id, "role": "search_places", "task": task_id,
            "extra_data": {"facts": "", "artifact_refs": list(refs)}}
    if scope is not None:
        args["search_scope"] = scope
    return args


class ReviewRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_repairs_json_and_sends_output_budget(self):
        contents = ['{"value":"好" "count":2}', '```json\n{"value":"好","count":2}\n```',
                    '{"value":"好"地点"","count":2}']
        schema = {"type": "object", "required": ["value", "count"],
                  "properties": {"value": {"type": "string"}, "count": {"type": "integer"}}}
        for content in contents:
            with self.subTest(content=content):
                def handle(request):
                    payload = json.loads(request.content)
                    self.assertEqual(payload["max_tokens"], 8192)
                    self.assertEqual(payload["response_format"]["type"], "json_schema")
                    return httpx.Response(200, json={"choices": [
                        {"finish_reason": "stop", "message": {"content": content}}]})

                client = OpenAICompatibleClient("https://example.com/v1", "key",
                                                transport=httpx.MockTransport(handle))
                result = await client.chat(model="demo", messages=[], tools=[], format=schema,
                                           options={"num_predict": 8192})
                expected = '好"地点"' if "地点" in content else "好"
                self.assertEqual(json.loads(result.message.content), {"value": expected, "count": 2})

    async def test_gateway_distinguishes_empty_truncated_and_schema_errors(self):
        schema = {"type": "object", "required": ["value"], "properties": {"value": {"type": "string"}}}
        for content, finish, error in (("  ", "stop", "empty_output"),
                                       ('{"value":"half', "length", "truncated_output"),
                                       ('{"value":4}', "stop", "invalid_schema"),
                                       ("[]", "stop", "invalid_schema")):
            with self.subTest(error=error):
                def handle(request):
                    payload = json.loads(request.content)
                    self.assertEqual(payload["response_format"], {"type": "json_object"})
                    self.assertNotIn("max_tokens", payload)
                    return httpx.Response(200, json={"choices": [
                        {"finish_reason": finish, "message": {"content": content}}]})

                client = OpenAICompatibleClient("https://example.com/v1", "key",
                                                transport=httpx.MockTransport(handle), json_object_only=True)
                with self.assertRaises(StructuredOutputError) as raised:
                    await client.chat(model="demo", messages=[], tools=[], format=schema)
                self.assertEqual(raised.exception.code, error)

    async def test_structured_stream_validates_before_exposing_repaired_text(self):
        events = [
            {"choices": [{"delta": {"content": '{"value":1 "other":'}}]},
            {"choices": [{"finish_reason": "stop", "delta": {"content": "2}"}}]},
        ]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
        client = OpenAICompatibleClient("https://example.com/v1", "key", transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text=body)))
        schema = {"type": "object", "required": ["value", "other"]}
        stream = await client.chat(model="demo", messages=[], tools=[], stream=True, format=schema)
        chunks = [chunk async for chunk in stream]
        self.assertEqual(len(chunks), 1)
        self.assertEqual(json.loads(chunks[0].message.content), {"value": 1, "other": 2})
