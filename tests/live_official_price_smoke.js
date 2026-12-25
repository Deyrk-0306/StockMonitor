// Production app: update public TWSE data only. No private ledger mutations.
const {chromium}=require("playwright"),assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
(async()=>{
  const base="http://127.0.0.1:8732",out=path.resolve(__dirname,"../test-results/official-price-live");fs.mkdirSync(out,{recursive:true});
  const browser=await chromium.launch({headless:true,...(process.platform==="win32"?{channel:"msedge"}:{})}),report=[];
  try{
    for(const width of [390,1440]){
      const context=await browser.newContext({viewport:{width,height:1000}}),page=await context.newPage(),errors=[],writes=[];page.on("pageerror",e=>errors.push(e.message));
      await page.route("**/*",route=>{const req=route.request(),url=new URL(req.url());if(url.origin!==base)return route.abort();if(!["GET","HEAD"].includes(req.method())){assert.equal(url.pathname,"/api/research/official-price/update");assert.deepEqual(req.postDataJSON(),{symbol:"2330.TW",month:"2026-10",consent_public_symbol:true});writes.push(url.pathname)}return route.continue()});
      await page.goto(base+"/?view=holdings#ledger-history");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);const revision=await page.evaluate(()=>_ledgerData.revision);
      await page.locator("#officialPricePanel > summary").click();await page.locator("#officialPriceSymbol").fill("2330.TW");await page.locator("#officialPriceMonth").fill("2026-10");assert.equal(await page.locator("#officialPriceUpdate").isDisabled(),true);
      await page.locator("#officialPriceConsent").check();await page.locator("#officialPriceUpdate").click();await page.waitForFunction(()=>!_officialPriceBusy,{},{timeout:30000});assert.match(await page.locator("#officialPriceStatus").innerText(),/已保存|沿用相同快照/);
      const response=await page.request.get(base+"/api/research/official-price?symbol=2330.TW&month=2026-10"),data=await response.json();assert.equal(data.status,"saved_official_month");assert.ok(data.rows.length>0&&data.rows.length<=31);assert.ok(data.rows.every(r=>r.date.startsWith("2026-10-")&&(r.close===null||Number(r.close)>0)));
      await page.locator("#officialPriceResult summary").click();assert.equal(await page.locator("#officialPriceResult img").count(),0);assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);assert.equal(await page.evaluate(()=>_ledgerData.revision),revision);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);
      // Only the public source panel is captured, never the private summary.
      await page.locator("#officialPricePanel").screenshot({path:path.join(out,`${width}-twse-2330-202610.png`)});
      report.push({width,symbol:data.symbol,month:data.month,snapshotId:data.snapshot_id,rows:data.rows.length,lastRow:data.rows.at(-1),fetchedAt:data.fetched_at,publicSourceUpdates:writes.length,privateLedgerWrites:0,errors:[]});await context.close();
    }
    const reference=await(await fetch(base+"/api/research/official-price?symbol=0050.TW&month=2025-06")).json();
    if(reference.status==="saved_official_month")fs.writeFileSync(path.join(out,"0050-202506-reference.json"),JSON.stringify({symbol:reference.symbol,month:reference.month,snapshotId:reference.snapshot_id,sourceUrl:reference.source_url,fetchedAt:reference.fetched_at,rowCount:reference.rows.length,annotatedRows:reference.rows.filter(r=>r.annotation)},null,2));
    fs.writeFileSync(path.join(out,"report.json"),JSON.stringify(report,null,2));console.log(JSON.stringify(report,null,2));
  }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
