/**
 * Web Agent Browser Companion — MV3 Service Worker
 *
 * Opens a real adjacent browser tab next to the Web Agent UI tab, observes DOM
 * + viewport state, runs stateless planning steps against `/api/extension/step`,
 * executes batch actions via Chrome Debugger (with `chrome.scripting` fallback),
 * tracks popups/OAuth tabs, and coordinates pause/resume for CAPTCHAs & login.
 */

const EXTENSION_VERSION = chrome.runtime.getManifest().version;
const SESSION_STATE_KEY = 'webAgentSessionState';
const RESTRICTED_PROTOCOLS = ['chrome:', 'edge:', 'about:', 'devtools:', 'chrome-extension:', 'moz-extension:', 'view-source:'];
const RESTRICTED_HOSTS = ['chrome.google.com', 'chromewebstore.google.com', 'microsoftedge.microsoft.com'];

let activeRun = null;

function createIdleSummary() {
  return {
    active: false,
    paused: null,
    task: '',
    controllerTabId: null,
    activeTabId: null,
    url: '',
    model: '',
    step: 0,
  };
}

async function persistSessionSummary(summary) {
  try {
    if (chrome.storage && chrome.storage.session) {
      await chrome.storage.session.set({ [SESSION_STATE_KEY]: summary });
    }
  } catch (_err) {
    // Ignore storage quota or shutdown errors.
  }
}

function isRestrictedUrl(rawUrl) {
  const url = String(rawUrl || '').trim().toLowerCase();
  if (!url) return true;
  if (RESTRICTED_PROTOCOLS.some((p) => url.startsWith(p))) return true;
  try {
    const parsed = new URL(url);
    if (RESTRICTED_HOSTS.some((h) => parsed.hostname === h || parsed.hostname.endsWith(`.${h}`))) {
      return true;
    }
  } catch (_err) {
    return true;
  }
  return false;
}

function normalizeHttpUrl(rawUrl) {
  const candidate = String(rawUrl || '').trim();
  if (!candidate) return null;
  if (/^https?:\/\//i.test(candidate)) return candidate;
  if (/^[a-z0-9-]+(\.[a-z0-9-]+)+([/:?#].*)?$/i.test(candidate)) {
    return `https://${candidate}`;
  }
  return null;
}

function guessInitialUrlFromTask(taskText) {
  const text = String(taskText || '').trim();
  if (!text) return 'about:blank';

  const explicitUrlMatch = text.match(/https?:\/\/[^\s<>"')\]]+/i);
  if (explicitUrlMatch) {
    return explicitUrlMatch[0].replace(/[.,;!?]+$/, '');
  }

  // Strip email addresses (e.g. user@msrit.edu) so recipient domains are never treated as target websites.
  const textWithoutEmails = text.replace(/[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}/gi, ' ');
  const domainMatch = textWithoutEmails.match(/\b([a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|ai|edu|gov|in|co\.uk|de|app|dev))\b/i);
  if (domainMatch) {
    const host = domainMatch[1].toLowerCase();
    const withWww = host.split('.').length === 2 ? `www.${host}` : host;
    return `https://${withWww}/`;
  }

  return 'about:blank';
}

function sleep(ms, abortSignal = null) {
  return new Promise((resolve) => {
    if (abortSignal && abortSignal.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(() => {
      if (abortSignal) abortSignal.removeEventListener('abort', onAbort);
      resolve();
    }, Math.max(0, ms));
    function onAbort() {
      clearTimeout(timer);
      resolve();
    }
    if (abortSignal) {
      abortSignal.addEventListener('abort', onAbort, { once: true });
    }
  });
}

function emitToController(run, payload) {
  if (!run || !run.port) return;
  try {
    run.port.postMessage(payload);
  } catch (_err) {
    // Port may temporarily disconnect during page hiccup; cleared onDisconnect.
  }
}

function emitLog(run, message) {
  emitToController(run, { type: 'EXT_LOG', message: String(message || '') });
}

function emitStatus(run, extra = {}) {
  emitToController(run, Object.assign({
    type: 'EXT_STATUS',
    tabId: run.activeTabId,
    step: run.step,
  }, extra));
}

function emitModel(run, modelInfo) {
  if (!modelInfo || !modelInfo.model) return;
  run.currentModelLabel = `${modelInfo.provider_label || modelInfo.provider || 'AI'}: ${modelInfo.model}`;
  emitToController(run, Object.assign({ type: 'EXT_MODEL' }, modelInfo));
}

function withTimeout(promise, ms, label = 'operation') {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`${label} timed out after ${ms}ms`)), ms);
    Promise.resolve(promise).then(
      (val) => {
        clearTimeout(timer);
        resolve(val);
      },
      (err) => {
        clearTimeout(timer);
        reject(err);
      }
    );
  });
}

async function getTabSafe(tabId) {
  if (typeof tabId !== 'number') return null;
  try {
    return await chrome.tabs.get(tabId);
  } catch (_err) {
    return null;
  }
}

async function waitForTabReady(run, tabId, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (run.abortController.signal.aborted) return false;
    const tab = await getTabSafe(tabId);
    if (!tab) return false;
    if (tab.status === 'complete') {
      await sleep(50, run.abortController.signal);
      return true;
    }
    await sleep(75, run.abortController.signal);
  }
  return true;
}

async function ensureDebuggerAttached(run, tabId) {
  if (!run || run.abortController.signal.aborted) return false;
  if (run.attachedDebuggerTabs.has(tabId)) return true;

  const tab = await getTabSafe(tabId);
  if (!tab || isRestrictedUrl(tab.pendingUrl || tab.url)) {
    return false;
  }

  try {
    await withTimeout(chrome.debugger.attach({ tabId }, '1.3'), 3000, 'debugger.attach');
    run.attachedDebuggerTabs.add(tabId);
    return true;
  } catch (_err) {
    return false;
  }
}

async function detachDebuggerSafe(run, tabId) {
  if (!run) return;
  run.attachedDebuggerTabs.delete(tabId);
  try {
    await chrome.debugger.detach({ tabId });
  } catch (_err) {
    // Already detached or tab closed.
  }
}

async function detachAllDebuggers(run) {
  if (!run) return;
  const tabIds = Array.from(run.attachedDebuggerTabs);
  run.attachedDebuggerTabs.clear();
  for (const tabId of tabIds) {
    try {
      await chrome.debugger.detach({ tabId });
    } catch (_err) {
      // Ignore already detached tabs.
    }
  }
}

async function sendCdpCommand(run, tabId, method, params = {}, timeoutMs = 7000) {
  const attached = await ensureDebuggerAttached(run, tabId);
  if (!attached) {
    throw new Error('Debugger not attached');
  }
  try {
    return await withTimeout(
      chrome.debugger.sendCommand({ tabId }, method, params),
      timeoutMs,
      method
    );
  } catch (err) {
    const msg = String(err && err.message ? err.message : err);
    if (msg.includes('not attached') || msg.includes('Target closed')) {
      run.attachedDebuggerTabs.delete(tabId);
    }
    throw err;
  }
}

async function ensureInspectorInjected(tabId) {
  await withTimeout(
    chrome.scripting.executeScript({
      target: { tabId, allFrames: false },
      files: ['tab_inspector.js'],
    }),
    5000,
    'inject tab_inspector'
  );
}

async function callInspector(tabId, methodName, args = []) {
  const invoke = async () => withTimeout(
    chrome.scripting.executeScript({
      target: { tabId, allFrames: false },
      func: (fnName, fnArgs) => {
        const api = window.__webAgentExt;
        if (!api || typeof api[fnName] !== 'function') {
          return { __missingInspector: true };
        }
        return api[fnName](...(fnArgs || []));
      },
      args: [methodName, args],
    }),
    5000,
    `inspector.${methodName}`
  );

  let results = await invoke();
  let first = Array.isArray(results) && results.length > 0 && results[0] ? results[0].result : null;
  if (first && first.__missingInspector) {
    await ensureInspectorInjected(tabId);
    results = await invoke();
    first = Array.isArray(results) && results.length > 0 && results[0] ? results[0].result : null;
    if (first && first.__missingInspector) {
      return { ok: false, reason: 'inspector_missing' };
    }
  }
  return first;
}

async function captureTabState(run, tabId) {
  const tab = await getTabSafe(tabId);
  if (!tab) {
    throw new Error('Working tab is no longer available.');
  }

  const rawUrl = tab.url || tab.pendingUrl || 'about:blank';
  const restricted = isRestrictedUrl(rawUrl);

  let snapshot = {
    url: rawUrl,
    title: tab.title || '',
    readyState: tab.status || 'complete',
    restricted,
    scroll: { sx: 0, sy: 0, vw: 1280, vh: 800, pw: 1280, ph: 800 },
    dialogs: [],
    inputs: [],
    items: [],
    grid_summary: null,
    text_excerpt: restricted
      ? 'This tab is on a blank or browser-internal URL. Navigate to a public https:// website first.'
      : '',
  };

  if (!restricted) {
    try {
      const domSnap = await callInspector(tabId, 'collectSnapshot', [{ maxTextChars: 2400 }]);
      if (domSnap && typeof domSnap === 'object') {
        snapshot = Object.assign(snapshot, domSnap);
      }
    } catch (err) {
      snapshot.inspector_error = String(err && err.message ? err.message : err).slice(0, 160);
    }
  }

  let screenshotBase64 = '';
  let screenshotMime = 'image/jpeg';

  if (!restricted && !run.abortController.signal.aborted) {
    try {
      const shot = await sendCdpCommand(
        run,
        tabId,
        'Page.captureScreenshot',
        { format: 'jpeg', quality: 38 },
        2800
      );
      if (shot && shot.data && shot.data.length <= 950000) {
        screenshotBase64 = shot.data;
      }
    } catch (_cdpErr) {
      try {
        const freshTab = await getTabSafe(tabId);
        if (freshTab && freshTab.active) {
          const dataUrl = await withTimeout(
            chrome.tabs.captureVisibleTab(freshTab.windowId, { format: 'jpeg', quality: 38 }),
            2000,
            'captureVisibleTab'
          );
          if (typeof dataUrl === 'string' && dataUrl.startsWith('data:image/')) {
            const commaIdx = dataUrl.indexOf(',');
            const rawB64 = commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : '';
            if (rawB64 && rawB64.length <= 950000) {
              screenshotBase64 = rawB64;
            }
          }
        }
      } catch (_visErr) {
        // Text + DOM snapshot remains available when screenshot fails.
      }
    }
  }

  return {
    tab,
    snapshot,
    screenshotBase64,
    screenshotMime,
  };
}

const KEY_DEFS = {
  Enter: { key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 },
  Escape: { key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27, nativeVirtualKeyCode: 27 },
  Tab: { key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9, nativeVirtualKeyCode: 9 },
  Backspace: { key: 'Backspace', code: 'Backspace', windowsVirtualKeyCode: 8, nativeVirtualKeyCode: 8 },
  ArrowDown: { key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40, nativeVirtualKeyCode: 40 },
  ArrowUp: { key: 'ArrowUp', code: 'ArrowUp', windowsVirtualKeyCode: 38, nativeVirtualKeyCode: 38 },
  PageDown: { key: 'PageDown', code: 'PageDown', windowsVirtualKeyCode: 34, nativeVirtualKeyCode: 34 },
  PageUp: { key: 'PageUp', code: 'PageUp', windowsVirtualKeyCode: 33, nativeVirtualKeyCode: 33 },
  Space: { key: ' ', code: 'Space', windowsVirtualKeyCode: 32, nativeVirtualKeyCode: 32 },
};

async function dispatchKeyViaCdp(run, tabId, keyName) {
  const def = KEY_DEFS[keyName] || {
    key: String(keyName || 'Enter'),
    code: String(keyName || 'Enter'),
    windowsVirtualKeyCode: 13,
    nativeVirtualKeyCode: 13,
  };
  await sendCdpCommand(run, tabId, 'Input.dispatchKeyEvent', Object.assign({ type: 'rawKeyDown' }, def), 4000);
  if (keyName === 'Enter' || keyName === 'Space') {
    await sendCdpCommand(
      run,
      tabId,
      'Input.dispatchKeyEvent',
      Object.assign({ type: 'char', text: keyName === 'Enter' ? '\r' : ' ' }, def),
      4000
    );
  }
  await sendCdpCommand(run, tabId, 'Input.dispatchKeyEvent', Object.assign({ type: 'keyUp' }, def), 4000);
}

async function clickCoordsViaCdp(run, tabId, x, y) {
  const attached = await ensureDebuggerAttached(run, tabId);
  if (!attached) {
    throw new Error('Debugger not attached');
  }
  await Promise.all([
    sendCdpCommand(run, tabId, 'Input.dispatchMouseEvent', {
      type: 'mouseMoved',
      x,
      y,
      button: 'none',
    }, 4000),
    sendCdpCommand(run, tabId, 'Input.dispatchMouseEvent', {
      type: 'mousePressed',
      x,
      y,
      button: 'left',
      clickCount: 1,
    }, 4000),
    sendCdpCommand(run, tabId, 'Input.dispatchMouseEvent', {
      type: 'mouseReleased',
      x,
      y,
      button: 'left',
      clickCount: 1,
    }, 4000),
  ]);
}

async function pressKeyAction(run, tabId, keyName) {
  const normalized = String(keyName || 'Enter').trim() || 'Enter';
  try {
    await dispatchKeyViaCdp(run, tabId, normalized);
    return `Pressed ${normalized}`;
  } catch (_err) {
    await chrome.scripting.executeScript({
      target: { tabId, allFrames: false },
      func: (k) => {
        const target = document.activeElement || document.body;
        if (!target) return;
        target.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true }));
        target.dispatchEvent(new KeyboardEvent('keypress', { key: k, bubbles: true }));
        target.dispatchEvent(new KeyboardEvent('keyup', { key: k, bubbles: true }));
        if (k === 'Enter' && target.form && typeof target.form.requestSubmit === 'function') {
          try { target.form.requestSubmit(); } catch (_e) { target.form.submit(); }
        }
      },
      args: [normalized],
    });
    return `Pressed ${normalized} (DOM fallback)`;
  }
}

async function scrollPageAction(tabId, direction = 'down', amount = 650) {
  const dir = String(direction || 'down').toLowerCase();
  const px = Math.max(120, Math.min(2500, Number(amount) || 650));
  await chrome.scripting.executeScript({
    target: { tabId, allFrames: false },
    func: (d, pixels) => {
      if (d === 'top') {
        window.scrollTo({ top: 0, behavior: 'instant' });
      } else if (d === 'bottom') {
        window.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'instant' });
      } else if (d === 'up') {
        window.scrollBy({ top: -pixels, behavior: 'instant' });
      } else {
        window.scrollBy({ top: pixels, behavior: 'instant' });
      }
    },
    args: [dir, px],
  });
  return `Scrolled ${dir}`;
}

async function openAdjacentWorkingTab(run, url, activate) {
  const ctrlTab = await getTabSafe(run.controllerTabId);
  const windowId = ctrlTab ? ctrlTab.windowId : run.controllerWindowId;
  const baseIndex = ctrlTab ? ctrlTab.index + 1 : 1;

  let created = null;
  try {
    created = await chrome.tabs.create({
      windowId,
      index: baseIndex,
      url: url || 'about:blank',
      active: Boolean(activate),
    });
  } catch (_err) {
    created = await chrome.tabs.create({
      url: url || 'about:blank',
      active: Boolean(activate),
    });
  }

  run.managedTabIds.add(created.id);
  run.activeTabId = created.id;

  if (url && url !== 'about:blank') {
    await waitForTabReady(run, created.id, 11000);
  }
  return created;
}

async function focusTabSafe(tabId) {
  const tab = await getTabSafe(tabId);
  if (!tab) return false;
  try {
    await chrome.windows.update(tab.windowId, { focused: true });
  } catch (_err) {
    // Ignore window focus failure.
  }
  try {
    await chrome.tabs.update(tabId, { active: true });
    return true;
  } catch (_err) {
    return false;
  }
}

async function executeSingleAction(run, action) {
  const type = String(action && action.type ? action.type : '').trim().toLowerCase();
  const tabId = run.activeTabId;
  const beforeTab = await getTabSafe(tabId);
  const beforeUrl = beforeTab ? (beforeTab.url || '') : '';

  if (type === 'navigate') {
    const normalized = normalizeHttpUrl(action.url);
    if (!normalized) {
      return { ok: false, outcome: `Invalid URL: ${action.url}`, stopBatch: false };
    }
    emitLog(run, `[ACTION] Navigating to ${normalized}`);
    await chrome.tabs.update(tabId, { url: normalized });
    await waitForTabReady(run, tabId, 12000);
    const afterTab = await getTabSafe(run.activeTabId);
    emitStatus(run, {
      status: 'navigated',
      tabId: run.activeTabId,
      url: afterTab ? afterTab.url : normalized,
      title: afterTab ? afterTab.title : '',
    });
    return { ok: true, outcome: `Navigated to ${afterTab ? afterTab.url : normalized}`, stopBatch: true };
  }

  if (type === 'new_tab') {
    const normalized = normalizeHttpUrl(action.url) || 'about:blank';
    emitLog(run, `[ACTION] Opening next tab: ${normalized}`);
    const created = await openAdjacentWorkingTab(run, normalized, !run.silentMode);
    emitStatus(run, {
      status: 'tab_opened',
      tabId: created.id,
      url: created.url || normalized,
      title: created.title || '',
    });
    return { ok: true, outcome: `Opened new managed tab ${created.id} (${normalized})`, stopBatch: true };
  }

  if (type === 'switch_tab') {
    const requestedId = Number(action.tab_id);
    if (!requestedId || requestedId === run.controllerTabId || !run.managedTabIds.has(requestedId)) {
      return { ok: false, outcome: `Cannot switch to tab ${requestedId}`, stopBatch: false };
    }
    run.activeTabId = requestedId;
    if (!run.silentMode) {
      await focusTabSafe(requestedId);
    }
    const targetTab = await getTabSafe(requestedId);
    emitStatus(run, {
      status: 'tab_switched',
      tabId: requestedId,
      url: targetTab ? targetTab.url : '',
      title: targetTab ? targetTab.title : '',
    });
    return { ok: true, outcome: `Switched to tab ${requestedId}`, stopBatch: true };
  }

  if (type === 'wait') {
    const ms = Math.max(200, Math.min(4000, Number(action.ms) || 1000));
    await sleep(ms, run.abortController.signal);
    return { ok: true, outcome: `Waited ${ms}ms`, stopBatch: false };
  }

  if (type === 'scroll') {
    const msg = await scrollPageAction(tabId, action.direction, action.amount);
    await sleep(60, run.abortController.signal);
    return { ok: true, outcome: msg, stopBatch: false };
  }

  if (type === 'press_key') {
    const msg = await pressKeyAction(run, tabId, action.key);
    await sleep(110, run.abortController.signal);
    const afterTab = await getTabSafe(run.activeTabId);
    const navigated = Boolean(afterTab && (afterTab.url !== beforeUrl || afterTab.status === 'loading'));
    if (navigated) await waitForTabReady(run, run.activeTabId, 9000);
    return { ok: true, outcome: msg, stopBatch: navigated };
  }

  if (type === 'extract') {
    const snap = await callInspector(tabId, 'collectSnapshot', [{ maxTextChars: 4200 }]);
    const excerpt = snap && snap.text_excerpt ? snap.text_excerpt : '';
    return {
      ok: true,
      outcome: `Extracted ${excerpt.length} chars from ${snap ? snap.url : beforeUrl}`,
      extractedText: excerpt,
      stopBatch: false,
    };
  }

  if (type === 'click') {
    const targetId = action.element_id || '';
    const hint = action.text_hint || '';
    let prep = await callInspector(tabId, 'prepareTarget', [targetId, hint, false]);
    if (prep && prep.reason === 'covered') {
      await pressKeyAction(run, tabId, 'Escape');
      await sleep(80, run.abortController.signal);
      prep = await callInspector(tabId, 'prepareTarget', [targetId, hint, false]);
    }

    let clickedLabel = (prep && prep.label) || hint || targetId || 'element';
    if (prep && prep.ok && typeof prep.x === 'number' && typeof prep.y === 'number') {
      try {
        await clickCoordsViaCdp(run, tabId, prep.x, prep.y);
      } catch (_cdpErr) {
        const fb = await callInspector(tabId, 'domClickFallback', [targetId, hint]);
        if (!fb || !fb.ok) {
          return { ok: false, outcome: `Click failed on ${clickedLabel}: ${fb ? fb.reason : 'unknown'}`, stopBatch: false };
        }
      }
    } else {
      const fb = await callInspector(tabId, 'domClickFallback', [targetId, hint]);
      if (!fb || !fb.ok) {
        return {
          ok: false,
          outcome: `Element ${clickedLabel} unavailable (${prep ? prep.reason : 'not_found'})`,
          stopBatch: false,
        };
      }
      clickedLabel = fb.label || clickedLabel;
    }

    emitLog(run, `[ACTION] Clicked "${clickedLabel}"`);
    await sleep(140, run.abortController.signal);
    const activeNow = await getTabSafe(run.activeTabId);
    const navigated = Boolean(activeNow && (activeNow.url !== beforeUrl || activeNow.status === 'loading'));
    if (navigated || run.activeTabId !== tabId) {
      await waitForTabReady(run, run.activeTabId, 10000);
      return { ok: true, outcome: `Clicked "${clickedLabel}" (page/tab updated)`, stopBatch: true };
    }
    return { ok: true, outcome: `Clicked "${clickedLabel}"`, stopBatch: false };
  }

  if (type === 'type') {
    const targetId = action.element_id || '';
    const hint = action.text_hint || '';
    const value = String(action.value ?? '');
    const clear = action.clear !== false;
    const submit = Boolean(action.submit);

    const prep = await callInspector(tabId, 'prepareTarget', [targetId, hint, true]);
    const label = (prep && prep.label) || hint || targetId || 'input';

    let typedOk = false;
    if (prep && prep.ok && !prep.isSelect && typeof prep.x === 'number' && typeof prep.y === 'number') {
      try {
        await clickCoordsViaCdp(run, tabId, prep.x, prep.y);
        if (clear) {
          await callInspector(tabId, 'domSetValue', [targetId, hint, '', { clear: true, submit: false }]);
        }
        if (value) {
          await sendCdpCommand(run, tabId, 'Input.insertText', { text: value }, 4000);
        }
        if (submit) {
          await dispatchKeyViaCdp(run, tabId, 'Enter');
        }
        typedOk = true;
      } catch (_cdpErr) {
        typedOk = false;
      }
    }

    if (!typedOk) {
      const fb = await callInspector(tabId, 'domSetValue', [targetId, hint, value, { clear, submit }]);
      if (!fb || !fb.ok) {
        return { ok: false, outcome: `Type failed on ${label}: ${fb ? fb.reason : 'not_found'}`, stopBatch: false };
      }
    }

    emitLog(run, `[ACTION] Entered text into "${label}"${submit ? ' + Submit' : ''}`);
    await sleep(submit ? 220 : 60, run.abortController.signal);
    const activeNow = await getTabSafe(run.activeTabId);
    const navigated = Boolean(activeNow && (activeNow.url !== beforeUrl || activeNow.status === 'loading'));
    if (navigated || submit) {
      await waitForTabReady(run, run.activeTabId, 10000);
      return { ok: true, outcome: `Typed into "${label}"${submit ? ' and submitted' : ''}`, stopBatch: navigated || submit };
    }
    return { ok: true, outcome: `Typed into "${label}"`, stopBatch: false };
  }

  if (type === 'select') {
    const res = await callInspector(tabId, 'domSetValue', [
      action.element_id || '',
      action.text_hint || '',
      String(action.value ?? ''),
      { clear: true, submit: false },
    ]);
    if (!res || !res.ok) {
      return { ok: false, outcome: `Select failed: ${res ? res.reason : 'not_found'}`, stopBatch: false };
    }
    emitLog(run, `[ACTION] Selected "${res.selected || action.value}"`);
    await sleep(60, run.abortController.signal);
    return { ok: true, outcome: `Selected "${res.selected || action.value}"`, stopBatch: false };
  }

  return { ok: false, outcome: `Unsupported action type: ${type}`, stopBatch: false };
}

async function waitForUserPauseResolution(run, kind, detailPayload) {
  run.pausedType = kind;
  await persistSessionSummary({
    active: true,
    paused: kind,
    task: run.task,
    controllerTabId: run.controllerTabId,
    activeTabId: run.activeTabId,
    url: detailPayload.url || '',
    model: run.currentModelLabel || '',
    step: run.step,
  });

  // Bring the working tab to focus so user can solve CAPTCHA / login directly.
  await focusTabSafe(run.activeTabId);

  if (kind === 'verification') {
    emitToController(run, Object.assign({ type: 'EXT_VERIFICATION_REQUIRED' }, detailPayload));
  } else {
    emitToController(run, Object.assign({ type: 'EXT_MISSING_INFO_REQUIRED' }, detailPayload));
  }

  return new Promise((resolve) => {
    run.pauseResolver = (resumeData) => {
      run.pausedType = null;
      run.pauseResolver = null;
      resolve(resumeData || {});
    };
  });
}

async function collectOpenBrowserTabsContext(run) {
  if (!chrome.tabs || typeof chrome.tabs.query !== 'function') {
    return [];
  }
  try {
    const queryOpts = typeof run.controllerWindowId === 'number' ? { windowId: run.controllerWindowId } : {};
    const allTabs = await chrome.tabs.query(queryOpts);
    const refs = [];
    for (const tab of allTabs || []) {
      if (!tab || typeof tab.id !== 'number') continue;
      if (tab.id === run.controllerTabId || run.managedTabIds.has(tab.id)) continue;
      const rawUrl = tab.url || tab.pendingUrl || '';
      if (isRestrictedUrl(rawUrl)) continue;
      let cleanUrl = rawUrl;
      try {
        const parsed = new URL(rawUrl);
        cleanUrl = `${parsed.origin}${parsed.pathname || '/'}`;
      } catch (_err) {
        continue;
      }
      refs.push({
        tab_id: tab.id,
        title: String(tab.title || '').trim().slice(0, 80),
        url: cleanUrl.slice(0, 140),
      });
      if (refs.length >= 12) break;
    }
    return refs;
  } catch (_err) {
    return [];
  }
}

async function requestNextPlanStep(run, observation) {
  const endpoint = `${run.apiBase}/api/extension/step`;
  const openTabs = await collectOpenBrowserTabsContext(run);
  const payload = {
    task: run.task,
    step: run.step,
    max_steps: run.maxSteps,
    observation: observation.snapshot,
    screenshot_base64: observation.screenshotBase64 || null,
    screenshot_mime: observation.screenshotMime || 'image/jpeg',
    history: run.actionHistory.slice(-10),
    chat_history: run.chatHistory || [],
    document: run.documentState || { enabled: false },
    user_notes: run.userNotes.slice(-6),
    preferred_provider: run.preferredProvider || null,
    switch_count: run.switchCount || 0,
    cooldown_providers: run.cooldownProviders || {},
    api_keys: run.apiKeys || {},
    use_own_api: Boolean(run.useOwnApi),
    tabs: Array.from(run.managedTabIds).map((id) => ({ tab_id: id, active: id === run.activeTabId })),
    open_tabs: openTabs,
  };

  const resp = await fetch(endpoint, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal: run.abortController.signal,
  });

  let data = null;
  try {
    data = await resp.json();
  } catch (_jsonErr) {
    throw new Error(`Backend HTTP ${resp.status}: non-JSON response`);
  }

  if (!resp.ok || (data && data.status === 'error')) {
    const errMsg = (data && (data.error || data.message)) || `HTTP ${resp.status}`;
    throw new Error(errMsg);
  }
  return data;
}

async function runTaskLoop(run) {
  try {
    const initialUrl = guessInitialUrlFromTask(run.task);
    emitToController(run, { type: 'EXT_STARTED', task: run.task });
    emitLog(run, `Opening real browser tab${initialUrl !== 'about:blank' ? `: ${initialUrl}` : ' next to Web Agent'}...`);

    const createdTab = await openAdjacentWorkingTab(run, initialUrl, !run.silentMode);
    emitStatus(run, {
      status: 'tab_opened',
      tabId: createdTab.id,
      url: createdTab.url || initialUrl,
      title: createdTab.title || '',
    });

    await persistSessionSummary({
      active: true,
      paused: null,
      task: run.task,
      controllerTabId: run.controllerTabId,
      activeTabId: run.activeTabId,
      url: createdTab.url || initialUrl,
      model: '',
      step: 0,
    });

    for (let stepNum = 1; stepNum <= run.maxSteps; stepNum++) {
      if (run.abortController.signal.aborted) break;
      run.step = stepNum;

      const workingTab = await getTabSafe(run.activeTabId);
      if (!workingTab) {
        throw new Error('The managed browser tab was closed before the task finished.');
      }

      const observation = await captureTabState(run, run.activeTabId);
      if (run.abortController.signal.aborted) break;

      emitStatus(run, {
        status: 'planning',
        tabId: run.activeTabId,
        url: observation.snapshot.url,
        title: observation.snapshot.title,
      });

      const plan = await requestNextPlanStep(run, observation);
      if (run.abortController.signal.aborted) break;

      if (plan.model_info) {
        emitModel(run, plan.model_info);
      }
      if (Array.isArray(plan.logs)) {
        for (const l of plan.logs) emitLog(run, l);
      }
      if (plan.provider_state) {
        if (plan.provider_state.active_provider) {
          run.preferredProvider = plan.provider_state.active_provider;
        }
        if (typeof plan.provider_state.switch_count === 'number') {
          run.switchCount = plan.provider_state.switch_count;
        }
        if (plan.provider_state.cooldown_providers && typeof plan.provider_state.cooldown_providers === 'object') {
          run.cooldownProviders = plan.provider_state.cooldown_providers;
        }
      }

      if (plan.thought) {
        emitLog(run, `Step ${stepNum}: ${plan.thought}`);
      }

      const actions = Array.isArray(plan.actions) ? plan.actions : [];
      if (actions.length === 0) {
        run.actionHistory.push({
          step: stepNum,
          url: observation.snapshot.url,
          thought: plan.thought || '',
          outcomes: ['No action returned; re-observing page.'],
        });
        await sleep(500, run.abortController.signal);
        continue;
      }

      const outcomes = [];
      let extractedChunks = [];

      for (const action of actions) {
        if (run.abortController.signal.aborted) break;
        const aType = String(action && action.type ? action.type : '').toLowerCase();

        if (aType === 'finish') {
          const finalText = String(action.result || action.answer || plan.result || 'Task completed.');
          const succeeded = action.succeeded !== false;
          if (plan.document_consumed) {
            run.documentConsumedServerSide = true;
          }
          emitToController(run, {
            type: 'EXT_DONE',
            succeeded,
            result: finalText,
            steps: stepNum,
            model: run.currentModelLabel || '',
            tabId: run.activeTabId,
            recordedOnServer: true,
            documentConsumed: Boolean(plan.document_consumed || (run.documentState && run.documentState.enabled)),
          });
          return;
        }

        if (aType === 'pause_for_human_verification') {
          const reason = String(
            action.reason || 'Please complete verification (CAPTCHA / Sign-in / Checkout confirmation) in the open tab.'
          );
          emitLog(run, `[VERIFICATION REQUIRED] ${reason}`);
          await waitForUserPauseResolution(run, 'verification', {
            reason,
            tabId: run.activeTabId,
            url: observation.snapshot.url,
          });
          if (run.abortController.signal.aborted) break;
          emitLog(run, '[RESUME] Verification confirmed. Resuming in working tab...');
          if (!run.silentMode) {
            await focusTabSafe(run.activeTabId);
          }
          outcomes.push('User completed human verification.');
          break;
        }

        if (aType === 'pause_for_missing_document_info') {
          const prompt = String(
            action.prompt || action.reason || 'Required information is missing from your attached document.'
          );
          emitLog(run, `[INPUT REQUIRED] ${prompt}`);
          const resumeData = await waitForUserPauseResolution(run, 'missing_info', {
            prompt,
            tabId: run.activeTabId,
            url: observation.snapshot.url,
          });
          if (run.abortController.signal.aborted) break;
          if (resumeData && resumeData.guidance) {
            run.userNotes.push(`User supplied missing info: ${resumeData.guidance}`);
          }
          emitLog(run, '[RESUME] Continuing with updated user guidance...');
          if (!run.silentMode) {
            await focusTabSafe(run.activeTabId);
          }
          outcomes.push('User supplied guidance for missing document info.');
          break;
        }

        const execRes = await executeSingleAction(run, action);
        outcomes.push(execRes.outcome);
        if (execRes.extractedText) {
          extractedChunks.push(execRes.extractedText);
        }
        if (!execRes.ok) {
          emitLog(run, `[WARN] ${execRes.outcome}`);
          break;
        }
        if (execRes.stopBatch) {
          break;
        }
      }

      const stepRecord = {
        step: stepNum,
        url: observation.snapshot.url,
        thought: plan.thought || '',
        outcomes,
      };
      if (extractedChunks.length > 0) {
        stepRecord.extracted_text = extractedChunks.join('\n---\n').slice(0, 3500);
      }
      run.actionHistory.push(stepRecord);
      if (run.actionHistory.length > 14) {
        run.actionHistory.shift();
      }
    }

    if (run.abortController.signal.aborted) {
      if (!run.superseded) {
        emitToController(run, {
          type: 'EXT_STOPPED',
          result: 'Stopped by user.',
          tabId: run.activeTabId,
          documentConsumed: Boolean(run.documentState && run.documentState.enabled),
        });
      }
      return;
    }

    emitToController(run, {
      type: 'EXT_DONE',
      succeeded: false,
      result: `Reached maximum step limit (${run.maxSteps} steps). Inspect the open browser tab or refine your prompt.`,
      steps: run.maxSteps,
      model: run.currentModelLabel || '',
      tabId: run.activeTabId,
      recordedOnServer: false,
      documentConsumed: Boolean(run.documentState && run.documentState.enabled),
    });
  } catch (err) {
    if (run.superseded) {
      return;
    }
    if (run.abortController.signal.aborted || (err && err.name === 'AbortError')) {
      emitToController(run, {
        type: 'EXT_STOPPED',
        result: 'Stopped by user.',
        tabId: run.activeTabId,
        documentConsumed: Boolean(run.documentState && run.documentState.enabled),
      });
    } else {
      const msg = String(err && err.message ? err.message : err);
      emitLog(run, `[ERROR] ${msg}`);
      emitToController(run, {
        type: 'EXT_ERROR',
        error: msg,
        tabId: run.activeTabId,
        documentConsumed: Boolean(run.documentState && run.documentState.enabled),
      });
    }
  } finally {
    if (!run.superseded && run.documentState && run.documentState.enabled && !run.documentConsumedServerSide) {
      try {
        await fetch(`${run.apiBase}/api/document`, {
          method: 'DELETE',
          credentials: 'include',
        });
      } catch (_docErr) {
        // Ignore cleanup errors on shutdown.
      }
    }
    await detachAllDebuggers(run);
    if (activeRun === run) {
      await persistSessionSummary(createIdleSummary());
      activeRun = null;
    }
  }
}

function stopActiveRun(reason = 'Stopped by user.') {
  if (!activeRun) return false;
  const run = activeRun;
  run.abortController.abort();
  if (run.pauseResolver) {
    run.pauseResolver({ stopped: true, reason });
  }
  return true;
}

chrome.tabs.onCreated.addListener((tab) => {
  if (!activeRun || activeRun.abortController.signal.aborted) return;
  if (tab.openerTabId && activeRun.managedTabIds.has(tab.openerTabId)) {
    activeRun.managedTabIds.add(tab.id);
    activeRun.activeTabId = tab.id;
    emitLog(activeRun, `[TAB] Followed opened tab (${tab.pendingUrl || tab.url || tab.id})`);
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  if (!activeRun) return;
  activeRun.attachedDebuggerTabs.delete(tabId);
  activeRun.managedTabIds.delete(tabId);

  if (tabId === activeRun.controllerTabId) {
    stopActiveRun('Web Agent UI tab closed.');
    return;
  }

  if (tabId === activeRun.activeTabId) {
    const remaining = Array.from(activeRun.managedTabIds);
    if (remaining.length > 0) {
      activeRun.activeTabId = remaining[remaining.length - 1];
      emitLog(activeRun, `[TAB] Active tab closed; switched back to tab ${activeRun.activeTabId}.`);
    } else {
      stopActiveRun('Working browser tab closed.');
    }
  }
});

chrome.debugger.onDetach.addListener((source) => {
  if (activeRun && source && typeof source.tabId === 'number') {
    activeRun.attachedDebuggerTabs.delete(source.tabId);
  }
});

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== 'web-agent-bridge') return;

  const senderTab = port.sender && port.sender.tab ? port.sender.tab : null;
  if (activeRun && senderTab && activeRun.controllerTabId === senderTab.id) {
    activeRun.port = port;
  }

  port.onMessage.addListener(async (msg) => {
    if (!msg || typeof msg !== 'object') return;
    const msgType = String(msg.type || '');

    if (msgType === 'PING') {
      port.postMessage({
        type: 'EXT_PONG',
        requestId: msg.requestId || null,
        version: EXTENSION_VERSION,
        tabId: senderTab ? senderTab.id : null,
      });
      return;
    }

    if (msgType === 'KEEPALIVE_PING') {
      return;
    }

    if (msgType === 'SYNC_STATE') {
      if (activeRun && senderTab && activeRun.controllerTabId === senderTab.id) {
        activeRun.port = port;
        emitStatus(activeRun, { status: activeRun.pausedType ? 'paused' : 'running' });
      }
      return;
    }

    if (msgType === 'START_TASK') {
      if (!senderTab) {
        port.postMessage({ type: 'EXT_ERROR', error: 'Missing Web Agent controller tab reference.' });
        return;
      }

      if (activeRun) {
        activeRun.superseded = true;
        stopActiveRun('Superseded by a new task.');
        await sleep(200);
      }

      const payload = msg.payload && typeof msg.payload === 'object' ? msg.payload : {};
      const task = String(payload.task || '').trim();
      if (!task) {
        port.postMessage({ type: 'EXT_ERROR', error: 'Task prompt cannot be empty.' });
        return;
      }

      const apiBase = String(payload.apiBase || new URL(senderTab.url).origin).replace(/\/+$/, '');
      const maxSteps = Math.max(1, Math.min(45, Number(payload.maxSteps) || 20));

      const run = {
        port,
        task,
        apiBase,
        maxSteps,
        silentMode: Boolean(payload.silentMode),
        chatHistory: Array.isArray(payload.history) ? payload.history : [],
        documentState: payload.document && typeof payload.document === 'object' ? payload.document : { enabled: false },
        apiKeys: payload.apiKeys && typeof payload.apiKeys === 'object' ? payload.apiKeys : {},
        useOwnApi: Boolean(payload.useOwnApi),
        controllerTabId: senderTab.id,
        controllerWindowId: senderTab.windowId,
        activeTabId: null,
        managedTabIds: new Set(),
        attachedDebuggerTabs: new Set(),
        abortController: new AbortController(),
        actionHistory: [],
        userNotes: [],
        preferredProvider: null,
        switchCount: 0,
        cooldownProviders: {},
        currentModelLabel: '',
        pausedType: null,
        pauseResolver: null,
        superseded: false,
        step: 0,
      };

      activeRun = run;
      runTaskLoop(run);
      return;
    }

    if (msgType === 'STOP_TASK') {
      stopActiveRun('Stopped by user.');
      return;
    }

    if (msgType === 'RESUME_VERIFICATION') {
      if (activeRun && activeRun.pauseResolver) {
        activeRun.pauseResolver({ resumed: true });
      }
      return;
    }

    if (msgType === 'CONTINUE_MISSING_INFO') {
      if (activeRun && activeRun.pauseResolver) {
        const guidance = msg.payload && msg.payload.guidance ? String(msg.payload.guidance) : '';
        activeRun.pauseResolver({ resumed: true, guidance });
      }
      return;
    }

    if (msgType === 'DOC_UPDATE') {
      if (activeRun && msg.payload && typeof msg.payload.document === 'object') {
        activeRun.documentState = msg.payload.document;
        emitLog(activeRun, `[DOC] Document toggle updated (${activeRun.documentState.enabled ? 'ON' : 'OFF'})`);
      }
      return;
    }

    if (msgType === 'FOCUS_TAB') {
      const targetId = msg.payload && msg.payload.tabId ? Number(msg.payload.tabId) : (activeRun ? activeRun.activeTabId : null);
      if (targetId) {
        await focusTabSafe(targetId);
      }
    }
  });

  port.onDisconnect.addListener(() => {
    void chrome.runtime.lastError;
    if (activeRun && activeRun.port === port) {
      activeRun.port = null;
    }
  });
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || typeof message !== 'object') return false;

  if (message.type === 'POPUP_GET_STATUS') {
    (async () => {
      if (activeRun) {
        const tab = await getTabSafe(activeRun.activeTabId);
        sendResponse({
          version: EXTENSION_VERSION,
          active: true,
          paused: activeRun.pausedType,
          task: activeRun.task,
          step: activeRun.step,
          model: activeRun.currentModelLabel,
          activeTabId: activeRun.activeTabId,
          controllerTabId: activeRun.controllerTabId,
          url: tab ? tab.url : '',
        });
        return;
      }
      try {
        const saved = chrome.storage && chrome.storage.session
          ? await chrome.storage.session.get(SESSION_STATE_KEY)
          : {};
        sendResponse(Object.assign({ version: EXTENSION_VERSION }, saved[SESSION_STATE_KEY] || createIdleSummary()));
      } catch (_err) {
        sendResponse(Object.assign({ version: EXTENSION_VERSION }, createIdleSummary()));
      }
    })();
    return true;
  }

  if (message.type === 'POPUP_STOP_TASK') {
    const stopped = stopActiveRun('Stopped from extension popup.');
    sendResponse({ ok: stopped });
    return false;
  }

  if (message.type === 'POPUP_FOCUS_TAB') {
    if (activeRun && activeRun.activeTabId) {
      focusTabSafe(activeRun.activeTabId).then((ok) => sendResponse({ ok }));
      return true;
    }
    sendResponse({ ok: false });
    return false;
  }

  if (message.type === 'POPUP_OPEN_WEB_AGENT') {
    (async () => {
      if (activeRun && activeRun.controllerTabId) {
        const focused = await focusTabSafe(activeRun.controllerTabId);
        if (focused) {
          sendResponse({ ok: true });
          return;
        }
      }
      const tabs = await chrome.tabs.query({});
      const existing = tabs.find((t) =>
        t.url && (t.url.includes('web-agent-five.vercel.app') || t.url.startsWith('http://127.0.0.1:5000') || t.url.startsWith('http://localhost:5000'))
      );
      if (existing) {
        await focusTabSafe(existing.id);
        sendResponse({ ok: true });
        return;
      }
      await chrome.tabs.create({ url: 'https://web-agent-five.vercel.app/', active: true });
      sendResponse({ ok: true });
    })();
    return true;
  }

  return false;
});
