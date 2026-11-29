import test from "node:test";
import assert from "node:assert/strict";
import {
  buildRouteMapModel,
  extractRoutePolylines,
  isSegmentAdjacentToItem,
  mapPointKind,
  parseCoordinate,
  parsePolylinePath,
} from "../src/routeMapData.js";

test("parseCoordinate validates bounds and ignores malformed inputs", () => {
  assert.deepEqual(parseCoordinate("120.15,30.25"), [120.15, 30.25]);
  assert.deepEqual(parseCoordinate(" -73.98 , 40.75 "), [-73.98, 40.75]);
  assert.equal(parseCoordinate("200,30"), null);
  assert.equal(parseCoordinate("120,95"), null);
  assert.equal(parseCoordinate("invalid"), null);
  assert.equal(parseCoordinate(null), null);
});

test("extractRoutePolylines collects nested legs and limits buslines to the first option", () => {
  const legs = [
    { walking: { steps: [{ polyline: "120.1,30.1;120.12,30.12" }] } },
    {
      bus: {
        buslines: [
          { polyline: "120.12,30.12;120.18,30.18" },
          { polyline: "120.99,30.99;121.0,31.0" },
        ],
      },
    },
  ];
  assert.deepEqual(extractRoutePolylines(legs), [
    "120.1,30.1;120.12,30.12",
    "120.12,30.12;120.18,30.18",
  ]);
  assert.equal(parsePolylinePath("120.1,30.1").length, 0);
  assert.equal(parsePolylinePath("120.1,30.1;120.2,30.2").length, 2);
});

test("buildRouteMapModel enriches points with categories and builds per-mode segments from routes", () => {
  const items = [
    { item_id: "h1", title: "从酒店出发", hotel_name: "西湖湖畔酒店", category: "hotel_anchor", time_of_day: "08:30", location: "西湖区" },
    { item_id: "s1", title: "断桥残雪", category: "attraction", time_of_day: "09:10", location: "北山街" },
    { item_id: "f1", title: "楼外楼", category: "food", time_of_day: "12:00", location: "孤山路" },
  ];
  const data = {
    points: [
      { item_id: "h1", title: "从酒店出发", location: "120.11,30.24" },
      { item_id: "s1", title: "断桥残雪", location: "120.15,30.26" },
      { item_id: "f1", title: "楼外楼", location: "120.14,30.25" },
    ],
    paths: ["120.11,30.24;120.15,30.26"],
  };
  const routes = [
    {
      origin_item_id: "h1",
      destination_item_id: "s1",
      travel_mode: "TRANSIT",
      legs: [{ bus: { buslines: [{ polyline: "120.11,30.24;120.13,30.25;120.15,30.26" }] } }],
    },
    {
      origin_item_id: "s1",
      destination_item_id: "f1",
      travel_mode: "WALK",
      legs: [{ walking: { steps: [{ polyline: "120.15,30.26;120.14,30.25" }] } }],
    },
  ];

  const model = buildRouteMapModel(data, items, routes);
  assert.equal(model.points.length, 3);
  assert.deepEqual(
    model.points.map((point) => [point.number, point.kind, point.shortTitle]),
    [
      [1, "hotel", "西湖湖畔酒店"],
      [2, "attraction", "断桥残雪"],
      [3, "food", "楼外楼"],
    ]
  );
  assert.deepEqual(model.usedModes, ["TRANSIT", "WALK"]);
  assert.equal(isSegmentAdjacentToItem(model.segments[0], "s1"), true);
  assert.equal(isSegmentAdjacentToItem(model.segments[1], "s1"), true);
  assert.equal(isSegmentAdjacentToItem(model.segments[0], "f1"), false);
});

test("buildRouteMapModel falls back to data.paths when routes carry no polylines", () => {
  const model = buildRouteMapModel(
    {
      points: [
        { item_id: "a", title: "起点", location: "120.1,30.1" },
        { item_id: "b", title: "终点", location: "120.2,30.2" },
      ],
      paths: ["120.1,30.1;120.2,30.2"],
    },
    [],
    []
  );
  assert.equal(model.segments.length, 1);
  assert.equal(model.segments[0].mode, "ROUTE");
  assert.equal(model.segments[0].paths[0].length, 2);
  assert.equal(mapPointKind("intercity_transport"), "transport");
  assert.equal(mapPointKind("unknown"), "default");
});
