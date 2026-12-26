const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const net = require("node:net");
const path = require("node:path");
const os = require("node:os");
const fs = require("node:fs");
const { after, before, test } = require("node:test");
const { chromium } = require("playwright");

const projectRoot = path.resolve(__dirname, "..");
let server;
let browser;
let baseUrl;
let serverStartError;
let serverOutput = "";

// The page always syncs its own private state on 127.0.0.1; agent_e2e_test.js covers that.
const isPrivateSync = (url) => /^http:\/\/127\.0\.0\.1:\d+\/api\/(state\/import|patrol|advice|momentum)$/.test(url);

async function freePort() {
  const socket = net.createServer();
  await new Promise((resolve) => socket.listen(0, "127.0.0.1", resolve));
  const port = socket.address().port;
  await new Promise((resolve) => socket.close(resolve));
  return port;
}

async function waitForHealth(url) {
  let lastHealth = "not connected";
  for (let attempt = 0; attempt < 150; attempt++) {
    if (serverStartError) throw serverStartError;
    if (server.exitCode !== null) throw new Error(`API server exited: ${server.exitCode}`);
    try {
      const response = await fetch(`${url}/api/health`, { signal: AbortSignal.timeout(500) });
      const health = await response.json();
      lastHealth = JSON.stringify(health);
      if (response.ok && health.app === "StockMonitor" && health.api_version === 15) return;
    } catch (error) { lastHealth = error.message; }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`Local API server did not become healthy: ${lastHealth}\n${serverOutput}`);
}

before(async () => {
  const port = await freePort();
  baseUrl = `http://127.0.0.1:${port}`;
  const python = process.env.STOCKMONITOR_PYTHON || "python";
  server = spawn(python, ["scripts/api_server.py"], {
    cwd: projectRoot,
    env: { ...process.env, STOCKMONITOR_PORT: String(port), STOCKMONITOR_STATE_DIR: fs.mkdtempSync(path.join(os.tmpdir(),"sm-state-")), STOCKMONITOR_LEDGER_DB:path.join(projectRoot,"test-results","ledger-"+Date.now()+"-"+process.pid+".sqlite3") },
    stdio: ["ignore", "pipe", "pipe"],
    windowsHide: true,
  });
  server.on("error", (error) => { serverStartError = error; });
  for (const stream of [server.stdout, server.stderr]) stream.on("data", chunk => { serverOutput = (serverOutput + chunk.toString()).slice(-4000); });
  await waitForHealth(baseUrl);
  browser = await chromium.launch({
    headless: true,
    ...(process.platform === "win32" ? { channel: "msedge" } : {}),
  });
  // Research panels under test live behind advanced mode. State, patrol and sparklines have their own suite.
  const newContext = browser.newContext.bind(browser);
  browser.newContext = async (options) => {
    const context = await newContext(options);
    await context.addInitScript(() => { localStorage.setItem("SM_LAB", "on"); localStorage.setItem("SM_SPARK", "off"); });
    // Synthetic holdings: the source tree and the embedded snapshot carry none.
    const fixture = (name) => fs.readFileSync(path.join(__dirname, "fixtures", name), "utf8");
    await context.route((url) => url.origin === baseUrl && url.pathname === "/", async (route) => {
      const response = await route.fetch(), html = await response.text();
      return route.fulfill({ response, body: html.replace(/^var DATA=.*$/m, () => "var DATA=" + JSON.stringify(JSON.parse(fixture("portfolio.json"))).replace(/</g, "\\u003c")) });
    });
    await context.route("**/api/portfolio", (route) => route.fulfill({ status: 200, contentType: "application/json", body: fixture("portfolio.json") }));
    await context.route("**/api/dividends", (route) => route.fulfill({ status: 200, contentType: "application/json", body: fixture("dividend.json") }));
    await context.route(/\/api\/(state|patrol|advice|momentum|agent\/models)/, (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ initialized: false, models: [], default: "gpt-oss:20b", status: "empty" }) }));
    return context;
  };
});

after(async () => {
  if (browser) await browser.close();
  if (server?.pid && server.exitCode === null) {
    server.kill();
    await new Promise((resolve) => server.once("exit", resolve));
  }
});

test("private ledger previews real local writes, validates balances, reverses voids and round-trips backups", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","ledger-ui");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960},acceptDownloads:true}),page=await context.newPage(),errors=[],posts=[];let ledgerReads=0;
    page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(r.method()==="POST"&&!isPrivateSync(r.url()))posts.push(r.url());if(new URL(r.url()).pathname==="/api/ledger")ledgerReads++});
    await page.goto(baseUrl);assert.equal(ledgerReads,0);await page.getByRole("tab",{name:"持股",exact:true}).click();assert.equal(await page.locator("#ledgerPanel").evaluate(el=>el.open),false);
    await page.locator("#ledgerPanel > summary").focus();await page.keyboard.press("Enter");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);
    const before=await page.evaluate(()=>({count:_ledgerData.record_count,pnl:Number(_ledgerData.balances.TWD?.realized_trading_pnl||0)}));
    await page.locator("#ledgerEntryPanel > summary").click();await page.locator("#ledgerDate").fill("2020-01-01");await page.locator("#ledgerAmount").fill("10000");const secret="PRIVATE_LEDGER_"+width+' <img src=x onerror=alert(1)>';await page.locator("#ledgerNote").fill(secret);
    async function preview(){await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null)}
    async function confirm(){assert.equal(await page.locator("#ledgerConsent").isChecked(),false);await page.locator("#ledgerConsent").check();await page.locator("#ledgerCommit").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/已儲存於本機/)}
    await preview();assert.ok(await page.locator("#ledgerCommit").isDisabled());assert.equal((await(await page.request.get(baseUrl+"/api/ledger")).json()).record_count,before.count);assert.equal(await page.locator("#ledgerPreview img").count(),0);
    await page.locator("#ledgerAmount").fill("10001");assert.equal(await page.locator("#ledgerPreview").isVisible(),false);assert.ok(await page.locator("#ledgerCommit").isDisabled());await page.locator("#ledgerAmount").fill("10000");await preview();await confirm();
    await page.locator("#ledgerKind").selectOption("buy");assert.equal(await page.locator("#ledgerCashFields").isVisible(),false);await page.locator("#ledgerSymbol").fill("2330.TW");await page.locator("#ledgerQuantity").fill("2");await page.locator("#ledgerPrice").fill("100");await page.locator("#ledgerFees").fill("1");await preview();assert.match(await page.locator("#ledgerPreviewText").innerText(),/2 股 × 100 · 費 1／稅 0/);await confirm();
    await page.locator("#ledgerQuantity").fill("1000000");await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/現金不足/);assert.ok(await page.locator("#ledgerCommit").isDisabled());
    await page.locator("#ledgerKind").selectOption("sell");await page.locator("#ledgerQuantity").fill("1");await page.locator("#ledgerPrice").fill("150");await page.locator("#ledgerTaxes").fill("1");await preview();await confirm();assert.equal(await page.evaluate(()=>Number(_ledgerData.balances.TWD.realized_trading_pnl)),before.pnl+47.5);
    await page.locator("#ledgerKind").selectOption("dividend");assert.equal(await page.locator("#ledgerTradeFields").isVisible(),false);await page.locator("#ledgerAmount").fill("10");await preview();await confirm();
    await page.locator("#ledgerRecordsPanel > summary").click();await page.locator("#ledgerRecords button").first().click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null);assert.match(await page.locator("#ledgerPreviewText").innerText(),/作廢後不計入/);await confirm();assert.equal(await page.evaluate(()=>_ledgerData.records.at(-1).voided),true);
    await page.locator("#ledgerRecords button").first().click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null);await confirm();assert.equal(await page.evaluate(()=>_ledgerData.records.at(-1).voided),false);assert.equal(await page.locator("#ledgerRecords img").count(),0);
    await page.locator("#ledgerBackupPanel > summary").click();const downloadEvent=page.waitForEvent("download");await page.locator("#ledgerExport").click();const download=await downloadEvent,backup=JSON.parse(fs.readFileSync(await download.path(),"utf8"));await page.waitForFunction(()=>!_ledgerBusy);assert.equal(backup.format,"stockmonitor-ledger-v3");assert.equal(backup.records.length,before.count+4);
    await page.locator("#ledgerImport").setInputFiles({name:"backup.json",mimeType:"application/json",buffer:Buffer.from(JSON.stringify(backup))});await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null);assert.match(await page.locator("#ledgerPreviewText").innerText(),/影響 0 筆/);await confirm();
    backup.records[0].note="conflicting data";await page.locator("#ledgerImport").setInputFiles({name:"conflict.json",mimeType:"application/json",buffer:Buffer.from(JSON.stringify(backup))});await page.waitForFunction(()=>!_ledgerBusy&&document.querySelector("#ledgerStatus").textContent.includes("未覆蓋本機帳本"));assert.match(await page.locator("#ledgerStatus").innerText(),/未覆蓋本機帳本/);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.equal(await page.evaluate(()=>JSON.stringify(DATA).includes("PRIVATE_LEDGER_")),false);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.ok(posts.every(url=>new URL(url).pathname.startsWith("/api/ledger/")));assert.deepEqual(errors,[]);
    await page.goto(baseUrl+"/?view=holdings#ledger");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);assert.equal(await page.evaluate(()=>_ledgerData.record_count),before.count+4);await page.locator("#ledgerPanel").screenshot({path:path.join(out,`${width}-local.png`)});await context.close();
  }
});

test("ledger rejects delayed previews after edits and stale commits without retries", async () => {
  const context=await browser.newContext({viewport:{width:390,height:960}}),page=await context.newPage(),errors=[];page.on("pageerror",e=>errors.push(e.message));
  await page.goto(baseUrl+"/?view=holdings#ledger");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);const before=await page.evaluate(()=>_ledgerData.record_count);
  await page.locator("#ledgerEntryPanel > summary").click();await page.locator("#ledgerDate").fill("2020-01-01");await page.locator("#ledgerAmount").fill("10");
  let release,captured=false;const gate=new Promise(resolve=>release=resolve);
  await page.route("**/api/ledger/preview",async route=>{const result=await route.fetch();captured=true;await gate;await route.fulfill({response:result})});
  await page.locator("#ledgerPreviewBtn").click();while(!captured)await new Promise(resolve=>setTimeout(resolve,25));await page.locator("#ledgerAmount").fill("20");release();await page.waitForFunction(()=>!_ledgerBusy);assert.equal(await page.locator("#ledgerPreview").isVisible(),false);assert.ok(await page.locator("#ledgerCommit").isDisabled());await page.unroute("**/api/ledger/preview");
  await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>_ledgerPreview&&!_ledgerBusy);await page.locator("#ledgerConsent").check();
  const externalPreview=await(await page.request.post(baseUrl+"/api/ledger/preview",{data:{action:"append",payload:{date:"2020-01-01",kind:"deposit",currency:"TWD",amount:"7"}}})).json();
  const {action,payload,revision,preview_id}=externalPreview;assert.equal((await page.request.post(baseUrl+"/api/ledger/commit",{data:{action,payload,revision,preview_id,consent:true}})).status(),200);
  let commits=0;await page.route("**/api/ledger/commit",async route=>{commits++;assert.equal(await page.locator("#ledgerAmount").isDisabled(),true);await route.continue()});
  await page.locator("#ledgerCommit").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/帳本已被另一操作更新/);assert.equal(commits,1);assert.equal(await page.locator("#ledgerConsent").isChecked(),false);assert.ok(await page.locator("#ledgerCommit").isDisabled());assert.equal(await page.locator("#ledgerAmount").isDisabled(),false);
  await page.locator("#ledgerLoad").click();await page.waitForFunction(()=>!_ledgerBusy);assert.equal(await page.evaluate(()=>_ledgerData.record_count),before+1);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(errors,[]);await context.close();
});

test("opening balances establish an explicit baseline without fake cash spending or history", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","ledger-opening");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960},acceptDownloads:true}),page=await context.newPage(),errors=[],posts=[];page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(r.method()==="POST"&&!isPrivateSync(r.url()))posts.push(r.url())});
    await page.goto(baseUrl+"/?view=holdings#ledger");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);await page.locator("#ledgerEntryPanel > summary").click();await page.locator("#ledgerDate").fill("2020-01-01");await page.locator("#ledgerCurrency").selectOption("USD");
    async function preview(){await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null)}
    async function confirm(){assert.equal(await page.locator("#ledgerConsent").isChecked(),false);await page.locator("#ledgerConsent").check();await page.locator("#ledgerCommit").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/已儲存於本機/)}
    await page.locator("#ledgerKind").selectOption("opening_cash");assert.equal(await page.locator("#ledgerOpeningHint").isVisible(),true);assert.equal(await page.locator("#ledgerSymbolWrap").isVisible(),false);await page.locator("#ledgerAmount").fill("0");
    if(width===320){await preview();assert.match(await page.locator("#ledgerPreviewText").innerText(),/期初現金/);await confirm()}else{await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/只能有一筆/)}
    const before=await page.evaluate(()=>({..._ledgerData.balances.USD}));
    await page.locator("#ledgerKind").selectOption("opening_position");assert.equal(await page.locator("#ledgerTradeFields").isVisible(),false);assert.equal(await page.locator("#ledgerOpeningFields").isVisible(),true);assert.match(await page.locator("#ledgerAmountLabel").innerText(),/總成本（不是每股價格）/);assert.equal(await page.locator("#ledgerAmount").inputValue(),"");
    const symbol="OPEN"+width;await page.locator("#ledgerSymbol").fill(symbol);await page.locator("#ledgerOpeningQuantity").fill("10");await page.locator("#ledgerAmount").fill("1000");await page.locator("#ledgerNote").fill('<img src=x onerror=alert(1)> synthetic opening');await preview();
    assert.match(await page.locator("#ledgerPreviewText").innerText(),/10 股 · 已知總成本 1000（不扣現金）/);assert.match(await page.locator("#ledgerPreviewText").innerText(),/不是區間績效/);assert.equal(await page.locator("#ledgerPreview img").count(),0);assert.equal(await page.evaluate(()=>_ledgerPreview.after.balances.USD.cash),before.cash);await confirm();
    assert.equal(await page.evaluate(()=>_ledgerData.balances.USD.realized_trading_pnl),before.realized_trading_pnl);assert.match(await page.locator("#ledgerSummary").innerText(),/起算日（日初） 2020-01-01/);
    assert.match(await page.locator("#ledgerSummary").innerText(),/期初現金 未填（不是已確認0）/);assert.match(await page.locator("#ledgerSummary").innerText(),/期初現金 0/);
    await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/只能有一筆/);assert.ok(await page.locator("#ledgerCommit").isDisabled());
    await page.locator("#ledgerKind").selectOption("sell");assert.equal(await page.locator("#ledgerOpeningFields").isVisible(),false);assert.equal(await page.locator("#ledgerOpeningHint").isVisible(),false);await page.locator("#ledgerQuantity").fill("4");await page.locator("#ledgerPrice").fill("150");await page.locator("#ledgerFees").fill("1");await page.locator("#ledgerTaxes").fill("1");await preview();await confirm();
    const pos=await page.evaluate(s=>_ledgerData.positions.find(p=>p.symbol===s),symbol);assert.equal(pos.quantity,"6");assert.equal(pos.cost_basis,"600");assert.equal(pos.realized_trading_pnl,"198");assert.equal(await page.evaluate(()=>Number(_ledgerData.balances.USD.cash)),Number(before.cash)+598);
    await page.locator("#ledgerBackupPanel > summary").click();const downloadEvent=page.waitForEvent("download");await page.locator("#ledgerExport").click();const download=await downloadEvent,backup=JSON.parse(fs.readFileSync(await download.path(),"utf8"));await page.waitForFunction(()=>!_ledgerBusy);assert.equal(backup.format,"stockmonitor-ledger-v3");assert.ok(backup.records.some(r=>r.kind==="opening_position"));
    backup.format="stockmonitor-ledger-v1";await page.locator("#ledgerImport").setInputFiles({name:"wrong-version.json",mimeType:"application/json",buffer:Buffer.from(JSON.stringify(backup))});await page.waitForFunction(()=>!_ledgerBusy&&document.querySelector("#ledgerStatus").textContent.includes("v1備份不支援期初紀錄"));assert.ok(await page.locator("#ledgerCommit").isDisabled());
    await page.locator("#ledgerLoad").click();await page.waitForFunction(()=>!_ledgerBusy);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.ok(posts.every(url=>new URL(url).pathname.startsWith("/api/ledger/")));assert.deepEqual(errors,[]);await page.locator("#ledgerPanel").screenshot({path:path.join(out,`${width}-local.png`)});await context.close();
  }
});

test("manual stock splits preserve basis and cash, support reverse splits and reject unsafe replay", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","ledger-split");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960},acceptDownloads:true}),page=await context.newPage(),errors=[],posts=[];page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(r.method()==="POST"&&!isPrivateSync(r.url()))posts.push(r.url())});
    await page.goto(baseUrl+"/?view=holdings#ledger");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);await page.locator("#ledgerEntryPanel > summary").click();await page.locator("#ledgerCurrency").selectOption("USD");await page.locator("#ledgerDate").fill("2020-01-01");await page.locator("#ledgerKind").selectOption("opening_position");const symbol="SPL"+width;await page.locator("#ledgerSymbol").fill(symbol);await page.locator("#ledgerOpeningQuantity").fill("10");await page.locator("#ledgerAmount").fill("1000");
    async function preview(){await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null)}
    async function confirm(){assert.equal(await page.locator("#ledgerConsent").isChecked(),false);await page.locator("#ledgerConsent").check();await page.locator("#ledgerCommit").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/已儲存於本機/)}
    await preview();await confirm();const before=await page.evaluate(()=>({..._ledgerData.balances.USD}));
    await page.locator("#ledgerKind").selectOption("split");assert.equal(await page.locator("#ledgerSplitFields").isVisible(),true);assert.equal(await page.locator("#ledgerTradeFields").isVisible(),false);assert.equal(await page.locator("#ledgerCashFields").isVisible(),false);assert.match(await page.locator("#ledgerSplitHint").innerText(),/新股：舊股/);await page.locator("#ledgerDate").fill("2020-01-02");await page.locator("#ledgerSplitNew").fill("8");await page.locator("#ledgerSplitOld").fill("2");await page.locator("#ledgerNote").fill('<img src=x onerror=alert(1)> manual synthetic source');await preview();
    assert.match(await page.locator("#ledgerPreviewText").innerText(),/新股：舊股 4：1/);assert.equal(await page.locator("#ledgerPreview img").count(),0);assert.equal(await page.evaluate(()=>_ledgerPreview.after.balances.USD.cash),before.cash);assert.equal(await page.evaluate(()=>_ledgerPreview.after.balances.USD.realized_trading_pnl),before.realized_trading_pnl);await confirm();const splitId=await page.evaluate(s=>_ledgerData.records.find(r=>r.kind==="split"&&r.symbol===s).id,symbol);
    assert.equal(await page.evaluate(s=>_ledgerData.positions.find(p=>p.symbol===s).quantity,symbol),"40");await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/只能有一筆有效拆併股/);
    await page.locator("#ledgerKind").selectOption("sell");assert.equal(await page.locator("#ledgerSplitFields").isVisible(),false);await page.locator("#ledgerQuantity").fill("20");await page.locator("#ledgerPrice").fill("30");await page.locator("#ledgerFees").fill("1");await page.locator("#ledgerTaxes").fill("1");await preview();await confirm();
    await page.locator("#ledgerRecordsPanel > summary").click();await page.locator('#ledgerRecords button[data-id="'+splitId+'"]').click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/賣出超過帳本可用股數/);assert.ok(await page.locator("#ledgerCommit").isDisabled());
    await page.locator("#ledgerKind").selectOption("split");await page.locator("#ledgerDate").fill("2020-01-03");await page.locator("#ledgerSplitNew").fill("1");await page.locator("#ledgerSplitOld").fill("4");await preview();await confirm();const pos=await page.evaluate(s=>_ledgerData.positions.find(p=>p.symbol===s),symbol);assert.equal(pos.quantity,"5");assert.equal(pos.cost_basis,"500");assert.equal(pos.average_cost,"100");assert.equal(await page.evaluate(()=>Number(_ledgerData.balances.USD.cash)),Number(before.cash)+598);
    await page.locator("#ledgerDate").fill("2020-01-04");await page.locator("#ledgerSplitOld").fill("3");await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/超過6位的小數股/);assert.ok(await page.locator("#ledgerCommit").isDisabled());
    await page.locator("#ledgerBackupPanel > summary").click();const downloadEvent=page.waitForEvent("download");await page.locator("#ledgerExport").click();const download=await downloadEvent,backup=JSON.parse(fs.readFileSync(await download.path(),"utf8"));await page.waitForFunction(()=>!_ledgerBusy);assert.equal(backup.format,"stockmonitor-ledger-v3");backup.format="stockmonitor-ledger-v2";await page.locator("#ledgerImport").setInputFiles({name:"wrong-v2.json",mimeType:"application/json",buffer:Buffer.from(JSON.stringify(backup))});await page.waitForFunction(()=>!_ledgerBusy&&document.querySelector("#ledgerStatus").textContent.includes("不支援拆併股紀錄"));
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.ok(posts.every(url=>new URL(url).pathname.startsWith("/api/ledger/")));assert.deepEqual(errors,[]);await page.screenshot({path:path.join(out,`${width}-local.png`),fullPage:false});await context.close();
  }
});

test("recorded FX transfers update two currencies without fake deposits and preserve replay safety", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","ledger-fx");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960},acceptDownloads:true}),page=await context.newPage(),errors=[],posts=[];page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(r.method()==="POST"&&!isPrivateSync(r.url()))posts.push(r.url())});
    await page.goto(baseUrl+"/?view=holdings#ledger");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);const before=await page.evaluate(()=>structuredClone(_ledgerData.balances));await page.locator("#ledgerEntryPanel > summary").click();await page.locator("#ledgerDate").fill("2020-02-01");await page.locator("#ledgerKind").selectOption("fx");await page.locator("#ledgerCurrency").selectOption("TWD");assert.equal(await page.locator("#ledgerToCurrency").inputValue(),"USD");assert.equal(await page.locator("#ledgerSymbolWrap").isVisible(),false);assert.equal(await page.locator("#ledgerFxFields").isVisible(),true);assert.equal(await page.locator("#ledgerTradeFields").isVisible(),false);assert.match(await page.locator("#ledgerFxHint").innerText(),/不是下單/);
    await page.locator("#ledgerAmount").fill("600");await page.locator("#ledgerToAmount").fill("19.5");await page.locator("#ledgerNote").fill('<img src=x onerror=alert(1)> synthetic bank receipt');
    async function preview(){await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null)}
    async function confirm(){assert.equal(await page.locator("#ledgerConsent").isChecked(),false);await page.locator("#ledgerConsent").check();await page.locator("#ledgerCommit").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/已儲存於本機/)}
    await preview();assert.match(await page.locator("#ledgerPreviewText").innerText(),/實際扣款 TWD 600 → 淨入帳 USD 19.5/);assert.equal(await page.locator("#ledgerPreview img").count(),0);await page.locator("#ledgerToAmount").fill("20");assert.equal(await page.locator("#ledgerPreview").isVisible(),false);assert.ok(await page.locator("#ledgerCommit").isDisabled());await page.locator("#ledgerToAmount").fill("19.5");await preview();await confirm();
    const fxId=await page.evaluate(()=>_ledgerData.records.at(-1).id);assert.equal(await page.evaluate(()=>Number(_ledgerData.balances.TWD.cash)),Number(before.TWD.cash)-600);assert.equal(await page.evaluate(()=>Number(_ledgerData.balances.USD.cash)),Number(before.USD.cash)+19.5);assert.equal(await page.evaluate(()=>_ledgerData.balances.USD.deposits),before.USD.deposits);assert.equal(await page.evaluate(()=>_ledgerData.balances.TWD.withdrawals),before.TWD.withdrawals);assert.equal(await page.evaluate(()=>_ledgerData.balances.USD.realized_trading_pnl),before.USD.realized_trading_pnl);
    const availableUsd=await page.evaluate(()=>_ledgerData.balances.USD.cash);await page.locator("#ledgerKind").selectOption("buy");await page.locator("#ledgerCurrency").selectOption("USD");assert.equal(await page.locator("#ledgerFxFields").isVisible(),false);await page.locator("#ledgerSymbol").fill("FX"+width);await page.locator("#ledgerQuantity").fill("1");await page.locator("#ledgerPrice").fill(availableUsd);await page.locator("#ledgerFees").fill("0");await page.locator("#ledgerTaxes").fill("0");await preview();await confirm();const buyId=await page.evaluate(()=>_ledgerData.records.at(-1).id);
    await page.locator("#ledgerRecordsPanel > summary").click();await page.locator('#ledgerRecords button[data-id="'+fxId+'"]').click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/現金不足/);
    await page.locator('#ledgerRecords button[data-id="'+buyId+'"]').click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null);await confirm();await page.locator('#ledgerRecords button[data-id="'+fxId+'"]').click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null);await confirm();assert.equal(await page.evaluate(()=>_ledgerData.balances.TWD.cash),before.TWD.cash);
    await page.locator('#ledgerRecords button[data-id="'+fxId+'"]').click();await page.waitForFunction(()=>!_ledgerBusy&&_ledgerPreview!==null);await confirm();
    await page.locator("#ledgerKind").selectOption("fx");await page.locator("#ledgerCurrency").selectOption("USD");assert.equal(await page.locator("#ledgerToCurrency").inputValue(),"TWD");await page.locator("#ledgerAmount").fill("10");await page.locator("#ledgerToAmount").fill("300");await page.locator("#ledgerToCurrency").selectOption("USD");await page.locator("#ledgerPreviewBtn").click();await page.waitForFunction(()=>!_ledgerBusy);assert.match(await page.locator("#ledgerStatus").innerText(),/須為不同/);await page.locator("#ledgerToCurrency").selectOption("TWD");await preview();await confirm();assert.equal(await page.evaluate(()=>Number(_ledgerData.balances.TWD.cash)),Number(before.TWD.cash)-300);assert.equal(await page.evaluate(()=>Number(_ledgerData.balances.USD.cash)),Number(before.USD.cash)+9.5);
    assert.match(await page.locator("#ledgerSummary").innerText(),/內部幣別轉換，非入出金/);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.ok(posts.every(url=>new URL(url).pathname.startsWith("/api/ledger/")));assert.deepEqual(errors,[]);await page.locator("#ledgerPanel").screenshot({path:path.join(out,`${width}-local.png`)});await context.close();
  }
});

test("ledger valuation preserves missing values, dates and revision guards without external refresh", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","ledger-valuation");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[],posts=[];page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(r.method()==="POST"&&!isPrivateSync(r.url()))posts.push(r.url())});
    let mode="partial",calls=0,release,captured=false;const gate=new Promise(resolve=>release=resolve);
    await page.goto(baseUrl+"/?view=holdings#ledger");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);const revision=await page.evaluate(()=>_ledgerData.revision);
    const data={status:"incomplete_snapshot",ledger_revision:revision,generated_at:"2026-10-28T08:00:00Z",priced_count:1,position_count:2,currencies:{TWD:{cash:"100",known_market_value:"50",unpriced_count:0,coverage_complete:true,estimated_assets:"150"},USD:{cash:"30",known_market_value:"0",unpriced_count:1,coverage_complete:false,estimated_assets:null}},positions:[{symbol:"2330.TW",currency:"TWD",quantity:"5",price:"10",market_value:"50",status:"usable_snapshot",source:{snapshot_id:12,source_url:"https://query1.finance.yahoo.com/v8/finance/chart/2330.TW?range=3mo&interval=1d&events=div%2Csplits",price_asof:"2026-10-28T07:59:00Z",fetched_at:"2026-10-28T08:00:00Z"}},{symbol:'NVDA<img src=x onerror=alert(1)>',currency:"USD",quantity:"1",price:null,market_value:null,status:"currency_missing_or_mismatch"}],note:"僅本機快照估計，不是績效。"};
    await page.route("**/api/ledger/valuation",async route=>{calls++;if(mode==="error")return route.fulfill({status:503,contentType:"application/json",body:'{"error":"source unavailable"}'});if(mode==="delay"){captured=true;await gate}return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({...data,ledger_revision:mode==="mismatch"?"different":revision})})});
    assert.equal(await page.locator("#ledgerValuationPanel").evaluate(el=>el.open),false);await page.locator("#ledgerValuationPanel > summary").click();assert.equal(calls,0);await page.locator("#ledgerValueRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerValueRun").disabled);assert.equal(calls,1);assert.match(await page.locator("#ledgerValueResult").innerText(),/已記帳資產快照估值 150/);assert.match(await page.locator("#ledgerValueResult").innerText(),/尚有 1 檔無法估值，未顯示完整資產估值/);assert.equal(await page.locator("#ledgerValueResult img").count(),0);
    await page.locator("#ledgerValueResult details").first().locator("summary").click();assert.match(await page.locator("#ledgerValueResult").innerText(),/報價.*2026/);assert.equal(await page.locator("#ledgerValueResult").getByRole("link",{name:"公開行情來源"}).count(),1);await page.locator("#ledgerValueResult details").last().locator("summary").click();assert.match(await page.locator("#ledgerValueResult").innerText(),/幣別缺漏／不符/);
    mode="mismatch";await page.locator("#ledgerValueRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerValueRun").disabled);assert.match(await page.locator("#ledgerValueStatus").innerText(),/帳本版本已變/);assert.equal(await page.locator("#ledgerValueResult").innerText(),"");
    mode="delay";await page.locator("#ledgerValueRun").click();while(!captured)await new Promise(resolve=>setTimeout(resolve,20));await page.locator("#ledgerLoad").click();await page.waitForFunction(()=>!_ledgerBusy);release();await page.waitForLoadState("networkidle");assert.equal(await page.locator("#ledgerValueResult").innerText(),"");assert.match(await page.locator("#ledgerValueStatus").innerText(),/需重新估值/);
    mode="error";await page.locator("#ledgerValueRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerValueRun").disabled);assert.match(await page.locator("#ledgerValueStatus").innerText(),/估值未完成/);assert.equal(await page.locator("#ledgerValueResult").innerText(),"");
    mode="partial";await page.locator("#ledgerValueRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerValueRun").disabled);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(posts,[]);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(errors,[]);await page.locator("#ledgerValuationPanel").screenshot({path:path.join(out,`${width}-fixture.png`)});await context.close();
  }
});

test("ledger history preserves gaps, cash flows and source revisions in calm mobile and desktop views", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","ledger-history");fs.mkdirSync(out,{recursive:true});
  for(const view of [320,390,1440].flatMap(width=>["light","dark"].map(colorScheme=>({width,colorScheme})))){
    const width=view.width,context=await browser.newContext({viewport:{width,height:960},colorScheme:view.colorScheme}),page=await context.newPage(),errors=[],posts=[];page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(r.method()==="POST"&&!isPrivateSync(r.url()))posts.push(r.url())});
    await page.goto(baseUrl+"/?view=holdings#ledger-history");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);const revision=await page.evaluate(()=>_ledgerData.revision);
    const actual=await(await page.request.get(baseUrl+"/api/ledger/history")).json();assert.equal(actual.ledger_revision,revision);assert.ok(actual.day_count<=90);assert.equal(actual.currency,"TWD");assert.equal(Object.hasOwn(actual,"return"),false);
    let mode="normal",calls=0,captured=false,release;const gate=new Promise(resolve=>release=resolve);
    const data={ledger_revision:revision,generated_at:"2026-10-28T08:00:00Z",status:"reconstructed_subset",currency:"TWD",priced_day_count:3,day_count:5,excluded_currencies:["USD"],note:'僅已記錄資產 <img src=x onerror=alert(1)>，不是報酬率。',symbol_statuses:{"2330.TW":"saved_daily_close"},sources:[{symbol:"2330.TW",snapshot_id:9,fetched_at:"2026-10-28T08:00:00Z",source_url:"https://query1.finance.yahoo.com/v8/finance/chart/2330.TW?range=3mo&interval=1d&events=div%2Csplits"}],days:[999,null,null,1219,1242].map((assets,i)=>({date:"2026-10-"+(23+i),assets:assets==null?null:String(assets),cash:"799",known_market_value:"200",net_external_flow:i===3?"200":"0",fx_in:"0",fx_out:"0",missing:assets==null?[{symbol:'2330.TW<img src=x onerror=alert(1)>',reason:"daily_close_missing"}]:[],opening_cash_unknown:false}))};
    data.period_flows={net_external_flow:"200",fx_in:"0",fx_out:"100"};data.days[3].activity_counts={deposit:1};data.action_review={rows:[{date:"2026-10-26",symbol:"2330.TW",status:"ratio_conflict",source_new:"2",source_old:"1",ledger_new:"4",ledger_old:"1",snapshot_id:9,fetched_at:"2026-10-28T08:00:00Z",source_url:data.sources[0].source_url},{date:"2026-10-27",symbol:'2317.TW<img src=x onerror=alert(1)>',status:"ledger_only_coverage_unknown",source_new:null,source_old:null,ledger_new:"2",ledger_old:"1",source_url:"javascript:alert(1)"}],truncated:true,note:'只核對參考 <img src=x onerror=alert(1)>，不改股數。'};
    data.days[0].price_checks=[{symbol:"2330.TW",status:"official_close_mismatch",yahoo_close:"100",official_close:"101",snapshot_id:19}];data.price_crosscheck={counts:{matched_published_precision:1,official_close_mismatch:1,not_loaded:3},annotations:[{symbol:'0050.TW<img src=x onerror=alert(1)>',date:"2026-10-26",annotation:"**",snapshot_id:20}],sources:[{symbol:"2330.TW",month:"2026-10",snapshot_id:19,fetched_at:"2026-10-28T08:00:00Z",status:"saved_official_month",source_url:"https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date=20261001&stockNo=2330"}],note:"相符不代表公司行動或績效已驗證。"};
    await page.route("**/api/ledger/history",async route=>{calls++;if(mode==="error")return route.fulfill({status:503,contentType:"application/json",body:'{"error":"source unavailable"}'});if(mode==="delay"){captured=true;await gate}return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({...data,ledger_revision:mode==="mismatch"?"changed":revision})})});
    assert.equal(await page.locator("#ledgerHistoryPanel").evaluate(el=>el.open),true);assert.equal(calls,0);await page.locator("#ledgerHistoryRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerHistoryRun").disabled);
    assert.match(await page.locator("#ledgerHistoryResult").innerText(),/可估 3／5 天/);assert.equal(await page.locator("#ledgerHistoryResult svg polyline").count(),2);assert.equal(await page.locator("#ledgerHistoryResult svg circle").count(),3);assert.match(await page.locator("#ledgerHistoryResult svg").getAttribute("aria-label"),/缺值日期斷線/);
    assert.match(await page.locator("#ledgerHistoryResult").innerText(),/範圍內淨入出金 200/);await page.locator("#ledgerHistoryResult details").first().locator(":scope > summary").click();assert.match(await page.locator("#ledgerHistoryResult").innerText(),/當日淨入出金 200/);assert.match(await page.locator("#ledgerHistoryResult").innerText(),/缺同一天收盤價/);assert.match(await page.locator("#ledgerHistoryResult").innerText(),/入金 1 筆/);await page.locator("#ledgerHistoryResult summary").filter({hasText:/^來源快照與覆蓋限制$/}).click();
    await page.locator("#ledgerPriceCrosscheck > summary").click();assert.match(await page.locator("#ledgerPriceCrosscheck").innerText(),/官方與Yahoo收盤價不同/);assert.match(await page.locator("#ledgerPriceCrosscheck").innerText(),/官方註記/);await page.locator("#ledgerHistoryResult summary").filter({hasText:/^當日價格核對$/}).click();assert.match(await page.locator("#ledgerHistoryResult").innerText(),/Yahoo 100／官方 101/);
    assert.equal(await page.locator("#ledgerActionReview").evaluate(el=>el.open),false);await page.locator("#ledgerActionReview > summary").focus();await page.keyboard.press("Enter");assert.match(await page.locator("#ledgerActionReview").innerText(),/同日比率不同/);assert.match(await page.locator("#ledgerActionReview").innerText(),/來源覆蓋未知/);assert.match(await page.locator("#ledgerActionReview").innerText(),/清單不完整/);assert.equal(await page.locator("#ledgerActionReview button").count(),0);assert.equal(await page.locator("#ledgerHistoryResult img").count(),0);assert.equal(await page.locator("#ledgerHistoryResult a").count(),3);assert.equal(await page.locator('#ledgerHistoryResult a[href^="javascript:"]').count(),0);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));await page.locator("#ledgerHistoryPanel").screenshot({path:path.join(out,`${width}-${view.colorScheme}-fixture.png`)});
    mode="mismatch";await page.locator("#ledgerHistoryRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerHistoryRun").disabled);assert.match(await page.locator("#ledgerHistoryStatus").innerText(),/帳本版本已變/);assert.equal(await page.locator("#ledgerHistoryResult").innerText(),"");
    mode="delay";await page.locator("#ledgerHistoryRun").click();while(!captured)await new Promise(resolve=>setTimeout(resolve,20));await page.locator("#ledgerLoad").click();await page.waitForFunction(()=>!_ledgerBusy);release();await page.waitForLoadState("networkidle");assert.equal(await page.locator("#ledgerHistoryResult").innerText(),"");
    mode="error";await page.locator("#ledgerHistoryRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerHistoryRun").disabled);assert.match(await page.locator("#ledgerHistoryStatus").innerText(),/歷史重建未完成/);assert.equal(await page.locator("#ledgerHistoryResult").innerText(),"");
    assert.deepEqual(posts,[]);assert.deepEqual(errors,[]);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);await context.close();
  }
});

test("official monthly price updates are opt-in, public-only and invalidate old historical curves", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","official-price-ui");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[],writes=[];page.on("pageerror",e=>errors.push(e.message));let reads=0,posts=0,mode="ok",body;
    page.on("request",r=>{if(r.method()==="POST"&&!isPrivateSync(r.url()))writes.push(new URL(r.url()).pathname)});
    const data={symbol:"2330.TW",month:"2026-10",status:"saved_official_month",snapshot_id:12,fetched_at:"2026-10-31T00:00:00Z",source_url:"https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date=20261001&stockNo=2330",rows:[{date:"2026-10-29",close:"2415.00",annotation:""},{date:"2026-10-30",close:"2370.00",annotation:'** <img src=x onerror=alert(1)>'}]};
    await page.route(url=>url.pathname==="/api/research/official-price",route=>{reads++;return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(data)})});
    await page.route("**/api/research/official-price/update",route=>{posts++;body=route.request().postDataJSON();return route.fulfill({status:mode==="error"?502:200,contentType:"application/json",body:JSON.stringify(mode==="error"?{error:"source unavailable"}:{...data,symbol:mode==="wrong"?"2317.TW":data.symbol,refresh_status:"updated"})})});
    await page.goto(baseUrl+"/?view=holdings#ledger-history");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);assert.equal(await page.locator("#officialPricePanel").evaluate(el=>el.open),false);await page.locator("#officialPricePanel > summary").focus();await page.keyboard.press("Enter");assert.equal(reads,0);assert.equal(posts,0);
    await page.locator("#officialPriceSymbol").fill("2330.TW");await page.locator("#officialPriceMonth").fill("2026-10");assert.equal(await page.locator("#officialPriceUpdate").isDisabled(),true);await page.locator("#officialPriceRead").click();await page.waitForFunction(()=>!_officialPriceBusy);assert.equal(reads,1);assert.equal(posts,0);assert.match(await page.locator("#officialPriceStatus").innerText(),/未對外查詢/);
    await page.locator("#officialPriceResult summary").click();assert.match(await page.locator("#officialPriceResult").innerText(),/2370.00/);assert.equal(await page.locator("#officialPriceResult img").count(),0);
    await page.evaluate(()=>document.querySelector("#ledgerHistoryResult").innerHTML="<p>OLD CURVE</p>");await page.locator("#officialPriceConsent").check();await page.locator("#officialPriceUpdate").click();await page.waitForFunction(()=>!_officialPriceBusy);assert.deepEqual(body,{symbol:"2330.TW",month:"2026-10",consent_public_symbol:true});assert.equal(await page.locator("#ledgerHistoryResult").innerText(),"");assert.equal(await page.locator("#officialPriceConsent").isChecked(),false);assert.equal(await page.locator("#officialPriceUpdate").isDisabled(),true);
    mode="error";await page.locator("#officialPriceConsent").check();await page.locator("#officialPriceUpdate").click();await page.waitForFunction(()=>!_officialPriceBusy);assert.match(await page.locator("#officialPriceStatus").innerText(),/保留既有快照/);assert.equal(await page.locator("#officialPriceResult").innerText(),"");
    mode="wrong";await page.locator("#officialPriceConsent").check();await page.locator("#officialPriceUpdate").click();await page.waitForFunction(()=>!_officialPriceBusy);assert.match(await page.locator("#officialPriceStatus").innerText(),/代號／月份不符/);
    await page.locator("#officialPriceConsent").check();await page.locator("#officialPriceMonth").fill("2026-09");assert.equal(await page.locator("#officialPriceConsent").isChecked(),false);await page.locator("#officialPriceSymbol").fill("3680.TWO");assert.equal(await page.locator("#officialPriceRead").isDisabled(),true);
    assert.ok(writes.every(p=>p==="/api/research/official-price/update"));assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);await page.locator("#officialPricePanel").screenshot({path:path.join(out,`${width}-fixture.png`)});await context.close();
  }
});

test("ledger public quotes require per-batch consent and never send quantities or costs", async () => {
  const context=await browser.newContext({viewport:{width:390,height:960}}),page=await context.newPage(),errors=[];page.on("pageerror",e=>errors.push(e.message));let calls=0,body,changed=false;
  await page.route("**/api/ledger",r=>r.fulfill({status:200,contentType:"application/json",body:JSON.stringify({revision:"a".repeat(64),record_count:18,active_count:18,records:[],balances:{},note:"PRIVATE_NOTE",positions:Array.from({length:18},(_,i)=>({symbol:"TEST"+i,currency:"USD",quantity:"999",cost_basis:"777",average_cost:"0.777"}))})}));
  await page.route("**/api/ledger/market-refresh",r=>{calls++;body=r.request().postDataJSON();return r.fulfill({status:200,contentType:"application/json",body:JSON.stringify({ledger_revision:"a".repeat(64),ledger_changed:changed,status:"partial_or_failed",results:[{symbol:"TEST8",status:"updated"},{symbol:"TEST9",status:"failed_kept_snapshot"}]})})});
  await page.goto(baseUrl+"/?view=holdings#ledger");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);await page.locator("#ledgerValuationPanel > summary").click();await page.locator("#ledgerMarketPanel > summary").click();assert.equal(calls,0);assert.ok(await page.locator("#ledgerMarketRun").isDisabled());assert.equal(await page.locator("#ledgerMarketBatch option").count(),3);
  await page.locator("#ledgerMarketConsent").check();await page.locator("#ledgerMarketBatch").selectOption("8");assert.equal(await page.locator("#ledgerMarketConsent").isChecked(),false);assert.match(await page.locator("#ledgerMarketSymbols").innerText(),/TEST8.*TEST15/);assert.doesNotMatch(await page.locator("#ledgerMarketSymbols").innerText(),/999|777|PRIVATE/);
  await page.locator("#ledgerMarketConsent").check();await page.locator("#ledgerMarketRun").click();await page.waitForFunction(()=>!_ledgerMarketBusy);assert.deepEqual(body,{revision:"a".repeat(64),offset:8,consent_public_symbols:true});assert.equal(await page.locator("#ledgerMarketConsent").isChecked(),false);assert.match(await page.locator("#ledgerMarketStatus").innerText(),/失敗.*保留舊快照/);assert.equal(calls,1);
  changed=true;await page.locator("#ledgerMarketConsent").check();await page.locator("#ledgerMarketRun").click();await page.waitForFunction(()=>!_ledgerMarketBusy);assert.match(await page.locator("#ledgerMarketStatus").innerText(),/帳本已變更/);assert.equal(calls,2);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);await context.close();
});

test("TradingView iframe is opt-in, cross-origin and cleared on symbol or workspace changes", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","tradingview");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960},colorScheme:width===390?"dark":"light"}),page=await context.newPage(),external=[],errors=[];page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(new URL(r.url()).origin!==baseUrl)external.push(r.url())});
    await page.route("https://www.tradingview-widget.com/**",r=>r.fulfill({status:200,contentType:"text/html",body:'<html><body>TradingView fixture</body></html>'}));await page.goto(baseUrl+"/?view=analysis#tradingview");assert.equal(await page.locator("#tab-analysis").isVisible(),true);assert.equal(await page.locator("#tvChartPanel").evaluate(el=>el.open),true);await page.locator("#researchSymbolInput").fill("2330.TW");assert.equal(external.length,0);assert.ok(await page.locator("#tvLoad").isDisabled());assert.match(await page.locator("#tvTarget").innerText(),/TWSE:2330/);
    await page.locator("#tvConsent").check();await page.locator("#tvLoad").click();await page.locator("#tvFrame").waitFor();const src=await page.locator("#tvFrame").getAttribute("src"),config=JSON.parse(decodeURIComponent(new URL(src).hash.slice(1)));assert.equal(config.symbol,"TWSE:2330");assert.equal(config.allow_symbol_change,false);assert.equal(config.theme,width===390?"dark":"light");assert.deepEqual(Object.keys(config).sort(),["autosize","symbol","interval","timezone","theme","style","locale","allow_symbol_change","calendar","support_host"].sort());assert.equal(await page.locator("#tvFrame").getAttribute("referrerpolicy"),"no-referrer");assert.doesNotMatch(src,/qty|cost|holdings|PRIVATE|page-uri/);
    const frame=await page.locator("#tvFrame").contentFrame();await frame.locator("body").waitFor();assert.equal(await frame.locator("body").evaluate(()=>{try{return !!window.parent.document.body}catch{return false}}),false);
    await page.locator("#researchSymbolInput").fill("3680.TWO");assert.equal(await page.locator("#tvFrame").count(),0);assert.equal(await page.locator("#tvConsent").isChecked(),false);assert.match(await page.locator("#tvTarget").innerText(),/TPEX:3680/);
    await page.locator("#researchSymbolInput").fill("NVDA");assert.ok(await page.locator("#tvLoad").isDisabled());await page.locator("#tvMarket").selectOption("NASDAQ");await page.locator("#tvConsent").check();await page.locator("#tvLoad").click();await page.locator("#tvFrame").waitFor();assert.match(await page.locator("#tvExternal").getAttribute("href"),/NASDAQ%3ANVDA/);
    await page.getByRole("tab",{name:"總覽",exact:true}).click();assert.equal(await page.locator("#tvFrame").count(),0);await page.getByRole("tab",{name:"個股研究",exact:true}).click();await page.locator("#researchSymbolInput").fill('javascript:alert(1)');assert.ok(await page.locator("#tvLoad").isDisabled());assert.equal(await page.locator("#tvFrame").count(),0);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(errors,[]);await page.locator("#tvChartPanel").screenshot({path:path.join(out,`${width}-fixture.png`)});await context.close();
  }
});

test("price experiment requires acknowledgment, pins results and exports blocked or completed evidence", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true,acceptDownloads:true});const page=await context.newPage();const errors=[];page.on("pageerror",error=>errors.push(error.message));let posts=0;const runs=new Map();const goodId="1".repeat(64),badId="2".repeat(64);
  await page.route("**/api/research/price-experiment",route=>{posts++;const body=route.request().postDataJSON(),blocked=body.symbol==="0050.TW",id=blocked?badId:goodId,settings=Object.fromEntries(Object.entries(body.settings).sort());assert.equal(body.acknowledge_price_only,true);assert.equal(body.holdings,undefined);
    const run={run_id:id,symbol:body.symbol,range:body.range,settings,created_at:"2026-10-23T01:00:00Z",source:{snapshot_id:5,fetched_at:"2026-10-22T08:00:00Z",source_url:"https://query1.finance.yahoo.com/v8/finance/chart/2330.TW"},quality:{source_bar_count:60,confirmed_bar_count:60,valid_confirmed_bar_count:60,invalid_confirmed_bar_count:0,unconfirmed_excluded_count:0},inputs:{bars:[{timestamp:1700000000,close:100}]},report:{status:blocked?"blocked":"completed_experiment",version:"test-price-v1",blockers:blocked?["official_corporate_action_missing_source_event"]:[],summary:blocked?null:{price_strategy_return_pct:2,close_to_close_max_drawdown_pct:-1,initial_capital_twd:100000,ending_equity_twd:102000,ending_cash_twd:2000,ending_shares:1000,fill_count:1,start_date:"2026-07-01",end_date:"2026-10-22"},fills:blocked?[]:[{date:"2026-07-02",side:"buy",signal_timestamp:1700000000,shares:1000,assumed_price:100,commission:100,sell_tax:0,cash_delta:-100100,cash_after:2000}],nav:blocked?[]:[{date:"2026-07-01",equity:100000},{date:"2026-10-22",equity:102000}],benchmark:{price_return_pct:null,reason:"benchmark_source_unavailable"},warnings:["價格策略非含息，不是完整回測"]}};runs.set(id,run);return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(run)});});
  await page.route("**/api/research/price-experiments/**",route=>{const parts=new URL(route.request().url()).pathname.split("/"),id=parts[4];return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(runs.get(id))});});
  await page.goto(baseUrl);await page.getByRole("tab",{name:"股票池",exact:true}).click();assert.equal(await page.locator("#priceExperimentPanel").evaluate(el=>el.open),false);await page.locator("#priceExperimentPanel > summary").click();await page.locator("#priceExperimentRun").click();assert.equal(posts,0);assert.match(await page.locator("#priceExperimentStatus").innerText(),/先勾選/);
  await page.locator("#priceExperimentAck").check();await page.locator("#priceExperimentRun").click();await page.waitForFunction(()=>!document.querySelector("#priceExperimentRun").disabled);assert.match(await page.locator("#priceExperimentStatus").innerText(),/價格實驗完成.*非完整/);await page.waitForFunction(()=>document.querySelector("#priceNav").width>0);assert.equal(posts,1);await page.locator("#priceCommission").fill("11");assert.match(await page.locator("#priceExperimentStatus").innerText(),/仍為上次固定實驗/);
  await page.reload();await page.getByRole("tab",{name:"股票池",exact:true}).click();await page.locator("#priceExperimentPanel > summary").click();await page.locator("#priceExperimentRestore").click();await page.waitForFunction(()=>!document.querySelector("#priceExperimentRestore").disabled);assert.equal(posts,1);assert.equal(await page.locator("#priceCommission").inputValue(),"10");assert.match(await page.locator("#priceExperimentMeta").innerText(),/111111111111/);
  const downloadEvent=page.waitForEvent("download");await page.locator("#priceExperimentExport").click();const download=await downloadEvent,exported=JSON.parse(require("node:fs").readFileSync(await download.path(),"utf8"));assert.equal(exported.run_id,goodId);assert.equal(exported.inputs.bars[0].close,100);await page.waitForFunction(()=>!document.querySelector("#priceExperimentExport").disabled);
  await page.locator("#priceExperimentSymbol").fill("0050.TW");await page.locator("#priceExperimentRange").selectOption("2y");await page.locator("#priceExperimentAck").check();await page.locator("#priceExperimentRun").click();await page.waitForFunction(()=>!document.querySelector("#priceExperimentRun").disabled);assert.match(await page.locator("#priceExperimentStatus").innerText(),/已阻擋.*官方分割/);assert.equal(await page.locator("#priceNavWrap").isVisible(),false);assert.match(await page.locator("#priceExperimentResult").innerText(),/沒有策略報酬/);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(errors,[]);await context.close();
});

test("daily brief restores fixed evidence, preserves zero, links research and handles empty/failure", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});const page=await context.newPage();const errors=[];page.on("pageerror",error=>errors.push(error.message));
  const id="e".repeat(64);let posts=0,fail=false,empty=false;
  const source={snapshot_id:42,source_url:"https://openapi.twse.com.tw/v1/opendata/t187ap03_L",source_reported_date:"2026-09-30",fetched_at:"2026-10-01T01:00:00Z"};
  const items=Array.from({length:8},(_,i)=>({symbol:(2330+i)+".TW",name:i===0?"<img src=x onerror=alert(1)>":"研究公司"+i,market:"TWSE",family:"ci",family_label:"一般業",metrics:{yoy_pct:0,eps:null,pe:null,liabilities_assets_pct:0},dates:{revenue_period:"2026-09",income_period_end:"2026-06-30",balance_period_end:"2026-06-30",valuation_date:"2026-09-30"},checks:[{metric:"yoy_pct",operator:"gte",threshold:0,value:0,status:"passed"}],reasons:[],source_refs:{universe:"TWSE:universe"}}));
  function payload(criteria={family:"ci",min_yoy:0,sort:"symbol"}){return{run_id:id,created_at:"2026-10-01T01:00:00Z",criteria,view:"accepted",offset:0,items:empty?[]:items,accepted_total:empty?0:8,rejected_total:empty?8:0,universe_total:8,reason_labels:{},exclusions:{},sources:{"TWSE:universe":source},method:"固定條件"};}
  await context.addInitScript(value=>localStorage.setItem("SM_LAST_SCREEN_RUN",value),id);
  await page.route("**/api/research/screens/**",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(payload())}));
  await page.route("**/api/research/screens",route=>{posts++;return route.fulfill({status:fail?503:200,contentType:"application/json",body:JSON.stringify(fail?{error:"測試斷線"}:payload(route.request().postDataJSON()))});});
  await page.goto(baseUrl);await page.locator("#dailyBriefCards article").first().waitFor();assert.equal(posts,0);assert.equal(await page.locator("#dailyBriefCards article").count(),6);
  assert.match(await page.locator("#dailyBriefMeta").innerText(),/首次建立.*2026/);assert.match(await page.locator("#dailyBriefStatus").innerText(),/非今日即時推薦/);
  assert.equal(await page.locator("#dailyBriefCards article:visible").count(),3);await page.locator("#dailyBriefMore").click();assert.equal(await page.locator("#dailyBriefCards article:visible").count(),6);await page.locator("#dailyBriefMore").click();assert.equal(await page.locator("#dailyBriefCards article:visible").count(),3);
  const first=page.locator("#dailyBriefCards article").first();assert.match(await first.innerText(),/營收年增 0.00%.*累計 EPS 缺資料/);await first.getByText("完整指標、日期與待查風險",{exact:true}).click();assert.match(await first.innerText(),/本益比缺資料/);assert.equal(await first.locator("img").count(),0);
  await first.getByText("查看這檔的來源與分數依據",{exact:true}).click();assert.equal(await first.getByRole("link",{name:"官方來源"}).getAttribute("href"),source.source_url);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
  require("node:fs").mkdirSync(path.join(projectRoot,"test-results"),{recursive:true});await page.screenshot({path:path.join(projectRoot,"test-results","daily-brief-mobile.png"),fullPage:false});
  await first.getByRole("button",{name:"研究摘要查看 2330.TW K 線"}).click();assert.equal(await page.locator("#tab-analysis").isVisible(),true);assert.equal(await page.locator("#researchSymbolInput").inputValue(),"2330.TW");
  await page.getByRole("tab",{name:"總覽",exact:true}).click();fail=true;await page.locator("#dailyBriefBuild").click();await page.waitForFunction(()=>!document.querySelector("#dailyBriefBuild").disabled);assert.match(await page.locator("#dailyBriefStatus").innerText(),/建立失敗.*舊快照/);assert.equal(await page.locator("#dailyBriefCards article").count(),6);
  fail=false;empty=true;await page.locator("#dailyBriefBuild").click();await page.waitForFunction(()=>!document.querySelector("#dailyBriefBuild").disabled);assert.match(await page.locator("#dailyBriefStatus").innerText(),/沒有符合公司/);assert.equal(await page.locator("#dailyBriefCards article").count(),0);assert.equal(posts,2);
  assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(errors,[]);await context.close();
});

test("a delayed saved brief cannot overwrite a newly built empty result", async () => {
  const context=await browser.newContext();const page=await context.newPage();const id="f".repeat(64);let release;
  const gate=new Promise(resolve=>{release=resolve});
  const base={run_id:id,created_at:"2026-10-01T00:00:00Z",criteria:{family:"ci",sort:"symbol"},view:"accepted",offset:0,items:[],accepted_total:0,rejected_total:1,universe_total:1,reason_labels:{},exclusions:{},sources:{},method:"測試固定條件"};
  await context.addInitScript(value=>localStorage.setItem("SM_LAST_SCREEN_RUN",value),id);
  await page.route("**/api/research/screens/**",async route=>{await gate;await route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({...base,accepted_total:999})});});
  await page.route("**/api/research/screens",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(base)}));
  await page.goto(baseUrl);await page.locator("#dailyBriefBuild").click();await page.waitForFunction(()=>!document.querySelector("#dailyBriefBuild").disabled);assert.match(await page.locator("#dailyBriefMeta").innerText(),/符合 0/);
  const response=page.waitForResponse(r=>r.url().includes("limit=6"));release();await response;await page.waitForLoadState("networkidle");assert.match(await page.locator("#dailyBriefMeta").innerText(),/符合 0/);await context.close();
});

test("daily research journey pins reasons and dates, returns focus, and clears context on another symbol", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","daily-journey");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[],posts=[];page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(r.method()==="POST"&&!isPrivateSync(r.url()))posts.push(r.url())});
    const id="a".repeat(64),source={snapshot_id:42,source_url:"https://openapi.twse.com.tw/v1/opendata/t187ap03_L",source_reported_date:"2026-09-30",fetched_at:"2026-10-01T01:00:00Z"};
    const data={run_id:id,created_at:"2026-10-01T01:00:00Z",criteria:{family:"ci",min_yoy:0,sort:"symbol"},view:"accepted",offset:0,universe_total:6,accepted_total:6,rejected_total:0,sources:{official:source},items:Array.from({length:6},(_,i)=>({symbol:(2330+i)+".TW",name:i===4?'<img src=x onerror=alert(1)>':"研究公司"+i,metrics:{pe:null,liabilities_assets_pct:0},dates:{revenue_period:"2026-09",income_period_end:"2026-06-30",balance_period_end:null,valuation_date:"2026-09-30"},checks:[{metric:"yoy_pct",operator:"gte",value:0,threshold:0,status:"passed"}],source_refs:{universe:"official"}}))};
    await context.addInitScript(value=>localStorage.setItem("SM_LAST_SCREEN_RUN",value),id);
    await page.route("**/api/research/screens/**",r=>r.fulfill({status:200,contentType:"application/json",body:JSON.stringify(data)}));
    await page.route("**/api/chart?**",r=>r.fulfill({status:503,contentType:"application/json",body:'{"error":"offline journey"}'}));
    await page.goto(baseUrl+"/?view=home#daily-brief");await page.locator("#dailyBriefCards article").first().waitFor();assert.equal(await page.locator("#dailyResearchContext").isVisible(),false);
    await page.locator("#dailyBriefMore").click();const button=page.locator("#dailyBriefCards article").nth(4).locator("button[data-symbol]");await button.click();
    const panel=page.locator("#dailyResearchContext");assert.equal(await panel.isVisible(),true);assert.match(await panel.innerText(),/2334.TW/);assert.match(await panel.innerText(),/0.00 ≥ 0/);assert.match(await panel.innerText(),/本益比缺資料/);assert.match(await panel.innerText(),/部分資料期間缺漏/);assert.match(await panel.innerText(),/不是同一版本/);assert.doesNotMatch(await panel.innerText(),/負債占資產缺資料/);
    await panel.locator("summary").click();assert.match(await panel.innerText(),/營收 2026-09/);assert.equal(await panel.getByRole("link",{name:"官方來源"}).getAttribute("href"),source.source_url);assert.equal(await panel.locator("img").count(),0);
    await page.waitForFunction(()=>!document.querySelector("#analysisBtn").disabled);assert.match(await page.locator("#researchMeta").innerText(),/offline journey/);assert.equal(await panel.isVisible(),true);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));await page.screenshot({path:path.join(out,`${width}-research.png`),fullPage:false});
    await panel.getByRole("button",{name:"返回研究清單",exact:true}).click();await page.waitForFunction(()=>document.activeElement?.dataset.symbol==="2334.TW");assert.equal(await page.locator("#tab-dashboard").isVisible(),true);assert.equal(await page.locator("#dailyBriefMore").getAttribute("aria-expanded"),"true");
    await button.click();await page.evaluate(d=>renderDailyBrief({...d,run_id:"b".repeat(64),items:d.items.slice(0,1)}),data);assert.match(await panel.innerText(),/aaaaaaaaaaaa/);
    await panel.getByRole("button",{name:"返回研究清單",exact:true}).click();assert.match(await page.locator("#dailyBriefStatus").innerText(),/清單已更新/);assert.match(await page.locator("#dailyBriefMeta").innerText(),/bbbbbbbbbbbb/);
    await page.getByRole("tab",{name:"個股研究",exact:true}).click();await page.locator("#researchSymbolInput").fill("2317.TW");assert.equal(await panel.isVisible(),false);await page.waitForFunction(()=>!document.querySelector("#analysisBtn").disabled);await page.locator("#analysisBtn").click();await page.waitForFunction(()=>!document.querySelector("#analysisBtn").disabled);assert.equal(await page.evaluate(()=>_dailyResearchContext),null);
    assert.deepEqual(posts,[]);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(errors,[]);await context.close();
  }
});

test("integrated official research, evidence-grounded chat and readiness keep provenance", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});const page=await context.newPage();const errors=[];page.on("pageerror",e=>errors.push(e.message));let institutionalPosts=0,prompt;
  const source={snapshot_id:71,source_url:"https://www.twse.com.tw/rwd/zh/fund/T86",dataset_url:"https://data.gov.tw/en/datasets/18415",license_url:"https://data.gov.tw/license",source_reported_date:"2026-10-22",fetched_at:"2026-10-23T01:00:00Z"};
  await page.route("**/api/chart?**",route=>{const close=Array.from({length:230},(_,i)=>100+i/10),timestamp=close.map((_,i)=>1700000000+i*86400);return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({chart:{result:[{timestamp,meta:{exchangeTimezoneName:"Asia/Taipei"},indicators:{quote:[{close,open:close,high:close,low:close,volume:close.map(()=>1000)}]}}]}})});});
  await page.route("**/api/research/institutional?**",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({symbol:"2330.TW",ready:true,unit:"shares",labels:{trust:"投信",dealer:"自營商",total:"總計"},current:{reported_date:"2026-10-22",values:{trust:0,dealer:null,total:-1234},source}})}));
  await page.route("**/api/research/institutional/update",route=>{institutionalPosts++;assert.equal(route.request().postDataJSON().requested_date,"2026-10-22");return route.fulfill({status:503,contentType:"application/json",body:JSON.stringify({error:"來源斷線"})});});
  await page.route("**/api/research/announcements?**",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({symbol:"2330.TW",status:"available",total:1,source,note:"最近觀測每日公告，不是完整新聞",items:[{title:"<img src=x onerror=alert(1)>",statement_at:"2026-10-22T14:00:00+08:00",fact_date:"2026-10-21",excerpt:"公司說法待核對"}]})}));
  await page.route("**/api/agent/ask",route=>{prompt=route.request().postData();return route.fulfill({status:200,contentType:"application/json",body:'{"id":"t"}'});});
  await page.route("**/api/agent/runs/t",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({status:"done",steps:[],result:{claims:[{kind:"risk",text:"尚需核對反面證據",evidence:["E1"]}],sources:[{id:"E1",source:"證交所",url:"https://www.twse.com.tw/",as_of:"2026-10-22",preview:""}],removed:[],gaps:[],drafts:[]}})}));
  await page.route("**/api/research/backtest-readiness",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({summary:"尚不能回測",generated_at:"2026-10-23T01:00:00Z",checks:[{label:"歷史股票池",status:"missing",detail:"缺少下市股"}]})}));
  await page.goto(baseUrl);await page.getByRole("tab",{name:"個股研究",exact:true}).click();await page.locator("#researchSymbolInput").fill("2330.TW");await page.locator("#analysisBtn").click();await page.waitForFunction(()=>_lastAnalysis&&_institutionalData&&_announcementData);
  await page.getByText("法人籌碼 · 官方買賣超",{exact:true}).click();assert.match(await page.locator("#institutionalResult").innerText(),/投信：0 張.*自營商：缺資料.*總計：-1.2 張/);await page.locator("#institutionalDate").fill("2026-10-22");await page.locator("#institutionalUpdate").click();await page.waitForFunction(()=>!document.querySelector("#institutionalUpdate").disabled);assert.equal(institutionalPosts,1);assert.match(await page.locator("#institutionalStatus").innerText(),/更新失敗.*上次成功快照/);
  await page.getByText("消息與輿情 · 先核對官方公告",{exact:true}).click();assert.equal(await page.locator("#announcementResult img").count(),0);assert.equal(await page.getByRole("link",{name:"開放資料授權"}).getAttribute("href"),source.license_url);
  await page.getByRole("tab",{name:"AI 顧問",exact:true}).click();await page.locator("#advisorInput").fill("為何入選？有什麼反面證據？");await page.locator("#advisorSend").click();await page.waitForFunction(()=>!document.querySelector("#advisorSend").disabled);assert.match(prompt,/反面證據/);assert.match(await page.locator("#advisorChat .claim").innerText(),/尚需核對反面證據[\s\S]*證交所 · 2026-10-22/);assert.doesNotMatch(prompt,/"cost"|"qty"|"quantity"/);
  await page.getByRole("tab",{name:"股票池",exact:true}).click();await page.getByText("完整財報選股回測 · 資料準備度（尚不可產生績效）",{exact:true}).click();await page.getByRole("button",{name:"檢查回測準備度"}).click();await page.waitForFunction(()=>document.querySelector("#backtestReadiness").textContent.includes("缺少下市股"));assert.match(await page.locator("#backtestReadiness").innerText(),/尚不能回測/);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);await context.close();
});

test("late source updates cannot clear a newer symbol and edited symbols require loading", async () => {
  const context=await browser.newContext();const page=await context.newPage();let updates=0;await page.route("**/api/research/*/update",route=>{updates++;return route.fulfill({status:200,contentType:"application/json",body:'{}'});});
  await page.goto(baseUrl);await page.getByRole("tab",{name:"個股研究",exact:true}).click();
  await page.evaluate(async()=>{_researchRequestId=2;_workbenchSymbol="2317.TW";_institutionalData={symbol:"2317.TW"};_announcementData={symbol:"2317.TW"};document.querySelector("#institutionalResult").textContent="new symbol institutional";document.querySelector("#announcementResult").textContent="new symbol announcement";await loadInstitutional("2330.TW",1);await loadAnnouncements("2330.TW",1);});
  assert.equal(await page.locator("#institutionalResult").textContent(),"new symbol institutional");assert.equal(await page.locator("#announcementResult").textContent(),"new symbol announcement");assert.equal(await page.evaluate(()=>_institutionalData.symbol),"2317.TW");
  await page.locator("#researchSymbolInput").fill("2330.TW");await page.getByText("法人籌碼 · 官方買賣超",{exact:true}).click();await page.locator("#institutionalUpdate").click();await page.getByText("消息與輿情 · 先核對官方公告",{exact:true}).click();await page.locator("#announcementUpdate").click();assert.equal(updates,0);assert.match(await page.locator("#institutionalStatus").innerText(),/先按載入圖表/);assert.match(await page.locator("#announcementStatus").innerText(),/先按載入圖表/);await context.close();
});

test("risk check uses saved holdings only and separates historical metrics from portfolio performance", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});const page=await context.newPage();const errors=[];let requestBody;page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/api/research/portfolio-risk",route=>{requestBody=route.request().postDataJSON();return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({valuation_complete:false,known_market_value_subtotal_twd:100,total_market_value_twd:null,largest_position_pct:null,positions:[{symbol:"2330.TW",weight_pct:null,industry:null,issues:["missing_or_invalid_fx"]}],industry_concentration:[],history:[],correlations:[],limitations:["不是持股實際績效"]})});});
  await page.goto(baseUrl);await page.getByRole("tab",{name:"持股",exact:true}).click();await page.locator("#sqty_0").fill("999999");await page.locator("#riskRun").click();await page.waitForFunction(()=>!document.querySelector("#riskRun").disabled);assert.notEqual(requestBody.holdings[0].quantity,999999);assert.equal(requestBody.holdings[0].cost,undefined);assert.deepEqual(requestBody.histories,{});assert.match(await page.locator("#riskStatus").innerText(),/估值資料不完整/);assert.match(await page.locator("#riskResult").innerText(),/完整總值 缺資料.*最大單檔權重 缺資料/);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);await context.close();
});

test("primary entries, including the agent, expose tools only in their workspace", async () => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true });
  const page = await context.newPage();
  const errors = [];page.on("pageerror", error => errors.push(error.message));
  await page.goto(baseUrl);
  assert.equal(await page.getByRole("tab").count(), 5);
  await page.getByRole("tab", {name:"總覽",exact:true}).focus();
  await page.keyboard.press("ArrowLeft");
  await page.locator("#tab-settings").waitFor({state:"visible"});
  assert.equal(await page.getByRole("tab").count(), 8);
  await page.getByRole("tab", {name:"股利",exact:true}).click();
  assert.equal(await page.locator("#tab-dividends").isVisible(), true);
  assert.equal(await page.locator('[data-tab="settings"]').getAttribute("aria-selected"), "false");
  assert.equal(await page.locator('[data-tab="settings"]').evaluate(el => el.classList.contains("group-active")), true);
  await page.getByRole("tab", {name:"個股研究",exact:true}).click();
  assert.equal(await page.getByRole("tab").count(), 5);
  await page.getByRole("tab", {name:"AI 顧問",exact:true}).click();
  assert.equal(await page.locator("#tab-advisor").isVisible(), true);
  await page.getByRole("tab", {name:"總覽",exact:true}).click();
  assert.equal(await page.getByRole("tab").count(), 5);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2));
  assert.deepEqual(errors, []);
  await context.close();
});

test("desktop tabs, charts, holding validation, import preview and manual refresh", async () => {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await context.newPage();
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await page.goto(baseUrl);
  await page.getByRole("tab", { name: "持股", exact: true }).click();
  await page.getByRole("tab", { name: "圖表" }).click();
  await page.waitForFunction(() => document.querySelectorAll("#allocationChart .hbar-fill").length > 0);
  assert.ok(await page.locator("#allocationChart").evaluate((list) => list.clientWidth > 0));

  await page.getByRole("tab", { name: "持股" }).click();
  await page.locator("#sqty_0").fill("-1");
  await page.getByRole("button", { name: "儲存", exact: true }).click();
  assert.match(await page.locator("#settingStatus").innerText(), /零以上/);
  assert.equal(await page.evaluate(() => localStorage.getItem("SM_PORTFOLIO")), null);

  const upload = page.locator("#portfolioImportFile");
  await upload.setInputFiles({ name: "invalid.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify([
    { symbol: "AAPL", qty: 1, cost: 100 }, { symbol: "aapl", qty: 2, cost: 200 },
  ])) });
  await page.getByText("股票代號不可重複：AAPL").waitFor();
  assert.equal(await page.locator("#importPreview").isVisible(), false);
  assert.equal(await page.evaluate(() => localStorage.getItem("SM_PORTFOLIO")), null);

  await upload.setInputFiles({ name: "valid.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify([
    { symbol: "AAPL", name: "測試持股", qty: 2, cost: 100, note: "僅測試", price: 999999 },
  ])) });
  await page.locator("#importPreview").waitFor({ state: "visible" });
  assert.match(await page.locator("#importSummary").innerText(), /新增 1.*移除 9/);
  assert.equal(await page.evaluate(() => localStorage.getItem("SM_PORTFOLIO")), null);
  await page.route("**/api/quote?**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ quotes: {}, failed: ["AAPL"] }) }));
  await page.getByRole("button", { name: "確認覆蓋本機持股" }).click();
  const stored = JSON.parse(await page.evaluate(() => localStorage.getItem("SM_PORTFOLIO")));
  assert.equal(stored.length, 1);
  assert.equal(stored[0].symbol, "AAPL");
  assert.equal(stored[0].price, undefined);
  await page.reload();
  await page.getByRole("tab", { name: "持股" }).click();
  assert.equal(await page.locator("#settingTbody tr:not(.group-row)").count(), 1);

  await page.route("**/api/refresh", (route) => route.fulfill({ status: 202, contentType: "application/json", body: '{"status":"started"}' }));
  await page.route("**/api/status", (route) => route.fulfill({ status: 200, contentType: "application/json", body: '{"status":"ready","last_exit_code":0}' }));
  await page.getByRole("button", { name: "更新市場資料" }).click();
  await page.waitForFunction(() => !document.querySelector("#refreshBtn").disabled);
  assert.notEqual(await page.locator("#apiState").innerText(), "更新中");
  assert.deepEqual(pageErrors, []);
  await context.close();
});

test("phone layout keeps dashboard and charts inside the viewport", async () => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, deviceScaleFactor: 1 });
  const page = await context.newPage();
  await page.goto(baseUrl);
  await page.getByRole("tab", { name: "持股", exact: true }).click();
  await page.getByRole("tab", { name: "圖表" }).click();
  await page.waitForFunction(() => document.querySelector("#allocationChart")?.clientWidth > 0);
  const sizes = await page.evaluate(() => ({ viewport: innerWidth, content: document.documentElement.scrollWidth }));
  assert.ok(sizes.content <= sizes.viewport + 2, JSON.stringify(sizes));
  await page.getByRole("tab", { name: "持股" }).click();
  assert.ok(await page.getByRole("button", { name: "匯入 JSON" }).isVisible());
  await context.close();
});

test("API failure shows dated embedded snapshot", async () => {
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.route("**/api/portfolio", (route) => route.fulfill({ status: 503, contentType: "application/json", body: '{"error":"offline"}' }));
  await page.goto(baseUrl);
  await page.waitForFunction(() => (document.querySelector("#apiState")?.textContent || "").startsWith("離線快照"));
  assert.match(await page.locator("#apiState").innerText(), /離線快照 · \d{4}/);
  assert.ok(await page.locator("#twGrid .stock-card").count() > 0);
  await context.close();
});

test("research opens from holdings, accepts non-holdings, and works without AI", async () => {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await context.newPage();
  const errors = [];
  let aiCalls = 0;
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/agent/ask", (route) => { aiCalls++; return route.fulfill({ status: 503, body: '{}' }); });
  await page.route("**/api/chart?**", (route) => {
    const symbol = new URL(route.request().url()).searchParams.get("symbol");
    if (symbol === "BAD") return route.fulfill({ status: 503, contentType: "application/json", body: '{"error":"upstream unavailable"}' });
    const timestamp = Array.from({ length: 75 }, (_, i) => 1750000000 + i * 86400);
    const close = timestamp.map((_, i) => 100 + i * 0.5);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ chart: { result: [{
      meta: { exchangeTimezoneName: "America/New_York" }, timestamp,
      indicators: { quote: [{ open: close.map((n) => n - 0.2), high: close.map((n) => n + 1), low: close.map((n) => n - 1), close, volume: close.map((_, i) => 1000 + i * 10) }] },
    }] } }) });
  });
  await page.goto(baseUrl);
  await page.getByRole("button", { name: "查看 2330.TW K 線" }).click();
  await page.waitForFunction(() => document.querySelector("#researchMeta")?.textContent.includes("來源：Yahoo Finance"));
  assert.equal(await page.locator("#researchSymbolInput").inputValue(), "2330.TW");
  assert.ok(await page.locator("#kLineContainer canvas").evaluate((canvas) => canvas.width > 0));
  assert.ok(await page.locator("#volumeChart").evaluate((canvas) => canvas.width > 0));
  assert.equal(await page.locator("#macdChart").isVisible(),false);await page.locator("#technicalIndicators > summary").click();assert.ok(await page.locator("#macdChart").isVisible());assert.ok(await page.locator("#macdChart").evaluate(canvas=>canvas.getBoundingClientRect().width>0));
  assert.match(await page.locator("#ohlcReadout").innerText(), /O .* H .* L .* C .* 量/);
  assert.equal(aiCalls, 0);
  await page.getByRole("button", { name: "放大 K 線" }).click();
  assert.match(await page.locator("#researchZoomLabel").innerText(), /顯示最近 53 \/ 75 根/);
  await page.locator("#kLineContainer canvas").focus();
  await page.keyboard.press("ArrowLeft");
  assert.match(await page.locator("#ohlcReadout").innerText(), /量/);
  await page.locator("#researchSymbolInput").fill("aapl");
  await page.getByRole("button", { name: "載入圖表" }).click();
  await page.waitForFunction(() => document.querySelector("#researchMeta")?.textContent.startsWith("AAPL ·"));
  assert.equal(aiCalls, 0);
  await page.locator("#researchSymbolInput").fill("BAD");
  await page.getByRole("button", { name: "載入圖表" }).click();
  await page.waitForFunction(() => document.querySelector("#researchMeta")?.textContent.includes("upstream unavailable"));
  assert.equal(await page.locator("#analysisLayout").isVisible(), false);
  assert.deepEqual(errors, []);
  await context.close();
});

test("phone research chart stays inside viewport", async () => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, deviceScaleFactor: 1 });
  const page = await context.newPage();
  await page.route("**/api/chart?**", (route) => {
    const timestamp = Array.from({ length: 35 }, (_, i) => 1750000000 + i * 86400);
    const close = timestamp.map((_, i) => 100 + i);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ chart: { result: [{
      meta: { exchangeTimezoneName: "America/New_York" }, timestamp,
      indicators: { quote: [{ open: close, high: close.map((n) => n + 1), low: close.map((n) => n - 1), close, volume: close.map(() => 1000) }] },
    }] } }) });
  });
  await page.goto(baseUrl);
  await page.getByRole("tab", { name: "個股研究" }).click();
  await page.locator("#researchSymbolInput").fill("NVDA");
  await page.getByRole("button", { name: "載入圖表" }).click();
  await page.waitForFunction(() => document.querySelector("#researchMeta")?.textContent.startsWith("NVDA ·"));
  const sizes = await page.evaluate(() => ({ viewport: innerWidth, content: document.documentElement.scrollWidth }));
  assert.ok(sizes.content <= sizes.viewport + 2, JSON.stringify(sizes));
  assert.ok(await page.locator("#volumeChart").isVisible());
  await context.close();
});

test("Granville daily signals and Taiwan fundamentals work without AI and fit a phone", async () => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true });
  const page = await context.newPage();
  const errors = [];
  let aiPrompt = "";
  let aiCalls = 0;
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/api/chart?**", route => {
    const count = new URL(route.request().url()).searchParams.get("range") === "2y" ? 260 : 75;
    const timestamp = Array.from({length: count}, (_, i) => 1730000000+i*86400);
    const close = timestamp.map((_, i) => 100+i*.5);
    return route.fulfill({status: 200, contentType: "application/json", body: JSON.stringify({chart:{result:[{meta:{exchangeTimezoneName:"Asia/Taipei"},timestamp,indicators:{quote:[{open:close,high:close.map(v=>v+1),low:close.map(v=>v-1),close,volume:close.map(()=>1000)}]}}]}})});
  });
  const source = {snapshot_id:9,source_reported_date:"2026-10-06",fetched_at:"2026-10-06T14:00:00Z"};
  await page.route("**/api/research/fundamentals?**", route => route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({symbol:"2330.TW",market:"TWSE",ready:true,sections:{income:{status:"available",source,period_end:"2026-06-30",basis:"year_to_date",unit:"TWD_thousand_except_per_share_TWD",values:{eps:3.5,revenue:100000,gross_profit:40000}},balance:{status:"available",source,period_end:"2026-06-30",values:{assets:200000,book_value_ps:25}},valuation:{status:"available",source,period_end:"2026-10-05",values:{pe:20,pb:3,dividend_yield_pct:0}}},metrics:{gross_margin_pct:40,liabilities_assets_pct:40,current_ratio:2}})}));
  await page.route("**/api/agent/ask", route => {aiCalls++;aiPrompt=route.request().postData();return route.fulfill({status:200,contentType:"application/json",body:'{"id":"t"}'});});
  await page.route("**/api/agent/runs/t", route => route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({status:"done",steps:[],result:{claims:[{kind:"fact",text:"測試解讀",evidence:["E1"]}],sources:[{id:"E1",source:"測試來源",url:null,as_of:"2026-10-22",preview:""}],removed:[],gaps:[],drafts:[]}})}));
  await page.goto(baseUrl);
  await page.getByRole("tab", {name:"個股研究"}).click();
  await page.locator("#researchSymbolInput").fill("2330.TW");
  await page.getByRole("button", {name:"載入圖表"}).click();
  await page.waitForFunction(()=>document.querySelector("#granvilleSummary")?.textContent.includes("SMA200"));
  await page.locator("#granvillePanel > summary").click();
  assert.equal(await page.locator("#granvilleTbody tr").count(), 8);
  assert.match(await page.locator("#granvilleSummary").innerText(), /賣 8/);
  await page.setViewportSize({width:1280,height:844});
  await page.waitForTimeout(250);
  await page.setViewportSize({width:390,height:844});
  await page.waitForTimeout(250);
  assert.ok(await page.locator("#granvilleChart").evaluate(canvas=>canvas.getBoundingClientRect().width<390));
  await page.waitForFunction(()=>document.querySelector("#fundamentalsStatus")?.textContent.includes("已載入官方資料"));
  assert.match(await page.locator("#fundamentalsMetrics").innerText(), /3.5 元.*2026 年 1–6 月累計/s);
  assert.match(await page.locator("#fundamentalsMetrics").innerText(), /缺資料/);
  assert.equal(aiCalls, 0);
  await page.getByRole("button", {name:"AI 解讀（選用）"}).click();
  await page.getByText("測試解讀", {exact:true}).waitFor();
  assert.match(aiPrompt, /2330\.TW/);
  assert.doesNotMatch(aiPrompt, /"(?:qty|cost)"/);
  await page.locator("#granvillePeriod").selectOption("50");
  await page.getByRole("button", {name:"更新判讀"}).click();
  assert.match(await page.locator("#granvilleSummary").innerText(), /SMA50/);
  await page.locator("#granvilleExtreme").fill("2");
  await page.locator("#granvilleTouch").fill("5");
  await page.getByRole("button", {name:"更新判讀"}).click();
  assert.match(await page.locator("#granvilleStatus").innerText(), /參數無效/);
  assert.ok(await page.locator("#kLineContainer canvas").isVisible());
  const sizes = await page.evaluate(()=>({width:innerWidth,scroll:document.documentElement.scrollWidth}));
  assert.ok(sizes.scroll <= sizes.width+2, JSON.stringify(sizes));
  assert.deepEqual(errors, []);
  await context.close();
});

test("stale chart cache keeps its source time and never confirms a cached intraday daily bar", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});const page=await context.newPage();const errors=[],requests=[];page.on("pageerror",error=>errors.push(error.message));
  const last=Date.parse("2026-10-19T01:00:00Z")/1000,timestamp=Array.from({length:260},(_,i)=>last-(259-i)*86400),close=timestamp.map((_,i)=>100+i*.5);
  await page.route("**/api/chart?**",route=>{requests.push(route.request().url());return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({chart:{result:[{meta:{symbol:"2330.TW",exchangeTimezoneName:"Asia/Taipei",currentTradingPeriod:{regular:{end:Date.parse("2026-10-19T05:30:00Z")/1000}}},timestamp,indicators:{quote:[{open:close,high:close.map(x=>x+1),low:close.map(x=>x-1),close,volume:close.map(()=>1000)}]}}]},cache:{status:"stale",storage:"saved",snapshot_id:42,fetched_at:"2026-10-19T04:00:00Z",attempted_at:"2026-10-20T12:00:00Z"}})});});
  await page.goto(baseUrl);await page.getByRole("tab",{name:"個股研究"}).click();await page.locator("#researchSymbolInput").fill("2330.TW");await page.getByRole("button",{name:"載入圖表"}).click();await page.waitForFunction(()=>document.querySelector("#researchMeta").textContent.includes("使用舊快取"));await page.waitForFunction(()=>document.querySelector("#granvilleStatus").textContent.includes("已排除 1 筆"));
  await page.locator("#granvillePanel > summary").click();
  assert.match(await page.locator("#researchMeta").innerText(),/2026\/10\/19.*快照 #42/);assert.match(await page.locator("#granvilleStatus").innerText(),/日線截至 2026-10-18/);
  const data=await page.evaluate(()=>publicResearchContext("2330.TW"));assert.equal(data.chart_source.status,"stale");assert.equal(data.granville.cache.status,"stale");assert.equal(data.granville.date,"2026-10-18");
  await page.locator("#researchForceRefresh").check();await page.getByRole("button",{name:"載入圖表"}).click();await page.waitForFunction(()=>!document.querySelector("#analysisBtn").disabled);assert.equal(requests.filter(url=>new URL(url).searchParams.get("refresh")==="1").length,2);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);await context.close();
});

test("corporate actions distinguish source ex-dates and split ratios from payment dates", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});const page=await context.newPage();const errors=[];page.on("pageerror",error=>errors.push(error.message));
  await page.goto(baseUrl);await page.getByRole("tab",{name:"個股研究"}).click();
  await page.evaluate(()=>renderCorporateActions({chart:{result:[{meta:{exchangeTimezoneName:"Asia/Taipei",currency:"TWD"},events:{dividends:{d:{date:1765850400,amount:5.5}},splits:{s:{date:1765936800,numerator:1,denominator:4}}}}]},cache:{status:"stale",snapshot_id:21,fetched_at:"2026-10-19T04:00:00Z"}},"2330.TW"));
  await page.locator('details[aria-label="公司行動"] > summary').click();
  assert.equal(await page.locator("#actionsTbody tr").count(),2);assert.match(await page.locator("#actionsTbody").innerText(),/1：4/);assert.match(await page.locator("#actionsTbody").innerText(),/5.5.*TWD/s);assert.match(await page.locator("#actionsStatus").innerText(),/使用舊快取/);assert.match(await page.locator("#actionsNote").innerText(),/除息日不是付款日/);
  await page.locator("#actionsStatus").scrollIntoViewIfNeeded();assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
  await page.evaluate(()=>renderCorporateActions({chart:{result:[{meta:{exchangeTimezoneName:"Asia/Taipei"}}]}},"2330.TW"));assert.match(await page.locator("#actionsTbody").innerText(),/不代表公司從未發生事件/);assert.deepEqual(errors,[]);await context.close();
});

test("cash-flow cards show traceable TTM, missing periods, zero and source failure on a phone", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});const page=await context.newPage();
  const errors=[];page.on("pageerror",error=>errors.push(error.message));let mode="loaded";
  await page.route("**/api/chart?**",route=>route.fulfill({status:502,contentType:"application/json",body:'{"error":"offline"}'}));
  await page.route("**/api/research/cashflows?**",route=>{
    if(mode==="error")return route.fulfill({status:503,contentType:"application/json",body:'{"error":"offline"}'});
    const source={snapshot_id:21,fetched_at:"2026-10-20T12:00:00Z"};
    return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({symbol:"2330.TW",ready:true,current:{period_end:"2026-06-30",values:{operating:100000,investing:-40000,financing:0}},ttm:{period_start:"2025-07-01",period_end:"2026-06-30",formula:"本年累計 + 前一年全年 − 前一年同期累計",values:{operating:mode==="missing"?null:210000,investing:-70000,financing:0},statuses:{operating:mode==="missing"?"missing":"available",investing:"available",financing:"available"}},components:{current_ytd:{period_end:"2026-06-30",values:{operating:100000,investing:-40000,financing:0},status:"available",source},prior_year_full:{period_end:"2025-12-31",values:{operating:180000},status:"available",source},prior_year_ytd:{period_end:"2025-06-30",values:mode==="missing"?{}:{operating:70000},status:mode==="missing"?"company_not_in_source":"available",source}},limitations:"取得時間不是申報時間；金融業同類比較，不供歷史回測。"})});
  });
  await page.goto(baseUrl);await page.getByRole("tab",{name:"個股研究"}).click();await page.locator("#researchSymbolInput").fill("2330.TW");await page.getByRole("button",{name:"載入圖表"}).click();
  await page.waitForFunction(()=>document.querySelector("#cashflowStatus").textContent.includes("TTM 三項"));
  await page.locator('details[aria-label="現金流與近十二個月"] > summary').click();
  assert.match(await page.locator("#cashflowMetrics").innerText(),/2.10/);assert.match(await page.locator("#cashflowMetrics").innerText(),/0.00/);
  assert.equal(await page.locator("#cashflowTbody tr").count(),3);assert.match(await page.locator("#cashflowNote").innerText(),/2025-07-01.*2026-06-30/);assert.match(await page.locator("#cashflowNote").innerText(),/不以營業＋投資現金流代替/);
  await page.locator("#cashflowStatus").scrollIntoViewIfNeeded();assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
  mode="missing";await page.evaluate(()=>loadCashflows("2330.TW",_researchRequestId));assert.match(await page.locator("#cashflowStatus").innerText(),/TTM 所需期間或數值缺漏/);assert.match(await page.locator("#cashflowMetrics").innerText(),/缺資料/);assert.match(await page.locator("#cashflowTbody").innerText(),/此公司未收錄/);
  mode="error";await page.evaluate(()=>loadCashflows("2330.TW",_researchRequestId));assert.match(await page.locator("#cashflowStatus").innerText(),/暫不可用/);assert.equal(await page.locator("#cashflowMetrics").innerText(),"");
  await page.evaluate(()=>loadCashflows("NVDA",_researchRequestId));assert.match(await page.locator("#cashflowStatus").innerText(),/美股接入暫緩/);assert.deepEqual(errors,[]);await context.close();
});

test("financial accounting cards show category-specific values, source links and conflicts", async () => {
  const context = await browser.newContext({viewport:{width:390,height:844},isMobile:true});
  const page = await context.newPage();
  const errors=[];page.on("pageerror",error=>errors.push(error.message));
  await page.route("**/api/chart?**",route=>{const timestamp=Array.from({length:260},(_,i)=>1730000000+i*86400),close=timestamp.map((_,i)=>100+i*.1);return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({chart:{result:[{meta:{exchangeTimezoneName:"Asia/Taipei"},timestamp,indicators:{quote:[{open:close,high:close.map(v=>v+1),low:close.map(v=>v-1),close,volume:close.map(()=>1000)}]}}]}})});});
  function source(dataset,id=1){return{dataset,snapshot_id:id,record_count:1,source_reported_date:"2026-10-19",fetched_at:"2026-10-19T10:00:00Z"};}
  await page.route("**/api/research/fundamentals?**",route=>{const symbol=new URL(route.request().url()).searchParams.get("symbol"),family=symbol==="1409.TW"?"mim":"fh",conflict=symbol==="9999.TW";const income={status:"available",family,family_label:family==="fh"?"金控業":"異業",source:source("income_"+family),period_end:"2026-06-30",values:{eps:2,net_profit:100000,revenue:family==="mim"?500000:null,interest_net_income:family==="fh"?200000:null}};if(conflict)Object.assign(income,{status:"classification_conflict",family:null,values:{},source:null,conflicting_sources:[source("income"),source("income_mim",2)]});return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({symbol,market:"TWSE",ready:true,accounting_family:conflict?"conflict":family,accounting_family_label:conflict?"分類衝突":income.family_label,sections:{income,balance:{status:"available",family,family_label:family==="fh"?"金控業":"異業",source:source("balance_"+family),period_end:"2026-06-30",values:{assets:1000000,liabilities:800000,equity:200000,book_value_ps:10}},valuation:{status:"available",source:source("valuation"),period_end:"2026-10-16",values:{pe:10,pb:1,dividend_yield_pct:0}}},metrics:{gross_margin_pct:null,operating_margin_pct:null,net_margin_pct:null,current_ratio:null,liabilities_assets_pct:80},metrics_status:{gross_margin_pct:"not_applicable",current_ratio:"not_applicable"}})});});
  await page.goto(baseUrl);
  await page.getByRole("tab",{name:"個股研究"}).click();
  for(const symbol of ["2881.TW","1409.TW","9999.TW"]){
    await page.locator("#researchSymbolInput").fill(symbol);await page.getByRole("button",{name:"載入圖表"}).click();
    await page.waitForFunction(sym=>document.querySelector("#fundamentalsStatus")?.textContent.startsWith(sym),symbol);
    if(symbol==="9999.TW"){assert.match(await page.locator("#fundamentalsStatus").innerText(),/分類衝突/);assert.match(await page.locator("#fundamentalsSources").innerText(),/暫停此區指標/);}
    else{assert.doesNotMatch(await page.locator("#fundamentalsMetrics").innerText(),/毛利率|流動比率/);assert.match(await page.locator("#fundamentalsAccountingNote").innerText(),symbol==="2881.TW"?/金控業/:/異業/);assert.equal(await page.locator("#fundamentalsSources a").first().getAttribute("href"),"https://openapi.twse.com.tw/v1/opendata/t187ap06_L_"+(symbol==="2881.TW"?"fh":"mim"));}
    await page.waitForFunction(()=>!document.querySelector("#analysisBtn").disabled);
  }
  assert.deepEqual(errors,[]);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
  await context.close();
});

test("multi-condition screens keep a fixed run when paging and support reasons, presets and export", async () => {
  const context = await browser.newContext({viewport:{width:390,height:844},isMobile:true,acceptDownloads:true});
  const page = await context.newPage();
  const errors=[];page.on("pageerror",error=>errors.push(error.message));
  let criteria,posts=0;const id="a".repeat(64),reads=[];
  const source={snapshot_id:10,source_url:"https://openapi.twse.com.tw/v1/opendata/t187ap03_L",source_reported_date:"2026-10-19",fetched_at:"2026-10-19T12:00:00Z",checksum:"fixed"};
  function item(index,rejected=false){return{symbol:String(2000+index)+".TW",name:"測試公司"+index,market:"TWSE",family:"ci",family_label:"一般業",metrics:{yoy_pct:25,ytd_pct:20,eps:2,op_margin_pct:10,liabilities_assets_pct:30,pe:rejected?null:20,pb:1,yield_pct:0},dates:{revenue_period:"2026-09",income_period_end:"2026-06-30",balance_period_end:"2026-06-30",valuation_date:"2026-10-19"},checks:[{metric:"pe",operator:"lte",value:rejected?null:20,threshold:25,status:rejected?"missing":"passed"}],reasons:rejected?["missing_pe"]:[],source_refs:{universe:"TWSE:universe"}};}
  const accepted=Array.from({length:51},(_,i)=>item(i)),rejected=[item(99,true)];
  function payload(view="accepted",offset=0){return{run_id:id,version:"conditions-v1",created_at:"2026-10-20T01:00:00Z",criteria,sources:{"TWSE:universe":source},universe_total:52,accepted_total:51,rejected_total:1,exclusions:{missing_pe:1},reason_labels:{missing_pe:"缺少官方本益比"},method:"原始指標排序",view,offset,limit:50,items:(view==="accepted"?accepted:rejected).slice(offset,offset+50)};}
  await page.route("**/api/research/screens",route=>{posts++;criteria=route.request().postDataJSON();return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(payload())});});
  await page.route("**/api/research/screens/**",route=>{const url=new URL(route.request().url());reads.push(url.pathname+url.search);const data=url.pathname.endsWith("/export")?{...payload(),accepted,rejected}:payload(url.searchParams.get("view")||"accepted",Number(url.searchParams.get("offset")||0));return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(data)});});
  await page.goto(baseUrl);await page.getByRole("tab",{name:"股票池"}).click();
  await page.locator("#screenAdvancedOptions > summary").click();await page.locator("#screenMinYoy").fill("20");await page.locator("#screenMaxPe").fill("25");await page.locator("#screenSort").selectOption("pe_asc");
  await page.getByRole("button",{name:"執行多條件選股"}).click();
  await page.waitForFunction(()=>document.querySelector("#screenRunMeta")?.textContent.includes("符合 51"));
  assert.equal(criteria.family,"ci");assert.equal(criteria.min_yoy,20);assert.equal(criteria.max_pe,25);
  assert.equal(await page.locator("#screenTbody tr").count(),50);
  assert.equal(await page.locator("#screenCards article").count(),6);await page.locator("#screenCardMore").click();assert.equal(await page.locator("#screenCards article").count(),12);assert.equal(await page.locator("#screenTbody").isVisible(),false);
  await page.locator("#screenSavedTools > summary").click();await page.getByRole("button",{name:"儲存條件",exact:true}).click();await page.locator("#screenMinYoy").fill("30");
  assert.match(await page.locator("#screenStatus").innerText(),/條件已修改/);
  await page.getByRole("button",{name:"讀取條件",exact:true}).click();assert.equal(await page.locator("#screenMinYoy").inputValue(),"20");
  await page.locator("#screenNext").click();await page.waitForFunction(()=>document.querySelector("#screenPageInfo")?.textContent.includes("51–51"));
  assert.equal(posts,1);assert.ok(reads.some(url=>url.includes(id)&&url.includes("offset=50")));
  await page.locator("#screenView").selectOption("rejected");await page.waitForFunction(()=>document.querySelector("#screenTbody")?.textContent.includes("2099.TW"));
  await page.locator("#screenFullTable > summary").click();await page.locator("#screenTbody").getByRole("button",{name:"理由／來源"}).click();assert.match(await page.locator("#screenRowDetail").innerText(),/缺少官方本益比/);
  const downloadPromise=page.waitForEvent("download");await page.getByRole("button",{name:"匯出本次結果 JSON"}).click();const download=await downloadPromise;
  const exported=JSON.parse(require("node:fs").readFileSync(await download.path(),"utf8"));assert.equal(exported.run_id,id);assert.equal(exported.accepted.length,51);assert.equal(exported.rejected.length,1);
  await page.reload();await page.getByRole("tab",{name:"股票池"}).click();await page.locator("#screenSavedTools > summary").click();await page.getByRole("button",{name:"載入上次結果"}).click();await page.waitForFunction(()=>document.querySelector("#screenRunMeta")?.textContent.includes("符合 51"));assert.equal(await page.locator("#screenMinYoy").inputValue(),"20");assert.equal(posts,1);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);await context.close();
});

test("beginner screening reveals four fields, retains collapsed criteria and keeps the model in AI tools", async () => {
  const fs = require("node:fs");
  const output = path.join(projectRoot, "test-results", "beginner-ux");
  fs.mkdirSync(output, { recursive: true });
  for (const width of [320, 390, 1440]) for (const colorScheme of ["light", "dark"]) {
    const context = await browser.newContext({ viewport: { width, height: 960 }, colorScheme });
    const page = await context.newPage(), errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(baseUrl);
    await page.getByRole("tab", { name: "股票池", exact: true }).click();
    assert.equal(await page.locator("#screenForm > .screen-fields > label").count(), 4);
    for (const id of ["screenMarket", "screenQuery", "screenMinYoy", "screenMaxPe"]) {
      assert.ok(await page.locator("#" + id).isVisible());
      assert.ok((await page.locator("#" + id).boundingBox()).height >= 44);
    }
    assert.equal(await page.locator("#screenMinEps").isVisible(), false);
    assert.equal(await page.locator("#screenStrategyName").isVisible(), false);
    assert.equal(await page.locator("#researchRefreshBtn").isVisible(), false);
    assert.equal(await page.locator("#modelSelect").isVisible(), false);
    assert.match(await page.locator("#screenAdvancedSummary").innerText(), /一般業.*未加設進階條件/);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2));
    await page.screenshot({ path: path.join(output, `${width}-${colorScheme}.png`), fullPage: true });
    await page.locator("#screenAdvancedOptions > summary").focus();
    await page.keyboard.press("Enter");
    await page.locator("#screenMinEps").fill("2");
    await page.locator("#screenFamily").selectOption("basi");
    await page.locator("#screenAdvancedOptions > summary").click();
    assert.equal(await page.locator("#screenMinEps").isVisible(), false);
    assert.match(await page.locator("#screenAdvancedSummary").innerText(), /銀行業.*進階 1 項仍會套用：EPS/);
    assert.equal(await page.evaluate(() => readScreenCriteria().min_eps), 2);
    await page.locator("#screenSavedTools > summary").click();
    await page.getByRole("button", { name: "儲存條件", exact: true }).click();
    await page.reload();
    await page.getByRole("tab", { name: "股票池", exact: true }).click();
    await page.locator("#screenSavedTools > summary").click();
    await page.getByRole("button", { name: "讀取條件", exact: true }).click();
    assert.equal(await page.locator("#screenMinEps").isVisible(), false);
    assert.match(await page.locator("#screenAdvancedSummary").innerText(), /銀行業.*EPS/);
    await page.evaluate(() => applyScreenCriteria({rank_mode:"off",weight_quality:50}));
    assert.match(await page.locator("#screenAdvancedSummary").innerText(), /評分關閉時不使用/);
    await page.getByRole("tab", { name: "個股研究", exact: true }).click();
    await page.getByRole("tab", { name: "AI 顧問", exact: true }).click();
    assert.ok(await page.locator("#modelSelect").isVisible());
    assert.equal(await page.locator("#tab-advisor #modelSelect").count(), 1);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 2));
    assert.deepEqual(errors, []);
    await context.close();
  }
});

test("calm company cards keep dates, missing values, evidence and research reachable without a wide table", async () => {
  const fs = require("node:fs"), output = path.join(projectRoot, "test-results", "calm-ux");
  fs.mkdirSync(output, {recursive:true});
  for (const width of [320,390,1440]) for (const colorScheme of ["light","dark"]) {
    const context = await browser.newContext({viewport:{width,height:960},colorScheme});
    const page = await context.newPage(), errors=[];
    page.on("pageerror",error=>errors.push(error.message));
    await page.route("**/api/chart?**",route=>route.fulfill({status:503,contentType:"application/json",body:'{"error":"test unavailable"}'}));
    await page.goto(baseUrl);
    await page.getByRole("tab",{name:"股票池",exact:true}).click();
await page.evaluate(()=>renderScreen({run_id:"e".repeat(64),created_at:"2026-10-23T01:00:00Z",criteria:{family:"ci",sort:"symbol",rank_mode:"off"},universe_total:9,accepted_total:9,rejected_total:0,view:"accepted",offset:0,sources:{},exclusions:{},reason_labels:{},method:"固定查詢",items:Array.from({length:9},(_,i)=>({symbol:(2330+i)+".TW",name:i===0?'<img src=x onerror=alert(1)>':"測試公司"+i,family_label:"一般業",metrics:{yoy_pct:i===0?0:null,pe:i===0?null:20},dates:{revenue_period:"2026-09",income_period_end:"2026-06-30",valuation_date:"2026-10-22"},reasons:[],checks:[],source_refs:{}}))}));
    const first=page.locator("#screenCards article").first();
    assert.equal(await page.locator("#screenCards article").count(),6);
    assert.match(await first.innerText(),/0.00%/);
    assert.match(await first.innerText(),/缺資料/);
    assert.match(await first.innerText(),/2026-09.*2026-06-30.*2026-10-22/);
    assert.equal(await first.locator("img").count(),0);
    assert.equal(await page.locator("#screenTbody").isVisible(),false);
    await first.getByRole("button",{name:"理由／來源",exact:true}).click();
    assert.match(await page.locator("#screenRowDetail").innerText(),/通過本次全部啟用條件/);
    await page.locator("#screenCardMore").click();
    assert.equal(await page.locator("#screenCards article").count(),9);
    assert.equal(await page.locator("#screenCardMore").isVisible(),false);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
    await page.screenshot({path:path.join(output,`${width}-${colorScheme}-cards.png`),fullPage:true});
    await page.locator("#screenFullTable > summary").focus();await page.keyboard.press("Enter");
    assert.ok(await page.locator("#screenTbody").isVisible());
    assert.equal(await page.locator("#screenTbody tr").count(),9);
    await first.getByRole("button",{name:"公司摘要查看 2330.TW K 線"}).click();
    assert.equal(await page.locator("#researchSymbolInput").inputValue(),"2330.TW");
    assert.equal(await page.locator("#granvillePeriod").isVisible(),false);
    assert.equal(await page.locator("#technicalIndicators").getAttribute("open"),null);
    assert.deepEqual(errors,[]);
    await context.close();
  }
});

test("Codex home entry and direct link reveal the panel without sending cloud requests", async () => {
  for(const width of [390,1440]){
    const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage();let calls=0;
    await page.route("**/api/research/codex/status",r=>r.fulfill({status:200,contentType:"application/json",body:'{"available":true,"reason":"test"}'}));
    await page.route("**/api/research/codex/summary",r=>{calls++;return r.abort()});
    await page.goto(baseUrl);await page.locator("#codexEntry").click();
    assert.ok(await page.locator("#codexSymbol").isVisible());assert.equal(await page.locator("#codexConsent").isChecked(),false);assert.match(page.url(),/#codex$/);
    await page.getByRole("tab",{name:"總覽",exact:true}).click();assert.equal(new URL(page.url()).hash,"");
    await page.goto(baseUrl+"/#codex");await page.locator("#codexSymbol").waitFor();
    assert.equal(await page.locator("#codexSupport").getAttribute("open"),"");assert.ok(await page.locator("#codexRun").isDisabled());assert.equal(calls,0);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));await context.close();
  }
});

test("Codex stays opt-in, previews public evidence, resets consent and never sends chat or holdings", async () => {
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[];let calls=0,previewBody,runBody;
    page.on("pageerror",e=>errors.push(e.message));
    await page.route("**/api/research/codex/status",r=>r.fulfill({status:200,contentType:"application/json",body:'{"available":true,"version":"audited","reason":"test","provider":"Codex 雲端"}'}));
    await page.route("**/api/research/codex/preview",r=>{previewBody=r.request().postDataJSON();return r.fulfill({status:200,contentType:"application/json",body:JSON.stringify({ready:true,packet_id:"f".repeat(64),packet:{symbol:previewBody.symbol,title:"公開資料 <img src=x>",date:"2026-10-23"},notice:"僅公開資料"})});});
    await page.route("**/api/research/codex/summary",r=>{calls++;runBody=r.request().postDataJSON();return r.fulfill({status:200,contentType:"application/json",body:'{"answer":"<img src=x> 公開研究摘要","warning":"AI草稿可能誤讀","provider":"Codex 雲端"}'});});
    await page.goto(baseUrl);assert.equal(calls,0);
    await page.getByRole("tab",{name:"個股研究",exact:true}).click();await page.getByRole("tab",{name:"AI 顧問",exact:true}).click();
    await page.locator("#advisorInput").fill("PRIVATE_CHAT cost 99999");
    assert.equal(await page.locator("#codexSymbol").isVisible(),false);
    await page.locator("#codexSupport > summary").click();assert.equal(await page.locator("#codexConsent").isChecked(),false);
    assert.ok(await page.locator("#codexRun").isDisabled());
    await page.locator("#codexSymbol").fill("2330.TW");await page.locator("#codexPreviewBtn").click();
    await page.waitForFunction(()=>_codexPreview!==null);
    assert.deepEqual(previewBody,{symbol:"2330.TW",task:"overview"});assert.equal(calls,0);
    assert.ok(await page.locator("#codexRun").isDisabled());await page.locator("#codexConsent").check();
    await page.locator("#codexTask").selectOption("news");assert.equal(await page.locator("#codexConsent").isChecked(),false);assert.ok(await page.locator("#codexRun").isDisabled());
    await page.locator("#codexPreviewBtn").click();await page.waitForFunction(()=>_codexPreview!==null);await page.locator("#codexConsent").check();await page.locator("#codexRun").click();
    await page.waitForFunction(()=>!_codexBusy&&document.querySelector("#codexAnswer").textContent.includes("公開研究摘要"));
    assert.equal(calls,1);assert.deepEqual(runBody,{symbol:"2330.TW",task:"news",packet_id:"f".repeat(64),consent:true});
    assert.equal(await page.locator("#codexConsent").isChecked(),false);assert.equal(await page.locator("#codexAnswer img").count(),0);assert.equal(await page.locator("#codexPreviewText img").count(),0);
    assert.equal(await page.locator("#advisorInput").inputValue(),"PRIVATE_CHAT cost 99999");
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);await context.close();
  }
});

test("war reading prompts are collapsed, keyboard accessible, escaped and never call cloud AI", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","war-reading");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[],mutations=[];
    page.on("pageerror",e=>errors.push(e.message));page.on("request",r=>{if(!["GET","HEAD"].includes(r.method())&&!isPrivateSync(r.url()))mutations.push(r.url())});
    const guide={method:"headline-reading-v1",source_basis:"媒體標題，尚未讀取全文。",sentiment:{status:"not_assessed",reason:"沒有全文與留言樣本，不判定多空、情緒強度或市場共識。"},fact_status:"not_verified",cues:[{label:"回應／釐清相關用語",matched_text:["否認",'<img src=x onerror=alert(1)>'],question:"核對被回應的原始說法與完整措辭。"}],next_steps:["確認原文日期與反面證據。"],note:"字面提示，不是事實查核。"};
    const items=[{id:"1",source:"cna",kind:"news",provider:"中央社",title:"公司否認傳出預期營收成長10%",published_at:null,fetched_at:"2026-10-24T05:00:00Z",related_symbols:[],source_status:"available",reading_guide:guide},{id:"2",source:"ptt",kind:"social",provider:"PTT",title:"無提示的舊版快照",related_symbols:[],source_status:"available"},{id:"3",source:"cna",kind:"news",provider:"中央社",title:"普通市場觀察",related_symbols:[],source_status:"available",reading_guide:{...guide,cues:[]}}];
    await page.route("**/api/research/war-room?**",r=>r.fulfill({status:200,contentType:"application/json",body:JSON.stringify({items,counts:{news:1,social:1,official:0},mentions:[],sources:[],note:"僅標題"})}));
    await page.goto(baseUrl+"/?view=war-room#war-room");await page.waitForFunction(()=>_warData!==null);await page.locator("#warScope").selectOption("all");
    assert.equal(await page.locator(".war-reading").count(),2);const reading=page.locator(".war-reading").first();assert.equal(await reading.evaluate(el=>el.open),false);
    await reading.locator("summary").focus();await page.keyboard.press("Enter");assert.equal(await reading.evaluate(el=>el.open),true);
    const text=await reading.innerText();assert.match(text,/不判定多空/);assert.match(text,/內容尚未獨立查證/);assert.match(text,/不是可信度或多空評分/);assert.match(text,/確認原文日期與反面證據/);
    assert.equal(await page.locator("#warEvents img").count(),0);assert.match(await page.locator("#warEvents").innerText(),/快照尚無判讀提示/);
    const noHits=page.locator(".war-reading").last();await noHits.locator("summary").click();assert.match(await noHits.innerText(),/未命中既有用語規則；不代表內容可信/);
    assert.equal(await page.locator("#warEvents article").first().getByText("下一步怎麼核對？",{exact:true}).count(),0);assert.doesNotMatch(await page.locator("#warEvents").innerText(),/undefined/);
    assert.ok(await reading.locator("summary").evaluate(el=>el.getBoundingClientRect().height>=44));assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
    await page.locator("#warRoomPanel").screenshot({path:path.join(out,`${width}-fixture.png`)});
    assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(mutations,[]);assert.deepEqual(errors,[]);await context.close();
  }
});

test("war headline folding preserves original sources, mixed-type filters and stock research links", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","war-grouping");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]){
    const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[];page.on("pageerror",e=>errors.push(e.message));
    const items=Array.from({length:6},(_,i)=>({id:String(i),source:i===0?"cna":i<3?"ptt":i===3?"ltn":"TWSE",kind:i===0||i===3?"news":i<3?"social":"official",provider:i<3?i===0?"中央社":"PTT Stock":"其他來源",title:i<3?(i===0?"":"Re: [新聞] ")+"台積電公布九月份營收成長百分之十":i===3?"台積電否認取得最新大型客戶訂單":"官方公告"+i,published_at:"2026-10-24T04:00:00Z",fetched_at:"2026-10-24T05:00:00Z",related_symbols:["2330.TW"],verification:i===0?"媒體報導，請核對原文":"未查證",source_status:i===2?"cached_after_failure":"available",check_next:"核對公告與原文",topic:"財報營收",url:i<3?(i===0?"https://www.cna.com.tw/news/afe/202610240001.aspx":"https://www.ptt.cc/bbs/Stock/M.123.A.AB"+i+".html"):"https://data.gov.tw/dataset/18415"}));
    const groups=[{member_keys:["cna:0","ptt:1","ptt:2"],methods:["same_normalized_title_48h"]},...items.slice(3).map(i=>({member_keys:[i.source+":"+i.id],methods:["single"]}))];
    await page.route("**/api/research/war-room?**",r=>r.fulfill({status:200,contentType:"application/json",body:JSON.stringify({items,counts:{news:2,social:2,official:2},mentions:[],sources:[],note:"非熱度",headline_groups:{groups,note:"僅標題整理"}})}));
    await page.route("**/api/chart?**",r=>r.fulfill({status:503,contentType:"application/json",body:'{"error":"offline test"}'}));
    await page.goto(baseUrl+"/?view=war-room#war-room");await page.waitForFunction(()=>_warData!==null);assert.ok(await page.locator("#warFold").isVisible());
    assert.match(await page.locator("#warSummary").innerText(),/6 則原始標題 → 4 組/);assert.equal(await page.locator("#warEvents article").count(),3);
    await page.locator("#warMore").click();assert.equal(await page.locator("#warEvents article").count(),4);
    const folded=page.locator("#warEvents article").filter({has:page.locator(".war-originals")});
    assert.match(await folded.innerText(),/3 則 · 2 個來源平台/);assert.match(await folded.innerText(),/有來源需核對／保留舊快照/);
    await folded.locator(".war-originals > summary").click();assert.equal(await folded.locator(".war-originals a").count(),3);assert.match(await folded.innerText(),/來源平台數不是獨立證據數/);
    await page.locator("#warKind").selectOption("social");assert.equal(await page.locator("#warEvents article").count(),1);assert.match(await page.locator("#warSummary").innerText(),/2 則原始標題 → 1 組/);assert.doesNotMatch(await page.locator("#warEvents h3").innerText(),/^台積電/);
    await page.locator("#warKind").selectOption("official");assert.equal(await page.locator("#warEvents article").count(),2);
    await page.locator("#warKind").selectOption("");await page.locator("#warFold").uncheck();assert.match(await page.locator("#warSummary").innerText(),/6 則原始標題 → 6 組/);await page.locator("#warMore").click();assert.equal(await page.locator("#warEvents article").count(),6);
    await page.locator("#warFold").check();assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
    await page.locator("#warRoomPanel").screenshot({path:path.join(out,`${width}-fixture.png`)});
    await page.locator("#warEvents").getByRole("button",{name:"研究 2330.TW",exact:true}).first().click();assert.equal(await page.locator("#researchSymbolInput").inputValue(),"2330.TW");
    assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(errors,[]);await context.close();
  }
});

test("war room separates public claims, keeps failed source state and never posts holdings", async () => {
  const fs=require("node:fs"),out=path.join(projectRoot,"test-results","war-room");fs.mkdirSync(out,{recursive:true});
  for(const width of [320,390,1440]) {
    const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage();let refreshed=false,posted;const errors=[];
    page.on("pageerror",e=>errors.push(e.message));
    await page.route("**/api/research/war-room?**",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({counts:{official:1,news:1,social:1},mentions:[{symbol:"2330.TW",name:"測試公司",count_24h:2}],note:"不是全市場熱度；不含推文。",sources:[{provider:"PTT Stock",status:refreshed?"cached_after_failure":"available",fetched_at:"2026-10-23T01:00:00Z",url:"https://www.ptt.cc/bbs/Stock/index.html"}],items:["social","news","official"].map((kind,i)=>({kind,provider:kind,title:i===0?'<img src=x onerror=alert(1)> 未查證說法':"公開事件"+i,topic:"其他事件",published_at:"2026-10-23T01:00:00Z",fetched_at:"2026-10-23T02:00:00Z",source_status:"available",verification:"請核對原文",check_next:"核對公告",related_symbols:i===0?[]:["2330.TW"],url:i===0?"javascript:alert(1)":"https://www.cna.com.tw/news/afe/202610230001.aspx"}))})}));
    await page.route("**/api/research/war-room/refresh",route=>{posted=route.request().postDataJSON();refreshed=true;return route.fulfill({status:200,contentType:"application/json",body:'{"status":"partial_or_failed"}'});});
    await page.goto(baseUrl);await page.locator("#warRoomPanel > summary").click();
    await page.waitForFunction(()=>document.querySelector("#warEvents article"));
    await page.locator("#warScope").selectOption("all");
    assert.equal(await page.locator("#warEvents article").count(),3);
    assert.match(await page.locator("#warEvents").innerText(),/社群發言 · 未查證/);
    assert.equal(await page.locator("#warEvents img").count(),0);
    assert.equal(await page.locator('#warEvents a[href^="javascript:"]').count(),0);
    await page.locator("#warScope").selectOption("related");assert.equal(await page.locator("#warEvents article").count(),2);
    await page.locator("#warKind").selectOption("social");assert.match(await page.locator("#warEvents").innerText(),/不代表沒有消息/);
    await page.locator("#warKind").selectOption("");await page.locator("#warScope").selectOption("all");
    await page.locator("#warRefresh").click();await page.waitForFunction(()=>!document.querySelector("#warRefresh").disabled);
    assert.deepEqual(posted,{sources:["cna","ltn","ptt"]});assert.match(await page.locator("#warStatus").innerText(),/部分來源更新失敗/);
    await page.locator("#warRoomPanel > details > summary").click();assert.match(await page.locator("#warSources").innerText(),/保留舊快照/);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);
    await page.screenshot({path:path.join(out,`${width}-fixture.png`),fullPage:true});assert.deepEqual(errors,[]);await context.close();
  }
});

test("industry scoring shows weights, peer counts and factor contributions and saves the full configuration", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true,acceptDownloads:true});const page=await context.newPage();const errors=[];let criteria;page.on("pageerror",error=>errors.push(error.message));
  const weights={quality:50,growth:20,value:20,defensive:10},labels={quality:"獲利率",growth:"營收成長",value:"官方估值",defensive:"負債防禦"};
  const ranking={version:"industry-percentile-v1",weights,normalized_weights_pct:weights,minimum_peers:5,peer_groups:[{market:"TWSE",sector_code:"24",eligible_count:7}],peer_basis:"同市場同產業，硬條件前建立同業群",formula:"同分平均名次",limitations:"非買進推薦，不供歷史回測"};
  const row={symbol:"2330.TW",name:"測試公司",family_label:"一般業",metrics:{op_margin_pct:20,pe:10,pb:1,yoy_pct:10,ytd_pct:5,liabilities_assets_pct:30},dates:{income_period_end:"2026-06-30"},reasons:[],checks:[],source_refs:{},rank:{status:"available",score:70,peer_count:7,peer_group:{market:"TWSE",sector_code:"24",income_period_end:"2026-06-30",revenue_period:"2026-09"},factors:Object.fromEntries(Object.keys(weights).map(key=>[key,{label:labels[key],score:70,normalized_weight_pct:weights[key],contribution:70*weights[key]/100,metrics:[{metric:"op_margin_pct",raw:20,percentile:70,direction:"higher_better"}]}]))}};
  function data(){return{run_id:"b".repeat(64),created_at:"2026-10-20T12:00:00Z",criteria,ranking,method:"產業內研究分數",universe_total:1,accepted_total:1,rejected_total:0,exclusions:{},reason_labels:{},sources:{},view:"accepted",offset:0,items:[row]};}
  await page.route("**/api/research/screens",route=>{criteria=route.request().postDataJSON();return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify(data())});});
  await page.route("**/api/research/screens/**/export",route=>route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({...data(),accepted:[row],rejected:[]})}));
  await page.goto(baseUrl);await page.getByRole("tab",{name:"股票池"}).click();assert.equal(await page.locator("#screenSort").inputValue(),"symbol");await page.locator("#screenAdvancedOptions > summary").click();await page.locator("#screenRankMode").selectOption("industry");assert.equal(await page.locator("#screenSort").inputValue(),"score_desc");
  await page.locator("#screenWeightOptions summary").click();for(const [id,value] of [["Quality",50],["Growth",20],["Value",20],["Defensive",10]])await page.locator("#screenWeight"+id).fill(String(value));
  await page.locator("#screenRunBtn").click();await page.waitForFunction(()=>document.querySelector("#screenStatus").textContent.includes("產業內研究評分"));assert.equal(criteria.rank_mode,"industry");assert.equal(criteria.weight_quality,50);await page.locator("#screenFullTable > summary").click();assert.match(await page.locator("#screenTbody").innerText(),/70.00.*同業 7 家/s);
  await page.locator("#screenTbody").getByRole("button",{name:"理由／來源"}).click();assert.match(await page.locator("#screenRowDetail").innerText(),/正規化權重 50.00% · 貢獻 35.00/);assert.match(await page.locator("#screenRowDetail").innerText(),/同業百分位 70.00/);
  await page.locator("#screenSavedTools > summary").click();await page.getByRole("button",{name:"儲存條件",exact:true}).click();await page.locator("#screenWeightQuality").fill("60");assert.match(await page.locator("#screenStatus").innerText(),/條件已修改/);await page.getByRole("button",{name:"讀取條件",exact:true}).click();assert.equal(await page.locator("#screenWeightQuality").inputValue(),"50");assert.equal(await page.locator("#screenRankMode").inputValue(),"industry");
  const waiting=page.waitForEvent("download");await page.locator("#screenExportBtn").click();const download=await waiting;const exported=JSON.parse(require("node:fs").readFileSync(await download.path(),"utf8"));assert.equal(exported.criteria.weight_quality,50);assert.equal(exported.ranking.version,"industry-percentile-v1");assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);await context.close();
});

test("named screening strategies survive reload, restore weights, and delete only after confirmation", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});const page=await context.newPage();await page.goto(baseUrl);await page.getByRole("tab",{name:"股票池"}).click();
  await page.locator("#screenSavedTools > summary").click();await page.locator("#screenStrategyName").fill("穩健條件 <研究>");await page.locator("#screenMinYoy").fill("10");await page.getByRole("button",{name:"儲存條件",exact:true}).click();
  await page.locator("#screenStrategyName").fill("成長條件");await page.locator("#screenMinYoy").fill("30");await page.getByRole("button",{name:"儲存條件",exact:true}).click();assert.equal(await page.locator("#screenStrategySelect option").count(),3);
  await page.reload();await page.getByRole("tab",{name:"股票池"}).click();await page.locator("#screenSavedTools > summary").click();await page.locator("#screenStrategySelect").selectOption("穩健條件 <研究>");await page.getByRole("button",{name:"讀取條件",exact:true}).click();assert.equal(await page.locator("#screenMinYoy").inputValue(),"10");assert.equal(await page.locator("#screenStrategyName").inputValue(),"穩健條件 <研究>");
  page.once("dialog",dialog=>dialog.dismiss());await page.getByRole("button",{name:"刪除所選策略"}).click();assert.equal(await page.locator("#screenStrategySelect option").count(),3);
  page.once("dialog",dialog=>dialog.accept());await page.getByRole("button",{name:"刪除所選策略"}).click();assert.equal(await page.locator("#screenStrategySelect option").count(),2);assert.equal(await page.locator("#screenMinYoy").inputValue(),"10");assert.match(await page.locator("#screenStatus").innerText(),/固定查詢結果與目前表單均保留/);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));await context.close();
});

test("fixed-run comparison records recent runs and pins versions while paging", async () => {
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true});const page=await context.newPage();const errors=[],reads=[];let posts=0;const leftId="c".repeat(64),rightId="d".repeat(64);page.on("pageerror",error=>errors.push(error.message));
  const row={symbol:"2330.TW",name:"測試公司",family_label:"一般業",metrics:{eps:2},dates:{},reasons:[],checks:[],source_refs:{}};
  await page.route("**/api/research/screens",route=>{posts++;return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({run_id:posts===1?leftId:rightId,created_at:"2026-10-22T12:00:00Z",criteria:route.request().postDataJSON(),universe_total:52,accepted_total:posts===1?51:52,rejected_total:posts===1?1:0,exclusions:{},reason_labels:{},sources:{},method:"固定查詢",view:"accepted",offset:0,items:[row]})});});
  await page.route("**/api/research/compare?**",route=>{const url=new URL(route.request().url()),view=url.searchParams.get("view"),offset=Number(url.searchParams.get("offset"));reads.push({left:url.searchParams.get("left"),right:url.searchParams.get("right"),view,offset});const count=view==="entered"?51:1;
    return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({left:{run_id:leftId,created_at:"2026-10-20T12:00:00Z"},right:{run_id:rightId,created_at:"2026-10-22T12:00:00Z"},counts:{entered:51,exited:1,common:1},criteria_changes:[{field:"min_eps",left:0,right:1}],source_changes:[],same_ranking_model:false,same_weights:false,same_peer_membership:false,left_reason_labels:{threshold_eps:"累計 EPS 未達條件"},right_reason_labels:{},view,offset,total:count,note:"不是報酬或策略績效。",items:Array.from({length:Math.min(50,count-offset)},(_,i)=>({symbol:String(2000+offset+i)+".TW",name:"公司"+(offset+i),left:{status:"rejected",position:null,score:null,reasons:["threshold_eps"]},right:{status:"accepted",position:offset+i+1,score:null,reasons:[]},position_change:null,score_change:null,metric_changes:[]}))})});});
  await page.goto(baseUrl);await page.getByRole("tab",{name:"股票池"}).click();await page.locator("#screenRunBtn").click();await page.waitForFunction(()=>_screenRun&&_screenRun.run_id==="c".repeat(64)&&!_screenBusy);await page.locator("#screenComparePanel > summary").click();await page.getByRole("button",{name:"目前結果設為左側"}).click();await page.locator("#screenAdvancedOptions > summary").click();await page.locator("#screenMinEps").fill("1");await page.locator("#screenRunBtn").click();await page.waitForFunction(()=>_screenRun.run_id==="d".repeat(64)&&!_screenBusy);await page.getByRole("button",{name:"目前結果設為右側"}).click();await page.locator("#screenCompareBtn").click();await page.waitForFunction(()=>document.querySelector("#screenCompareSummary").textContent.includes("新增 51"));assert.match(await page.locator("#screenCompareTbody").innerText(),/累計 EPS 未達條件/);
  await page.locator("#screenCompareLeft").selectOption(rightId);assert.match(await page.locator("#screenCompareStatus").innerText(),/版本已變更/);await page.locator("#screenCompareNext").click();await page.waitForFunction(()=>document.querySelector("#screenComparePage").textContent.includes("51–51"));assert.equal(reads.at(-1).left,leftId);assert.equal(reads.at(-1).right,rightId);assert.equal(posts,2);
  await page.locator("#screenCompareLeft").selectOption(leftId);await page.locator("#screenCompareView").selectOption("common");await page.waitForFunction(()=>_screenComparison.view==="common"&&!_screenCompareBusy);assert.equal(reads.at(-1).offset,0);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
  await page.reload();await page.getByRole("tab",{name:"股票池"}).click();assert.equal(await page.locator("#screenCompareLeft option").count(),3);assert.deepEqual(errors,[]);await context.close();
});

test("research refresh reports partial failure and reloads retained source dates", async () => {
  const context = await browser.newContext();
  const page = await context.newPage();
  let posted = false, polls = 0, coverageLoads = 0;
  await page.route("**/api/research/refresh", route => {posted=true;return route.fulfill({status:202,contentType:"application/json",body:'{"status":"refresh started"}'});});
  await page.route("**/api/research/status", route => route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({status:posted&&++polls===1?"refreshing":"ready",last_exit_code:posted?1:null})}));
  await page.route("**/api/research/coverage", route => {coverageLoads++;return route.fulfill({status:200,contentType:"application/json",body:JSON.stringify({markets:{TWSE:{status:"loaded",record_count:1,source_reported_date:"2026-10-05"}}})});});
  await page.route("**/api/research/universe?**", route => route.fulfill({status:200,contentType:"application/json",body:'{"total":0,"items":[]}'}));
  await page.route("**/api/research/revenue?**", route => route.fulfill({status:200,contentType:"application/json",body:'{"universe_total":0,"screened_total":0,"items":[]}'}));
  await page.goto(baseUrl);
  await page.getByRole("tab",{name:"股票池"}).click();
  await page.waitForFunction(()=>document.querySelector("#universeCoverage")?.textContent.includes("2026-10-05"));
  await page.locator("#researchSourceCoverage > summary").click();await page.getByRole("button",{name:"更新台股研究資料"}).click();
  await page.waitForFunction(()=>document.querySelector("#researchRefreshStatus")?.textContent.includes("部分來源更新失敗"));
  await page.waitForTimeout(100);
  assert.ok(coverageLoads >= 2);
  assert.match(await page.locator("#universeCoverage").textContent(), /2026-10-05/);
  assert.equal(await page.locator("#researchRefreshBtn").isDisabled(), false);
  await context.close();
});

test("stock universe shows source coverage and opens a company chart", async () => {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.route("**/api/research/coverage", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ ready: true, markets: {
    TWSE: { status: "loaded", record_count: 1095, source_reported_date: "2026-10-04", fetched_at: "2026-10-05T13:41:45Z" },
    TPEx: { status: "loaded", record_count: 892, source_reported_date: "2026-10-05", fetched_at: "2026-10-05T13:41:45Z" },
    US: { status: "not_loaded", record_count: 0 },
  } }) }));
  await page.route("**/api/research/universe?**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ total: 1, items: [
    { symbol: "2330.TW", name: "台積電", market: "TWSE", currency: "TWD", sector_code: "24", security_type: "company" },
  ], limit: 50, offset: 0 }) }));
  await page.route("**/api/research/revenue?**", (route) => route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({
    universe_total: 2, screened_total: 1, excluded: { missing_revenue: 1, missing_yoy: 0, below_yoy: 0, missing_ytd: 0, below_ytd: 0 },
    snapshots: { TWSE: { revenue_snapshot_id: 7, period: "2026-08", source_reported_date: "2026-09-17", fetched_at: "2026-10-06T14:33:49Z" }, TPEx: { revenue_snapshot_id: 8, period: "2026-07", source_reported_date: "2026-08-17", fetched_at: "2026-10-06T14:33:50Z" } },
    items: [{ symbol: "2330.TW", name: "台積電", market: "TWSE", period: "2026-08", yoy_pct: 53.32, ytd_pct: 39.26 }], limit: 50, offset: 0, backtest_eligible: false,
  }) }));
  await page.route("**/api/chart?**", (route) => {
    const timestamp = Array.from({ length: 30 }, (_, i) => 1750000000 + i * 86400);
    const close = timestamp.map((_, i) => 100 + i);
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ chart: { result: [{
      meta: { exchangeTimezoneName: "Asia/Taipei" }, timestamp,
      indicators: { quote: [{ open: close, high: close.map((n) => n + 1), low: close.map((n) => n - 1), close, volume: close.map(() => 1000) }] },
    }] } }) });
  });
  await page.goto(baseUrl);
  await page.getByRole("tab", { name: "股票池" }).click();
  await page.locator("#researchSourceCoverage > summary").click();
  await page.getByText("來源日期 2026-10-04", { exact: false }).waitFor();
  assert.match(await page.locator("#universeCoverage").innerText(), /1,095.*892.*尚未接入/s);
  await page.locator("#legacyRevenue > summary").click();
  await page.waitForFunction(() => document.querySelector("#revenueSourceMeta")?.textContent.includes("2026-08"));
  assert.match(await page.locator("#revenueSourceMeta").innerText(), /資料月份不同/);
  assert.match(await page.locator("#revenueExclusions").innerText(), /無營收列 1/);
  await page.locator("#revenueMinYoy").fill("20");
  await page.getByRole("button", { name: "套用條件" }).click();
  assert.match(await page.locator("#revenueTbody").innerText(), /53.32%/);
  await page.locator("#companyDirectory > summary").click();
  await page.locator("#universeQuery").fill("2330");
  await page.getByRole("button", { name: "搜尋股票池" }).click();
  await page.getByRole("region", { name: "股票池資料表，可左右捲動" }).getByRole("button", { name: "查看 2330.TW K 線" }).click();
  await page.waitForFunction(() => document.querySelector("#researchMeta")?.textContent.startsWith("2330.TW ·"));
  assert.equal(await page.locator("#researchSymbolInput").inputValue(), "2330.TW");
  const sizes = await page.evaluate(() => ({ viewport: innerWidth, content: document.documentElement.scrollWidth }));
  assert.ok(sizes.content <= sizes.viewport + 2, JSON.stringify(sizes));
  assert.deepEqual(errors, []);
  await context.close();
});
