import test from "node:test";
import assert from "node:assert/strict";
import {
  clamp01,
  computeHeroProgress,
  computeSectionProgress,
  formatRoadbookDate,
  pickActiveAnchor,
  pickPhotoCandidates,
} from "../src/roadbookScroll.js";

test("scroll progress helpers clamp values cleanly across edge cases", () => {
  assert.equal(clamp01(-0.4), 0);
  assert.equal(clamp01(0.45), 0.45);
  assert.equal(clamp01(1.8), 1);
  assert.equal(clamp01(Number.NaN), 0);

  assert.equal(computeHeroProgress(0, 800), 0);
  assert.equal(computeHeroProgress(400, 800), 0.5);
  assert.equal(computeHeroProgress(1200, 800), 1);
  assert.equal(computeHeroProgress(200, 0), 0);

  assert.equal(computeSectionProgress(800, 400, 800), 0);
  assert.equal(computeSectionProgress(200, 400, 800), 0.5);
  assert.equal(computeSectionProgress(-400, 400, 800), 1);
});

test("pickPhotoCandidates prioritizes attractions over hotels and food and deduplicates URLs", () => {
  const items = [
    { category: "food", place: { place_id: "food-1", amap_photo_url: "https://img.example/food.jpg" } },
    { category: "hotel", place: { place_id: "hotel-1", amap_photo_url: "https://img.example/hotel.jpg" } },
    { category: "attraction", place: { place_id: "spot-1", amap_photo_url: "https://img.example/spot.jpg" } },
    { category: "attraction", place: { place_id: "spot-1", amap_photo_url: "https://img.example/spot.jpg" } },
    { category: "attraction", place: null },
  ];
  const candidates = pickPhotoCandidates(items);
  assert.equal(candidates.length, 6);
  assert.match(candidates[0], /\/api\/maps\/place-photos\/spot-1$/);
  assert.equal(candidates[1], "https://img.example/spot.jpg");
  assert.match(candidates[2], /\/api\/maps\/place-photos\/hotel-1$/);
  assert.match(candidates[4], /\/api\/maps\/place-photos\/food-1$/);
});

test("pickActiveAnchor selects the latest section crossing the reading line", () => {
  const entries = [
    { id: "overview", top: -600 },
    { id: "day-1", top: -120 },
    { id: "day-2", top: 140 },
    { id: "day-3", top: 920 },
  ];
  assert.equal(pickActiveAnchor(entries, 200), "day-2");
  assert.equal(pickActiveAnchor(entries, 100), "day-1");
  assert.equal(pickActiveAnchor([{ id: "day-1", top: 400 }, { id: "day-2", top: 1200 }], 180), "day-1");
  assert.equal(pickActiveAnchor([], 180), null);
});

test("formatRoadbookDate offsets days safely", () => {
  assert.equal(formatRoadbookDate("2026-11-16", 1), "2026-11-16");
  assert.equal(formatRoadbookDate("2026-11-16", 3), "2026-11-18");
  assert.equal(formatRoadbookDate("", 1), "待计算");
});
