'use strict';

const $ = (id) => document.getElementById(id);
let toastTimer = null;

function showToast(msg, isError = false) {
  const el = $('toast');
  el.textContent = msg;
  el.style.background = isError ? '#dc2626' : '#0284c7';
  el.classList.remove('hidden');
  if (toastTimer) {
    clearTimeout(toastTimer);
  }
  toastTimer = setTimeout(() => {
    el.classList.add('hidden');
    toastTimer = null;
  }, 2600);
}

const STATUS_ZH = {
  IDLE: '空闲就绪',
  WAITING_WEB: '等待网页端规划',
  READY_FOR_IDE: '待当前 IDE 窗口领单',
  EXECUTING: '本地执行中',
  PAUSED_HUMAN: '等待人工拍板',
  STOPPED: '已急停',
};

const RULE_ZH = {
  git_push: '推送代码到远程仓库 (git push)',
  git_force_reset: '强制重置或清空 Git 工作区',
  recursive_delete: '批量/递归删除文件或目录',
  remote_pipe_exec: '联网下载并直接执行远程脚本',
  sensitive_env_or_key: '涉及 .env / 密钥 / 凭据文件',
  system_dir_mutation: '修改系统关键目录或注册表',
  human_confirmation_text: '任务单正文标明需要人工确认',
  requires_human_flag: '任务单头部标记 requires_human=true',
  max_rounds_reached: '已达单次自动闭环轮次上限',
};

function translateRule(rule) {
  return RULE_ZH[rule] || rule || '未知高危规则';
}

function translatePauseReason(reason) {
  if (!reason) return '';
  let out = String(reason);
  for (const [k, v] of Object.entries(RULE_ZH)) {
    out = out.replaceAll(k, v);
  }
  return out;
}

function setDot(cls) {
  const dot = $('statusDot');
  dot.className = `dot ${cls}`;
}

function renderState(res) {
  if (!res || !res.ok) {
    setDot('dot-err');
    $('daemonStateText').textContent = (res && res.error) || '读取状态失败';
    return;
  }

  const { settings, boundTabAlive, daemonStatus, error } = res;
  $('enabledToggle').checked = Boolean(settings.enabled);
  if (!$('endpointInput').matches(':focus')) {
    $('endpointInput').value = settings.endpoint || 'http://127.0.0.1:18765';
  }
  if (!$('gemUrlInput').matches(':focus')) {
    $('gemUrlInput').value = settings.gemUrl || (daemonStatus && daemonStatus.gem_url) || '';
  }
  if (!$('tokenInput').matches(':focus')) {
    $('tokenInput').value = settings.token || '';
  }

  if (settings.boundTabId && boundTabAlive) {
    $('boundTabText').textContent = `已绑定 #${settings.boundTabId} · ${settings.boundTabTitle || settings.boundTabUrl}`;
  } else if (settings.boundTabId) {
    $('boundTabText').textContent = '已绑定的标签页已关闭或离开 Gemini，请重新绑定';
  } else {
    $('boundTabText').textContent = '尚未绑定标签页（请打开目标 Gemini Gem 页面后点击绑定）';
  }

  const pauseBox = $('pauseReasonBox');
  const approvalCard = $('approvalCard');

  if (!daemonStatus) {
    setDot(settings.token ? 'dot-err' : 'dot-warn');
    $('daemonStateText').textContent = settings.token ? `离线 (${error || '请启动 start_bridge.ps1'})` : '未填 Token';
    $('roundText').textContent = '-';
    $('contextText').textContent = '-';
    $('queueText').textContent = '-';
    pauseBox.classList.add('hidden');
    approvalCard.classList.add('hidden');
    $('eventList').textContent = '';
    return;
  }

  const st = daemonStatus.status;
  const stZh = STATUS_ZH[st] || st;
  $('daemonStateText').textContent = daemonStatus.paused && st !== 'PAUSED_HUMAN' ? `${stZh}（已暂停）` : stZh;
  $('roundText').textContent = `${daemonStatus.current_round}/${daemonStatus.max_rounds} · ${(daemonStatus.default_executor || 'agy').toUpperCase()}(${(daemonStatus.agy_dispatch_mode || 'cli').toUpperCase()})`;
  const estK = Math.round((daemonStatus.session_est_tokens || 0) / 1000);
  const maxK = Math.round((daemonStatus.max_session_tokens || 400000) / 1000);
  $('contextText').textContent = `${daemonStatus.session_turns || 0}/${daemonStatus.max_session_turns || 12} 轮 · ~${estK}k/${maxK}k tok`;
  $('queueText').textContent = `待发 ${daemonStatus.pending_web_jobs} / 在途 ${daemonStatus.inflight_web_jobs || 0} / 收件箱 ${daemonStatus.inbox_count}`;
  const isIde = ['ide', 'ui'].includes((daemonStatus.agy_dispatch_mode || 'cli').toLowerCase());
  $('uiModeToggle').checked = isIde;
  $('uiModeLabel').textContent = isIde
    ? 'IDE 专属执行窗（满额自动换窗接力）'
    : '后台 CLI 缓存复用（开=IDE 专属执行窗）';

  if (st === 'PAUSED_HUMAN' || st === 'STOPPED' || daemonStatus.paused) {
    setDot('dot-warn');
  } else if (st === 'WAITING_WEB' || st === 'EXECUTING' || st === 'READY_FOR_IDE') {
    setDot('dot-run');
  } else {
    setDot('dot-ok');
  }

  if (daemonStatus.pause_reason) {
    pauseBox.textContent = translatePauseReason(daemonStatus.pause_reason);
    pauseBox.classList.remove('hidden');
  } else {
    pauseBox.classList.add('hidden');
  }

  if (daemonStatus.pending_approval) {
    const pa = daemonStatus.pending_approval;
    const infoEl = $('approvalInfo');
    infoEl.textContent = '';
    const lines = [
      `任务编号：${pa.task_id}（执行端：${(pa.executor || 'agy').toUpperCase()}）`,
      ...(pa.findings || []).map((f) => `触发原因：${translateRule(f.rule)}（位置：${f.source || '任务单'}）\n命中内容：${f.snippet || ''}`),
      '操作指引：确认上述内容安全（如仅为测试代码或预期操作）请点「放行执行」；若有风险请点「驳回归档」。',
    ];
    for (const ln of lines) {
      const div = document.createElement('div');
      div.style.marginBottom = '4px';
      div.style.whiteSpace = 'pre-wrap';
      div.textContent = ln;
      infoEl.appendChild(div);
    }
    approvalCard.classList.remove('hidden');
  } else {
    approvalCard.classList.add('hidden');
  }

  const list = $('eventList');
  list.textContent = '';
  const events = (daemonStatus.recent_events || []).slice(-8).reverse();
  for (const ev of events) {
    const li = document.createElement('li');
    const shortTs = (ev.ts || '').slice(11, 19);
    li.textContent = `[${shortTs}] ${ev.level} ${ev.message}`;
    list.appendChild(li);
  }
}

async function refresh() {
  const res = await chrome.runtime.sendMessage({ type: 'POPUP_GET_STATE' });
  renderState(res);
}

async function runAction(action, extra = {}) {
  const res = await chrome.runtime.sendMessage({ type: 'POPUP_CTL_ACTION', action, ...extra });
  if (!res || !res.ok) {
    showToast((res && res.error) || '操作失败', true);
  } else {
    showToast(`已执行: ${action}`);
  }
  await refresh();
}

document.addEventListener('DOMContentLoaded', async () => {
  $('saveCfgBtn').addEventListener('click', async () => {
    const res = await chrome.runtime.sendMessage({
      type: 'POPUP_SAVE_SETTINGS',
      endpoint: $('endpointInput').value,
      gemUrl: $('gemUrlInput').value,
      token: $('tokenInput').value,
      enabled: $('enabledToggle').checked,
    });
    showToast(res && res.ok ? '设置已保存' : '保存失败', !(res && res.ok));
    await refresh();
  });

  $('enabledToggle').addEventListener('change', async () => {
    await chrome.runtime.sendMessage({
      type: 'POPUP_SAVE_SETTINGS',
      endpoint: $('endpointInput').value,
      gemUrl: $('gemUrlInput').value,
      token: $('tokenInput').value,
      enabled: $('enabledToggle').checked,
    });
    await refresh();
  });

  $('grabBtn').addEventListener('click', async () => {
    const res = await chrome.runtime.sendMessage({ type: 'POPUP_GRAB_LATEST' });
    showToast(res && res.ok ? `已采单: ${res.action || 'ok'}` : (res && res.error) || '采单失败', !(res && res.ok));
    await refresh();
  });

  $('rolloverBtn').addEventListener('click', () => runAction('rollover'));

  $('uiModeToggle').addEventListener('change', async () => {
    const mode = $('uiModeToggle').checked ? 'ide' : 'cli';
    const res = await chrome.runtime.sendMessage({ type: 'POPUP_SET_AGY_MODE', mode });
    showToast(res && res.ok ? `AGY 执行模式已切换为 ${mode.toUpperCase()}` : (res && res.error) || '切换失败', !(res && res.ok));
    await refresh();
  });

  $('bindTabBtn').addEventListener('click', async () => {
    const res = await chrome.runtime.sendMessage({ type: 'POPUP_BIND_ACTIVE_TAB' });
    showToast(res && res.ok ? '已绑定当前 Gemini 标签页' : (res && res.error) || '绑定失败', !(res && res.ok));
    await refresh();
  });

  $('unbindTabBtn').addEventListener('click', async () => {
    await chrome.runtime.sendMessage({ type: 'POPUP_UNBIND_TAB' });
    showToast('已解绑');
    await refresh();
  });

  $('testWebBtn').addEventListener('click', () => runAction('test'));
  $('pauseBtn').addEventListener('click', () => runAction('pause'));
  $('resumeBtn').addEventListener('click', () => runAction('resume', { resetRound: false }));
  $('stopBtn').addEventListener('click', () => runAction('stop'));
  $('resetRoundsBtn').addEventListener('click', () => runAction('reset_rounds'));
  $('resetLocalBtn').addEventListener('click', () => runAction('reset_local'));
  $('approveBtn').addEventListener('click', () => runAction('approve'));
  $('rejectBtn').addEventListener('click', () => runAction('reject'));
  $('refreshBtn').addEventListener('click', refresh);

  await refresh();
});
