"""Keep tool protocol failures and unresolved calls out of summary recovery."""
import json
import unittest
from unittest.mock import AsyncMock

import httpx

from agent.tools.schemas.outputs import legacy_result
from service.utils.model_client import OpenAICompatibleClient, StructuredOutputError


class ProtocolRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_nonstream_choices_raise_explicit_protocol_error(self):
        client = OpenAICompatibleClient("https://example.test/v1", "test", transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"choices": []})))
        with self.assertRaises(StructuredOutputError) as raised:
            await client.chat(model="offline", messages=[], tools=[])
        self.assertEqual(raised.exception.code, "empty_model_choices")
        self.assertIn("没有返回任何候选响应", str(raised.exception))

    async def test_missing_native_calls_are_protocol_errors_in_both_modes(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                choice = {"finish_reason": "tool_calls", "message": {"content": ""}}
                if streaming:
                    body = 'data: ' + json.dumps({"choices": [{"finish_reason": "tool_calls", "delta": {}}]}) + '\n\ndata: [DONE]\n\n'
                    response = httpx.Response(200, text=body)
                else:
                    response = httpx.Response(200, json={"choices": [choice]})
                client = OpenAICompatibleClient("https://example.test/v1", "test",
                    transport=httpx.MockTransport(lambda _: response))
                with self.assertRaises(StructuredOutputError) as raised:
                    result = await client.chat(model="offline", messages=[], tools=[],
                                               stream=streaming, format={"type": "object"})
                    if streaming:
                        _ = [chunk async for chunk in result]
                self.assertEqual(raised.exception.code, "invalid_tool_response")
