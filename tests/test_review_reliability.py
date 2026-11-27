import asyncio
import json
import inspect
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from agent.tools.retry import ToolBudget
from service.utils.model_client import OpenAICompatibleClient
from agent.tools.schemas.outputs import ToolResult, legacy_result
from agent.tools.implementations.maps import service as map_tools
from service.mcp import server as map_business


PLACE = {"place_id": "park", "name": "公园"}


class CompactMapToolsTest(unittest.TestCase):
    def test_search_tools_preserve_usable_candidates_without_raw_data(self):
        place = {**PLACE, "address": "台北市大安区", "latitude": 25.03, "longitude": 121.53,
                 "coordinate_system": "GCJ-02", "types": ["公园"], "rating": 4.5,
                 "cost_per_person": 0, "amap_uri": "https://example.com", "adcode": "710108",
                 "user_rating_count": None, "price_level": None, "business_status": None}
        raw = {"success": True, "query": "公园", "places": [place], "raw_places": [{"blob": "x" * 5000}]}
        for name in ("amap_search_places", "amap_search_hotels"):
            with self.subTest(name=name):
                result = map_tools.compact_map_result(name, raw)
                self.assertNotIn("raw_places", result)
                self.assertNotIn("amap_uri", result["places"][0])
                self.assertNotIn("price_level", result["places"][0])
                self.assertEqual(result["places"][0]["cost_per_person"], 0)
                self.assertEqual(result["places"][0]["longitude"], 121.53)
        self.assertIn("raw_places", raw)

    def test_route_tool_keeps_time_distance_and_unknown_fare(self):
        raw = {"success": True, "origin": "a", "destination": "b", "travel_mode": "TRANSIT",
               "distance_meters": 2000, "duration": "600s", "fare": None,
               "legs": [{"blob": "x" * 5000}], "raw_routes": ["x" * 5000],
               "static_duration": None, "localized_values": None}
        result = map_tools.compact_map_result("amap_compute_route", raw)
        self.assertEqual(set(result), {"success", "origin", "destination", "travel_mode", "distance_meters", "duration", "fare"})
        self.assertIsNone(result["fare"])
        self.assertIn("legs", raw)

    def test_geocode_and_static_map_use_compact_addresses_and_image_reference(self):
        geocode = {"success": True, "geocodes": [{"formatted_address": "台北市", "location": "121.5,25.0",
                   "province": "台湾省", "city": "台北市", "district": "大安区", "raw": "x" * 5000}],
                   "coordinate_system": "GCJ-02", "message": "OK"}
        result = map_tools.compact_map_result("amap_geocode", geocode)
        self.assertNotIn("raw", result["geocodes"][0])
        self.assertEqual(result["geocodes"][0]["location"], "121.5,25.0")
        image = {"success": True, "center": "121.5,25.0", "coordinate_system": "GCJ-02",
                 "image_data_url": "data:image/png;base64," + "x" * 5000, "image_cache_key": "a" * 64}
        result = map_tools.compact_map_result("amap_static_map", image)
        self.assertNotIn("image_data_url", result)
        self.assertEqual(result["image_url"], "/api/maps/images/" + "a" * 64)

    def test_errors_preserve_diagnostics_and_registered_signatures(self):
        failure = {"success": False, "message": "too many requests", "http_status": 429,
                   "infocode": "10003", "retry_after": 1}
        for name in ("amap_search_places", "amap_search_hotels", "amap_compute_route", "amap_geocode", "amap_static_map"):
            self.assertEqual(map_tools.compact_map_result(name, failure), failure)
            self.assertEqual(inspect.signature(getattr(map_tools, name)), inspect.signature(getattr(map_business, name)))

    def test_registered_wrappers_apply_projection_and_business_calls_keep_route_details(self):
        place = {**PLACE, "latitude": 25, "longitude": 121, "amap_uri": "https://example.com"}
        with patch("service.mcp.server.search_places", return_value=[{}]), patch(
            "service.mcp.server.place_summary", return_value=place
        ):
            for name in ("amap_search_places", "amap_search_hotels"):
                result = getattr(map_tools, name)("台北")
                self.assertNotIn("raw_places", result)
                self.assertNotIn("amap_uri", result["places"][0])
            self.assertIn("raw_places", map_business.amap_search_places("台北"))
        route = {"distanceMeters": 100, "duration": "60s", "legs": [{"polyline": "121,25;122,25"}]}
        with patch("service.mcp.server.compute_route", return_value=[route]):
            self.assertNotIn("legs", map_tools.amap_compute_route("a", "b"))
            self.assertIn("legs", map_business.amap_compute_route("a", "b"))





class ToolBudgetTest(unittest.TestCase):
    def test_three_retries_are_free_and_success_resets_failure_chain(self):
        budget = ToolBudget(8)
        for operation in range(8):
            self.assertTrue(budget.begin("search", {"q": f"{operation}-0"})[0])
            budget.finish("search", False)
            for retry in range(3):
                self.assertTrue(budget.begin("search", {"q": f"{operation}-{retry + 1}"})[0])
                budget.finish("search", retry == 2)
        self.assertEqual(budget.remaining, 0)
        self.assertFalse(budget.begin("search", {"q": "extra"})[0])

    def test_four_failures_end_chain_and_identical_retries_are_rejected(self):
        budget = ToolBudget(1)
        self.assertTrue(budget.begin("search", {"q": "a"})[0])
        budget.finish("search", False)
        allowed, reason = budget.begin("search", {"q": "a"})
        self.assertFalse(allowed)
        self.assertIn("调整", reason)
        for query in ("b", "c", "d"):
            self.assertTrue(budget.begin("search", {"q": query})[0])
            budget.finish("search", False)
        self.assertFalse(budget.begin("search", {"q": "e"})[0])




class StructuredTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_map_mcp_registration_preserves_all_input_schemas(self):
        from mcp.server.lowlevel import Server
        from mcp.shared.memory import create_connected_server_and_client_session
        from agent.tools.catalog import register_all

        mcp = Server("compact-map-test")
        register_all(mcp)
        async with create_connected_server_and_client_session(mcp) as session:
            definitions = [tool for tool in (await session.list_tools()).tools if tool.name.startswith("amap_")]
        self.assertEqual(len(definitions), 5)
        for definition in definitions:
            expected = set(inspect.signature(getattr(map_business, definition.name)).parameters)
            self.assertEqual(set(definition.inputSchema["properties"]), expected)


    async def test_refusal_truncation_and_invalid_schema_result_are_explicit_errors(self):
        schema = {"type": "object", "properties": {"value": {"type": "string"}},
                  "required": ["value"], "additionalProperties": False}
        for choice in ({"message": {"refusal": "refused"}},
                       {"message": {"content": "{}"}, "finish_reason": "length"},
                       {"message": {"content": "{}"}, "finish_reason": "stop"}):
            client = OpenAICompatibleClient("https://example.com/v1", "key", transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"choices": [choice]})))
            with self.assertRaises(ValueError):
                await client.chat(model="test", messages=[], tools=[], format=schema)






if __name__ == "__main__":
    unittest.main()
