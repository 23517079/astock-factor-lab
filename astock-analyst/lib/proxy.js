'use strict';
/*
 * lib/proxy.js — 转发 HTTP 请求到伴侣服务（sequoia-service，默认 127.0.0.1:8791）
 *
 * 为什么单独成文件：这个函数有一条**必须被测试证明**的性质 —— 上游「活着但不响应」
 * 时必须超时返回，不能永久 pending。写在 server.js 里就没法单测（require 会带起整个服务）。
 *
 * 真实事故（2026-11-24）：`/api/scan` 同步跑全市场 7 策略，一次 2~11 分钟。上游线程被
 * 长任务占满时端口仍然 LISTENING，所以连 ECONNREFUSED 都等不到；没有超时的反代就会
 * 把这个请求挂成永不解包，浏览器 fetch 永不返回，页面永远显示「扫描中」。
 * 用户看到的现象是「一直在扫描」，实际是请求泄漏。
 */

var http = require('http');
var https = require('https');
var url = require('url');

var DEFAULT_TIMEOUT_MS = 120000;   // 普通接口 2 分钟
var SCAN_TIMEOUT_MS = 900000;      // 全市场扫描 15 分钟（实测 2~11 分钟）

/**
 * 转发一次请求，永不 reject、永不永久挂起。
 *
 * @param {string} fullUrl  完整目标 URL
 * @param {string} method   HTTP 方法
 * @param {object|null} bodyObj 需要 JSON 序列化的请求体
 * @param {number} [timeoutMs]  超时毫秒，缺省 120000
 * @returns {Promise<{ok:boolean,status:number,json:object|null,text?:string,error?:string}>}
 *          永不 reject；失败时 ok=false 且 error 说明原因（含超时）。
 */
function proxyUrl(fullUrl, method, bodyObj, timeoutMs) {
  return new Promise(function (resolve) {
    var u;
    try { u = url.parse(fullUrl); } catch (e) { return resolve({ ok: false, status: 0, error: 'bad url' }); }
    var lib = u.protocol === 'https:' ? https : http;
    var data = bodyObj ? JSON.stringify(bodyObj) : null;
    var limit = Number(timeoutMs) > 0 ? Number(timeoutMs) : DEFAULT_TIMEOUT_MS;
    var opt = {
      method: method, hostname: u.hostname,
      port: u.port || (u.protocol === 'https:' ? 443 : 80),
      path: u.path,
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' }
    };
    if (data) opt.headers['Content-Length'] = Buffer.byteLength(data);

    // 只允许结算一次：超时销毁会触发 error，和 normal end 抢同一个 resolve。
    var settled = false;
    function finish(v) { if (settled) return; settled = true; resolve(v); }

    var r = lib.request(opt, function (resp) {
      var chunks = [];
      resp.on('data', function (c) { chunks.push(c); });
      resp.on('end', function () {
        var text = Buffer.concat(chunks).toString('utf8');
        var json = null; try { json = JSON.parse(text); } catch (e) { }
        finish({ ok: resp.statusCode < 400, status: resp.statusCode, json: json, text: text });
      });
      resp.on('error', function (e) { finish({ ok: false, status: 0, error: 'resp:' + e.message }); });
    });

    r.setTimeout(limit, function () {
      var err = new Error('伴侣服务 ' + Math.round(limit / 1000) + ' 秒未响应');
      err.code = 'PROXY_TIMEOUT';
      r.destroy(err);
    });
    r.on('error', function (e) { finish({ ok: false, status: 0, error: e.message }); });
    if (data) r.write(data);
    r.end();
  });
}

module.exports = { proxyUrl: proxyUrl, DEFAULT_TIMEOUT_MS: DEFAULT_TIMEOUT_MS, SCAN_TIMEOUT_MS: SCAN_TIMEOUT_MS };
