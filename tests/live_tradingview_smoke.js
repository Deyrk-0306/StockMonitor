// Explicit public AAPL widget QA. No account login, private holdings or orders.
const {chromium}=require("playwright"),fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
  const base="http://127.0.0.1:8732",out=path.resolve(__dirname,"../test-results/tradingview"),symbol=process.env.STOCKMONITOR_TV_TEST_SYMBOL||"AAPL";if(!["AAPL","3680.TWO","2330.TW"].includes(symbol))throw new Error("Only public QA examples permitted");const key=symbol.toLowerCase().replace(/\./g,"-");fs.mkdirSync(out,{recursive:true});
  const browser=await chromium.launch({headless:true,...(process.platform==="win32"?{channel:"msedge"}:{})});
  try{
    const context=await browser.newContext({viewport:{width:1440,height:1000}}),page=await context.newPage(),requests=[];page.on("request",r=>{if(new URL(r.url()).origin!==base)requests.push(r.url())});
    await page.goto(base);await page.getByRole("tab",{name:"個股研究",exact:true}).click();await page.locator("#researchSymbolInput").fill(symbol);await page.locator("#tvChartPanel > summary").click();if(symbol==="AAPL")await page.locator("#tvMarket").selectOption("NASDAQ");assert.equal(requests.length,0);await page.locator("#tvConsent").check();await page.locator("#tvLoad").click();await page.locator("#tvFrame").waitFor();
    const frame=await page.locator("#tvFrame").contentFrame();await frame.locator("canvas").first().waitFor({timeout:45000});await page.waitForTimeout(10000);
    assert.equal(await frame.locator("body").evaluate(()=>{try{return !!window.parent.document.body}catch{return false}}),false);
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));await page.locator("#tvChartPanel").screenshot({path:path.join(out,`1440-live-${key}.png`)});
    const result={symbol:await page.evaluate(()=>_tvTarget),frameHost:new URL(await page.locator("#tvFrame").getAttribute("src")).hostname,canvasCount:await frame.locator("canvas").count(),parentAccess:false,externalRequests:requests.length,status:await page.locator("#tvStatus").innerText(),portfolioWritten:await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")!==null)};
    assert.equal(result.portfolioWritten,false);await page.locator("#tvChartPanel > summary").click();await page.locator("#tvFrame").waitFor({state:"detached"});assert.equal(await page.locator("#tvFrame").count(),0);fs.writeFileSync(path.join(out,`live-report-${key}.json`),JSON.stringify(result,null,2));console.log(JSON.stringify(result,null,2));await context.close();
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
