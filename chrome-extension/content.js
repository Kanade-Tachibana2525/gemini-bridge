'use strict';

(() => {
  const BRIDGE_VER = '2.2.18';
  if (typeof window.__GEMINI_BRIDGE_V2_CLEANUP__ === 'function') {
    try {
      window.__GEMINI_BRIDGE_V2_CLEANUP__();
    } catch {
      // Ignore cleanup errors from older version
    }
  }
  window.__GEMINI_BRIDGE_V2_LOADED__ = BRIDGE_VER;

  let busy = false;
  let stopped = false;
  let boundState = false;
  let pillEl = null;
  let lastAutoRecoveredSig = '';
  let lastCollapseSig = '';

  const LAST_SUBMITTED_SIG_KEY = 'gemini_bridge_v2_last_submitted_reply_sig';

  function computeReplySig(text) {
    const s = String(text || '').trim();
    if (!s) return '';
    return `${s.length}:${s.slice(0, 64)}:${s.slice(-64)}`;
  }

  function loadLastSubmittedReplySig() {
    try {
      return sessionStorage.getItem(LAST_SUBMITTED_SIG_KEY) || '';
    } catch {
      return '';
    }
  }

  let lastSubmittedReplySig = loadLastSubmittedReplySig();

  function rememberSubmittedReply(text) {
    const sig = computeReplySig(text);
    if (!sig) return;
    lastSubmittedReplySig = sig;
    try {
      sessionStorage.setItem(LAST_SUBMITTED_SIG_KEY, sig);
    } catch {
      // Ignore sessionStorage restrictions
    }
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  const SKIP_TAGS = new Set([
    'script',
    'style',
    'button',
    'svg',
    'mat-icon',
    'model-thoughts',
    'tts-control',
    'message-actions',
    'sources-carousel',
    'feedback-buttons',
  ]);

  const SKIP_CLASS_RE =
    /\b(?:thoughts?-container|thought-panel|thought-content|code-block-decoration|response-footer|buttons-container|action-buttons|model-thoughts|gemini-bridge-collapse-bar)\b/i;

  function getUiAlertText() {
    // ONLY scan real UI dialogs/snackbars/banners — NEVER scan model-response code/text!
    const alertSelectors = [
      '[role="alert"]',
      '[role="alertdialog"]',
      '.cdk-overlay-container mat-dialog-container',
      '.cdk-overlay-container .mat-mdc-snack-bar-container',
      'snack-bar-container',
      '.error-banner',
      '.limit-banner',
      'input-area-v2 .error-message',
      'bard-error-message',
    ];
    const parts = [];
    for (const sel of alertSelectors) {
      const nodes = document.querySelectorAll(sel);
      for (const n of nodes) {
        if (!n || n.offsetParent === null) continue;
        if (n.closest('model-response, message-content, pre, code')) continue;
        const txt = (n.innerText || '').trim();
        if (txt) parts.push(txt);
      }
    }
    return parts.join('\n');
  }

  function detectBlockers() {
    const href = location.href || '';
    if (href.includes('accounts.google.com') || href.includes('/signin')) {
      return { event: 'login_required', detail: 'Google 登录已失效，请重新登录 Gemini。' };
    }
    const captcha = document.querySelector(
      'iframe[src*="recaptcha"], iframe[title*="reCAPTCHA"], #captcha-form, [aria-label*="Verify you are human"]'
    );
    if (captcha && captcha.offsetParent !== null) {
      return { event: 'captcha_blocked', detail: '检测到人机验证，已暂停并交还人工处理。' };
    }
    const alertText = getUiAlertText();
    if (!alertText) return null;
    if (
      /conversation is too long|context length|too long to continue|start a new chat|对话过长|已达到.*长度上限|请开始新对话/i.test(
        alertText
      )
    ) {
      return { event: 'context_overflow', detail: `检测到网页端上下文已满提示: ${alertText.slice(0, 120)}` };
    }
    if (/You've reached your limit|已达到.*上限|Something went wrong.*try again later/i.test(alertText)) {
      return { event: 'rate_limited', detail: `检测到网页端限流提示: ${alertText.slice(0, 120)}` };
    }
    return null;
  }

  function findEditor() {
    const selectors = [
      'rich-textarea .ql-editor[contenteditable="true"]',
      'div.ql-editor[contenteditable="true"]',
      'div[contenteditable="true"][role="textbox"]',
      'rich-textarea [contenteditable="true"]',
      'textarea[aria-label]',
    ];
    for (const sel of selectors) {
      const el = document.querySelector(sel);
      if (el && el.offsetParent !== null) return el;
    }
    return null;
  }

  async function waitForEditor(maxWaitMs = 15000) {
    const start = Date.now();
    while (Date.now() - start < maxWaitMs) {
      const ed = findEditor();
      if (ed) return ed;
      await sleep(300);
    }
    return null;
  }

  function findSendButton(editor) {
    const scope =
      (editor && editor.isConnected && editor.closest('input-area-v2, .input-area-container, .input-area, .text-input-field, form')) ||
      document.querySelector('input-area-v2, .input-area-container') ||
      document;
    const isFeedbackBtn = (el) => {
      const label = `${el.getAttribute('aria-label') || ''} ${el.getAttribute('mattooltip') || ''} ${el.innerText || ''}`;
      return /反馈|feedback/i.test(label);
    };
    const isUsable = (el) => {
      if (!el || el.offsetParent === null || isFeedbackBtn(el)) return false;
      const st = window.getComputedStyle(el);
      const rect = el.getBoundingClientRect();
      return (
        st.display !== 'none' &&
        st.visibility !== 'hidden' &&
        st.pointerEvents !== 'none' &&
        Number(st.opacity || '1') > 0.05 &&
        rect.width > 4 &&
        rect.height > 4
      );
    };
    const selectors = [
      'button.send-button',
      'button[data-test-id="send-button"]',
      'button[aria-label="发送消息"]',
      'button[aria-label="发送"]',
      'button[aria-label="Send message"]',
      'button[aria-label*="发送"]',
      'button[aria-label*="Send message"]',
      'button[aria-label*="Send"]',
    ];
    for (const sel of selectors) {
      const nodes = scope.querySelectorAll(sel);
      for (const el of nodes) {
        if (isUsable(el)) return el;
      }
    }
    const icons = scope.querySelectorAll('mat-icon, span.google-symbols');
    for (const icon of icons) {
      const txt = (icon.textContent || '').trim().toLowerCase();
      if (txt === 'send') {
        const btn = icon.closest('button');
        if (isUsable(btn)) return btn;
      }
    }
    return null;
  }

  function isGenerating() {
    const stopSelectors = [
      'button[aria-label*="停止"]',
      'button[aria-label*="Stop"]',
      'button.stop',
      '[data-test-id="stop-button"]',
      '.stop-icon',
    ];
    for (const sel of stopSelectors) {
      const el = document.querySelector(sel);
      if (el && el.offsetParent !== null) return true;
    }
    const spinners = document.querySelectorAll(
      'model-response mat-progress-bar, model-response .loading, .response-streaming, .thinking-indicator'
    );
    for (const sp of spinners) {
      if (sp.offsetParent !== null) return true;
    }
    return false;
  }

  function getResponseContainers() {
    const primary = Array.from(document.querySelectorAll('model-response'));
    if (primary.length > 0) return primary;
    const secondary = Array.from(document.querySelectorAll('message-content'));
    if (secondary.length > 0) return secondary;
    return Array.from(document.querySelectorAll('[data-message-author-role="model"]'));
  }

  function getUserQueryCount() {
    return document.querySelectorAll('user-query, [data-message-author-role="user"]').length;
  }

  function nodeToMarkdown(node) {
    if (!node) return '';
    if (node.nodeType === Node.TEXT_NODE) {
      return node.nodeValue || '';
    }
    if (node.nodeType !== Node.ELEMENT_NODE) {
      return '';
    }
    const tag = node.tagName.toLowerCase();
    if (SKIP_TAGS.has(tag)) return '';
    if (typeof node.className === 'string' && SKIP_CLASS_RE.test(node.className)) {
      return '';
    }
    if (node.getAttribute && node.getAttribute('data-test-id') === 'thoughts-content') {
      return '';
    }
    if (tag === 'br') return '\n';

    if (tag === 'pre') {
      const codeEl = node.querySelector('code');
      const rawCode = (codeEl ? codeEl.textContent : node.textContent) || '';
      let lang = '';
      if (codeEl && codeEl.className) {
        const m = codeEl.className.match(/language-([a-zA-Z0-9_+-]+)/);
        if (m) lang = m[1];
      }
      if (!lang) {
        const wrapper = node.closest('code-block, .code-block');
        const headerSpan = wrapper && wrapper.querySelector('.code-block-decoration span');
        if (headerSpan) {
          const candidate = (headerSpan.textContent || '').trim().toLowerCase();
          if (/^[a-z0-9_+-]{1,20}$/.test(candidate)) lang = candidate;
        }
      }
      return `\n\`\`\`${lang}\n${rawCode.replace(/\n$/, '')}\n\`\`\`\n\n`;
    }

    if (tag === 'code') {
      if (node.closest('pre')) return node.textContent || '';
      return `\`${node.textContent || ''}\``;
    }

    const childrenText = Array.from(node.childNodes).map(nodeToMarkdown).join('');

    if (/^h[1-6]$/.test(tag)) {
      const level = Number(tag[1]);
      return `\n${'#'.repeat(level)} ${childrenText.trim()}\n\n`;
    }
    if (tag === 'p') {
      return `${childrenText.trim()}\n\n`;
    }
    if (tag === 'li') {
      return `- ${childrenText.trim()}\n`;
    }
    if (tag === 'ul' || tag === 'ol') {
      return `\n${childrenText}\n`;
    }
    if (tag === 'div' || tag === 'section' || tag === 'article' || tag === 'tr') {
      return `${childrenText}\n`;
    }
    if (tag === 'td' || tag === 'th') {
      return `${childrenText.trim()} | `;
    }
    return childrenText;
  }

  function extractResponseMarkdown(container) {
    if (!container) return '';
    const contentRoot =
      container.querySelector('.markdown-main-panel, message-content .markdown, .markdown, .model-response-text, message-content') ||
      container;
    const md = nodeToMarkdown(contentRoot)
      .replace(/\r\n/g, '\n')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
    return md || (contentRoot.innerText || '').trim();
  }

  function base64ToFile(att) {
    const binary = atob(att.content_b64);
    const len = binary.length;
    const bytes = new Uint8Array(len);
    for (let i = 0; i < len; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
    return new File([bytes], att.name, { type: att.mime || 'application/octet-stream' });
  }

  function queryFileInputDeep(root = document) {
    const direct = root.querySelector('input[type="file"]');
    if (direct) return direct;
    const all = root.querySelectorAll('*');
    for (const el of all) {
      if (el.shadowRoot) {
        const found = queryFileInputDeep(el.shadowRoot);
        if (found) return found;
      }
    }
    return null;
  }

  function getInputAreaRoot(editor) {
    return (
      (editor &&
        editor.closest(
          'input-area-v2, input-container, .input-area-container, .bottom-container, .input-box, fieldset, form'
        )) ||
      (editor && editor.parentElement && editor.parentElement.parentElement && editor.parentElement.parentElement.parentElement) ||
      document.body
    );
  }

  function isInsideChatHistory(el) {
    if (!el || !el.closest) return false;
    // IMPORTANT: Do NOT include `chat-window-content` here — in Gemini Angular DOM,
    // `chat-window-content` wraps BOTH the chat history AND the bottom `input-container`!
    return Boolean(
      el.closest('infinite-scroller, .chat-history, user-query, model-response, message-content')
    );
  }

  function getComposerRoot(editor) {
    // Prefer the outer composer container that wraps BOTH editor and attachment preview tray,
    // while strictly staying outside chat history turns.
    const candidates = [
      editor && editor.closest('fieldset'),
      editor && editor.closest('form'),
      editor && editor.closest('input-container'),
      editor && editor.closest('.input-area-container'),
      editor && editor.closest('.bottom-container'),
      editor && editor.closest('input-area-v2'),
    ].filter(Boolean);

    for (const c of candidates) {
      if (!isInsideChatHistory(c) && !c.querySelector('user-query, model-response')) {
        return c;
      }
    }
    const base = getInputAreaRoot(editor);
    if (base && !isInsideChatHistory(base)) return base;
    return document.body;
  }

  function queryNonHistoryDeep(selector, root = document) {
    const out = [];
    const visit = (node) => {
      if (!node) return;
      if (node.nodeType === Node.ELEMENT_NODE && isInsideChatHistory(node)) return;
      if (node.querySelectorAll) {
        for (const el of node.querySelectorAll(selector)) {
          if (!isInsideChatHistory(el)) out.push(el);
        }
        for (const el of node.querySelectorAll('*')) {
          if (el.shadowRoot && !isInsideChatHistory(el)) visit(el.shadowRoot);
        }
      }
    };
    visit(root);
    return out;
  }

  function isVisibleEl(el) {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function collectComposerText(editor) {
    const roots = [getComposerRoot(editor), getInputAreaRoot(editor)];
    // Also include any non-history uploader/preview containers anywhere in the bottom composer region
    for (const el of queryNonHistoryDeep('uploader-file-preview, uploader-file-preview-container, [class*="file-preview"], [class*="attachment-preview"]')) {
      roots.push(el);
    }
    const parts = [];
    const seen = new Set();
    const walk = (node) => {
      if (!node || seen.has(node)) return;
      seen.add(node);
      if (node.nodeType === Node.ELEMENT_NODE) {
        if (isInsideChatHistory(node)) return;
        for (const attr of ['aria-label', 'title', 'alt', 'data-tooltip', 'data-filename']) {
          const v = node.getAttribute && node.getAttribute(attr);
          if (v) parts.push(v);
        }
        if (node.shadowRoot) walk(node.shadowRoot);
      }
      if (node.innerText) parts.push(node.innerText);
      else if (node.textContent && node.nodeType === Node.DOCUMENT_FRAGMENT_NODE) parts.push(node.textContent);
      if (node.children) {
        for (const ch of node.children) walk(ch);
      }
    };
    for (const r of roots) walk(r);
    return parts.join('\n').toLowerCase();
  }

  function isSingleAttachmentVisible(att, combinedText) {
    const full = (att.name || '').toLowerCase();
    if (full && combinedText.includes(full)) return true;
    const dotIdx = full.lastIndexOf('.');
    const stem = dotIdx > 0 ? full.slice(0, dotIdx) : full;
    const ext = dotIdx > 0 ? full.slice(dotIdx) : '';
    const head5 = stem.slice(0, Math.min(5, stem.length));
    const tail4 = stem.slice(-Math.min(4, stem.length));
    if (head5 && combinedText.includes(head5)) {
      if (!tail4 || combinedText.includes(tail4)) return true;
      if (ext && combinedText.includes(ext)) return true;
      if (combinedText.includes('...') || combinedText.includes('…')) return true;
    }
    if (stem.length >= 8) {
      const mid = stem.slice(2, Math.min(stem.length - 1, 9));
      if (mid.length >= 5 && combinedText.includes(mid)) return true;
    }
    return false;
  }

  function countAttachmentChips(editor) {
    // Search outside chat history (`infinite-scroller` / `user-query` / `model-response`)
    // so historical turns NEVER pollute counts, while composer preview trays outside `input-area-v2` ARE caught.
    const root = getComposerRoot(editor);
    const searchRoots = root && root !== document.body ? [root, document] : [document];

    // 1. Most reliable: individual remove/cancel buttons on attachment chips outside chat history
    const removeBtnSet = new Set();
    const removeSelectors = [
      'uploader-file-preview button',
      'uploader-file-preview-container button',
      'file-preview-chip button',
      '[class*="file-preview"] button',
      '[class*="attachment-preview"] button',
      'input-container button[aria-label*="移除" i]',
      'input-container button[aria-label*="删除" i]',
      'input-container button[aria-label*="取消" i]',
      'input-container button[aria-label*="remove" i]',
      'input-container button[aria-label*="delete" i]',
      'input-container button[aria-label*="cancel" i]',
      'input-area-v2 button[aria-label*="移除" i]',
      'input-area-v2 button[aria-label*="删除" i]',
      'input-area-v2 button[aria-label*="remove" i]',
      'input-area-v2 button[aria-label*="cancel" i]',
    ];
    for (const sel of removeSelectors) {
      for (const btn of queryNonHistoryDeep(sel, document)) {
        if (isVisibleEl(btn)) removeBtnSet.add(btn);
      }
    }
    // Also count visible close/cancel icon buttons inside composerRoot
    if (root && root !== document.body) {
      for (const icon of queryNonHistoryDeep('mat-icon, span.google-symbols', root)) {
        const t = (icon.textContent || '').trim().toLowerCase();
        if (t === 'close' || t === 'cancel') {
          const btn = icon.closest('button');
          if (btn && isVisibleEl(btn)) removeBtnSet.add(btn);
        }
      }
    }
    let maxCount = removeBtnSet.size;

    // 2. Individual preview card elements outside chat history
    const itemSelectors = [
      'uploader-file-preview',
      'uploader-file-preview-container',
      'file-preview-chip',
      '[data-test-id*="file-preview"]',
      '[class*="file-preview-item"]',
      '[class*="preview-card"]',
      '[class*="attachment-chip"]',
      '[class*="file-chip"]',
    ];
    for (const sel of itemSelectors) {
      const visible = queryNonHistoryDeep(sel, document).filter(isVisibleEl);
      if (visible.length > maxCount) maxCount = visible.length;
    }
    return maxCount;
  }

  function hasAttachmentMounted(attachments, editor, baseChips, allowSpinner = true) {
    const expectedCount = (attachments && attachments.length) || 0;
    if (expectedCount === 0) return true;
    const currentChips = countAttachmentChips(editor);
    if (currentChips >= baseChips + expectedCount) return true;
    if (allowSpinner) {
      const spinners = queryNonHistoryDeep(
        'uploader-file-preview mat-progress-spinner, input-container mat-progress-spinner, .file-upload-progress, [aria-label*="Uploading"], [aria-label*="上传中"]',
        document
      );
      if (spinners.some(isVisibleEl)) {
        return true;
      }
    }
    const combinedText = collectComposerText(editor);
    return attachments.every((att) => isSingleAttachmentVisible(att, combinedText));
  }

  async function waitForAttachmentMounted(attachments, editor, baseChips, waitMs = 2000) {
    const start = Date.now();
    while (Date.now() - start < waitMs) {
      if (hasAttachmentMounted(attachments, editor, baseChips)) return true;
      await sleep(200);
    }
    return false;
  }

  async function attachFiles(attachments, editor) {
    if (!attachments || attachments.length === 0) return;

    // If retry runs on a tab that already has ALL exact target attachment cards mounted, avoid duplicating them
    const baseChips = countAttachmentChips(editor);
    if (hasAttachmentMounted(attachments, editor, baseChips + 999, false)) {
      await sleep(300);
      return;
    }

    const dt = new DataTransfer();
    for (const att of attachments) {
      dt.items.add(base64ToFile(att));
    }

    let attached = false;

    // Strategy 1: Paste directly onto editor
    if (editor) {
      editor.focus();
      try {
        editor.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt }));
        attached = await waitForAttachmentMounted(attachments, editor, baseChips, 1600);
      } catch (err) {
        console.warn('[Bridge] paste upload fallback:', err);
      }
    }

    // Check if Strategy 1 partially attached some files (e.g. Gemini paste only ingested files[0])
    const afterPasteChips = countAttachmentChips(editor);
    const partialAfterPaste = !attached && afterPasteChips > baseChips && attachments.length > 1;

    // Strategy 2: Drag-and-drop onto input-area-v2 / dropzone (skip if Strategy 1 already partially mounted)
    if (!attached && !partialAfterPaste && editor) {
      const dropTargets = [
        getInputAreaRoot(editor),
        document.querySelector('xap-dropzone, [xapdropzone], input-container'),
      ].filter((el, idx, arr) => el && arr.indexOf(el) === idx);
      for (const target of dropTargets) {
        try {
          for (const evtName of ['dragenter', 'dragover', 'drop']) {
            target.dispatchEvent(new DragEvent(evtName, { bubbles: true, cancelable: true, dataTransfer: dt }));
          }
          attached = await waitForAttachmentMounted(attachments, editor, baseChips, 1600);
          if (attached) break;
        } catch (err) {
          console.warn('[Bridge] drop upload fallback:', err);
        }
      }
    }

    // Strategy 3: Hidden or dynamic <input type="file">
    if (!attached && !partialAfterPaste) {
      const fileInput = queryFileInputDeep(document);
      if (fileInput) {
        try {
          fileInput.files = dt.files;
          fileInput.dispatchEvent(new Event('input', { bubbles: true }));
          fileInput.dispatchEvent(new Event('change', { bubbles: true }));
          attached = await waitForAttachmentMounted(attachments, editor, baseChips, 2200);
        } catch (err) {
          console.warn('[Bridge] fileInput upload fallback:', err);
        }
      }
    }

    // Strategy 4: Multi-file per-item paste/drop fallback (handles builds where paste only takes files[0])
    if (!attached && attachments.length > 1 && editor) {
      const target = getInputAreaRoot(editor);
      for (let i = 0; i < attachments.length; i++) {
        const att = attachments[i];
        const combinedText = collectComposerText(editor);
        if (isSingleAttachmentVisible(att, combinedText)) {
          continue;
        }
        if (partialAfterPaste && i === 0 && countAttachmentChips(editor) > baseChips) {
          continue;
        }
        const singleDt = new DataTransfer();
        singleDt.items.add(base64ToFile(att));
        const curChips = countAttachmentChips(editor);
        try {
          editor.focus();
          editor.dispatchEvent(new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: singleDt }));
          const okOne = await waitForAttachmentMounted([att], editor, curChips, 1200);
          if (!okOne) {
            for (const evtName of ['dragenter', 'dragover', 'drop']) {
              target.dispatchEvent(new DragEvent(evtName, { bubbles: true, cancelable: true, dataTransfer: singleDt }));
            }
            await waitForAttachmentMounted([att], editor, curChips, 1400);
          }
        } catch (err) {
          console.warn('[Bridge] per-file upload fallback:', err);
        }
        await sleep(300);
      }
      attached = await waitForAttachmentMounted(attachments, editor, baseChips, 1800);
    }

    if (!attached) {
      const root = getComposerRoot(editor);
      const rootTag = root ? root.tagName.toLowerCase() : 'none';
      const diagText = collectComposerText(editor).replace(/\s+/g, ' ').slice(0, 140);
      const previews = queryNonHistoryDeep('uploader-file-preview, [class*="file-preview"], [class*="preview"]', document)
        .filter(isVisibleEl)
        .slice(0, 4)
        .map((e) => `${e.tagName.toLowerCase()}.${String(e.className || '').slice(0, 24)}`)
        .join(',');
      throw {
        event: 'attachment_failed',
        detail: `附件 (${attachments.map((a) => a.name).join(', ')}) 未能在 Gemini 输入区挂载成功，已中止发信防误判。(chips=${countAttachmentChips(editor)}/${baseChips}, root=${rootTag}, previews=[${previews}], text="${diagText}")`,
      };
    }

    // Wait for upload progress spinners to finish (pierces Shadow DOM & outside-input-area trays)
    await sleep(700);
    await waitForAttachmentUploadsSettled(30000);
    await sleep(500);
  }

  async function setPromptText(editor, prompt) {
    const liveEditor = (editor && editor.isConnected ? editor : findEditor()) || editor;
    liveEditor.focus();
    if (liveEditor.tagName.toLowerCase() === 'textarea') {
      liveEditor.value = prompt;
      liveEditor.dispatchEvent(new Event('input', { bubbles: true }));
      liveEditor.dispatchEvent(new Event('change', { bubbles: true }));
      return;
    }

    // Clear existing editor contents cleanly
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(liveEditor);
    sel.removeAllRanges();
    sel.addRange(range);
    document.execCommand('delete', false, null);
    await sleep(60);

    // Strategy 1 (preferred for brand-new /app Quill editor): native insertText triggers Quill delta & Angular Send button
    const normalized = prompt.replace(/\r\n/g, '\n');
    let inserted = false;
    try {
      liveEditor.focus();
      inserted = document.execCommand('insertText', false, normalized);
    } catch {
      inserted = false;
    }

    // Strategy 2 fallback: explicit <p> blocks + input/change events
    const curLen = (liveEditor.innerText || '').trim().length;
    if (!inserted || curLen < Math.min(normalized.trim().length, 16)) {
      liveEditor.textContent = '';
      liveEditor.classList.remove('ql-blank');
      const lines = normalized.split('\n');
      const frag = document.createDocumentFragment();
      for (const line of lines) {
        const p = document.createElement('p');
        if (line.length === 0) {
          p.appendChild(document.createElement('br'));
        } else {
          p.textContent = line;
        }
        frag.appendChild(p);
      }
      liveEditor.appendChild(frag);
      liveEditor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertFromPaste', data: normalized }));
      liveEditor.dispatchEvent(new Event('change', { bubbles: true }));
    }
    await sleep(350);
  }

  async function waitForAttachmentUploadsSettled(maxWaitMs = 30000) {
    const start = Date.now();
    const spinnerSelector = [
      'mat-progress-spinner',
      'mat-spinner',
      'mat-progress-bar',
      '[role="progressbar"]',
      '.mdc-circular-progress',
      '.upload-progress',
      '.file-upload-progress',
      '.uploading',
      '[aria-busy="true"]',
      '[aria-label*="Uploading" i]',
      '[aria-label*="上传中"]',
      'uploader-file-preview .loading',
    ].join(', ');
    while (Date.now() - start < maxWaitMs) {
      const spinners = queryNonHistoryDeep(spinnerSelector, document);
      let activeSpinner = false;
      for (const sp of spinners) {
        if (isVisibleEl(sp)) {
          activeSpinner = true;
          break;
        }
      }
      if (!activeSpinner) return;
      await sleep(400);
    }
  }

  function dispatchRealisticClick(el) {
    if (!el || !el.isConnected) return;
    const rect = el.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const common = {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: window,
      clientX: cx,
      clientY: cy,
      button: 0,
      buttons: 1,
    };
    try {
      el.focus({ preventScroll: true });
    } catch {}
    for (const evType of ['pointerover', 'pointerenter', 'mouseover', 'pointerdown', 'mousedown']) {
      try {
        el.dispatchEvent(new PointerEvent(evType, { ...common, pointerId: 1, pointerType: 'mouse', isPrimary: true }));
      } catch {
        try {
          el.dispatchEvent(new MouseEvent(evType, common));
        } catch {}
      }
    }
    for (const evType of ['pointerup', 'mouseup']) {
      try {
        el.dispatchEvent(new PointerEvent(evType, { ...common, buttons: 0, pointerId: 1, pointerType: 'mouse', isPrimary: true }));
      } catch {
        try {
          el.dispatchEvent(new MouseEvent(evType, { ...common, buttons: 0 }));
        } catch {}
      }
    }
    el.click();
  }

  async function clickSend(editor, prevRespCount = 0, prevUserCount = 0, hasAttachments = false) {
    await waitForAttachmentUploadsSettled(30000);
    if (prevRespCount === 0 && hasAttachments) {
      // Brand-new /app session with attachments needs extra hydration/upload settle time
      await sleep(1200);
    }
    const maxAttempts = hasAttachments ? 12 : 8;
    const prevPath = window.location.pathname;
    let lastDiag = '';
    let wokenPrevTabId = null;

    const isBtnDisabled = (b) =>
      !b ||
      Boolean(b.disabled) ||
      b.getAttribute('aria-disabled') === 'true' ||
      b.classList.contains('mat-mdc-button-disabled');

    const didSendSucceed = () => {
      const afterEd = findEditor();
      const textLen = afterEd && afterEd.isConnected ? (afterEd.innerText || afterEd.value || '').trim().length : 0;
      const respCount = getResponseContainers().length;
      const userCount = getUserQueryCount();
      const navigatedToChat = prevPath === '/app' && window.location.pathname.startsWith('/app/');
      return {
        ok: textLen === 0 || isGenerating() || respCount > prevRespCount || userCount > prevUserCount || navigatedToChat,
        textLen,
        respCount,
        userCount,
      };
    };

    try {
      let prevBtnDisabled = false;
      for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
        const pre = didSendSucceed();
        if (pre.ok) return true;

        // If tab is hidden/throttled in background and first attempt didn't trigger send, wake tab inside Edge without stealing OS window focus
        if (attempt === 1 && document.hidden && wokenPrevTabId === null) {
          try {
            const w = await chrome.runtime.sendMessage({ type: 'WAKE_TAB' });
            if (w && w.ok && typeof w.prevActiveTabId === 'number') {
              wokenPrevTabId = w.prevActiveTabId;
            }
            await sleep(800);
          } catch {}
        }

        const curEd = findEditor() || editor;
        if (attempt > 0) {
          await waitForAttachmentUploadsSettled(8000);
          if (prevBtnDisabled || attempt >= 3) {
            try {
              if (curEd && curEd.isConnected) {
                curEd.focus();
                // Nudge Quill/Angular dirty state by inserting & removing a trailing space + firing InputEvent
                const sel = window.getSelection();
                const r = document.createRange();
                r.selectNodeContents(curEd);
                r.collapse(false);
                sel.removeAllRanges();
                sel.addRange(r);
                document.execCommand('insertText', false, ' ');
                document.execCommand('delete', false, null);
                curEd.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: '' }));
                curEd.dispatchEvent(new Event('change', { bubbles: true }));
              }
            } catch {}
          }
        }
        const start = Date.now();
        let clicked = false;
        let btnSeen = null;
        while (Date.now() - start < 10000) {
          const btn = findSendButton(curEd);
          btnSeen = btn;
          if (btn && !isBtnDisabled(btn)) {
            dispatchRealisticClick(btn);
            if (attempt >= 2) {
              const inner = btn.querySelector('.mat-mdc-button-touch-target, mat-icon, span.google-symbols');
              if (inner && inner !== btn) {
                dispatchRealisticClick(inner);
              }
            }
            clicked = true;
            break;
          }
          await sleep(250);
        }
        prevBtnDisabled = isBtnDisabled(btnSeen);
        if (attempt >= 2) {
          // Fallback: execute send directly in page MAIN world (inside Angular/Quill JS realm)
          try {
            await chrome.runtime.sendMessage({ type: 'MAIN_WORLD_SEND' });
          } catch {}
        }
        if ((!clicked || attempt >= 2) && curEd && curEd.isConnected) {
          curEd.focus();
          const useCtrl = attempt % 2 === 1;
          for (const evtType of ['keydown', 'keypress', 'keyup']) {
            curEd.dispatchEvent(
              new KeyboardEvent(evtType, {
                key: 'Enter',
                code: 'Enter',
                keyCode: 13,
                which: 13,
                ctrlKey: useCtrl,
                bubbles: true,
                cancelable: true,
              })
            );
          }
        }
        await sleep(attempt >= 3 ? 2000 : 1400);
        const post = didSendSucceed();
        const btnInfo = btnSeen ? `${btnSeen.getAttribute('aria-label') || ''}|${(btnSeen.className || '').toString().slice(0, 32)}` : 'none';
        lastDiag = `attempt=${attempt + 1}/${maxAttempts}, hidden=${document.hidden}, clicked=${clicked}, btn=${btnInfo}, disabled=${btnSeen ? isBtnDisabled(btnSeen) : 'none'}, textLen=${post.textLen}, users=${post.userCount}/${prevUserCount}`;
        if (post.ok) {
          return true;
        }
        // Attachments may still be finalizing on a brand-new chat; retry send after settle
        await sleep(hasAttachments ? 2000 : 1400);
      }
    } finally {
      if (wokenPrevTabId !== null) {
        chrome.runtime.sendMessage({ type: 'RESTORE_TAB', tabId: wokenPrevTabId }).catch(() => {});
      }
    }
    const finalCheck = didSendSucceed();
    if (!finalCheck.ok) {
      let scopeBtns = '';
      try {
        const finalEd = findEditor();
        const sc = (finalEd && finalEd.closest('input-area-v2, .input-area-container, form')) || document;
        scopeBtns = Array.from(sc.querySelectorAll('button'))
          .filter((b) => isVisibleEl(b))
          .slice(0, 8)
          .map((b) => `${b.getAttribute('aria-label') || b.innerText.trim().slice(0, 12)}[${b.disabled || b.getAttribute('aria-disabled') === 'true' ? 'dis' : 'ok'}]`)
          .join(';');
      } catch {}
      throw { event: 'dom_error', detail: `多次点击发送失败，文本仍滞留在输入框 (${lastDiag} | btns=${scopeBtns})` };
    }
    return true;
  }

  async function waitForResponseComplete(prevCount, prevLastEl) {
    const maxWaitMs = 8 * 60 * 1000;
    const start = Date.now();
    let targetEl = null;
    let firstNodeDeadline = start + 180000;

    while (Date.now() < firstNodeDeadline) {
      const blocker = detectBlockers();
      if (blocker) throw blocker;
      if (isGenerating()) {
        firstNodeDeadline = Math.max(firstNodeDeadline, Date.now() + 60000);
      }
      const list = getResponseContainers();
      const candidate = list[list.length - 1];
      if (candidate && (list.length > prevCount || candidate !== prevLastEl)) {
        targetEl = candidate;
        break;
      }
      await sleep(400);
    }

    if (!targetEl) {
      throw { event: 'dom_error', detail: '发送后超时仍未检测到新的模型回复节点（请确认页面是否卡住）。' };
    }

    let lastText = '';
    let stableSince = 0;
    let lastBeat = Date.now();

    while (Date.now() - start < maxWaitMs) {
      const blocker = detectBlockers();
      if (blocker) throw blocker;

      if (Date.now() - lastBeat >= 15000) {
        lastBeat = Date.now();
        chrome.runtime.sendMessage({ type: 'JOB_HEARTBEAT' }).catch(() => {});
      }

      const list = getResponseContainers();
      targetEl = list[list.length - 1] || targetEl;
      const currentText = extractResponseMarkdown(targetEl);
      const generating = isGenerating();

      if (!generating && currentText.length > 0) {
        if (currentText === lastText) {
          if (!stableSince) stableSince = Date.now();
          const hasEnd = currentText.includes('[[[BRIDGE_END]]]') || currentText.includes('<!-- BRIDGE_END -->');
          const requiredStableMs = hasEnd ? 1400 : 2400;
          if (Date.now() - stableSince >= requiredStableMs) {
            return currentText;
          }
        } else {
          lastText = currentText;
          stableSince = 0;
        }
      } else {
        lastText = currentText;
        stableSince = 0;
      }
      await sleep(400);
    }

    throw { event: 'dom_error', detail: '等待网页端 Gemini 生成完成超时（>8分钟）。' };
  }

  async function runSingleTurn(prompt, attachments) {
    const blocker = detectBlockers();
    if (blocker) throw blocker;

    const editor = await waitForEditor(15000);
    if (!editor) {
      throw { event: 'dom_error', detail: '未在当前页面找到 Gemini 输入框，请确认已打开对话页。' };
    }

    const existing = getResponseContainers();
    const prevCount = existing.length;
    const prevLastEl = existing[existing.length - 1] || null;
    const prevUserCount = getUserQueryCount();
    const hasAtts = Array.isArray(attachments) && attachments.length > 0;
    await attachFiles(attachments, editor);
    const liveEditor = (await waitForEditor(8000)) || editor;
    await setPromptText(liveEditor, prompt);
    await clickSend(liveEditor, prevCount, prevUserCount, hasAtts);
    return waitForResponseComplete(prevCount, prevLastEl);
  }

  function ensureCollapseStyles() {
    if (document.getElementById('gemini-bridge-collapse-css')) return;
    const style = document.createElement('style');
    style.id = 'gemini-bridge-collapse-css';
    style.textContent = [
      '.gb-compact-code { max-height: 42px !important; overflow: hidden !important; position: relative !important; cursor: pointer !important; opacity: 0.78; border: 1px dashed rgba(56,189,248,0.45) !important; border-radius: 8px !important; }',
      '.gb-compact-code::after { content: "点击展开完整代码块 ▾"; position: absolute; right: 12px; top: 10px; padding: 2px 8px; border-radius: 999px; background: rgba(15,23,42,0.92); color: #38bdf8; font: 12px/1.2 system-ui,sans-serif; pointer-events: none; }',
    ].join('\n');
    (document.head || document.documentElement).appendChild(style);
  }

  function collapseLongCodeBlocks(container) {
    // Pure CSS max-height fold AFTER generation finishes — NEVER mutates Angular component children or uses display:none!
    if (!container || isGenerating()) return;
    ensureCollapseStyles();
    requestAnimationFrame(() => {
      const candidates = container.querySelectorAll('code-block, .code-block, pre');
      for (const blk of candidates) {
        if (blk.dataset.bridgeFoldBound === '1') continue;
        const tag = blk.tagName.toLowerCase();
        if (tag === 'pre' && blk.closest('code-block, .code-block')) continue;
        if (blk.classList.contains('code-block') && blk.closest('code-block')) continue;

        const codeEl = blk.querySelector('pre code, pre') || blk;
        const text = (codeEl.textContent || '').trim();
        const lineCount = text ? text.split('\n').length : 0;
        if (lineCount < 25) continue;

        blk.dataset.bridgeFoldBound = '1';
        blk.classList.add('gb-compact-code');
        blk.addEventListener('click', () => {
          blk.classList.toggle('gb-compact-code');
        });
      }
    });
  }

  function collapseAllResponses(force = false) {
    if (!boundState || isGenerating()) return;
    const list = getResponseContainers();
    const last = list.length ? list[list.length - 1] : null;
    const lastLen = last ? (last.textContent || '').length : 0;
    const sig = `${list.length}:${lastLen}`;
    if (!force && sig === lastCollapseSig) return;
    lastCollapseSig = sig;
    for (const c of list) {
      collapseLongCodeBlocks(c);
    }
  }

  async function executeJob(job) {
    if (busy) {
      return { ok: false, busy: true, handled: false, error: 'Tab is already executing a job' };
    }
    busy = true;
    renderPill('RUNNING', job.new_chat ? '换窗续跑中...' : `发送作业 ${job.job_id}...`);

    try {
      let replyMarkdown = await runSingleTurn(job.prompt, job.attachments || []);
      let isContinuation = false;
      const maxSteps = 8;
      let settled = false;

      for (let step = 0; step < maxSteps; step += 1) {
        const currentSig = computeReplySig(replyMarkdown);
        const prevSig = lastSubmittedReplySig || loadLastSubmittedReplySig();
        if (!isContinuation && currentSig && prevSig && currentSig === prevSig) {
          throw {
            event: 'dom_error',
            detail: '检测到页面最新回复与上一轮已提交回复完全一致，已拦截旧回复防污染。',
          };
        }
        const list = getResponseContainers();
        if (list.length) collapseLongCodeBlocks(list[list.length - 1]);
        renderPill('SYNCING', `回传回复 (${replyMarkdown.length} chars)...`);
        const res = await chrome.runtime.sendMessage({
          type: 'JOB_REPLY',
          jobId: job.job_id,
          replyMarkdown,
          isContinuation,
        });
        if (res && res.ok) {
          rememberSubmittedReply(replyMarkdown);
        }
        if (res && res.action === 'continue' && res.prompt) {
          if (step >= maxSteps - 1) {
            throw {
              event: 'dom_error',
              detail: `自动续传达到扩展端上限 (${maxSteps}) 仍未闭合协议块。`,
            };
          }
          renderPill('CONTINUING', '检测到截断，自动续接...');
          isContinuation = true;
          replyMarkdown = await runSingleTurn(res.prompt, []);
          continue;
        }
        if (res && !res.ok && res.error) {
          throw { event: 'dom_error', detail: `回传守护进程失败: ${res.error}` };
        }
        settled = true;
        break;
      }
      if (!settled) {
        throw { event: 'dom_error', detail: '续传循环未能正常收口，已中止并释放任务。' };
      }
      renderPill('BOUND', '等待下一轮指令');
      return { ok: true };
    } catch (err) {
      const event = (err && err.event) || 'dom_error';
      const detail = (err && (err.detail || err.message)) || String(err);
      renderPill('PAUSED', detail);
      await chrome.runtime.sendMessage({ type: 'JOB_ERROR', event, detail });
      return { ok: false, handled: true, error: detail };
    } finally {
      busy = false;
    }
  }

  function grabLatestReply() {
    const list = getResponseContainers();
    if (!list.length) {
      return { ok: false, error: '当前页面没有检测到模型回复' };
    }
    const last = list[list.length - 1];
    const md = extractResponseMarkdown(last);
    if (!md) {
      return { ok: false, error: '最新模型回复为空' };
    }
    collapseLongCodeBlocks(last);
    return { ok: true, replyMarkdown: md };
  }

  // ── Subtle floating status pill on bound Gemini tab ───────────────────────

  function removeAllPillsExcept(keepEl = null) {
    const all = document.querySelectorAll('#gemini-bridge-v2-pill, [data-gemini-bridge-pill="1"]');
    for (const node of all) {
      if (node !== keepEl && node.parentNode) {
        node.parentNode.removeChild(node);
      }
    }
  }

  function ensurePill() {
    if (pillEl && document.body.contains(pillEl)) {
      removeAllPillsExcept(pillEl);
      return pillEl;
    }
    removeAllPillsExcept(null);
    pillEl = document.createElement('div');
    pillEl.id = 'gemini-bridge-v2-pill';
    pillEl.dataset.geminiBridgePill = '1';
    pillEl.style.cssText = [
      'position:fixed',
      'right:16px',
      'bottom:16px',
      'z-index:999999',
      'display:none',
      'align-items:center',
      'gap:8px',
      'max-width:min(420px, calc(100vw - 32px))',
      'padding:6px 12px',
      'border-radius:999px',
      'background:rgba(15,23,42,0.92)',
      'color:#e2e8f0',
      'border:1px solid rgba(56,189,248,0.45)',
      'font:12px/1.2 system-ui,-apple-system,sans-serif',
      'box-shadow:0 6px 20px rgba(0,0,0,0.35)',
      'backdrop-filter:blur(6px)',
    ].join(';');

    const dot = document.createElement('span');
    dot.dataset.role = 'dot';
    dot.style.cssText = 'width:8px;height:8px;flex:0 0 8px;border-radius:50%;background:#10b981;display:inline-block;';

    const label = document.createElement('span');
    label.dataset.role = 'label';
    label.textContent = 'Bridge 就绪';
    label.style.cssText = 'flex:1 1 auto;min-width:0;max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';

    const grabBtn = document.createElement('button');
    grabBtn.textContent = '采单';
    grabBtn.title = '抓取当前页最新一条模型回复并派发给本地 AGY/DSH';
    grabBtn.style.cssText = [
      'margin-left:2px',
      'padding:2px 8px',
      'border-radius:999px',
      'border:none',
      'background:#2563eb',
      'color:#fff',
      'font-size:11px',
      'cursor:pointer',
    ].join(';');
    grabBtn.addEventListener('click', async () => {
      try {
        const grabbed = grabLatestReply();
        if (!grabbed.ok) {
          renderPill('PAUSED', grabbed.error);
          return;
        }
        renderPill('SYNCING', '正在派发最新回复...');
        const res = await chrome.runtime.sendMessage({
          type: 'JOB_REPLY',
          jobId: `manual-${Date.now()}`,
          replyMarkdown: grabbed.replyMarkdown,
          manualGrab: true,
        });
        if (res && res.ok) {
          rememberSubmittedReply(grabbed.replyMarkdown);
        }
        renderPill(res && res.ok ? 'BOUND' : 'PAUSED', (res && res.action) || (res && res.error) || '已采单');
      } catch (err) {
        renderPill('PAUSED', `采单失败: ${err.message || err}`);
      }
    });

    const stopBtn = document.createElement('button');
    stopBtn.textContent = '急停';
    stopBtn.style.cssText = [
      'padding:2px 8px',
      'border-radius:999px',
      'border:none',
      'background:#ef4444',
      'color:#fff',
      'font-size:11px',
      'cursor:pointer',
    ].join(';');
    stopBtn.addEventListener('click', async () => {
      await chrome.runtime.sendMessage({ type: 'CONTENT_EMERGENCY_STOP' });
      renderPill('STOPPED', '已触发急停');
    });

    pillEl.append(dot, label, grabBtn, stopBtn);
    document.body.appendChild(pillEl);
    return pillEl;
  }

  function localizePillText(raw) {
    const map = {
      git_push: '推送远程代码',
      git_force_reset: '强制重置Git',
      recursive_delete: '批量删除文件',
      remote_pipe_exec: '远程脚本执行',
      sensitive_env_or_key: '涉及.env/密钥',
      system_dir_mutation: '修改系统目录',
      max_rounds_reached: '已达轮次上限',
      PAUSED_HUMAN: '等待人工拍板',
      STOPPED: '已急停',
    };
    let s = String(raw || '');
    for (const [k, v] of Object.entries(map)) {
      s = s.replaceAll(k, v);
    }
    return s;
  }

  function renderPill(state, text) {
    requestAnimationFrame(() => {
      const el = ensurePill();
      el.style.display = boundState ? 'flex' : 'none';
      const dot = el.querySelector('[data-role="dot"]');
      const label = el.querySelector('[data-role="label"]');
      const colors = {
        BOUND: '#10b981',
        RUNNING: '#3b82f6',
        SYNCING: '#06b6d4',
        CONTINUING: '#8b5cf6',
        PAUSED: '#f59e0b',
        STOPPED: '#ef4444',
      };
      if (dot) dot.style.background = colors[state] || '#94a3b8';
      const cleanText = localizePillText(text);
      if (label) {
        label.textContent = `Bridge · ${cleanText}`;
        label.title = `Bridge · ${cleanText}`;
      }
    });
  }

  const onRuntimeMessage = (message, _sender, sendResponse) => {
    if (stopped) return false;
    if (message && message.type === 'BRIDGE_PING') {
      sendResponse({ ok: true, busy, version: BRIDGE_VER });
      return false;
    }
    if (message && message.type === 'GRAB_LATEST_REPLY') {
      sendResponse(grabLatestReply());
      return false;
    }
    if (message && message.type === 'EXECUTE_JOB') {
      if (busy) {
        sendResponse({ ok: false, busy: true, handled: false, error: 'Tab is already executing a job' });
        return false;
      }
      // Fire-and-ack immediately so MV3 Service Worker 30s idle never drops the channel
      sendResponse({ ok: true, accepted: true });
      executeJob(message.job).catch(() => {});
      return false;
    }
    return false;
  };

  chrome.runtime.onMessage.addListener(onRuntimeMessage);

  window.__GEMINI_BRIDGE_V2_CLEANUP__ = () => {
    stopped = true;
    try {
      chrome.runtime.onMessage.removeListener(onRuntimeMessage);
    } catch {
      // Ignore
    }
    removeAllPillsExcept(null);
    pillEl = null;
  };

  async function tickLoop() {
    while (!stopped) {
      if (!busy) {
        try {
          const resp = await chrome.runtime.sendMessage({ type: 'CONTENT_POLL_TICK' });
          if (resp && resp.ok) {
            boundState = Boolean(resp.isBound);
            const st = resp.daemonStatus && resp.daemonStatus.status;
            if (boundState) {
              collapseAllResponses();
              if (!resp.enabled) {
                renderPill('PAUSED', '已关闭自动中继');
              } else if (st === 'PAUSED_HUMAN' || st === 'STOPPED') {
                const pr = (resp.daemonStatus && resp.daemonStatus.pause_reason) || st;
                renderPill('PAUSED', pr);
                // Auto-collect if user manually clicked Send after a send-click timeout and Gemini finished with BRIDGE_END
                if (st === 'PAUSED_HUMAN' && String(pr).includes('多次点击发送失败')) {
                  if (isGenerating()) {
                    renderPill('RUNNING', '检测到人工已发送，生成完毕将自动采单...');
                  } else {
                    const grabbed = grabLatestReply();
                    if (
                      grabbed.ok &&
                      (grabbed.replyMarkdown.includes('[[[BRIDGE_END]]]') || grabbed.replyMarkdown.includes('<!-- BRIDGE_END -->'))
                    ) {
                      const replySig = computeReplySig(grabbed.replyMarkdown);
                      const prevSubmittedSig = lastSubmittedReplySig || loadLastSubmittedReplySig();
                      if (replySig && replySig !== prevSubmittedSig && replySig !== lastAutoRecoveredSig) {
                        lastAutoRecoveredSig = replySig;
                        renderPill('SYNCING', '检测到人工补发完成，自动采单...');
                        const recoverRes = await chrome.runtime.sendMessage({
                          type: 'JOB_REPLY',
                          jobId: `manual-recover-${Date.now()}`,
                          replyMarkdown: grabbed.replyMarkdown,
                          isContinuation: false,
                          manualGrab: true,
                        });
                        if (recoverRes && recoverRes.ok) {
                          rememberSubmittedReply(grabbed.replyMarkdown);
                        }
                      }
                    }
                  }
                }
              } else if (st === 'EXECUTING') {
                renderPill('RUNNING', '本地 AGY/DSH 执行中...');
              } else if (st === 'WAITING_WEB') {
                renderPill('RUNNING', '等待网页端...');
                // Self-healing watchdog: if extension reloaded mid-flight (so !busy) and Gemini already finished with BRIDGE_END, auto-collect!
                const activeJob = resp.daemonStatus && resp.daemonStatus.active_job;
                const dispatchedTs = (activeJob && activeJob.dispatched_ts) || 0;
                if (activeJob && activeJob.job_id && dispatchedTs && Date.now() / 1000 - dispatchedTs >= 12 && !isGenerating()) {
                  const grabbed = grabLatestReply();
                  if (
                    grabbed.ok &&
                    (grabbed.replyMarkdown.includes('[[[BRIDGE_END]]]') || grabbed.replyMarkdown.includes('<!-- BRIDGE_END -->'))
                  ) {
                    const replySig = computeReplySig(grabbed.replyMarkdown);
                    const prevSubmittedSig = lastSubmittedReplySig || loadLastSubmittedReplySig();
                    if (!replySig || replySig !== prevSubmittedSig) {
                      const sig = `${activeJob.job_id}:${replySig}`;
                      if (sig !== lastAutoRecoveredSig) {
                        lastAutoRecoveredSig = sig;
                        renderPill('SYNCING', '自愈补采回复中...');
                        const recoverRes = await chrome.runtime.sendMessage({
                          type: 'JOB_REPLY',
                          jobId: activeJob.job_id,
                          replyMarkdown: grabbed.replyMarkdown,
                          isContinuation: false,
                        });
                        if (recoverRes && recoverRes.ok) {
                          rememberSubmittedReply(grabbed.replyMarkdown);
                        }
                      }
                    }
                  }
                }
              } else {
                const ds = resp.daemonStatus;
                const rd = ds ? `${ds.current_round}/${ds.max_rounds}` : '0/5';
                const ctx = ds ? ` · ctx ${Math.round((ds.session_est_tokens || 0) / 1000)}k` : '';
                renderPill('BOUND', `在线 (${rd}${ctx})`);
              }
            } else {
              renderPill('BOUND', '');
            }
          }
        } catch {
          // Extension reloaded or SW temporarily unavailable
        }
      }
      await sleep(2500);
    }
  }

  tickLoop();
})();
