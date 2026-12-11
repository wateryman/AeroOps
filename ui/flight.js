/* AeroOps Flight Orchestrator & ROS 1 Visualization Controller */
(function(){
  const $ = s => document.querySelector(s);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));

  let servers = [];
  let missions = [];
  let selectedServer = '';
  let selectedMissionId = '';
  let probeStatus = null;
  let activeLogWin = '';
  let logTimer = null;
  let videoStreaming = false;

  function toast(msg, err) {
    if (window.OpenXTermBridge?.toast) window.OpenXTermBridge.toast(msg, err);
  }

  function currentMission() {
    return missions.find(m => m.id === selectedMissionId) || missions[0] || null;
  }

  async function loadMissions() {
    try {
      const r = await fetch('/api/flight/missions', { cache: 'no-store' }).then(x => x.json());
      missions = r.missions || [];
      if (!selectedMissionId && missions.length) selectedMissionId = missions[0].id;
      renderMissionUI();
    } catch (_) {}
  }

  async function saveMissions() {
    syncMissionFromInputs();
    try {
      const r = await fetch('/api/flight/missions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ missions }),
      }).then(x => x.json());
      if (r.ok) {
        missions = r.missions || missions;
        toast('✓ 飞行任务编排已保存到本机');
        renderMissionUI();
      } else {
        toast('✗ 保存失败：' + (r.msg || ''), true);
      }
    } catch (e) {
      toast('✗ 保存失败：' + e, true);
    }
  }

  function syncMissionFromInputs() {
    const m = currentMission();
    if (!m) return;
    const sessIn = $('#flSessionInput');
    if (sessIn && sessIn.value.trim()) m.session = sessIn.value.trim();
    const rows = document.querySelectorAll('#flWinList .fl-win-row');
    if (!rows.length) return;
    const updated = [];
    rows.forEach((row, idx) => {
      const enabled = row.querySelector('[data-f="enabled"]')?.checked ?? true;
      const name = (row.querySelector('[data-f="name"]')?.value || `win${idx + 1}`).trim();
      const delay = Math.max(0, Math.min(60, Number(row.querySelector('[data-f="delay"]')?.value || 0)));
      const cmd = (row.querySelector('[data-f="cmd"]')?.value || '').trim();
      if (cmd) updated.push({ name, cmd, delay, enabled });
    });
    m.windows = updated;
  }

  function renderServerSelect() {
    const sel = $('#flServerSelect');
    if (!sel) return;
    const linuxSrvs = servers.filter(s => s.os !== 'windows');
    const prev = selectedServer;
    if (!selectedServer || !linuxSrvs.some(s => s.server === selectedServer)) {
      selectedServer = linuxSrvs[0]?.server || servers[0]?.server || '';
    }
    if (!servers.length) {
      sel.innerHTML = `<option value="">请先添加无人机 NX / Linux 服务器</option>`;
      return;
    }
    sel.innerHTML = servers.map(s => {
      const tag = s.status === 'online' ? '● ' : '○ ';
      return `<option value="${esc(s.server)}"${s.server === selectedServer ? ' selected' : ''}>${tag}${esc(s.server)}${s.os === 'windows' ? ' (Windows)' : ''}</option>`;
    }).join('');
    if (selectedServer && selectedServer !== prev && !$('#flightView').hidden) {
      refreshStatus();
    }
  }

  function renderMissionUI() {
    const sel = $('#flMissionSelect');
    const m = currentMission();
    if (!sel || !m) return;
    sel.innerHTML = missions.map(x =>
      `<option value="${esc(x.id)}"${x.id === m.id ? ' selected' : ''}>${esc(x.name)}</option>`
    ).join('');
    $('#flSessionInput').value = m.session || 'aero_flight';
    $('#flMissionDesc').textContent = m.desc || '多终端并行启动在远程 tmux 会话中，无线瞬断不断飞';

    const liveWinMap = new Map();
    if (probeStatus?.ok && Array.isArray(probeStatus.windows)) {
      for (const w of probeStatus.windows) liveWinMap.set(w.name, w);
    }

    const listEl = $('#flWinList');
    listEl.innerHTML = (m.windows || []).map((w, idx) => {
      const live = liveWinMap.get(w.name);
      const stBadge = live
        ? `<span class="fl-badge ok" style="padding:2px 7px;font-size:11px" title="运行中: ${esc(live.cmd)}">运行中</span>`
        : `<span class="fl-badge off" style="padding:2px 7px;font-size:11px">待命</span>`;
      return `<div class="fl-win-row${w.enabled ? '' : ' disabled'}" data-widx="${idx}">
        <input type="checkbox" data-f="enabled"${w.enabled ? ' checked' : ''} title="是否随一键起飞启动">
        <input type="text" data-f="name" value="${esc(w.name)}" placeholder="窗口名">
        <input type="number" data-f="delay" min="0" max="60" value="${Number(w.delay || 0)}" title="启动延迟（秒）">
        <input type="text" class="cmd-in" data-f="cmd" value="${esc(w.cmd)}" placeholder="ROS / Python 启动命令">
        <div class="fl-win-acts">
          ${stBadge}
          <button class="ws-tbtn" data-fl-log="${esc(w.name)}" title="查看该窗口实时日志">📜</button>
          <button class="ws-tbtn" data-fl-attach="${esc(w.name)}" title="在交互终端中接管该 tmux 窗口">💻</button>
          <button class="ws-tbtn" style="color:#ff9fb1" data-fl-delwin="${idx}" title="移除此窗口">×</button>
        </div>
      </div>`;
    }).join('');
  }

  function renderStatusBadges() {
    const box = $('#flBadges');
    if (!box) return;
    if (!probeStatus) {
      box.innerHTML = `<span class="fl-badge">点击「刷新状态」探测目标主机 ROS / tmux 环境</span>`;
      return;
    }
    if (!probeStatus.ok) {
      box.innerHTML = `<span class="fl-badge warn">⚠️ ${esc(probeStatus.msg || '探测失败')}</span>`;
      return;
    }
    const p = probeStatus;
    const bTmux = p.hasTmux ? `<span class="fl-badge ok">✓ tmux 就绪</span>` : `<span class="fl-badge warn">✗ 缺少 tmux</span>`;
    const bRos = p.rosMaster
      ? `<span class="fl-badge ok">● ROS ${esc(p.rosDistro || '1')} Master 在线 (${(p.topics || []).length} 话题)</span>`
      : `<span class="fl-badge off">○ ROS ${esc(p.rosDistro || '1')} Master 未运行</span>`;
    const bFox = p.foxgloveRunning
      ? `<span class="fl-badge ok">● Foxglove :8765 运行中</span>`
      : (p.foxgloveInstalled ? `<span class="fl-badge warn">○ Foxglove 已安装/未启动</span>` : `<span class="fl-badge off">✗ 未装 foxglove_bridge</span>`);
    const bVid = p.videoRunning
      ? `<span class="fl-badge ok">● Video :8080 运行中</span>`
      : (p.videoInstalled ? `<span class="fl-badge warn">○ Video 已安装/未启动</span>` : `<span class="fl-badge off">✗ 未装 web_video_server</span>`);
    box.innerHTML = bTmux + bRos + bFox + bVid;

    // Update Foxglove URL & install tip
    const host = p.hostIp || '127.0.0.1';
    const hideIp = window.OpenXTermBridge?.isHideIp && window.OpenXTermBridge.isHideIp();
    const displayHost = hideIp ? '•••.•••.•••.•••' : host;
    $('#flFoxUrl').textContent = `ws://${displayHost}:8765`;
    $('#flFoxUrl').dataset.rawUrl = `ws://${host}:8765`;

    const missing = [];
    if (!p.foxgloveInstalled) missing.push(`ros-${p.rosDistro || 'noetic'}-foxglove-bridge`);
    if (!p.videoInstalled) missing.push(`ros-${p.rosDistro || 'noetic'}-web-video-server`);
    if (!p.hasTmux) missing.push('tmux');
    const tipEl = $('#flInstallTip');
    if (missing.length) {
      const cmd = `sudo apt update && sudo apt install -y ${missing.join(' ')}`;
      tipEl.hidden = false;
      tipEl.innerHTML = `💡 检测到目标机尚未安装部分桥接工具，可在终端执行：<code>${esc(cmd)}</code> <button class="ws-tbtn" data-fl-copy="${esc(cmd)}">复制</button>`;
    } else {
      tipEl.hidden = true;
    }

    // Update image topic datalist & live ROS topics
    const dl = $('#flImgTopicList');
    if (dl) {
      const imgs = p.imageTopics?.length ? p.imageTopics : ['/camera/depth/image_raw', '/camera/color/image_raw', '/depth_image'];
      dl.innerHTML = imgs.map(t => `<option value="${esc(t)}">`).join('');
    }
    renderTopics();
    syncMissionFromInputs();
    renderMissionUI();
  }

  function renderTopics() {
    const box = $('#flTopicsWrap');
    if (!box) return;
    const topics = probeStatus?.topics || [];
    const imgSet = new Set(probeStatus?.imageTopics || []);
    const q = ($('#flTopicFilter')?.value || '').trim().toLowerCase();
    const list = topics.filter(t => !q || t.toLowerCase().includes(q));
    if (!list.length) {
      box.innerHTML = `<span style="color:var(--mute);font-size:12px">${topics.length ? '无匹配话题' : '暂无活跃 ROS 1 话题（启动 roscore / 节点后点击刷新）'}</span>`;
      return;
    }
    box.innerHTML = list.map(t => {
      const isImg = imgSet.has(t);
      return `<button class="fl-topic-chip${isImg ? ' img-tp' : ''}" data-fl-topic="${esc(t)}" data-is-img="${isImg ? '1' : '0'}" title="${isImg ? '点击预览图像流' : '点击复制话题名'}">${isImg ? '📷 ' : ''}${esc(t)}</button>`;
    }).join('');
  }

  async function refreshStatus(silent = false) {
    if (!selectedServer) return;
    const m = currentMission();
    const sess = m?.session || 'aero_flight';
    if (!silent) {
      $('#flBadges').innerHTML = `<span class="fl-badge">⏳ 正在探测 ${esc(selectedServer)} 的 tmux 与 ROS 1 状态…</span>`;
    }
    try {
      const r = await fetch(`/api/flight/status?server=${encodeURIComponent(selectedServer)}&session=${encodeURIComponent(sess)}`, { cache: 'no-store' }).then(x => x.json());
      probeStatus = r;
      renderStatusBadges();
    } catch (e) {
      probeStatus = { ok: false, msg: String(e) };
      renderStatusBadges();
    }
  }

  async function fetchPaneLog(winName) {
    if (!selectedServer || !winName) return;
    const m = currentMission();
    const sess = m?.session || 'aero_flight';
    activeLogWin = winName;
    $('#flLogTitle').textContent = `${selectedServer} · ${sess}:${winName}`;
    try {
      const r = await fetch(`/api/flight/pane-log?server=${encodeURIComponent(selectedServer)}&session=${encodeURIComponent(sess)}&window=${encodeURIComponent(winName)}`, { cache: 'no-store' }).then(x => x.json());
      const box = $('#flLogBox');
      box.textContent = r.log || (r.ok ? '(窗口暂无输出)' : '读取日志失败');
      box.scrollTop = box.scrollHeight;
    } catch (e) {
      $('#flLogBox').textContent = '请求日志失败：' + e;
    }
  }

  function updateVideoStream() {
    const stage = $('#flVideoStage');
    if (!stage) return;
    if (!videoStreaming) {
      stage.innerHTML = `<div class="fl-video-empty">点击上方「▶ 启动 Video (8080)」和「▶ 拉流预览」即可低延迟查看机载深度/相机压缩画面</div>`;
      return;
    }
    const host = probeStatus?.hostIp;
    if (!host) {
      toast('请先点击「刷新状态」获取目标主机地址', true);
      videoStreaming = false;
      return;
    }
    const topic = ($('#flVideoTopic')?.value || '/camera/depth/image_raw').trim();
    const width = Number($('#flVideoWidth')?.value || 480);
    const quality = Number($('#flVideoQuality')?.value || 50);
    const url = `http://${host}:8080/stream?topic=${encodeURIComponent(topic)}&type=mjpeg&width=${width}&quality=${quality}&_t=${Date.now()}`;
    stage.innerHTML = `<img id="flVideoImg" src="${esc(url)}" alt="ROS Video Stream">`;
    const img = $('#flVideoImg');
    if (img) {
      img.onerror = () => {
        stage.innerHTML = `<div class="fl-video-empty" style="color:var(--amber)">无法连接到视频流 <code>${esc(topic)}</code><br>请确认目标主机已启动 web_video_server (:8080) 且该图像话题正在发布数据。</div>`;
        videoStreaming = false;
      };
    }
  }

  function initFlight() {
    $('#modeFlightBtn')?.addEventListener('click', () => {
      if (window.OpenXTermWorkspace?.setMode) window.OpenXTermWorkspace.setMode('flight');
    });

    $('#flServerSelect')?.addEventListener('change', e => {
      selectedServer = e.target.value;
      videoStreaming = false;
      updateVideoStream();
      refreshStatus();
    });

    $('#flMissionSelect')?.addEventListener('change', e => {
      selectedMissionId = e.target.value;
      renderMissionUI();
      refreshStatus(true);
    });

    $('#flRefreshBtn')?.addEventListener('click', () => refreshStatus());
    $('#flOpenTermBtn')?.addEventListener('click', () => {
      if (selectedServer && window.OpenXTermWorkspace?.openTerminal) {
        window.OpenXTermWorkspace.openTerminal(selectedServer);
      }
    });

    $('#flSaveMissionBtn')?.addEventListener('click', saveMissions);
    $('#flNewMissionBtn')?.addEventListener('click', () => {
      const name = prompt('新建飞行编排名称（如：多机 NX 编队）：');
      if (!name || !name.trim()) return;
      const sess = prompt('tmux 会话名（仅字母数字下划线）：', 'aero_custom') || 'aero_custom';
      const id = 'm-' + Date.now();
      missions.push({
        id,
        name: name.trim(),
        session: sess.trim().replace(/[^A-Za-z0-9_.-]/g, '_') || 'aero_custom',
        desc: '自定义多终端 tmux 编排',
        windows: [
          { name: 'roscore', cmd: 'roscore', delay: 0, enabled: true },
          { name: 'node1', cmd: 'echo "hello uav"', delay: 2, enabled: true },
        ],
      });
      selectedMissionId = id;
      renderMissionUI();
      saveMissions();
    });

    $('#flDelMissionBtn')?.addEventListener('click', () => {
      if (missions.length <= 1) { toast('至少保留一个飞行任务模板', true); return; }
      const m = currentMission();
      if (!m || !confirm(`确认删除飞行编排「${m.name}」？`)) return;
      missions = missions.filter(x => x.id !== m.id);
      selectedMissionId = missions[0].id;
      saveMissions();
    });

    $('#flAddWinBtn')?.addEventListener('click', () => {
      syncMissionFromInputs();
      const m = currentMission();
      if (!m) return;
      m.windows.push({ name: `node${m.windows.length + 1}`, cmd: '', delay: 2, enabled: true });
      renderMissionUI();
    });

    $('#flLaunchBtn')?.addEventListener('click', async () => {
      if (!selectedServer) { toast('请先选择目标无人机/服务器', true); return; }
      syncMissionFromInputs();
      const m = currentMission();
      if (!m) return;
      if (!confirm(`确认在「${selectedServer}」的 tmux 会话 [${m.session}] 中并行起飞已启用的终端窗口？`)) return;
      toast('🚀 正在远程拉起多终端 tmux 飞行会话…');
      try {
        const r = await fetch('/api/flight/launch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ server: selectedServer, session: m.session, windows: m.windows }),
        }).then(x => x.json());
        toast((r.ok ? '✓ ' : '✗ ') + (r.msg || ''), !r.ok);
        setTimeout(() => refreshStatus(true), 800);
      } catch (e) {
        toast('✗ 起飞请求失败：' + e, true);
      }
    });

    $('#flStopBtn')?.addEventListener('click', async () => {
      if (!selectedServer) return;
      syncMissionFromInputs();
      const m = currentMission();
      if (!m) return;
      if (!confirm(`确认向「${selectedServer}」会话 [${m.session}] 的全部节点发送 Ctrl+C 并关闭会话？`)) return;
      try {
        const r = await fetch('/api/flight/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ server: selectedServer, session: m.session }),
        }).then(x => x.json());
        toast((r.ok ? '✓ ' : '✗ ') + (r.msg || ''), !r.ok);
        setTimeout(() => refreshStatus(true), 600);
      } catch (e) {
        toast('✗ 停止失败：' + e, true);
      }
    });

    $('#flLogAuto')?.addEventListener('change', e => {
      if (logTimer) { clearInterval(logTimer); logTimer = null; }
      if (e.target.checked && activeLogWin) {
        logTimer = setInterval(() => {
          if (!$('#flightView').hidden && activeLogWin) fetchPaneLog(activeLogWin);
        }, 2500);
      }
    });

    async function doBridge(action, port) {
      if (!selectedServer) { toast('请先选择目标主机', true); return; }
      toast('⏳ 正在执行桥接操作…');
      try {
        const r = await fetch('/api/flight/bridge', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ server: selectedServer, action, port }),
        }).then(x => x.json());
        toast((r.ok ? '✓ ' : '✗ ') + (r.msg || ''), !r.ok);
        setTimeout(() => refreshStatus(true), 1200);
      } catch (e) {
        toast('✗ 操作失败：' + e, true);
      }
    }

    $('#flStartFoxBtn')?.addEventListener('click', () => {
      if (probeStatus?.ok && probeStatus.foxgloveInstalled === false) {
        toast('⚠️ 目标主机尚未安装 foxglove_bridge，请先点击上方「复制」安装命令在终端安装', true);
        return;
      }
      doBridge('start_foxglove', 8765);
    });
    $('#flStopFoxBtn')?.addEventListener('click', () => doBridge('stop_foxglove', 8765));
    $('#flStartVidBtn')?.addEventListener('click', () => {
      if (probeStatus?.ok && probeStatus.videoInstalled === false) {
        toast('⚠️ 目标主机尚未安装 web_video_server，请先点击上方「复制」安装命令在终端安装', true);
        return;
      }
      doBridge('start_video', 8080);
    });
    $('#flStopVidBtn')?.addEventListener('click', () => { videoStreaming = false; updateVideoStream(); doBridge('stop_video', 8080); });

    $('#flCopyFoxBtn')?.addEventListener('click', async () => {
      const url = $('#flFoxUrl')?.dataset.rawUrl || $('#flFoxUrl')?.textContent;
      try { await navigator.clipboard.writeText(url); toast('✓ 已复制 ' + url + '，请粘贴到 Lichtblick / Foxglove'); }
      catch (_) { toast('请手动复制地址'); }
    });

    $('#flPlayVidBtn')?.addEventListener('click', () => { videoStreaming = true; updateVideoStream(); });
    $('#flPauseVidBtn')?.addEventListener('click', () => { videoStreaming = false; updateVideoStream(); });
    $('#flTopicFilter')?.addEventListener('input', renderTopics);

    document.addEventListener('click', async e => {
      const delWin = e.target.closest('[data-fl-delwin]');
      if (delWin) {
        syncMissionFromInputs();
        const m = currentMission();
        if (m) { m.windows.splice(Number(delWin.dataset.flDelwin), 1); renderMissionUI(); }
        return;
      }
      const logBtn = e.target.closest('[data-fl-log]');
      if (logBtn) { fetchPaneLog(logBtn.dataset.flLog); return; }

      const attBtn = e.target.closest('[data-fl-attach]');
      if (attBtn) {
        const m = currentMission();
        const sess = m?.session || 'aero_flight';
        const win = attBtn.dataset.flAttach;
        if (selectedServer && window.OpenXTermWorkspace?.openTerminal) {
          window.OpenXTermWorkspace.openTerminal(selectedServer, {
            initialCmd: `tmux attach -t ${sess}:${win} || tmux attach -t ${sess}`,
          });
        }
        return;
      }
      const cp = e.target.closest('[data-fl-copy]');
      if (cp) {
        try { await navigator.clipboard.writeText(cp.dataset.flCopy); toast('✓ 安装命令已复制'); }
        catch (_) {}
        return;
      }
      const tp = e.target.closest('[data-fl-topic]');
      if (tp) {
        const name = tp.dataset.flTopic;
        if (tp.dataset.isImg === '1') {
          $('#flVideoTopic').value = name;
          videoStreaming = true;
          updateVideoStream();
          toast('📷 已切换视频流话题：' + name);
        } else {
          try { await navigator.clipboard.writeText(name); toast('✓ 已复制话题：' + name); }
          catch (_) {}
        }
      }
    });

    $('#flWinList')?.addEventListener('change', e => {
      if (e.target?.dataset?.f === 'enabled') {
        e.target.closest('.fl-win-row')?.classList.toggle('disabled', !e.target.checked);
      }
      syncMissionFromInputs();
    });

    loadMissions();
  }

  window.AeroOpsFlight = {
    onEnter() {
      renderServerSelect();
      renderMissionUI();
      if (selectedServer) refreshStatus(false);
    },
    onStateUpdate(st) {
      servers = st?.servers || [];
      renderServerSelect();
      if (probeStatus?.ok && $('#flFoxUrl')) {
        const host = probeStatus.hostIp || '127.0.0.1';
        const hideIp = window.OpenXTermBridge?.isHideIp && window.OpenXTermBridge.isHideIp();
        $('#flFoxUrl').textContent = `ws://${hideIp ? '•••.•••.•••.•••' : host}:8765`;
      }
    },
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initFlight);
  else initFlight();
})();
