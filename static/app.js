const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

let currentFilter = 'all';
let selectedIds = new Set();
let visibleRowIds = [];
let lastCheckedId = null;
let activeSessionData = null;
let activeLogsAccountId = '';
let activeLogsRaw = '';
let logsTimer = null;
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

async function copyText(text, okMsg = '已复制到剪贴板') {
  try {
    await navigator.clipboard.writeText(text);
    toast(okMsg);
  } catch {
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
    toast(okMsg);
  }
}

async function api(url, opts = {}) {
  const resp = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
    ...opts,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || data.ok === false) throw new Error(data.error || `HTTP ${resp.status}`);
  return data;
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString('zh-CN', { hour12: false });
}

function fmtCountdown(iso) {
  if (!iso) return '';
  const ms = new Date(iso).getTime() - Date.now();
  if (!Number.isFinite(ms)) return '';
  if (ms <= 0) return '已过期';
  const days = Math.floor(ms / 86400000);
  if (days >= 1) return `剩余 ${days} 天`;
  const hours = Math.max(1, Math.ceil(ms / 3600000));
  return `剩余 ${hours} 小时`;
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
  return `<span class="pill ${cls}"><span class="dot"></span>${esc(label)}</span>`;
}

function parseImportLines(text) {
  return String(text || '').split(/\r?\n/).map((l) => l.trim()).filter((l) => l && !l.startsWith('#'));
}

function updateImportCounter() {
  const lines = parseImportLines($('#importText').value);
  const valid = lines.filter((l) => {
    for (const sep of ['----', '====', '|']) {
      const a = l.indexOf(sep), b = l.lastIndexOf(sep);
      if (a > 0 && b > a && l.slice(0, a).includes('@')) return true;
    }
    return false;
  });
  $('#importLiveCount').textContent = lines.length ? `已识别 ${valid.length} / ${lines.length} 行有效` : '粘贴即自动识别';
  $('#btnImport').disabled = valid.length === 0;
  $('#btnImportAndRun').disabled = valid.length === 0;
  $('#btnClearImport').hidden = lines.length === 0;
}

function renderOverview(ov) {
  const c = ov.counts || {};
  $('#statTotal').textContent = c.total ?? 0;
  $('#statSuccess').textContent = c.success ?? 0;
  $('#statActive').textContent = c.active ?? 0;
  $('#statFailed').textContent = c.failed ?? 0;
  $('#cntAll').textContent = c.total ?? 0;
  $('#cntPending').textContent = (c.pending ?? 0) + (c.active ?? 0);
  $('#cntSuccess').textContent = c.success ?? 0;
  $('#cntFailed').textContent = c.failed ?? 0;

  const br = ov.protocol || ov.browser || {};
  const bEl = $('#browserBadge');
  bEl.innerHTML = `<span class="dot"></span>${br.available ? `协议栈: ${esc(br.engine)}` : '协议栈不可用'}`;
  bEl.className = `pill ${br.available ? 'good' : 'warn'}`;
  bEl.title = br.reason || '';

  const batch = ov.batch || {};
  const active = !!batch.active;
  $('#btnStartBatch').disabled = active;
  $('#btnStopBatch').hidden = !active;
  document.title = active
    ? `[${batch.completed}/${batch.total}] ChatGPT Session Fetcher`
    : 'ChatGPT Session Fetcher';

  $('#batchStatus').innerHTML = `<span class="dot"></span>${active
    ? `运行中 ${batch.completed}/${batch.total}`
    : batch.total ? `上次：${batch.status} (${batch.succeeded}/${batch.total})` : '空闲'}`;
  $('#batchStatus').className = `pill ${active ? 'warn' : batch.succeeded ? 'good' : ''}`;

  const wrap = $('#batchProgressWrap');
  if (active || batch.total > 0) {
    wrap.hidden = false;
    const pct = batch.total ? Math.round((batch.completed / batch.total) * 100) : 0;
    $('#batchProgressBar').style.width = `${pct}%`;
    $('#batchProgressText').innerHTML = `<span>进度 ${batch.completed} / ${batch.total} (${pct}%)</span><span>成功 ${batch.succeeded} · 失败 ${batch.failed}</span>`;
  } else {
    wrap.hidden = true;
  }

  // Proxy health nodes in settings tab
  const proxies = Array.isArray(ov.proxies) ? ov.proxies : [];
  const pBadge = $('#proxyHealthBadge');
  if (pBadge) {
    const healthy = proxies.filter((p) => p.healthy).length;
    pBadge.innerHTML = `<span class="dot"></span>${proxies.length ? `代理池 ${healthy}/${proxies.length} 健康` : '直连模式（未配代理）'}`;
    pBadge.className = `pill ${proxies.length ? (healthy ? 'good' : 'bad') : 'muted'}`;
  }
  const grid = $('#proxyNodesGrid');
  if (grid && proxies.length) {
    grid.innerHTML = proxies.map((p) => `
      <div class="proxy-node">
        <div class="proxy-node-head">
          <span>${esc(p.proxy)}</span>
          <span class="pill ${p.healthy ? 'good' : 'bad'}"><span class="dot"></span>${p.healthy ? '健康' : `冷却 ${p.cooldown_remaining}s`}</span>
        </div>
        <div class="muted">成功 ${p.successes} · 失败 ${p.failures}${p.last_error ? ` · ${esc(p.last_error.slice(0, 48))}` : ''}</div>
      </div>
    `).join('');
  } else if (grid) {
    grid.innerHTML = '';
  }
}

async function loadAccounts() {
  const q = encodeURIComponent($('#searchInput').value.trim());
  const data = await api(`/api/accounts?filter=${encodeURIComponent(currentFilter)}&q=${q}`);
  const rows = data.accounts || [];
  visibleRowIds = rows.map((r) => r.id);
  const tbody = $('#accountsBody');
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="6" class="empty">当前筛选下暂无账号，可在上方粘贴 <code>email----password----2fa</code> 导入</td></tr>';
    $('#checkAll').checked = false;
    updateBulkButtons();
    return;
  }
  tbody.innerHTML = rows.map((acc) => {
    const plan = String(acc.plan_type || '').toLowerCase();
    const isRunning = ['running', 'queued', 'retry_wait'].includes(acc.status);
    const cd = fmtCountdown(acc.expires);
    return `
      <tr class="${selectedIds.has(acc.id) ? 'row-selected' : ''}">
        <td><input type="checkbox" class="row-check" data-id="${esc(acc.id)}" ${selectedIds.has(acc.id) ? 'checked' : ''}></td>
        <td>
          <div class="email-line">
            <span class="email-link" data-logs="${esc(acc.id)}" title="点击查看运行日志">${esc(acc.email)}</span>
            <button class="btn ghost xs" data-copy-email="${esc(acc.email)}" title="复制邮箱">复制</button>
          </div>
          <div class="sub-msg">${acc.driver_used ? `驱动: ${esc(acc.driver_used)}` : '密码 + TOTP 2FA'}${acc.has_cookie ? ' · 含 session-token' : ''}</div>
        </td>
        <td>
          ${plan ? `<span class="plan-pill ${esc(plan)}">${esc(plan.toUpperCase())}</span>` : '<span class="muted">—</span>'}
          ${cd ? `<div class="sub-msg" title="${esc(fmtTime(acc.expires))}">${esc(cd)}</div>` : ''}
        </td>
        <td>
          ${statusPill(acc)}
          ${acc.stage ? `<div class="sub-msg">${esc(acc.stage)}</div>` : ''}
          ${acc.message ? `<div class="sub-msg">${esc(acc.message)}</div>` : ''}
        </td>
        <td class="muted">${esc(fmtTime(acc.updated_at))}</td>
        <td>
          <div class="row-actions" style="margin-top:0">
            ${!isRunning ? `<button class="btn sm ${acc.has_session ? '' : 'primary'}" data-run-one="${esc(acc.id)}">${acc.status === 'failed' ? '重试' : acc.has_session ? '重登' : '获取'}</button>` : ''}
            ${acc.has_cookie && !isRunning ? `<button class="btn sm good" data-refresh-one="${esc(acc.id)}" title="用 Cookie 1秒刷新">刷新</button>` : ''}
            ${acc.has_session ? `<button class="btn sm primary" data-view-session="${esc(acc.id)}">Session</button>` : ''}
            <button class="btn sm" data-logs="${esc(acc.id)}">日志</button>
            <button class="btn sm danger" data-del="${esc(acc.id)}">删除</button>
          </div>
        </td>
      </tr>
    `;
  }).join('');
  updateBulkButtons();
}

function updateBulkButtons() {
  const n = selectedIds.size;
  $('#btnDeleteSelected').hidden = n === 0;
  $('#btnDeleteSelected').textContent = `删除已选 (${n})`;
  $('#btnStartBatch').textContent = n ? `执行已勾选 (${n})` : '开始批量执行';
  $('#batchSelectionHint').textContent = n
    ? `当前已勾选 ${n} 个账号，点击「执行已勾选」将只运行这 ${n} 个账号。`
    : '提示：按住 Shift 勾选可连续多选；未勾选时按上方「目标范围」批量执行，也可直接点单行右侧「获取」。';
}

async function loadSettings() {
  const [{ settings }, { chain }] = await Promise.all([api('/api/settings'), api('/api/proxy-chain')]);
  $('#cfgLocale').value = settings.browser_locale || '';
  $('#cfgUA').value = settings.fingerprint_ua || '';
  $('#cfgSentinelSv').value = settings.sentinel_sv || '';
  $('#cfgPowAttempts').value = settings.sentinel_max_pow_attempts || 500000;
  $('#cfgMaxConc').value = settings.max_concurrency || 5;
  $('#cfgRetry').value = settings.default_retry_limit ?? 2;
  $('#cfgTimeout').value = settings.request_timeout || 45;
  $('#cfgProxyPool').value = settings.proxy_pool || '';
  $('#cfgApiToken').placeholder = settings.api_token_configured ? '已配置（留空保持不变）' : '留空不校验 Bearer Token';
  renderChain(chain);
}

function renderChain(ch) {
  $('#chainFirstHop').value = ch.first_hop || '';
  $('#chainBasePort').value = ch.base_port || 31200;
  $('#chainUpstreams').value = (ch.upstreams || []).join('\n');
  $('#chainBadge').innerHTML = `<span class="dot"></span>${ch.running ? `运行中 · ${ch.active_count} 端口` : '未启用'}`;
  $('#chainBadge').className = `pill ${ch.running ? 'good' : 'muted'}`;
  $('#btnStopChain').hidden = !ch.running;
  $('#chainHint').textContent = ch.running && ch.local_proxies.length
    ? `本地监听: ${ch.local_proxies[0]} ~ ${ch.local_proxies[ch.local_proxies.length - 1]}`
    : (ch.error || '');
}

function initApiDocs() {
  const base = window.location.origin;
  $('#apiCurl1').textContent = `curl -X POST ${base}/api/v1/fetch \\\n  -H "Content-Type: application/json" \\\n  -d '{"line": "alice@example.com----YourPassword----JBSWY3DPEHPK3PXP"}'`;
  $('#apiCurl2').textContent = `curl -X POST ${base}/api/v1/refresh \\\n  -H "Content-Type: application/json" \\\n  -d '{"email": "alice@example.com"}'`;
  $('#apiCurl3').textContent = `curl ${base}/api/v1/session/alice@example.com`;
}

function classifyLog(line) {
  const l = String(line || '').toLowerCase();
  if (l.includes('[error]') || l.includes('失败') || l.includes('exception')) return 'err';
  if (l.includes('[warning]') || l.includes('重试') || l.includes('timeout')) return 'warn';
  if (l.includes('成功') || l.includes('已获取')) return 'ok';
  return '';
}

async function fetchAccountLogs(accountId, silent = false) {
  const data = await api(`/api/accounts/${encodeURIComponent(accountId)}/logs`);
  $('#logsModalTitle').textContent = `运行日志 · ${data.email}`;
  const lines = (data.logs || []).map((l) => `[${fmtTime(l.created_at)}] [${l.level}] ${l.message}`);
  activeLogsRaw = lines.join('\n');
  const box = $('#logsPre');
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.innerHTML = lines.length
    ? lines.map((line) => `<span class="log-line ${classifyLog(line)}">${esc(line)}</span>`).join('')
    : '<span class="muted">暂无运行日志</span>';
  if (!silent || atBottom) box.scrollTop = box.scrollHeight;
}

function openLogsModal(accountId) {
  activeLogsAccountId = accountId;
  $('#logsModal').showModal();
  fetchAccountLogs(accountId).catch((e) => toast(e.message));
  syncLogsTimer();
}

function syncLogsTimer() {
  clearInterval(logsTimer);
  logsTimer = null;
  if ($('#logsAutoFollow').checked && $('#logsModal').open && activeLogsAccountId) {
    logsTimer = setInterval(() => {
      if ($('#logsModal').open && !document.hidden && activeLogsAccountId) {
        fetchAccountLogs(activeLogsAccountId, true).catch(() => {});
      }
    }, 2000);
  }
}

function closeLogsModal() {
  clearInterval(logsTimer);
  logsTimer = null;
  $('#logsModal').close();
}

function connectSSE() {
  const es = new EventSource('/api/events');
  es.onopen = () => {
    $('#sseBadge').innerHTML = '<span class="dot"></span>实时同步';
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
    $('#sseBadge').innerHTML = '<span class="dot"></span>重连中';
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
  toast('导出文件已开始下载');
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
$('#importText').addEventListener('input', updateImportCounter);
$('#btnClearImport').addEventListener('click', () => { $('#importText').value = ''; updateImportCounter(); });

async function doImport(autoStart) {
  const text = $('#importText').value;
  const res = await api('/api/accounts/import', { method: 'POST', body: JSON.stringify({ text }) });
  $('#importHint').textContent = `新增 ${res.inserted} · 更新 ${res.updated}${res.invalid ? ` · 无效 ${res.invalid}` : ''}`;
  $('#importText').value = '';
  updateImportCounter();
  await loadAccounts();
  if (autoStart && res.parsed > 0) {
    await api('/api/batch/start', {
      method: 'POST',
      body: JSON.stringify({
        scope: 'pending',
        mode: 'login',
        concurrency: Number($('#batchConcurrency').value) || 3,
        retry_limit: Number($('#batchRetry').value) || 2,
      }),
    });
    toast(`已导入 ${res.parsed} 个账号并立即启动获取`);
  } else {
    toast(`已导入 ${res.parsed} 个账号`);
  }
}

$('#btnImport').addEventListener('click', () => doImport(false).catch((e) => toast(e.message)));
$('#btnImportAndRun').addEventListener('click', () => doImport(true).catch((e) => toast(e.message)));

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
    cb.closest('tr')?.classList.toggle('row-selected', cb.checked);
  });
  updateBulkButtons();
});

$('#accountsBody').addEventListener('click', async (e) => {
  if (e.target.classList.contains('row-check')) {
    const id = e.target.dataset.id;
    const checked = e.target.checked;
    if (e.shiftKey && lastCheckedId && visibleRowIds.includes(lastCheckedId) && visibleRowIds.includes(id)) {
      const a = visibleRowIds.indexOf(lastCheckedId), b = visibleRowIds.indexOf(id);
      visibleRowIds.slice(Math.min(a, b), Math.max(a, b) + 1).forEach((rid) => {
        if (checked) selectedIds.add(rid); else selectedIds.delete(rid);
      });
      await loadAccounts();
    } else {
      if (checked) selectedIds.add(id); else selectedIds.delete(id);
      e.target.closest('tr')?.classList.toggle('row-selected', checked);
      updateBulkButtons();
    }
    lastCheckedId = id;
    return;
  }

  const copyEmail = e.target.closest('[data-copy-email]');
  if (copyEmail) { copyText(copyEmail.dataset.copyEmail, '已复制邮箱'); return; }

  const runOne = e.target.closest('[data-run-one]');
  if (runOne) {
    try {
      await api('/api/batch/start', {
        method: 'POST',
        body: JSON.stringify({ account_ids: [runOne.dataset.runOne], mode: 'login', concurrency: 1, retry_limit: Number($('#batchRetry').value) || 1 }),
      });
      toast('已启动该账号获取任务');
    } catch (err) { toast(err.message); }
    return;
  }

  const refreshOne = e.target.closest('[data-refresh-one]');
  if (refreshOne) {
    try {
      await api('/api/batch/start', {
        method: 'POST',
        body: JSON.stringify({ account_ids: [refreshOne.dataset.refreshOne], mode: 'refresh', concurrency: 1, retry_limit: 1 }),
      });
      toast('已发起 1 秒 Cookie 刷新');
    } catch (err) { toast(err.message); }
    return;
  }

  const viewBtn = e.target.closest('[data-view-session]');
  if (viewBtn) {
    try {
      activeSessionData = await api(`/api/accounts/${encodeURIComponent(viewBtn.dataset.viewSession)}/session`);
      $('#sessionModalTitle').textContent = `Session · ${activeSessionData.email}`;
      $('#sessionMetaStrip').innerHTML = `
        <div><span>套餐</span><b>${esc((activeSessionData.plan_type || '—').toUpperCase())}</b></div>
        <div><span>到期时间</span><b>${esc(fmtTime(activeSessionData.expires))}</b></div>
        <div><span>获取时间</span><b>${esc(fmtTime(activeSessionData.fetched_at))}</b></div>
        <div><span>session-token</span><b>${activeSessionData.session_token ? '已保存（可1s刷新）' : '未捕获'}</b></div>
      `;
      $('#sessionJsonPre').textContent = JSON.stringify(activeSessionData.session || activeSessionData, null, 2);
      $('#sessionModal').showModal();
    } catch (err) { toast(err.message); }
    return;
  }

  const logBtn = e.target.closest('[data-logs]');
  if (logBtn) { openLogsModal(logBtn.dataset.logs); return; }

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

$('#btnCopyAccess').addEventListener('click', () => copyText(activeSessionData?.accessToken || '', '已复制 accessToken'));
$('#btnCopyCookie').addEventListener('click', () => copyText(activeSessionData?.session_token || '', '已复制 session-token'));
$('#btnCopyJson').addEventListener('click', () => copyText(JSON.stringify(activeSessionData?.session || activeSessionData || {}, null, 2), '已复制完整 JSON'));
$('#btnCopyLogs').addEventListener('click', () => copyText(activeLogsRaw, '已复制日志'));
$('#btnCloseLogs').addEventListener('click', closeLogsModal);
$('#logsAutoFollow').addEventListener('change', syncLogsTimer);

['#sessionModal', '#logsModal'].forEach((sel) => {
  $(sel).addEventListener('click', (e) => {
    if (e.target === $(sel)) { sel === '#logsModal' ? closeLogsModal() : $(sel).close(); }
  });
});

document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-copy-target]');
  if (btn) {
    const target = document.getElementById(btn.dataset.copyTarget);
    if (target) copyText(target.textContent || '', '已复制 curl 命令');
  }
});

document.addEventListener('keydown', (e) => {
  if (e.key === '/' && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName || '')) {
    e.preventDefault();
    $('#searchInput')?.focus();
  }
});

$('#btnSaveSettings').addEventListener('click', async () => {
  try {
    await api('/api/settings', {
      method: 'POST',
      body: JSON.stringify({
        browser_locale: $('#cfgLocale').value,
        fingerprint_ua: $('#cfgUA').value,
        sentinel_sv: $('#cfgSentinelSv').value,
        sentinel_max_pow_attempts: Number($('#cfgPowAttempts').value) || 500000,
        max_concurrency: Number($('#cfgMaxConc').value),
        default_retry_limit: Number($('#cfgRetry').value),
        request_timeout: Number($('#cfgTimeout').value),
        api_token: $('#cfgApiToken').value,
        proxy_pool: $('#cfgProxyPool').value,
      }),
    });
    $('#cfgApiToken').value = '';
    toast('配置已保存并生效');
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
initApiDocs();
updateImportCounter();
api('/api/overview').then(renderOverview).catch(() => {});
loadAccounts().catch(() => {});
connectSSE();
