const DEFAULT_PULL_IMAGE = 'pytorch/pytorch:2.7.1-cuda12.8-cudnn9-devel';

const appState = {
  overview: null,
  storage: null,
  configData: null,
  filter: 'all',
  activeView: 'pool',
  expandedLeases: new Set(),
  shownPasswords: new Set(),
  staticPeersDraft: [],
  drawerMode: 'borrow', // 'borrow' | 'prepull'
  borrowTarget: null,
  selectedImg: '',
  imgMode: 'ready',
  activeTask: null,
  taskPollTimer: null
};

// --- API Helper ---
async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options
  });
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (_) {}
  if (!res.ok) {
    throw new Error((data && data.detail) || text || `HTTP ${res.status}`);
  }
  return data;
}

function fmtTime(startedAt) {
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - startedAt));
  const h = String(Math.floor(sec / 3600)).padStart(2, '0');
  const m = String(Math.floor((sec % 3600) / 60)).padStart(2, '0');
  const s = String(sec % 60).padStart(2, '0');
  return `${h}:${m}:${s}`;
}

function mbToGb(mb) {
  return (mb / 1024).toFixed(1);
}

function showToast(msg) {
  const wrap = document.getElementById('toast-wrap');
  const el = document.createElement('div');
  el.className = 'toast';
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transition = 'opacity 160ms ease';
    setTimeout(() => el.remove(), 180);
  }, 2400);
}

function copyText(text, msg) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).catch(() => {});
  } else {
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
  }
  showToast(msg || '已复制');
}

function escapeHtml(str) {
  return String(str || '').replace(/[&<>"']/g, m => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[m]));
}

// --- Data Fetching ---
async function loadOverview() {
  try {
    appState.overview = await api('/api/ui/overview');
    syncNavbarShare();
    renderPool();
    if (appState.activeView === 'space') renderLocalSpace();
  } catch (err) {
    console.error('loadOverview failed:', err);
  }
}

async function loadStorage() {
  try {
    appState.storage = await api('/api/ui/storage');
    renderStorage();
  } catch (err) {
    console.error('loadStorage failed:', err);
  }
}

function syncNavbarShare() {
  if (!appState.overview) return;
  const sharing = appState.overview.self_node.sharing_enabled;
  const toggle = document.getElementById('nav-share-toggle');
  if (toggle.checked !== sharing) toggle.checked = sharing;
  document.getElementById('nav-share-text').textContent = sharing ? '对外共享' : '已暂停';
}

// --- Render Pinned Active Leases ---
function renderActiveLeases() {
  const slot = document.getElementById('active-leases-slot');
  const sel = window.getSelection && window.getSelection();
  if (sel && !sel.isCollapsed && sel.anchorNode && slot.contains(sel.anchorNode)) {
    return;
  }
  const leases = appState.overview?.my_leases || [];
  if (!leases.length) {
    slot.innerHTML = '';
    return;
  }

  slot.innerHTML = leases.map(l => {
    const key = `${l.node_id}-${l.gpu_index}`;
    const isOpen = appState.expandedLeases.has(key);
    const pwdShown = appState.shownPasswords.has(key);
    const agentText = `SSH 连接命令: ssh ${l.alias}\n地址: root@${l.ip} -p ${l.ssh_port}\n工作目录: /workspace`;
    return `
      <div class="lease-banner">
        <div class="lease-banner-main">
          <div class="lease-banner-left">
            <span class="pulse-dot"></span>
            <div class="lease-banner-info">
              <span class="lease-banner-title">${escapeHtml(l.node_name)} · GPU ${l.gpu_index} (${escapeHtml(l.gpu_model)})</span>
              <span class="lease-banner-time tabular">已用 ${fmtTime(l.started_at)}</span>
            </div>
          </div>
          <div class="lease-banner-actions">
            <button class="ssh-chip-btn" data-copy-ssh="${escapeHtml(l.alias)}" title="点击复制 SSH 命令">
              <span>ssh ${escapeHtml(l.alias)}</span>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9"><rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
            </button>
            <button class="btn btn-bordered btn-sm" data-copy-agent="${escapeHtml(agentText)}">复制给 Agent</button>
            <button class="btn btn-danger-flat btn-sm" data-release="${escapeHtml(JSON.stringify({ node_id: l.node_id, node_name: l.node_name, ip: l.ip, http_port: l.http_port, gpu_index: l.gpu_index, alias: l.alias }))}">释放</button>
          </div>
        </div>
        <div class="lease-disclosure-bar">
          <button class="disclosure-toggle ${isOpen ? 'open' : ''}" data-toggle-lease="${escapeHtml(key)}">
            <span>${isOpen ? '收起连接详情' : '展开连接详情'}</span>
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"></polyline></svg>
          </button>
          <span class="mono" style="font-size:11.5px;color:var(--default-400);">${escapeHtml(l.ip)}:${l.ssh_port}</span>
        </div>
        <div class="lease-details ${isOpen ? 'open' : ''}">
          <div class="detail-grid">
            <div class="detail-item">
              <label>备用密码</label>
              <div class="detail-box">
                <span id="pwd-${escapeHtml(key)}">${pwdShown ? escapeHtml(l.password) : '••••••••••••'}</span>
                <div style="display:flex;gap:4px;">
                  <button class="btn btn-flat btn-sm" style="height:22px;padding:0 7px;font-size:11px;" data-toggle-pwd="${escapeHtml(key)}">${pwdShown ? '隐藏' : '显示'}</button>
                  <button class="btn btn-flat btn-sm" style="height:22px;padding:0 7px;font-size:11px;" data-copy-pwd="${escapeHtml(l.password)}">复制</button>
                </div>
              </div>
            </div>
            <div class="detail-item">
              <label>挂载路径</label>
              <div class="detail-box">
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(l.temp_dir)} → /workspace</span>
              </div>
            </div>
          </div>
          <div class="detail-item">
            <label>~/.ssh/config</label>
            <pre class="config-pre">${escapeHtml(l.ssh_config_block)}</pre>
          </div>
        </div>
      </div>
    `;
  }).join('');

  slot.querySelectorAll('[data-copy-ssh]').forEach(btn => {
    btn.addEventListener('click', () => copyText(`ssh ${btn.dataset.copySsh}`, '已复制 SSH 命令'));
  });
  slot.querySelectorAll('[data-copy-agent]').forEach(btn => {
    btn.addEventListener('click', () => copyText(btn.dataset.copyAgent, '已复制完整 SSH 信息，可直接发给 Agent'));
  });
  slot.querySelectorAll('[data-toggle-lease]').forEach(btn => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.toggleLease;
      if (appState.expandedLeases.has(k)) appState.expandedLeases.delete(k);
      else appState.expandedLeases.add(k);
      renderActiveLeases();
    });
  });
  slot.querySelectorAll('[data-toggle-pwd]').forEach(btn => {
    btn.addEventListener('click', () => {
      const k = btn.dataset.togglePwd;
      if (appState.shownPasswords.has(k)) appState.shownPasswords.delete(k);
      else appState.shownPasswords.add(k);
      renderActiveLeases();
    });
  });
  slot.querySelectorAll('[data-copy-pwd]').forEach(btn => {
    btn.addEventListener('click', () => copyText(btn.dataset.copyPwd, '已复制备用密码'));
  });
  slot.querySelectorAll('[data-release]').forEach(btn => {
    btn.addEventListener('click', () => promptRelease(JSON.parse(btn.dataset.release)));
  });
}

// --- Render Cluster Pool ---
function renderPool() {
  renderActiveLeases();
  if (!appState.overview) return;

  const peers = appState.overview.peers || [];
  const clientId = appState.overview.client_id;
  const onlineNodes = peers.filter(n => n.online);
  const offlineNodes = peers.filter(n => !n.online);

  let total = 0, idle = 0, used = 0;
  onlineNodes.forEach(n => (n.gpus || []).forEach(g => {
    total++;
    if (g.status === 'IDLE') idle++;
    else used++;
  }));

  const filters = [
    { id: 'all', label: '全部', count: total },
    { id: 'IDLE', label: '可借', count: idle },
    { id: 'USED', label: '使用中', count: used }
  ];
  const bar = document.getElementById('filter-bar');
  bar.innerHTML = filters.map(f => `
    <button class="filter-pill ${appState.filter === f.id ? 'active' : ''}" data-filter="${f.id}">
      <span>${f.label}</span>
      <span class="count tabular">${f.count}</span>
    </button>
  `).join('');
  bar.querySelectorAll('[data-filter]').forEach(btn => {
    btn.addEventListener('click', () => {
      appState.filter = btn.dataset.filter;
      renderPool();
    });
  });

  const poolEl = document.getElementById('pool-list');
  if (!onlineNodes.length) {
    poolEl.innerHTML = `
      <div class="node-card" style="padding:40px 24px;text-align:center;color:var(--default-500);font-size:13px;">
        暂未发现局域网内其他在线节点，可在右上角设置中添加静态节点 IP。
      </div>
    `;
  } else {
    const html = onlineNodes.map(node => {
      const gpus = (node.gpus || []).filter(g => {
        if (appState.filter === 'all') return true;
        if (appState.filter === 'IDLE') return g.status === 'IDLE';
        return g.status !== 'IDLE';
      });
      if (!gpus.length) return '';

      return `
        <div class="node-card">
          <div class="node-head">
            <div class="node-title-wrap">
              <span class="online-dot"></span>
              <span class="node-title">${escapeHtml(node.node_name)}</span>
              <span class="node-tooltip">${escapeHtml(node.ip)}:${node.http_port} · 配额 ${node.max_cpu_cores}C / ${node.max_memory_gb}G</span>
            </div>
          </div>
          ${gpus.map(g => renderGpuRow(node, g, clientId)).join('')}
        </div>
      `;
    }).join('');

    poolEl.innerHTML = html || `
      <div class="node-card" style="padding:36px;text-align:center;color:var(--default-500);font-size:13px;">
        当前筛选下没有匹配的显卡
      </div>
    `;

    poolEl.querySelectorAll('[data-borrow]').forEach(btn => {
      btn.addEventListener('click', () => {
        const { nodeId, gpuIndex } = JSON.parse(btn.dataset.borrow);
        openBorrow(nodeId, gpuIndex);
      });
    });
    poolEl.querySelectorAll('[data-release]').forEach(btn => {
      btn.addEventListener('click', () => promptRelease(JSON.parse(btn.dataset.release)));
    });
  }

  const offSlot = document.getElementById('offline-slot');
  offSlot.innerHTML = offlineNodes.length
    ? `<div class="offline-line">离线设备 (${offlineNodes.length})：${offlineNodes.map(n => escapeHtml(n.node_name)).join('、')}</div>`
    : '';
}

function renderGpuRow(node, gpu, clientId) {
  const totalGb = Math.max(1, Math.round(gpu.total_vram_mb / 1024));
  const usedGb = mbToGb(gpu.used_vram_mb);
  const pct = gpu.total_vram_mb ? Math.min(100, Math.round((gpu.used_vram_mb / gpu.total_vram_mb) * 100)) : 0;
  const isIdle = gpu.status === 'IDLE';
  const dockerReady = node.docker_available !== false;
  const isMine = gpu.status === 'ALLOCATED' && gpu.lease && gpu.lease.client_id === clientId;
  const isMuted = !(isIdle && dockerReady) && !isMine;

  const fillCls =
    (isIdle && dockerReady) ? 'fill-idle' :
    gpu.status === 'ALLOCATED' ? 'fill-allocated' :
    gpu.status === 'HOST_BUSY' ? 'fill-busy' : 'fill-paused';

  let statusHtml = '';
  let actionHtml = '';

  if (isIdle && !dockerReady) {
    statusHtml = `<span class="status-plain">Docker 未启动</span>`;
    actionHtml = `<button class="btn btn-flat btn-sm" disabled>不可用</button>`;
  } else if (isIdle) {
    statusHtml = `<span class="hero-chip chip-idle"><span class="chip-dot"></span>空闲</span>`;
    actionHtml = `<button class="btn btn-solid btn-sm" data-borrow="${escapeHtml(JSON.stringify({ nodeId: node.node_id, gpuIndex: gpu.index }))}">借用</button>`;
  } else if (gpu.status === 'ALLOCATED' && gpu.lease) {
    const dur = fmtTime(gpu.lease.started_at);
    statusHtml = isMine
      ? `<span class="hero-chip chip-allocated tabular"><span class="chip-dot"></span>我 · ${dur}</span>`
      : `<span class="status-plain tabular">${escapeHtml(gpu.lease.borrower)} · ${dur}</span>`;
    const myLease = (appState.overview.my_leases || []).find(l => l.node_id === node.node_id && l.gpu_index === gpu.index);
    actionHtml = isMine
      ? `<button class="btn btn-danger-flat btn-sm" data-release="${escapeHtml(JSON.stringify({ node_id: node.node_id, node_name: node.node_name, ip: node.ip, http_port: node.http_port, gpu_index: gpu.index, alias: myLease?.alias || '' }))}">释放</button>`
      : `<button class="btn btn-flat btn-sm" disabled>使用中</button>`;
  } else if (gpu.status === 'PAUSED') {
    statusHtml = `<span class="status-plain">暂停共享</span>`;
    actionHtml = `<button class="btn btn-flat btn-sm" disabled>已暂停</button>`;
  } else {
    statusHtml = `<span class="status-plain">机主自用</span>`;
    actionHtml = `<button class="btn btn-flat btn-sm" disabled>自用中</button>`;
  }

  return `
    <div class="gpu-row ${isMuted ? 'is-muted' : ''}">
      <div class="gpu-col-id">
        <span class="gpu-idx">G${gpu.index}</span>
        <span class="gpu-name" title="${escapeHtml(gpu.model)}">${escapeHtml(gpu.model)}</span>
      </div>
      <div class="gpu-col-vram">
        <div class="vram-text tabular">${usedGb} / ${totalGb} GB · ${gpu.utilization}% · ${gpu.temperature}℃</div>
        <div class="vram-bar"><div class="vram-fill ${fillCls}" style="width:${pct}%"></div></div>
      </div>
      <div class="gpu-col-status">${statusHtml}</div>
      <div class="gpu-col-action">${actionHtml}</div>
    </div>
  `;
}

// --- Render Local Space ---
function renderLocalSpace() {
  if (!appState.overview) return;
  const self = appState.overview.self_node;
  const sharing = self.sharing_enabled;
  const gpus = self.gpus || [];
  const hasManaged = gpus.some(g => g.status === 'ALLOCATED');

  const card = document.getElementById('local-gpu-card');
  const rowsHtml = gpus.length ? gpus.map(g => {
    const totalGb = Math.max(1, Math.round(g.total_vram_mb / 1024));
    const usedGb = mbToGb(g.used_vram_mb);
    const pct = g.total_vram_mb ? Math.min(100, Math.round((g.used_vram_mb / g.total_vram_mb) * 100)) : 0;
    const fillCls = g.status === 'ALLOCATED' ? 'fill-allocated' : sharing ? 'fill-idle' : 'fill-paused';
    const rightCol = g.status === 'ALLOCATED' && g.lease
      ? `<span class="hero-chip chip-allocated tabular"><span class="chip-dot"></span>${escapeHtml(g.lease.borrower)} 使用中</span>`
      : `<span class="status-plain">无外部容器</span>`;
    return `
      <div class="gpu-row" style="grid-template-columns: 195px 1fr auto;">
        <div class="gpu-col-id">
          <span class="gpu-idx">G${g.index}</span>
          <span class="gpu-name">${escapeHtml(g.model)}</span>
        </div>
        <div class="gpu-col-vram">
          <div class="vram-text tabular">${usedGb} / ${totalGb} GB · ${g.utilization}% · ${g.temperature}℃</div>
          <div class="vram-bar"><div class="vram-fill ${fillCls}" style="width:${pct}%"></div></div>
        </div>
        <div class="gpu-col-action">${rightCol}</div>
      </div>
    `;
  }).join('') : `<div style="padding:20px;color:var(--default-500);font-size:13px;">未检测到本机 NVIDIA GPU</div>`;

  card.innerHTML = `
    <div class="node-head">
      <div class="node-title-wrap">
        <span class="online-dot" style="background:${sharing ? 'var(--success)' : 'var(--default-400)'}"></span>
        <span class="node-title">${escapeHtml(self.node_name)}</span>
        <span class="node-tooltip">${escapeHtml(self.ip)}:${self.http_port} · 配额 ${self.max_cpu_cores}C / ${self.max_memory_gb}G</span>
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        ${hasManaged ? `<button class="btn btn-danger-flat btn-sm" id="btn-force-stop-local">强制停止容器</button>` : ''}
        <span class="hero-chip ${sharing ? 'chip-idle' : 'chip-paused'}">
          <span class="chip-dot"></span>${sharing ? '对外共享中' : '已暂停共享'}
        </span>
      </div>
    </div>
    ${rowsHtml}
  `;

  const forceBtn = document.getElementById('btn-force-stop-local');
  if (forceBtn) {
    forceBtn.addEventListener('click', async () => {
      try {
        const res = await api('/api/ui/local/force-stop', { method: 'POST' });
        showToast(`已强制停止 ${res.stopped} 个受管容器`);
        await loadOverview();
        await loadStorage();
      } catch (err) {
        showToast(err.message);
      }
    });
  }

  // Render local wrapped images list
  const wrapped = (self.ready_images || []).filter(i => i.is_wrapped);
  document.getElementById('local-images-count').textContent = wrapped.length ? `· ${wrapped.length}` : '';
  const imgCard = document.getElementById('local-images-card');
  if (!wrapped.length) {
    imgCard.innerHTML = `<div style="padding:20px 18px;color:var(--default-500);font-size:13px;">暂无本地镜像</div>`;
  } else {
    imgCard.innerHTML = wrapped.map(img => `
      <div class="local-img-row">
        <span class="mono" style="font-size:13px;font-weight:550;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(img.name)}</span>
        <div style="display:flex;align-items:center;gap:14px;flex-shrink:0;">
          <span class="tabular" style="font-size:12.5px;color:var(--default-500);">${(img.size_mb / 1024).toFixed(1)} GB</span>
          <button class="btn btn-danger-flat btn-sm" data-del-img="${escapeHtml(img.name)}">删除</button>
        </div>
      </div>
    `).join('');

    imgCard.querySelectorAll('[data-del-img]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const name = btn.dataset.delImg;
        btn.disabled = true;
        try {
          await api('/api/ui/local/images/delete', { method: 'POST', body: JSON.stringify({ image: name }) });
          showToast(`已删除镜像 ${name}`);
          await loadOverview();
          await loadStorage();
        } catch (err) {
          btn.disabled = false;
          showToast(err.message);
        }
      });
    });
  }
}

function renderStorage() {
  const s = appState.storage;
  if (!s) return;
  document.getElementById('vhdx-total').textContent = s.vhdx_exists ? `${s.vhdx_size_gb.toFixed(1)} GB` : '未检测到';
  document.getElementById('disk-drive').textContent = s.disk_drive;
  document.getElementById('disk-free').textContent = `${s.disk_free_gb.toFixed(1)} GB`;

  const totalBar = Math.max(0.1, s.images_gb + s.reclaimable_cache_gb + s.temp_dir_gb + s.vhdx_void_gb);
  document.getElementById('seg-img').style.width = `${(s.images_gb / totalBar) * 100}%`;
  document.getElementById('seg-cache').style.width = `${(s.reclaimable_cache_gb / totalBar) * 100}%`;
  document.getElementById('seg-temp').style.width = `${(s.temp_dir_gb / totalBar) * 100}%`;
  document.getElementById('seg-void').style.width = `${(s.vhdx_void_gb / totalBar) * 100}%`;

  document.getElementById('leg-img').textContent = `${s.images_gb.toFixed(1)} GB`;
  document.getElementById('leg-cache').textContent = `${s.reclaimable_cache_gb.toFixed(1)} GB`;
  document.getElementById('leg-temp').textContent = `${s.temp_dir_gb.toFixed(1)} GB`;
  document.getElementById('leg-void').textContent = `${s.vhdx_void_gb.toFixed(1)} GB`;

  const compactBtn = document.getElementById('btn-compact');
  compactBtn.disabled = !s.can_compact_vhdx;
}

// --- Navigation & Navbar Controls ---
document.querySelectorAll('.hero-tabs .hero-tab[data-view]').forEach(btn => {
  btn.addEventListener('click', () => {
    const v = btn.dataset.view;
    appState.activeView = v;
    document.querySelectorAll('.hero-tabs .hero-tab[data-view]').forEach(b => b.classList.toggle('active', b === btn));
    document.querySelectorAll('.view').forEach(sec => sec.classList.toggle('active', sec.id === `view-${v}`));
    if (v === 'space') {
      renderLocalSpace();
      loadStorage();
    }
  });
});

document.getElementById('nav-share-toggle').addEventListener('change', async e => {
  const val = e.target.checked;
  try {
    await api('/api/ui/config', { method: 'PUT', body: JSON.stringify({ sharing_enabled: val }) });
    showToast(val ? '已开启对外共享' : '已暂停对外共享');
    await loadOverview();
  } catch (err) {
    e.target.checked = !val;
    showToast(err.message);
  }
});

document.getElementById('btn-refresh').addEventListener('click', async () => {
  try {
    await api('/api/ui/refresh', { method: 'POST' });
    await loadOverview();
    if (appState.activeView === 'space') await loadStorage();
    showToast('已刷新局域网节点状态');
  } catch (err) {
    showToast(err.message);
  }
});

// --- Drawers ---
const backdrop = document.getElementById('backdrop');
const borrowDrawer = document.getElementById('borrow-drawer');
const settingsDrawer = document.getElementById('settings-drawer');

function closeAllDrawers() {
  if (appState.taskPollTimer) {
    clearInterval(appState.taskPollTimer);
    appState.taskPollTimer = null;
  }
  backdrop.classList.remove('open');
  borrowDrawer.classList.remove('open');
  settingsDrawer.classList.remove('open');
}

backdrop.addEventListener('click', closeAllDrawers);
document.getElementById('borrow-close').addEventListener('click', closeAllDrawers);
document.getElementById('settings-close').addEventListener('click', closeAllDrawers);
document.getElementById('settings-cancel').addEventListener('click', closeAllDrawers);

// --- Borrow / Local Prepull Drawer ---
function openBorrow(nodeId, gpuIndex) {
  const node = (appState.overview?.peers || []).find(n => n.node_id === nodeId);
  if (!node) return;
  const gpu = (node.gpus || []).find(g => g.index === gpuIndex);
  if (!gpu) return;

  appState.drawerMode = 'borrow';
  appState.borrowTarget = { node, gpu };
  appState.activeTask = null;
  const ready = (node.ready_images || []).filter(i => i.is_wrapped);
  appState.imgMode = ready.length ? 'ready' : 'pull';
  appState.selectedImg = ready[0]?.name || '';

  document.getElementById('borrow-title').textContent = `借用 ${node.node_name} · GPU ${gpu.index}`;
  document.getElementById('borrow-sub').textContent = `${gpu.model} (${Math.round(gpu.total_vram_mb / 1024)} GB)`;
  document.getElementById('img-mode-tabs').style.display = 'inline-flex';
  document.getElementById('borrow-submit').textContent = '确认借用';

  syncImgModeTabs();
  document.getElementById('borrow-config-step').style.display = 'flex';
  document.getElementById('borrow-progress-step').style.display = 'none';
  document.getElementById('borrow-submit').style.display = 'inline-flex';
  document.getElementById('borrow-submit').disabled = false;
  document.getElementById('borrow-cancel').textContent = '取消';

  renderReadyImages();
  backdrop.classList.add('open');
  borrowDrawer.classList.add('open');
}

function openLocalPrepull() {
  appState.drawerMode = 'prepull';
  appState.borrowTarget = null;
  appState.activeTask = null;
  appState.imgMode = 'pull';

  document.getElementById('borrow-title').textContent = '拉取新镜像';
  document.getElementById('borrow-sub').textContent = '';
  document.getElementById('img-mode-tabs').style.display = 'none';
  document.getElementById('borrow-submit').textContent = '开始拉取';

  syncImgModeTabs();
  document.getElementById('borrow-config-step').style.display = 'flex';
  document.getElementById('borrow-progress-step').style.display = 'none';
  document.getElementById('borrow-submit').style.display = 'inline-flex';
  document.getElementById('borrow-submit').disabled = false;
  document.getElementById('borrow-cancel').textContent = '取消';

  renderReadyImages();
  backdrop.classList.add('open');
  borrowDrawer.classList.add('open');
}

document.getElementById('btn-prepull-local').addEventListener('click', openLocalPrepull);

function syncImgModeTabs() {
  document.querySelectorAll('#img-mode-tabs .hero-tab').forEach(b => {
    b.classList.toggle('active', b.dataset.mode === appState.imgMode);
  });
  document.getElementById('ready-img-list').style.display = appState.imgMode === 'ready' ? 'flex' : 'none';
  document.getElementById('pull-img-panel').style.display = appState.imgMode === 'pull' ? 'flex' : 'none';
}

function renderReadyImages() {
  const ready = (appState.borrowTarget?.node.ready_images || []).filter(i => i.is_wrapped);
  const readyEl = document.getElementById('ready-img-list');
  readyEl.innerHTML = ready.length
    ? ready.map(img => `
        <div class="img-card ${appState.selectedImg === img.name ? 'selected' : ''}" data-select-img="${escapeHtml(img.name)}">
          <div style="display:flex;align-items:center;gap:9px;min-width:0;">
            <span class="img-check">✓</span>
            <span class="mono" style="font-size:12.5px;font-weight:550;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(img.name)}</span>
          </div>
          <span class="tabular" style="font-size:12px;color:var(--default-500);flex-shrink:0;">${(img.size_mb / 1024).toFixed(1)} GB</span>
        </div>
      `).join('')
    : `<div style="padding:18px;text-align:center;color:var(--default-500);font-size:12.5px;background:var(--default-100);border-radius:10px;">该节点暂无已封装镜像，请切换到「拉取新镜像」</div>`;

  readyEl.querySelectorAll('[data-select-img]').forEach(card => {
    card.addEventListener('click', () => {
      appState.selectedImg = card.dataset.selectImg;
      renderReadyImages();
    });
  });
}

document.querySelectorAll('#img-mode-tabs .hero-tab').forEach(btn => {
  btn.addEventListener('click', () => {
    appState.imgMode = btn.dataset.mode;
    syncImgModeTabs();
  });
});

document.getElementById('btn-copy-logs').addEventListener('click', () => {
  const text = document.getElementById('borrow-term').innerText.trim();
  if (text) copyText(text, '已复制执行日志');
});

document.getElementById('borrow-cancel').addEventListener('click', async () => {
  if (appState.activeTask) {
    try {
      if (appState.activeTask.localPrepull) {
        await api(`/api/ui/local/images/tasks/${appState.activeTask.task_id}/cancel`, { method: 'POST' });
      } else {
        await api('/api/ui/borrow/cancel', { method: 'POST', body: JSON.stringify(appState.activeTask) });
      }
      showToast('已取消镜像拉取任务');
    } catch (_) {}
    appState.activeTask = null;
  }
  closeAllDrawers();
});

document.getElementById('borrow-submit').addEventListener('click', async () => {
  const submitBtn = document.getElementById('borrow-submit');

  if (appState.drawerMode === 'prepull') {
    const image = document.getElementById('pull-img-input').value.trim();
    if (!image) {
      showToast('请输入 Docker 镜像名');
      return;
    }
    submitBtn.disabled = true;
    try {
      const res = await api('/api/ui/local/images/pull', {
        method: 'POST',
        body: JSON.stringify({ image })
      });
      appState.activeTask = { localPrepull: true, task_id: res.task_id };
      document.getElementById('borrow-config-step').style.display = 'none';
      document.getElementById('borrow-progress-step').style.display = 'flex';
      submitBtn.style.display = 'none';
      document.getElementById('borrow-cancel').textContent = '取消任务';
      pollBuildTask();
      appState.taskPollTimer = setInterval(pollBuildTask, 1000);
    } catch (err) {
      submitBtn.disabled = false;
      showToast(err.message);
    }
    return;
  }

  const { node, gpu } = appState.borrowTarget;
  const image = appState.imgMode === 'ready'
    ? appState.selectedImg
    : document.getElementById('pull-img-input').value.trim();

  if (!image) {
    showToast('请先选择或输入 Docker 镜像名');
    return;
  }

  submitBtn.disabled = true;

  try {
    const res = await api('/api/ui/borrow', {
      method: 'POST',
      body: JSON.stringify({
        node_id: node.node_id,
        node_name: node.node_name,
        ip: node.ip,
        http_port: node.http_port,
        gpu_index: gpu.index,
        image,
        pull_if_missing: appState.imgMode === 'pull'
      })
    });

    if (res.status === 'running') {
      closeAllDrawers();
      await loadOverview();
      showToast(`借用成功：ssh ${res.lease.alias}`);
      return;
    }

    // Async build progress
    appState.activeTask = {
      localPrepull: false,
      node_id: node.node_id,
      node_name: node.node_name,
      ip: node.ip,
      http_port: node.http_port,
      task_id: res.task_id
    };
    document.getElementById('borrow-config-step').style.display = 'none';
    document.getElementById('borrow-progress-step').style.display = 'flex';
    submitBtn.style.display = 'none';
    document.getElementById('borrow-cancel').textContent = '取消任务';
    pollBuildTask();
    appState.taskPollTimer = setInterval(pollBuildTask, 1000);
  } catch (err) {
    submitBtn.disabled = false;
    showToast(err.message);
  }
});

async function pollBuildTask() {
  if (!appState.activeTask) return;
  try {
    const isLocal = !!appState.activeTask.localPrepull;
    const t = isLocal
      ? await api(`/api/ui/local/images/tasks/${appState.activeTask.task_id}`)
      : await api('/api/ui/borrow/task', {
          method: 'POST',
          body: JSON.stringify(appState.activeTask)
        });

    const stages = isLocal
      ? [
          { key: 'pulling', label: '拉取基础镜像' },
          { key: 'building_ssh', label: '封装 SSH 环境' }
        ]
      : [
          { key: 'pulling', label: '拉取基础镜像' },
          { key: 'building_ssh', label: '封装 SSH 环境' },
          { key: 'starting', label: '启动容器并同步 ~/.ssh/config' }
        ];
    const order = { pulling: 0, building_ssh: 1, starting: 2, done: 3 };
    const idx = order[t.stage] ?? 0;

    document.getElementById('borrow-steps').innerHTML = stages.map((s, i) => `
      <div class="step-item ${i < idx ? 'done' : i === idx ? 'active' : ''}">
        <span class="step-badge">${i < idx ? '✓' : i + 1}</span>
        <span>${s.label}</span>
      </div>
    `).join('');

    const term = document.getElementById('borrow-term');
    term.innerHTML = (t.logs || []).map(line => {
      const cls = line.includes('[error]') ? 'err' : line.includes('成功') || line.includes('就绪') || line.includes('完成') ? 'ok' : '';
      return `<div class="${cls}">${escapeHtml(line)}</div>`;
    }).join('');
    term.scrollTop = term.scrollHeight;

    if (t.stage === 'done') {
      clearInterval(appState.taskPollTimer);
      appState.taskPollTimer = null;
      appState.activeTask = null;
      closeAllDrawers();
      await loadOverview();
      if (isLocal) {
        await loadStorage();
        showToast('镜像拉取完成');
      } else {
        showToast(`借用成功：ssh ${t.lease?.alias || ''}`);
      }
    } else if (t.stage === 'failed' || t.stage === 'cancelled') {
      clearInterval(appState.taskPollTimer);
      appState.taskPollTimer = null;
      appState.activeTask = null;
      document.getElementById('borrow-cancel').textContent = '关闭';
      showToast(t.error || '任务已结束');
    }
  } catch (err) {
    console.error('pollBuildTask failed:', err);
  }
}

// --- Release Modal ---
const releaseModal = document.getElementById('release-modal');
let pendingRelease = null;

function promptRelease(target) {
  pendingRelease = target;
  document.getElementById('modal-title').textContent = `释放 ${target.node_name} · GPU ${target.gpu_index}？`;
  document.getElementById('modal-desc').textContent = '容器将被销毁，/workspace 下的所有文件将永久删除，请确认重要代码与权重已拉回本地。';
  releaseModal.showModal();
}

document.getElementById('modal-cancel').addEventListener('click', () => releaseModal.close());
document.getElementById('modal-confirm').addEventListener('click', async () => {
  if (!pendingRelease) return;
  try {
    await api('/api/ui/release', { method: 'POST', body: JSON.stringify(pendingRelease) });
    releaseModal.close();
    await loadOverview();
    showToast(`已释放 ${pendingRelease.node_name} GPU ${pendingRelease.gpu_index}`);
  } catch (err) {
    showToast(err.message);
  }
});

// --- Storage Actions ---
document.getElementById('btn-clean').addEventListener('click', async function () {
  this.disabled = true;
  this.textContent = '清理中…';
  try {
    const res = await api('/api/ui/storage/clean', { method: 'POST' });
    showToast(res.message || '常规清理完成');
    await loadStorage();
  } catch (err) {
    showToast(err.message);
  } finally {
    this.disabled = false;
    this.textContent = '立即清理';
  }
});

document.getElementById('btn-compact').addEventListener('click', async function () {
  this.disabled = true;
  try {
    const res = await api('/api/ui/storage/compact', { method: 'POST' });
    showToast(res.message || '已启动虚拟盘压缩');
  } catch (err) {
    showToast(err.message);
  } finally {
    await loadStorage();
  }
});

// --- Settings Drawer ---
document.getElementById('btn-open-settings').addEventListener('click', async () => {
  closeAllDrawers();
  try {
    const data = await api('/api/ui/config');
    appState.configData = data;
    const c = data.config;
    document.getElementById('cfg-node-name').value = c.node_name;
    document.getElementById('cfg-user').value = c.borrower_name;
    document.getElementById('cfg-key-path').value = data.private_key_path + '.pub';
    document.getElementById('cfg-token').value = c.shared_token || '';
    document.getElementById('cfg-cpu').value = c.max_cpu_cores;
    document.getElementById('cfg-mem').value = c.max_memory_gb;
    document.getElementById('cfg-vram').value = c.host_busy_vram_mb;
    document.getElementById('cfg-temp-dir').value = c.temp_workspace_dir;
    document.getElementById('cfg-vhdx').value = c.docker_vhdx_path;
    document.getElementById('cfg-apt-mirror').checked = !!c.use_china_apt_mirror;

    const nicSelect = document.getElementById('cfg-nic');
    nicSelect.innerHTML = (data.interfaces || []).map(n => {
      const label = `${n.name} · ${n.ip}${n.is_default ? '（推荐）' : ''}${n.is_virtual ? '（虚拟网卡）' : ''}`;
      return `<option value="${escapeHtml(n.ip)}" ${n.ip === c.bind_ip ? 'selected' : ''}>${escapeHtml(label)}</option>`;
    }).join('');

    appState.staticPeersDraft = [...(c.static_peers || [])];
    renderPeerTags();

    backdrop.classList.add('open');
    settingsDrawer.classList.add('open');
  } catch (err) {
    showToast(`加载配置失败：${err.message}`);
  }
});

function renderPeerTags() {
  const wrap = document.getElementById('peer-list');
  wrap.innerHTML = appState.staticPeersDraft.map((p, idx) => `
    <span class="peer-tag">${escapeHtml(p)} <button data-rm-peer="${idx}" title="移除">×</button></span>
  `).join('');
  wrap.querySelectorAll('[data-rm-peer]').forEach(btn => {
    btn.addEventListener('click', () => {
      appState.staticPeersDraft.splice(Number(btn.dataset.rmPeer), 1);
      renderPeerTags();
    });
  });
}

function normalizePeerEntry(raw) {
  let v = String(raw || '').trim().replace(/^https?:\/\//i, '').split('/')[0].trim();
  if (!v) return '';
  const defaultPort = appState.configData?.config?.http_port || 8765;
  return v.includes(':') ? v : `${v}:${defaultPort}`;
}

function addPendingPeerFromInput() {
  const inp = document.getElementById('peer-input');
  const formatted = normalizePeerEntry(inp.value);
  if (!formatted) return;
  if (!appState.staticPeersDraft.includes(formatted)) {
    appState.staticPeersDraft.push(formatted);
    renderPeerTags();
  }
  inp.value = '';
}

document.getElementById('btn-add-peer').addEventListener('click', addPendingPeerFromInput);

document.getElementById('btn-copy-pubkey').addEventListener('click', () => {
  if (appState.configData?.public_key) {
    copyText(appState.configData.public_key, '已复制本机 SSH 公钥');
  }
});

document.getElementById('btn-detect-vhdx').addEventListener('click', async () => {
  try {
    const res = await api('/api/ui/detect-vhdx');
    document.getElementById('cfg-vhdx').value = res.path;
    showToast('已更新虚拟盘路径');
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('btn-firewall').addEventListener('click', async () => {
  try {
    const res = await api('/api/ui/firewall', { method: 'POST' });
    showToast(res.message || '已请求配置 Windows 防火墙');
  } catch (err) {
    showToast(err.message);
  }
});

document.getElementById('settings-save').addEventListener('click', async () => {
  addPendingPeerFromInput();
  const patch = {
    node_name: document.getElementById('cfg-node-name').value.trim(),
    borrower_name: document.getElementById('cfg-user').value.trim(),
    bind_ip: document.getElementById('cfg-nic').value,
    static_peers: appState.staticPeersDraft,
    shared_token: document.getElementById('cfg-token').value.trim(),
    max_cpu_cores: Number(document.getElementById('cfg-cpu').value) || 4,
    max_memory_gb: Number(document.getElementById('cfg-mem').value) || 8,
    host_busy_vram_mb: Number(document.getElementById('cfg-vram').value) || 2048,
    temp_workspace_dir: document.getElementById('cfg-temp-dir').value.trim(),
    docker_vhdx_path: document.getElementById('cfg-vhdx').value.trim(),
    use_china_apt_mirror: document.getElementById('cfg-apt-mirror').checked
  };
  try {
    await api('/api/ui/config', { method: 'PUT', body: JSON.stringify(patch) });
    closeAllDrawers();
    await loadOverview();
    if (appState.activeView === 'space') await loadStorage();
    showToast('配置已保存');
  } catch (err) {
    showToast(err.message);
  }
});

// --- Periodic Live Refresh (3s) ---
loadOverview();
setInterval(loadOverview, 3000);
