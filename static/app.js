const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

let currentFilter = 'all';
let selectedIds = new Set();
let activeSessionData = null;
let lastVersion = -1;

function esc(v) {
  return String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function toast(msg) {
  const el = $('#toast');
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 3200);
}

async function api(url, opts = {}) {
  const resp = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${resp.status}`);
  }
  return data;
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('zh-CN', { hour12: false });
}

function statusPill(acc) {
  const map = {
    success: ['good', '成功'],
    running: ['warn', '运行中'],
    queued: ['warn', '排队中'],
    retry_wait: ['warn', '等待重试'],
    failed: ['bad', '失败'],
    pending: ['', '待处理'],
  };
  const [cls, label] = map[acc.status] || ['', acc.status || '待处理'];
  return `<span class="pill ${cls}">${esc(label)}</span>`;
}

function renderOverview(ov) {
  const c = ov.counts || {};
  $('#statTotal').textContent = c.total ?? 0;
  $('#statSuccess').textContent = c.success ?? 0;
  $('#statActive').textContent = c.active ?? 0;
  $('#statFailed').textContent = c.failed ?? 0;

  const br = ov.browser || {};
  const bEl = $('#browserBadge');
  bEl.textContent = br.available ? `引擎: ${br.engine}` : '未安装浏览器引擎';
  bEl.className = `pill ${br.available ? 'good' : 'warn'}`;
  bEl.title = br.reason || '';

  const batch = ov.batch || {};
  const active = !!batch.active;
  $('#btnStartBatch').disabled = active;
  $('#btnStopBatch').hidden = !active;
  $('#batchStatus').textContent = active
    ? `运行中 ${batch.completed}/${batch.total}（成功 ${batch.succeeded} · 失败 ${batch.failed}）`
    : batch.total
      ? `上次批次：${batch.status}（成功 ${batch.succeeded}/${batch.total}）`
      : '空闲';
  $('#batchStatus').className = `pill ${active ? 'warn' : batch.succeeded ? 'good' : ''}`;
}

async function loadAccounts() {
  const q = encodeURIComponent($('#searchInput').value.trim());
  const data = await api(`/api/accounts?filter=${encodeURIComponent(currentFilter)}&q=${q}`);
  const rows = data.accounts || [];
  const tbody = $('#accountsBody');
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty">当前筛选下暂无账号</td></tr>';
    $('#checkAll').checked = false;
    $('#btnDeleteSelected').hidden = true;
    return;
  }
  tbody.innerHTML = rows.map((acc) => `
    <tr>
      <td><input type="checkbox" class="row-check" data-id="${esc(acc.id)}" ${selectedIds.has(acc.id) ? 'checked' : ''}></td>
      <td>
        <div class="email-link" data-logs="${esc(acc.id)}" title="点击查看运行日志">${esc(acc.email)}</div>
        <div class="sub-msg">${acc.driver_used ? `驱动: ${esc(acc.driver_used)}` : ''}${acc.has_cookie ? ' · 含 session-token' : ''}</div>
      </td>
      <td>
        <div>${esc((acc.plan_type || '—').toUpperCase())}</div>
        <div class="sub-msg">${acc.expires ? `到期: ${esc(fmtTime(acc.expires))}` : ''}</div>
      </td>
      <td>
        ${statusPill(acc)}
        ${acc.stage ? `<div class="sub-msg">${esc(acc.stage)}</div>` : ''}
        ${acc.message ? `<div class="sub-msg">${esc(acc.message)}</div>` : ''}
      </td>
      <td class="muted">${esc(fmtTime(acc.updated_at))}</td>
      <td>
        <div class="row-actions" style="margin-top:0">
          ${acc.has_session ? `<button class="btn sm primary" data-view-session="${esc(acc.id)}">查看 Session</button>` : ''}
          <button class="btn sm" data-logs="${esc(acc.id)}">日志</button>
          <button class="btn sm danger" data-del="${esc(acc.id)}">删除</button>
        </div>
      </td>
    </tr>
  `).join('');
  updateBulkButtons();
}

function updateBulkButtons() {
  const n = selectedIds.size;
  $('#btnDeleteSelected').hidden = n === 0;
  $('#btnDeleteSelected').textContent = `删除已选 (${n})`;
}

async function loadSettings() {
  const [{ settings }, { chain }] = await Promise.all([api('/api/settings'), api('/api/proxy-chain')]);
  $('#cfgDriver').value = settings.fetch_driver || 'auto';
  $('#cfgMaxConc').value = settings.max_concurrency || 5;
  $('#cfgRetry').value = settings.default_retry_limit ?? 2;
  $('#cfgTimeout').value = settings.request_timeout || 30;
  $('#cfgHeadless').checked = settings.cloak_headless !== false;
  $('#cfgProxyPool').value = settings.proxy_pool || '';
  $('#cfgCloakKey').placeholder = settings.cloak_license_configured ? '已配置（留空保持不变）' : '留空使用免费模式（1并发）';
  $('#cfgApiToken').placeholder = settings.api_token_configured ? '已配置（留空保持不变）' : '留空不校验 Bearer Token';
  renderChain(chain);
}

function renderChain(ch) {
  $('#chainFirstHop').value = ch.first_hop || '';
  $('#chainBasePort').value = ch.base_port || 31200;
  $('#chainUpstreams').value = (ch.upstreams || []).join('\n');
  $('#chainBadge').textContent = ch.running ? `运行中 · ${ch.active_count} 端口` : '未启用';
  $('#chainBadge').className = `pill ${ch.running ? 'good' : 'muted'}`;
  $('#btnStopChain').hidden = !ch.running;
  $('#chainHint').textContent = ch.running && ch.local_proxies.length
    ? `本地监听: ${ch.local_proxies[0]} ~ ${ch.local_proxies[ch.local_proxies.length - 1]}`
    : (ch.error || '');
}

function connectSSE() {
  const es = new EventSource('/api/events');
  es.onopen = () => {
    $('#sseBadge').textContent = 'SSE 实时同步';
    $('#sseBadge').className = 'pill good';
  };
  es.addEventListener('status', (ev) => {
    const ov = JSON.parse(ev.data || '{}');
    renderOverview(ov);
    if (ov.version !== lastVersion) {
      lastVersion = ov.version;
      loadAccounts().catch(() => {});
    }
  });
  es.onerror = () => {
    $('#sseBadge').textContent = 'SSE 重连中';
    $('#sseBadge').className = 'pill warn';
  };
}

async function downloadExport(format) {
  const resp = await fetch('/api/export', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ format, account_ids: Array.from(selectedIds) }),
  });
  const blob = await resp.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = format === 'json' ? 'chatgpt-web-sessions.json'
    : format === 'access_token' ? 'chatgpt-access-tokens.txt' : 'chatgpt-session-cookies.txt';
  a.click();
  URL.revokeObjectURL(url);
}

// Event bindings
$$('.tab').forEach((btn) => btn.addEventListener('click', () => {
  $$('.tab').forEach((b) => b.classList.remove('active'));
  $$('.tab-panel').forEach((p) => p.classList.remove('active'));
  btn.classList.add('active');
  $(`#tab-${btn.dataset.tab}`).classList.add('active');
  if (btn.dataset.tab === 'settings') loadSettings().catch((e) => toast(e.message));
}));

$$('.pill.filter').forEach((btn) => btn.addEventListener('click', () => {
  $$('.pill.filter').forEach((b) => b.classList.remove('active'));
  btn.classList.add('active');
  currentFilter = btn.dataset.filter;
  loadAccounts().catch((e) => toast(e.message));
}));

$('#searchInput').addEventListener('input', () => loadAccounts().catch(() => {}));

$('#btnImport').addEventListener('click', async () => {
  try {
    const res = await api('/api/accounts/import', { method: 'POST', body: JSON.stringify({ text: $('#importText').value }) });
    $('#importHint').textContent = `导入完成：新增 ${res.inserted} · 更新 ${res.updated} · 无效 ${res.invalid}`;
    $('#importText').value = '';
    toast(`已导入 ${res.parsed} 个账号`);
    await loadAccounts();
  } catch (e) { toast(e.message); }
});

$('#btnStartBatch').addEventListener('click', async () => {
  try {
    await api('/api/batch/start', {
      method: 'POST',
      body: JSON.stringify({
        scope: $('#batchScope').value,
        mode: $('#batchMode').value,
        concurrency: Number($('#batchConcurrency').value) || 3,
        retry_limit: Number($('#batchRetry').value) || 0,
        account_ids: selectedIds.size ? Array.from(selectedIds) : [],
      }),
    });
    toast('批次任务已启动');
  } catch (e) { toast(e.message); }
});

$('#btnStopBatch').addEventListener('click', async () => {
  try {
    await api('/api/batch/stop', { method: 'POST', body: '{}' });
    toast('已发送停止信号');
  } catch (e) { toast(e.message); }
});

$('#btnExportJson').addEventListener('click', () => downloadExport('json'));
$('#btnExportAccess').addEventListener('click', () => downloadExport('access_token'));
$('#btnExportCookie').addEventListener('click', () => downloadExport('session_token'));

$('#checkAll').addEventListener('change', (e) => {
  $$('.row-check').forEach((cb) => {
    cb.checked = e.target.checked;
    if (cb.checked) selectedIds.add(cb.dataset.id);
    else selectedIds.delete(cb.dataset.id);
  });
  updateBulkButtons();
});

$('#accountsBody').addEventListener('change', (e) => {
  if (!e.target.classList.contains('row-check')) return;
  if (e.target.checked) selectedIds.add(e.target.dataset.id);
  else selectedIds.delete(e.target.dataset.id);
  updateBulkButtons();
});

$('#accountsBody').addEventListener('click', async (e) => {
  const viewBtn = e.target.closest('[data-view-session]');
  if (viewBtn) {
    try {
      activeSessionData = await api(`/api/accounts/${encodeURIComponent(viewBtn.dataset.viewSession)}/session`);
      $('#sessionModalTitle').textContent = `Session · ${activeSessionData.email}`;
      $('#sessionJsonPre').textContent = JSON.stringify(activeSessionData.session || activeSessionData, null, 2);
      $('#sessionModal').showModal();
    } catch (err) { toast(err.message); }
    return;
  }
  const logBtn = e.target.closest('[data-logs]');
  if (logBtn) {
    try {
      const data = await api(`/api/accounts/${encodeURIComponent(logBtn.dataset.logs)}/logs`);
      $('#logsModalTitle').textContent = `运行日志 · ${data.email}`;
      $('#logsPre').textContent = (data.logs || []).map((l) => `[${fmtTime(l.created_at)}] [${l.level}] ${l.message}`).join('\n') || '暂无日志';
      $('#logsModal').showModal();
    } catch (err) { toast(err.message); }
    return;
  }
  const delBtn = e.target.closest('[data-del]');
  if (delBtn && confirm('确定删除该账号及其已保存的 Session？')) {
    try {
      await api(`/api/accounts/${encodeURIComponent(delBtn.dataset.del)}`, { method: 'DELETE' });
      selectedIds.delete(delBtn.dataset.del);
      toast('已删除');
      await loadAccounts();
    } catch (err) { toast(err.message); }
  }
});

$('#btnDeleteSelected').addEventListener('click', async () => {
  if (!selectedIds.size || !confirm(`确定删除已选的 ${selectedIds.size} 个账号？`)) return;
  try {
    await api('/api/accounts/delete', { method: 'POST', body: JSON.stringify({ account_ids: Array.from(selectedIds) }) });
    selectedIds.clear();
    toast('已批量删除');
    await loadAccounts();
  } catch (e) { toast(e.message); }
});

$('#btnCopyAccess').addEventListener('click', () => {
  navigator.clipboard.writeText(activeSessionData?.accessToken || '').then(() => toast('已复制 accessToken'));
});
$('#btnCopyCookie').addEventListener('click', () => {
  navigator.clipboard.writeText(activeSessionData?.session_token || '').then(() => toast('已复制 session-token'));
});
$('#btnCopyJson').addEventListener('click', () => {
  navigator.clipboard.writeText(JSON.stringify(activeSessionData?.session || activeSessionData || {}, null, 2)).then(() => toast('已复制完整 JSON'));
});

$('#btnSaveSettings').addEventListener('click', async () => {
  try {
    await api('/api/settings', {
      method: 'POST',
      body: JSON.stringify({
        fetch_driver: $('#cfgDriver').value,
        max_concurrency: Number($('#cfgMaxConc').value),
        default_retry_limit: Number($('#cfgRetry').value),
        request_timeout: Number($('#cfgTimeout').value),
        cloak_headless: $('#cfgHeadless').checked,
        cloak_license_key: $('#cfgCloakKey').value,
        api_token: $('#cfgApiToken').value,
        proxy_pool: $('#cfgProxyPool').value,
      }),
    });
    $('#cfgCloakKey').value = '';
    $('#cfgApiToken').value = '';
    toast('配置已保存');
    await loadSettings();
  } catch (e) { toast(e.message); }
});

$('#btnStartChain').addEventListener('click', async () => {
  try {
    const res = await api('/api/proxy-chain', {
      method: 'POST',
      body: JSON.stringify({
        enabled: true,
        first_hop: $('#chainFirstHop').value,
        base_port: Number($('#chainBasePort').value) || 31200,
        upstreams: $('#chainUpstreams').value,
        apply_to_pool: true,
      }),
    });
    renderChain(res.chain);
    toast(`链式代理已启动（${res.chain.active_count} 端口）`);
    await loadSettings();
  } catch (e) { toast(e.message); }
});

$('#btnStopChain').addEventListener('click', async () => {
  try {
    const res = await api('/api/proxy-chain', {
      method: 'POST',
      body: JSON.stringify({ enabled: false, apply_to_pool: false }),
    });
    renderChain(res.chain);
    toast('链式代理已停止');
  } catch (e) { toast(e.message); }
});

// Boot
api('/api/overview').then(renderOverview).catch(() => {});
loadAccounts().catch(() => {});
connectSSE();
