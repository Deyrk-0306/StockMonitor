// Real saved public quotes + synthetic book in an isolated server/DB.
// Never touch port 8732's private ledger; never call a market provider or model.
const {spawn}=require("node:child_process"),{chromium}=require("playwright"),net=require("node:net"),fs=require("node:fs"),os=require("node:os"),path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
  const root=path.resolve(__dirname,".."),out=path.join(root,"test-results","ledger-history-live");fs.mkdirSync(out,{recursive:true});
  const temp=fs.mkdtempSync(path.join(os.tmpdir(),"stockmonitor-history-")),listener=net.createServer();await new Promise(resolve=>listener.listen(0,"127.0.0.1",resolve));const port=listener.address().port;await new Promise(resolve=>listener.close(resolve));
  const base="http://127.0.0.1:"+port,child=spawn(process.env.STOCKMONITOR_PYTHON||"python",["scripts/api_server.py"],{cwd:root,env:{...process.env,STOCKMONITOR_PORT:String(port),STOCKMONITOR_LEDGER_DB:path.join(temp,"synthetic.sqlite3")},stdio:"ignore",windowsHide:true});let browser;
  try{
    let healthy=false;for(let i=0;i<100;i++){try{const response=await fetch(base+"/api/health");healthy=response.ok}catch{}if(healthy)break;await new Promise(resolve=>setTimeout(resolve,100))}assert.ok(healthy,"isolated server unavailable");
    const today=new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Taipei"}).format(new Date());
    function dayAgo(n){const date=new Date(today+"T00:00:00Z");date.setUTCDate(date.getUTCDate()-n);return date.toISOString().slice(0,10)}
    async function add(kind,days,fields){const response=await fetch(base+"/api/ledger/preview",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({action:"append",payload:{kind,date:dayAgo(days),currency:"TWD",...fields}})}),preview=await response.json();assert.ok(response.ok,JSON.stringify(preview));const body=Object.fromEntries(["action","payload","revision","preview_id"].map(key=>[key,preview[key]]));const committed=await fetch(base+"/api/ledger/commit",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({...body,consent:true})});assert.ok(committed.ok,await committed.text())}
    await add("opening_cash",60,{amount:"1000",note:"SYNTHETIC TEST BOOK"});await add("opening_position",60,{symbol:"2330.TW",quantity:"2",amount:"100"});await add("opening_position",60,{symbol:"3680.TWO",quantity:"1",amount:"100"});
    await add("deposit",50,{amount:"200"});await add("sell",40,{symbol:"2330.TW",quantity:"1",price:"120"});await add("fee",30,{amount:"2"});await add("dividend",20,{symbol:"2330.TW",amount:"10"});await add("fx",10,{amount:"100",to_currency:"USD",to_amount:"3",note:"SYNTHETIC recorded exchange"});
    const before=await(await fetch(base+"/api/ledger")).json(),history=await(await fetch(base+"/api/ledger/history")).json();assert.equal(before.record_count,8);assert.equal(history.day_count,60);assert.ok(history.priced_day_count>0,JSON.stringify(history.symbol_statuses));assert.ok(history.priced_day_count<history.day_count,"missing dates must remain missing");assert.deepEqual(history.excluded_currencies,["USD"]);assert.ok(history.sources.every(s=>s.snapshot_id&&s.source_url.startsWith("https://query1.finance.yahoo.com/")));
    browser=await chromium.launch({headless:true,...(process.platform==="win32"?{channel:"msedge"}:{})});const reports=[];
    for(const width of [390,1440]){
      const context=await browser.newContext({viewport:{width,height:1000}}),page=await context.newPage(),errors=[],writes=[],external=[];page.on("pageerror",e=>errors.push(e.message));
      await page.route("**/*",route=>{const req=route.request();if(new URL(req.url()).origin!==base){external.push(req.url());return route.abort()}if(!["GET","HEAD"].includes(req.method())){writes.push(req.method());return route.abort()}return route.continue()});
      await page.goto(base+"/?view=holdings#ledger-history");await page.waitForFunction(()=>_ledgerData&&!_ledgerBusy);await page.locator("#ledgerHistoryRun").click();await page.waitForFunction(()=>!document.querySelector("#ledgerHistoryRun").disabled);assert.match(await page.locator("#ledgerHistoryStatus").innerText(),/已重建本帳本台幣部分/);assert.ok(await page.locator("#ledgerHistoryResult svg circle").count()>0);
      // Capture the viewport with the real sticky navigation present, not a long
      // element image that can place the sticky nav halfway through the chart.
      await page.locator("#ledgerHistoryPanel").evaluate(el=>{el.style.scrollMarginTop="180px";el.scrollIntoView({block:"start"})});await page.screenshot({path:path.join(out,`${width}-saved-public-quotes.png`)});
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2));assert.deepEqual(errors,[]);assert.deepEqual(writes,[]);assert.deepEqual(external,[]);assert.equal(await page.evaluate(()=>localStorage.getItem("SM_PORTFOLIO")),null);
      reports.push({width,syntheticBook:true,days:history.day_count,pricedDays:history.priced_day_count,sourceSnapshots:history.sources.map(s=>({symbol:s.symbol,id:s.snapshot_id,fetchedAt:s.fetched_at})),officialPriceChecks:history.price_crosscheck?.counts,officialSnapshots:history.price_crosscheck?.sources.map(s=>({symbol:s.symbol,month:s.month,id:s.snapshot_id})),errors:[],writes:0,externalRequests:0});await context.close();
    }
    assert.equal((await(await fetch(base+"/api/ledger")).json()).revision,before.revision);fs.writeFileSync(path.join(out,"report.json"),JSON.stringify(reports,null,2));console.log(JSON.stringify(reports,null,2));
  }finally{if(browser)await browser.close();child.kill()}
})().catch(error=>{console.error(error);process.exitCode=1});
