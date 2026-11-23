import assert from 'node:assert/strict';
import { appendFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const { chromium } = createRequire(import.meta.url)('playwright');
const [web, api, planId, output, scenario = 'mixed'] = process.argv.slice(2);
const endpoint = `${api}/api/plans/${planId}`;
const assistant = `${endpoint}/planning/assistant`;
const chatInput = '查询第1天现有日程和交通；删除杭州大厦；把总预算改为6200元；在杭州市第1天武林广场附近1000米内找餐厅，给3个候选。等我选择后把选中的餐厅加到第1天武林广场之后，全部改动一起预览，请勿提前保存。';

function report(row) {
  const wire = JSON.stringify(row);
  appendFileSync(output, wire + '\n');
  console.log(wire);
}

function watchPost(page, url) {
  return page.waitForResponse(reply => reply.request().method() === 'POST'
    && reply.url().split('?')[0] === url, { timeout: 200_000 });
}

async function assistantResult(page, response, phase) {
  assert.ok(response.ok(), `${phase}: assistant HTTP ${response.status()}`);
  const chat = page.getByRole('region', { name: '路线助手' });
  await chat.getByText('正在处理你的请求…', { exact: true }).waitFor({ state: 'hidden', timeout: 195_000 });
  const conversationId = response.request().postDataJSON().conversation_id;
  const status = await page.request.get(`${assistant}?conversation_id=${conversationId}`);
  assert.ok(status.ok(), 'read actual assistant terminal state');
  const result = await status.json();
  assert.ok(result, `${phase}: assistant must send a terminal event`);
  report({ phase, status: result.status, error: result.error, run_id: result.run_id, usage: result.usage,
    blocks: result.blocks.map(block => block.kind),
    questions: result.blocks.filter(block => block.kind === 'question').map(block => block.title) });
  assert.notEqual(result.status, 'failed', `${phase}: ${result.error || 'assistant failure'}`);
  return result;
}

async function readPlan(page) {
  const reply = await page.request.get(endpoint);
  assert.ok(reply.ok(), `read plan HTTP ${reply.status()}`);
  return reply.json();
}

async function reviewFlow(page) {
  const before = await readPlan(page);
  await page.goto(`${web}/plans/${planId}/review`);
  await page.getByRole('button', { name: '路线助手', exact: true }).click();
  const chat = page.getByRole('region', { name: '路线助手' });
  await chat.getByRole('textbox', { name: '输入路线问题' }).fill(chatInput);
  const searchReply = watchPost(page, assistant);
  await chat.getByRole('button', { name: '发送' }).click();
  const search = await assistantResult(page, await searchReply, 'mixed_search');
  assert.ok(search.usage.model_requests > 0 && search.usage.tool_calls > 0 && search.usage.map_requests > 0,
    'real model, tools and Amap were used');
  const day = search.blocks.find(block => block.kind === 'day');
  assert.equal(day?.day, 1, 'mixed request also reads the requested day');
  assert.deepEqual(day.items.map(item => item.item_id), before.plan.itinerary.map(item => item.item_id));
  assert.ok(day.routes.length, 'mixed request reads the existing route');
  const candidates = search.blocks.find(block => block.kind === 'candidates' && block.selectable);
  assert.ok(candidates?.candidates.length, 'a verified restaurant is selectable');
  assert.ok(candidates.candidates.length <= 3);
  const selected = candidates.candidates[0];
  assert.match(selected.place_id, /^pl_[a-f\d]{32}$/);
  assert.ok(selected.walk_minutes <= 15);
  assert.deepEqual(await readPlan(page), before, 'query and search must leave MySQL unchanged');

  const selectionReply = watchPost(page, assistant);
  await chat.locator(`input[type="radio"][value="${selected.place_id}"]:visible`).check();
  await chat.getByRole('button', { name: '继续', exact: true }).click();
  const selection = await selectionReply;
  assert.equal(selection.request().postDataJSON().selected_place_id, selected.place_id);
  const edit = await assistantResult(page, selection, 'selection_preview');
  const preview = edit.blocks.find(block => block.kind === 'preview');
  assert.equal(edit.status, 'preview', 'selection should preview the entire batch');
  assert.ok(preview?.draft_id && preview.changes.length >= 3, 'preview covers add, remove and budget changes');
  assert.deepEqual(await readPlan(page), before, 'preview must leave MySQL unchanged');
  await page.screenshot({ path: output.replace(/\.jsonl$/, '.preview.png'), fullPage: true });

  const commitUrl = `${assistant}/draft`;
  const confirmedReply = watchPost(page, commitUrl);
  await chat.getByRole('button', { name: '确认保存', exact: true }).click();
  const confirmed = await confirmedReply;
  assert.ok(confirmed.ok(), `confirmation HTTP ${confirmed.status()}`);
  const request = confirmed.request().postDataJSON();
  assert.equal(request.decision, 'confirm');
  assert.equal(request.draft_id, preview.draft_id);
  assert.equal(request.plan_version, before.plan_version);
  const outcome = await confirmed.json();
  assert.equal(outcome.status, 'done', outcome.error || 'commit must succeed');
  const saved = await readPlan(page);
  assert.equal(outcome.plan_version, saved.plan_version);
  assert.notEqual(saved.plan_version, before.plan_version);
  assert.equal(saved.plan.budget, 6200);
  assert.ok(!saved.plan.itinerary.some(item => item.reference_id === 'hangzhou-tower'), 'deleted spot removed');
  assert.ok(!(saved.plan.planning.unscheduled_items || []).some(item => item.reference_id === 'hangzhou-tower'),
    'deletion did not merely park the spot');
  const index = saved.plan.itinerary.findIndex(item => item.category === 'food' && item.title === selected.name);
  assert.ok(index > 0, 'selected restaurant is added');
  assert.equal(saved.plan.itinerary[index - 1].reference_id, 'wulin-square', 'insertion uses the requested anchor');
  assert.equal(saved.plan.itinerary[index].duration_minutes, 60);
  assert.ok(saved.plan.itinerary[index].place.place_id, 'real POI is persisted');
  assert.equal(saved.plan.travelers, before.plan.travelers);
  assert.equal(saved.plan.start_date, before.plan.start_date);

  await page.reload();
  const savedCard = page.locator(`[id="review-${saved.plan.itinerary[index].item_id}"]`);
  await savedCard.waitFor();
  assert.ok((await savedCard.innerText()).includes(selected.name));
  assert.deepEqual(await readPlan(page), saved);
  await page.screenshot({ path: output.replace(/\.jsonl$/, '.saved.png'), fullPage: true });
  await page.locator('.review-day-list').screenshot({ path: output.replace(/\.jsonl$/, '.route.png') });
  const replay = await page.request.post(commitUrl, { data: request });
  assert.ok(replay.ok(), `confirmation replay HTTP ${replay.status()}`);
  const repeated = await replay.json();
  assert.equal(repeated.status, 'done');
  assert.equal(repeated.plan_version, saved.plan_version);
  assert.deepEqual(await readPlan(page), saved, 'a duplicate confirmation does not write twice');
  report({ phase: 'confirmed', passed: true, run_id: outcome.run_id || edit.run_id,
    version: saved.plan_version, selected: selected.name, candidate_ref: selected.place_id,
    durable_poi: saved.plan.itinerary[index].place.place_id, replay_unchanged: true });
}

async function focusedFlow(page) {
  await page.goto(`${web}/plans/${planId}/review`);
  const chat = page.getByRole('region', { name: '路线助手' });
  async function edit(text, phase, verify) {
    const before = await readPlan(page);
    if (!await chat.isVisible()) await page.getByRole('button', { name: '路线助手', exact: true }).click();
    await chat.getByRole('textbox', { name: '输入路线问题' }).fill(text);
    const response = watchPost(page, assistant);
    await chat.getByRole('button', { name: '发送' }).click();
    const result = await assistantResult(page, await response, phase);
    assert.equal(result.status, 'preview', `${phase}: actual tool must produce a preview`);
    assert.ok(result.usage.tool_calls > 0);
    assert.deepEqual(await readPlan(page), before, `${phase}: no write before confirmation`);
    await chat.screenshot({ path: output.replace(/\.jsonl$/, `.${phase}-preview.png`) });
    const confirmed = watchPost(page, `${assistant}/draft`);
    await chat.getByRole('button', { name: '确认保存', exact: true }).click();
    const receipt = await confirmed;
    assert.ok(receipt.ok(), `${phase}: save HTTP ${receipt.status()}`);
    const after = await readPlan(page);
    await verify(after.plan, before.plan);
    await page.reload();
    assert.deepEqual(await readPlan(page), after, `${phase}: persisted after refresh`);
    report({ phase: `${phase}_saved`, passed: true, version: after.plan_version });
    return after;
  }
  await edit('把第1天武林广场的停留时长从30分钟改为60分钟，其他地点保留，直接生成修改预览。',
    'duration', plan => {
      assert.equal(plan.itinerary.find(item => item.reference_id === 'wulin-square').duration_minutes, 60);
      assert.ok(plan.itinerary.some(item => item.reference_id === 'hangzhou-tower'));
    });
  await edit('把第1天杭州大厦移到武林广场之前，其他地点相对顺序保留，普通到达时间随路线重算，直接生成修改预览。',
    'move', plan => {
      const ids = plan.itinerary.map(item => item.reference_id);
      assert.equal(ids.indexOf('hangzhou-tower') + 1, ids.indexOf('wulin-square'));
    });
  const after = await edit('查询杭州植物园，把杭州植物园添加到第1天武林广场之后，停留60分钟，保留现有地点，请直接生成修改预览。',
    'named_add', plan => {
      const index = plan.itinerary.findIndex(item => item.title === '杭州植物园');
      assert.ok(index > 0, 'named attraction was added');
      assert.equal(plan.itinerary[index - 1].reference_id, 'wulin-square');
      assert.equal(plan.itinerary[index].duration_minutes, 60);
      assert.ok(plan.itinerary[index].place.place_id);
    });
  const spot = after.plan.itinerary.find(item => item.title === '杭州植物园');
  const namedCard = page.locator(`[id="review-${spot.item_id}"]`);
  await namedCard.waitFor();
  assert.ok((await namedCard.innerText()).includes(spot.title));
  await page.screenshot({ path: output.replace(/\.jsonl$/, '.saved.png'), fullPage: true });
  await page.locator('.review-day-list').screenshot({ path: output.replace(/\.jsonl$/, '.route.png') });
  report({ phase: 'confirmed', passed: true, version: after.plan_version, selected: spot.title,
    durable_poi: spot.place.place_id, scenario });
}

const browser = await chromium.launch({ channel: process.env.TRAVEL_E2E_BROWSER || undefined });
let page;
try {
  page = await browser.newPage();
  page.setDefaultTimeout(15_000);
  await page.route('**/*', route => [web, api].includes(new URL(route.request().url()).origin)
    ? route.continue() : route.abort());
  if (scenario === 'focused') await focusedFlow(page);
  else await reviewFlow(page);
} catch (error) {
  await page?.screenshot({ path: output.replace(/\.jsonl$/, '.failed.png'), fullPage: true });
  report({ phase: 'browser', passed: false, error: error.message.split('\n')[0] });
  process.exitCode = 1;
} finally {
  await browser.close();
}
