// Updating real-life holdings end to end: real server, real SQLite, synthetic data, stubbed market.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const { after, afterEach, before, beforeEach, test } = require("node:test");
const { chromium } = require("playwright");

const root = path.resolve(__dirname, "..");
const OLD = [{ symbol: "2317.TW", name: "舊持股", qty: 10, cost: 200 }, { symbol: "TSLA", name: "特斯拉", qty: 5, cost: 400 }];
const PRICES = { "2330.TW": 1000, "2317.TW": 200, "TSLA": 300, "6488.TWO": 500, "NVDA": 150 };
const json = (body, status = 200) => ({ status, contentType: "application/json", body: JSON.stringify(body) });
let browser, server, base, stateDir, context, page, errors, advised;

before(async () => { browser = await chromium.launch({ headless: true, ...(process.platform === "win32" ? { channel: "msedge" } : {}) }); });
after(() => browser.close());
beforeEach(async () => {
  stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "sm-holdings-"));
  const socket = net.createServer(); await new Promise((r) => socket.listen(0, "127.0.0.1", r)); const port = socket.address().port; await new Promise((r) => socket.close(r));
  base = `http://127.0.0.1:${port}`;
  server = spawn(process.env.STOCKMONITOR_PYTHON || "python", ["scripts/api_server.py"], { cwd: root, stdio: "ignore", windowsHide: true, env: { ...process.env, STOCKMONITOR_PORT: String(port), STOCKMONITOR_STATE_DIR: stateDir } });
  for (let i = 0; i < 150; i++) { try { if ((await fetch(base + "/api/health")).ok) break; } catch {} await new Promise((r) => setTimeout(r, 100)); }
});
afterEach(async () => { await page?.unrouteAll({ behavior: "ignoreErrors" }); await context?.close(); server.kill(); if (server.exitCode === null) await new Promise((r) => server.once("exit", r)); fs.rmSync(stateDir, { recursive: true, force: true }); });

const state = async () => (await fetch(base + "/api/state")).json();
const rows = async () => (await state()).holdings.map((h) => [h.symbol, h.qty, h.cost]);
const status = (text) => page.locator("#settingStatus").getByText(text).waitFor();
async function open(saved, levels) {
  context = await browser.newContext(); page = await context.newPage(); errors = []; advised = [];
  page.on("pageerror", (e) => errors.push(e.message)); page.on("dialog", (d) => d.accept());
  await context.addInitScript(([rows, sl]) => { if (rows && !localStorage.getItem("SM_PORTFOLIO")) localStorage.setItem("SM_PORTFOLIO", JSON.stringify(rows)); if (sl && !localStorage.getItem("SM_SLTP")) localStorage.setItem("SM_SLTP", JSON.stringify(sl)); localStorage.setItem("SM_SPARK", "off"); }, [saved, levels]);
  await page.route("**/api/quote?**", (r) => { const asked = new URL(r.request().url()).searchParams.get("symbols").split(","); return r.fulfill(json({ fetched_at: "2026-12-24T06:00:00Z", quotes: Object.fromEntries(asked.filter((s) => PRICES[s]).map((s) => [s, { price: PRICES[s], change_pct: 1, currency: /TW/.test(s) ? "TWD" : "USD" }])) })); });
  await page.route("**/api/momentum", (r) => { advised.push(r.request().method()); return r.fulfill(json({ status: "none" })); });
  await page.route("**/api/advice", (r) => { advised.push(r.request().method()); return r.fulfill(json({ status: "empty" })); });
  await page.route("**/api/patrol", async (r) => { const now = await state(); return r.fulfill(json({ status: now.holdings.length ? "ok" : "empty", total: now.holdings.length, checked: now.holdings.length, alerts: now.holdings.map((h) => ({ symbol: h.symbol, name: h.name, level: "info", type: "move", text: h.symbol, source: { name: "測試" } })), missing: [] })); });
  await page.goto(base);
}
const edit = () => page.getByRole("tab", { name: "持股", exact: true }).click();
async function fill(i, symbol, name, qty, cost) { await page.locator(`#ssymbol_${i}`).fill(symbol); await page.locator(`#sname_${i}`).fill(name); await page.locator(`#sqty_${i}`).fill(String(qty)); await page.locator(`#scost_${i}`).fill(String(cost)); }
const save = () => page.getByRole("button", { name: "儲存", exact: true }).click();

test("old browser holdings are never used before the user confirms them", async () => {
  await open(OLD); await page.locator("#setupPanel").waitFor();
  assert.deepEqual(advised, []); assert.match(await page.locator("#setupList").innerText(), /舊持股.*2317\.TW.*10 股/);
  assert.equal((await state()).initialized, false); assert.equal(await page.locator("#patrolPanel").isVisible(), false);
  await page.locator("#homeAsk").fill("我的風險？"); await page.keyboard.press("Enter");
  await page.locator("#advisorChat").getByText("請先在「總覽」確認持股清單").waitFor();
  await page.getByRole("tab", { name: "總覽", exact: true }).click(); await page.getByRole("button", { name: "正確，沿用" }).click();
  await page.locator("#patrolPanel").waitFor(); assert.deepEqual(await rows(), [["2317.TW", 10, 200], ["TSLA", 5, 400]]); assert.deepEqual(errors, []);
});

test("starting over clears old holdings but keeps them recoverable", async () => {
  await open(OLD, { TSLA: { slPrice: 250 } }); await page.getByRole("button", { name: "不對，重新填" }).click(); await page.locator("#ssymbol_0").waitFor();
  assert.deepEqual([await rows(), (await state()).sltp], [[], {}]);
  await fill(0, "2330", "台積電", 1500, 987.65); await save(); await status("已儲存，報價已更新");
  assert.deepEqual(await rows(), [["2330.TW", 1500, 987.65]]);
  await page.reload(); await page.waitForFunction(() => _state); assert.equal(await page.locator("#setupPanel").isVisible(), false);
  await page.locator(".hero-main .hn").getByText("1,500,000").waitFor({ timeout: 5000 });
  // A second browser has no local copy: it must still load holdings and prices from this computer.
  const other = await browser.newContext(), second = await other.newPage();
  await second.route("**/api/quote?**", (r) => r.fulfill(json({ quotes: { "2330.TW": { price: 1000, currency: "TWD" } } }))); await second.route("**/api/momentum", (r) => r.fulfill(json({ status: "none" }))); await second.route("**/api/advice", (r) => r.fulfill(json({ status: "empty" }))); await second.route("**/api/patrol", (r) => r.fulfill(json({ status: "empty", alerts: [], missing: [], total: 0, checked: 0 })));
  await second.goto(base); await second.locator(".hero-main .hn").getByText("1,500,000").waitFor({ timeout: 5000 }); await other.close();
  await edit(); for (let i = 0; i < 2; i++) { const before = (await state()).revision; await page.locator("#undoStateBtn").click(); await page.waitForFunction((r) => _state.revision > r, before); }
  assert.deepEqual(errors, []);
});

test("typed edits survive add and remove, bare codes resolve and patrol follows the new list", async () => {
  await open(OLD); await page.getByRole("button", { name: "正確，沿用" }).click(); await page.waitForFunction(() => _state); await edit();
  await page.locator("#sqty_0").fill("77"); await page.getByRole("button", { name: "＋ 新增" }).click(); assert.equal(await page.locator("#sqty_0").inputValue(), "77");
  await fill(2, "6488", "環球晶", 30, 450); await page.locator("#settingTbody tr:not(.group-row)").nth(1).getByRole("button").click();
  assert.equal(await page.locator("#sqty_0").inputValue(), "77"); assert.equal(await page.locator("#ssymbol_1").inputValue(), "6488");
  await save(); await status("已儲存，報價已更新"); assert.deepEqual(await rows(), [["2317.TW", 77, 200], ["6488.TWO", 30, 450]]);
  await page.waitForFunction(() => patrolList.textContent.includes("6488.TWO") && !patrolList.textContent.includes("TSLA")); assert.deepEqual(errors, []);
});

test("bad input, unknown codes and rejected saves never report success or change data", async () => {
  await open(OLD); await page.getByRole("button", { name: "正確，沿用" }).click(); await page.waitForFunction(() => _state); await edit(); const before = await rows();
  await page.locator("#sqty_0").fill("-1"); await save(); await status("零以上"); assert.deepEqual(await rows(), before);
  await page.locator("#sqty_0").fill("5"); await page.locator("#ssymbol_0").fill("9999"); await save(); await status("查不到 9999"); assert.deepEqual(await rows(), before);
  await page.locator("#ssymbol_0").fill("2317.TW"); await page.route("**/api/state/save", (r) => r.fulfill(json({ error: "資料已在其他地方更新" }, 409)));
  await save(); await status("沒有存進本機資料庫"); await page.waitForTimeout(400); assert.match(await page.locator("#settingStatus").innerText(), /沒有存進/); assert.deepEqual(await rows(), before); assert.deepEqual(errors, []);
});

test("a slow quote reply cannot bring back an old list", async () => {
  await open(OLD); await page.getByRole("button", { name: "正確，沿用" }).click(); await page.waitForFunction(() => _state); await page.waitForTimeout(300);
  let release; const gate = new Promise((r) => { release = r; }); await page.route("**/api/quote?**", async (r) => { await gate; return r.fulfill(json({ quotes: { TSLA: { price: 1 } } })); });
  await page.evaluate(() => { window.slow = fetchLiveQuotes(true); }); await edit(); await page.locator("#settingTbody tr:not(.group-row)").nth(1).getByRole("button").click(); release(); await page.evaluate(() => window.slow);
  assert.deepEqual(await page.evaluate(() => _localPortfolio.map((h) => h.symbol)), ["2317.TW"]); assert.deepEqual(errors, []);
});

test("import replaces everything, export round-trips, clear can be undone", async () => {
  await open(OLD, { TSLA: { slPrice: 250 }, "2317.TW": { tpPrice: 260 } }); await page.getByRole("button", { name: "正確，沿用" }).click(); await page.waitForFunction(() => _state); await edit();
  await page.locator("#portfolioImportFile").setInputFiles({ name: "new.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify([{ symbol: "NVDA", name: "輝達", qty: 3, cost: 120 }, { symbol: "2317.TW", name: "鴻海", qty: 99, cost: 210 }])) });
  await page.locator("#importPreview").waitFor(); assert.match(await page.locator("#importSummary").innerText(), /共 2 檔：新增 1、變更 1、不變 0、移除 1/); await page.getByRole("button", { name: "確認覆蓋本機持股" }).click(); await status("匯入完成，報價已更新");
  assert.deepEqual(await rows(), [["NVDA", 3, 120], ["2317.TW", 99, 210]]); assert.deepEqual((await state()).sltp, { "2317.TW": { tpPrice: 260 } });
  const [file] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "匯出 JSON" }).click()]);
  await page.getByRole("button", { name: "全部清空" }).click(); await status("已清空"); assert.deepEqual(await rows(), []);
  await page.locator("#portfolioImportFile").setInputFiles(await file.path()); await page.locator("#importPreview").waitFor(); await page.getByRole("button", { name: "確認覆蓋本機持股" }).click(); await status("匯入完成，報價已更新"); assert.equal((await rows()).length, 2);
  await page.getByRole("button", { name: "全部清空" }).click(); await status("已清空"); await page.locator("#undoStateBtn").click(); await status("已復原上一次變更"); assert.equal((await rows()).length, 2); assert.deepEqual(errors, []);
});
