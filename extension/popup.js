document.addEventListener('DOMContentLoaded', () => {
  const versionEl = document.getElementById('extVersion');
  const dotEl = document.getElementById('statusDot');
  const titleEl = document.getElementById('statusTitle');
  const detailsEl = document.getElementById('statusDetails');
  const btnOpen = document.getElementById('btnOpenWebAgent');
  const btnFocusTab = document.getElementById('btnFocusWorkingTab');
  const btnStop = document.getElementById('btnStopTask');

  function renderStatus(state) {
    if (!state) return;
    if (state.version) {
      versionEl.textContent = `v${state.version}`;
    }

    dotEl.className = 'dot';
    if (state.active) {
      if (state.paused) {
        dotEl.classList.add('paused');
        titleEl.textContent = state.paused === 'verification'
          ? 'Waiting for User Verification'
          : 'Waiting for User Input';
      } else {
        dotEl.classList.add('running');
        titleEl.textContent = `Running Task (Step ${state.step || 0})`;
      }
      const parts = [];
      if (state.task) parts.push(`Task: ${state.task.slice(0, 90)}${state.task.length > 90 ? '...' : ''}`);
      if (state.url) parts.push(`Tab: ${state.url.slice(0, 70)}`);
      if (state.model) parts.push(`AI: ${state.model}`);
      detailsEl.textContent = parts.join('\n') || 'Working inside the adjacent browser tab...';
      btnFocusTab.classList.toggle('hidden', !state.activeTabId);
      btnStop.classList.remove('hidden');
    } else {
      titleEl.textContent = 'Ready for Web Agent';
      detailsEl.textContent = 'Open Web Agent and run any task. The next tab opens automatically in this browser.';
      btnFocusTab.classList.add('hidden');
      btnStop.classList.add('hidden');
    }
  }

  function refresh() {
    chrome.runtime.sendMessage({ type: 'POPUP_GET_STATUS' }, (resp) => {
      if (chrome.runtime.lastError) return;
      renderStatus(resp);
    });
  }

  btnOpen.addEventListener('click', () => {
    chrome.runtime.sendMessage({ type: 'POPUP_OPEN_WEB_AGENT' }, () => {
      window.close();
    });
  });

  btnFocusTab.addEventListener('click', () => {
    chrome.runtime.sendMessage({ type: 'POPUP_FOCUS_TAB' }, () => {
      window.close();
    });
  });

  btnStop.addEventListener('click', () => {
    chrome.runtime.sendMessage({ type: 'POPUP_STOP_TASK' }, () => {
      refresh();
    });
  });

  refresh();
});
