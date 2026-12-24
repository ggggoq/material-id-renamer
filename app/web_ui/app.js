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

  var S = {
    state: null,
    update: null,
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

  // 所有调用串行：guard 在轮到执行时才判断，避免 Enter + change 重复提交
  function call(action, payload, opts) {
    opts = opts || {};
    var run = function () {
      if (opts.guard && !opts.guard()) return Promise.resolve(null);
      var api = bridge();
      if (!api) {
        if (!opts.silent) toast('error', '未连接到程序后台，请从 EXE 启动后再操作', 'window.pywebview.api.call 不可用');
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
        if (!res || typeof res !== 'object') {
          if (!opts.silent) toast('error', '后台返回格式异常（' + action + '）', safeJson(res));
          return null;
        }
        S.lastResult = { action: action, ok: !!res.ok, message: res.message || '' };
        if (Object.prototype.hasOwnProperty.call(res, 'update')) S.update = res.update || null;
        if (res.state && typeof res.state === 'object') applyState(res.state);
        if (!opts.silent) {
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
        render();
        if (!opts.silent) toast('error', '与后台通信失败（' + action + '）', String((e && (e.stack || e.message)) || e));
        return null;
      });
    };
    var p = S.queue.then(run, run);
    S.queue = p.catch(function () { return null; });
    return p;
  }

  function applyState(st) {
    var prevBusy = !!(S.state && S.state.busy);
    S.state = st;
    render();
    syncModals();
    if (st.busy) startPoll(); else stopPoll();
    if (prevBusy && !st.busy && st.message) {
      var msg = String(st.message);
      var det = String(st.details || '').trim();
      var tone = /失败\s*[1-9]|错误|异常|无法|Error|Exception/i.test(msg) ? 'error' : (det ? 'warn' : 'ok');
      toast(tone, msg, det);
    }
  }

  // 仅在 busy 期间每 500ms 拉一次 state
  function startPoll() {
    if (S.pollTimer) return;
    S.pollTimer = setInterval(function () {
      if (S.polling) return;
      S.polling = true;
      call('state', {}, { silent: true }).then(function () { S.polling = false; }, function () { S.polling = false; });
    }, 500);
  }
  function stopPoll() {
    if (S.pollTimer) { clearInterval(S.pollTimer); S.pollTimer = null; }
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
      if (r.status === 'ready') c.ready++;
      else if (r.status === 'error') c.error++;
      else c.skip++;
    });
    return c;
  }

  function viewApp(st) {
    var s = st.settings || {};
    var rows = Array.isArray(st.rows) ? st.rows : [];
    var busy = !!st.busy;
    var D = busy ? ' disabled' : '';
    var c = stats(rows);
    var total = rows.length;
    var isV = s.material !== 'P';
    var kind = isV ? 'video_file' : (s.image_object === 'image_file' ? 'image_file' : 'image_folder');
    var same = !!s.same_as_input;
    var op = s.operation === 'move' ? 'move' : 'copy';
    var modeName = same ? '原地重命名' : (op === 'copy' ? '复制输出' : '移动输出');
    var modeReason = same ? '原地重命名' : (op === 'copy' ? '复制到输出目录（保原件）' : '移动到输出目录');
    var btnText = same ? '确认执行重命名 (' + c.ready + ')' : (op === 'copy' ? '确认复制输出 (' + c.ready + ')' : '确认移动输出 (' + c.ready + ')');
    var prog = st.progress || {};
    var progNum = fmtProgress(prog);
    var progText = (prog.label || '处理中') + (progNum ? ' ' + progNum : '…');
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
      (busy ? '<span class="chrome-busy"><i class="pulse"></i>' + esc(progText) + '</span>' : '<span></span>') +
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
      '<div class="s1-card s1-kpi-card" data-section="kpi">' +
        '<div class="s1-kpi-head"><span>本批素材状态总览</span><span>共 ' + total + ' 项</span></div>' +
        '<div class="s1-kpi-nums tabular">' +
          '<div class="s1-stat ok"><span class="big">' + c.ready + '</span><span class="lbl">就绪可执行</span></div>' +
          '<div class="s1-stat warn"><span class="big">' + c.error + '</span><span class="lbl">缺款号</span></div>' +
          '<div class="s1-stat"><span class="big">' + c.skip + '</span><span class="lbl">已跳过</span></div>' +
        '</div>' +
        // 冷启动（共 0 项）保留蓝/橙/粉三段示意，有数据时按真实比例
        '<div class="s1-bar">' +
          (total === 0
            ? '<span class="b-ready" style="flex:2"></span><span class="b-miss" style="flex:1"></span><span class="b-skip" style="flex:1"></span>'
            : (c.ready ? '<span class="b-ready" style="flex:' + c.ready + '"></span>' : '') +
              (c.error ? '<span class="b-miss" style="flex:' + c.error + '"></span>' : '') +
              (c.skip ? '<span class="b-skip" style="flex:' + c.skip + '"></span>' : '')) +
        '</div>' +
      '</div>' +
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
    html += '</div>'; // left-stack

    // 右侧主卡
    html += '<div class="s1-right-card" data-section="right">' +
      '<div class="r-top-actions">' +
        '<div class="btn-group">' +
          '<button type="button" class="chip-act" data-act="imp" data-val="1"' + D + '>' + esc(imp[0]) + '</button>' +
          '<button type="button" class="chip-act" data-act="imp" data-val="2"' + D + '>' + esc(imp[1]) + '</button>' +
          '<button type="button" class="chip-act" data-act="openpaste"' + D + '>粘贴多行地址</button>' +
        '</div>' +
        '<button type="button" class="chip-act muted" data-act="clear"' + (busy || !total ? ' disabled' : '') + '>清空列表</button>' +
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
      '<div class="list-wrap">' +
        (rows.length ? rows.map(function (r) { return viewRow(r, modeReason, busy); }).join('') :
          '<div class="list-empty">列表为空 · 粘贴路径、选择素材，或勾选「输入地址 = 输出地址」并填写路径</div>') +
      '</div>' +
      '<div class="s1-foot">' +
        '<div class="link-bar">' +
          '<button type="button" class="upd-corner' + (hasNew ? ' has-new' : '') + '" data-act="checkupd" title="从 GitHub Releases 检查新版 EXE"><i class="udot"></i>v' + esc(st.version || '') + ' · 检查更新</button>' +
          '<button type="button" class="link-btn" data-act="undo"' + (busy || !st.can_undo ? ' disabled' : '') + '>↺ 撤销上次操作</button>' +
          '<button type="button" class="link-btn" data-act="copy"' + D + '>复制台账(贴Excel)' + (st.ledger_count ? '<span class="cnt">' + (+st.ledger_count) + '</span>' : '') + '</button>' +
          '<button type="button" class="link-btn" data-act="export"' + D + '>导出 CSV</button>' +
          '<button type="button" class="link-btn" data-act="opendir"' + D + '>打开目录</button>' +
        '</div>' +
        '<button type="button" class="cta-primary' + (busy ? ' running' : '') + '" data-act="exec"' + (busy || !c.ready ? ' disabled' : '') + '>' + esc(busy ? progText : btnText) + '</button>' +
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
    var isErr = r.status === 'error';
    var dir = dirName(r.path);
    var hint = String(r.hint || '');
    var idText, idCls, sub, subCls;
    if (r.status === 'ready') {
      idText = baseName(r.target) || r.id_text || '';
      idCls = '';
      sub = hint || modeReason;
      subCls = /顺延|已有|冲突|占用/.test(hint) ? 'warn' : '';
    } else if (isErr) {
      idText = r.sku ? '待修正' : '缺款号 · 待补';
      idCls = 'warn';
      sub = r.error || hint || '请检查此行';
      subCls = 'warn';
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
    return '<div class="row-pill' + (isErr ? ' missing' : '') + (locked ? ' locked' : '') + '" data-key="' + esc(r.id) + '" data-status="' + esc(r.status || '') + '">' +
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

  /* ---------------- 交互 ---------------- */
  function busyNow() { return !!(S.state && S.state.busy); }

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
    call('import', { text: text, recursive: false });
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
        return cleanPath(v) !== String((S.state && S.state.settings && S.state.settings.output_dir) || '');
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
    if (st.busy && act !== 'checkupd') { toast('warn', '任务正在进行，请稍候'); return; }
    var s = st.settings || {};
    switch (act) {
      case 'mat': if (s.material !== val) call('settings', { material: val }); break;
      case 'imgobj': if (s.image_object !== val) call('settings', { image_object: val }); break;
      case 'ch': if (s.channel !== val) call('settings', { channel: val }); break;
      case 'today': call('settings', { date: todayISO() }); break;
      case 'op': if (s.operation !== val) call('settings', { operation: val }); break;
      case 'pickout': call('choose_output'); break;
      case 'imp': call('choose_import', importPayload(val)); break;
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
      case 'undo': call('undo'); break;
      case 'copy': call('copy_ledger'); break;
      case 'export': call('export'); break;
      case 'opendir': call('open_output'); break;
      case 'exec': call('execute'); break;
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
        call('output_enter', { text: v }, { guard: function () { S.dirty.delete(t); return true; } });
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
    call('import', { text: text, recursive: !!(rec && rec.checked && !rec.closest('.hidden')) }).then(function (res) {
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
  function closeUpdate() { $('updateModal').classList.add('hidden'); }
  function checkUpdate() {
    var inp = $('updRepo');
    var repo = normRepo(inp.value);
    if (!repo) { S.updError = '请先填写 GitHub 发布仓库（owner/repo）'; S.updDetails = ''; renderUpdate(); return; }
    if (busyNow()) { toast('warn', '任务正在进行，请稍候'); return; }
    inp.value = repo;
    S.updChecking = true; S.updError = ''; S.updDetails = '';
    renderUpdate();
    call('check_update', { repo: repo }, { silent: true }).then(function (res) {
      S.updChecking = false;
      if (!res) { S.update = null; S.updError = '检查失败：未能连接程序后台'; }
      else if (!res.ok) { S.update = null; S.updError = res.message || '检查失败'; S.updDetails = res.details || ''; }
      else { S.updError = ''; S.dirty.delete(inp); }
      renderUpdate();
      render();
    });
  }
  function renderUpdate() {
    var st = S.state || {};
    var u = S.update;
    var busy = !!st.busy;
    $('updCurrent').textContent = '当前 v' + (st.version || '-');
    var html = '';
    if (S.updChecking) {
      html = '<div class="upd-line"><i class="pulse"></i>正在连接 GitHub 检查最新 Release…</div>';
    } else if (S.updError) {
      html = '<div class="upd-err">' + esc(S.updError) + '</div>' +
        (S.updDetails ? '<details><summary class="upd-muted">展开详情</summary><pre class="toast-details">' + esc(S.updDetails) + '</pre></details>' : '');
    } else if (u) {
      html = u.available
        ? '<div class="upd-line">发现新版本 <span class="tag">' + esc(u.version) + '</span></div>'
        : '<div class="upd-line none">已是最新版本 <span class="tag">' + esc(u.version) + '</span></div>';
      html += u.notes ? '<div class="upd-notes">' + esc(u.notes) + '</div>' : '<div class="upd-muted">该版本未填写更新说明。</div>';
      if (u.available) {
        html += '<div class="upd-muted">点「安装更新」会下载新版 EXE' + (u.sha256_url ? '并校验 SHA256' : '') + '，完成后替换当前程序并重启。</div>';
      }
    } else {
      html = '<div class="upd-muted">填写 GitHub 发布仓库（owner/repo）后点「保存并检查」。仓库会被保存，下次打开此窗口会自动检查。</div>';
    }
    if (busy) {
      var p = st.progress || {};
      var pct = p.total ? Math.min(100, Math.round((+p.done || 0) * 100 / p.total)) : 0;
      html += '<div class="upd-line"><i class="pulse"></i>' + esc((p.label || '处理中') + (fmtProgress(p) ? ' ' + fmtProgress(p) : '…')) + '</div>' +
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
    });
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
    var intentional = /row-name|row-dir|new-id|new-sub|s1-code-val/;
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
      forbidden5: forbidden5,
      forbidden5_clean: !Object.keys(forbidden5).some(function (k) { return forbidden5[k]; }),
      kpi: { ready: kpiNums[0], error: kpiNums[1], skip: kpiNums[2], matches_state: !!c && kpiNums[0] === c.ready && kpiNums[1] === c.error && kpiNums[2] === c.skip },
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
      forbidden5: forbidden5,
      forbidden5_clean: required.forbidden5_clean,
      kpi: required.kpi,
      scroll: required.scroll,
      ts: new Date().toISOString(),
      viewport: { w: vw, h: vh, dpr: window.devicePixelRatio },
      bridge: { connected: !!bridge(), failed: S.bridgeFailed, error: S.bridgeError, calls: S.calls, last_result: S.lastResult },
      state_summary: st ? {
        rows: (st.rows || []).length, ready: c.ready, error: c.error, skip: c.skip,
        settings: st.settings, busy: !!st.busy, progress: st.progress, can_undo: !!st.can_undo,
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
      }
    });
  }

  function init() {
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
