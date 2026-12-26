const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const projectRoot = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(projectRoot, "index.html"), "utf8");
const match = html.match(/<script>([\s\S]*?)<\/script>/);
assert.ok(match, "index.html must contain the dashboard script");

global.window = {
  __STOCKMONITOR_TEST__: true,
  location: {
    protocol: "http:",
    hostname: "127.0.0.1",
    origin: "http://127.0.0.1:8732",
  },
};
global.document = {};
global.navigator = {};
vm.runInThisContext(match[1], { filename: "index.html:inline-script" });

assert.equal(finiteNumber(null), null);
assert.equal(finiteNumber(""), null);
assert.equal(finiteNumber("  "), null);
assert.equal(finiteNumber("NaN"), null);
assert.equal(finiteNumber("12.5"), 12.5);

const missingQuote = recalcHolding({ cost: 10, qty: 2, price: null });
assert.equal(missingQuote.cost_total, 20);
assert.equal(missingQuote.market_value, null);
assert.equal(missingQuote.pnl_total, null);

const valued = recalcHolding({ cost: 10, qty: 2, price: 15 });
assert.equal(valued.market_value, 30);
assert.equal(valued.pnl_total, 10);
assert.equal(valued.pnl_pct, 50);

const merged = mergePortfolio(
  [{ symbol: "AAPL", name: "我的 Apple", cost: 100, qty: 3, currency: "USD" }],
  [{ symbol: "AAPL", name: "Apple Inc.", price: 120, currency: null }],
)[0];
assert.equal(merged.name, "我的 Apple");
assert.equal(merged.cost, 100);
assert.equal(merged.qty, 3);
assert.equal(merged.market_value, 360);
assert.equal(merged.currency, "USD");

DATA = { holdings: [], fx_rates: { usd_twd: 32 } };
assert.equal(toTwd(10, "USD"), 320);
assert.equal(toTwd(10, "TWD"), 10);
DATA.fx_rates.usd_twd = null;
assert.equal(toTwd(10, "USD"), null);
assert.equal(money(-5, "TWD"), "-NT$5");
assert.equal(money(null, "USD"), "--");

_localPortfolio = [
  { symbol: "AAPL" },
  { symbol: "" },
  { symbol: "../bad" },
];
assert.deepEqual(portfolioPositions().map((holding) => holding.symbol), ["AAPL"]);

const exported = JSON.stringify([{ symbol: "aapl", name: "Apple", qty: 2, cost: 100, note: "test", price: 999 }]);
const imported = parsePortfolioImport(exported);
assert.deepEqual(imported, [{ symbol: "AAPL", name: "Apple", qty: 2, cost: 100, note: "test", currency: "USD" }]);
assert.deepEqual(parsePortfolioImport("[]"), []);
assert.throws(() => parsePortfolioImport("{"), /JSON 格式無效/);
assert.throws(() => parsePortfolioImport("{}"), /JSON 陣列/);
assert.throws(() => parsePortfolioImport(JSON.stringify([{ symbol: "AAPL", qty: -1, cost: 1 }])), /零以上/);
assert.throws(() => parsePortfolioImport(JSON.stringify([{ symbol: "AAPL", qty: 1, cost: "" }])), /零以上/);
assert.throws(() => parsePortfolioImport(JSON.stringify([{ symbol: "AAPL", qty: 1, cost: 1 }, { symbol: "aapl", qty: 2, cost: 2 }])), /不可重複/);
assert.throws(() => parsePortfolioImport(JSON.stringify([{ symbol: "../bad", qty: 1, cost: 1 }])), /代號無效/);
assert.throws(() => parsePortfolioImport(JSON.stringify([{ symbol: "AAPL", name: {}, qty: 1, cost: 1 }])), /格式無效/);
assert.equal(offlineSnapshotLabel(), "離線快照 · 日期未知");

assert.equal(normalizeResearchSymbol(" nvda "), "NVDA");
assert.equal(normalizeResearchSymbol("3680.two"), "3680.TWO");
assert.equal(normalizeResearchSymbol("../bad"), null);
// Same Wilder RSI as scripts/agent/tools.py, so the chart and the agent never disagree.
const rsi = rsiSeries(Array.from({ length: 60 }, (_, i) => 100 + ((i * 37) % 23) - ((i * 11) % 17) + i * 0.3));
assert.equal(rsi.length, 46);
assert.deepEqual([rsiSeries(Array(20).fill(100)).at(-1), rsiSeries([...Array(20).keys()]).at(-1), rsiSeries([1, 2]).length], [50, 100, 0]);
assert.equal(rsi.at(-1).toFixed(4), "58.3955");
assert.deepEqual(movingAverage([1, 2, 3, 4], 3), [null, null, 2, 3]);
assert.deepEqual(parseMaPeriods("60, 5、20 20"), [5, 20, 60]);
for (const bad of ["", "abc", "1", "481", "5.5", "2,3,4,5,6,7,8"]) assert.equal(parseMaPeriods(bad), null);
_granvilleData = { symbol: "X", rows: [1, 2, 3, 4, 5].map((close, i) => ({ time: i + 1, close })) };
const maView = { symbol: "X", daily: true, rows: [{ time: 4, close: 4 }, { time: 5, close: 5 }] };
const maStored = global.localStorage;
global.localStorage = { getItem: () => "2,4,20" };
assert.deepEqual(maLines(maView).map((line) => line.values), [[3.5, 4.5], [2.5, 3.5], [null, null]]);
assert.deepEqual(maLines({ ...maView, daily: false })[0].values, [null, 4.5]);
global.localStorage = maStored;
_granvilleData = null;
const chartFixture = {
  meta: { exchangeTimezoneName: "Asia/Taipei" },
  timestamp: [1760000000, 1760086400, 1760172800],
  indicators: { quote: [{ open: [10, null, 12], high: [11, null, 13], low: [9, null, 11], close: [10.5, null, 12.5], volume: [1000, 2000, null] }] },
};
const rows = chartRows(chartFixture, "1d");
assert.equal(rows.length, 2);
assert.equal(rows[0].volume, 1000);
assert.equal(rows[1].volume, null);
assert.match(rows[0].date, /\d{4}/);
assert.doesNotMatch(rows[0].date, /:/);
assert.match(chartRows(chartFixture, "15m")[0].date, /:/);

const granvilleOptions = { period: 20, extreme: 10, touch: 1 };
const descending = Array.from({length: 40}, (_, i) => 140-i);
const rising = Array.from({length: 40}, (_, i) => 80+i);
const scenarios = [
  [1, descending.concat(Array(25).fill(90), 92)],
  [2, rising.concat(115, 110, 105, 104, 115)],
  [3, rising.concat(118, 115, 114, 113, 116)],
  [4, Array(40).fill(100).concat(70)],
];
for (const [id, closes] of scenarios) {
  const result = granvilleSignals(closes, granvilleOptions);
  assert.equal(result.ready, true);
  assert.equal(result.rules.find(rule => rule.id === id).matched, true, `buy rule ${id}`);
  const mirrored = granvilleSignals(closes.map(value => 200-value), granvilleOptions);
  assert.equal(mirrored.rules.find(rule => rule.id === id+4).matched, true, `sell rule ${id+4}`);
}
assert.equal(granvilleSignals(Array(29).fill(100), granvilleOptions).ready, false);
assert.equal(granvilleSignals(Array(40).fill(100).concat(null), granvilleOptions).ready, false);
assert.equal(granvilleSignals(Array(40).fill(100), {...granvilleOptions, touch: 5, extreme: 2}).ready, false);
assert.equal(granvilleSignals(Array(40).fill(100), granvilleOptions).rules.some(rule => rule.matched), false);
const marketDay = {meta:{exchangeTimezoneName:"Asia/Taipei",currentTradingPeriod:{regular:{end:Date.parse("2026-10-06T05:30:00Z")/1000}}},timestamp:[Date.parse("2026-10-05T01:00:00Z")/1000,Date.parse("2026-10-06T01:00:00Z")/1000],indicators:{quote:[{close:[100,110]}]}};
assert.equal(granvilleDailyData(marketDay, Date.parse("2026-10-06T04:00:00Z")).rows.length, 1);
assert.equal(granvilleDailyData(marketDay, Date.parse("2026-10-06T06:00:00Z")).rows.length, 2);
assert.throws(() => granvilleDailyData({...marketDay,timestamp:[marketDay.timestamp[0],marketDay.timestamp[0]]}), /時間順序/);
process.stdout.write("frontend logic tests passed\n");
