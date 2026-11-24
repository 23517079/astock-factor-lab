/* nav.js — 顶部导航（所有页面共用）
 * 1) 探测伴侣服务在线状态（健康灯）
 * 2) 实时增量进度徽标：每 5 秒拉 /api/sync-progress，显示「增量 2740/5030 · 54%」
 *    刻意不写死文字、也不放占位文案 —— 没有可显示的信息就整块隐藏。
 */
(function () {
  var PAGES = [
    { key: 'dashboard', label: '仪表盘', href: 'index.html' },
    { key: 'analysis', label: '个股深度分析', href: 'analysis.html' },
    { key: 'strategy', label: '策略扫描', href: 'strategy.html' },
    { key: 'portfolio', label: '持仓分析', href: 'portfolio.html' },
    { key: 'us', label: '美股联动', href: 'us.html' },
    { key: 'etf', label: 'ETF监控', href: 'etf.html' },
    { key: 'industry', label: '行业强度', href: 'industry.html' },
    { key: 'picks', label: '智能选股', href: 'picks.html' },
    { key: 'factors', label: '因子体检', href: 'factors.html' },
    { key: 'sentiment', label: '散户情绪', href: 'sentiment.html' }
  ];

  var SYNC_URL = '/api/sequoia/api/sync-progress';
  var SYNC_POLL_MS = 5000;        // 轮询间隔：与后端 2 秒 mtime 缓存配合，够实时又不打库
  var SYNC_FINISH_SHOW_MS = 30000; // 「✅ 增量完成」显示 30 秒后自动隐藏
  var SYNC_STALE_MIN = 3;          // 后端 180 秒无进展才判 stale，展示时最少写「3 分钟」

  var syncTimer = null;
  var syncPrev = null;        // 上一次采样 {done, ts}，用于前端算 ETA
  var syncFinishedAt = 0;     // 第一次看到 finished 的时刻

  /* ---------- 增量徽标 ---------- */

  function syncEl() {
    return document.getElementById('navSync');
  }

  function hideSync() {
    var el = syncEl();
    if (!el) return;
    el.className = 'navsync';
    el.textContent = '';
    el.style.display = 'none';
  }

  function showSync(cls, text) {
    var el = syncEl();
    if (!el) return;
    el.className = cls || 'navsync';   // cls 传完整类名（含 navsync 基类）
    el.textContent = text;
    el.style.display = '';
  }

  function mmdd(s) {
    if (typeof s !== 'string' || s.length < 10) return null;
    return s.slice(5, 10);   // 2026-11-23 → 11-23
  }

  /* 状态判定（纯函数，无 DOM 无计时，测试可以直接在 node 里调）
   *
   * 优先级：stale > running > panelLagging > finished
   *   · stale / running 是「正在发生的事实」，压过一切；
   *   · panelLagging 是「增量跑完了、但因子面板还没追平」的待处理缺口 ——
   *     这一步不显示的话，用户会看到「✅ 增量完成」就去点全市场扫描，拿到的还是
   *     以旧面板终值算出来的结果（今天踩过的坑）；
   *   · finished 只在面板已追平（或面板日期缺失、无从判断）时才出。
   * 返回：'none' | 'running' | 'finished' | 'stale' | 'panelLagging'
   */
  function syncKind(d) {
    if (!d || !d.hasFile) return 'none';
    var panelBehind = !!(d.panelMax && d.adjMax && String(d.panelMax) < String(d.adjMax));
    if (d.stale) return 'stale';
    if (d.running) return 'running';
    if (d.finished && panelBehind) return 'panelLagging';
    if (d.finished) return 'finished';
    return 'none';
  }

  /* 徽标文案（纯函数）。opts.eta 由调用方算好传进来（ETA 依赖时间采样，不放进这里）。
   * 返回 {show, cls, text}；show=false 时调用方必须整块隐藏，不许显示占位文字。 */
  function syncBadge(d, opts) {
    var kind = syncKind(d);
    var o = opts || {};
    if (kind === 'none') return { show: false, kind: kind, cls: 'navsync', text: '' };

    var total = d.total || 0;
    var done = d.done || 0;
    var pct = (typeof d.pct === 'number')
      ? d.pct
      : (total ? Math.round(done * 1000 / total) / 10 : 0);

    if (kind === 'stale') {
      var mins = (typeof d.ageSec === 'number') ? Math.round(d.ageSec / 60) : SYNC_STALE_MIN;
      if (!(mins >= SYNC_STALE_MIN)) mins = SYNC_STALE_MIN;
      return { show: true, kind: kind, cls: 'navsync navsync--warn',
               text: '⚠ 增量疑似中断（' + mins + ' 分钟无进展）' };
    }
    if (kind === 'panelLagging') {
      return { show: true, kind: kind, cls: 'navsync navsync--warn',
               text: '⏳ 数据已到 ' + String(d.adjMax).slice(5) +
                     '，因子计算中（面板 ' + String(d.panelMax).slice(5) + '）' };
    }
    if (kind === 'finished') {
      var day = mmdd(d.rawMax) || mmdd(d.runDate) || '';
      return { show: true, kind: kind, cls: 'navsync navsync--ok',
               text: '✅ 增量完成' + (day ? ' ' + day : '') };
    }
    // running
    var txt = '⬇ 增量 ' + done + '/' + total + ' · ' + pct + '%' + (o.eta || '');
    var cls = 'navsync navsync--run';
    if (d.failed > 0) {
      txt += ' · 失败 ' + d.failed;
      cls += ' navsync--bad';
    }
    return { show: true, kind: kind, cls: cls, text: txt };
  }

  function renderSync(d) {
    var kind = syncKind(d);
    if (kind === 'none') {
      // 无文件 / 昨天的记录 / 其它 → 隐藏，绝不显示「0%」这类占位文字
      syncPrev = null;
      syncFinishedAt = 0;
      hideSync();
      return;
    }
    var now = Date.now();

    if (kind === 'finished') {
      // 只有 finished 显示 30 秒后自动隐藏；panelLagging 不隐藏（缺口还在，得一直提示）
      if (!syncFinishedAt) syncFinishedAt = now;
      if (now - syncFinishedAt > SYNC_FINISH_SHOW_MS) {
        syncPrev = null;
        hideSync();
        return;
      }
    } else {
      syncFinishedAt = 0;
    }

    var eta = '';
    if (kind === 'running') {
      // ETA 只在前端用两次采样算，一次采样时就不显示（不瞎猜）
      var done = d.done || 0;
      var total = d.total || 0;
      var prev = syncPrev;
      if (prev && done > prev.done) {
        var dt = (now - prev.ts) / 1000;
        if (dt > 0 && total > done) {
          var etaMin = Math.round((total - done) * dt / (done - prev.done) / 60);
          if (etaMin >= 1) eta = ' · 约 ' + etaMin + ' 分钟';
        }
      }
      if (!prev || done !== prev.done) syncPrev = { done: done, ts: now };
    } else {
      syncPrev = null;
    }

    var r = syncBadge(d, { eta: eta });
    if (!r.show) { hideSync(); return; }
    showSync(r.cls, r.text);
  }

  function fetchSync() {
    fetch(SYNC_URL)
      .then(function (r) { return r.json(); })
      .then(renderSync)
      .catch(function () { hideSync(); });   // 服务离线时安静隐藏，不要在导航栏挂红字
  }

  function startSync() {
    if (syncTimer !== null) return;
    fetchSync();
    syncTimer = setInterval(fetchSync, SYNC_POLL_MS);
  }

  function stopSync() {
    if (syncTimer !== null) {
      clearInterval(syncTimer);
      syncTimer = null;
    }
  }

  function initSync() {
    startSync();
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) {
        // 后台标签页不轮询（省资源、也省后端那两次 MAX(date)）
        stopSync();
      } else {
        syncPrev = null;   // 回前台重算 ETA，别拿几分钟前的采样硬套
        startSync();
      }
    });
  }

  /* ---------- 导航骨架 ---------- */

  window.MiloNav = {
    mount: function (current) {
      var nav = document.createElement('nav');
      nav.className = 'topnav';
      var brand = document.createElement('div');
      brand.className = 'brand';
      brand.innerHTML = '<span class="logo">📈</span><span>A 股分析终端</span>';
      nav.appendChild(brand);

      PAGES.forEach(function (p) {
        var a = document.createElement('a');
        a.className = 'navlink' + (p.key === current ? ' active' : '');
        a.href = p.href;
        a.textContent = p.label;
        nav.appendChild(a);
      });

      var sp = document.createElement('div'); sp.className = 'spacer'; nav.appendChild(sp);

      // 增量徽标：插在状态灯左边，初始隐藏（没有进度就不占位）
      var sync = document.createElement('span');
      sync.id = 'navSync';
      sync.className = 'navsync';
      sync.style.display = 'none';   // 显式隐藏，避免首帧闪出一个空盒子
      nav.appendChild(sync);

      var st = document.createElement('div'); st.className = 'status';
      st.innerHTML = '<span class="dot"></span><span id="navStatus">策略引擎: 检查中</span>';
      nav.appendChild(st);

      document.body.insertBefore(nav, document.body.firstChild);

      fetch('/api/sequoia/api/health')
        .then(function (r) { return r.json(); })
        .then(function (d) {
          var el = document.getElementById('navStatus');
          var dot = nav.querySelector('.status .dot');
          var on = !!(d && d.ok);
          if (el) el.textContent = on ? '策略引擎: 已连接 (' + (d.symbols || 0) + ' 标的)' : '策略引擎: 离线';
          if (dot) dot.className = 'dot' + (on ? ' ok' : '');
        })
        .catch(function () {
          var el = document.getElementById('navStatus');
          if (el) el.textContent = '策略引擎: 离线';
        });

      initSync();
    },
    refreshSync: fetchSync,
    // 纯函数暴露给测试（tests/test_sync_progress_api.py 用 node 直接跑这两支）
    syncKind: syncKind,
    syncBadge: syncBadge
  };
})();
