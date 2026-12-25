// Opt-in live test: exactly one cloud summary, built only from public local data.
// Run manually; never part of the ordinary browser/unit suite.
const {chromium}=require("playwright"),assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
(async()=>{
 const base="http://127.0.0.1:8732",out=path.resolve(__dirname,"../test-results/codex-support");fs.mkdirSync(out,{recursive:true});
 assert.equal((await(await fetch(base+"/api/health")).json()).api_version,15);
 const browser=await chromium.launch({headless:true,...(process.platform==="win32"?{channel:"msedge"}:{})});
 try{
  const context=await browser.newContext({viewport:{width:390,height:960}}),page=await context.newPage(),errors=[],sent=[];
  page.on("pageerror",e=>errors.push(e.message));
  await page.route("**/*",r=>{const q=r.request(),u=new URL(q.url());if(u.origin!==base)return r.abort();if(!["GET","HEAD"].includes(q.method())){if(!["/api/research/codex/preview","/api/research/codex/summary"].includes(u.pathname))return r.abort();sent.push({path:u.pathname,body:q.postDataJSON()});}return r.continue()});
  await page.goto(base);await page.getByRole("tab",{name:"個股研究",exact:true}).click();await page.getByRole("tab",{name:"AI 顧問",exact:true}).click();
  await page.locator("#codexSupport > summary").click();await page.waitForFunction(()=>_codexAvailable===true);
  await page.locator("#codexSymbol").fill("2330.TW");await page.locator("#codexPreviewBtn").click();await page.waitForFunction(()=>_codexPreview&&_codexPreview.ready&&!_codexBusy);
  assert.ok(await page.locator("#codexRun").isDisabled());
  if(process.env.STOCKMONITOR_CODEX_PREVIEW_ONLY==="1"){
    assert.ok(await page.evaluate(()=>Object.prototype.hasOwnProperty.call(_codexPreview.packet.financials.valuation.values,"dividend_yield_pct")));
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
    await page.locator("#codexSupport").screenshot({path:path.join(out,"390-preview-only.png")});
    console.log(JSON.stringify({mode:"preview-only",cloudCalls:0,errors}));await context.close();return;
  }
  await page.locator("#codexConsent").check();await page.locator("#codexRun").click();
  await page.waitForFunction(()=>!_codexBusy,{},{timeout:110000});
  const answer=await page.locator("#codexAnswer").innerText(),status=await page.locator("#codexStatus").innerText();
  assert.ok(answer.length>40,status);assert.equal(sent.filter(r=>r.path.endsWith("/summary")).length,1);
  assert.deepEqual(Object.keys(sent[1].body).sort(),["consent","packet_id","symbol","task"]);
  assert.equal(await page.locator("#codexConsent").isChecked(),false);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);
  await page.locator("#codexSupport").screenshot({path:path.join(out,"390-live.png")});
  const report={status,answer,packet:await page.evaluate(()=>_codexPreview.packet),sent,errors,portfolioWritten:false};
  fs.writeFileSync(path.join(out,"live-report.json"),JSON.stringify(report,null,2));console.log(JSON.stringify({status,answerCharacters:answer.length,cloudCalls:1,errors,portfolioWritten:false}));await context.close();
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
