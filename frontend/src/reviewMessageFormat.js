/**
 * 路线助手消息格式化与对话恢复纯函数：
 * - 解析助手文本中的 Markdown 表格、内联日程列表、标题、列表、引用与行内加粗/代码；
 * - 合并历史轮次与实时状态，保证恢复对话不重复、不丢失真实用户提问。
 */

const TABLE_SEPARATOR_RE = /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/;
const DAY_HEADING_RE = /^(?:#{1,4}\s*)?(?:\*\*)?(第\s*\d+\s*天(?:[^|\n]{0,24})?)(?:\*\*)?$/;
const SCHEDULE_LINE_RE = /^(?:[-*•]\s*)?((?:[01]?\d|2[0-3]):[0-5]\d)(?:\s*[-–~]\s*((?:[01]?\d|2[0-3]):[0-5]\d))?\s+(.+)$/;
const DURATION_SUFFIX_RE = /(?:\s*[·•]\s*|\s*[（(])停留\s*(\d+)\s*分钟[）)]?$/;
const HEADING_RE = /^(#{1,4})\s+(.+)$/;
const UNORDERED_ITEM_RE = /^\s*[-*•]\s+(.+)$/;
const ORDERED_ITEM_RE = /^\s*\d+[.、)]\s+(.+)$/;
const QUOTE_LINE_RE = /^\s*>\s?(.*)$/;
const DIVIDER_RE = /^\s*(?:---+|\*\*\*+)\s*$/;

function splitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);
  const cells = [];
  let current = "";
  for (let i = 0; i < trimmed.length; i += 1) {
    if (trimmed[i] === "\\" && trimmed[i + 1] === "|") {
      current += "|";
      i += 1;
    } else if (trimmed[i] === "|") {
      cells.push(current.trim());
      current = "";
    } else {
      current += trimmed[i];
    }
  }
  cells.push(current.trim());
  return cells;
}

function parseTableAlignments(separatorLine, columnCount) {
  const raw = splitTableRow(separatorLine);
  return Array.from({ length: columnCount }, (_, index) => {
    const cell = (raw[index] || "").trim();
    const left = cell.startsWith(":");
    const right = cell.endsWith(":");
    if (left && right) return "center";
    if (right) return "right";
    return "left";
  });
}

function parseScheduleLine(line) {
  const match = line.trim().match(SCHEDULE_LINE_RE);
  if (!match) return null;
  const [, startTime, endTime, rawBody] = match;
  let body = rawBody.trim();
  let durationMinutes = null;
  const durationMatch = body.match(DURATION_SUFFIX_RE);
  if (durationMatch) {
    durationMinutes = Number(durationMatch[1]);
    body = body.slice(0, durationMatch.index).trim();
  }
  const parts = body.split(/\s*[·•]\s*/).map(part => part.trim()).filter(Boolean);
  const title = parts.shift() || body;
  return {
    time: endTime ? `${startTime}–${endTime}` : startTime,
    title,
    duration_minutes: durationMinutes,
    meta: parts.join(" · "),
  };
}

function isTableStart(lines, index) {
  if (index + 1 >= lines.length) return false;
  if (!lines[index].includes("|")) return false;
  if (!TABLE_SEPARATOR_RE.test(lines[index + 1])) return false;
  return splitTableRow(lines[index]).length >= 2;
}

function matchScheduleStart(lines, index) {
  const current = lines[index].trim();
  const headingMatch = current.match(DAY_HEADING_RE);
  if (headingMatch) {
    let cursor = index + 1;
    while (cursor < lines.length && !lines[cursor].trim()) cursor += 1;
    if (cursor + 1 < lines.length && parseScheduleLine(lines[cursor]) && parseScheduleLine(lines[cursor + 1])) {
      return { heading: headingMatch[1].trim(), startIndex: cursor };
    }
  }
  if (index + 1 < lines.length && parseScheduleLine(lines[index]) && parseScheduleLine(lines[index + 1])) {
    return { heading: null, startIndex: index };
  }
  return null;
}

function isSpecialBlockStart(lines, index) {
  const line = lines[index];
  if (!line.trim()) return true;
  if (isTableStart(lines, index)) return true;
  if (matchScheduleStart(lines, index)) return true;
  if (HEADING_RE.test(line.trim())) return true;
  if (DIVIDER_RE.test(line)) return true;
  if (QUOTE_LINE_RE.test(line)) return true;
  if (UNORDERED_ITEM_RE.test(line) || ORDERED_ITEM_RE.test(line)) return true;
  return false;
}

export function parseInlineTokens(text) {
  const source = String(text ?? "");
  if (!source) return [];
  const tokens = [];
  const pattern = /(\*\*[^*\n]+?\*\*|`[^`\n]+?`)/g;
  let lastIndex = 0;
  let match;
  while ((match = pattern.exec(source)) !== null) {
    if (match.index > lastIndex) {
      tokens.push({ type: "text", text: source.slice(lastIndex, match.index) });
    }
    const raw = match[0];
    if (raw.startsWith("**")) {
      tokens.push({ type: "strong", text: raw.slice(2, -2) });
    } else if (raw.startsWith("`")) {
      tokens.push({ type: "code", text: raw.slice(1, -1) });
    }
    lastIndex = pattern.lastIndex;
  }
  if (lastIndex < source.length) {
    tokens.push({ type: "text", text: source.slice(lastIndex) });
  }
  return tokens;
}

export function parseAssistantMessage(text) {
  const normalized = String(text ?? "").replace(/\r\n?/g, "\n").trim();
  if (!normalized) return [];
  const lines = normalized.split("\n");
  const blocks = [];
  let i = 0;

  while (i < lines.length) {
    const rawLine = lines[i];
    const trimmed = rawLine.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }

    if (isTableStart(lines, i)) {
      const headers = splitTableRow(lines[i]);
      const alignments = parseTableAlignments(lines[i + 1], headers.length);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        const cells = splitTableRow(lines[i]);
        const padded = Array.from({ length: headers.length }, (_, col) => cells[col] ?? "");
        rows.push(padded);
        i += 1;
      }
      blocks.push({ type: "table", headers, alignments, rows });
      continue;
    }

    const scheduleStart = matchScheduleStart(lines, i);
    if (scheduleStart) {
      const items = [];
      i = scheduleStart.startIndex;
      while (i < lines.length) {
        const parsed = parseScheduleLine(lines[i]);
        if (!parsed) break;
        items.push(parsed);
        i += 1;
      }
      blocks.push({ type: "schedule", heading: scheduleStart.heading, items });
      continue;
    }

    if (DIVIDER_RE.test(rawLine)) {
      blocks.push({ type: "divider" });
      i += 1;
      continue;
    }

    const headingMatch = trimmed.match(HEADING_RE);
    if (headingMatch) {
      blocks.push({ type: "heading", level: headingMatch[1].length, text: headingMatch[2].trim() });
      i += 1;
      continue;
    }

    if (QUOTE_LINE_RE.test(rawLine)) {
      const quoteLines = [];
      while (i < lines.length && QUOTE_LINE_RE.test(lines[i])) {
        quoteLines.push(lines[i].match(QUOTE_LINE_RE)[1].trim());
        i += 1;
      }
      blocks.push({ type: "quote", text: quoteLines.filter(Boolean).join("\n") });
      continue;
    }

    if (UNORDERED_ITEM_RE.test(rawLine)) {
      const items = [];
      while (i < lines.length && UNORDERED_ITEM_RE.test(lines[i]) && !matchScheduleStart(lines, i)) {
        items.push(lines[i].match(UNORDERED_ITEM_RE)[1].trim());
        i += 1;
      }
      blocks.push({ type: "list", ordered: false, items });
      continue;
    }

    if (ORDERED_ITEM_RE.test(rawLine)) {
      const items = [];
      while (i < lines.length && ORDERED_ITEM_RE.test(lines[i])) {
        items.push(lines[i].match(ORDERED_ITEM_RE)[1].trim());
        i += 1;
      }
      blocks.push({ type: "list", ordered: true, items });
      continue;
    }

    const paragraphLines = [trimmed];
    i += 1;
    while (i < lines.length && !isSpecialBlockStart(lines, i)) {
      paragraphLines.push(lines[i].trim());
      i += 1;
    }
    blocks.push({ type: "paragraph", text: paragraphLines.join("\n") });
  }

  return blocks;
}

export function isLongNarrativeMessage(blocks, rawText) {
  const narrativeBlocks = blocks.filter(block => block.type !== "table" && block.type !== "schedule");
  if (!narrativeBlocks.length) return false;
  const narrativeChars = narrativeBlocks.reduce((sum, block) => {
    if (block.type === "list") return sum + block.items.join("").length;
    return sum + String(block.text || "").length;
  }, 0);
  const hasStructured = blocks.some(block => block.type === "table" || block.type === "schedule");
  if (hasStructured) return narrativeChars > 480 || narrativeBlocks.length > 6;
  return narrativeChars > 420 || String(rawText || "").split("\n").length > 8 || narrativeBlocks.length > 6;
}

export function mergeRestoredTurns(currentTurns, restoredTurns) {
  if (!restoredTurns?.length) return currentTurns;
  const currentByRun = new Map();
  for (const turn of currentTurns) {
    if (turn.reply?.run_id) currentByRun.set(turn.reply.run_id, turn);
  }
  const seenIds = new Set();
  const seenRuns = new Set();
  const merged = restoredTurns.map(turn => {
    seenIds.add(turn.id);
    const runId = turn.reply?.run_id;
    if (runId) seenRuns.add(runId);
    const live = runId ? currentByRun.get(runId) : null;
    if (live && live.reply && live.reply.status !== "running") {
      return { ...turn, reply: live.reply };
    }
    return turn;
  });
  for (const turn of currentTurns) {
    const runId = turn.reply?.run_id;
    if (seenIds.has(turn.id)) continue;
    if (runId && seenRuns.has(runId) && String(turn.id).startsWith("restored-")) continue;
    merged.push(turn);
  }
  return merged;
}

export function mergeStatusTurn(currentTurns, result) {
  if (!result || result.status === "running") return currentTurns;
  const existingIndex = currentTurns.findIndex(turn => turn.reply?.run_id === result.run_id);
  if (existingIndex >= 0) {
    const next = [...currentTurns];
    next[existingIndex] = { ...next[existingIndex], reply: result };
    return next;
  }
  return [...currentTurns, { id: `restored-${result.run_id}`, text: "恢复上次对话", reply: result }];
}
