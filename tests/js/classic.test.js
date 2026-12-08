// The Classic chart style (dashboard.html): colours, bars, lines, doughnuts, and which charts it leaves alone.
// Run: node tests/js/classic.test.js
const fs = require('fs'), path = require('path'), assert = require('assert');
const html = fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard.html'), 'utf8');
const a = html.indexOf('// ── Classic chart style'), b = html.indexOf('const mkC=');
assert.ok(a > 0 && b > a, 'Classic code found');
const made = [];
const Chart = function (ctx, cfg) { this.cfg = cfg; made.push(cfg); };
Chart.register = () => {};
const K = new Function('Chart', html.slice(a, b) + '\nreturn {CLASSIC, clsParse, clsColor, classicCfg, ClassicChart};')(Chart);

let n = 0; const test = (name, f) => { f(); n++; console.log('  ok  ' + name); };

test('colours are read from #rgb, #rrggbb and rgba()', () => {
  assert.deepStrictEqual(K.clsParse('#fff'), [255, 255, 255, 1]);
  assert.deepStrictEqual(K.clsParse('rgba(0,230,118,0.7)'), [0, 230, 118, 0.7]);
  assert.strictEqual(K.clsParse('transparent'), null);
});
test('greens stay green and reds stay red (up/down, Buy/Sell), keeping their see-through level', () => {
  assert.strictEqual(K.clsColor('rgba(0,230,118,0.7)'), 'rgba(34,197,94,0.7)');
  assert.strictEqual(K.clsColor('#ff4444'), K.CLASSIC.dn);
});
test('Classic colours are kept exactly (legends in the page match)', () => {
  assert.strictEqual(K.clsColor('#a78bfa'), '#a78bfa'); assert.strictEqual(K.clsColor('rgba(79,142,247,0.5)'), 'rgba(79,142,247,0.5)');
});
test('bright yellows, purples and cyans become the calm Classic family; greys are left alone', () => {
  assert.strictEqual(K.clsColor('#ffc800'), K.CLASSIC.slate);
  assert.strictEqual(K.clsColor('#a55eea'), K.CLASSIC.violet);
  assert.strictEqual(K.clsColor('#00d4ff'), K.CLASSIC.cyan);
  assert.strictEqual(K.clsColor('#9aa3b0'), '#9aa3b0');
});
test('bars are rounded with a soft gradient, and only the value axis keeps faint grid lines', () => {
  const cfg = K.classicCfg({type: 'bar', data: {datasets: [{data: [1, 2], backgroundColor: '#4f8ef7', borderRadius: 4}]},
    options: {scales: {x: {grid: {color: 'red'}}, y: {grid: {color: 'red'}, ticks: {callback: v => v}}}}}, 'vol-c');
  const ds = cfg.data.datasets[0];
  assert.strictEqual(ds.borderRadius, 6); assert.strictEqual(typeof ds.backgroundColor, 'function');
  assert.strictEqual(cfg.options.scales.x.grid.display, false); assert.strictEqual(cfg.options.scales.y.grid.color, K.CLASSIC.grid);
  assert.strictEqual(typeof cfg.options.scales.y.ticks.callback, 'function', 'tick labels keep their own format');
  assert.strictEqual(cfg.options.plugins.tooltip.backgroundColor, '#111827');
});
test('a list of bar colours (green and red for gain and loss) stays a list', () => {
  const cfg = K.classicCfg({type: 'bar', data: {datasets: [{data: [1, -1], backgroundColor: ['rgba(0,230,118,0.7)', 'rgba(255,68,68,0.7)']}]}}, 'inc-c');
  assert.deepStrictEqual(cfg.data.datasets[0].backgroundColor, ['rgba(34,197,94,0.7)', 'rgba(239,68,68,0.7)']);
});
test('horizontal bars keep the grid on the value axis (x)', () => {
  const cfg = K.classicCfg({type: 'bar', data: {datasets: [{data: [1]}]}, options: {indexAxis: 'y', scales: {x: {}, y: {grid: {display: false}}}}}, 'mktcap-c');
  assert.strictEqual(cfg.options.scales.x.grid.color, K.CLASSIC.grid); assert.strictEqual(cfg.options.scales.y.grid.display, false);
});
test('filled lines get a fade in their own colour; dashed comparison lines stay dashed', () => {
  const cfg = K.classicCfg({type: 'line', data: {datasets: [{data: [1], borderColor: '#00e676', fill: true, backgroundColor: 'rgba(0,230,118,0.08)', tension: 0.1},
    {data: [1], borderColor: '#ffc800', borderDash: [6, 4]}]}}, 'period-c');
  const [p, s] = cfg.data.datasets;
  assert.strictEqual(typeof p.backgroundColor, 'function'); assert.strictEqual(p.borderColor, K.CLASSIC.up); assert.strictEqual(p.tension, 0.25);
  assert.deepStrictEqual(s.borderDash, [6, 4]); assert.strictEqual(s.borderColor, K.CLASSIC.slate);
});
test('doughnuts get a thin ring with small gaps', () => {
  const cfg = K.classicCfg({type: 'doughnut', data: {datasets: [{data: [1, 2], backgroundColor: ['#4f8ef7', '#a78bfa'], borderWidth: 2}]}, options: {cutout: '60%'}}, 'bs-c');
  assert.strictEqual(cfg.options.cutout, '72%'); assert.strictEqual(cfg.data.datasets[0].borderWidth, 0); assert.strictEqual(cfg.data.datasets[0].spacing, 2);
});
test('the forecast chart (Pulse) is left exactly as it is', () => {
  const cfg = {type: 'line', data: {datasets: [{data: [1], borderColor: '#00d26a'}]}};
  const before = JSON.stringify(cfg); K.classicCfg(cfg, 'pred-c'); assert.strictEqual(JSON.stringify(cfg), before);
});
test('every chart is made through ClassicChart', () => {
  K.ClassicChart({canvas: {id: 'txm-c'}}, {type: 'bar', data: {datasets: [{data: [1], backgroundColor: '#4f8ef7'}]}});
  assert.strictEqual(typeof made[made.length - 1].data.datasets[0].backgroundColor, 'function');
  const direct = (html.match(/new Chart\(/g) || []).length;
  assert.strictEqual(direct, 1, 'only ClassicChart itself calls new Chart');
});
console.log(`\n${n} passed`);
