import assert from 'node:assert/strict';
import { appendFileSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const { chromium } = createRequire(import.meta.url)('playwright');
const [origin, output, planIds] = process.argv.slice(2);
const fixtures = JSON.parse(planIds);
const questions = JSON.parse(readFileSync('tests/taiwan_review_cases.json', 'utf8'));
const browser = await chromium.launch({ channel: process.env.TRAVEL_E2E_BROWSER || undefined });
let failed = false;

function stablePlan(plan) {
  const { updated_at, ...stable } = plan;
  return stable;
}

async function getPlan(page, origin, planId) {
  const response = await page.request.get(`${origin}/api/plans/${planId}`);
  assert.ok(response.ok(), 'plan readback');
  return (await response.json()).plan;
}

async function ask(page, question, evidence) {
  const chat = page.getByRole('region', { name: '路线助手' });
  await page.getByRole('button', { name: '路线助手', exact: true }).click();
  await chat.getByRole('textbox', { name: '输入路线问题' }).fill(question);
  const reply = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/planning/assistant'), { timeout: 200_000 });
  await chat.getByRole('button', { name: '发送' }).click();
  const response = await reply;
  evidence.http = response.status();
  assert.ok(response.ok(), 'assistant HTTP request');
  assert.match(response.headers()['content-type'], /application\/x-ndjson/);
  await chat.getByText('正在处理你的请求…', { exact: true }).waitFor({ state: 'hidden', timeout: 195_000 });
  const { conversation_id } = response.request().postDataJSON();
  const statusUrl = new URL(response.url());
  statusUrl.search = new URLSearchParams({ conversation_id });
  const status = await page.request.get(statusUrl.toString());
  assert.ok(status.ok(), `assistant terminal status HTTP ${status.status()}`);
  const result = await status.json();
  Object.assign(evidence, { run_id: result.run_id, status: result.status, error: result.error, usage: result.usage });
  assert.equal(result.status, 'done', `assistant status (${result.error || 'no model error code'})`);
  await chat.getByText(result.message, { exact: true }).waitFor();
  return { chat, result };
}

async function checkReadOnly(caseId, chat, result, baseline, evidence) {
  const blocks = result.blocks;
  if (caseId === 'TW-07') {
    const day = blocks.find(block => block.kind === 'day');
    const budget = blocks.find(block => block.kind === 'budget');
    assert.equal(day?.day, 2, 'requested day');
    assert.equal(budget?.budget, baseline.budget, 'stored budget');
    assert.equal(budget?.currency, baseline.currency);
    const fields = item => [item.item_id, item.title, item.time_of_day, item.duration_minutes];
    assert.deepEqual(day.items.map(fields), baseline.itinerary.filter(item => item.day === 2).map(fields));
    assert.deepEqual(day.routes, baseline.routes);
    assert.equal(result.usage.map_requests, 0);
    await chat.getByText(`总预算 ${budget.budget} ${budget.currency}`, { exact: true }).waitFor();
    for (const item of day.items) await chat.getByText(new RegExp(item.time_of_day)).waitFor();
    assert.equal(await chat.getByText(/临时估算/).count(), day.routes.length);
    return;
  }
  const groups = blocks.filter(block => block.kind === 'candidates');
  assert.equal(groups.length, 1);
  const group = groups[0];
  assert.ok(result.usage.map_requests > 0, 'real map fetches');
  assert.match(group.city, /^[台臺]北市?$/);
  assert.ok(group.radius_meters >= 100 && group.radius_meters <= 3000);
  assert.ok(group.matched_count > 0 && group.matched_count <= group.requested_count);
  assert.equal(group.matched_count, group.candidates.length);
  assert.equal(new Set(group.candidates.map(place => place.place_id)).size, group.matched_count);
  await chat.getByText(new RegExp(`搜索半径 ${group.radius_meters} 米`)).waitFor();
  for (const place of group.candidates) {
    assert.match(place.place_id, /^pl_/);
    assert.ok(place.walk_minutes >= 0 && place.walk_minutes <= 15);
    await chat.getByText(`${place.name} · 步行 ${place.walk_minutes} 分钟`, { exact: true }).first().waitFor();
  }
  for (const warning of group.warnings) await chat.getByText(warning, { exact: true }).waitFor();
  evidence.candidates = { count: group.matched_count, requested: group.requested_count, radius: group.radius_meters };
}

async function checkEdit(page, caseId, chat, result, planId, baseline, evidence) {
  const isBudget = caseId === 'TW-10';
  const item = baseline.itinerary.find(stop => stop.day === 2 && stop.title.includes('101'));
  const edit = result.blocks.find(block => block.kind === 'edit');
  assert.ok(edit?.action_id && !result.usage.model_requests && !result.usage.map_requests, 'program-owned editor link');
  if (isBudget) assert.equal(edit.edit_kind, 'budget');
  else assert.equal(edit.item_id, item.item_id, 'exact 101 item');
  await chat.getByRole('button', { name: '打开行程编辑' }).click();
  const field = isBudget ? page.getByRole('spinbutton', { name: '调整总预算（元）' })
    : page.locator(`[id="review-${item.item_id}"]`).getByLabel('停留时长（分钟）');
  await field.waitFor();
  assert.equal(await field.inputValue(), isBudget ? '10000' : '90');
  assert.equal(await chat.getByRole('button', { name: '撤回', exact: true }).count(), 0);
  const saved = page.waitForResponse(response => response.request().method() === 'POST'
    && new URL(response.url()).pathname.endsWith('/planning/review_changes'));
  await field.fill(isBudget ? '10500' : '120');
  await field.blur();
  await page.locator('#review-save').click();
  const saveResponse = await saved;
  assert.ok(saveResponse.ok(), `manual save HTTP ${saveResponse.status()}`);
  const request = saveResponse.request().postDataJSON();
  assert.equal(request.edit_link.action_id, edit.action_id);
  assert.equal(request.operations.length, 1);
  if (!isBudget) assert.equal(request.operations[0].payload.activity_id, item.reference_id);
  const after = await getPlan(page, origin, planId);
  if (isBudget) {
    assert.equal(after.budget, 10500);
    assert.deepEqual(stablePlan({ ...after, budget: baseline.budget }), stablePlan(baseline));
  } else {
    const savedItem = after.itinerary.find(stop => stop.item_id === item.item_id);
    assert.equal(savedItem.duration_minutes, 120);
    assert.equal(savedItem.reference_id, item.reference_id);
    const scope = plan => plan.itinerary.map(stop => [stop.day, stop.item_id, stop.duration_minutes]);
    const stableStops = plan => plan.itinerary.filter(stop => stop.day !== 2
      || stop.anchor_role || stop.category === 'intercity_transport' || stop.requested_time);
    assert.deepEqual(scope(after), scope({ ...baseline, itinerary: baseline.itinerary.map(stop =>
      stop.item_id === item.item_id ? { ...stop, duration_minutes: 120 } : stop) }));
    assert.deepEqual(stableStops(after), stableStops(baseline), 'fixed stops and other days');
    assert.equal(savedItem.time_of_day, item.time_of_day);
    assert.deepEqual(after.routes, baseline.routes, 'saved routes');
  }
  evidence.manual_save = true;
  await chat.getByRole('button', { name: '撤回', exact: true }).waitFor();
  await page.reload();
  await page.getByRole('button', { name: '路线助手', exact: true }).click();
  await chat.getByRole('button', { name: '撤回', exact: true }).click();
  await chat.getByText('已撤回', { exact: true }).waitFor();
  assert.deepEqual(stablePlan(await getPlan(page, origin, planId)), stablePlan(baseline));
  evidence.undo_restored = true;
}

try {
  for (const [caseId, planId] of Object.entries(fixtures)) {
    const evidence = { case: caseId, passed: false };
    const context = await browser.newContext();
    const page = await context.newPage();
    page.setDefaultTimeout(16_000);
    await page.route('**/*', route => new URL(route.request().url()).origin === origin
      ? route.continue() : route.abort());
    try {
      const baseline = await getPlan(page, origin, planId);
      await page.goto(`${origin}/plans/${planId}/review`);
      const { chat, result } = await ask(page, questions.find(item => item.id === caseId).message, evidence);
      assert.deepEqual(await getPlan(page, origin, planId), baseline, 'chat preserves stored plan');
      evidence.chat_read_only = true;
      if (caseId === 'TW-09' || caseId === 'TW-10') {
        await checkEdit(page, caseId, chat, result, planId, baseline, evidence);
      } else {
        await checkReadOnly(caseId, chat, result, baseline, evidence);
        const expectedEdit = caseId === 'TW-11';
        assert.equal(result.blocks.some(block => block.kind === 'edit'), expectedEdit);
        const edit = chat.getByRole('button', { name: '选择要修改的地点' });
        if (expectedEdit) {
          assert.equal(result.blocks.find(block => block.kind === 'edit').day, 3);
          await edit.click();
          await page.getByRole('navigation', { name: '选择行程日期' })
            .getByRole('button', { name: /^第 3 天/, pressed: true }).waitFor();
          await page.getByText('完成编辑并保存后，可在路线助手中撤回。', { exact: true }).waitFor();
          assert.equal(await chat.getByRole('button', { name: '撤回', exact: true }).count(), 0);
          evidence.manual_entry = true;
        }
      }
      evidence.passed = true;
    } catch (error) {
      evidence.assertion = error.message.split('\n')[0].replace(/tw-\d+-[a-f\d]{32}/g, '[fixture]');
      failed = true;
    } finally {
      appendFileSync(output, JSON.stringify(evidence) + '\n');
      console.log(JSON.stringify(evidence));
      await context.close();
    }
  }
} finally {
  await browser.close();
}
if (failed) process.exitCode = 1;
