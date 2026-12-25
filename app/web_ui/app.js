/* 素材id命名工具 · 前端
 * 只负责展示与转发：所有业务动作经 window.pywebview.api.call(action, payload) 交给后台，
 * 每次返回 {ok, state, message, details?}，前端用返回的 state 重绘（就地补丁，不丢焦点）。
 * 不做任何前端模拟或假数据。
 */
(function () {
  'use strict';

  var VIDEO_EXT = new Set(['.mp4', '.mov', '.avi', '.mkv', '.m4v', '.flv', '.webm', '.wmv', '.ts', '.mpg', '.mpeg']);
  var IMAGE_EXT = new Set(['.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff', '.gif', '.heic', '.avif']);
  // 这些动作的 details 是本次导入的未导入明细；其余成功动作的 details 可能是旧内容，不展示
  var DETAIL_ACTIONS = new Set(['import', 'choose_import', 'output_enter', 'settings']);
  // 禁用文案（smoke probe 用于留证）
  var FORBIDDEN = ['防撞顺延', '已撤销', '防撞覆盖', '覆盖3层', '再勾选', '自动加入'];
  // 后台允许在任务进行中继续提交的轻量动作（与 web_api.call 的 light 集合一致）
  var LIGHT_ACTIONS = new Set(['settings', 'row', 'select', 'batch', 'clear', 'output_enter']);
  // 进度卡跟踪并留存摘要的耗时动作
  var TRACK_ACTIONS = new Set(['execute', 'undo', 'import', 'choose_import', 'install_update']);
  var TRACK_PHASES = new Set(['scan', 'execute', 'undo', 'download']);
  var ACTION_LABEL = {
    execute: '执行重命名', undo: '撤销上次操作', import: '导入路径', choose_import: '导入素材',
    output_enter: '识别地址', choose_output: '选择输出目录', install_update: '下载更新', check_update: '检查更新',
    export: '导出 CSV', copy_ledger: '复制台账', open_output: '打开目录', open_release: '打开发布页'
  };
  var PHASE_LABEL = {
    queued: '排队中', scan: '扫描中', execute: '执行中', undo: '撤销中', download: '下载中',
    preview: '更新预览', completed: '已完成', failed: '失败'
  };
  var POLL_MS = 120;            // get_job_status 轻量轮询间隔
  var POLL_FALLBACK_MS = 400;   // 旧后台只能拉全量 state 时放慢

  var S = {
    state: null,
    update: null,
    noticeDismissed: false,
    crash: null,
    crashHistory: [],
    crashSeen: {},
    seenCrashIds: new Set(),
    frontendErrorSeq: 0,
    lastJobQuiet: false,
    updChecking: false,
    updError: '',
    updDetails: '',
    batchSku: '',
    booted: false,
    bridgeFailed: false,
    bridgeError: '',
    queue: Promise.resolve(),
    pending: 0,
    calls: 0,
    lastResult: null,
    pollTimer: null,
    polling: false,
    pollActive: false,
    pollGen: 0,
    pollFails: 0,
    jobRpc: true,          // 后台支持 get_job_status；不支持时回退为 state
    pendingJobs: [],       // 本前端提交、尚未观测到结束的 job_id（FIFO）
    jobActions: {},        // job_id -> action
    jobWaiters: {},        // job_id -> [resolve]
    idleWaiters: [],       // 轻量任务结束后再发的耗时动作
    lastJobFailed: false,
    live: { busy: false, progress: null, action: '', status: '', tracked: false },
    last: null,            // 上一次耗时任务摘要
    errOpen: false,
    sawBusy: false,
    hiddenIds: new Set(),  // 执行成功、仅视觉移除的行 id（源 normalized id）
    failMap: {},           // 执行失败行 id -> 原因
    clearedFail: new Set(),// 用户编辑后已撤掉失败遮罩的 id（本轮执行内不再复活）
    execStartReady: 0,
    outEcho: null,         // 已提交的输出地址原文；任务结束后用最终 state 的规范值回显
    dirty: new WeakSet(),
    toastLog: []
  };

  /* ---------------- 工具 ---------------- */
  function $(id) { return document.getElementById(id); }
  function appRoot() { return $('app'); }
  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function cleanPath(p) { return String(p || '').trim().replace(/^["'“”\s]+|["'“”\s]+$/g, '').trim(); }
  function lastSep(s) { return Math.max(s.lastIndexOf('\\'), s.lastIndexOf('/')); }
  function baseName(p) { var s = String(p || '').replace(/[\\/]+$/, ''); var i = lastSep(s); return i >= 0 ? s.slice(i + 1) : s; }
  function dirName(p) { var s = String(p || '').replace(/[\\/]+$/, ''); var i = lastSep(s); return i > 0 ? s.slice(0, i) : ''; }
  function extOf(name) { var m = String(name || '').match(/(\.[^.\\/\s]+)$/); return m ? m[1].toLowerCase() : ''; }
  function kindOf(row) {
    var e = extOf(row.name);
    if (VIDEO_EXT.has(e)) return 'video_file';
    if (IMAGE_EXT.has(e)) return 'image_file';
    return 'image_folder';
  }
  function pad2(n) { return String(n).padStart(2, '0'); }
  function todayISO() { var d = new Date(); return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()); }
  function yymmdd(iso) { var m = String(iso || '').match(/^(\d{4})-(\d{2})-(\d{2})$/); return m ? m[1].slice(2) + m[2] + m[3] : 'YYMMDD'; }
  function normDate(v) {
    var s = String(v || '').trim();
    var m = s.match(/^(\d{4})[-/.年]?(\d{1,2})[-/.月]?(\d{1,2})日?$/);
    if (!m) return null;
    var y = +m[1], mo = +m[2], d = +m[3];
    var dt = new Date(y, mo - 1, d);
    if (dt.getFullYear() !== y || dt.getMonth() !== mo - 1 || dt.getDate() !== d) return null;
    return y + '-' + pad2(mo) + '-' + pad2(d);
  }
  function normRepo(v) {
    return String(v || '').trim().replace(/^https?:\/\/(www\.)?github\.com\//i, '').replace(/\.git$/i, '').replace(/^\/+|\/+$/g, '');
  }
  function safeJson(v) { try { return JSON.stringify(v); } catch (e) { return String(v); } }
  function fmtProgress(p) {
    if (!p) return '';
    var done = +p.done || 0, total = +p.total || 0;
    if (!total) return '';
    if (total > 100000) return (done / 1048576).toFixed(1) + ' / ' + (total / 1048576).toFixed(1) + ' MB';
    return done + '/' + total;
  }
  function rowIdOf(el) { var r = el.closest('[data-key]'); return r ? r.getAttribute('data-key') : null; }
  function findRow(id) {
    var rows = (S.state && S.state.rows) || [];
    for (var i = 0; i < rows.length; i++) if (rows[i].id === id) return rows[i];
    return null;
  }

  /* ---------------- 后台桥 ---------------- */
  function bridge() {
    var pv = window.pywebview;
    return pv && pv.api && typeof pv.api.call === 'function' ? pv.api : null;
  }

  // 所有调用串行：guard 在轮到执行时才判断，避免 Enter + change 重复提交；轮询也走同一队列，绝不重叠
  function enqueue(run) {
    var p = S.queue.then(run, run);
    S.queue = p.catch(function () { return null; });
    return p;
  }

  // 只取结果，不应用 state、不弹提示：用于运行中的轻量轮询
  function rawCall(action, payload) {
    return enqueue(function () {
      var api = bridge();
      if (!api) { frontendError('bridge', new Error('程序后台桥接已断开')); return null; }
      S.calls++;
      var p;
      try { p = Promise.resolve(api.call(action, payload || {})); }
      catch (e) { p = Promise.reject(e); }
      return p.then(function (res) {
        if (!res || typeof res !== 'object' || typeof res.ok !== 'boolean') {
          frontendError('protocol:' + action, new Error('后台响应协议损坏')); return null;
        }
        return res;
      }, function (err) { frontendError('bridge:' + action, err); return null; });
    });
  }

  function call(action, payload, opts) {
    opts = opts || {};
    return enqueue(function () {
      if (opts.guard && !opts.guard()) return Promise.resolve(null);
      clearFailFor(action, payload || {});
      var api = bridge();
      if (!api) {
        frontendError('bridge:' + action, new Error('程序后台桥接不可用'));
        render();
        return Promise.resolve(null);
      }
      S.pending++;
      S.calls++;
      var p;
      try { p = Promise.resolve(api.call(action, payload || {})); }
      catch (e) { p = Promise.reject(e); }
      return p.then(function (res) {
        S.pending--;
        if (!res || typeof res !== 'object' || typeof res.ok !== 'boolean') {
          frontendError('protocol:' + action, new Error('后台响应协议损坏'));
          return null;
        }
        S.lastResult = { action: action, ok: !!res.ok, message: res.message || '' };
        if (res.program_error) { S.lastJobQuiet = true; showCrash(res.program_error); }
        if (action === 'check_update') S.lastJobQuiet = true;
        if (Object.prototype.hasOwnProperty.call(res, 'update')) S.update = res.update || null;
        // 耗时 RPC 立即返回 job_id：登记后由轮询跟踪到结束
        if (res.ok && res.job_id) {
          var jid = String(res.job_id);
          S.jobActions[jid] = action;
          if (S.pendingJobs.indexOf(jid) < 0) S.pendingJobs.push(jid);
          if (TRACK_ACTIONS.has(action)) {
            S.live.action = action;
            S.live.status = 'queued';
            S.live.tracked = true;
          }
        }
        if (res.state && typeof res.state === 'object') applyState(res.state);
        else if (res.ok && res.job_id) startPoll();
        if (!opts.silent && action !== 'check_update' && !res.program_error) {
          if (!res.ok) {
            toast('error', res.message || '操作失败', res.details || '');
          } else if (res.message && action !== 'state') {
            var det = DETAIL_ACTIONS.has(action) ? String(res.details || '').trim() : '';
            toast(det ? 'warn' : 'ok', res.message, det);
          }
        }
        return res;
      }, function (e) {
        S.pending--;
        frontendError('bridge:' + action, e);
        render();
        return null;
      });
    });
  }

  // 等待某次 RPC 启动的 job 结束；旧后台无 job_id 时立即结束
  function waitJob(res) {
    if (!res || !res.ok || !res.job_id) return Promise.resolve(null);
    var jid = String(res.job_id);
    if (S.pendingJobs.indexOf(jid) < 0) return Promise.resolve(null);
    return new Promise(function (resolve) {
      (S.jobWaiters[jid] = S.jobWaiters[jid] || []).push(resolve);
    });
  }
  function resolveJob(jid, job) {
    var ws = S.jobWaiters[jid];
    delete S.jobWaiters[jid];
    if (ws) ws.forEach(function (fn) { try { fn(job || null); } catch (e) { /* ignore */ } });
  }

  // 任务进行中后台把待预览行标为 pending：沿用上一版预览，避免表格和总览闪烁
  function mergePending(st, prev) {
    if (!prev || !Array.isArray(prev.rows) || !Array.isArray(st.rows)) return;
    var old = new Map();
    prev.rows.forEach(function (r) { old.set(r.id, r); });
    st.rows.forEach(function (r) {
      if (r.status !== 'pending') return;
      var o = old.get(r.id);
      if (!o || o.status === 'pending') return;
      r.status = o.status; r.target = o.target; r.id_text = o.id_text; r.hint = o.hint; r.error = o.error;
      r.stale = true;
    });
  }

  // 轮询返回的轻量 state（无 rows）合并进旧 state；绝不在运行中替换表格数据
  var LIVE_SKIP = { rows: 1, settings: 1, channels: 1, quick_path: 1, github_repo: 1, version: 1 };
  function mergeLive(st) {
    if (!st || !S.state) return;
    takeUpdate(st);
    if (st.program_error) showCrash(st.program_error);
    var next = {};
    Object.keys(S.state).forEach(function (k) { next[k] = S.state[k]; });
    Object.keys(st).forEach(function (k) { if (!LIVE_SKIP[k]) next[k] = st[k]; });
    S.state = next;
    if (next.busy) S.sawBusy = true;
  }

  function applyState(st) {
    takeUpdate(st);
    if (st.program_error) showCrash(st.program_error);
    var prevBusy = S.sawBusy || !!(S.state && S.state.busy);
    if (st.busy) { mergePending(st, S.state); S.sawBusy = true; }
    S.state = st;
    S.live.busy = !!st.busy;
    if (st.progress && typeof st.progress === 'object') takeProgress(st.progress, null);
    syncExecMarks(st);
    render();
    syncModals();
    if (st.busy || S.pendingJobs.length) startPoll(); else stopPoll();
    if (prevBusy && !st.busy) {
      if (st.message && !S.updChecking && !S.lastJobQuiet) {
        var msg = String(st.message);
        var det = String(st.details || '').trim();
        var tone = S.lastJobFailed || /失败\s*[1-9]|错误|异常|无法|Error|Exception/i.test(msg) ? 'error' : (det ? 'warn' : 'ok');
        toast(tone, msg, det);
      }
      S.lastJobFailed = false;
      S.lastJobQuiet = false;
      S.sawBusy = false;
      flushIdle();
    }
  }

  /* ---------------- 运行中轮询（setTimeout 链，上一次返回后才排下一次） ---------------- */
  function startPoll() {
    if (S.pollActive) return;
    S.pollActive = true;
    S.pollFails = 0;
    schedulePoll(S.pollGen, POLL_MS);
  }
  function stopPoll() {
    S.pollActive = false;
    S.pollGen++;
    if (S.pollTimer) { clearTimeout(S.pollTimer); S.pollTimer = null; }
  }
  function schedulePoll(gen, ms) {
    if (!S.pollActive || gen !== S.pollGen) return;
    if (S.pollTimer) clearTimeout(S.pollTimer);
    S.pollTimer = setTimeout(function () { S.pollTimer = null; pollOnce(gen); }, ms);
  }
  function pollOnce(gen) {
    if (!S.pollActive || gen !== S.pollGen || S.polling) return;
    S.polling = true;
    var jid = S.pendingJobs[0] || '';
    var useJob = S.jobRpc;
    rawCall(useJob ? 'get_job_status' : 'state', useJob && jid ? { job_id: jid } : {}).then(function (res) {
      S.polling = false;
      if (!S.pollActive || gen !== S.pollGen) return;
      handlePoll(res, gen, jid, useJob);
    }, function () {
      S.polling = false;
      schedulePoll(gen, POLL_FALLBACK_MS);
    });
  }

  function handlePoll(res, gen, jid, useJob) {
    if (!res) {
      // 通信抖动：放慢重试；连续失败后停止，等下一次交互重新拉起
      if (++S.pollFails > 40) {
        stopPoll();
        S.pendingJobs.forEach(function (id) { resolveJob(id, null); });
        S.pendingJobs = [];
        return;
      }
      schedulePoll(gen, POLL_FALLBACK_MS);
      return;
    }
    S.pollFails = 0;
    var st = res.state && typeof res.state === 'object' ? res.state : null;
    var job = useJob && res.job && typeof res.job === 'object' ? res.job : null;

    if (!useJob) {
      // 旧后台：只拿 busy/progress 更新进度卡；空闲时这份就是全量 state
      if (!st) { schedulePoll(gen, POLL_FALLBACK_MS); return; }
      if (!st.busy) { stopPoll(); S.pendingJobs.forEach(function (id) { resolveJob(id, null); }); S.pendingJobs = []; applyState(st); return; }
      S.live.busy = true;
      takeProgress(st.progress, null);
      mergeLive(st);
      patchLive();
      schedulePoll(gen, POLL_FALLBACK_MS);
      return;
    }

    if (job) {
      takeProgress(job.progress, job);
      var status = String(job.status || '');
      if (status === 'completed' || status === 'failed') {
        var doneId = String(job.job_id || jid);
        S.pendingJobs = S.pendingJobs.filter(function (id) { return id !== doneId; });
        finishJob(job);
        resolveJob(doneId, job);
      }
    } else if (jid && res.ok === false) {
      // 任务已被回收或不存在：不再跟踪它
      S.pendingJobs = S.pendingJobs.filter(function (id) { return id !== jid; });
      resolveJob(jid, null);
    } else if (!st || (res.ok === false && !jid && /不支持|正在进行/.test(String(res.message || '')))) {
      // 后台尚无 get_job_status：回退为 state 轮询
      S.jobRpc = false;
      schedulePoll(gen, POLL_FALLBACK_MS);
      return;
    }

    var stillBusy = st ? !!st.busy : true;
    if (!job && st && st.progress) takeProgress(st.progress, null);
    if (st) mergeLive(st);
    S.live.busy = stillBusy || S.pendingJobs.length > 0;
    patchLive();
    if (S.pendingJobs.length || stillBusy) { schedulePoll(gen, POLL_MS); return; }
    // 全部结束：停轮询，再拉一次全量 state 重绘表格
    stopPoll();
    call('state', {}, { silent: true });
  }

  function num(v) { v = +v; return isFinite(v) && v > 0 ? v : 0; }
  function takeProgress(p, job) {
    if (!p || typeof p !== 'object') p = {};
    var errs = p.errors;
    if (typeof errs === 'string') errs = errs.split(/\r?\n/);
    if (!Array.isArray(errs)) errs = [];
    var phase = String(p.phase || '');
    var action = job && job.action ? String(job.action) : (S.jobActions[p.job_id] || S.live.action || '');
    S.live.progress = {
      job_id: String(p.job_id || (job && job.job_id) || ''),
      label: String(p.label || ''), phase: phase,
      done: num(p.done), total: num(p.total),
      current_item: String(p.current_item || ''),
      succeeded: num(p.succeeded), skipped: num(p.skipped), failed: num(p.failed),
      completed_ids: arr(p.completed_ids).map(String),
      failed_items: arr(p.failed_items).filter(function (f) { return f && typeof f === 'object'; }),
      errors: errs.map(function (e) { return String(e == null ? '' : e).trim(); }).filter(Boolean)
    };
    if (job && job.error && S.live.progress.errors.indexOf(String(job.error)) < 0) S.live.progress.errors.push(String(job.error));
    S.live.action = action;
    if (job) S.live.status = String(job.status || '');
    S.live.tracked = TRACK_ACTIONS.has(action) || TRACK_PHASES.has(phase);
  }

  // 任务结束：耗时任务留存摘要；轻量任务只记录失败以便提示定调
  function finishJob(job) {
    var p = S.live.progress || {};
    var failed = String(job.status) === 'failed';
    if (failed) S.lastJobFailed = true;
    var action = String(job.action || '');
    S.lastJobQuiet = action === 'check_update' || !!job.program_error;
    var tracked = TRACK_ACTIONS.has(action) || S.live.tracked;
    var empty = !p.done && !p.total && !p.succeeded && !p.skipped && !p.failed && !(p.errors && p.errors.length);
    // 打开选择框后取消等空任务不覆盖上一次摘要
    if (!tracked || (empty && !failed)) return;
    S.last = {
      action: action, failed: failed,
      done: p.done, total: p.total, succeeded: p.succeeded, skipped: p.skipped, failed_n: p.failed,
      errors: (p.errors || []).slice(), at: new Date()
    };
  }

  function heavyBusy() {
    if (!S.state || !S.state.busy) return false;
    var ids = S.pendingJobs.slice();
    var pj = S.state.progress && S.state.progress.job_id;
    if (pj && ids.indexOf(String(pj)) < 0) ids.push(String(pj));
    if (!ids.length) return true; // 来源不明（如初始 state 即 busy）按耗时处理
    return ids.some(function (id) { return !LIGHT_ACTIONS.has(S.jobActions[id] || ''); });
  }
  // 耗时动作：轻量任务在跑时排队，等它结束再发，避免「任务正在进行」误报
  function runHeavy(fn) {
    if (!S.state || !S.state.busy) return Promise.resolve(fn());
    if (heavyBusy()) { toast('warn', '任务正在进行，请稍候'); return Promise.resolve(null); }
    return new Promise(function (resolve) { S.idleWaiters.push({ fn: fn, resolve: resolve }); });
  }
  function flushIdle() {
    var list = S.idleWaiters;
    S.idleWaiters = [];
    // 只发第一件，避免串发多个耗时任务；其余视为未执行
    list.forEach(function (w, i) { w.resolve(i === 0 ? w.fn() : null); });
  }

  /* ---------------- 就地补丁（保留焦点、光标与滚动位置） ---------------- */
  function keyOf(n) { return n.nodeType === 1 ? n.getAttribute('data-key') : null; }
  function sameType(a, b) {
    if (a.nodeType !== b.nodeType) return false;
    if (a.nodeType !== 1) return true;
    if (a.tagName !== b.tagName) return false;
    if (a.tagName === 'INPUT' && (a.getAttribute('type') || 'text') !== (b.getAttribute('type') || 'text')) return false;
    return true;
  }
  function syncAttrs(a, b) {
    var i, at;
    var olds = a.attributes;
    for (i = olds.length - 1; i >= 0; i--) { at = olds[i]; if (!b.hasAttribute(at.name)) a.removeAttribute(at.name); }
    var news = b.attributes;
    for (i = 0; i < news.length; i++) { at = news[i]; if (a.getAttribute(at.name) !== at.value) a.setAttribute(at.name, at.value); }
  }
  function syncFormProps(a, b) {
    if (a.tagName !== 'INPUT') return;
    var type = (a.getAttribute('type') || 'text').toLowerCase();
    if (type === 'checkbox' || type === 'radio') {
      var c = b.hasAttribute('checked');
      if (a.checked !== c) a.checked = c;
      return;
    }
    if (document.activeElement === a || S.dirty.has(a)) return;
    // 输出地址已提交、任务未结束：先保留用户原文，避免闪回旧值
    if (S.outEcho != null && a.getAttribute('data-act') === 'outdir' && S.state && S.state.busy) return;
    var v = b.getAttribute('value') || '';
    if (a.value !== v) a.value = v;
  }
  function morphNode(a, b) {
    if (a.nodeType !== 1) {
      if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue;
      return;
    }
    syncAttrs(a, b);
    syncFormProps(a, b);
    morphChildren(a, b);
  }
  function morphChildren(a, b) {
    var keyed = new Map();
    var n;
    for (n = a.firstChild; n; n = n.nextSibling) { var k0 = keyOf(n); if (k0 != null) keyed.set(k0, n); }
    var cur = a.firstChild;
    var bKids = Array.prototype.slice.call(b.childNodes);
    for (var i = 0; i < bKids.length; i++) {
      var nb = bKids[i];
      var k = keyOf(nb);
      var match = null;
      if (k != null) {
        match = keyed.get(k) || null;
        if (match) {
          keyed.delete(k);
          if (!sameType(match, nb)) match = null;
        }
      } else if (cur && keyOf(cur) == null && sameType(cur, nb)) {
        match = cur;
      }
      if (match) {
        if (match === cur) cur = cur.nextSibling;
        else a.insertBefore(match, cur);
        morphNode(match, nb);
      } else {
        a.insertBefore(nb, cur);
      }
    }
    while (cur) { var nx = cur.nextSibling; a.removeChild(cur); cur = nx; }
  }

  /* ---------------- 视图 ---------------- */
  function tidy(html) { return html.replace(/>\s+</g, '><').trim(); }

  function render() {
    var el = appRoot();
    var st = S.state;
    if (!st) { renderBoot(); return; }
    var tpl = document.createElement('template');
    tpl.innerHTML = tidy(viewApp(st));
    var holder = document.createElement('div');
    holder.appendChild(tpl.content);
    if (el.getAttribute('data-ready') !== '1') {
      el.innerHTML = '';
      el.setAttribute('data-ready', '1');
      el.classList.add('enter');
      setTimeout(function () { el.classList.remove('enter'); }, 900);
    }
    morphChildren(el, holder);
    el.setAttribute('data-busy', st.busy ? '1' : '0');
    // 任务结束后强制回显后台最终规范值（含聚焦中的输入框）；被拒绝时即回到未改写的旧值
    if (S.outEcho != null && !st.busy) {
      var oi = el.querySelector('input[data-act="outdir"]');
      if (oi && !S.dirty.has(oi)) oi.value = (st.settings && st.settings.output_dir) || '';
      S.outEcho = null;
    }
    if (S.errOpen) renderErrPop();
  }

  function renderBoot() {
    var card = $('bootCard');
    if (!card || !S.bridgeFailed) return;
    card.className = 's1-card boot-card err';
    card.innerHTML =
      '<div class="boot-title">未连接到程序后台</div>' +
      '<div class="boot-sub">请通过「素材id命名工具」EXE 启动。直接用浏览器打开此页面不会执行任何操作。</div>' +
      (S.bridgeError ? '<pre class="toast-details">' + esc(S.bridgeError) + '</pre>' : '');
  }

  function stats(rows) {
    var c = { ready: 0, error: 0, skip: 0 };
    rows.forEach(function (r) {
      if (r.completed) return; // 已成功并隐藏的行不计入总览
      if (r.status === 'ready') c.ready++;
      else if (r.status === 'error') c.error++;
      else if (r.status !== 'pending') c.skip++;
    });
    return c;
  }

  function viewApp(st) {
    var s = st.settings || {};
    var rows = Array.isArray(st.rows) ? st.rows : [];
    var busy = !!st.busy;
    var lock = busy && heavyBusy();   // 轻量任务在跑时不锁界面，避免输入框失焦与闪烁
    var D = lock ? ' disabled' : '';
    var c = stats(rows);
    var total = rows.length;
    var isV = s.material !== 'P';
    var kind = isV ? 'video_file' : (s.image_object === 'image_file' ? 'image_file' : 'image_folder');
    var same = !!s.same_as_input;
    var op = s.operation === 'move' ? 'move' : 'copy';
    var modeName = same ? '原地重命名' : (op === 'copy' ? '复制输出' : '移动输出');
    var modeReason = same ? '原地重命名' : (op === 'copy' ? '复制到输出目录（保原件）' : '移动到输出目录');
    var btnText = same ? '确认执行重命名 (' + c.ready + ')' : (op === 'copy' ? '确认复制输出 (' + c.ready + ')' : '确认移动输出 (' + c.ready + ')');
    var typeText = kind === 'video_file' ? '视频文件' : kind === 'image_folder' ? '套图文件夹（内部不动）' : '单张图片';
    var hBatch = isV ? '混剪 H' : '混修 H';
    var imp = isV ? ['+ 导入视频', '扫目录视频'] : kind === 'image_folder' ? ['+ 添加图片夹', '扫父目录子夹'] : ['+ 导入单图', '扫目录图片'];

    // 命名模板：有就绪行时展示第一条真实 ID，否则展示当前设置下的模板结构
    var seg = null;
    var sample = rows.find(function (r) { return r.status === 'ready' && r.id_text; });
    var sm = sample && String(sample.id_text).match(/^(.+)-([A-Za-z]{2})-(\d{6})-([VP][ASH]\d{2,})$/i);
    if (sm) {
      seg = { sku: sm[1], ch: sm[2] + '-' + sm[3], seq: sm[4], ext: kind === 'image_folder' ? '' : extOf(baseName(sample.target)), ph: false };
    } else {
      seg = { sku: '款号', ch: (s.channel || '--') + '-' + yymmdd(s.date), seq: (isV ? 'V' : 'P') + 'A01', ext: kind === 'image_folder' ? '' : '.原后缀', ph: true };
    }

    var channels = st.channels && typeof st.channels === 'object' ? Object.keys(st.channels).map(function (name) { return [name, st.channels[name]]; }) : [];
    var hasNew = !!(S.update && S.update.available);

    var html = '';
    // 标题行（原生窗口已有系统标题栏，这里不放假的最小化/关闭按钮）
    html += '<header class="win-chrome">' +
      '<div class="win-chrome-left"><img src="logo.png" alt="" /><span>素材id命名工具</span></div>' +
      (lock ? '<span class="chrome-busy"><i class="pulse"></i>任务进行中</span>' : '<span></span>') +
      (hasNew && !S.noticeDismissed ? '<div class="update-notice" role="status">发现新版本 ' + esc(versionLabel(S.update.version)) +
        '<button type="button" data-act="checkupd">查看更新</button><button type="button" data-act="dismissupd" aria-label="关闭更新提醒">×</button></div>' : '') +
      '</header>';

    html += '<div class="s1-body">';
    // —— Hero 行
    html += '<div class="s1-hero-row">' +
      '<div class="s1-hero-id" data-section="hero">' +
        '<div class="s1-hero-top">' +
          '<div class="s1-hero-title">当前命名模板 · 纯唯一 ID</div>' +
          '<span class="s1-pill-white">' + esc(typeText) + '</span>' +
        '</div>' +
        '<div class="s1-hero-code">' +
          '<div class="s1-code-val mono" title="' + esc(sm ? baseName(sample.target) : '') + '">' +
            '<span class="seg-sku' + (seg.ph ? ' ph' : '') + '">' + esc(seg.sku) + '</span>-' +
            '<span class="seg-ch">' + esc(seg.ch) + '</span>-' +
            '<span class="seg-seq">' + esc(seg.seq) + '</span>' +
            '<span class="seg-ext' + (seg.ph ? ' ph' : '') + '">' + esc(seg.ext) + '</span>' +
          '</div>' +
          '<span class="s1-code-badge">' + esc(modeName) + '</span>' +
        '</div>' +
        '<div class="s1-legend">' +
          '<span><i style="background:#ffffff"></i>款号</span>' +
          '<span><i style="background:#a5b4fc"></i>平台 · 日期</span>' +
          '<span><i style="background:#34d399"></i>素材(' + (isV ? 'V' : 'P') + ') + 方式(A/S/H) + 流水</span>' +
        '</div>' +
      '</div>' +
      viewKpi(st) +
    '</div>';

    // —— 下半部分
    html += '<div class="s1-main-grid">';
    html += '<div class="s1-left-stack">';
    // 素材类型与对象（标题无角标）
    html += '<div class="s1-subcard" data-section="material">' +
      '<div class="s1-sec-lbl"><span>素材类型与对象</span></div>' +
      '<div class="seg-group">' +
        '<button type="button" class="seg-btn' + (isV ? ' active' : '') + '" data-act="mat" data-val="V"' + D + '>视频 (V)</button>' +
        '<button type="button" class="seg-btn' + (!isV ? ' active' : '') + '" data-act="mat" data-val="P"' + D + '>图片 (P)</button>' +
      '</div>' +
      (!isV ?
        '<div class="seg-group">' +
          '<button type="button" class="seg-btn' + (kind === 'image_folder' ? ' active' : '') + '" data-act="imgobj" data-val="image_folder"' + D + '>改文件夹名(套图)</button>' +
          '<button type="button" class="seg-btn' + (kind === 'image_file' ? ' active' : '') + '" data-act="imgobj" data-val="image_file"' + D + '>改单张图名</button>' +
        '</div>' : '') +
    '</div>';
    // 归属平台 & 生成日期
    html += '<div class="s1-subcard" data-section="platform">' +
      '<div class="s1-sec-lbl"><span>归属平台 &amp; 生成日期</span><span class="mono">' + esc(s.channel || '') + '</span></div>' +
      '<div class="ch-grid">' +
        channels.map(function (e) {
          return '<button type="button" class="ch-pill' + (s.channel === e[1] ? ' active' : '') + '" data-act="ch" data-val="' + esc(e[1]) + '" title="' + esc(e[0]) + '"' + D + '><span class="code">' + esc(e[1]) + '</span>' + esc(e[0]) + '</button>';
        }).join('') +
      '</div>' +
      '<div class="date-row">' +
        '<input class="inp mono" data-act="date" value="' + esc(s.date || '') + '" placeholder="YYYY-MM-DD" spellcheck="false" autocomplete="off" aria-label="生成日期"' + D + ' />' +
        '<button type="button" class="soft-btn" data-act="today"' + D + '>今天</button>' +
      '</div>' +
    '</div>';
    // 输出位置（地址框与选择按钮常驻）
    html += '<div class="s1-subcard" data-section="output">' +
      '<div class="s1-sec-lbl"><span>输出位置</span></div>' +
      '<label class="chk-row"><input type="checkbox" data-act="same"' + (same ? ' checked' : '') + D + ' />输入地址 = 输出地址（原地重命名）</label>' +
      '<input class="inp" data-act="outdir" value="' + esc(s.output_dir || '') + '" placeholder="粘贴输出文件夹地址，或点下方选择" spellcheck="false" autocomplete="off" aria-label="输出文件夹"' + D + ' />' +
      '<div class="out-actions">' +
        (!same ?
          '<div class="op-mini">' +
            '<button type="button" class="' + (op === 'copy' ? 'active' : '') + '" data-act="op" data-val="copy"' + D + '>复制·保原件</button>' +
            '<button type="button" class="' + (op === 'move' ? 'active' : '') + '" data-act="op" data-val="move"' + D + '>移动</button>' +
          '</div>' : '<span></span>') +
        '<button type="button" class="soft-btn" data-act="pickout"' + D + '>选择文件夹</button>' +
      '</div>' +
    '</div>';
    html += viewProgress();
    html += '</div>'; // left-stack

    // 右侧主卡
    html += '<div class="s1-right-card" data-section="right">' +
      '<div class="r-top-actions">' +
        '<div class="btn-group">' +
          '<button type="button" class="chip-act" data-act="imp" data-val="1"' + D + '>' + esc(imp[0]) + '</button>' +
          '<button type="button" class="chip-act" data-act="imp" data-val="2"' + D + '>' + esc(imp[1]) + '</button>' +
          '<button type="button" class="chip-act" data-act="openpaste"' + D + '>粘贴多行地址</button>' +
        '</div>' +
        '<button type="button" class="chip-act muted" data-act="clear"' + (lock || !total ? ' disabled' : '') + '>清空列表</button>' +
      '</div>' +
      '<div class="quick-bar">' +
        '<input class="inp" style="flex:1" data-act="quick" value="' + esc(st.quick_path || '') + '" placeholder="快速粘贴路径，回车加入" spellcheck="false" autocomplete="off" aria-label="快速粘贴路径"' + D + ' />' +
        '<button type="button" class="soft-btn" data-act="quickadd" style="padding:8px 16px"' + D + '>加入</button>' +
      '</div>' +
      '<div class="batch-strip">' +
        '<div class="btn-group">' +
          '<button type="button" class="chip-act sm" data-act="select" data-val="all"' + D + '>全选</button>' +
          '<button type="button" class="chip-act sm" data-act="select" data-val="invert"' + D + '>反选</button>' +
          '<button type="button" class="chip-act sm" data-act="select" data-val="none"' + D + '>全不选</button>' +
          '<i class="strip-sep"></i>' +
          '<button type="button" class="chip-act sm" data-act="bm" data-val="A"' + D + '>批量 AI A</button>' +
          '<button type="button" class="chip-act sm" data-act="bm" data-val="S"' + D + '>批量 实拍 S</button>' +
          '<button type="button" class="chip-act sm" data-act="bm" data-val="H"' + D + '>批量 ' + hBatch + '</button>' +
        '</div>' +
        '<div class="btn-group">' +
          '<input class="inp mono" style="width:110px;padding:4px 8px;font-size:11.5px" data-act="bskuinp" value="' + esc(S.batchSku) + '" placeholder="批量款号" spellcheck="false" autocomplete="off" aria-label="批量款号"' + D + ' />' +
          '<button type="button" class="soft-btn" data-act="bsku" style="padding:5px 10px"' + D + '>批量填款号</button>' +
        '</div>' +
      '</div>' +
      '<div class="list-wrap">' + viewList(st, rows, modeReason, lock, isV) + '</div>' +
      '<div class="s1-foot">' +
        '<div class="link-bar">' +
          '<button type="button" class="upd-corner' + (hasNew ? ' has-new' : '') + '" data-act="checkupd" title="从 GitHub Releases 检查新版 EXE"><i class="udot"></i>' +
          esc(hasNew ? '发现新版 ' + versionLabel(S.update.version) + ' · 点此更新' : versionLabel(st.version) + ' · 检查更新') + '</button>' +
          '<button type="button" class="link-btn" data-act="undo"' + (lock || !st.can_undo ? ' disabled' : '') + '>↺ 撤销上次操作</button>' +
          '<button type="button" class="link-btn" data-act="copy"' + D + '>复制台账(贴Excel)' + (st.ledger_count ? '<span class="cnt">' + (+st.ledger_count) + '</span>' : '') + '</button>' +
          '<button type="button" class="link-btn" data-act="export"' + D + '>导出 CSV</button>' +
          '<button type="button" class="link-btn" data-act="opendir"' + D + '>打开目录</button>' +
        '</div>' +
        '<button type="button" class="cta-primary' + (lock ? ' running' : '') + '" data-act="exec"' + (lock || !c.ready ? ' disabled' : '') + '>' + esc(lock ? '处理中…' : btnText) + '</button>' +
      '</div>' +
    '</div>'; // right-card
    html += '</div>'; // main-grid
    html += '</div>'; // s1-body
    return html;
  }

  function viewRow(r, modeReason, busy) {
    var kind = kindOf(r);
    var kc = kind === 'video_file' ? 'V' : 'P';
    var kl = kind === 'video_file' ? '视频' : kind === 'image_folder' ? '图片夹' : '单图';
    var hLabel = kind === 'video_file' ? '混剪 H' : '混修 H';
    var locked = !!r.locked;
    var dis = locked || busy ? ' disabled' : '';
    var fail = failOf(r);
    var isErr = r.status === 'error' || !!fail;
    var dir = dirName(r.path);
    var hint = String(r.hint || '');
    var idText, idCls, sub, subCls;
    if (fail) {
      idText = '执行失败';
      idCls = 'warn';
      sub = fail;
      subCls = 'warn';
    } else if (r.status === 'ready') {
      idText = baseName(r.target) || r.id_text || '';
      idCls = '';
      sub = hint || modeReason;
      subCls = /顺延|已有|冲突|占用/.test(hint) ? 'warn' : '';
    } else if (isErr) {
      idText = r.sku ? '待修正' : '缺款号 · 待补';
      idCls = 'warn';
      sub = r.error || hint || '请检查此行';
      subCls = 'warn';
    } else if (r.status === 'pending') {
      idText = '计算中…';
      idCls = 'muted';
      sub = '正在更新预览';
      subCls = '';
    } else if (locked) {
      idText = r.name;
      idCls = 'muted';
      sub = hint || '已合规 · 锁定跳过';
      subCls = '';
    } else {
      idText = '本次不处理';
      idCls = 'muted';
      sub = hint || '未勾选';
      subCls = '';
    }
    var methods = [['A', 'AI A'], ['S', '实拍 S'], ['H', hLabel]];
    return '<div class="row-pill' + (isErr ? ' missing' : '') + (fail ? ' failed' : '') + (locked ? ' locked' : '') + (r.stale ? ' stale' : '') + '" data-key="' + esc(r.id) + '" data-status="' + esc(r.status || '') + '">' +
      '<input type="checkbox" data-act="sel"' + (r.selected ? ' checked' : '') + dis + ' aria-label="勾选此行" />' +
      '<div class="cell">' +
        '<div class="row-name" title="' + esc(r.path || r.name) + '"><span class="kind-tag ' + kc + '">' + kl + '</span>' + esc(r.name) + '</div>' +
        '<div class="row-dir" title="' + esc(dir) + '">' + esc(dir) + '</div>' +
      '</div>' +
      '<input class="sku-inp' + (isErr && !r.sku ? ' err' : '') + '" data-act="sku" value="' + esc(r.sku || '') + '" placeholder="补填款号" spellcheck="false" autocomplete="off" aria-label="款号"' + dis + ' />' +
      '<div class="m3-seg">' +
        methods.map(function (m) {
          return '<button type="button" class="' + (r.method === m[0] ? 'active' : '') + '" data-act="method" data-val="' + m[0] + '"' + dis + '>' + m[1] + '</button>';
        }).join('') +
      '</div>' +
      '<div class="cell">' +
        '<div class="new-id mono' + (idCls ? ' ' + idCls : '') + '" title="' + esc(r.target || idText) + '">' + esc(idText) + '</div>' +
        '<div class="new-sub' + (subCls ? ' ' + subCls : '') + '" title="' + esc(sub) + '">' + esc(sub) + '</div>' +
      '</div>' +
    '</div>';
  }

  /* ---------------- 执行模式：KPI 切换、成功行定点移除、失败行标红、完成卡 ---------------- */
  function arr(v) { return Array.isArray(v) ? v : []; }
  function execRunning() { return isRunning() && S.live.action === 'execute'; }
  function execView(st) { return !!st && (st.mode === 'execution' || (st.mode !== 'preview' && !!st.busy && S.live.action === 'execute' && S.live.tracked)); }
  // 累计执行数据：优先 state.execution_summary，其次运行中的 progress
  function execSource(st) {
    var es = st && st.execution_summary && typeof st.execution_summary === 'object' ? st.execution_summary : null;
    var p = S.live.action === 'execute' ? S.live.progress : null;
    if (es && (es.total || arr(es.completed_ids).length || arr(es.failed_items).length || !p)) return es;
    return p || es || {};
  }
  function execStats(st) {
    var src = execSource(st);
    var completed = Math.max(arr(src.completed_ids).length, num(src.succeeded));
    var failed = Math.max(arr(src.failed_items).length, num(src.failed));
    var skipped = num(src.skipped);
    var total = num(src.total);
    // done 含成功/失败/跳过；待执行严格 = total - done，不采用可能陈旧的 pending_count
    var done = Math.max(num(src.done), completed + failed + skipped);
    var running = execRunning() || (!!st.busy && S.live.action === 'execute');
    var pending;
    if (!running) pending = 0;                       // 执行结束即为 0
    else if (total) pending = Math.max(0, total - done);
    else pending = Math.max(0, S.execStartReady - done);
    return { pending: pending, completed: completed, failed: failed, skipped: skipped, total: total || (pending + done) };
  }
  function completedIds(st) {
    var ids = arr(execSource(st).completed_ids).slice();
    var p = execRunning() && S.live.progress ? arr(S.live.progress.completed_ids) : [];
    p.forEach(function (id) { if (ids.indexOf(id) < 0) ids.push(id); });
    return ids;
  }
  // 失败项：结束后只信 execution_summary；运行中才并入 live.progress；用户已编辑清除的不再复活
  function failedItems(st) {
    var list = arr(execSource(st).failed_items).slice();
    if (execRunning() && S.live.progress) arr(S.live.progress.failed_items).forEach(function (f) { list.push(f); });
    return list.filter(function (f) { return f && f.id != null && !S.clearedFail.has(String(f.id)); });
  }
  function syncExecMarks(st) {
    if (!execView(st)) { resetExecMarks(); return; }
    completedIds(st).forEach(function (id) { S.hiddenIds.add(String(id)); });
    S.failMap = {};
    failedItems(st).forEach(function (f) { S.failMap[String(f.id)] = String(f.error || '执行失败'); });
  }
  // 回到预览模式：清掉全部执行缓存，并把已结束任务的 live 失败/完成列表清空，防止遮罩复活
  function resetExecMarks() {
    S.hiddenIds = new Set();
    S.failMap = {};
    S.clearedFail = new Set();
    if (!execRunning() && S.live.progress) { S.live.progress.failed_items = []; S.live.progress.completed_ids = []; }
  }
  // 编辑失败行或改设置后，立即撤掉受影响行的失败遮罩，恢复正常预览与可重执行
  function clearFailFor(action, payload) {
    if (!execView(S.state)) return;
    var all = Object.keys(S.failMap);
    var ids = [];
    if (action === 'row') {
      var r = payload && payload.id != null ? findRow(String(payload.id)) : null;
      if (payload && payload.id != null) ids.push(String(payload.id));
      if (r && r.original_id != null) ids.push(String(r.original_id));
    } else if (action === 'batch') {
      ((S.state && S.state.rows) || []).forEach(function (r) {
        if (r.selected && !r.locked) { ids.push(String(r.id)); if (r.original_id != null) ids.push(String(r.original_id)); }
      });
    } else if (action === 'select' || action === 'settings' || action === 'output_enter' || action === 'choose_output') {
      ids = all; // 影响全部行的预览
    } else return;
    ids.forEach(function (id) { S.clearedFail.add(id); delete S.failMap[id]; });
  }
  function failOf(r) {
    if (!execView(S.state)) return '';
    return S.failMap[r.id] || (r.original_id != null && S.failMap[r.original_id]) || '';
  }
  function rowHidden(r) {
    return !!r.completed || S.hiddenIds.has(String(r.id)) || (r.original_id != null && S.hiddenIds.has(String(r.original_id)));
  }

  function viewKpi(st) {
    var rows = Array.isArray(st.rows) ? st.rows : [];
    var html = '<div class="s1-card s1-kpi-card" data-section="kpi" data-mode="' + (execView(st) ? 'exec' : 'edit') + '">';
    if (execView(st)) {
      var e = execStats(st);
      html += '<div class="s1-kpi-head"><span>本批素材状态总览</span><span>共 ' + e.total + ' 项</span></div>' +
        '<div class="s1-kpi-nums tabular">' +
          '<div class="s1-stat ok"><span class="big">' + e.pending + '</span><span class="lbl">待执行</span></div>' +
          '<div class="s1-stat done"><span class="big">' + e.completed + '</span><span class="lbl">已完成</span></div>' +
          (e.failed ? '<div class="s1-stat fail"><span class="big">' + e.failed + '</span><span class="lbl">失败</span></div>' : '') +
        '</div>' +
        '<div class="s1-bar">' +
          (e.pending ? '<span class="b-ready" style="flex:' + e.pending + '"></span>' : '') +
          (e.completed ? '<span class="b-done" style="flex:' + e.completed + '"></span>' : '') +
          (e.failed ? '<span class="b-fail" style="flex:' + e.failed + '"></span>' : '') +
        '</div>';
    } else {
      var c = stats(rows), total = rows.filter(function (r) { return !r.completed; }).length;
      html += '<div class="s1-kpi-head"><span>本批素材状态总览</span><span>共 ' + total + ' 项</span></div>' +
        '<div class="s1-kpi-nums tabular">' +
          '<div class="s1-stat ok"><span class="big">' + c.ready + '</span><span class="lbl">就绪可执行</span></div>' +
          // 缺款号：数字+文字整块可点，跳到第一个缺款号行
          '<button type="button" class="s1-stat warn kpi-jump" data-act="jumpmiss"' + (c.error ? ' title="定位到第一个缺款号的行"' : ' aria-disabled="true"') + '><span class="big">' + c.error + '</span><span class="lbl">缺款号</span></button>' +
          '<div class="s1-stat"><span class="big">' + c.skip + '</span><span class="lbl">已跳过</span></div>' +
        '</div>' +
        // 冷启动（共 0 项）保留蓝/橙/粉三段示意，有数据时按真实比例
        '<div class="s1-bar">' +
          (total === 0
            ? '<span class="b-ready" style="flex:2"></span><span class="b-miss" style="flex:1"></span><span class="b-skip" style="flex:1"></span>'
            : (c.ready ? '<span class="b-ready" style="flex:' + c.ready + '"></span>' : '') +
              (c.error ? '<span class="b-miss" style="flex:' + c.error + '"></span>' : '') +
              (c.skip ? '<span class="b-skip" style="flex:' + c.skip + '"></span>' : '')) +
        '</div>';
    }
    return html + '</div>';
  }

  function viewDoneCard(st, isV, centered) {
    var e = execStats(st);
    return '<div class="done-card' + (centered ? ' centered' : '') + '" data-key="__done__" role="status">' +
      '<div class="done-mark" aria-hidden="true"></div>' +
      '<div class="done-title">' + (isV ? '所有视频已重命名完成，请查收。' : '所有图片已重命名完成，请查收。') + '</div>' +
      '<div class="done-sub tabular">成功 ' + e.completed + ' 项</div>' +
      '<button type="button" class="soft-btn done-open" data-act="opendir">打开目录</button>' +
    '</div>';
  }

  function viewList(st, rows, modeReason, lock, isV) {
    if (!execView(st)) {
      // 预览模式也按 row.completed 隐藏已成功行（后台保留供撤销/台账）
      var shown = rows.filter(function (r) { return !r.completed; });
      return shown.length ? shown.map(function (r) { return viewRow(r, modeReason, lock); }).join('') :
        '<div class="list-empty">列表为空 · 粘贴路径、选择素材，或勾选「输入地址 = 输出地址」并填写路径</div>';
    }
    // 执行模式：成功行只从视觉上移除（后台 rows 保留供撤销/打开目录）
    var visible = rows.filter(function (r) { return !rowHidden(r); });
    var e = execStats(st);
    var done = !execRunning() && !st.busy && e.pending === 0 && e.failed === 0 && e.completed > 0;
    var html = visible.map(function (r) { return viewRow(r, modeReason, lock); }).join('');
    if (done) return visible.length ? viewDoneCard(st, isV, false) + html : viewDoneCard(st, isV, true);
    return html;
  }

  // 轮询时的定点补丁：只动 KPI 卡、进度卡与涉及的行，不重绘表格
  function patchKpi() {
    var el = appRoot(), st = S.state;
    var card = el && st && el.querySelector('[data-section="kpi"]');
    if (!card) return;
    var tpl = document.createElement('template');
    tpl.innerHTML = tidy(viewKpi(st));
    var nb = tpl.content.firstElementChild;
    if (nb) morphNode(card, nb);
  }
  function rowEl(id) {
    var list = appRoot().querySelector('.list-wrap');
    if (!list) return null;
    for (var n = list.firstElementChild; n; n = n.nextElementSibling) if (n.getAttribute('data-key') === id) return n;
    return null;
  }
  function patchRows() {
    var st = S.state;
    if (!execView(st)) return;
    completedIds(st).forEach(function (raw) {
      var id = String(raw);
      if (S.hiddenIds.has(id)) return;
      S.hiddenIds.add(id);
      var el = rowEl(id);
      if (!el || el.classList.contains('row-out')) return;
      el.style.height = el.offsetHeight + 'px';
      el.classList.add('row-out');
      requestAnimationFrame(function () { el.style.height = '0px'; });
      setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 260);
    });
    failedItems(st).forEach(function (f) {
      if (!f || f.id == null) return;
      var id = String(f.id), msg = String(f.error || '执行失败');
      if (S.failMap[id] === msg) return;
      S.failMap[id] = msg;
      var el = rowEl(id);
      if (!el) return;
      el.classList.add('missing', 'failed');
      el.classList.remove('stale');
      var a = el.querySelector('.new-id'), b = el.querySelector('.new-sub');
      if (a) { a.textContent = '执行失败'; a.className = 'new-id mono warn'; }
      if (b) { b.textContent = msg; b.title = msg; b.className = 'new-sub warn'; }
    });
  }
  function patchLive() {
    patchProgress();
    patchKpi();
    patchRows();
  }

  // 缺款号 KPI：平滑滚到第一个缺款号行，短暂橙色高亮并聚焦款号框；没有时什么也不做
  function jumpMissing() {
    var rows = (S.state && S.state.rows) || [];
    var target = rows.find(function (r) { return r.status === 'error' && !r.sku && !rowHidden(r); }) ||
      rows.find(function (r) { return r.status === 'error' && !rowHidden(r); });
    if (!target) return;
    var el = rowEl(target.id);
    if (!el) return;
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    el.classList.remove('flash-miss');
    void el.offsetWidth;
    el.classList.add('flash-miss');
    clearTimeout(el._flashT);
    el._flashT = setTimeout(function () { el.classList.remove('flash-miss'); }, 1400);
    var inp = el.querySelector('input[data-act="sku"]');
    if (inp && !inp.disabled) { try { inp.focus({ preventScroll: true }); } catch (e) { inp.focus(); } }
  }

  /* ---------------- 执行进度卡（运行中只补丁这一张卡，不重绘表格） ---------------- */
  function normPath(p) { return String(p || '').replace(/\//g, '\\').replace(/\\+$/, '').toLowerCase(); }
  function hhmm(d) { return pad2(d.getHours()) + ':' + pad2(d.getMinutes()); }
  function isRunning() {
    var L = S.live, p = L.progress || {};
    return !!L.busy && !!L.tracked && L.status !== 'completed' && L.status !== 'failed' &&
      p.phase !== 'completed' && p.phase !== 'failed';
  }
  function currentErrors() {
    if (isRunning()) return (S.live.progress && S.live.progress.errors) || [];
    return (S.last && S.last.errors) || [];
  }
  // current_item 是当前处理的源路径；执行阶段按列表配出目标名
  function itemPair(p) {
    var cur = p.current_item;
    if (!cur) return null;
    // 新协议：后台直接给「source.name → target.name」
    var arrow = cur.split(/\s*(?:→|->)\s*/);
    if (arrow.length === 2 && arrow[0] && arrow[1]) return { src: baseName(arrow[0]), dst: baseName(arrow[1]), title: cur };
    var dst = '';
    if (p.phase === 'execute') {
      var key = normPath(cur);
      var rows = (S.state && S.state.rows) || [];
      for (var i = 0; i < rows.length; i++) {
        if (normPath(rows[i].path) === key) { dst = rows[i].target || ''; break; }
      }
    }
    return { src: baseName(cur) || cur, dst: dst ? baseName(dst) : '', title: dst ? cur + ' → ' + dst : cur };
  }

  function viewProgress() {
    var running = isRunning();
    var L = S.live, p = L.progress || {}, last = S.last;
    var tone, phase, count, pct, indet = false, itemHtml, itemTitle = '', ok, skip, fail, errs;
    if (running) {
      tone = 'run';
      phase = PHASE_LABEL[p.phase] || (L.status === 'queued' ? '排队中' : p.phase === 'choose_import' ? '等待选择' : '准备中');
      count = fmtProgress(p) || (p.done ? (p.phase === 'scan' ? '已扫 ' : '') + p.done : '');
      if (p.total) pct = Math.min(100, Math.round(p.done * 1000 / p.total) / 10);
      else { pct = 0; indet = true; }
      var pair = itemPair(p);
      if (pair) {
        itemTitle = pair.title;
        itemHtml = '<span class="pi-src">' + esc(pair.src) + '</span>' +
          (pair.dst ? '<i class="pi-arrow" aria-hidden="true">→</i><span class="pi-dst mono">' + esc(pair.dst) + '</span>' : '');
      } else {
        itemHtml = '<span class="pi-muted">' + esc((ACTION_LABEL[L.action] || '处理中') + ' · 请稍候…') + '</span>';
      }
      ok = p.succeeded; skip = p.skipped; fail = p.failed; errs = p.errors || [];
    } else if (last) {
      var partial = last.failed_n > 0 && last.succeeded > 0;
      tone = last.failed || (last.failed_n > 0 && !partial) ? 'err' : partial ? 'warn' : 'ok';
      phase = tone === 'err' ? '失败' : tone === 'warn' ? '部分失败' : '已完成';
      count = fmtProgress(last);
      pct = last.total ? Math.min(100, Math.round(last.done * 1000 / last.total) / 10) : (last.failed ? 0 : 100);
      itemHtml = '<span class="pi-muted">上次 · ' + esc(ACTION_LABEL[last.action] || '任务') + ' · ' + hhmm(last.at) + '</span>';
      ok = last.succeeded; skip = last.skipped; fail = last.failed_n; errs = last.errors;
    } else {
      tone = 'idle'; phase = '空闲'; count = ''; pct = 0;
      itemHtml = '<span class="pi-muted">暂无任务 · 执行后在这里查看结果</span>';
      ok = 0; skip = 0; fail = 0; errs = [];
    }
    if (!errs.length && S.errOpen) S.errOpen = false;
    return '<div class="s1-subcard prog-card" data-section="progress" data-tone="' + tone + '">' +
      '<div class="s1-sec-lbl prog-head">' +
        '<span class="prog-title"><i class="prog-dot" aria-hidden="true"></i>执行进度<em class="prog-phase">' + esc(phase) + '</em></span>' +
        '<span class="prog-count mono tabular">' + esc(count) + '</span>' +
      '</div>' +
      '<div class="prog-track' + (indet ? ' indet' : '') + '" role="progressbar" aria-label="执行进度" aria-valuemin="0" aria-valuemax="100"' +
        (indet ? '' : ' aria-valuenow="' + pct + '"') + '><span class="prog-fill" style="width:' + (indet ? 0 : pct) + '%"></span></div>' +
      '<div class="prog-item" title="' + esc(itemTitle) + '">' + itemHtml + '</div>' +
      '<div class="prog-sum tabular">' +
        '<span class="ps ok">成功 <b>' + ok + '</b></span>' +
        '<span class="ps skip">跳过 <b>' + skip + '</b></span>' +
        '<span class="ps fail' + (fail ? ' on' : '') + '">失败 <b>' + fail + '</b></span>' +
        (errs.length ? '<button type="button" class="prog-errbtn" data-act="progerr" aria-controls="errPop" aria-expanded="' + (S.errOpen ? 'true' : 'false') + '">' +
          (S.errOpen ? '收起错误' : '错误 ' + errs.length + ' 条') + '</button>' : '') +
      '</div>' +
    '</div>';
  }

  function patchProgress() {
    var el = appRoot();
    var card = el && el.querySelector('[data-section="progress"]');
    if (card) {
      var tpl = document.createElement('template');
      tpl.innerHTML = tidy(viewProgress());
      var nb = tpl.content.firstElementChild;
      if (nb) morphNode(card, nb);
    }
    renderErrPop();
    if (isOpen('updateModal')) renderUpdate();
  }

  // 错误明细：非模态浮层，贴在进度卡上方，不挡右侧底栏
  function renderErrPop() {
    var pop = $('errPop');
    if (!pop) return;
    var errs = currentErrors();
    if (!S.errOpen || !errs.length) { pop.classList.add('hidden'); return; }
    $('errPopCount').textContent = String(errs.length);
    var list = $('errPopList');
    var sig = errs.length + '|' + errs[errs.length - 1];
    if (list._sig !== sig) {
      list.innerHTML = errs.map(function (e) { return '<li>' + esc(e) + '</li>'; }).join('');
      list._sig = sig;
    }
    pop.classList.remove('hidden');
    positionErrPop();
  }
  function positionErrPop() {
    var pop = $('errPop');
    var card = appRoot().querySelector('[data-section="progress"]');
    if (!pop || !card || pop.classList.contains('hidden')) return;
    var r = card.getBoundingClientRect();
    var vw = window.innerWidth, vh = window.innerHeight;
    var w = Math.min(Math.max(r.width, 400), vw - r.left - 14);
    pop.style.left = Math.round(r.left) + 'px';
    pop.style.width = Math.round(w) + 'px';
    pop.style.bottom = Math.round(vh - r.top + 8) + 'px';
    pop.style.maxHeight = Math.max(140, Math.round(r.top - 52)) + 'px';
  }
  function toggleErrPop(force) {
    S.errOpen = typeof force === 'boolean' ? force : !S.errOpen;
    patchProgress();
  }
  function copyErrors() {
    var text = currentErrors().join('\n');
    if (!text) return;
    var done = function () { toast('ok', '错误明细已复制'); };
    var fail = function () { toast('warn', '复制失败，请在浮层内手动选择文字'); };
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(done, fail);
      else fail();
    } catch (e) { fail(); }
  }

  /* ---------------- 交互 ---------------- */
  function busyNow() { return heavyBusy(); }

  function importPayload(which) {
    var s = (S.state && S.state.settings) || {};
    var isV = s.material !== 'P';
    var folderKind = !isV && s.image_object !== 'image_file';
    if (which === '1') return folderKind ? { mode: 'folder', recursive: false } : { mode: 'files', recursive: false };
    return folderKind ? { mode: 'folder', recursive: false, scan_children: true } : { mode: 'folder', recursive: false };
  }

  function selectedEditable() {
    return ((S.state && S.state.rows) || []).filter(function (r) { return r.selected && !r.locked; }).length;
  }

  function commitQuick() {
    var inp = appRoot().querySelector('input[data-act="quick"]');
    var text = inp ? inp.value : '';
    if (!cleanPath(text)) { toast('warn', '请先粘贴路径'); return; }
    if (inp) S.dirty.delete(inp);
    runHeavy(function () { return call('import', { text: text, recursive: false }); });
  }

  function commitBatchSku() {
    var v = String(S.batchSku || '').trim();
    if (!v) { toast('warn', '请先输入批量款号'); return; }
    if (!selectedEditable()) { toast('warn', '请先勾选要批量修改的行'); return; }
    call('batch', { sku: v });
  }

  function commitSku(input, id) {
    if (!id) return;
    var v = input.value;
    call('row', { id: id, sku: v }, {
      guard: function () {
        S.dirty.delete(input);
        var r = findRow(id);
        return !!r && !r.locked && v.trim().toUpperCase() !== String(r.sku || '');
      }
    });
  }

  function commitDate(input) {
    var v = normDate(input.value);
    if (!v) { toast('warn', '日期格式应为 YYYY-MM-DD'); return; }
    call('settings', { date: v }, {
      guard: function () {
        S.dirty.delete(input);
        return v !== String((S.state && S.state.settings && S.state.settings.date) || '');
      }
    });
  }

  function commitOutdir(input) {
    var v = input.value;
    call('settings', { output_dir: v }, {
      guard: function () {
        S.dirty.delete(input);
        var send = cleanPath(v) !== String((S.state && S.state.settings && S.state.settings.output_dir) || '');
        if (send) S.outEcho = v;
        return send;
      }
    });
  }

  function onClick(e) {
    var b = e.target.closest('button[data-act]');
    if (!b || !appRoot().contains(b) || b.disabled) return;
    var st = S.state;
    if (!st) return;
    var act = b.getAttribute('data-act');
    var val = b.getAttribute('data-val');
    if (act === 'progerr') { toggleErrPop(); return; }
    if (act === 'jumpmiss') { jumpMissing(); return; }
    if (act === 'dismissupd') { S.noticeDismissed = true; render(); return; }
    if (heavyBusy() && act !== 'checkupd') { toast('warn', '任务正在进行，请稍候'); return; }
    var s = st.settings || {};
    switch (act) {
      case 'mat': if (s.material !== val) call('settings', { material: val }); break;
      case 'imgobj': if (s.image_object !== val) call('settings', { image_object: val }); break;
      case 'ch': if (s.channel !== val) call('settings', { channel: val }); break;
      case 'today': call('settings', { date: todayISO() }); break;
      case 'op': if (s.operation !== val) call('settings', { operation: val }); break;
      case 'pickout': runHeavy(function () { return call('choose_output'); }); break;
      case 'imp': runHeavy(function () { return call('choose_import', importPayload(val)); }); break;
      case 'openpaste': openPaste(); break;
      case 'clear': call('clear'); break;
      case 'quickadd': commitQuick(); break;
      case 'select': call('select', { mode: val }); break;
      case 'bm':
        if (!selectedEditable()) { toast('warn', '请先勾选要批量修改的行'); break; }
        call('batch', { method: val });
        break;
      case 'bsku': commitBatchSku(); break;
      case 'method': {
        var id = rowIdOf(b);
        var r = id && findRow(id);
        if (r && r.method !== val) call('row', { id: id, method: val });
        break;
      }
      case 'checkupd': openUpdate(); break;
      case 'undo': runHeavy(function () { return call('undo'); }); break;
      case 'copy': runHeavy(function () { return call('copy_ledger'); }); break;
      case 'export': runHeavy(function () { return call('export'); }); break;
      case 'opendir': runHeavy(function () { return call('open_output'); }); break;
      case 'exec':
        runHeavy(function () {
          // 新一轮执行：清空上轮视觉标记，记录发起时的就绪数用于待执行初值
          S.hiddenIds = new Set(); S.failMap = {}; S.clearedFail = new Set();
          S.execStartReady = stats((S.state && S.state.rows) || []).ready;
          return call('execute');
        });
        break;
      default: break;
    }
  }

  function onChange(e) {
    var t = e.target;
    var act = t && t.getAttribute && t.getAttribute('data-act');
    if (!act || !S.state || busyNow()) return;
    switch (act) {
      case 'same': call('settings', { same_as_input: !!t.checked }); break;
      case 'sel': {
        var id = rowIdOf(t);
        if (id) call('row', { id: id, selected: !!t.checked });
        break;
      }
      case 'sku': commitSku(t, rowIdOf(t)); break;
      case 'date': commitDate(t); break;
      case 'outdir': commitOutdir(t); break;
      default: break;
    }
  }

  function onKey(e) {
    if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return;
    var t = e.target;
    var act = t && t.getAttribute && t.getAttribute('data-act');
    if (!act || busyNow()) return;
    switch (act) {
      case 'quick': e.preventDefault(); commitQuick(); break;
      case 'bskuinp': e.preventDefault(); commitBatchSku(); break;
      case 'sku': e.preventDefault(); commitSku(t, rowIdOf(t)); break;
      case 'date': e.preventDefault(); commitDate(t); break;
      case 'outdir': {
        e.preventDefault();
        var v = t.value;
        call('output_enter', { text: v }, { guard: function () { S.dirty.delete(t); S.outEcho = v; return true; } });
        break;
      }
      default: break;
    }
  }

  function onInput(e) {
    var t = e.target;
    if (!t || t.tagName !== 'INPUT') return;
    var act = t.getAttribute('data-act');
    if (act === 'bskuinp') { S.batchSku = t.value; return; }
    if (act === 'quick' || act === 'sku' || act === 'date' || act === 'outdir') S.dirty.add(t);
  }

  /* ---------------- 弹窗 ---------------- */
  function isOpen(id) { return !$(id).classList.contains('hidden'); }

  function openPaste() {
    $('pasteModal').classList.remove('hidden');
    syncModals();
    setTimeout(function () { $('pasteTextarea').focus(); }, 30);
  }
  function closePaste() { $('pasteModal').classList.add('hidden'); }
  function confirmPaste() {
    var ta = $('pasteTextarea');
    var text = ta.value;
    if (!text.trim()) { toast('warn', '请先粘贴至少一个路径'); return; }
    if (busyNow()) { toast('warn', '任务正在进行，请稍候'); return; }
    var rec = $('pasteRecursive');
    var btn = $('btnConfirmPaste');
    btn.disabled = true;
    runHeavy(function () {
      return call('import', { text: text, recursive: !!(rec && rec.checked && !rec.closest('.hidden')) });
    }).then(function (res) {
      btn.disabled = false;
      if (res && res.ok) { ta.value = ''; closePaste(); }
    });
  }

  function openUpdate() {
    $('updateModal').classList.remove('hidden');
    var inp = $('updRepo');
    if (!S.dirty.has(inp)) inp.value = (S.state && S.state.github_repo) || '';
    renderUpdate();
    setTimeout(function () { inp.focus(); }, 30);
    if (!S.update && !S.updChecking && !S.updError && normRepo(inp.value)) checkUpdate();
  }
  function versionLabel(v) { return 'v' + String(v || '').replace(/^v+/i, ''); }
  function takeUpdate(st) {
    if (st && Object.prototype.hasOwnProperty.call(st, 'update')) S.update = st.update || null;
  }

  function showCrash(item) {
    if (!item || !(item.id || item.type || item.error_type || item.message)) return;
    if (item.id && S.seenCrashIds.has(item.id)) return;
    if (item.id) S.seenCrashIds.add(item.id);
    item = Object.assign({}, item);
    item.type = item.type || item.error_type || 'ProgramError';
    item.message = item.message || item.type + '（无详细错误消息）';
    ['message', 'stack', 'source'].forEach(function (key) {
      item[key] = String(item[key] || '').replace(/((?:token|password|secret|api[_-]?key|authorization)["']?\s*[:=]\s*["']?)(?:Bearer\s+)?[^\s,"'}&]+/gi, '$1[REDACTED]')
        .replace(/\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b/g, '[REDACTED]');
    });
    var key = item.source + '|' + item.type + '|' + item.message;
    var now = Date.now(), previous = S.crashSeen[key];
    if (previous && previous.id === item.id) return;
    S.crashSeen[key] = { id: item.id, at: now };
    if (Object.keys(S.crashSeen).length > 100) delete S.crashSeen[Object.keys(S.crashSeen)[0]];
    S.crashHistory.push(item);
    if (S.crashHistory.length > 30) S.crashHistory.shift();
    if (previous && now - previous.at < 5000) return;
    S.crash = item;
    $('crashSummary').textContent = String(item.time || '').replace('T', ' ') + ' · ' + item.source + '\n' + item.type + '：' + item.message;
    $('crashStack').textContent = item.stack || '';
    $('crashExported').classList.add('hidden');
    $('btnCrashOpen').classList.add('hidden');
    $('crashModal').classList.remove('hidden');
  }

  function frontendError(source, error) {
    var item = { id: 'js-' + Date.now() + '-' + (++S.frontendErrorSeq), time: new Date().toISOString(), source: source,
      type: (error && error.name) || 'FrontendError', message: String((error && error.message) || error || '未知前端异常'),
      stack: String((error && error.stack) || error || '') };
    showCrash(item);
    // 不经过主 RPC 队列，桥接失败时不递归报告。
    var api = bridge();
    if (api) {
      try {
        Promise.resolve(api.call('report_frontend_error', item)).then(function (res) {
          if (res && res.program_error && res.program_error.id) S.seenCrashIds.add(res.program_error.id);
        }).catch(function () {});
      }
      catch (ignored) {}
    }
  }

  function exportCrash() {
    var api = bridge();
    function fallback() {
      var blob = new Blob(['\ufeff素材id命名工具 ' + ((S.state && S.state.version) || '') +
        '\n桥接不可用，浏览器下载兜底日志\n' + JSON.stringify(S.crashHistory, null, 2)], { type: 'text/plain;charset=utf-8' });
      var url = URL.createObjectURL(blob), a = document.createElement('a');
      a.href = url; a.download = '素材id命名工具_错误日志_' + new Date().toISOString().replace(/\D/g, '').slice(0, 14) + '.txt';
      a.click(); setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      $('crashExported').textContent = '后台桥接不可用，已使用浏览器下载兜底导出日志（下载位置由浏览器决定）。';
      $('crashExported').classList.remove('hidden');
    }
    if (!api) { fallback(); return; }
    try {
      Promise.resolve(api.call('export_error_log', {})).then(function (res) {
        if (!res || !res.ok || !res.exported) {
          if (res && res.ok === false) {
            $('crashExported').textContent = '导出失败：' + (res.message || '请检查桌面写入权限');
            $('crashExported').classList.remove('hidden');
          } else fallback();
          return;
        }
        $('crashExported').textContent = '已导出到桌面：' + res.exported.name + '\n' + res.exported.path;
        $('crashExported').classList.remove('hidden');
        $('btnCrashOpen').classList.remove('hidden');
      }, fallback);
    } catch (ignored) { fallback(); }
  }
  function closeUpdate() { $('updateModal').classList.add('hidden'); }
  function checkUpdate() {
    var inp = $('updRepo');
    var repo = normRepo(inp.value);
    if (!repo) { S.updError = '请先填写 GitHub 发布仓库（owner/repo）'; S.updDetails = ''; renderUpdate(); return; }
    if (busyNow()) { toast('warn', '任务正在进行，请稍候'); return; }
    inp.value = repo;
    S.updChecking = true; S.updError = ''; S.updDetails = ''; S.update = null;
    render();
    renderUpdate();
    call('check_update', { repo: repo }, { silent: true }).then(function (res) {
      if (!res || !res.ok) return { res: res, job: null };
      // 新后台：检查更新是后台任务，结果在 job.result.update
      return waitJob(res).then(function (job) { return { res: res, job: job }; });
    }).then(function (r) {
      var res = r.res, job = r.job;
      S.updChecking = false;
      if (!res) { S.update = null; S.updError = '检查失败：未能连接程序后台'; }
      else if (!res.ok) { S.update = null; S.updError = res.message || '检查失败'; S.updDetails = res.details || ''; }
      else if (job && job.status === 'failed') {
        S.update = null; S.updError = job.error || '检查失败';
        S.updDetails = (job.result && job.result.details) || '';
      } else {
        if (job && job.result && Object.prototype.hasOwnProperty.call(job.result, 'update')) S.update = job.result.update || null;
        S.updError = ''; S.dirty.delete(inp);
      }
      renderUpdate();
      render();
    });
  }
  function renderUpdate() {
    var st = S.state || {};
    var u = S.update;
    var busy = heavyBusy();
    $('updCurrent').textContent = '当前 ' + versionLabel(st.version || '-');
    var html = '';
    if (S.updChecking) {
      html = '<div class="upd-line"><i class="pulse"></i>正在连接 GitHub 检查最新 Release…</div>';
    } else if (S.updError) {
      html = '<div class="upd-err">' + esc(S.updError) + '</div>' +
        (S.updDetails ? '<details><summary class="upd-muted">展开详情</summary><pre class="toast-details">' + esc(S.updDetails) + '</pre></details>' : '');
    } else if (u) {
      html = u.available
        ? '<div class="upd-line">发现新版本 <span class="tag">' + esc(versionLabel(u.version)) + '</span></div>'
        : '<div class="upd-line none">已是最新版本 <span class="tag">' + esc(versionLabel(u.version)) + '</span></div>';
      html += u.notes ? '<div class="upd-notes">' + esc(u.notes) + '</div>' : '<div class="upd-muted">该版本未填写更新说明。</div>';
      if (u.available) {
        html += '<div class="upd-muted">点「安装更新」会下载新版 EXE' + (u.sha256_url ? '并校验 SHA256' : '') + '，完成后替换当前程序并重启。</div>';
      }
    } else {
      html = '<div class="upd-muted">填写 GitHub 发布仓库（owner/repo）后点「保存并检查」。仓库会被保存，下次打开此窗口会自动检查。</div>';
    }
    if (busy && S.live.tracked && S.live.progress) {
      var p = S.live.progress;
      var pct = p.total ? Math.min(100, Math.round(p.done * 100 / p.total)) : 0;
      html += '<div class="upd-line"><i class="pulse"></i>' + esc((PHASE_LABEL[p.phase] || '处理中') + (fmtProgress(p) ? ' ' + fmtProgress(p) : '…')) + '</div>' +
        '<div class="upd-prog"><span style="width:' + pct + '%"></span></div>';
    }
    $('updBody').innerHTML = html;
    $('btnOpenRel').disabled = !(u && u.url);
    $('btnApplyUpd').disabled = !(u && u.available) || busy || S.updChecking;
    $('btnCheckUpd').disabled = busy || S.updChecking;
    $('btnApplyUpd').textContent = busy ? '正在处理…' : '安装更新';
  }
  function syncModals() {
    if (isOpen('updateModal')) renderUpdate();
    var s = (S.state && S.state.settings) || {};
    var folderKind = s.material === 'P' && s.image_object !== 'image_file';
    var row = $('pasteRecursiveRow');
    if (row) row.classList.toggle('hidden', folderKind);
    var btn = $('btnConfirmPaste');
    if (btn && isOpen('pasteModal')) btn.disabled = busyNow();
  }

  function bindModals() {
    $('btnCrashClose').addEventListener('click', function () { $('crashModal').classList.add('hidden'); });
    $('btnCrashExport').addEventListener('click', exportCrash);
    $('btnCrashCopy').addEventListener('click', function () {
      var text = $('crashSummary').textContent;
      if (navigator.clipboard) navigator.clipboard.writeText(text).catch(function () {});
    });
    $('btnCrashOpen').addEventListener('click', function () { call('open_error_location'); });
    $('btnCancelPaste').addEventListener('click', closePaste);
    $('btnConfirmPaste').addEventListener('click', confirmPaste);
    $('pasteTextarea').addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); confirmPaste(); }
    });
    $('btnCloseUpd').addEventListener('click', closeUpdate);
    $('btnCheckUpd').addEventListener('click', checkUpdate);
    $('updRepo').addEventListener('input', function (e) { S.dirty.add(e.target); });
    $('updRepo').addEventListener('keydown', function (e) {
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); checkUpdate(); }
    });
    $('btnOpenRel').addEventListener('click', function () { call('open_release'); });
    $('btnApplyUpd').addEventListener('click', function () {
      if (!(S.update && S.update.available) || busyNow()) return;
      call('install_update').then(function () { renderUpdate(); });
    });
    ['pasteModal', 'updateModal'].forEach(function (id) {
      var m = $(id);
      m.addEventListener('mousedown', function (e) { m._downOnBackdrop = e.target === m; });
      m.addEventListener('click', function (e) {
        if (e.target === m && m._downOnBackdrop) m.classList.add('hidden');
      });
    });
    document.addEventListener('keydown', function (e) {
      if (e.key !== 'Escape') return;
      if (isOpen('updateModal')) closeUpdate();
      else if (isOpen('pasteModal')) closePaste();
      else if (S.errOpen) toggleErrPop(false);
    });
    $('btnErrClose').addEventListener('click', function () { toggleErrPop(false); });
    $('btnErrCopy').addEventListener('click', copyErrors);
    window.addEventListener('resize', positionErrPop);
  }

  /* ---------------- 提示条 ---------------- */
  function toast(tone, msg, details) {
    var stack = $('toastStack');
    if (!stack || !msg) return;
    var now = Date.now();
    S.toastLog.push({ tone: tone, message: String(msg), has_details: !!details, at: now });
    if (S.toastLog.length > 30) S.toastLog.shift();
    // 短时间内同样内容不重复堆叠
    var last = stack.lastElementChild;
    if (last && last._msg === msg && last._tone === tone && now - last._at < 1500) return;

    var el = document.createElement('div');
    el.className = 'toast ' + tone;
    el.setAttribute('role', tone === 'error' ? 'alert' : 'status');
    el._msg = msg; el._tone = tone; el._at = now;
    el.innerHTML = '<div class="toast-main"><div class="toast-msg"></div><button type="button" class="toast-x" aria-label="关闭">×</button></div>';
    el.querySelector('.toast-msg').textContent = String(msg);
    var expanded = false;
    if (details && String(details).trim()) {
      var more = document.createElement('button');
      more.type = 'button';
      more.className = 'toast-more';
      more.textContent = '展开详情';
      var pre = document.createElement('pre');
      pre.className = 'toast-details hidden';
      pre.textContent = String(details);
      more.addEventListener('click', function () {
        expanded = !expanded;
        pre.classList.toggle('hidden', !expanded);
        more.textContent = expanded ? '收起详情' : '展开详情';
        if (expanded) clearTimeout(timer); else arm(3000);
      });
      el.appendChild(more);
      el.appendChild(pre);
    }
    var timer = null;
    function dismiss() {
      clearTimeout(timer);
      if (!el.parentNode) return;
      el.classList.add('leaving');
      setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 180);
    }
    function arm(ms) { clearTimeout(timer); timer = setTimeout(dismiss, ms); }
    el.querySelector('.toast-x').addEventListener('click', dismiss);
    el.addEventListener('mouseenter', function () { clearTimeout(timer); });
    el.addEventListener('mouseleave', function () { if (!expanded) arm(2500); });
    stack.appendChild(el);
    while (stack.children.length > 4) stack.removeChild(stack.firstElementChild);
    arm(tone === 'error' ? 8000 : tone === 'warn' ? 6000 : 3500);
  }

  /* ---------------- smoke probe：成品 EXE 留证 ---------------- */
  function rectOf(el) {
    if (!el) return null;
    var r = el.getBoundingClientRect();
    return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height), right: Math.round(r.right), bottom: Math.round(r.bottom) };
  }
  function buildSnapshot() {
    var vw = window.innerWidth, vh = window.innerHeight;
    var app = appRoot();
    function inView(r) { return !!r && r.w > 0 && r.h > 0 && r.x >= -1 && r.y >= -1 && r.right <= vw + 1 && r.bottom <= vh + 1; }
    function txt(el) { return el ? el.innerText.replace(/\s+/g, ' ').trim() : null; }

    var sections = {};
    [['header', '.win-chrome'], ['hero', '.s1-hero-id'], ['kpi', '.s1-kpi-card'], ['left_stack', '.s1-left-stack'],
      ['material', '[data-section="material"]'], ['platform', '[data-section="platform"]'], ['output', '[data-section="output"]'],
      ['progress', '[data-section="progress"]'],
      ['right_card', '.s1-right-card'], ['quick_bar', '.quick-bar'], ['batch_strip', '.batch-strip'], ['list', '.list-wrap'],
      ['foot', '.s1-foot'], ['update_corner', '.upd-corner'], ['cta', '.cta-primary'],
      ['output_input', 'input[data-act="outdir"]'], ['output_pick', 'button[data-act="pickout"]']].forEach(function (p) {
      var r = rectOf(app.querySelector(p[1]));
      if (r) r.in_viewport = inView(r);
      sections[p[0]] = r;
    });

    var cards = Array.prototype.map.call(app.querySelectorAll('.s1-card, .s1-subcard, .s1-right-card'), function (el) {
      var cs = getComputedStyle(el);
      return { cls: el.className, section: el.getAttribute('data-section') || '', radius: cs.borderTopLeftRadius, bg: cs.backgroundColor, shadow: cs.boxShadow !== 'none', rect: rectOf(el) };
    });

    var appText = app.innerText;
    var kpiEl = app.querySelector('.s1-kpi-card');
    var kpiText = kpiEl ? kpiEl.innerText : '';
    var bodyText = document.body.innerText;
    var forbidden = FORBIDDEN.map(function (w) {
      return { word: w, in_app: appText.indexOf(w) >= 0, in_kpi: kpiText.indexOf(w) >= 0, in_body: bodyText.indexOf(w) >= 0 };
    });

    var matTitle = app.querySelector('[data-section="material"] .s1-sec-lbl');
    var outCard = app.querySelector('[data-section="output"]');
    var outTitle = outCard && outCard.querySelector('.s1-sec-lbl');
    var linkBar = app.querySelector('.s1-foot .link-bar');
    var firstFoot = linkBar && linkBar.firstElementChild;
    var heroTitle = app.querySelector('.s1-hero-title');
    var big = app.querySelector('.s1-stat .big');
    var mainCard = app.querySelector('.s1-kpi-card');

    var checks = {
      no_demo_switcher: !document.querySelector('.switcher-bar, .sw-tabs, #schemeTabs, .stage-outer'),
      shell_background: getComputedStyle(app).backgroundImage,
      white_cards_20px: cards.filter(function (c) { return /s1-card|s1-right-card/.test(c.cls); }).every(function (c) { return c.radius === '20px' && c.bg === 'rgb(255, 255, 255)'; }),
      kpi_big_numbers: Array.prototype.map.call(app.querySelectorAll('.s1-stat .big'), function (e) { return e.textContent; }),
      kpi_big_font_size: big ? getComputedStyle(big).fontSize : null,
      kpi_big_text_shadow: big ? getComputedStyle(big).textShadow : null,
      kpi_bar_segments: app.querySelectorAll('.s1-bar > span').length,
      kpi_text: kpiText.replace(/\s+/g, ' ').trim(),
      kpi_card_radius: mainCard ? getComputedStyle(mainCard).borderTopLeftRadius : null,
      hero_text_shadow: heroTitle ? getComputedStyle(heroTitle).textShadow : null,
      font_family: getComputedStyle(document.body).fontFamily,
      material_title: txt(matTitle),
      material_title_children: matTitle ? matTitle.children.length : null,
      material_title_has_vp_badge: matTitle ? (matTitle.children.length > 1 || /(^|[^A-Za-z])[VP]([^A-Za-z]|$)/.test(matTitle.innerText)) : null,
      output_title: txt(outTitle),
      output_title_has_extra: outTitle ? (outTitle.children.length > 1 || txt(outTitle) !== '输出位置') : null,
      output_card_text: txt(outCard),
      output_input_present: !!app.querySelector('input[data-act="outdir"]'),
      output_pick_present: !!app.querySelector('button[data-act="pickout"]'),
      undo_capsule_present: appText.indexOf(FORBIDDEN[1]) >= 0,
      foot_left_text: txt(firstFoot),
      foot_left_is_update: !!(firstFoot && firstFoot.classList.contains('upd-corner')),
      import_buttons: Array.prototype.map.call(app.querySelectorAll('button[data-act="imp"]'), function (e) { return e.textContent; })
    };

    var buttons = Array.prototype.filter.call(document.querySelectorAll('button'), function (b) {
      return b.getClientRects().length > 0;
    }).map(function (b) {
      var r = rectOf(b);
      return { text: txt(b), act: b.getAttribute('data-act') || b.id || '', val: b.getAttribute('data-val') || '', disabled: b.disabled, rect: r, in_viewport: inView(r), clipped: b.scrollWidth > b.clientWidth + 1 };
    });

    var de = document.documentElement;
    var intentional = /row-name|row-dir|new-id|new-sub|s1-code-val|prog-item|pi-src|pi-dst|pi-muted/;
    var clipped = Array.prototype.filter.call(app.querySelectorAll('button, label, span, .s1-sec-lbl, .s1-stat, .chip-act'), function (el) {
      return el.getClientRects().length > 0 && !intentional.test(el.className || '') && !(el.parentElement && intentional.test(el.parentElement.className || '')) && el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).display !== 'inline';
    }).map(function (el) { return { text: txt(el).slice(0, 40), cls: String(el.className || el.tagName) }; });
    var overflow = {
      doc: { scroll_w: de.scrollWidth, client_w: de.clientWidth, scroll_h: de.scrollHeight, client_h: de.clientHeight },
      horizontal: de.scrollWidth > de.clientWidth + 1,
      vertical: de.scrollHeight > de.clientHeight + 1,
      app_overflow_x: app.scrollWidth > app.clientWidth + 1,
      clipped_elements: clipped,
      ellipsized_cells: Array.prototype.filter.call(app.querySelectorAll('.row-name, .row-dir, .new-id, .new-sub'), function (el) { return el.scrollWidth > el.clientWidth + 1; }).length,
      left_stack_scrolls: (function () { var l = app.querySelector('.s1-left-stack'); return l ? l.scrollHeight > l.clientHeight + 1 : null; })(),
      out_of_viewport: Object.keys(sections).filter(function (k) { return sections[k] && !sections[k].in_viewport; })
    };

    var rows = Array.prototype.map.call(app.querySelectorAll('.row-pill'), function (el) {
      var cb = el.querySelector('input[type="checkbox"]');
      var sku = el.querySelector('.sku-inp');
      var act = el.querySelector('.m3-seg button.active');
      return {
        id: el.getAttribute('data-key'), status: el.getAttribute('data-status'),
        name: txt(el.querySelector('.row-name')), dir: txt(el.querySelector('.row-dir')),
        sku: sku ? sku.value : null, method: act ? act.getAttribute('data-val') : '',
        selected: cb ? cb.checked : null, locked: el.classList.contains('locked'),
        id_text: txt(el.querySelector('.new-id')), sub: txt(el.querySelector('.new-sub')), rect: rectOf(el)
      };
    });

    var st = S.state;
    var c = st ? stats(st.rows || []) : null;

    // —— 成品留证必需字段
    function hitVisible(el) {
      if (!el) return false;
      var r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return false;
      var x = r.left + r.width / 2, y = r.top + r.height / 2;
      if (x < 0 || y < 0 || x > vw || y > vh) return false;
      var hit = document.elementFromPoint(x, y);
      return !!hit && (hit === el || el.contains(hit));
    }
    function probe(el) {
      var r = rectOf(el);
      return { present: !!el, text: txt(el), rect: r, in_viewport: inView(r), visible: hitVisible(el), disabled: el ? !!el.disabled : null };
    }
    var bodyEl = document.body;
    var kpiNums = Array.prototype.map.call(app.querySelectorAll('.s1-stat .big'), function (e) { return parseInt(e.textContent, 10); });
    var outText = outCard ? outCard.innerText : '';
    var forbidden5 = {
      kpi_collision_defer: /防撞|顺延/.test(kpiText),
      undo_capsule: appText.indexOf(FORBIDDEN[1]) >= 0,
      collision_cover_3_layers: /防撞覆盖|覆盖\s*[3三]\s*层/.test(appText),
      material_title_vp_badge: checks.material_title_has_vp_badge === true,
      output_recheck_auto_add: /再勾选|自动加入/.test(outText)
    };
    var leftStack = app.querySelector('.s1-left-stack');
    var listEl = app.querySelector('.list-wrap');
    var progEl = app.querySelector('[data-section="progress"]');
    var lsRect = rectOf(leftStack);
    var leftCards = ['material', 'platform', 'output', 'progress'].map(function (k) {
      var r = rectOf(app.querySelector('[data-section="' + k + '"]'));
      var full = !!r && !!lsRect && inView(r) && r.y >= lsRect.y - 1 && r.bottom <= lsRect.bottom + 1;
      return { section: k, rect: r, fully_visible: full };
    });
    var progress = {
      present: !!progEl, rect: rectOf(progEl), tone: progEl ? progEl.getAttribute('data-tone') : null,
      text: txt(progEl), width_matches_output: !!(progEl && outCard) && Math.abs(progEl.getBoundingClientRect().width - outCard.getBoundingClientRect().width) < 1,
      bg: progEl ? getComputedStyle(progEl).backgroundColor : null, radius: progEl ? getComputedStyle(progEl).borderTopLeftRadius : null,
      fill_transition: (function () { var f = progEl && progEl.querySelector('.prog-fill'); return f ? getComputedStyle(f).transition : null; })(),
      live: S.live, last: S.last, polling: S.pollActive, job_rpc: S.jobRpc, pending_jobs: S.pendingJobs.slice(), err_open: S.errOpen
    };
    var required = {
      ready: !!st && app.getAttribute('data-ready') === '1',
      body: {
        scroll_w: bodyEl.scrollWidth, scroll_h: bodyEl.scrollHeight, client_w: bodyEl.clientWidth, client_h: bodyEl.clientHeight,
        doc_scroll_w: de.scrollWidth, doc_scroll_h: de.scrollHeight, doc_client_w: de.clientWidth, doc_client_h: de.clientHeight,
        overflow_x: bodyEl.scrollWidth > bodyEl.clientWidth + 1 || de.scrollWidth > de.clientWidth + 1,
        overflow_y: bodyEl.scrollHeight > bodyEl.clientHeight + 1 || de.scrollHeight > de.clientHeight + 1
      },
      output_input: probe(app.querySelector('input[data-act="outdir"]')),
      output_button: probe(app.querySelector('button[data-act="pickout"]')),
      update_button: probe(app.querySelector('.upd-corner')),
      execute_button: probe(app.querySelector('.cta-primary')),
      foot: probe(app.querySelector('.s1-foot')),
      progress_card: progress,
      left_cards: leftCards,
      left_cards_all_visible: leftCards.every(function (c) { return c.fully_visible; }),
      forbidden5: forbidden5,
      forbidden5_clean: !Object.keys(forbidden5).some(function (k) { return forbidden5[k]; }),
      kpi: (function () {
        if (st && execView(st)) {
          var e = execStats(st);
          return { mode: 'exec', pending: kpiNums[0], completed: kpiNums[1], failed: kpiNums[2] || 0,
            matches_state: kpiNums[0] === e.pending && kpiNums[1] === e.completed && (kpiNums[2] || 0) === e.failed };
        }
        return { mode: 'edit', ready: kpiNums[0], error: kpiNums[1], skip: kpiNums[2], matches_state: !!c && kpiNums[0] === c.ready && kpiNums[1] === c.error && kpiNums[2] === c.skip };
      })(),
      done_card: probe(app.querySelector('.done-card')),
      scroll: {
        left_stack_scrolls: leftStack ? leftStack.scrollHeight > leftStack.clientHeight + 1 : null,
        list_scrolls: listEl ? listEl.scrollHeight > listEl.clientHeight + 1 : null,
        list_rect: rectOf(listEl)
      }
    };

    return {
      ok: !!st,
      ready: required.ready,
      body: required.body,
      output_input: required.output_input,
      output_button: required.output_button,
      update_button: required.update_button,
      execute_button: required.execute_button,
      foot: required.foot,
      progress_card: required.progress_card,
      left_cards: required.left_cards,
      left_cards_all_visible: required.left_cards_all_visible,
      forbidden5: forbidden5,
      forbidden5_clean: required.forbidden5_clean,
      kpi: required.kpi,
      done_card: required.done_card,
      scroll: required.scroll,
      ts: new Date().toISOString(),
      viewport: { w: vw, h: vh, dpr: window.devicePixelRatio },
      bridge: { connected: !!bridge(), failed: S.bridgeFailed, error: S.bridgeError, calls: S.calls, last_result: S.lastResult },
      state_summary: st ? {
        rows: (st.rows || []).length, ready: c.ready, error: c.error, skip: c.skip,
        settings: st.settings, busy: !!st.busy, progress: st.progress, mode: st.mode || '', execution_summary: st.execution_summary || null, can_undo: !!st.can_undo,
        ledger_count: st.ledger_count, version: st.version, github_repo: st.github_repo
      } : null,
      sections: sections,
      cards: cards,
      checks: checks,
      forbidden: forbidden,
      forbidden_hits: forbidden.filter(function (f) { return f.in_app; }).map(function (f) { return f.word; }),
      buttons: buttons,
      overflow: overflow,
      rows: rows,
      toasts: S.toastLog.slice(-10),
      modals: { paste_open: isOpen('pasteModal'), update_open: isOpen('updateModal') },
      update: S.update
    };
  }
  window.__snapshot = function () {
    if (!S.state && !S.bridgeFailed) return null;
    try { return buildSnapshot(); }
    catch (e) { return { ok: false, error: String((e && (e.stack || e.message)) || e) }; }
  };

  /* ---------------- 启动 ---------------- */
  function boot() {
    if (S.booted || !bridge()) return;
    S.booted = true;
    call('state', {}, { silent: true }).then(function (res) {
      if (!res) {
        S.bridgeFailed = true;
        S.bridgeError = '首次读取 state 失败';
        renderBoot();
      } else if (!res.ok && res.message) {
        toast('error', res.message, res.details || '');
      } else if (res.ok) {
        setTimeout(function () {
          // 轻 RPC 立即返回；联网独立守护线程运行，不占主队列、不影响 busy。
          var api = bridge();
          if (!api) return;
          Promise.resolve(api.call('auto_check_update', {})).then(function () {
            function collect() {
              var backend = bridge();
              if (!backend) return;
              Promise.resolve(backend.call('state', {})).then(function (r) {
                if (r && r.state) {
                  takeUpdate(r.state); render(); if (isOpen('updateModal')) renderUpdate();
                  if (r.state.program_error) showCrash(r.state.program_error);
                  if (r.state.auto_update_running) setTimeout(collect, 300);
                }
              }).catch(function () {});
            }
            collect();
          }).catch(function () {});
        }, 2000);
      }
    });
  }

  function init() {
    window.addEventListener('programerror', function (e) { showCrash(e.detail); });
    window.addEventListener('error', function (e) { frontendError('window.onerror', e.error || e.message); });
    window.addEventListener('unhandledrejection', function (e) { frontendError('window.onunhandledrejection', e.reason); });
    var el = appRoot();
    el.addEventListener('click', onClick);
    el.addEventListener('change', onChange);
    el.addEventListener('keydown', onKey);
    el.addEventListener('input', onInput);
    el.addEventListener('focusout', function (e) {
      if (e.target && e.target.tagName === 'INPUT') setTimeout(render, 0);
    });
    bindModals();
    window.addEventListener('pywebviewready', boot);
    boot();
    var started = Date.now();
    var waiter = setInterval(function () {
      if (S.booted) { clearInterval(waiter); return; }
      boot();
      if (!S.booted && Date.now() - started > 8000) {
        clearInterval(waiter);
        S.bridgeFailed = true;
        S.bridgeError = 'window.pywebview.api.call 在 8 秒内未就绪';
        renderBoot();
      }
    }, 150);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
