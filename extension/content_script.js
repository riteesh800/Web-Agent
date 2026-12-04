/**
 * Web Agent Browser Bridge — Content Script
 *
 * Runs only on Web Agent host pages and bridges `window.postMessage` requests
 * from `orchestrator_ui.js` to the extension's background service worker.
 */

(function initWebAgentContentBridge() {
  if (window.__webAgentContentBridgeLoaded) return;
  window.__webAgentContentBridgeLoaded = true;

  const PAGE_SOURCE = 'web-agent-page';
  const EXT_SOURCE = 'web-agent-extension';
  const BRIDGE_PORT_NAME = 'web-agent-bridge';
  const KEEPALIVE_INTERVAL_MS = 20000;

  let bridgePort = null;
  let taskActive = false;
  let keepaliveTimer = null;

  function isWebAgentPage() {
    return Boolean(
      document.getElementById('taskDirectiveInputBox') &&
      document.getElementById('startExecutionButton') &&
      document.getElementById('liveTerminalCard')
    );
  }

  function postToPage(payload) {
    try {
      window.postMessage(
        Object.assign({ source: EXT_SOURCE }, payload),
        window.location.origin
      );
    } catch (_err) {
      // Ignore cross-origin or torn-down window frames.
    }
  }

  function startKeepalive() {
    if (keepaliveTimer !== null) return;
    keepaliveTimer = window.setInterval(() => {
      if (!taskActive) {
        stopKeepalive();
        return;
      }
      const port = ensurePort();
      if (port) {
        try {
          port.postMessage({ type: 'KEEPALIVE_PING', ts: Date.now() });
        } catch (_err) {
          bridgePort = null;
        }
      }
    }, KEEPALIVE_INTERVAL_MS);
  }

  function stopKeepalive() {
    if (keepaliveTimer !== null) {
      window.clearInterval(keepaliveTimer);
      keepaliveTimer = null;
    }
  }

  function handleBackgroundEvent(message) {
    if (!message || typeof message !== 'object') return;

    if (
      message.type === 'EXT_DONE' ||
      message.type === 'EXT_STOPPED' ||
      message.type === 'EXT_ERROR'
    ) {
      taskActive = false;
      stopKeepalive();
    } else if (message.type === 'EXT_STARTED') {
      taskActive = true;
      startKeepalive();
    }

    if (message.type === 'EXT_PONG') {
      postToPage({
        type: 'WEB_AGENT_EXT_PONG',
        requestId: message.requestId || null,
        version: message.version || chrome.runtime.getManifest().version,
        name: chrome.runtime.getManifest().name,
        extensionId: chrome.runtime.id,
        capabilities: ['next_tab', 'debugger', 'scripting', 'popups'],
      });
      return;
    }

    postToPage({
      type: 'WEB_AGENT_EXT_EVENT',
      eventType: message.type,
      payload: message,
    });
  }

  function ensurePort() {
    if (bridgePort) return bridgePort;
    if (!chrome || !chrome.runtime || !chrome.runtime.connect) return null;

    try {
      const port = chrome.runtime.connect({ name: BRIDGE_PORT_NAME });
      bridgePort = port;

      port.onMessage.addListener((message) => {
        handleBackgroundEvent(message);
      });

      port.onDisconnect.addListener(() => {
        if (bridgePort === port) {
          bridgePort = null;
        }
        // Read lastError silently to prevent unchecked runtime.lastError warnings.
        void chrome.runtime.lastError;
        if (taskActive) {
          window.setTimeout(() => {
            if (!taskActive) return;
            const reconnected = ensurePort();
            if (reconnected) {
              try {
                reconnected.postMessage({ type: 'SYNC_STATE' });
              } catch (_err) {
                // Ignore reconnect errors.
              }
            }
          }, 300);
        }
      });

      return port;
    } catch (_err) {
      bridgePort = null;
      return null;
    }
  }

  function sendToBackground(message) {
    const port = ensurePort();
    if (port) {
      try {
        port.postMessage(message);
        return true;
      } catch (_err) {
        bridgePort = null;
      }
    }
    const retryPort = ensurePort();
    if (retryPort) {
      try {
        retryPort.postMessage(message);
        return true;
      } catch (_err) {
        bridgePort = null;
      }
    }
    return false;
  }

  function handlePing(requestId) {
    const manifest = chrome.runtime.getManifest();
    // Always answer immediately if runtime is reachable, and verify SW lazily.
    const fallbackReply = () => {
      postToPage({
        type: 'WEB_AGENT_EXT_PONG',
        requestId: requestId || null,
        version: manifest.version,
        name: manifest.name,
        extensionId: chrome.runtime.id,
        capabilities: ['next_tab', 'debugger', 'scripting', 'popups'],
      });
    };

    try {
      const sent = sendToBackground({ type: 'PING', requestId: requestId || null });
      if (!sent) {
        fallbackReply();
      }
    } catch (_err) {
      fallbackReply();
    }
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window) return;
    if (event.origin !== window.location.origin) return;
    const data = event.data;
    if (!data || typeof data !== 'object' || data.source !== PAGE_SOURCE) return;
    if (!isWebAgentPage()) return;

    const msgType = String(data.type || '');
    const payload = data.payload && typeof data.payload === 'object' ? data.payload : {};

    switch (msgType) {
      case 'WEB_AGENT_EXT_PING':
        handlePing(data.requestId || payload.requestId || null);
        break;
      case 'WEB_AGENT_EXT_START':
        taskActive = true;
        startKeepalive();
        if (!sendToBackground({ type: 'START_TASK', payload })) {
          taskActive = false;
          stopKeepalive();
          postToPage({
            type: 'WEB_AGENT_EXT_EVENT',
            eventType: 'EXT_ERROR',
            payload: {
              error: 'Extension service worker unavailable. Reload this tab and try again.',
            },
          });
        }
        break;
      case 'WEB_AGENT_EXT_STOP':
        sendToBackground({ type: 'STOP_TASK', payload });
        break;
      case 'WEB_AGENT_EXT_RESUME_VERIFICATION':
        sendToBackground({ type: 'RESUME_VERIFICATION', payload });
        break;
      case 'WEB_AGENT_EXT_CONTINUE_MISSING_INFO':
        sendToBackground({ type: 'CONTINUE_MISSING_INFO', payload });
        break;
      case 'WEB_AGENT_EXT_DOC_UPDATE':
        sendToBackground({ type: 'DOC_UPDATE', payload });
        break;
      case 'WEB_AGENT_EXT_FOCUS_TAB':
        sendToBackground({ type: 'FOCUS_TAB', payload });
        break;
      default:
        break;
    }
  });

  function announceIfWebAgentPage() {
    if (!isWebAgentPage()) return false;
    const manifest = chrome.runtime.getManifest();
    postToPage({
      type: 'WEB_AGENT_EXT_READY',
      version: manifest.version,
      name: manifest.name,
      extensionId: chrome.runtime.id,
      capabilities: ['next_tab', 'debugger', 'scripting', 'popups'],
    });
    return true;
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', announceIfWebAgentPage, { once: true });
  } else {
    announceIfWebAgentPage();
  }
})();
