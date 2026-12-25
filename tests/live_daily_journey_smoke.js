// Real local screening snapshots and public chart reads; no AI or holdings writes.
const {chromium}=require("playwright");
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
(async()=>{
  const base="http://127.0.0.1:8732",out=path.resolve(__dirname,"../test-results/daily-journey");fs.mkdirSync(out,{recursive:true});
  const browser=await chromium.launch({headless:true,...(process.platform==="win32"?{channel:"msedge"}:{})}),report=[];
  try{
    for(const width of [390,1440]){
      const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[],writes=[];
      page.on("pageerror",e=>errors.push(e.message));
      await page.route("**/*",route=>{
        const request=route.request(),url=new URL(request.url());if(url.origin!==base)return route.abort();
        if(!["GET","HEAD"].includes(request.method())){
          if(request.method()!=="POST"||url.pathname!=="/api/research/screens")return route.abort();
          writes.push(url.pathname);
        }
        return route.continue();
      });
      await page.goto(base+"/?view=home#daily-brief");await page.locator("#dailyBriefBuild").click();
      await page.waitForFunction(()=>!document.querySelector("#dailyBriefBuild").disabled,{},{timeout:30000});
      assert.ok(await page.locator("#dailyBriefCards article").count()>0,await page.locator("#dailyBriefStatus").innerText());
      const button=page.locator("#dailyBriefCards article").first().locator("button[data-symbol]"),symbol=await button.getAttribute("data-symbol");
      await button.click();assert.equal(await page.locator("#dailyResearchContext").isVisible(),true);
      assert.match(await page.locator("#dailyResearchContext").innerText(),/不是同一版本/);
      await page.waitForFunction(()=>!document.querySelector("#analysisBtn").disabled,{},{timeout:30000});
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));
      await page.screenshot({path:path.join(out,`${width}-live.png`),fullPage:false});
      const result=await page.evaluate(()=>({width:innerWidth,run:_dailyResearchContext.run_id,symbol:_dailyResearchContext.row.symbol,chartLoaded:!!_lastAnalysis,chartStatus:document.querySelector("#researchMeta").textContent,errors:[],portfolioWritten:localStorage.getItem("SM_PORTFOLIO")!==null}));
      await page.getByRole("button",{name:"返回研究清單",exact:true}).click();await page.waitForFunction(s=>document.activeElement?.dataset.symbol===s,symbol);
      assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);assert.deepEqual(errors,[]);assert.deepEqual(writes,["/api/research/screens"]);
      report.push(result);await context.close();
    }
    fs.writeFileSync(path.join(out,"live-report.json"),JSON.stringify(report,null,2));console.log(JSON.stringify(report,null,2));
  }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1});
