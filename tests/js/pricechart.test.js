// The Pulse price charts' maths and data handling, run on the real code from dashboard.html (no browser needed).
// Run: node tests/js/pricechart.test.js
const fs = require('fs'), path = require('path'), assert = require('assert');
const html = fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard.html'), 'utf8');
const start = html.indexOf('// ── Pulse price charts'), end = html.indexOf('/** The Price Chart tab:');
assert.ok(start > 0 && end > start, 'pulse chart code found');
const code = html.slice(start, end);

let calls = [];
const store = {};
const sandbox = {
  api: async url => { calls.push(url); return sandbox._reply(url); },
  _reply: () => [],
  localStorage: { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = String(v); } },
  escapeHtml: s => String(s), document: {}, Date, Math, JSON, Map, Set, Number, String, Array, isFinite, Object,
};
const fn = new Function(...Object.keys(sandbox), code + `
  return {lwTime, fpx, pxPrecision, pxBars, px52, indSMA, indEMA, indRSI, indMACD, indBoll, indLevels, pxIndOn, pxIndSave, PX_IND, _pxCache};`);
const P = fn(...Object.values(sandbox));

let passed = 0;
const test = async (name, f) => { await f(); passed++; console.log('  ok  ' + name); };
const near = (a, b, e = 1e-9) => assert.ok(Math.abs(a - b) < e, `${a} ≈ ${b}`);

(async () => {
  await test('intraday times are kept as the exchange wrote them; days stay as text', () => {
    assert.strictEqual(P.lwTime('2026-12-07'), '2026-12-07');
    assert.strictEqual(P.lwTime('2026-12-07 09:35'), Date.UTC(2026, 11, 7, 9, 35) / 1000);
  });
  await test('cheap prices keep 4 decimals, others 2', () => {
    assert.strictEqual(P.fpx(3.14159), '3.1416'); assert.strictEqual(P.fpx(183.155), '183.16'); assert.strictEqual(P.fpx(4210.5), '4,210.50'); assert.strictEqual(P.fpx(null), '--');
    assert.strictEqual(P.pxPrecision(2.5), 4); assert.strictEqual(P.pxPrecision(25), 2);
  });
  await test('simple moving average', () => {
    const v = P.indSMA([1, 2, 3, 4, 5], 3); assert.deepStrictEqual(v.slice(0, 2), [null, null]); near(v[2], 2); near(v[4], 4);
  });
  await test('exponential moving average starts from the simple average', () => {
    const v = P.indEMA([2, 4, 6, 8], 3); near(v[2], 4); near(v[3], 8 * 0.5 + 4 * 0.5);
  });
  await test('RSI is 100 when prices only rise, and between 0 and 100 otherwise', () => {
    const up = P.indRSI(Array.from({length: 30}, (_, i) => 10 + i)); assert.strictEqual(up[29], 100); assert.strictEqual(up[5], null);
    const mixed = P.indRSI(Array.from({length: 60}, (_, i) => 50 + Math.sin(i) * 5)); mixed.filter(x => x != null).forEach(x => assert.ok(x >= 0 && x <= 100));
  });
  await test('Bollinger bands sit two standard deviations either side of the 20-day average', () => {
    const c = Array.from({length: 25}, (_, i) => (i % 2 ? 11 : 9)); const b = P.indBoll(c);
    near(b.mid[24], c.slice(5).reduce((a, x) => a + x, 0) / 20); assert.ok(b.up[24] > b.mid[24] && b.lo[24] < b.mid[24]);
    near(b.up[24] - b.mid[24], b.mid[24] - b.lo[24]);
  });
  await test('MACD signal line waits for 9 values', () => {
    const {m, sig} = P.indMACD(Array.from({length: 60}, (_, i) => 100 + i));
    assert.strictEqual(m[24], null); assert.notStrictEqual(m[25], null); assert.strictEqual(sig.findIndex(x => x != null), 25 + 8);
  });
  await test('support and resistance are the nearest turning points below and above today', () => {
    const bars = [10, 11, 12, 13, 14, 20, 14, 13, 12, 11, 10, 5, 10, 11, 12, 13, 14, 15, 15, 15, 15].map(x => ({close: x, high: x, low: x}));
    const lv = P.indLevels(bars, 15); assert.strictEqual(lv.res, 20); assert.strictEqual(lv.sup, 5);
    assert.deepStrictEqual(P.indLevels(bars.slice(0, 4), 15), {res: null, sup: null});
  });
  await test('daily charts fetch two years and show only the period chosen; 3Y and 5Y fetch ten', async () => {
    const days = []; const d = new Date(); d.setDate(d.getDate() - 521);
    for (let i = 0; i < 520; i++) { d.setDate(d.getDate() + 1); days.push({date: d.toISOString().slice(0, 10), close: 100 + i, high: 101 + i, low: 99 + i}); }
    sandbox._reply = url => url.includes('period=2y') || url.includes('period=10y') ? days : [];
    calls = [];
    const r = await P.pxBars('GC=F', '3mo');
    assert.ok(calls[0].endsWith('/api/stocks/GC%3DF/price-history?period=2y'), calls[0]);
    assert.strictEqual(r.bars.length, 520); assert.ok(r.from > 400 && r.from < 470, 'about 3 months shown: ' + r.from);
    await P.pxBars('GC=F', '1y'); assert.strictEqual(calls.length, 1, 'second period comes from the kept prices');
    await P.pxBars('GC=F', '5y'); assert.ok(calls[1].endsWith('period=10y'));
    const w = await P.px52('GC=F'); assert.strictEqual(w.high, 101 + 519); assert.strictEqual(w.low, 99 + 268);
    sandbox._reply = () => days.slice(0, 300); for (const k in P._pxCache) delete P._pxCache[k];
    const old = await P.pxBars('OLD', '3mo'); assert.strictEqual(old.from, 300 - 64, 'prices that stopped long ago: the last 3 months of them');
  });
  await test('intraday periods are fetched as asked and shown whole', async () => {
    sandbox._reply = () => [{date: '2026-12-07 09:30', close: 1}, {date: '2026-12-07 09:35', close: 2}];
    calls = []; const r = await P.pxBars('NVDA', '1d');
    assert.ok(calls[0].endsWith('period=1d')); assert.strictEqual(r.from, 0); assert.strictEqual(r.intraday, true);
  });
  await test('the indicators on at first are the AUTO ones; a choice is remembered', () => {
    assert.deepStrictEqual([...P.pxIndOn()].sort(), ['cross', 'sma200', 'sma50', 'sr', 'trend', 'vol', 'w52']);
    P.pxIndSave(new Set(['rsi', 'w52', 'nonsense'])); assert.deepStrictEqual([...P.pxIndOn()].sort(), ['rsi', 'w52']);
    store['aym-indicators'] = 'not json'; assert.ok(P.pxIndOn().has('sma50'), 'bad saved value falls back to the AUTO set');
  });

  // The commodity window picks the right companies
  const c0 = html.indexOf('function comCompanyKey(c){'), c1 = html.indexOf('let cmSeq = 0;');
  const comKey = new Function(html.slice(c0, c1) + 'return comCompanyKey;')();
  await test('each commodity finds its group of companies', () => {
    const k = (name, category) => comKey({name, category});
    assert.strictEqual(k('Gold', 'precious_metals'), 'gold'); assert.strictEqual(k('Micro Silver', 'precious_metals'), 'silver');
    assert.strictEqual(k('Crude Oil (WTI)', 'energy'), 'oil'); assert.strictEqual(k('Henry Hub Gas', 'energy'), 'gas');
    assert.strictEqual(k('Copper', 'metals'), 'copper'); assert.strictEqual(k('Iron Ore', 'metals'), 'steel');
    assert.strictEqual(k('Corn', 'agriculture'), 'agriculture'); assert.strictEqual(k('Coffee (Arabica)', 'softs'), 'softs');
    assert.strictEqual(k('Lean Hogs', 'livestock'), 'livestock'); assert.strictEqual(k('Platinum', 'precious_metals'), 'mining');
    assert.strictEqual(k('Something new', 'unknown'), null);
  });
  const groups = new Set([...html.matchAll(/commodity:'([a-z_]+)'/g)].map(m => m[1]));
  await test('every group a commodity can point to has companies', () => {
    ['gold', 'silver', 'copper', 'aluminium', 'steel', 'mining', 'lithium', 'uranium', 'gas', 'oil', 'timber', 'livestock', 'crypto', 'water', 'shipping', 'softs', 'agriculture', 'clean_energy', 'physical_ai']
      .forEach(g => assert.ok(groups.has(g), g));
  });
  console.log(`\n${passed} passed`);
})().catch(e => { console.error(e); process.exit(1); });
