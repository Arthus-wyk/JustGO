import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const { chromium } = createRequire(import.meta.url)('playwright');
const origin = process.argv[2];
const browser = await chromium.launch({ channel: process.env.TRAVEL_E2E_BROWSER || undefined });
try {
  const page = await browser.newPage();
  assert.ok((await page.request.get(`${origin}/api/health`)).ok());
  // Keep the browser offline except for the real local application.
  await page.route('**/*', route => new URL(route.request().url()).origin === origin
    ? route.continue() : route.abort());
  page.setDefaultTimeout(15000);
  const postResponse = suffix => page.waitForResponse(response =>
    response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(suffix));
  const date = new Date();
  date.setUTCDate(date.getUTCDate() + 30);
  await page.goto(`${origin}/plans/new`);
  for (const [label, value] of Object.entries({
    目的地: '杭州', 出发城市: '上海', 出发日期: date.toISOString().slice(0, 10),
    人数: '2',
  })) {
    await page.getByLabel(label, { exact: true }).fill(value);
  }
  await page.getByPlaceholder('选填，可稍后补充').fill('5000');
  const refreshed = postResponse('/planning/transport-options/refresh');
  await page.getByRole('button', { name: '创建行程，选择交通' }).click();
  assert.ok((await refreshed).ok());
  await page.locator('#transport-outbound').waitFor();
  for (const [label, direction] of [['去程', 'outbound'], ['返程', 'return']]) {
    await page.getByLabel(`${label}交通工具`).selectOption('train');
    await page.locator(`#transport-${direction}`).getByRole('radio').first().check();
  }
  const selected = postResponse('/planning/transport-options/select');
  await page.getByRole('button', { name: '确认交通，继续' }).click();
  assert.ok((await selected).ok());
  await page.getByLabel('攻略文字').fill('第一天游览西湖，第二天参观灵隐寺，住湖畔酒店。');
  await page.getByRole('button', { name: '生成每日行程' }).click();
  const next = await Promise.race([
    page.waitForURL('**/review').then(() => 'review'),
    page.getByText('这次生成未能完成').waitFor().then(() => 'failed'),
  ]).catch(async error => {
    throw new Error(`生成阶段超时：${(await page.getByRole('main').innerText()).slice(-1200)}`, { cause: error });
  });
  const planUrl = page.url().replace(/\/(planning|review)(\?.*)?$/, '');
  const get = async path => {
    const response = await page.request.get(`${origin}/api${new URL(planUrl).pathname}${path}`);
    assert.ok(response.ok(), `GET ${path}: ${response.status()}`);
    return response.json();
  };
  const { job } = await get('/generation');
  assert.equal(next, 'review', JSON.stringify(job));
  assert.equal(job.status, 'completed');
  const { plan } = await get('');
  const visits = plan.itinerary.filter(stop => stop.category === 'attraction');
  assert.deepEqual(visits.map(stop => [stop.day, stop.title]), [[1, '西湖'], [2, '灵隐寺']]);
  const { audit } = await get('/planning/audit');
  const transit = audit.budget.items.filter(item => item.category === 'local_transit');
  assert.ok(transit.length > 0, 'budget contains a priced local transit leg');
  assert.ok(transit.every(item => item.counted_total === 24), 'a 12 CNY fare is counted for two travelers');
  assert.equal(audit.budget.estimated_total, 24 * transit.length);
  assert.equal(audit.budget.remaining, 5000 - audit.budget.estimated_total);
  assert.equal((await page.request.get(`${origin}/api${new URL(planUrl).pathname}/sheet`)).status(), 400);

  const stop = page.locator(`#review-${visits[0].item_id}`);
  const duration = stop.getByLabel('停留时长（分钟）');
  const minutes = String(visits[0].duration_minutes + 5);
  await stop.getByText('调整停留信息', { exact: true }).click();
  const saved = page.waitForResponse(response =>
    new URL(response.url()).pathname.endsWith('/review/changes')
    && response.request().method() === 'POST');
  await duration.fill(minutes);
  await duration.blur();
  const saveResponse = await saved;
  assert.ok(saveResponse.ok(), await saveResponse.text());
  await page.getByText('所有修改已保存', { exact: true }).waitFor();
  await page.reload();
  await stop.getByText('调整停留信息', { exact: true }).click();
  assert.equal(await duration.inputValue(), minutes);

  await page.getByRole('button', { name: '路线助手' }).click();
  await page.getByRole('textbox', { name: '输入路线问题' }).fill('第一天西湖预计停留多久？');
  await page.getByRole('button', { name: '发送' }).click();
  await page.getByRole('region', { name: '路线助手' }).getByText(new RegExp(`停留 ${minutes} 分钟`)).waitFor();
  const beforeBudgetEdit = (await get('')).plan;
  await page.getByRole('textbox', { name: '输入路线问题' }).fill('请将总预算改为 4900 元');
  await page.getByRole('button', { name: '发送' }).click();
  const budget = page.getByRole('spinbutton', { name: '调整总预算（元）' });
  const undo = page.getByRole('button', { name: '撤回', exact: true });
  await undo.waitFor();
  assert.equal(await page.getByRole('button', { name: '确认保存', exact: true }).count(), 0);
  await page.getByText('预算 5000 → 4900', { exact: true }).waitFor();
  const linkedBudget = (await get('')).plan;
  const linkedAudit = (await get('/planning/audit')).audit;
  assert.deepEqual({ ...linkedBudget, updated_at: beforeBudgetEdit.updated_at }, { ...beforeBudgetEdit, budget: 4900 });
  await page.reload();
  await page.getByRole('button', { name: '路线助手' }).click();
  await undo.click();
  await page.getByText('已撤回修改', { exact: true }).waitFor();
  const restoredBudget = (await get('')).plan;
  assert.deepEqual({ ...restoredBudget, updated_at: beforeBudgetEdit.updated_at }, beforeBudgetEdit);

  await page.getByRole('button', { name: '关闭聊天' }).click();
  await page.locator('.review-costs > summary').click();
  await budget.fill('4950');
  await budget.fill('4900');
  await page.locator('#review-save').click();
  await page.getByText('所有修改已保存', { exact: true }).waitFor();
  const manualBudget = (await get('')).plan;
  assert.deepEqual({ ...manualBudget, updated_at: linkedBudget.updated_at }, linkedBudget);
  assert.deepEqual((await get('/planning/audit')).audit, linkedAudit);
  await budget.fill('5000');
  await page.locator('#review-save').click();
  await page.getByText('所有修改已保存', { exact: true }).waitFor();
  assert.equal((await get('')).plan.budget, 5000);
  await page.getByRole('button', { name: '路线助手' }).click();

  const beforeActivityEdit = (await get('')).plan;
  await page.getByRole('textbox', { name: '输入路线问题' }).fill('把第一天西湖停留时间改成 120 分钟，预计费用改为 88 元。');
  await page.getByRole('button', { name: '发送' }).click();
  await undo.waitFor();
  // 直接提交后，新的行程版本触发读取已持久化撤回卡。
  await page.locator('.review-undo-card').getByText(/预计费用 .*→ 88/).waitFor();
  const changedVisit = (await get('')).plan.itinerary.find(item => item.item_id === visits[0].item_id);
  assert.equal(changedVisit.duration_minutes, 120);
  assert.equal(changedVisit.estimated_cost, 88);
  await undo.click();
  await page.locator('.review-undo-card').filter({ hasText: '地点详情修改' }).getByText('已撤回', { exact: true }).waitFor();
  const restoredActivity = (await get('')).plan;
  assert.deepEqual({ ...restoredActivity, updated_at: beforeActivityEdit.updated_at }, beforeActivityEdit);
  await page.getByRole('button', { name: '关闭聊天' }).click();
  const confirmation = postResponse('/review/confirm');
  await page.getByRole('button', { name: '确认并生成行程单' }).click();
  assert.ok((await confirmation).ok());
  await page.waitForURL('**/sheet');
  await page.getByRole('heading', { name: /杭州.*路书/ }).waitFor();
  const confirmed = (await get('')).plan;
  assert.equal(confirmed.planning.stage, 'confirmed');
  assert.equal(confirmed.itinerary.find(item => item.item_id === visits[0].item_id).duration_minutes, Number(minutes));
  assert.equal((await get('/sheet')).sheet.days.length, 3);

  const purchaseRow = page.locator('.guided-purchase').first();
  await purchaseRow.getByPlaceholder('实际总价').fill('123.45');
  const purchase = postResponse('/purchases');
  await purchaseRow.getByRole('button', { name: '标记已购买' }).click();
  assert.ok((await purchase).ok());
  await purchaseRow.getByRole('button', { name: '更新已购价格' }).waitFor();
  assert.equal((await get('/sheet')).sheet.budget.paid_total, 123.45);

} finally {
  await browser.close();
}
