/* OpenXTerm Workspace Controller — Multi-Tab xterm.js SSH/Local Terminal + SFTP + Snippets + Mini Telemetry */
(function(){
  const $ = s => document.querySelector(s);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
  const fmtB = (b) => {
    if (b == null) return '--';
    const u = ['B','KB','MB','GB','TB']; let i = 0, v = Number(b);
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (i ? v.toFixed(1) : Math.round(v)) + ' ' + u[i];
  };
  const fmtRate = (b) => fmtB(b) + '/s';
  const pct = (a, b) => b ? (100 * a / b) : 0;

  let currentMode = 'monitor'; // 'monitor' | 'workspace'
  let latestState = { servers: [] };
  let snippets = [];
  let tabs = []; // { id, server, title, isLocal, term, fit, ws, paneEl, status, fontSize }
  let activeTabId = null;
  let tabSeq = 1;
  let rightTab = 'monitor'; // 'monitor' | 'snippets'
  let showLeft = true;
  let showRight = true;
  let showSftp = false;
  let termFontSize = 14;

  // SFTP state
  let sftpServer = null;
  let sftpPath = '.';
  let sftpParent = '/';
  let sftpItems = [];
  let sftpLoading = false;

  // Editor state
  let editorCtx = null; // { server, path }

  function toast(msg, err) {
    if (window.OpenXTermBridge && window.OpenXTermBridge.toast) {
      window.OpenXTermBridge.toast(msg, err);
    } else {
      console.log(err ? 'ERR:' : 'OK:', msg);
    }
  }

  function maskIp(txt) {
    if (window.OpenXTermBridge && window.OpenXTermBridge.maskIpText) {
      return window.OpenXTermBridge.maskIpText(txt);
    }
    return txt;
  }

  function isHideIp() {
    return !!(window.OpenXTermBridge && window.OpenXTermBridge.isHideIp && window.OpenXTermBridge.isHideIp());
  }

  function getActiveTab() {
    return tabs.find(t => t.id === activeTabId) || null;
  }

  function setMode(mode) {
    currentMode = mode;
    const isMon = mode === 'monitor';
    const isWs = mode === 'workspace';
    const isFl = mode === 'flight';
    $('#mainMonitor').hidden = !isMon;
    $('#workspaceView').hidden = !isWs;
    const flEl = $('#flightView');
    if (flEl) flEl.hidden = !isFl;
    $('#modeMonitorBtn')?.classList.toggle('on', isMon);
    $('#modeWorkspaceBtn')?.classList.toggle('on', isWs);
    $('#modeFlightBtn')?.classList.toggle('on', isFl);
    $('#detailToggleBtn').style.display = isMon ? '' : 'none';
    $('#manageToggle').style.display = isMon ? '' : 'none';
    if (isWs) {
      renderLeftServers();
      renderRightPanel();
      setTimeout(() => fitActiveTerminal(), 50);
    }
    if (isFl && window.AeroOpsFlight?.onEnter) {
      window.AeroOpsFlight.onEnter();
    }
  }

  function updateLayoutClasses() {
    const el = $('#workspaceView');
    if (!el) return;
    el.classList.toggle('no-left', !showLeft);
    el.classList.toggle('no-right', !showRight);
    $('#wsToggleSftp').classList.toggle('on', showSftp);
    $('#wsToggleRight').classList.toggle('on', showRight);
    $('#wsToggleLeft').classList.toggle('on', showLeft);
    $('#wsSftpDrawer').hidden = !showSftp;
    setTimeout(() => fitActiveTerminal(), 40);
  }

  function fitActiveTerminal() {
    const t = getActiveTab();
    if (!t || !t.fit || !t.term) return;
    try {
      t.fit.fit();
      if (t.ws && t.ws.readyState === WebSocket.OPEN) {
        t.ws.send(JSON.stringify({ type: 'resize', cols: t.term.cols, rows: t.term.rows }));
      }
    } catch (_) {}
  }

  // ---------- Left Server List ----------
  function renderLeftServers() {
    const box = $('#wsSrvList');
    if (!box) return;
    const q = ($('#wsSrvSearch')?.value || '').trim().toLowerCase();
    const srvs = (latestState.servers || []).filter(s =>
      !q || (s.server + ' ' + (s.ip || '') + ' ' + (s.group || '')).toLowerCase().includes(q)
    );
    if (!srvs.length) {
      box.innerHTML = `<div style="padding:16px 8px;text-align:center;color:var(--mute);font-size:12px">
        ${latestState.servers?.length ? '无匹配服务器' : '尚未添加远程服务器<br>可先使用上方「本机终端」或点击下方添加'}
      </div>`;
      return;
    }

    const activeTab = getActiveTab();
    const groups = new Map();
    for (const s of srvs) {
      const g = s.group || '全部服务器';
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(s);
    }

    let html = '';
    for (const [grp, list] of groups.entries()) {
      if (groups.size > 1 || grp !== '全部服务器') {
        html += `<div class="ws-grp-lbl">${esc(grp)}</div>`;
      }
      for (const s of list) {
        const stCls = s.status === 'online' ? 'on' : (s.status === 'stale' || s.status === 'connecting' ? 'warn' : 'off');
        const isAct = activeTab && activeTab.server === s.server;
        const d = s.data;
        let bars = '';
        if (d) {
          const cpu = Math.round(d.cpu?.total || 0);
          const mem = Math.round(pct(d.mem?.used || 0, d.mem?.total || 0));
          const gs = (d.gpus || []).filter(g => !g.offline);
          const gpuStr = gs.length ? `<span>GPU ${Math.round(gs.reduce((a,g)=>a+(g.util||0),0)/gs.length)}%</span>` : '';
          bars = `<div class="ws-srv-bars num"><span>CPU ${cpu}%</span><span>RAM ${mem}%</span>${gpuStr}</div>`;
        }
        html += `<div class="ws-srv-item${isAct ? ' active' : ''}" data-ws-open="${esc(s.server)}">
          <div class="ws-srv-top">
            <span class="dot ${stCls}"></span>
            <span class="nm" title="${esc(s.server)}">${esc(s.server)}</span>
            <span class="acts">
              <button class="ws-ico-btn" data-ws-term="${esc(s.server)}" title="打开 SSH 终端">💻</button>
              <button class="ws-ico-btn" data-ws-sftp="${esc(s.server)}" title="打开 SFTP 文件管理">📁</button>
            </span>
          </div>
          <div class="ws-srv-sub">
            <span>${isHideIp() ? '•••.•••.•••.•••' : esc(s.ip || s.ssh || '')}</span>
            <span>${esc(s.gpuHint || (s.os === 'windows' ? 'Win' : 'Linux'))}</span>
          </div>
          ${bars}
        </div>`;
      }
    }
    box.innerHTML = html;
  }

  // ---------- Terminal Tabs ----------
  function renderTabs() {
    const bar = $('#wsTabs');
    if (!bar) return;
    bar.innerHTML = tabs.map(t => {
      const dotCls = t.status === 'ready' ? 'on' : (t.status === 'connecting' ? 'warn' : 'off');
      return `<div class="ws-tab${t.id === activeTabId ? ' on' : ''}" data-tab-id="${t.id}">
        <span class="dot ${dotCls}"></span>
        <span>${t.isLocal ? '🖥' : '💻'}</span>
        <span class="tname" title="${esc(t.title)}">${esc(t.title)}</span>
        <button class="tclose" data-tab-close="${t.id}" title="关闭标签">×</button>
      </div>`;
    }).join('');
    $('#wsEmpty').style.display = tabs.length ? 'none' : 'flex';
  }

  function activateTab(id) {
    activeTabId = id;
    for (const t of tabs) {
      t.paneEl.classList.toggle('on', t.id === id);
    }
    renderTabs();
    renderLeftServers();
    renderRightPanel();
    const cur = getActiveTab();
    if (cur) {
      setTimeout(() => {
        fitActiveTerminal();
        cur.term?.focus();
      }, 30);
      if (showSftp && !cur.isLocal && sftpServer !== cur.server) {
        openSftp(cur.server, '.');
      }
    }
  }

  function closeTab(id) {
    const idx = tabs.findIndex(t => t.id === id);
    if (idx < 0) return;
    const t = tabs[idx];
    try { t.ws?.close(); } catch (_) {}
    try { t.term?.dispose(); } catch (_) {}
    t.paneEl.remove();
    tabs.splice(idx, 1);
    if (activeTabId === id) {
      activeTabId = tabs[Math.max(0, idx - 1)]?.id || null;
    }
    if (activeTabId) activateTab(activeTabId);
    else { renderTabs(); renderLeftServers(); renderRightPanel(); }
  }

  function openTerminal(serverName, opts = {}) {
    setMode('workspace');
    const isLocal = serverName === '__local__';
    if (!window.Terminal) {
      toast('终端组件 xterm.js 未加载，请刷新页面', true);
      return;
    }
    const id = 'tab-' + (tabSeq++);
    const title = isLocal ? '本机终端' : serverName;

    const paneEl = document.createElement('div');
    paneEl.className = 'ws-term-pane';
    paneEl.id = 'pane-' + id;
    $('#wsTermStage').appendChild(paneEl);

    const term = new window.Terminal({
      fontSize: termFontSize,
      fontFamily: '"Cascadia Code","JetBrains Mono","Fira Code",Consolas,"Courier New",monospace',
      cursorBlink: true,
      scrollback: 5000,
      theme: {
        background: '#070a12',
        foreground: '#e8eef9',
        cursor: '#4fd1ff',
        cursorAccent: '#070a12',
        selectionBackground: 'rgba(79,209,255,0.28)',
        black: '#1a2133',
        red: '#ff5c7a',
        green: '#3ee6a8',
        yellow: '#ffb547',
        blue: '#5b9bff',
        magenta: '#b88cff',
        cyan: '#4fd1ff',
        white: '#dbe4f5',
        brightBlack: '#5c6985',
        brightRed: '#ff859b',
        brightGreen: '#6ef2c2',
        brightYellow: '#ffd080',
        brightBlue: '#8ab8ff',
        brightMagenta: '#d4b8ff',
        brightCyan: '#8ce3ff',
        brightWhite: '#ffffff',
      },
    });
    const fit = window.FitAddon ? new window.FitAddon.FitAddon() : null;
    if (fit) term.loadAddon(fit);
    if (window.WebLinksAddon) {
      try { term.loadAddon(new window.WebLinksAddon.WebLinksAddon()); } catch (_) {}
    }

    const tabObj = { id, server: serverName, title, isLocal, term, fit, ws: null, paneEl, status: 'connecting', initialCmd: opts.initialCmd || '' };
    tabs.push(tabObj);
    activateTab(id);

    term.open(paneEl);
    if (fit) { try { fit.fit(); } catch (_) {} }

    term.onData(data => {
      if (tabObj.ws && tabObj.ws.readyState === WebSocket.OPEN) {
        tabObj.ws.send(JSON.stringify({ type: 'input', data }));
      }
    });

    connectTabWs(tabObj);

    if (opts.withSftp && !isLocal) {
      showSftp = true;
      updateLayoutClasses();
      openSftp(serverName, '.');
    }
  }

  function connectTabWs(tabObj) {
    try { tabObj.ws?.close(); } catch (_) {}
    tabObj.status = 'connecting';
    renderTabs();
    const cols = tabObj.term?.cols || 120;
    const rows = tabObj.term?.rows || 32;
    const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
    const url = `${proto}${location.host}/ws/terminal?server=${encodeURIComponent(tabObj.server)}&cols=${cols}&rows=${rows}`;

    tabObj.term.writeln(`\x1b[36m[OpenXTerm] 正在连接 ${tabObj.title} ...\x1b[0m`);
    const ws = new WebSocket(url);
    tabObj.ws = ws;

    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (_) { return; }
      if (msg.type === 'output') {
        tabObj.term.write(msg.data || '');
      } else if (msg.type === 'ready') {
        tabObj.status = 'ready';
        renderTabs();
        fitActiveTerminal();
        tabObj.term.focus();
        if (tabObj.initialCmd) {
          const cmd = tabObj.initialCmd;
          tabObj.initialCmd = '';
          setTimeout(() => {
            if (tabObj.ws && tabObj.ws.readyState === WebSocket.OPEN) {
              tabObj.ws.send(JSON.stringify({ type: 'input', data: cmd + '\r' }));
            }
          }, 350);
        }
      } else if (msg.type === 'need_password') {
        showPasswordPrompt(tabObj, msg.msg || '请输入 SSH 密码：');
      } else if (msg.type === 'error') {
        tabObj.status = 'closed';
        renderTabs();
        tabObj.term.writeln(`\r\n\x1b[31m[错误] ${msg.msg || '连接失败'}\x1b[0m`);
      } else if (msg.type === 'exit') {
        tabObj.status = 'closed';
        renderTabs();
        tabObj.term.writeln(`\r\n\x1b[33m[${msg.msg || '会话已结束'} — 点击顶部「重连」可重新连接]\x1b[0m`);
      }
    };
    ws.onclose = () => {
      if (tabObj.status !== 'closed') {
        tabObj.status = 'closed';
        renderTabs();
      }
    };
    ws.onerror = () => {
      tabObj.status = 'closed';
      renderTabs();
    };
  }

  let pwTargetTab = null;
  function showPasswordPrompt(tabObj, msg) {
    pwTargetTab = tabObj;
    $('#wsPwMsg').textContent = msg;
    $('#wsPwInput').value = '';
    $('#wsPwOverlay').classList.add('show');
    setTimeout(() => $('#wsPwInput').focus(), 40);
  }
  function submitPasswordPrompt() {
    const pw = $('#wsPwInput').value;
    $('#wsPwOverlay').classList.remove('show');
    if (pwTargetTab && pwTargetTab.ws && pwTargetTab.ws.readyState === WebSocket.OPEN) {
      pwTargetTab.ws.send(JSON.stringify({ type: 'auth', password: pw }));
    }
    pwTargetTab = null;
  }

  // ---------- SFTP File Manager ----------
  async function openSftp(serverName, path = '.') {
    if (!serverName || serverName === '__local__') {
      toast('本机终端不支持 SFTP，请先选择一台远程 SSH 服务器', true);
      return;
    }
    sftpServer = serverName;
    showSftp = true;
    updateLayoutClasses();
    await loadSftpDir(path);
  }

  async function loadSftpDir(path) {
    if (!sftpServer) return;
    sftpLoading = true;
    $('#sftpSrvTag').textContent = sftpServer;
    $('#sftpTbody').innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--sub);padding:18px">⏳ 正在加载远程目录…</td></tr>`;
    try {
      const r = await fetch(`/api/sftp/list?server=${encodeURIComponent(sftpServer)}&path=${encodeURIComponent(path || '.')}`, { cache: 'no-store' }).then(x => x.json());
      if (!r.ok) {
        $('#sftpTbody').innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--red);padding:18px">✗ ${esc(r.msg || '读取目录失败')}</td></tr>`;
        return;
      }
      sftpPath = r.path || '/';
      sftpParent = r.parent || '/';
      sftpItems = r.items || [];
      $('#sftpPathInput').value = sftpPath;
      renderSftpTable();
    } catch (e) {
      $('#sftpTbody').innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--red);padding:18px">✗ 请求失败：${esc(e)}</td></tr>`;
    } finally {
      sftpLoading = false;
    }
  }

  function renderSftpTable() {
    const q = ($('#sftpFilter')?.value || '').trim().toLowerCase();
    const list = sftpItems.filter(it => !q || it.name.toLowerCase().includes(q));
    if (!list.length) {
      $('#sftpTbody').innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--mute);padding:18px">空目录（可直接拖放本机文件到此处上传）</td></tr>`;
      return;
    }
    $('#sftpTbody').innerHTML = list.map(it => {
      const mtime = it.mtime ? new Date(it.mtime * 1000).toLocaleString('zh-CN', { hour12: false }) : '--';
      const ico = it.isDir ? '📁' : '📄';
      const acts = it.isDir
        ? `<button class="ws-tbtn" data-sftp-ren="${esc(it.path)}" data-sftp-nm="${esc(it.name)}">重命名</button>
           <button class="ws-tbtn" style="color:#ff9fb1" data-sftp-del="${esc(it.path)}" data-sftp-nm="${esc(it.name)}">删除</button>`
        : `<button class="ws-tbtn" data-sftp-edit="${esc(it.path)}">编辑</button>
           <button class="ws-tbtn" data-sftp-dl="${esc(it.path)}">下载</button>
           <button class="ws-tbtn" data-sftp-ren="${esc(it.path)}" data-sftp-nm="${esc(it.name)}">重命名</button>
           <button class="ws-tbtn" style="color:#ff9fb1" data-sftp-del="${esc(it.path)}" data-sftp-nm="${esc(it.name)}">删除</button>`;
      return `<tr>
        <td><div class="sftp-name${it.isDir ? ' dir' : ''}" data-sftp-open="${esc(it.path)}" data-is-dir="${it.isDir ? '1' : '0'}">${ico} <span>${esc(it.name)}</span></div></td>
        <td class="num" style="color:var(--sub)">${it.isDir ? '—' : fmtB(it.size)}</td>
        <td style="font-family:monospace;font-size:11.5px;color:var(--mute)">${esc(it.mode)}</td>
        <td class="num" style="color:var(--mute);font-size:11.5px">${mtime}</td>
        <td><div class="sftp-acts">${acts}</div></td>
      </tr>`;
    }).join('');
  }

  async function openFileEditor(remotePath) {
    if (!sftpServer) return;
    toast('⏳ 正在读取文件…');
    try {
      const r = await fetch(`/api/sftp/read?server=${encodeURIComponent(sftpServer)}&path=${encodeURIComponent(remotePath)}`, { cache: 'no-store' }).then(x => x.json());
      if (!r.ok) { toast('✗ ' + (r.msg || '无法打开文件'), true); return; }
      editorCtx = { server: sftpServer, path: remotePath };
      $('#edPath').textContent = `[${sftpServer}] ${remotePath}`;
      $('#edText').value = r.content || '';
      $('#edMeta').textContent = `大小：${fmtB(r.size)} · 按 Ctrl+S 快速保存到远程服务器`;
      $('#editorModal').classList.add('show');
      setTimeout(() => $('#edText').focus(), 40);
    } catch (e) {
      toast('✗ 读取失败：' + e, true);
    }
  }

  async function saveFileEditor() {
    if (!editorCtx) return;
    const content = $('#edText').value;
    try {
      const r = await fetch('/api/sftp/write', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ server: editorCtx.server, path: editorCtx.path, content }),
      }).then(x => x.json());
      if (r.ok) {
        toast(`✓ 已保存 ${editorCtx.path} (${fmtB(r.size)})`);
        $('#edMeta').textContent = `已保存 · ${fmtB(r.size)} · ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`;
        loadSftpDir(sftpPath);
      } else {
        toast('✗ 保存失败：' + (r.msg || ''), true);
      }
    } catch (e) {
      toast('✗ 保存失败：' + e, true);
    }
  }

  async function uploadFilesToSftp(fileList) {
    if (!sftpServer) { toast('请先打开一台服务器的 SFTP 目录', true); return; }
    for (const file of fileList) {
      if (file.size > 45 * 1024 * 1024) {
        toast(`✗ ${file.name} 超过 45MB 限制`, true);
        continue;
      }
      toast(`⏳ 正在上传 ${file.name} (${fmtB(file.size)})…`);
      const buf = await file.arrayBuffer();
      let binary = '';
      const bytes = new Uint8Array(buf);
      const chunk = 0x8000;
      for (let i = 0; i < bytes.length; i += chunk) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
      }
      const dataBase64 = btoa(binary);
      try {
        const r = await fetch('/api/sftp/upload', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ server: sftpServer, dir: sftpPath, filename: file.name, dataBase64 }),
        }).then(x => x.json());
        if (r.ok) toast(`✓ 已上传 ${file.name}`);
        else toast(`✗ 上传 ${file.name} 失败：${r.msg || ''}`, true);
      } catch (e) {
        toast(`✗ 上传失败：${e}`, true);
      }
    }
    loadSftpDir(sftpPath);
  }

  // ---------- Right Panel: Mini Monitor & Snippets ----------
  async function loadSnippets() {
    try {
      const r = await fetch('/api/snippets', { cache: 'no-store' }).then(x => x.json());
      snippets = r.snippets || [];
      if (currentMode === 'workspace' && rightTab === 'snippets') renderRightPanel();
    } catch (_) {}
  }

  async function saveSnippetsToServer() {
    try {
      const r = await fetch('/api/snippets', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ snippets }),
      }).then(x => x.json());
      if (r.ok) { snippets = r.snippets; renderRightPanel(); }
    } catch (_) {}
  }

  function sendCommandToActiveTerminal(cmd, autoEnter = true) {
    const t = getActiveTab();
    if (!t || !t.ws || t.ws.readyState !== WebSocket.OPEN) {
      toast('请先打开一个已连接的终端标签页', true);
      return;
    }
    t.ws.send(JSON.stringify({ type: 'input', data: cmd + (autoEnter ? '\r' : '') }));
    t.term?.focus();
  }

  function renderRightPanel() {
    const body = $('#wsRightBody');
    if (!body) return;
    $('#wsRTabMon').classList.toggle('on', rightTab === 'monitor');
    $('#wsRTabSnip').classList.toggle('on', rightTab === 'snippets');

    if (rightTab === 'snippets') {
      const groups = new Map();
      for (const s of snippets) {
        const g = s.group || '常用命令';
        if (!groups.has(g)) groups.set(g, []);
        groups.get(g).push(s);
      }
      let html = `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
        <span style="font-size:12px;color:var(--sub)">点击命令立即发送到当前终端</span>
        <button class="ws-tbtn on" id="wsAddSnipBtn">+ 新建</button>
      </div>`;
      for (const [g, list] of groups.entries()) {
        html += `<div class="snip-grp">${esc(g)}</div>`;
        for (const it of list) {
          html += `<div class="snip-item" data-run-snip="${esc(it.id)}">
            <div class="sn">${esc(it.name)}</div>
            <div class="sc" title="${esc(it.cmd)}">${esc(it.cmd)}</div>
            <button class="snip-del" data-del-snip="${esc(it.id)}" title="删除">×</button>
          </div>`;
        }
      }
      body.innerHTML = html;
      return;
    }

    // Mini Telemetry for active server
    const tab = getActiveTab();
    const srvName = (tab && !tab.isLocal) ? tab.server : (latestState.servers?.[0]?.server || null);
    const srv = (latestState.servers || []).find(s => s.server === srvName);
    if (!srv) {
      body.innerHTML = `<div style="text-align:center;color:var(--mute);padding:26px 10px;font-size:12.5px">
        暂无服务器监控数据。<br>在左侧选择一台远程服务器连接即可查看实时 CPU / 内存 / GPU / 网络监控。
      </div>`;
      return;
    }
    const d = srv.data;
    if (!d) {
      body.innerHTML = `<div class="mini-stat">
        <div class="mini-stat-hd"><b>${esc(srv.server)}</b><span>${esc(srv.status)}</span></div>
        <div style="font-size:12px;color:var(--sub)">${esc(srv.error || '正在拉取主机实时数据…')}</div>
      </div>`;
      return;
    }
    const cpu = d.cpu?.total || 0;
    const memPct = pct(d.mem?.used || 0, d.mem?.total || 0);
    const rx = (d.net || []).reduce((a, n) => a + (n.rx || 0), 0);
    const tx = (d.net || []).reduce((a, n) => a + (n.tx || 0), 0);
    const gs = d.gpus || [];
    const dk = (d.disks || [])[0];
    const dkPct = dk ? pct(dk.used, dk.total) : 0;

    let gpuHtml = '';
    if (gs.length) {
      gpuHtml = `<div class="mini-stat">
        <div class="mini-stat-hd"><span>GPU / NPU (${gs.length})</span><b>${esc(srv.gpuHint || '')}</b></div>
        ${gs.map(g => {
          const u = Math.round(g.util || 0);
          const mp = pct(g.memUsed || 0, g.memTotal || 0);
          return `<div class="mini-gpu-row num">
            <div style="display:flex;justify-content:space-between;margin-bottom:4px">
              <span>#${g.index} ${esc((g.name || '').replace('NVIDIA GeForce ', '').replace('NVIDIA ', '').slice(0, 16))}</span>
              <b style="color:var(--cyan)">${u}% · ${g.temp != null ? Math.round(g.temp) + '°C' : '--'}</b>
            </div>
            <div class="bar"><i style="width:${mp.toFixed(1)}%;background:linear-gradient(90deg,var(--cyan),var(--violet))"></i></div>
            <div style="display:flex;justify-content:space-between;color:var(--mute);margin-top:3px">
              <span>显存 ${((g.memUsed || 0) / 1024).toFixed(1)} / ${((g.memTotal || 0) / 1024).toFixed(0)} GB</span>
              <span>${g.power != null ? Math.round(g.power) + 'W' : ''}</span>
            </div>
          </div>`;
        }).join('')}
      </div>`;
    }

    body.innerHTML = `
      <div class="mini-stat">
        <div class="mini-stat-hd"><b>${esc(srv.server)}</b><span style="color:var(--green)">● 在线</span></div>
        <div style="font-size:11.5px;color:var(--mute);margin-bottom:8px">${esc(d.host?.hostname || '')}${isHideIp() ? '' : (srv.ip ? ' · ' + esc(srv.ip) : '')}</div>
        <button class="ws-tbtn on" style="width:100%" data-jump-monitor="${esc(srv.server)}">📊 查看完整监控大屏 →</button>
      </div>
      <div class="mini-stat num">
        <div class="mini-stat-hd"><span>CPU (${d.host?.cores || '-'}核)</span><b>${cpu.toFixed(1)}%</b></div>
        <div class="bar"><i style="width:${Math.min(100, cpu)}%;background:var(--cyan)"></i></div>
        <div class="mini-stat-hd" style="margin-top:10px"><span>内存 (${fmtB(d.mem?.used)} / ${fmtB(d.mem?.total)})</span><b>${memPct.toFixed(0)}%</b></div>
        <div class="bar"><i style="width:${Math.min(100, memPct)}%;background:var(--violet)"></i></div>
        ${dk ? `<div class="mini-stat-hd" style="margin-top:10px"><span>磁盘 ${esc(dk.mount)}</span><b>${dkPct.toFixed(0)}%</b></div>
        <div class="bar"><i style="width:${Math.min(100, dkPct)}%;background:var(--green)"></i></div>` : ''}
      </div>
      <div class="mini-stat num">
        <div class="mini-stat-hd"><span>实时网络吞吐</span><span>负载 ${(d.load || []).slice(0, 2).join(' / ')}</span></div>
        <div style="display:flex;justify-content:space-between;font-size:12.5px">
          <span style="color:var(--cyan)">↓ ${fmtRate(rx)}</span>
          <span style="color:var(--pink)">↑ ${fmtRate(tx)}</span>
        </div>
      </div>
      ${gpuHtml}
    `;
  }

  // ---------- Event Wiring ----------
  function initWorkspace() {
    $('#modeMonitorBtn')?.addEventListener('click', () => setMode('monitor'));
    $('#modeWorkspaceBtn')?.addEventListener('click', () => setMode('workspace'));
    $('#wsLocalBtn')?.addEventListener('click', () => openTerminal('__local__'));
    $('#wsNewLocalTab')?.addEventListener('click', () => openTerminal('__local__'));
    $('#wsEmptyLocalBtn')?.addEventListener('click', () => openTerminal('__local__'));
    $('#wsEmptyAddBtn')?.addEventListener('click', () => window.openWizard && window.openWizard(3));
    $('#wsAddSrvBtn')?.addEventListener('click', () => window.openWizard && window.openWizard(3));
    $('#wsSrvSearch')?.addEventListener('input', renderLeftServers);

    $('#wsToggleLeft')?.addEventListener('click', () => { showLeft = !showLeft; updateLayoutClasses(); });
    $('#wsToggleRight')?.addEventListener('click', () => { showRight = !showRight; updateLayoutClasses(); });
    $('#wsToggleSftp')?.addEventListener('click', () => {
      showSftp = !showSftp;
      updateLayoutClasses();
      if (showSftp) {
        const t = getActiveTab();
        const target = (t && !t.isLocal) ? t.server : (sftpServer || latestState.servers?.[0]?.server || null);
        if (target) {
          if (sftpServer !== target || !sftpItems.length) openSftp(target, '.');
        } else {
          $('#sftpSrvTag').textContent = '未选择远程主机';
          $('#sftpTbody').innerHTML = `<tr><td colspan="5" style="text-align:center;color:var(--sub);padding:18px">当前无远程 SSH 服务器，请先在左侧添加服务器或点击服务器旁的 📁 图标</td></tr>`;
        }
      }
    });
    $('#wsRTabMon')?.addEventListener('click', () => { rightTab = 'monitor'; renderRightPanel(); });
    $('#wsRTabSnip')?.addEventListener('click', () => { rightTab = 'snippets'; renderRightPanel(); });

    $('#wsReconnect')?.addEventListener('click', () => { const t = getActiveTab(); if (t) connectTabWs(t); });
    $('#wsClear')?.addEventListener('click', () => { const t = getActiveTab(); if (t?.term) t.term.clear(); });
    $('#wsFontMinus')?.addEventListener('click', () => {
      termFontSize = Math.max(10, termFontSize - 1);
      tabs.forEach(t => { if (t.term) t.term.options.fontSize = termFontSize; });
      fitActiveTerminal();
    });
    $('#wsFontPlus')?.addEventListener('click', () => {
      termFontSize = Math.min(24, termFontSize + 1);
      tabs.forEach(t => { if (t.term) t.term.options.fontSize = termFontSize; });
      fitActiveTerminal();
    });

    // Password prompt
    $('#wsPwOk')?.addEventListener('click', submitPasswordPrompt);
    $('#wsPwCancel')?.addEventListener('click', () => { $('#wsPwOverlay').classList.remove('show'); pwTargetTab = null; });
    $('#wsPwInput')?.addEventListener('keydown', e => { if (e.key === 'Enter') submitPasswordPrompt(); });

    // SFTP toolbar
    $('#sftpUpBtn')?.addEventListener('click', () => loadSftpDir(sftpParent));
    $('#sftpHomeBtn')?.addEventListener('click', () => loadSftpDir('.'));
    $('#sftpRefreshBtn')?.addEventListener('click', () => loadSftpDir(sftpPath));
    $('#sftpPathInput')?.addEventListener('keydown', e => { if (e.key === 'Enter') loadSftpDir(e.target.value.trim() || '.'); });
    $('#sftpFilter')?.addEventListener('input', renderSftpTable);
    $('#sftpUploadBtn')?.addEventListener('click', () => $('#sftpFileInput').click());
    $('#sftpFileInput')?.addEventListener('change', e => {
      if (e.target.files?.length) uploadFilesToSftp(e.target.files);
      e.target.value = '';
    });
    $('#sftpMkdirBtn')?.addEventListener('click', async () => {
      if (!sftpServer) return;
      const name = prompt('新建文件夹名称：');
      if (!name || !name.trim()) return;
      const target = (sftpPath.endsWith('/') ? sftpPath : sftpPath + '/') + name.trim();
      const r = await fetch('/api/sftp/mkdir', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ server: sftpServer, path: target }),
      }).then(x => x.json());
      if (r.ok) { toast('✓ 已创建文件夹'); loadSftpDir(sftpPath); }
      else toast('✗ ' + (r.msg || '创建失败'), true);
    });

    // SFTP Drag & Drop upload
    const drawer = $('#wsSftpDrawer');
    if (drawer) {
      drawer.addEventListener('dragover', e => { e.preventDefault(); drawer.classList.add('drag-over'); });
      drawer.addEventListener('dragleave', () => drawer.classList.remove('drag-over'));
      drawer.addEventListener('drop', e => {
        e.preventDefault(); drawer.classList.remove('drag-over');
        if (e.dataTransfer?.files?.length) uploadFilesToSftp(e.dataTransfer.files);
      });
    }

    // Inline Editor
    $('#edCloseBtn')?.addEventListener('click', () => { $('#editorModal').classList.remove('show'); editorCtx = null; });
    $('#edSaveBtn')?.addEventListener('click', saveFileEditor);
    $('#edText')?.addEventListener('keydown', e => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); saveFileEditor(); }
    });

    // Delegated clicks inside workspace & monitor cards
    document.addEventListener('click', async e => {
      const openTermBtn = e.target.closest('[data-ws-term]');
      if (openTermBtn) { e.stopPropagation(); openTerminal(openTermBtn.dataset.wsTerm); return; }

      const openSftpBtn = e.target.closest('[data-ws-sftp]');
      if (openSftpBtn) { e.stopPropagation(); openTerminal(openSftpBtn.dataset.wsSftp, { withSftp: true }); return; }

      const srvItem = e.target.closest('[data-ws-open]');
      if (srvItem) { openTerminal(srvItem.dataset.wsOpen); return; }

      const closeBtn = e.target.closest('[data-tab-close]');
      if (closeBtn) { e.stopPropagation(); closeTab(closeBtn.dataset.tabClose); return; }

      const tabEl = e.target.closest('[data-tab-id]');
      if (tabEl) { activateTab(tabEl.dataset.tabId); return; }

      const jumpMon = e.target.closest('[data-jump-monitor]');
      if (jumpMon) {
        setMode('monitor');
        if (window.OpenXTermBridge?.setView) window.OpenXTermBridge.setView(jumpMon.dataset.jumpMonitor);
        return;
      }

      // SFTP row clicks
      const sftpOpen = e.target.closest('[data-sftp-open]');
      if (sftpOpen) {
        if (sftpOpen.dataset.isDir === '1') loadSftpDir(sftpOpen.dataset.sftpOpen);
        else openFileEditor(sftpOpen.dataset.sftpOpen);
        return;
      }
      const sftpEdit = e.target.closest('[data-sftp-edit]');
      if (sftpEdit) { openFileEditor(sftpEdit.dataset.sftpEdit); return; }
      const sftpDl = e.target.closest('[data-sftp-dl]');
      if (sftpDl) {
        window.open(`/api/sftp/download?server=${encodeURIComponent(sftpServer)}&path=${encodeURIComponent(sftpDl.dataset.sftpDl)}`, '_blank');
        return;
      }
      const sftpRen = e.target.closest('[data-sftp-ren]');
      if (sftpRen) {
        const oldPath = sftpRen.dataset.sftpRen;
        const oldName = sftpRen.dataset.sftpNm;
        const newName = prompt('输入新名称：', oldName);
        if (!newName || newName.trim() === oldName) return;
        const dir = oldPath.slice(0, oldPath.lastIndexOf('/') + 1);
        const r = await fetch('/api/sftp/rename', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ server: sftpServer, oldPath, newPath: dir + newName.trim() }),
        }).then(x => x.json());
        if (r.ok) { toast('✓ 重命名成功'); loadSftpDir(sftpPath); }
        else toast('✗ ' + (r.msg || '重命名失败'), true);
        return;
      }
      const sftpDel = e.target.closest('[data-sftp-del]');
      if (sftpDel) {
        if (!confirm(`确认永久删除远程文件/目录？\n${sftpDel.dataset.sftpDel}`)) return;
        const r = await fetch('/api/sftp/delete', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ server: sftpServer, path: sftpDel.dataset.sftpDel }),
        }).then(x => x.json());
        if (r.ok) { toast('✓ 已删除'); loadSftpDir(sftpPath); }
        else toast('✗ ' + (r.msg || '删除失败'), true);
        return;
      }

      // Snippets
      if (e.target.id === 'wsAddSnipBtn') {
        const name = prompt('快捷命令名称（如：查看日志）：');
        if (!name || !name.trim()) return;
        const cmd = prompt('要执行的命令内容：');
        if (!cmd || !cmd.trim()) return;
        const group = prompt('分组名称（可选）：', '自定义') || '自定义';
        snippets.push({ id: 's-' + Date.now(), name: name.trim(), cmd: cmd.trim(), group: group.trim(), autoEnter: true });
        await saveSnippetsToServer();
        toast('✓ 快捷命令已保存');
        return;
      }
      const delSnip = e.target.closest('[data-del-snip]');
      if (delSnip) {
        e.stopPropagation();
        snippets = snippets.filter(x => x.id !== delSnip.dataset.delSnip);
        await saveSnippetsToServer();
        return;
      }
      const runSnip = e.target.closest('[data-run-snip]');
      if (runSnip) {
        const s = snippets.find(x => x.id === runSnip.dataset.runSnip);
        if (s) sendCommandToActiveTerminal(s.cmd, s.autoEnter !== false);
        return;
      }
    });

    window.addEventListener('resize', () => {
      if (currentMode === 'workspace') fitActiveTerminal();
    });

    updateLayoutClasses();
    loadSnippets();
  }

  window.OpenXTermWorkspace = {
    openTerminal,
    openSftp,
    setMode,
    onStateUpdate(st) {
      latestState = st || { servers: [] };
      if (currentMode === 'workspace') {
        renderLeftServers();
        if (rightTab === 'monitor') renderRightPanel();
      }
    },
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initWorkspace);
  } else {
    initWorkspace();
  }
})();
