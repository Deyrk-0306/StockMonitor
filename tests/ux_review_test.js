// Read-only live visual review. Uses clean browser contexts; never edits holdings.
const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');

(async () => {
  const base = process.env.STOCKMONITOR_UX_URL || 'http://127.0.0.1:8732';
  const out = path.resolve(__dirname, '../test-results/ux-review');
  fs.mkdirSync(out, { recursive: true });
  const browser = await chromium.launch({ headless: true, ...(process.platform === 'win32' ? { channel: 'msedge' } : {}) });
  const report = [];
  try {
    for (const viewport of [{ width: 1440, height: 960 }, { width: 390, height: 844 }]) {
      const context = await browser.newContext({ viewport, isMobile: viewport.width < 500 });
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      // Protect real portfolio state and do not invoke costly refresh/LLM endpoints.
      await page.route('**/*', route => {
        const request = route.request();
        if (new URL(request.url()).origin !== new URL(base).origin) return route.abort();
        const localRiskDiagnostic = request.method() === 'POST' && new URL(request.url()).pathname === '/api/research/portfolio-risk';
        if (!['GET', 'HEAD'].includes(request.method()) && !localRiskDiagnostic) return route.abort();
        return route.continue();
      });
      await page.goto(base);
      await page.locator('#dailyBriefTitle').waitFor();
      for (const name of ['總覽', '股票池', '個股研究', '持股']) {
        await page.getByRole('tab', { name, exact: true }).click();
        await page.waitForTimeout(400);
        if (name === '持股') {
          if (await page.locator('#riskLoadHistory').isChecked()) throw new Error('History fetch must remain off');
          await page.locator('#riskRun').click();
          await page.waitForFunction(() => !document.querySelector('#riskRun').disabled);
          if (!await page.locator('#riskResult').innerText()) throw new Error('Local risk diagnostic did not render');
        }
        const metrics = await page.evaluate(() => {
          const visible = element => {
            const r = element.getBoundingClientRect();
            const style = getComputedStyle(element);
            for (let parent = element.parentElement; parent; parent = parent.parentElement) {
              if (parent.tagName === 'DETAILS' && !parent.open) {
                const summary = parent.querySelector(':scope > summary');
                if (!summary || !summary.contains(element)) return false;
              }
            }
            return r.width > 0 && r.height > 0 && style.visibility !== 'hidden';
          };
          return {
            title: document.title,
            pageHeight: document.documentElement.scrollHeight,
            horizontalOverflow: document.documentElement.scrollWidth > innerWidth + 2,
            headings: [...document.querySelectorAll('h1,h2,h3,.sect,.cb-title')].filter(visible).map(e => e.textContent.trim()),
            smallTargets: [...document.querySelectorAll('button,summary,input,select,[role="tab"]')].filter(visible).map(e => {
              const r = e.getBoundingClientRect();
              return { text: (e.getAttribute('aria-label') || e.textContent || e.id).trim().slice(0, 70), width: r.width, height: r.height };
            }).filter(r => r.width < 44 || r.height < 44),
            portfolioLocalStorage: localStorage.getItem('SM_PORTFOLIO'),
            riskRendered: !!document.querySelector('#riskResult')?.textContent.trim(),
          };
        });
        report.push({ viewport, name, ...metrics, errors: [...errors] });
        await page.screenshot({ path: path.join(out, `${viewport.width}-${name}.png`), fullPage: true });
        await page.screenshot({ path: path.join(out, `${viewport.width}-${name}-viewport.png`), fullPage: false });
      }
      await context.close();
    }
    fs.writeFileSync(path.join(out, 'review.json'), JSON.stringify(report, null, 2));
    console.log(JSON.stringify(report.map(({ viewport, name, pageHeight, horizontalOverflow, smallTargets, errors }) =>
      ({ width: viewport.width, name, pageHeight, horizontalOverflow, smallTargetCount: smallTargets.length, errors })), null, 2));
    if (report.some(r => r.errors.length || r.horizontalOverflow || r.portfolioLocalStorage !== null)) process.exitCode = 1;
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
