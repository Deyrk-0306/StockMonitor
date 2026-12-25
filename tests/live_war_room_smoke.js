// Explicit public-feed update; never touches holdings, external browser pages or AI.
const {chromium}=require("playwright");
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
  const base="http://127.0.0.1:8732",out=path.resolve(__dirname,"../test-results/war-room");fs.mkdirSync(out,{recursive:true});
  const health=await(await fetch(base+"/api/health")).json();assert.equal(health.api_version,15);
  const browser=await chromium.launch({headless:true,...(process.platform==="win32"?{channel:"msedge"}:{})}),report=[];
  try{
    for(const width of [390,1440]){
      const context=await browser.newContext({viewport:{width,height:960}}),page=await context.newPage(),errors=[];
      page.on("pageerror",e=>errors.push(e.message));
      await page.route("**/*",route=>{
        const r=route.request(),u=new URL(r.url());if(u.origin!==base)return route.abort();
        if(!["GET","HEAD"].includes(r.method())&&u.pathname!=="/api/research/war-room/refresh")return route.abort();
        return route.continue();
      });
      await page.goto(base);await page.locator("#warRoomPanel > summary").click();
      await page.waitForFunction(()=>_warData!==null);
      if(width===390&&process.env.STOCKMONITOR_WAR_READ_ONLY!=="1"){await page.locator("#warRefresh").click();await page.waitForFunction(()=>!document.querySelector("#warRefresh").disabled,{},{timeout:55000});}
      await page.locator("#warScope").selectOption("all");assert.ok(await page.locator("#warEvents article").count()>0);
      assert.ok(await page.evaluate(()=>_warData.items.every(i=>i.reading_guide?.method==="headline-reading-v1"&&i.reading_guide.sentiment.status==="not_assessed"&&i.reading_guide.fact_status==="not_verified")));
      const first=page.locator("#warEvents article").first();
      if(await first.locator(".war-originals").count())await first.locator(".war-originals > summary").click();
      const reading=first.locator(".war-reading").first();await reading.locator("summary").click();assert.match(await reading.innerText(),/內容尚未獨立查證/);
      await page.locator("#warRoomPanel > details > summary").click();
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);
      assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);
      await page.locator("#warRoomPanel").screenshot({path:path.join(out,`${width}-live.png`)});
      report.push(await page.evaluate(()=>({width:innerWidth,items:_warData.items.length,groups:_warData.headline_groups?.group_count,folded:_warData.headline_groups?.folded_count,readingGuides:_warData.items.filter(i=>i.reading_guide?.method==="headline-reading-v1").length,counts:_warData.counts,sources:_warData.sources.map(s=>({id:s.id,status:s.status})),status:document.querySelector("#warStatus").textContent,errors:[],portfolioWritten:localStorage.getItem("SM_PORTFOLIO")!==null})));
      await page.locator("#warScope").selectOption("related");assert.ok(await page.locator("#warEvents").innerText());
      await context.close();
    }
    fs.writeFileSync(path.join(out,"live-report.json"),JSON.stringify(report,null,2));console.log(JSON.stringify(report,null,2));
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
