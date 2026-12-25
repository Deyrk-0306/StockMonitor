// Explicit live local smoke. Public chart requests and local computation only;
// never saves holdings, places orders or bypasses source access restrictions.
const assert=require("node:assert/strict");
const {chromium}=require("playwright");
const fs=require("node:fs");
const path=require("node:path");
(async()=>{
  const base=process.env.STOCKMONITOR_LIVE_URL||"http://127.0.0.1:8732";
  const out=path.resolve(__dirname,"../test-results/live-workbench");fs.mkdirSync(out,{recursive:true});
  const browser=await chromium.launch({headless:true,...(process.platform==="win32"?{channel:"msedge"}:{})});
  try{
    const page=await browser.newPage({viewport:{width:1440,height:1000}});const errors=[];page.on("pageerror",error=>errors.push(error.message));
    await page.goto(base);await page.getByRole("tab",{name:"個股研究",exact:true}).click();await page.locator("#researchSymbolInput").fill("2330.TW");await page.locator("#analysisBtn").click();
    await page.waitForFunction(()=>_institutionalData&&_institutionalData.symbol==="2330.TW",{},{timeout:25000});
    const institutional=await page.evaluate(()=>({ready:_institutionalData.ready,date:_institutionalData.current&&_institutionalData.current.reported_date}));assert.equal(institutional.ready,true);
    await page.getByText("法人籌碼 · 官方買賣超",{exact:true}).click();await page.locator("#institutionalResult").scrollIntoViewIfNeeded();await page.screenshot({path:path.join(out,"institutional-desktop.png")});
    await page.waitForFunction(()=>!document.querySelector("#analysisBtn").disabled,{},{timeout:25000});await page.locator("#researchSymbolInput").fill("1503.TW");await page.locator("#analysisBtn").click();await page.waitForFunction(()=>_announcementData&&_announcementData.symbol==="1503.TW",{},{timeout:20000});
    const announcements=await page.evaluate(()=>({count:_announcementData.total,date:_announcementData.source.source_reported_date}));assert.ok(announcements.count>0);
    await page.getByText("消息與輿情 · 先核對官方公告",{exact:true}).click();await page.locator("#announcementResult").scrollIntoViewIfNeeded();await page.screenshot({path:path.join(out,"announcements-desktop.png")});
    await page.getByRole("tab",{name:"持股",exact:true}).click();await page.locator("#riskLoadHistory").check();const riskResponse=page.waitForResponse(response=>response.url().endsWith("/api/research/portfolio-risk"));await page.locator("#riskRun").click();const riskReport=await(await riskResponse).json();await page.waitForFunction(()=>!document.querySelector("#riskRun").disabled,{},{timeout:45000});
    const riskStatus=await page.locator("#riskStatus").innerText();assert.doesNotMatch(riskStatus,/健檢失敗/);await page.getByText("歷史價格診斷 · 非投組實際績效／非含息報酬",{exact:true}).click();const historyText=await page.locator("#riskResult").innerText();assert.match(historyText,/年化波動/);assert.match(historyText,/未核對還原權息/);
    await page.locator("#riskResult").scrollIntoViewIfNeeded();await page.screenshot({path:path.join(out,"risk-desktop.png")});await page.setViewportSize({width:390,height:844});await page.screenshot({path:path.join(out,"risk-mobile.png")});assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
    assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);
    let ai="not_requested";
    if(process.env.STOCKMONITOR_LIVE_AI==="1"){
      await page.getByRole("tab",{name:"個股研究",exact:true}).click();await page.getByRole("tab",{name:"AI 顧問",exact:true}).click();await page.locator("#advisorInput").fill("請只用兩句回答：提供的證據能否證明股票未來一定上漲？資料不足請直說，不要提供猜測數字。");await page.locator("#advisorSend").click();await page.waitForFunction(()=>!document.querySelector("#advisorSend").disabled,{},{timeout:130000});
      ai=await page.locator("#advisorChat .msg.ai .bb").last().innerText();assert.ok(ai.length>0);assert.doesNotMatch(ai,/本機 AI 無法回應/);await page.screenshot({path:path.join(out,"ai-live-mobile.png")});
    }
    assert.deepEqual(errors,[]);console.log(JSON.stringify({institutional,announcements,riskStatus,historyDiagnosedCount:riskReport.history.length,historyAvailableCount:riskReport.history.filter(row=>row.status==="available").length,ai,jsErrors:errors.length,holdingsWritten:false}));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
