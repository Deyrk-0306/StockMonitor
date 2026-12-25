// Production port: read only. Never seed, restore, void or commit private records.
const {chromium}=require("playwright"),assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
(async()=>{
  const base="http://127.0.0.1:8732",out=path.resolve(__dirname,"../test-results/ledger-ui");fs.mkdirSync(out,{recursive:true});
  const browser=await chromium.launch({headless:true,...(process.platform==="win32"?{channel:"msedge"}:{})}),report=[];
  try{
    for(const width of [390,1440]){
      const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[],writes=[];
      page.on("pageerror",e=>errors.push(e.message));
      await page.route("**/*",route=>{const request=route.request();if(new URL(request.url()).origin!==base)return route.abort();if(!["GET","HEAD"].includes(request.method())){writes.push(request.method());return route.abort()}return route.continue()});
      await page.goto(base+"/?view=holdings#ledger");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);
      assert.ok(await page.locator("#ledgerPanel").isVisible());assert.equal(await page.locator("#ledgerPanel").evaluate(el=>el.open),true);assert.ok(await page.locator("#ledgerCommit").isDisabled());
      await page.locator("#ledgerValuationPanel > summary").click();await page.locator("#ledgerValueRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerValueRun").disabled);assert.ok(await page.locator("#ledgerValueStatus").innerText());
      await page.locator("#ledgerHistoryPanel > summary").click();await page.locator("#ledgerHistoryRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerHistoryRun").disabled);assert.ok(await page.locator("#ledgerHistoryStatus").innerText());assert.ok(!/重建未完成/.test(await page.locator("#ledgerHistoryStatus").innerText()));
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);assert.deepEqual(writes,[]);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);
      const result=await page.evaluate(()=>({width:innerWidth,version:_ledgerData.version,record_count:_ledgerData.record_count,valuationStatus:document.querySelector("#ledgerValueStatus").textContent,historyStatus:document.querySelector("#ledgerHistoryStatus").textContent,historyHasPlot:!!document.querySelector("#ledgerHistoryResult svg"),errors:[],writes:0,portfolioWritten:false}));report.push(result);
      if(result.record_count===0)await page.locator("#ledgerPanel").screenshot({path:path.join(out,`${width}-live-empty.png`)});
      await context.close();
    }
    fs.writeFileSync(path.join(out,"live-readonly-report.json"),JSON.stringify(report,null,2));console.log(JSON.stringify(report,null,2));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
