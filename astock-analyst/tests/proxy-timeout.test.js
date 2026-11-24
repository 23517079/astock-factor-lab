/**
 * tests/proxy-timeout.test.js — 反代必须超时，不能永久挂起
 *
 * 复现的 2026-11-24 真实事故：`/api/scan` 同步跑全市场 7 策略（2~11 分钟），
 * 上游线程被占满时端口仍 LISTENING，所以连 ECONNREFUSED 都等不到。
 * 旧反代没有超时 → 请求永久 pending → 浏览器 fetch 永不返回 → 页面永远「扫描中」。
 *
 * 第 2 组用例是**元测试**：把 lib/proxy.js 里的 r.setTimeout 注释掉，
 * 这条必须判红（它会等到外层 3 秒判据而不是 0.6 秒）。只跑一遍绿不算数。
 */
'use strict';

const http = require('http');
const PROXY = require('../lib/proxy.js');

let pass = 0, fail = 0;
const fails = [];

function ok(name, cond, extra) {
  if (cond) { pass++; }
  else { fail++; fails.push(name + (extra ? ' — ' + extra : '')); }
}

function startServer(handler) {
  return new Promise(function (resolve) {
    const srv = http.createServer(handler);
    srv.listen(0, '127.0.0.1', function () {
      resolve({ srv: srv, port: srv.address().port });
    });
  });
}

function close(srv) {
  return new Promise(function (resolve) { srv.close(function () { resolve(); }); });
}

/* 外层判据：给任何等待加一个硬上限，避免「没超时机制的实现」把整个测试挂死 */
function withLimit(p, ms, label) {
  return Promise.race([
    p,
    new Promise(function (resolve) {
      setTimeout(function () { resolve({ __limitHit: true, label: label }); }, ms);
    })
  ]);
}

(async function main() {
  /* ── 1. 正常透传 ── */
  {
    const { srv, port } = await startServer(function (req, res) {
      let body = '';
      req.on('data', function (c) { body += c; });
      req.on('end', function () {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ echo: body, method: req.method }));
      });
    });
    const r = await PROXY.proxyUrl('http://127.0.0.1:' + port + '/api/x', 'POST', { a: 1 }, 3000);
    ok('正常响应 ok=true', r.ok === true, 'got ok=' + r.ok);
    ok('正常响应 status=200', r.status === 200, 'got ' + r.status);
    ok('正常响应 json 可解析', r.json && r.json.method === 'POST', JSON.stringify(r.json));
    ok('请求体被透传', r.json && r.json.echo === '{"a":1}', String(r.json && r.json.echo));
    await close(srv);
  }

  /* ── 2. 元测试：上游 accept 但永不响应，必须在超时内返回 ── */
  {
    const sockets = [];
    const { srv, port } = await startServer(function (req, res) {
      // 故意什么都不做：不写头、不 end。模拟「线程被长任务占满」
    });
    srv.on('connection', function (s) { sockets.push(s); });

    const t0 = Date.now();
    const r = await withLimit(
      PROXY.proxyUrl('http://127.0.0.1:' + port + '/api/scan', 'POST', null, 600),
      3000, 'proxyUrl 未见超时'
    );
    const cost = Date.now() - t0;

    ok('不响应时不会永久挂起（外层 3s 判据未触发）', !r.__limitHit,
       '3 秒内没返回 → 反代的 setTimeout 没生效');
    ok('不响应时 ok=false', r.ok === false, 'got ok=' + r.ok);
    ok('不响应时带 error 文案', typeof r.error === 'string' && r.error.length > 0, String(r.error));
    ok('不响应时在超时附近返回（<2s）', cost < 2000, '耗时 ' + cost + 'ms');
    ok('不响应时 error 说明「未响应」', /未响应/.test(String(r.error)), String(r.error));

    sockets.forEach(function (s) { try { s.destroy(); } catch (e) { } });
    await close(srv);
  }

  /* ── 3. 端口没人听 → 立刻失败，不是等超时 ── */
  {
    const t0 = Date.now();
    const r = await PROXY.proxyUrl('http://127.0.0.1:1/api/x', 'GET', null, 5000);
    const cost = Date.now() - t0;
    ok('端口关闭时 ok=false', r.ok === false, 'got ok=' + r.ok);
    ok('端口关闭时快速失败（<1.5s，不等超时）', cost < 1500, '耗时 ' + cost + 'ms');
  }

  /* ── 4. 上游 500 + 非 JSON → 不抛错，保留原文 ── */
  {
    const { srv, port } = await startServer(function (req, res) {
      res.writeHead(500, { 'Content-Type': 'text/plain' });
      res.end('boom');
    });
    const r = await PROXY.proxyUrl('http://127.0.0.1:' + port + '/api/x', 'GET', null, 3000);
    ok('500 时 ok=false', r.ok === false, 'got ok=' + r.ok);
    ok('500 时 status=500', r.status === 500, 'got ' + r.status);
    ok('500 时 json=null 而非抛异常', r.json === null, String(r.json));
    ok('500 时保留原文', r.text === 'boom', String(r.text));
    await close(srv);
  }

  /* ── 5. 常量：扫描超时必须显著大于普通接口 ── */
  ok('SCAN_TIMEOUT_MS 是普通超时的 7 倍以上',
     PROXY.SCAN_TIMEOUT_MS >= PROXY.DEFAULT_TIMEOUT_MS * 7,
     PROXY.SCAN_TIMEOUT_MS + ' vs ' + PROXY.DEFAULT_TIMEOUT_MS);
  ok('扫描超时 ≥ 10 分钟（实测最长 11 分钟，留余量）',
     PROXY.SCAN_TIMEOUT_MS >= 600000, String(PROXY.SCAN_TIMEOUT_MS));

  console.log('\nproxy-timeout: ' + pass + ' pass / ' + fail + ' fail');
  if (fail) {
    console.log('FAILS:');
    fails.forEach(function (f) { console.log('  - ' + f); });
    process.exit(1);
  }
})();
