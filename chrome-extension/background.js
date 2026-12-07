'use strict';

const DEFAULT_SETTINGS = {
  endpoint: 'http://127.0.0.1:18765',
  token: '',
  gemUrl: '',
  enabled: true,
  boundTabId: null,
  boundTabUrl: '',
  boundTabTitle: '',
};

const POLL_ALARM = 'gemini-bridge-poll';
const FETCH_TIMEOUT_MS = 8000;
let pollingInProgress = false;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function normalizeEndpoint(raw) {
  let val = String(raw || DEFAULT_SETTINGS.endpoint).trim().replace(/\/+$/, '');
  if (!val) return DEFAULT_SETTINGS.endpoint;
  if (!/^https?:\/\//i.test(val)) {
    val = `http://${val}`;
  }
  return val;
}

async function ensurePollAlarm() {
  try {
    const existing = await chrome.alarms.get(POLL_ALARM);
    if (!existing) {
      await chrome.alarms.create(POLL_ALARM, { periodInMinutes: 0.5 });
    }
  } catch (err) {
    console.warn('[Bridge] Alarm check failed:', err);
  }
}

async function getSettings() {
  const stored = await chrome.storage.local.get(Object.keys(DEFAULT_SETTINGS));
  return { ...DEFAULT_SETTINGS, ...stored };
}

async function saveSettings(patch) {
  await chrome.storage.local.set(patch);
  return getSettings();
}

async function getSessionState() {
  const s = await chrome.storage.session.get(['inFlightJobId', 'lastDaemonStatus', 'lastError', 'badgeDoneSeq']);
  return {
    inFlightJobId: s.inFlightJobId || null,
    lastDaemonStatus: s.lastDaemonStatus || null,
    lastError: s.lastError || '',
    badgeDoneSeq: s.badgeDoneSeq || 0,
  };
}

async function setSessionState(patch) {
  await chrome.storage.session.set(patch);
}

async function updateBadge(text, color) {
  try {
    await chrome.action.setBadgeText({ text });
    await chrome.action.setBadgeBackgroundColor({ color });
  } catch (err) {
    console.warn('[Bridge] Badge update failed:', err);
  }
}

async function daemonFetch(settings, path, options = {}) {
  const base = normalizeEndpoint(settings.endpoint);
  const headers = {
    'X-Bridge-Token': settings.token || '',
    ...(options.headers || {}),
  };
  if (options.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  const timeoutMs = Number(options.timeoutMs || FETCH_TIMEOUT_MS);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let resp;
  try {
    resp = await fetch(`${base}${path}`, {
      method: options.method || 'GET',
      headers,
      body: options.body ? JSON.stringify(options.body) : undefined,
      signal: controller.signal,
    });
  } catch (err) {
    if (err && err.name === 'AbortError') {
      throw new Error(`连接本地守护进程超时 (${base})，请检查守护进程状态`);
    }
    const rawMsg = String((err && err.message) || err || '');
    if (/failed to fetch|networkerror|load failed/i.test(rawMsg)) {
      throw new Error(`无法连接本地守护进程 (${base})，请运行 start_bridge.ps1 或 /gemini-bridge`);
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
  const text = await resp.text();
  let json;
  try {
    json = JSON.parse(text);
  } catch {
    json = { ok: false, raw: text };
  }
  if (!resp.ok) {
    if (resp.status === 401) {
      throw new Error('Token 校验失败 (HTTP 401)，请重新粘贴 PAIR_TOKEN 并保存');
    }
    throw new Error(json.error || `HTTP ${resp.status}`);
  }
  return json;
}

async function isBoundTabAlive(tabId) {
  if (!tabId) return null;
  try {
    const tab = await chrome.tabs.get(tabId);
    if (tab && tab.url && tab.url.startsWith('https://gemini.google.com/')) {
      return tab;
    }
    return null;
  } catch {
    return null;
  }
}

async function ensureContentScript(tabId) {
  const expectedVersion = chrome.runtime.getManifest().version;
  try {
    const pong = await chrome.tabs.sendMessage(tabId, { type: 'BRIDGE_PING' });
    if (pong && pong.ok && pong.version === expectedVersion) return true;
  } catch {
    // Tab opened before extension load/reload or just navigated
  }
  await chrome.scripting.executeScript({
    target: { tabId },
    files: ['content.js'],
  });
  return true;
}

async function navigateTabAndWait(tabId, targetUrl) {
  const url = targetUrl || 'https://gemini.google.com/app';
  let onUpdatedRef = null;
  let timeoutRef = null;
  const waitPromise = new Promise((resolve) => {
    timeoutRef = setTimeout(() => {
      if (onUpdatedRef) chrome.tabs.onUpdated.removeListener(onUpdatedRef);
      resolve();
    }, 25000);
    onUpdatedRef = function onUpdated(updatedId, info) {
      if (updatedId === tabId && info.status === 'complete') {
        clearTimeout(timeoutRef);
        chrome.tabs.onUpdated.removeListener(onUpdatedRef);
        resolve();
      }
    };
    chrome.tabs.onUpdated.addListener(onUpdatedRef);
  });
  try {
    await chrome.tabs.update(tabId, { url });
    await waitPromise;
  } catch (err) {
    clearTimeout(timeoutRef);
    if (onUpdatedRef) chrome.tabs.onUpdated.removeListener(onUpdatedRef);
    throw err;
  }
  await sleep(3000);
  await ensureContentScript(tabId);
}

async function reportHeartbeat(settings, tab, event = 'heartbeat', detail = '') {
  if (!settings.token) return null;
  try {
    const browserName = navigator.userAgent.includes('Edg/') ? 'edge' : 'chrome';
    const data = await daemonFetch(settings, '/api/ext/status', {
      method: 'POST',
      body: {
        event,
        detail,
        browser: browserName,
        tab: tab ? { tabId: tab.id, url: tab.url || '', title: tab.title || '' } : null,
      },
    });
    await setSessionState({ lastDaemonStatus: data, lastError: '' });
    return data;
  } catch (err) {
    await setSessionState({ lastError: String(err.message || err) });
    return null;
  }
}

async function maybeNotifyCompletion(daemonStatus) {
  if (!daemonStatus || !daemonStatus.last_completion || !daemonStatus.last_completion.seq) {
    return;
  }
  const comp = daemonStatus.last_completion;
  const seq = Number(comp.seq || 0);
  if (!seq) return;
  const startedAt = String(daemonStatus.started_at || '');
  const compTs = String(comp.ts || '');
  try {
    const stored = await chrome.storage.local.get(['lastNotifiedSeq', 'lastDaemonStartedAt', 'lastNotifiedTs']);
    const prevSeq = stored.lastNotifiedSeq;
    const prevStartedAt = String(stored.lastDaemonStartedAt || '');
    const prevCompTs = String(stored.lastNotifiedTs || '');
    if (typeof prevSeq !== 'number') {
      await chrome.storage.local.set({
        lastNotifiedSeq: seq,
        lastDaemonStartedAt: startedAt,
        lastNotifiedTs: compTs,
      });
      return;
    }
    const seqReset = seq < prevSeq;
    const rebuiltSameOrLowerSeq =
      Boolean(startedAt && prevStartedAt && startedAt !== prevStartedAt) &&
      seq <= prevSeq &&
      Boolean(compTs && compTs !== prevCompTs);
    if (!seqReset && !rebuiltSameOrLowerSeq && seq <= prevSeq) {
      if (startedAt && startedAt !== prevStartedAt) {
        await chrome.storage.local.set({ lastDaemonStartedAt: startedAt });
      }
      return;
    }
    await chrome.storage.local.set({
      lastNotifiedSeq: seq,
      lastDaemonStartedAt: startedAt,
      lastNotifiedTs: compTs,
    });
    const isDone = comp.kind === 'done' || comp.kind === 'round_limit';
    if (isDone) {
      await setSessionState({ badgeDoneSeq: seq });
    } else {
      await setSessionState({ badgeDoneSeq: 0 });
    }
    if (chrome.notifications && chrome.notifications.create) {
      await chrome.notifications.create(`bridge-comp-${seq}-${Date.now()}`, {
        type: 'basic',
        iconUrl: chrome.runtime.getURL('icons/icon-128.png'),
        title: comp.title || (isDone ? 'Gemini Bridge 任务链完成' : 'Gemini Bridge 需要人工处理'),
        message: (comp.summary || '').slice(0, 220) || '点击查看 Gemini 标签页。',
        priority: 2,
        requireInteraction: !isDone,
      });
    }
  } catch (err) {
    console.warn('[Bridge] Notification failed:', err);
  }
}

async function refreshBadgeFromStatus(settings, daemonStatus) {
  if (!settings.enabled) {
    await updateBadge('OFF', '#64748b');
    return;
  }
  if (!settings.token) {
    await updateBadge('KEY', '#f59e0b');
    return;
  }
  if (!daemonStatus) {
    await updateBadge('ERR', '#ef4444');
    return;
  }
  const st = daemonStatus.status;
  if (st === 'PAUSED_HUMAN' || st === 'STOPPED' || daemonStatus.paused) {
    await updateBadge('!', '#ef4444');
  } else if (st === 'READY_FOR_IDE') {
    await setSessionState({ badgeDoneSeq: 0 });
    await updateBadge('IDE', '#0ea5e9');
  } else if (st === 'WAITING_WEB' || st === 'EXECUTING') {
    await setSessionState({ badgeDoneSeq: 0 });
    await updateBadge('RUN', '#3b82f6');
  } else if (settings.boundTabId) {
    const sess = await getSessionState();
    const curSeq = Number(daemonStatus.completion_seq || 0);
    if (sess.badgeDoneSeq && curSeq && sess.badgeDoneSeq === curSeq) {
      await updateBadge('OK', '#10b981');
    } else {
      await updateBadge('ON', '#10b981');
    }
  } else {
    await updateBadge('TAB', '#8b5cf6');
  }
}

async function pollOnce() {
  if (pollingInProgress) return;
  pollingInProgress = true;
  try {
    await ensurePollAlarm();
    const settings = await getSettings();
    if (!settings.enabled || !settings.token) {
      await refreshBadgeFromStatus(settings, null);
      return;
    }

    const tab = await isBoundTabAlive(settings.boundTabId);
    const status = await reportHeartbeat(settings, tab, 'heartbeat');
    await maybeNotifyCompletion(status);
    await refreshBadgeFromStatus(settings, status);

    if (!tab || !status || status.paused) {
      return;
    }

    let sess = await getSessionState();
    if (sess.inFlightJobId) {
      const daemonActiveId = status.active_job && status.active_job.job_id;
      const staleInFlight =
        status.status !== 'WAITING_WEB' && (!daemonActiveId || daemonActiveId !== sess.inFlightJobId);
      if (staleInFlight) {
        await setSessionState({ inFlightJobId: null });
        sess = await getSessionState();
      } else {
        return;
      }
    }

    let pollRes;
    try {
      pollRes = await daemonFetch(settings, '/api/ext/poll');
    } catch (err) {
      await setSessionState({ lastError: String(err.message || err) });
      return;
    }

    const job = pollRes && pollRes.job;
    if (!job) {
      return;
    }

    await setSessionState({ inFlightJobId: job.job_id, lastError: '' });
    await updateBadge('RUN', '#3b82f6');

    try {
      if (job.new_chat) {
        const destUrl = job.new_chat_url || settings.gemUrl || 'https://gemini.google.com/app';
        await navigateTabAndWait(tab.id, destUrl);
      } else {
        await ensureContentScript(tab.id);
      }
      const resp = await chrome.tabs.sendMessage(tab.id, {
        type: 'EXECUTE_JOB',
        job,
      });
      if (!resp || !resp.ok) {
        if (resp && resp.busy) {
          await setSessionState({ inFlightJobId: null, lastError: resp.error || 'Tab busy' });
          await reportHeartbeat(
            settings,
            tab,
            'dom_error',
            resp.error || 'Gemini 标签页正忙于上一作业，已释放并等待重试'
          );
          return;
        }
        if (resp && resp.handled) {
          // Content script already reported JOB_ERROR (e.g. context_overflow rollover); do NOT overwrite with dom_error!
          return;
        }
        throw new Error((resp && resp.error) || 'Content script rejected job');
      }
    } catch (err) {
      await setSessionState({ inFlightJobId: null, lastError: String(err.message || err) });
      await reportHeartbeat(settings, tab, 'dom_error', `无法向 Gemini 标签页派发作业: ${err.message || err}`);
    }
  } finally {
    pollingInProgress = false;
  }
}

async function handleJobReplyFromTab(msg, senderTab) {
  const settings = await getSettings();
  try {
    const res = await daemonFetch(settings, '/api/ext/reply', {
      method: 'POST',
      body: {
        job_id: msg.jobId || '',
        reply_markdown: msg.replyMarkdown,
        is_continuation: Boolean(msg.isContinuation),
        manual_grab: Boolean(msg.manualGrab),
      },
    });
    if (res && res.action === 'continue') {
      return { ok: true, action: 'continue', prompt: res.prompt };
    }
    await setSessionState({ inFlightJobId: null, lastError: '' });
    const status = await reportHeartbeat(settings, senderTab, 'heartbeat');
    await maybeNotifyCompletion(status);
    await refreshBadgeFromStatus(settings, status);
    return { ok: true, action: (res && res.action) || 'done', daemon: res };
  } catch (err) {
    await setSessionState({ inFlightJobId: null, lastError: String(err.message || err) });
    return { ok: false, error: String(err.message || err) };
  }
}

chrome.runtime.onInstalled.addListener(async () => {
  const settings = await getSettings();
  await saveSettings(settings);
  await chrome.alarms.create(POLL_ALARM, { periodInMinutes: 0.5 });
  const tab = await isBoundTabAlive(settings.boundTabId);
  if (tab) {
    try {
      await ensureContentScript(tab.id);
    } catch {
      // Ignore if tab cannot be scripted yet
    }
  }
  await refreshBadgeFromStatus(settings, null);
  await pollOnce();
});

chrome.runtime.onStartup.addListener(async () => {
  await chrome.alarms.create(POLL_ALARM, { periodInMinutes: 0.5 });
  await pollOnce();
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === POLL_ALARM) {
    await pollOnce();
  }
});

chrome.tabs.onRemoved.addListener(async (closedTabId) => {
  const settings = await getSettings();
  if (settings.boundTabId === closedTabId) {
    await saveSettings({ boundTabId: null, boundTabUrl: '', boundTabTitle: '' });
    await setSessionState({ inFlightJobId: null });
    await updateBadge('TAB', '#8b5cf6');
  }
});

if (chrome.notifications && chrome.notifications.onClicked) {
  chrome.notifications.onClicked.addListener(async (notifId) => {
    try {
      await chrome.notifications.clear(notifId);
      const settings = await getSettings();
      const tab = await isBoundTabAlive(settings.boundTabId);
      if (tab) {
        await chrome.tabs.update(tab.id, { active: true });
        if (typeof tab.windowId === 'number') {
          await chrome.windows.update(tab.windowId, { focused: true });
        }
      }
    } catch {
      // Ignore focus errors
    }
  });
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  (async () => {
    try {
      const type = message && message.type;
      const settings = await getSettings();

      if (type === 'CONTENT_POLL_TICK') {
        const senderId = sender.tab && sender.tab.id;
        const isBound = Boolean(senderId && settings.boundTabId === senderId);
        if (isBound) {
          await pollOnce();
        }
        const sess = await getSessionState();
        sendResponse({
          ok: true,
          isBound,
          enabled: settings.enabled,
          daemonStatus: sess.lastDaemonStatus,
          inFlightJobId: sess.inFlightJobId,
        });
        return;
      }

      if (type === 'JOB_HEARTBEAT') {
        sendResponse({ ok: true });
        return;
      }

      if (type === 'WAKE_TAB') {
        const senderTab = sender.tab;
        if (senderTab && typeof senderTab.id === 'number') {
          try {
            let prevActiveTabId = null;
            if (typeof senderTab.windowId === 'number') {
              const [cur] = await chrome.tabs.query({ active: true, windowId: senderTab.windowId });
              if (cur && cur.id !== senderTab.id) {
                prevActiveTabId = cur.id;
              }
            }
            // Activate tab inside its Edge/Chrome window WITHOUT calling chrome.windows.update (never steals OS focus from IDE)
            await chrome.tabs.update(senderTab.id, { active: true });
            sendResponse({ ok: true, prevActiveTabId });
          } catch (err) {
            sendResponse({ ok: false, error: String(err.message || err) });
          }
          return;
        }
        sendResponse({ ok: false, error: 'no_sender_tab' });
        return;
      }

      if (type === 'RESTORE_TAB') {
        const targetId = message && message.tabId;
        if (typeof targetId === 'number') {
          try {
            await chrome.tabs.update(targetId, { active: true });
          } catch {
            // Ignore if tab closed
          }
        }
        sendResponse({ ok: true });
        return;
      }

      if (type === 'MAIN_WORLD_SEND') {
        const senderTab = sender.tab;
        if (senderTab && typeof senderTab.id === 'number') {
          try {
            const results = await chrome.scripting.executeScript({
              target: { tabId: senderTab.id },
              world: 'MAIN',
              func: () => {
                const ed =
                  document.querySelector('rich-textarea .ql-editor[contenteditable="true"]') ||
                  document.querySelector('div.ql-editor[contenteditable="true"]') ||
                  document.querySelector('[contenteditable="true"][role="textbox"]');
                if (ed) {
                  try {
                    const quillRoot = ed.closest('.ql-container') || ed.parentElement;
                    const q = (quillRoot && quillRoot.__quill) || ed.__quill;
                    if (q && typeof q.update === 'function') q.update('user');
                  } catch {}
                  try {
                    ed.focus();
                  } catch {}
                }
                const scope = (ed && ed.closest('input-area-v2, .input-area-container, form')) || document;
                const btns = Array.from(scope.querySelectorAll('button')).filter((b) => {
                  const r = b.getBoundingClientRect();
                  return r.width > 0 && r.height > 0 && !b.disabled && b.getAttribute('aria-disabled') !== 'true' && !b.classList.contains('mat-mdc-button-disabled');
                });
                const sendBtn = btns.find((b) => {
                  const lbl = (b.getAttribute('aria-label') || b.innerText || '').toLowerCase();
                  return (lbl.includes('发送') || lbl.includes('send') || lbl.includes('submit')) && !lbl.includes('stop') && !lbl.includes('停止');
                });
                if (sendBtn) {
                  sendBtn.click();
                  return { ok: true, clicked: true };
                }
                return { ok: false, clicked: false };
              },
            });
            sendResponse({ ok: true, result: results && results[0] && results[0].result });
          } catch (err) {
            sendResponse({ ok: false, error: String(err.message || err) });
          }
          return;
        }
        sendResponse({ ok: false, error: 'no_sender_tab' });
        return;
      }

      if (type === 'JOB_REPLY') {
        const result = await handleJobReplyFromTab(message, sender.tab || null);
        sendResponse(result);
        return;
      }

      if (type === 'JOB_ERROR') {
        await setSessionState({ inFlightJobId: null, lastError: message.detail || message.event || 'error' });
        await reportHeartbeat(settings, sender.tab || null, message.event || 'dom_error', message.detail || '');
        const sess = await getSessionState();
        await maybeNotifyCompletion(sess.lastDaemonStatus);
        await refreshBadgeFromStatus(settings, sess.lastDaemonStatus);
        sendResponse({ ok: true });
        return;
      }

      if (type === 'POPUP_GET_STATE') {
        await ensurePollAlarm();
        const tab = await isBoundTabAlive(settings.boundTabId);
        let daemonStatus = null;
        let error = '';
        if (settings.token) {
          try {
            daemonStatus = await daemonFetch(settings, '/api/ctl/status');
            await setSessionState({ lastDaemonStatus: daemonStatus, lastError: '' });
          } catch (err) {
            error = String(err.message || err);
          }
        }
        await refreshBadgeFromStatus(settings, daemonStatus);
        const sess = await getSessionState();
        sendResponse({
          ok: true,
          settings,
          boundTabAlive: Boolean(tab),
          daemonStatus,
          inFlightJobId: sess.inFlightJobId,
          error: error || sess.lastError,
        });
        return;
      }

      if (type === 'POPUP_SAVE_SETTINGS') {
        const gemUrl = (message.gemUrl || '').trim();
        const updated = await saveSettings({
          endpoint: normalizeEndpoint(message.endpoint),
          token: (message.token || '').trim(),
          gemUrl,
          enabled: typeof message.enabled === 'boolean' ? message.enabled : settings.enabled,
        });
        if (updated.token && gemUrl) {
          try {
            await daemonFetch(updated, '/api/ctl/config', { method: 'POST', body: { gem_url: gemUrl } });
          } catch {
            // Daemon may be offline
          }
        }
        await pollOnce();
        sendResponse({ ok: true, settings: updated });
        return;
      }

      if (type === 'POPUP_BIND_ACTIVE_TAB') {
        const [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
        if (!activeTab || !activeTab.url || !activeTab.url.startsWith('https://gemini.google.com/')) {
          sendResponse({ ok: false, error: '当前标签页不是 https://gemini.google.com/ 页面' });
          return;
        }
        const gemMatch = activeTab.url.match(/^(https:\/\/gemini\.google\.com\/gem\/[a-zA-Z0-9_-]+)/);
        const nextGemUrl = (gemMatch && gemMatch[1]) || settings.gemUrl || '';
        const updated = await saveSettings({
          boundTabId: activeTab.id,
          boundTabUrl: activeTab.url,
          boundTabTitle: activeTab.title || 'Gemini',
          gemUrl: nextGemUrl,
        });
        await ensureContentScript(activeTab.id);
        await setSessionState({ inFlightJobId: null });
        await reportHeartbeat(updated, activeTab, 'bound');
        await pollOnce();
        sendResponse({ ok: true, settings: updated });
        return;
      }

      if (type === 'POPUP_UNBIND_TAB') {
        const updated = await saveSettings({ boundTabId: null, boundTabUrl: '', boundTabTitle: '' });
        await setSessionState({ inFlightJobId: null });
        await updateBadge('TAB', '#8b5cf6');
        sendResponse({ ok: true, settings: updated });
        return;
      }

      if (type === 'POPUP_GRAB_LATEST') {
        const tab = await isBoundTabAlive(settings.boundTabId);
        if (!tab) {
          sendResponse({ ok: false, error: '请先绑定目标 Gemini 标签页' });
          return;
        }
        await ensureContentScript(tab.id);
        const grab = await chrome.tabs.sendMessage(tab.id, { type: 'GRAB_LATEST_REPLY' });
        if (!grab || !grab.ok || !grab.replyMarkdown) {
          sendResponse({ ok: false, error: (grab && grab.error) || '页面上未找到模型回复' });
          return;
        }
        const res = await handleJobReplyFromTab(
          { jobId: `manual-${Date.now()}`, replyMarkdown: grab.replyMarkdown, manualGrab: true },
          tab
        );
        sendResponse(res);
        return;
      }

      if (type === 'POPUP_SET_AGY_MODE') {
        const rawMode = String(message.mode || '').toLowerCase();
        const mode = rawMode === 'ide' || rawMode === 'ui' ? 'ide' : 'cli';
        const res = await daemonFetch(settings, '/api/ctl/config', {
          method: 'POST',
          body: { agy_dispatch_mode: mode },
        });
        sendResponse({ ok: true, result: res });
        return;
      }

      if (type === 'POPUP_CTL_ACTION' || type === 'CONTENT_EMERGENCY_STOP') {
        const action = type === 'CONTENT_EMERGENCY_STOP' ? 'stop' : message.action;
        const map = {
          pause: ['/api/ctl/pause', { reason: '扩展面板手动暂停' }],
          resume: ['/api/ctl/resume', { reset_round: Boolean(message.resetRound) }],
          stop: ['/api/ctl/stop', {}],
          approve: ['/api/ctl/approve', {}],
          reject: ['/api/ctl/reject', { reason: '扩展面板驳回高危任务' }],
          rollover: ['/api/ctl/rollover', { reason: 'popup_manual' }],
          reset_rounds: ['/api/ctl/reset-rounds', {}],
          reset_local: ['/api/ctl/reset-local', {}],
          test: [
            '/api/ctl/enqueue',
            {
              prompt: '[BRIDGE TEST] 连通性测试：请直接回复 `BRIDGE_PONG` 并在末尾独占一行附上 `[[[BRIDGE_END]]]`，不要下发任务单。',
              attachments: [],
              source: 'popup-test',
              job_kind: 'test',
              reset_round: false,
            },
          ],
        };
        const entry = map[action];
        if (!entry) {
          sendResponse({ ok: false, error: `Unknown action: ${action}` });
          return;
        }
        if (action === 'stop') {
          await setSessionState({ inFlightJobId: null });
        }
        const res = await daemonFetch(settings, entry[0], { method: 'POST', body: entry[1] });
        if (action === 'test' || action === 'resume' || action === 'approve' || action === 'rollover') {
          await pollOnce();
        }
        sendResponse({ ok: true, result: res });
        return;
      }

      sendResponse({ ok: false, error: `Unhandled message type: ${type}` });
    } catch (err) {
      sendResponse({ ok: false, error: String(err.message || err) });
    }
  })();
  return true;
});
