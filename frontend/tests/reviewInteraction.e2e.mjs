import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const { chromium } = createRequire(import.meta.url)('playwright');
const [origin, planId] = process.argv.slice(2);
const browser = await chromium.launch({ channel: process.env.TRAVEL_E2E_BROWSER || undefined });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(20000);
  await page.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
  const path = `/api/plans/${planId}`;
  const read = async () => (await (await page.request.get(origin + path)).json()).plan;
  const before = await read();
  const open = async () => {
    await page.goto(`${origin}/plans/${planId}/review`);
    await page.getByRole('button', { name: '路线助手', exact: true }).click();
  };
  await open();
  await page.getByRole('textbox', { name: '输入路线问题' }).fill('帮我决定预算安排');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await page.getByRole('group', { name: '这次预算怎么调整？' }).waitFor();
  await page.getByRole('region', { name: '地点候选' }).getByText('合成餐厅', { exact: true }).waitFor();
  await page.getByText('人均估算 50（币种待确认）', { exact: true }).waitFor();
  await page.getByText('暂无图片', { exact: true }).waitFor();
  assert.equal((await read()).budget, before.budget, 'queued write after question must not execute');
  await page.reload();
  await page.getByRole('button', { name: '路线助手', exact: true }).click();
  await page.getByRole('group', { name: '这次预算怎么调整？' }).waitFor();
  await page.getByLabel('调整到6200元', { exact: true }).check();
  await page.getByRole('textbox', { name: '自定义回答或补充信息' }).fill('保留其他行程安排');
  const response = page.waitForResponse(r => r.request().method() === 'POST' && r.url().includes('/planning/assistant?'));
  await page.getByRole('button', { name: '继续', exact: true }).click();
  const wire = (await response).request().postDataJSON();
  assert.deepEqual(wire.answer.option_ids, ['adjust']);
  assert.equal(wire.answer.custom_text, '保留其他行程安排');
  await page.getByText('已完成修改并更新行程。', { exact: true }).waitFor();
  assert.equal((await read()).budget, 6200);
  await page.reload();
  assert.equal((await read()).budget, 6200);
  await page.getByRole('button', { name: '路线助手', exact: true }).click();
  await page.getByRole('textbox', { name: '输入路线问题' }).fill('再次帮我决定预算安排');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await page.getByRole('group', { name: '这次预算怎么调整？' }).waitFor();
  await page.getByRole('button', { name: '取消后续操作', exact: true }).click();
  await page.getByText('已取消后续操作，已保存的修改仍保留。', { exact: true }).waitFor();
  assert.equal((await read()).budget, 6200);
  // A delayed restoration response must not replace a newer question.
  await page.getByRole('button', { name: '关闭聊天', exact: true }).click();
  let releaseOldStatus;
  let oldStatusFetched;
  const delayedStatus = new Promise(resolve => { releaseOldStatus = resolve; });
  const statusFetched = new Promise(resolve => { oldStatusFetched = resolve; });
  await page.route('**/planning/assistant?conversation_id=*', async route => {
    const response = await route.fetch();
    oldStatusFetched();
    await delayedStatus;
    await route.fulfill({ response });
  }, { times: 1 });
  await page.getByRole('button', { name: '路线助手', exact: true }).click();
  await statusFetched;
  // The server saves successfully, but the browser loses the response.
  await page.getByRole('textbox', { name: '输入路线问题' }).fill('再核对预算安排');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await page.getByRole('group', { name: '这次预算怎么调整？' }).waitFor();
  await page.getByLabel('调整到6200元', { exact: true }).check();
  const oldResponse = page.waitForResponse(r => r.request().method() === 'GET' && r.url().includes('/planning/assistant?conversation_id='));
  releaseOldStatus();
  await (await oldResponse).finished();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.getByRole('group', { name: '这次预算怎么调整？' }).isVisible(), true);
  await page.getByRole('textbox', { name: '自定义回答或补充信息' }).fill('这次调整到6300元');
  await page.route('**/planning/assistant?stream=true', async route => {
    await route.fetch();
    await route.abort('connectionfailed');
  }, { times: 1 });
  const lost = page.waitForEvent('requestfailed', r => r.url().includes('/planning/assistant?'));
  await page.getByRole('button', { name: '继续', exact: true }).click();
  await lost;
  await page.getByRole('button', { name: '关闭聊天', exact: true }).click();
  // First restoration observes running; polling then receives the saved version and next question.
  await page.route('**/planning/assistant?conversation_id=*', async route => {
    const response = await route.fetch();
    const result = await response.json();
    await route.fulfill({ response, body: JSON.stringify({ ...result, status: 'running', blocks: [] }) });
  }, { times: 1 });
  await page.getByRole('button', { name: '路线助手', exact: true }).click();
  await page.getByRole('group', { name: '保存后，还要继续核对吗？' }).waitFor();
  await page.getByRole('button', { name: '取消后续操作', exact: true }).click();
  await page.getByRole('textbox', { name: '输入路线问题' }).waitFor();
  await page.getByRole('button', { name: '关闭聊天', exact: true }).click();
  await page.locator('.review-costs > summary').click();
  const budget = page.getByRole('spinbutton', { name: '调整总预算（元）' });
  await page.waitForFunction(() => document.querySelector('#review-budget input')?.value === '6300');
  assert.equal(await budget.inputValue(), '6300', 'status recovery must refresh the actual page');
  assert.equal((await read()).budget, 6300);
  assert.equal(await page.getByRole('button', { name: /跳转|定位|打开行程编辑/ }).count(), 0);
  console.log('PASS pause, reload, structured answer, verified save and cancel');
} finally { await browser.close(); }
