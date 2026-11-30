import test from "node:test";
import assert from "node:assert/strict";
import {
  isLongNarrativeMessage,
  mergeRestoredTurns,
  mergeStatusTurn,
  parseAssistantMessage,
  parseInlineTokens,
} from "../src/reviewMessageFormat.js";

test("parses markdown bar recommendation table with bold cells", () => {
  const sample = [
    "为您筛选了国金中心附近的可达酒吧：",
    "",
    "| 酒吧 | 步行约 | 人均估算 |",
    "|---|---|---|",
    "| M3 LIVECLUB(摩添坊店) | 8分钟 | 约138元 |",
    "| **咕哩咕哩-德州酒吧**（国金中心3座12楼，已核验可搜到） | 14分钟 | 约79元 |",
    "| 玖月·Cocktail&Whiskybar(IFS国金店) | 14分钟 | 约85元 |",
  ].join("\n");

  const blocks = parseAssistantMessage(sample);
  assert.equal(blocks.length, 2);
  assert.equal(blocks[0].type, "paragraph");
  assert.equal(blocks[1].type, "table");
  assert.deepEqual(blocks[1].headers, ["酒吧", "步行约", "人均估算"]);
  assert.equal(blocks[1].rows.length, 3);
  assert.equal(blocks[1].rows[0][1], "8分钟");

  const tokens = parseInlineTokens(blocks[1].rows[1][0]);
  assert.deepEqual(tokens, [
    { type: "strong", text: "咕哩咕哩-德州酒吧" },
    { type: "text", text: "（国金中心3座12楼，已核验可搜到）" },
  ]);
});

test("parses inline day schedule text into structured timeline block", () => {
  const sample = [
    "第 1 天",
    "",
    "05:30 从家出发 · 停留 0 分钟",
    "07:30 火车前往苏州 · 停留 180 分钟",
    "11:11 到酒店放行李 · 停留 15 分钟",
    "12:11 十全街 · 停留 60 分钟",
    "20:35 返回酒店 · 停留 0 分钟",
  ].join("\n");

  const blocks = parseAssistantMessage(sample);
  assert.equal(blocks.length, 1);
  assert.equal(blocks[0].type, "schedule");
  assert.equal(blocks[0].heading, "第 1 天");
  assert.equal(blocks[0].items.length, 5);
  assert.deepEqual(blocks[0].items[0], {
    time: "05:30",
    title: "从家出发",
    duration_minutes: 0,
    meta: "",
  });
  assert.deepEqual(blocks[0].items[3], {
    time: "12:11",
    title: "十全街",
    duration_minutes: 60,
    meta: "",
  });
});

test("detects long narrative text while keeping short intro + table uncollapsed", () => {
  const tableOnly = parseAssistantMessage("以下是对比：\n\n| 名称 | 耗时 |\n|---|---|\n| A | 5分钟 |");
  assert.equal(isLongNarrativeMessage(tableOnly, "以下是对比：\n\n| 名称 | 耗时 |\n|---|---|\n| A | 5分钟 |"), false);

  const longParagraph = "这是一段很长的行程建议说明。".repeat(40);
  const longBlocks = parseAssistantMessage(longParagraph);
  assert.equal(isLongNarrativeMessage(longBlocks, longParagraph), true);
});

test("merges restored conversation turns without duplicating synthetic status turn", () => {
  const reply1 = { run_id: "run-1", status: "done", message: "第一轮回复", blocks: [] };
  const reply2 = { run_id: "run-2", status: "waiting_user", message: "请回答后继续。", blocks: [] };
  const liveReply2 = { run_id: "run-2", status: "stale", message: "旧问题已失效", blocks: [] };

  // Status arrives before history and appends a synthetic turn.
  const afterStatus = mergeStatusTurn([], liveReply2);
  assert.equal(afterStatus.length, 1);
  assert.equal(afterStatus[0].id, "restored-run-2");

  // History arrives afterwards with real user prompts.
  const merged = mergeRestoredTurns(afterStatus, [
    { id: "msg-1", text: "看看第 1 天路线", reply: reply1 },
    { id: "msg-2", text: "帮我改预算", reply: reply2 },
  ]);
  assert.equal(merged.length, 2);
  assert.equal(merged[0].text, "看看第 1 天路线");
  assert.equal(merged[1].text, "帮我改预算");
  assert.equal(merged[1].reply.status, "stale");

  // Subsequent status update modifies in place without adding a duplicate turn.
  const updated = mergeStatusTurn(merged, { ...liveReply2, status: "cancelled" });
  assert.equal(updated.length, 2);
  assert.equal(updated[1].text, "帮我改预算");
  assert.equal(updated[1].reply.status, "cancelled");
});
