/* sentimentPath.js — 情绪面板静态托管的**路径判定**（纯函数，可被 node 直接测）
 *
 * 为什么单独一个文件：`server.js` 一 require 就会 listen，没法在测试里 import。
 * 把「能不能serve这个路径」的判断抽成纯函数，测试才能真的跑它、也才能证明
 * 「删掉前缀校验 → 必红」。
 *
 * 安全规则（任何一条不满足就 403，不做"尽量兜住"）：
 *   1. 先 percent-decode，`%2e%2e` 也要能挡住；
 *   2. 出现 `..` 段 / 反斜杠 / 绝对路径 → 拒；
 *   3. path.resolve 之后必须以 SENTIMENT_ROOT + sep 开头（等于根本身也不放行）；
 *   4. 后缀白名单 .html/.js/.css/.json；
 *   5. 数据库/缓存/日志/脚本前缀一律拒（data/ 下的 sqlite、cache、log 不对外）。
 */
'use strict';

var path = require('path');

var ALLOW_EXT = { '.html': 1, '.js': 1, '.css': 1, '.json': 1 };
/* 这些后缀即便在白名单外也单独点名拒绝，便于报错时一眼看出是"故意"挡的 */
var BANNED_EXT = {
  '.db': 1, '.sqlite': 1, '.sqlite3': 1, '.db-wal': 1, '.db-shm': 1,
  '.pkl': 1, '.pickle': 1, '.log': 1, '.tmp': 1, '.py': 1, '.pyc': 1,
  '.md': 1, '.cmd': 1, '.bat': 1, '.exe': 1, '.zip': 1
};

/**
 * 把请求路径解析成绝对路径。
 * @param {string} root  sentiment-community 的绝对路径
 * @param {string} urlPath  /sentiment 之后的部分，例如 '/dashboard.html'
 * @returns {{ok:boolean, code:number, full?:string, reason?:string}}
 */
function resolveSentimentPath(root, urlPath) {
  var rootAbs = path.resolve(root);
  var raw = String(urlPath == null ? '' : urlPath);
  try {
    raw = decodeURIComponent(raw);
  } catch (e) {
    return { ok: false, code: 403, reason: 'bad-encoding' };
  }
  if (raw.indexOf('\\') >= 0) return { ok: false, code: 403, reason: 'backslash' };
  var rel = raw.replace(/^\/+/, '');
  if (!rel) return { ok: false, code: 404, reason: 'empty' };
  var parts = rel.split('/');
  for (var i = 0; i < parts.length; i++) {
    var seg = parts[i];
    if (!seg) return { ok: false, code: 403, reason: 'empty-segment' };
    if (seg === '.' || seg === '..') return { ok: false, code: 403, reason: 'dot-segment' };
    if (seg.charAt(0) === '.') return { ok: false, code: 403, reason: 'hidden' };
  }
  var full = path.resolve(rootAbs, rel);
  /* ★ 前缀校验：resolve 之后必须仍在 root 里。删掉这一段，../data/latest.json 就能穿出去。 */
  if (full !== rootAbs && full.indexOf(rootAbs + path.sep) !== 0) {
    return { ok: false, code: 403, reason: 'outside-root' };
  }
  var ext = path.extname(full).toLowerCase();
  if (BANNED_EXT[ext]) return { ok: false, code: 403, reason: 'banned-ext' };
  if (!ALLOW_EXT[ext]) return { ok: false, code: 403, reason: 'ext-not-allowed' };
  return { ok: true, code: 200, full: full };
}

module.exports = { resolveSentimentPath: resolveSentimentPath, ALLOW_EXT: ALLOW_EXT, BANNED_EXT: BANNED_EXT };
