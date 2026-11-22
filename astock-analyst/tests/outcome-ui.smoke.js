// tests/outcome-ui.smoke.js — T11「历史命中率」卡片的降级与不亮绿验证
//
// 关键纪律：**完全显式构造 payload**，不读 sequoia-service/data 下任何文件。
// 上次 picks smoke 依赖生产 JSON「恰好有没有某字段」，产物一更新就假红；
// 本文件从 fs 读的只有 picks.html 的脚本源码，所有后端响应都是本文件里的 fixture。
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '..', 'public', 'picks.html'), 'utf8');
const m = html.match(/<script(?![^>]*src=)[^>]*>([\s\S]*?)<\/script>/);
if (!m) { console.error('FAIL 找不到 picks.html 内联脚本'); process.exit(1); }
const code = m[1];
const freshCode = fs.readFileSync(path.join(__dirname, '..', 'public', 'freshness.js'), 'utf8');

function el(id) {
  return {
    id, _html: '', textContent: '', value: '', className: '', dataset: {}, style: {},
    classList: { add() {}, remove() {} },
    set innerHTML(v) { this._html = v; },
    get innerHTML() { return this._html; },
    querySelectorAll() { return []; }, appendChild() {}
  };
}
const nodes = {};
['pkStatus', 'pkCaveat', 'pkVerdict', 'caveatList', 'pkKpis', 'picksBody',
 'pickDetail', 'methodBox', 'pkSwitch', 'pkSwitchNotice', 'rollBox', 'rollCard',
 'pkFreshBanner', 'recentBox'].forEach(k => { nodes[k] = el(k); });

const document = {
  getElementById: id => nodes[id] || el(id),
  querySelectorAll: () => [], querySelector: () => null,
  createElement: () => el('tmp'), body: { insertBefore() {}, firstChild: null }
};

// 加载时的 fetch 用一份极简合成 payload，绝不碰生产 data/
const BOOT = {
  ok: true, date: '2026-11-18', picks: [], factors: [],
  freshness: { status: 'stale', reason: '测试夹具' },
  evidenceGate: { basis: 'tiered-impact', passed: false, level: 'fail' }
};
const sandbox = {
  document, console,
  fetch: () => Promise.resolve({ json: () => Promise.resolve(BOOT) }),
  MiloNav: { mount() {} },
  location: { hash: '', search: '' },
  window: { innerHeight: 800, pageYOffset: 0, scrollTo() {}, location: { search: '' } },
  setTimeout, clearTimeout,
  Math, JSON, Number, String, Object, Array, isNaN, URLSearchParams, encodeURIComponent
};
vm.createContext(sandbox);
vm.runInContext(freshCode, sandbox, { filename: 'freshness.js' });
vm.runInContext(code, sandbox, { filename: 'picks.inline.js' });

let fail = 0;
function ok(cond, label, extra) {
  console.log((cond ? 'PASS ' : 'FAIL ') + label + (extra ? '  ' + extra : ''));
  if (!cond) fail++;
}
const strip = s => String(s || '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();

function kpiWith(stats) {
  sandbox.renderKpis({ validation: {}, oos: {}, factors: [], outcomeStats: stats });
  return strip(nodes.pkKpis.innerHTML);
}
function cardHtml(stats) {
  sandbox.renderKpis({ validation: {}, oos: {}, factors: [], outcomeStats: stats });
  const blocks = nodes.pkKpis.innerHTML.split('<div class="fk-kpi">');
  return blocks.find(b => b.indexOf('历史命中率') >= 0) || '';
}

setTimeout(() => {
  console.log('=== T11 历史命中率卡片（显式 fixture，不读生产 data）===');

  /* 1. 字段缺失：不显示伪造 0%，显示尚未计算，不亮绿 */
  const missing = kpiWith(undefined);
  ok(missing.includes('历史命中率') && missing.includes('尚未计算') &&
     missing.includes('不构成买卖建议') && !missing.includes('0.0%'),
     '字段缺失时显示尚未计算与中性固定文案，不伪造 0%', missing.slice(-140));
  sandbox.renderVerdict({ validation: {}, oos: {}, outcomeStats: undefined });
  ok(!nodes.pkVerdict.textContent.includes('通过了基础检验'),
     '缺统计字段时绿灯不亮');

  /* 2. insufficient(n=25)：门槛文案 + 比率「—」 */
  const ins = kpiWith({ engineVersion: 'v1.0.0', minSamples: 30,
    overall: { n: 25, hitRate: null, status: 'insufficient' } });
  ok(ins.includes('历史样本不足') && ins.includes('25 笔') &&
     ins.includes('门槛 30') && !ins.includes('0.0%'),
     'n=25 显示门槛文案，比率不伪造 0%', ins.slice(-140));

  /* 3. observe：比率 + unable 偏高提示 */
  const obs = kpiWith({ engineVersion: 'v1.0.0', minSamples: 30,
    overall: { n: 30, hitRate: 0.55, status: 'observe' } });
  ok(obs.includes('55.0%') && obs.includes('unable 率偏高') &&
     obs.includes('不构成买卖建议'),
     'observe 显示比率与 unable 偏高提示', obs.slice(-140));

  /* 4. ok：比率 + 固定中性文案；状态非法时也不给买卖暗示 */
  const good = kpiWith({ engineVersion: 'v1.0.0', minSamples: 30,
    overall: { n: 42, hitRate: 0.595, status: 'ok' } });
  ok(good.includes('59.5%') && good.includes('历史 42 笔结算样本') &&
     good.includes('仅供观察，不构成买卖建议'),
     'ok 显示比率与固定中性文案', good.slice(-140));
  const weird = kpiWith({ engineVersion: 'v1.0.0',
    overall: { n: 10, hitRate: 0.9, status: 'pass' } });
  ok(!weird.includes('90.0%') && weird.includes('状态未知'),
     '非法 status=pass 不显示比率（没有 pass 这个值域）');

  /* 4b. QA 拍板：默认渲染 5d —— 5d 与 overall 并存时优先 5d，不显示 overall 比率 */
  const five = kpiWith({ engineVersion: 'v1.0.0', minSamples: 30,
    byHorizon: {
      '5': { n: 40, hitRate: 0.625, status: 'ok' },
      '1': { n: 40, hitRate: 0.1, status: 'ok' }
    },
    overall: { n: 99, hitRate: 0.99, status: 'ok' } });
  ok(five.includes('62.5%') && five.includes('近 5 日') &&
     five.includes('历史 40 笔结算样本') && !five.includes('99.0%'),
     '5d 与 overall 并存时优先渲染 5d（62.5% 而非 99.0%）', five.slice(-160));

  /* 4c. 5d 缺失但 overall 存在 → 回退 overall 且标注「全部周期总览」 */
  const fb = kpiWith({ engineVersion: 'v1.0.0', minSamples: 30,
    byHorizon: { '1': { n: 3, hitRate: 0.9, status: 'ok' } },   // 无 '5' 键
    overall: { n: 30, hitRate: 0.5, status: 'ok' } });
  ok(fb.includes('50.0%') && fb.includes('全部周期总览') && !fb.includes('90.0%'),
     '5d 缺失回退 overall 并标注「全部周期总览」', fb.slice(-160));

  /* 4d. 5d 与 overall 都缺 → 「尚未计算」，不伪造比率 */
  const none = kpiWith({ engineVersion: 'v1.0.0', minSamples: 30,
    byHorizon: {}, overall: null });
  ok(none.includes('尚未计算') && none.includes('不构成买卖建议') &&
     !none.includes('0.0%') && !none.includes('全部周期总览'),
     '5d 与 overall 都缺显示「尚未计算」且不误报回退', none.slice(-160));

  /* 5. 恒定中性色：四种状态的卡片都不带警示/成功 class 或内联颜色 */
  const states = [undefined,
    { engineVersion: 'v1.0.0', overall: { n: 25, status: 'insufficient' } },
    { engineVersion: 'v1.0.0', overall: { n: 30, hitRate: 0.55, status: 'observe' } },
    { engineVersion: 'v1.0.0', overall: { n: 42, hitRate: 0.6, status: 'ok' } }];
  const colored = states.filter(s => {
    const h = cardHtml(s);
    return /is-bad|is-warn|is-good|style="color|fill:/.test(h);
  });
  ok(colored.length === 0, '四态卡片恒定中性色（无警示/成功配色）',
     'colored=' + colored.length);

  /* 6. 命中率绝不进绿灯：绿灯文案不提命中率，且 outcomeStats 取值不改变绿灯条件 */
  const base = {
    validation: { t_nw: 6.74, costed: { verdict: 'pass', netTop10Annual: 0.111,
      gate: { passed: true, actual: 520, requiredTrades: 50 } } },
    oos: { verdict: 'pass' },
    cost: { rates: { slippage: { buy: 0.001, sell: 0.001 } } },
    costSensitivity: { verdict: 'pass', uniformVerdict: 'pass',
      doubled: { netTop10Annual: 0.04 } },
    robustness: { verdict: 'pass' },
    liquidityStress: { basis: 'tiered-impact', verdict: 'pass', net1: 0.111, net2: 0.04,
      costed: { verdict: 'pass', netTop10Annual: 0.111,
                gate: { passed: true, actual: 520, requiredTrades: 50 } },
      doubled: { verdict: 'pass', netTop10Annual: 0.04 } },
    evidenceGate: { basis: 'tiered-impact', passed: true, level: 'pass',
      uniformVerdicts: { costed: 'pass', sensitivity: 'pass' } }
  };
  sandbox.renderVerdict({ ...base, outcomeStats: {
    engineVersion: 'v1.0.0', overall: { n: 42, hitRate: 0.595, status: 'ok' } } });
  const green = nodes.pkVerdict.textContent;
  ok(green.includes('通过') && !green.includes('命中率'),
     '绿灯文案不含命中率（统计不参与判定）', green.slice(0, 60));
  sandbox.renderVerdict({ ...base, outcomeStats: {
    engineVersion: 'v1.0.0', overall: { n: 0, hitRate: null, status: 'insufficient' } } });
  ok(nodes.pkVerdict.textContent === green,
     '命中率样本不足不改变绿灯结论（不进 renderVerdict）');

  console.log('\nRESULT: ' + (fail ? ('fail=' + fail) : 'pass'));
  process.exit(fail ? 1 : 0);
}, 30);
