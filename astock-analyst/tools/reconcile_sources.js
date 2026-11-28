'use strict';
/*
 * tools/reconcile_sources.js — 用户所列 8 个数据源的行情对账（冲突标红）
 *
 * 设计红线：
 *  - 没配 Key / 需要 MCP / 付费的源，明确标「未参与」，绝不伪装成已核对；
 *  - 真跑的源逐字段两两对账，容差复用 lib/reconcile.js（已按价格量级校准）；
 *  - 时点不同（日K vs 实时、盘中报价差数秒）标黄 unverifiable，保留双方数值；
 *  - 超容差标红 mismatch，绝不静默取一方；结论不依赖任何跑不通的源。
 *
 * 用法：
 *   node tools/reconcile_sources.js                        # 4 只代表性标的
 *   node tools/reconcile_sources.js 600519 000001          # 指定代码
 *   node tools/reconcile_sources.js --json                 # 结构化输出（供页面标红）
 *   node tools/reconcile_sources.js --color                # 终端 ANSI 真红/绿/黄
 *
 * 可选密钥（没有就自动跳过，不报错、不假装有数据）：
 *   HITHINK_FINANCE_API_KEY / HITHINK_API_KEY / FUYAO_API_KEY
 *   TUSHARE_TOKEN / TUSHARE_API_TOKEN
 */
var execFile = require('child_process').execFile;
var S = require('../lib/sources.js');
var RC = require('../lib/reconcile.js');

var argv = process.argv.slice(2);
var AS_JSON = argv.indexOf('--json') >= 0;
var COLOR = argv.indexOf('--color') >= 0 && argv.indexOf('--no-color') < 0;
var codes = argv.filter(function (x) { return /^\d{6}$/.test(x); });
if (!codes.length) codes = ['600519', '000001', '300750', '510300'];
/* 仅用于元测试：--inject=sina:price:1 让新浪现价 +1 元，必须判红。
   目的：证明「冲突标红」链路真的会亮，而不是只看一遍全绿。 */
var INJECTS = argv.filter(function (x) { return x.indexOf('--inject=') === 0; })
  .map(function (x) { return x.slice(9).split(':'); });
function applyInject(q) {
  INJECTS.forEach(function (p) {
    if (q.ok && q.id === p[0] && q.quote && S.isNum(q.quote.values[p[1]])) {
      q.quote.values[p[1]] = S.r2(Number(q.quote.values[p[1]]) + Number(p[2]), 4);
    }
  });
  return q;
}

function envFirst(names) {
  for (var i = 0; i < names.length; i++) if (process.env[names[i]]) return process.env[names[i]];
  return null;
}
var THS_KEY = envFirst(['HITHINK_FINANCE_API_KEY', 'HITHINK_API_KEY', 'FUYAO_API_KEY']);
var TS_TOKEN = envFirst(['TUSHARE_TOKEN', 'TUSHARE_API_TOKEN']);

/* 用户所列的 8 源 + 项目实际在用的东财 push2（第 9 行，单独标出） */
var SOURCES = [
  { id: 'ths', name: '同花顺金融数据API', endpoint: 'fuyao.aicubes.cn', mode: '日K adjust=none',
    state: THS_KEY ? 'live' : 'need-key',
    hint: '登录 https://fuyao.aicubes.cn/admin 创建 Key，再设 HITHINK_FINANCE_API_KEY' },
  { id: 'tencent', name: '腾讯自选股API', endpoint: 'qt.gtimg.cn', mode: '实时行情', state: 'live' },
  { id: 'tdx', name: '通达信MCP', endpoint: '付费 MCP', mode: '—', state: 'deferred', hint: 'MCP 按约定先搁置' },
  { id: 'akshare', name: 'AkShare', endpoint: '本地 Python', mode: '可选日K', state: 'optional', hint: '免费但不稳定，默认不接，避免抖动进入判定' },
  { id: 'tushare', name: 'Tushare', endpoint: 'api.tushare.pro', mode: '日K',
    state: TS_TOKEN ? 'live' : 'need-key', hint: '注册 tushare.pro，再设 TUSHARE_TOKEN' },
  { id: 'emmcp', name: '东方财富妙想MCP', endpoint: '付费/积分 MCP', mode: '—', state: 'deferred', hint: 'MCP 按约定先搁置' },
  { id: 'sina', name: '新浪财经API', endpoint: 'hq.sinajs.cn', mode: '实时行情', state: 'live' },
  { id: 'jin10', name: '金十数据MCP', endpoint: 'MCP', mode: '—', state: 'deferred', hint: 'MCP 按约定先搁置' },
  { id: 'empush', name: '东财 push2（项目现有）', endpoint: 'push2.eastmoney.com', mode: '实时行情 f43/f60', state: 'live' }
];
var STATE_TEXT = {
  live: '✅ 真跑', 'need-key': '⛔ 缺密钥·未参与', deferred: '⏭ 已搁置', optional: '⚠ 可选·未启用'
};

var C = {
  reset: '\x1b[0m', red: '\x1b[31m', green: '\x1b[32m',
  yellow: '\x1b[33m', gray: '\x1b[90m', bold: '\x1b[1m'
};
function paint(s, color) { return COLOR && C[color] ? C[color] + s + C.reset : s; }
function mark(status) {
  return status === 'mismatch' ? paint('🔴 冲突', 'red')
    : status === 'match' ? paint('✅ 一致', 'green')
      : paint('🟡 不可比', 'yellow');
}

/* 带自定义请求头的 JSON GET/POST（sources.raw 不支持 header，这里独立实现，不改生产代码） */
function curl(url, opts) {
  opts = opts || {};
  var args = ['-sS', '--compressed', '-m', String(Math.ceil((opts.timeoutMs || 12000) / 1000) + 2)];
  (opts.headers || []).forEach(function (h) { args.push('-H', h); });
  if (opts.body) {
    args.push('-X', 'POST', '-H', 'Content-Type: application/json', '-d', JSON.stringify(opts.body));
  }
  args.push('-A', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', url);
  return new Promise(function (resolve) {
    execFile('curl', args, { maxBuffer: 12 * 1024 * 1024, timeout: (opts.timeoutMs || 12000) + 4000 },
      function (err, stdout) {
        if (err && !stdout) return resolve({ ok: false, error: String(err.message || err).slice(0, 160) });
        try { resolve({ ok: true, value: JSON.parse(String(stdout)) }); }
        catch (e) { resolve({ ok: false, error: 'JSON 解析失败：' + String(stdout || '').slice(0, 120) }); }
      });
  });
}

function thsSuffix(code) {
  return code.charAt(0) === '6' ? '.SH' : (/^(0|3)/.test(code) ? '.SZ' : '.BJ');
}
function bjDate(ms) {
  var d = new Date(ms + 8 * 3600 * 1000);
  return d.toISOString().slice(0, 10);
}
function bjToday() { return bjDate(Date.now()); }

/* ---------------- 逐源取数 ---------------- */

async function fetchTencent(code) {
  var sym = (code[0] === '6' ? 'sh' : 'sz') + code;
  var r = await S.rawGbk('https://qt.gtimg.cn/q=' + sym, { timeoutMs: 10000 });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  var m = r.text.match(/="([^"]*)"/);
  var b = m ? m[1].split('~') : [];
  if (b.length < 40 || !S.isNum(parseFloat(b[3]))) throw new Error('返回无有效行情');
  return {
    id: 'tencent', name: '腾讯', kind: 'realtime',
    values: { price: parseFloat(b[3]), prevClose: parseFloat(b[4]),
      changePct: S.isNum(parseFloat(b[32])) ? parseFloat(b[32]) : null },
    time: String(b[30] || ''), date: bjToday()
  };
}

async function fetchSina(code) {
  var sym = (code[0] === '6' ? 'sh' : 'sz') + code;
  var r = await S.rawGbk('https://hq.sinajs.cn/list=' + sym,
    { referer: 'https://finance.sina.com.cn', timeoutMs: 10000 });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  var m = r.text.match(/="([^"]*)"/);
  var a = m ? m[1].split(',') : [];
  if (a.length < 32 || !S.isNum(parseFloat(a[3]))) throw new Error('返回无有效行情');
  var now = parseFloat(a[3]), prev = parseFloat(a[2]);
  return {
    id: 'sina', name: '新浪', kind: 'realtime',
    values: { price: now, prevClose: prev,
      /* 自算涨跌幅，不依赖源字段口径（历史踩过昨收取错格的坑） */
      changePct: prev ? S.r2((now - prev) / prev * 100, 2) : null },
    time: String(a[30] || '') + ' ' + String(a[31] || ''), date: String(a[30] || bjToday())
  };
}

async function fetchEm(code) {
  var url = 'https://push2.eastmoney.com/api/qt/stock/get?fltt=2&invt=2&secid=' +
    encodeURIComponent(S.secidOf(code)) + '&fields=f43,f60,f170,f86';
  var r = await S.raw(url, { timeoutMs: 10000 });
  if (!r.ok) throw new Error('HTTP ' + r.status);
  var j = JSON.parse(r.text);
  var d = j && j.data;
  if (!d || !S.isNum(S.n(d.f43))) throw new Error('f43/f60 无有效返回（可能限流）');
  return {
    id: 'empush', name: '东财', kind: 'realtime',
    values: { price: S.n(d.f43), prevClose: S.n(d.f60), changePct: S.n(d.f170) },
    time: d.f86 ? String(d.f86) : '', date: d.f86 ? bjDate(Number(d.f86)) : bjToday()
  };
}

/* 同花顺：日 K 最近一根（不复权才能与实时价同口径），有 Key 才调用 */
async function fetchThs(code) {
  if (!THS_KEY) throw new Error('未配置 HITHINK_FINANCE_API_KEY');
  var end = Date.now(), start = end - 45 * 86400000;
  var url = 'https://fuyao.aicubes.cn/api/a-share/prices/historical?thscode=' +
    encodeURIComponent(code + thsSuffix(code)) + '&interval=1d&start=' + start +
    '&end=' + end + '&adjust=none';
  var r = await curl(url, { headers: ['X-api-key: ' + THS_KEY], timeoutMs: 15000 });
  if (!r.ok) throw new Error(r.error);
  if (r.value && r.value.code !== 0) throw new Error('业务码 ' + r.value.code + '：' + (r.value.message || ''));
  var items = r.value && r.value.data && r.value.data.item;
  if (!items || !items.length) throw new Error('返回空 K 线');
  var last = items[items.length - 1];
  return {
    id: 'ths', name: '同花顺', kind: 'daily',
    values: { price: Number(last.close_price), prevClose: null, changePct: null },
    date: bjDate(Number(last.date_ms)), time: String(last.date_ms || '')
  };
}

/* Tushare：日 K 最近一根（HTTP API，有 Token 才调用） */
async function fetchTs(code) {
  if (!TS_TOKEN) throw new Error('未配置 TUSHARE_TOKEN');
  var r = await curl('https://api.tushare.pro', {
    body: { api_name: 'daily', token: TS_TOKEN,
      params: { ts_code: code + thsSuffix(code), start_date: '', end_date: '' },
      fields: 'trade_date,close' }, timeoutMs: 15000 });
  if (!r.ok) throw new Error(r.error);
  if (r.value && r.value.code !== 0) throw new Error('业务码 ' + r.value.code + '：' + (r.value.message || ''));
  var f = r.value && r.value.data && r.value.data.fields;
  var it = r.value && r.value.data && r.value.data.items;
  if (!f || !it || !it.length) throw new Error('返回空日线');
  var ci = f.indexOf('close'), di = f.indexOf('trade_date'), row = it[0];
  var dateRaw = String(row[di]);
  return {
    id: 'tushare', name: 'Tushare', kind: 'daily',
    values: { price: Number(row[ci]), prevClose: null, changePct: null },
    date: dateRaw.slice(0, 4) + '-' + dateRaw.slice(4, 6) + '-' + dateRaw.slice(6, 8), time: dateRaw
  };
}

/* ---------------- 对账 ---------------- */

var FIELDS = [
  { key: 'price', label: '现价', kind: 'price' },
  { key: 'prevClose', label: '昨收', kind: 'price' },
  { key: 'changePct', label: '涨跌幅', kind: 'pct' }
];

function judgeField(code, field, quotes, session) {
  var out = { field: field.key, label: field.label, status: 'unverifiable',
    detail: {}, pairs: [], reason: '' };
  var usable = [];
  quotes.forEach(function (q) {
    if (!q.ok || !S.isNum(q.quote.values[field.key])) return;
    /* 日K只在「收盘后 + 日期就是今天」才与实时价同口径；否则标不可比，不参与红绿 */
    if (q.quote.kind === 'daily') {
      if (session !== 'closed' || q.quote.date !== bjToday()) {
        out.detail[q.id] = '时点不可比（日K ' + q.quote.date + ' vs 实时）';
        return;
      }
    }
    usable.push(q);
  });
  out.scope = usable.map(function (q) { return q.id; });
  if (usable.length < 2) {
    out.reason = '可比源不足 2 个：' + usable.map(function (q) { return q.name; }).join('/') || '无';
    return out;
  }
  var bad = [];
  for (var i = 0; i < usable.length; i++) {
    for (var j = i + 1; j < usable.length; j++) {
      var a = usable[i], b = usable[j];
      var rule = field.kind === 'pct'
        ? RC.pctRule('sources', code + '.' + field.key, field.label)
        : RC.priceRule('sources', code + '.' + field.key, field.label);
      var item = RC.compare(
        { value: a.quote.values[field.key], source: a.name },
        { value: b.quote.values[field.key], source: b.name }, rule);
      out.pairs.push({ a: a.id, b: b.id, result: item.result, delta: item.delta,
        tolerance: item.toleranceUsed });
      if (item.result === 'mismatch') {
        bad.push(a.name + '↔' + b.name + ' 差 ' + item.delta + ' > 容差 ' + item.toleranceUsed);
      }
    }
  }
  out.status = bad.length ? 'mismatch' : 'match';
  out.reason = bad.length ? bad.join('；') : (usable.length + ' 源一致（容差内）');
  return out;
}

async function reconcileOne(code, session) {
  var tasks = [
    { id: 'tencent', fn: fetchTencent }, { id: 'sina', fn: fetchSina },
    { id: 'empush', fn: fetchEm }
  ];
  if (THS_KEY) tasks.push({ id: 'ths', fn: fetchThs });
  if (TS_TOKEN) tasks.push({ id: 'tushare', fn: fetchTs });

  var settled = await Promise.all(tasks.map(async function (t) {
    try { return applyInject({ id: t.id, ok: true, quote: await t.fn(code), error: '' }); }
    catch (e) { return { id: t.id, ok: false, quote: null, error: String(e.message || e) }; }
  }));

  return {
    code: code,
    quotes: settled.map(function (q) {
      return { id: q.id, ok: q.ok,
        name: q.quote ? q.quote.name : q.id,
        kind: q.quote ? q.quote.kind : null,
        values: q.quote ? q.quote.values : null,
        date: q.quote ? q.quote.date : null,
        time: q.quote ? q.quote.time : null,
        error: q.error };
    }),
    fields: FIELDS.map(function (f) { return judgeField(code, f, settled, session); })
  };
}

function renderText(result) {
  var lines = [];
  lines.push('');
  lines.push(paint('═'.repeat(72), 'bold'));
  lines.push(paint('  8 源对账 · 冲突标红', 'bold') + '  ' + RC.toleranceInfo().source +
    ' 容差 · 时段=' + result.session);
  lines.push(paint('═'.repeat(72), 'bold'));
  lines.push('源                       状态              端点 / 说明');
  SOURCES.forEach(function (s) {
    var st = STATE_TEXT[s.state] || s.state;
    var note = s.hint || (s.endpoint + ' · ' + s.mode);
    lines.push(('  ' + s.name).padEnd(26) + st.padEnd(18) + note);
  });
  result.items.forEach(function (it) {
    lines.push('');
    lines.push(paint('── ' + it.code + ' ────────────────────────────────────────', 'bold'));
    var live = it.quotes.filter(function (q) { return q.ok; });
    lines.push('  取到数据：' + (live.map(function (q) {
      return q.name + (q.kind === 'daily' ? '(日K)' : '') + '=' +
        (q.values.price !== null ? q.values.price : '—');
    }).join('  ') || '无'));
    it.quotes.filter(function (q) { return !q.ok; }).forEach(function (q) {
      lines.push('  ' + paint('× ' + q.name + ' 取数失败：' + q.error, 'gray'));
    });
    lines.push('  ' + '字段'.padEnd(10) + '判定'.padEnd(12) + '各源数值 / 说明');
    it.fields.forEach(function (f) {
      var vals = live.map(function (q) {
        return q.name + '=' + (q.values && S.isNum(q.values[f.field]) ? q.values[f.field] : '—');
      }).join('  ');
      lines.push('  ' + f.label.padEnd(10) + mark(f.status).padEnd(12) + vals);
      if (f.status !== 'match') lines.push('      ' + paint(f.reason, f.status === 'mismatch' ? 'red' : 'yellow'));
    });
  });
  var nBad = result.items.reduce(function (a, it) {
    return a + it.fields.filter(function (f) { return f.status === 'mismatch'; }).length;
  }, 0);
  lines.push('');
  lines.push(nBad ? paint('结论：发现 ' + nBad + ' 处冲突（红），请勿据此下单。', 'red')
    : paint('结论：本次参与对账的字段一致；未参与的源见上方状态，不算已验证。', 'green'));
  return lines.join('\n');
}

(async function main() {
  var session = RC.sessionKey();
  var items = [];
  for (var i = 0; i < codes.length; i++) items.push(await reconcileOne(codes[i], session));
  var result = {
    generatedAt: new Date().toISOString(), session: session,
    tolerance: RC.toleranceInfo(), sources: SOURCES, items: items,
    summary: {
      conflictFields: items.reduce(function (a, it) {
        return a + it.fields.filter(function (f) { return f.status === 'mismatch'; }).length;
      }, 0),
      liveSources: SOURCES.filter(function (s) { return s.state === 'live'; }).map(function (s) { return s.id; })
    }
  };
  if (AS_JSON) console.log(JSON.stringify(result, null, 2));
  else console.log(renderText(result));
})().catch(function (e) { console.error('对账脚本失败：' + (e && e.stack || e)); process.exitCode = 1; });
