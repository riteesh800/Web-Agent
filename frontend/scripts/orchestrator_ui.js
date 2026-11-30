let selectedViewMode = 'browser';
let retainedResearchOutput = '';
let conversationHistoryRecords = [];
let activeLiveStreamConnection = null;
let isTaskRunning = false;
let isStoppingTask = false;
let attachedDocumentState = {
    hasDocument: false,
    docId: null,
    filename: '',
    sizeBytes: 0,
    lineCount: 0,
    fieldCount: 0,
    preview: '',
    useDocument: false,
};

const SVG_ICONS = {
    bolt: '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>',
    play: '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><polygon points="6 3 20 12 6 21 6 3"/></svg>',
    stop: '<svg width="13" height="13" viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="5" width="14" height="14" rx="2"/></svg>',
    check: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>',
    eye: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>',
    eyeOff: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"/><path d="M6.61 6.61A13.526 13.526 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61"/><line x1="2" y1="2" x2="22" y2="22"/></svg>',
    aiAvatar: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.912 5.813a2 2 0 0 0 1.275 1.275L21 12l-5.813 1.912a2 2 0 0 0-1.275 1.275L12 21l-1.912-5.813a2 2 0 0 0-1.275-1.275L3 12l5.813-1.912a2 2 0 0 0 1.275-1.275L12 3z"/></svg>',
    userAvatar: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>',
};

function showUiToast(message, variant = 'success') {
    if (typeof document === 'undefined' || !document.getElementById) return;
    const container = document.getElementById('toastContainer');
    if (!container) return;
    const toast = document.createElement('div');
    toast.className = `toast-item toast-${variant}`;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(() => {
        if (toast.parentNode) toast.parentNode.removeChild(toast);
    }, 3000);
}

function hideTaskHistory() {
    const container = document.getElementById('taskHistoryContainer');
    if (container) {
        container.style.display = 'none';
    }
}

async function fetchTaskHistory() {
    try {
        const response = await fetch('/api/history');
        if (!response.ok) return;
        const data = await response.json();
        renderTaskHistory(data.history || []);
    } catch (err) {
        console.warn('Failed to load task history:', err);
    }
}

function renderTaskHistory(historyItems) {
    const container = document.getElementById('taskHistoryContainer');
    const list = document.getElementById('taskHistoryList');
    if (!container || !list) return;

    if (!historyItems || historyItems.length === 0) {
        container.style.display = 'none';
        list.innerHTML = '';
        return;
    }

    if (isTaskRunning) {
        container.style.display = 'none';
        return;
    }

    container.style.display = 'flex';
    list.innerHTML = '';

    historyItems.slice(0, 10).forEach((item) => {
        const row = document.createElement('div');
        row.className = 'history-item-row';
        row.title = `Click to load: "${item.task}"`;

        const badge = document.createElement('span');
        badge.className = `history-status-badge ${item.succeeded ? 'status-succeeded' : 'status-failed'}`;
        badge.textContent = item.succeeded ? 'Succeeded' : 'Failed';

        const taskSpan = document.createElement('span');
        taskSpan.className = 'history-task-text';
        // Show first few words in one line: replace any newlines with space
        taskSpan.textContent = item.task.replace(/[\r\n]+/g, ' ').trim();

        row.appendChild(badge);
        row.appendChild(taskSpan);

        row.addEventListener('click', () => {
            loadHistoryTask(item.task);
        });

        list.appendChild(row);
    });
}

function loadHistoryTask(taskText) {
    if (!taskText) return;
    const directiveInput = document.getElementById('taskDirectiveInputBox');
    const chatInput = document.getElementById('chatQueryInputBox');

    if (directiveInput) {
        directiveInput.value = taskText;
        directiveInput.focus();
        directiveInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
    if (chatInput) {
        chatInput.value = taskText;
    }
}

let cachedEnvKeys = {
    openrouter: '',
    gemini: '',
    groq: '',
    openai: '',
    anthropic: '',
};

const providerPortalMap = {
    openrouter: 'https://openrouter.ai/keys',
    gemini: 'https://aistudio.google.com/app/apikey',
    groq: 'https://console.groq.com/keys',
    openai: 'https://platform.openai.com/api-keys',
    anthropic: 'https://console.anthropic.com/settings/keys',
};

async function fetchEnvKeys() {
    try {
        const response = await fetch('/api/keys');
        if (response.ok) {
            const keysData = await response.json();
            cachedEnvKeys = { ...cachedEnvKeys, ...keysData };
            syncCurrentProviderDisplay();
            syncStandbyModelIndicator();
        }
    } catch (err) {
        console.warn('Failed to load keys from env:', err);
    }
}

function getProviderStyleClass(providerId) {
    const cleaned = (providerId || '').toLowerCase();
    if (cleaned === 'gemini') return 'provider-gemini';
    if (cleaned === 'groq') return 'provider-groq';
    if (cleaned === 'openrouter') return 'provider-openrouter';
    if (cleaned === 'openai') return 'provider-openai';
    if (cleaned === 'anthropic') return 'provider-anthropic';
    return 'provider-standby';
}

function resolveStandbyProviderInfo() {
    if (cachedEnvKeys.gemini) return { provider: 'gemini', label: 'Google Gemini', short: 'Ready: Gemini' };
    if (cachedEnvKeys.groq) return { provider: 'groq', label: 'Groq', short: 'Ready: Groq' };
    if (cachedEnvKeys.openrouter) return { provider: 'openrouter', label: 'OpenRouter', short: 'Ready: OpenRouter' };
    if (cachedEnvKeys.openai) return { provider: 'openai', label: 'OpenAI', short: 'Ready: OpenAI' };
    if (cachedEnvKeys.anthropic) return { provider: 'anthropic', label: 'Anthropic Claude', short: 'Ready: Anthropic' };
    return { provider: '', label: 'Initializing', short: 'No API Key' };
}

function syncStandbyModelIndicator() {
    if (isTaskRunning) return;
    const configured = [];
    if (cachedEnvKeys.gemini) configured.push('Gemini');
    if (cachedEnvKeys.groq) configured.push('Groq');
    if (cachedEnvKeys.openrouter) configured.push('OpenRouter');

    const chainPill = document.getElementById('engineChainPill');
    if (chainPill) {
        if (configured.length > 0) {
            chainPill.innerHTML = `${SVG_ICONS.bolt}<span>Tri-Engine (${escapeHtml(configured.join(' ➔ '))})</span>`;
        } else if (cachedEnvKeys.openai || cachedEnvKeys.anthropic) {
            const single = cachedEnvKeys.openai ? 'OpenAI' : 'Anthropic';
            chainPill.innerHTML = `${SVG_ICONS.bolt}<span>Single-Engine (${escapeHtml(single)})</span>`;
        } else {
            chainPill.innerHTML = `${SVG_ICONS.bolt}<span>Tri-Engine (No Engine Configured)</span>`;
        }
    }

    const standby = resolveStandbyProviderInfo();
    const activePill = document.getElementById('activeModelPill');
    const activePillText = document.getElementById('activeModelPillText');

    if (activePill) {
        activePill.className = `pill pill-model-active ${getProviderStyleClass(standby.provider)}`;
    }
    if (activePillText) {
        activePillText.textContent = standby.short;
    }
}

function updateActiveModelDisplay(packet) {
    const providerId = (packet && packet.provider) || '';
    const providerLabel = (packet && (packet.provider_label || packet.provider)) || 'Unknown';
    const modelName = (packet && packet.model) || '';
    const switchCount = Number((packet && packet.switch_count) || 0);
    const providerClass = getProviderStyleClass(providerId);

    const shortLabel = modelName ? `${providerLabel}: ${modelName}` : providerLabel;
    const switchSuffix = switchCount > 0 ? ` • Switched ${switchCount}x` : '';

    const activePill = document.getElementById('activeModelPill');
    const activePillText = document.getElementById('activeModelPillText');
    if (activePill) {
        activePill.className = `pill pill-model-active ${providerClass}`;
    }
    if (activePillText) {
        activePillText.textContent = `${shortLabel}${switchSuffix}`;
    }

    const liveBadge = document.getElementById('liveActiveModelBadge');
    if (liveBadge) {
        liveBadge.className = `model-live-badge ${providerClass}`;
        liveBadge.textContent = `Current Model: ${shortLabel}${switchSuffix}`;
    }
}

function syncCurrentProviderDisplay() {
    const select = document.getElementById('apiProviderSelect');
    const input = document.getElementById('apiKeyInputField');
    const statusTag = document.getElementById('providerEnvStatusTag');
    const portalLink = document.getElementById('providerPortalLink');

    if (!select || !input) return;

    const currentProvider = select.value || 'openrouter';
    const savedKey = cachedEnvKeys[currentProvider] || '';

    // "if that api already there in .env it should set from there only in the very next movment of selecting api provider name"
    input.value = savedKey;

    if (portalLink && providerPortalMap[currentProvider]) {
        portalLink.href = providerPortalMap[currentProvider];
    }

    if (statusTag) {
        if (savedKey) {
            statusTag.className = 'env-tag-badge badge-set';
            statusTag.textContent = 'Set in .env';
        } else {
            statusTag.className = 'env-tag-badge badge-empty';
            statusTag.textContent = 'Not in .env';
        }
    }
}

function toggleApiModal() {
    const modal = document.getElementById('apiConfigModal');
    if (!modal) return;

    if (modal.style.display === 'none' || !modal.style.display) {
        modal.style.display = 'block';
        const feedbackBox = document.getElementById('apiFeedbackBox');
        if (feedbackBox) feedbackBox.style.display = 'none';
        fetchEnvKeys();
    } else {
        closeApiModal();
    }
}

function closeApiModal() {
    const modal = document.getElementById('apiConfigModal');
    if (modal) modal.style.display = 'none';
}

function onProviderSelectChanged() {
    // "if that api already there in .env it should set from there only in the very next movment of selecting api provider name"
    syncCurrentProviderDisplay();

    // Clear any previous feedback box when switching provider
    const feedbackBox = document.getElementById('apiFeedbackBox');
    if (feedbackBox) {
        feedbackBox.style.display = 'none';
        feedbackBox.textContent = '';
    }
}

function toggleKeyVisibility() {
    const input = document.getElementById('apiKeyInputField');
    const toggleBtn = document.getElementById('btnKeyVisibility');
    if (!input) return;

    if (input.type === 'password') {
        input.type = 'text';
        if (toggleBtn) toggleBtn.innerHTML = SVG_ICONS.eyeOff;
    } else {
        input.type = 'password';
        if (toggleBtn) toggleBtn.innerHTML = SVG_ICONS.eye;
    }
}

async function testCurrentApi() {
    const select = document.getElementById('apiProviderSelect');
    const input = document.getElementById('apiKeyInputField');
    const feedbackBox = document.getElementById('apiFeedbackBox');
    const testBtn = document.getElementById('btnTestApi');

    if (!select || !input || !feedbackBox) return;

    const provider = select.value;
    const key = input.value.trim();

    if (!key) {
        feedbackBox.className = 'api-feedback-msg api-feedback-error';
        feedbackBox.textContent = 'Please enter or select an API key to test.';
        feedbackBox.style.display = 'block';
        input.focus();
        return;
    }

    testBtn.disabled = true;
    const originalText = testBtn.innerHTML;
    testBtn.innerHTML = '<span>Testing...</span>';
    feedbackBox.style.display = 'none';

    try {
        const response = await fetch('/api/test-key', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ provider, key }),
        });

        const result = await response.json().catch(() => ({}));

        // "if is get correct response show in small gren text api tex success else show the real error in the frontend above the test api button below the api key enter box."
        if (response.ok && result.success) {
            feedbackBox.className = 'api-feedback-msg api-feedback-success';
            feedbackBox.textContent = 'api test success';
            feedbackBox.style.display = 'block';
        } else {
            feedbackBox.className = 'api-feedback-msg api-feedback-error';
            feedbackBox.textContent = result.error || 'API validation failed';
            feedbackBox.style.display = 'block';
        }
    } catch (networkFault) {
        feedbackBox.className = 'api-feedback-msg api-feedback-error';
        feedbackBox.textContent = `Network error: ${networkFault.message}`;
        feedbackBox.style.display = 'block';
    } finally {
        testBtn.disabled = false;
        testBtn.innerHTML = originalText;
    }
}

async function setCurrentApi() {
    const select = document.getElementById('apiProviderSelect');
    const input = document.getElementById('apiKeyInputField');
    const feedbackBox = document.getElementById('apiFeedbackBox');
    const setBtn = document.getElementById('btnSetApi');

    if (!select || !input || !feedbackBox) return;

    const provider = select.value;
    const key = input.value.trim();

    if (!key) {
        feedbackBox.className = 'api-feedback-msg api-feedback-error';
        feedbackBox.textContent = 'API key cannot be blank.';
        feedbackBox.style.display = 'block';
        input.focus();
        return;
    }

    setBtn.disabled = true;
    const originalText = setBtn.innerHTML;
    setBtn.innerHTML = '<span>Saving...</span>';

    try {
        const response = await fetch('/api/save-key', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ provider, key }),
        });

        const result = await response.json().catch(() => ({}));

        if (response.ok && result.success) {
            cachedEnvKeys[provider] = key;
            syncCurrentProviderDisplay();
            syncStandbyModelIndicator();

            feedbackBox.className = 'api-feedback-msg api-feedback-success';
            feedbackBox.textContent = `${result.message || 'API key saved to .env and activated'}`;
            feedbackBox.style.display = 'block';
        } else {
            feedbackBox.className = 'api-feedback-msg api-feedback-error';
            feedbackBox.textContent = result.error || 'Failed to save API key to .env';
            feedbackBox.style.display = 'block';
        }
    } catch (networkFault) {
        feedbackBox.className = 'api-feedback-msg api-feedback-error';
        feedbackBox.textContent = `Network error: ${networkFault.message}`;
        feedbackBox.style.display = 'block';
    } finally {
        setBtn.disabled = false;
        setBtn.innerHTML = originalText;
    }
}

function switchApplicationView(targetView) {
    selectedViewMode = targetView;
    const tabBrowser = document.getElementById('tabBrowserController');
    const tabChat = document.getElementById('tabChatController');
    const panelBrowser = document.getElementById('viewBrowserSection');
    const panelChat = document.getElementById('viewChatSection');
    const chatInput = document.getElementById('chatQueryInputBox');

    if (targetView === 'browser') {
        if (tabBrowser) tabBrowser.classList.add('active');
        if (tabChat) tabChat.classList.remove('active');
        if (panelBrowser) panelBrowser.style.display = 'flex';
        if (panelChat) panelChat.style.display = 'none';
    } else {
        if (tabChat) tabChat.classList.add('active');
        if (tabBrowser) tabBrowser.classList.remove('active');
        if (panelChat) panelChat.style.display = 'flex';
        if (panelBrowser) panelBrowser.style.display = 'none';
        if (chatInput) chatInput.focus();
    }
}

function onOpenBrowserModeChanged() {
    const openBrowserCheckbox = document.getElementById('useOpenBrowserCheckbox');
    const backgroundCheckbox = document.getElementById('backgroundModeCheckbox');
    const noticeBox = document.getElementById('openBrowserSetupNotice');
    const useOpen = Boolean(openBrowserCheckbox && openBrowserCheckbox.checked);

    if (backgroundCheckbox) {
        if (useOpen) {
            backgroundCheckbox.dataset.prevChecked = backgroundCheckbox.checked ? '1' : '0';
            backgroundCheckbox.checked = false;
            backgroundCheckbox.disabled = true;
        } else {
            backgroundCheckbox.disabled = false;
            if (backgroundCheckbox.dataset && backgroundCheckbox.dataset.prevChecked === '1') {
                backgroundCheckbox.checked = true;
            }
        }
    }

    if (noticeBox) {
        noticeBox.style.display = useOpen ? 'flex' : 'none';
    }

    if (useOpen) {
        refreshOpenBrowserStatus();
    }
}

async function refreshOpenBrowserStatus() {
    const badge = document.getElementById('openBrowserStatusBadge');
    const copyBtn = document.getElementById('btnCopyEdgeInspect');
    const instructions = document.getElementById('openBrowserInstructions');
    if (!badge) return;
    badge.className = 'open-browser-status-badge status-pending';
    badge.textContent = 'Checking Microsoft Edge...';

    try {
        const res = await fetch('/api/browser-status');
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const status = await res.json();
        if (status.ambiguous) {
            badge.className = 'open-browser-status-badge status-warn';
            badge.textContent = `Multiple browsers ready (${(status.browsers || []).join(', ')})`;
            if (copyBtn) copyBtn.style.display = 'none';
            if (instructions) instructions.style.display = 'block';
        } else if (status.ready) {
            badge.className = 'open-browser-status-badge status-ready';
            badge.textContent = `Ready: ${(status.browsers || ['Microsoft Edge']).join(', ')}`;
            if (copyBtn) copyBtn.style.display = 'none';
            if (instructions) instructions.style.display = 'none';
        } else {
            badge.className = 'open-browser-status-badge status-warn';
            badge.textContent = 'Needs remote debugging toggle in Microsoft Edge';
            if (copyBtn) copyBtn.style.display = 'inline-flex';
            if (instructions) instructions.style.display = 'block';
        }
    } catch (err) {
        badge.className = 'open-browser-status-badge status-pending';
        badge.textContent = 'Status unavailable';
    }
}

async function copyTextToClipboard(rawText) {
    const value = String(rawText ?? '');
    if (!value) return false;
    try {
        if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(value);
            return true;
        }
    } catch (err) {
        // Fallback to execCommand below
    }
    if (typeof document !== 'undefined' && document.body && document.execCommand) {
        try {
            const temp = document.createElement('textarea');
            temp.value = value;
            temp.style.position = 'fixed';
            temp.style.opacity = '0';
            document.body.appendChild(temp);
            temp.select();
            const ok = document.execCommand('copy');
            document.body.removeChild(temp);
            return Boolean(ok);
        } catch (err) {
            return false;
        }
    }
    return false;
}

async function copyEdgeInspectUrl() {
    const edgeUrl = 'edge://inspect/#remote-debugging';
    const copyBtn = document.getElementById('btnCopyEdgeInspect');
    const badge = document.getElementById('openBrowserStatusBadge');
    const copied = await copyTextToClipboard(edgeUrl);

    if (copyBtn) {
        copyBtn.textContent = copied ? 'Copied! Paste in a new Edge tab' : 'edge://inspect/#remote-debugging';
        setTimeout(() => {
            copyBtn.textContent = 'Copy edge://inspect/#remote-debugging';
        }, 3500);
    }
    if (badge) {
        badge.className = 'open-browser-status-badge status-warn';
        badge.textContent = copied
            ? 'Copied! Press Ctrl+T in Edge, paste, press Enter & tick Allow'
            : 'Open Ctrl+T in Edge and type edge://inspect/#remote-debugging';
    }
}

function insertPresetTask(sampleText) {
    const textarea = document.getElementById('taskDirectiveInputBox');
    if (!textarea) return;
    textarea.value = sampleText;
    textarea.focus();
}

function flushTerminalScreen() {
    const consoleArea = document.getElementById('logsDisplaySection');
    if (consoleArea) consoleArea.innerHTML = '';
}

function appendLogItem(logText, styleFlag = '') {
    const consoleArea = document.getElementById('logsDisplaySection');
    if (!consoleArea) return;
    const rowElement = document.createElement('div');
    rowElement.className = `terminal-entry ${styleFlag}`;
    rowElement.textContent = String(logText ?? '');
    consoleArea.appendChild(rowElement);
    consoleArea.scrollTop = consoleArea.scrollHeight;
}

function isAllowedDocumentFilename(filename) {
    const lowered = String(filename || '').trim().toLowerCase();
    return lowered.endsWith('.txt') || lowered.endsWith('.md');
}

function formatDocumentBytes(sizeBytes) {
    const bytes = Number(sizeBytes || 0);
    if (bytes < 1024) return `${bytes} B`;
    return `${(bytes / 1024).toFixed(1)} KB`;
}

function showDocumentUploadFeedback(message, isError = false) {
    const feedbackEl = document.getElementById('documentUploadFeedback');
    if (!feedbackEl) return;
    feedbackEl.className = `doc-feedback-msg ${isError ? 'feedback-error' : 'feedback-success'}`;
    feedbackEl.textContent = message;
    feedbackEl.style.display = 'block';
}

function clearDocumentUploadFeedback() {
    const feedbackEl = document.getElementById('documentUploadFeedback');
    if (!feedbackEl) return;
    feedbackEl.style.display = 'none';
    feedbackEl.textContent = '';
}

function renderAttachedDocumentPanel() {
    const toggle = document.getElementById('useAttachedDocToggle');
    const stateBadge = document.getElementById('docToggleStateBadge');
    const infoBox = document.getElementById('attachedDocInfoBox');
    const fileNameEl = document.getElementById('attachedDocFileName');
    const metaEl = document.getElementById('attachedDocMeta');
    const previewEl = document.getElementById('attachedDocPreview');
    const hintEl = document.getElementById('documentModeStatusHint');

    const isOn = Boolean(attachedDocumentState.useDocument);
    const hasDoc = Boolean(attachedDocumentState.hasDocument);

    if (toggle) {
        toggle.checked = isOn;
    }
    if (stateBadge) {
        stateBadge.className = `doc-state-badge ${isOn ? 'state-on' : 'state-off'}`;
        stateBadge.textContent = isOn ? 'ON' : 'OFF';
    }
    if (infoBox) {
        infoBox.style.display = hasDoc ? 'flex' : 'none';
    }
    if (hasDoc) {
        if (fileNameEl) fileNameEl.textContent = attachedDocumentState.filename || 'document.txt';
        if (metaEl) {
            const parts = [];
            if (attachedDocumentState.fieldCount > 0) {
                parts.push(`${attachedDocumentState.fieldCount} fields`);
            }
            parts.push(`${attachedDocumentState.lineCount} lines`);
            parts.push(formatDocumentBytes(attachedDocumentState.sizeBytes));
            metaEl.textContent = parts.join(' • ');
        }
        if (previewEl) {
            previewEl.textContent = attachedDocumentState.preview || '';
        }
    }
    if (hintEl) {
        if (isOn && hasDoc) {
            hintEl.className = 'doc-mode-hint hint-active';
            hintEl.textContent = 'Toggle is ON — agent will read this file to fill website details and warn you if anything is missing.';
        } else if (isOn && !hasDoc) {
            hintEl.className = 'doc-mode-hint hint-warn';
            hintEl.textContent = 'Toggle is ON, but no .txt or .md file is attached yet.';
        } else {
            hintEl.className = 'doc-mode-hint';
            hintEl.textContent = 'Toggle is OFF — agent will not read any document and will fill based on your message.';
        }
    }
}

function applyDocumentStatusFromServer(data) {
    if (!data || typeof data !== 'object') return;
    attachedDocumentState = {
        hasDocument: Boolean(data.has_document),
        docId: data.doc_id || null,
        filename: data.filename || '',
        sizeBytes: Number(data.size_bytes || 0),
        lineCount: Number(data.line_count || 0),
        fieldCount: Number(data.field_count || 0),
        preview: data.preview || '',
        useDocument: Boolean(data.use_document),
    };
    renderAttachedDocumentPanel();
}

async function fetchAttachedDocumentStatus() {
    try {
        const res = await fetch('/api/document');
        if (!res.ok) return;
        const data = await res.json();
        applyDocumentStatusFromServer(data);
    } catch (err) {
        console.warn('Failed to fetch document status:', err);
    }
}

function triggerDocumentPicker() {
    const fileInput = document.getElementById('documentFileInput');
    if (fileInput) {
        fileInput.value = '';
        if (typeof fileInput.click === 'function') {
            fileInput.click();
        }
    }
}

function readFileAsText(file) {
    if (file && typeof file.text === 'function') {
        return file.text();
    }
    return new Promise((resolve, reject) => {
        if (typeof FileReader === 'undefined') {
            reject(new Error('File reading is not supported in this environment.'));
            return;
        }
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ''));
        reader.onerror = () => reject(reader.error || new Error('Failed to read file.'));
        reader.readAsText(file);
    });
}

async function uploadDocumentFile(file) {
    clearDocumentUploadFeedback();
    if (!file) return false;

    if (!isAllowedDocumentFilename(file.name)) {
        showDocumentUploadFeedback('Only .txt or .md files are supported.', true);
        return false;
    }
    if (typeof file.size === 'number' && file.size > 512 * 1024) {
        showDocumentUploadFeedback('Document exceeds maximum allowed size (512 KB).', true);
        return false;
    }

    let textContent = '';
    try {
        textContent = await readFileAsText(file);
    } catch (readErr) {
        showDocumentUploadFeedback(`Could not read file: ${readErr.message}`, true);
        return false;
    }

    if (!textContent || !textContent.trim()) {
        showDocumentUploadFeedback('Uploaded document is empty.', true);
        return false;
    }

    try {
        const res = await fetch('/api/document', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                filename: file.name,
                content: textContent,
            }),
        });
        const packet = await res.json().catch(() => ({}));
        if (!res.ok || !packet.success) {
            showDocumentUploadFeedback(packet.error || 'Failed to upload document.', true);
            return false;
        }
        applyDocumentStatusFromServer(packet);
        showDocumentUploadFeedback(`Attached "${packet.filename}"`, false);
        return true;
    } catch (networkErr) {
        showDocumentUploadFeedback(`Upload error: ${networkErr.message}`, true);
        return false;
    }
}

function handleDocumentFileSelected(event) {
    const files = event && event.target && event.target.files;
    if (files && files[0]) {
        return uploadDocumentFile(files[0]);
    }
    return Promise.resolve(false);
}

async function onDocumentToggleChanged() {
    const toggle = document.getElementById('useAttachedDocToggle');
    const enabled = Boolean(toggle && toggle.checked);
    attachedDocumentState.useDocument = enabled;
    renderAttachedDocumentPanel();

    try {
        const res = await fetch('/api/document/toggle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled }),
        });
        if (res.ok) {
            const data = await res.json();
            applyDocumentStatusFromServer(data);
        }
    } catch (err) {
        console.warn('Failed to update document toggle state:', err);
    }
}

async function removeAttachedDocument() {
    clearDocumentUploadFeedback();
    const fileInput = document.getElementById('documentFileInput');
    if (fileInput) fileInput.value = '';
    try {
        const res = await fetch('/api/document', { method: 'DELETE' });
        if (res.ok) {
            const data = await res.json();
            applyDocumentStatusFromServer(data);
            return;
        }
    } catch (err) {
        console.warn('Failed to clear document on server:', err);
    }
    attachedDocumentState.hasDocument = false;
    attachedDocumentState.docId = null;
    attachedDocumentState.filename = '';
    attachedDocumentState.sizeBytes = 0;
    attachedDocumentState.lineCount = 0;
    attachedDocumentState.fieldCount = 0;
    attachedDocumentState.preview = '';
    renderAttachedDocumentPanel();
}

function hideMissingInfoWarningCard() {
    const card = document.getElementById('missingInfoWarningCard');
    if (card) card.style.display = 'none';
}

function triggerBrowserWorkflow() {
    const directiveField = document.getElementById('taskDirectiveInputBox');
    const directiveQuery = directiveField.value.trim();
    if (!directiveQuery) {
        showUiToast('Please specify a browsing task before starting.', 'warn');
        directiveField.focus();
        return;
    }

    const useDocToggle = document.getElementById('useAttachedDocToggle');
    const useDocument = Boolean(useDocToggle ? useDocToggle.checked : attachedDocumentState.useDocument);
    if (useDocument && !attachedDocumentState.hasDocument) {
        showDocumentUploadFeedback('Please upload a .txt or .md file first, or turn OFF the toggle.', true);
        showUiToast('Upload a .txt or .md document first, or turn OFF the document toggle.', 'warn');
        return;
    }

    const backgroundCheckbox = document.getElementById('backgroundModeCheckbox');
    const isBackground = Boolean(backgroundCheckbox && backgroundCheckbox.checked);
    const openBrowserCheckbox = document.getElementById('useOpenBrowserCheckbox');
    const useOpenBrowser = Boolean(openBrowserCheckbox && openBrowserCheckbox.checked);
    const effectiveBackground = useOpenBrowser ? false : isBackground;
    const triggerTaskButton = document.getElementById('startExecutionButton');
    const stopTaskButton = document.getElementById('stopExecutionButton');
    const logsDisplaySection = document.getElementById('liveTerminalCard');
    const summaryDisplayCard = document.getElementById('summaryDisplayCard');
    const summaryContentContainer = document.getElementById('summaryContentContainer');
    const verificationCard = document.getElementById('humanVerificationCard');

    if (verificationCard) {
        verificationCard.style.display = 'none';
    }
    hideMissingInfoWarningCard();

    isStoppingTask = false;
    isTaskRunning = true;
    hideTaskHistory();

    logsDisplaySection.style.display = 'flex';
    summaryDisplayCard.style.display = 'none';
    flushTerminalScreen();
    const standby = resolveStandbyProviderInfo();
    updateActiveModelDisplay({
        provider: standby.provider,
        provider_label: standby.label,
        model: 'starting...',
        switch_count: 0,
    });

    triggerTaskButton.disabled = true;
    triggerTaskButton.innerHTML = '<span>Running...</span>';
    if (stopTaskButton) {
        stopTaskButton.disabled = false;
        stopTaskButton.innerHTML = `${SVG_ICONS.stop}<span>Stop</span>`;
    }

    appendLogItem(`Starting task: "${directiveQuery}"`, 'entry-status');

    if (activeLiveStreamConnection) {
        activeLiveStreamConnection.close();
    }

    let hasFetchedOutcomeHistory = false;
    const refreshHistoryAfterOutcome = () => {
        isTaskRunning = false;
        if (!hasFetchedOutcomeHistory) {
            hasFetchedOutcomeHistory = true;
            fetchTaskHistory();
        }
    };

    const finishTaskStreamUi = () => {
        const card = document.getElementById('humanVerificationCard');
        if (card) card.style.display = 'none';
        hideMissingInfoWarningCard();
        if (activeLiveStreamConnection) {
            activeLiveStreamConnection.close();
            activeLiveStreamConnection = null;
        }
        triggerTaskButton.disabled = false;
        triggerTaskButton.innerHTML = `${SVG_ICONS.play}<span>Run Task</span>`;
        if (stopTaskButton) {
            stopTaskButton.disabled = true;
            stopTaskButton.innerHTML = `${SVG_ICONS.stop}<span>Stop</span>`;
        }
        refreshHistoryAfterOutcome();
    };

    let connectionUrl = `/api/run?task=${encodeURIComponent(directiveQuery)}&background_mode=${effectiveBackground}&headless=${effectiveBackground}&browser_mode=${useOpenBrowser ? 'attached' : 'isolated'}&use_document=${useDocument}`;
    if (useDocument && attachedDocumentState.docId) {
        connectionUrl += `&doc_id=${encodeURIComponent(attachedDocumentState.docId)}`;
    }
    try {
        activeLiveStreamConnection = new EventSource(connectionUrl);
    } catch (streamInitFault) {
        appendLogItem(`Failed to start task stream: ${streamInitFault.message}`, 'entry-err');
        finishTaskStreamUi();
        return;
    }

    activeLiveStreamConnection.onmessage = (eventPacket) => {
        try {
            const receivedPacket = JSON.parse(eventPacket.data);
            if (receivedPacket.type === 'status') {
                appendLogItem(receivedPacket.text || '', 'entry-status');
            } else if (receivedPacket.type === 'model_status') {
                updateActiveModelDisplay(receivedPacket);
                if (receivedPacket.text) {
                    appendLogItem(
                        receivedPacket.text,
                        receivedPacket.status === 'switched' ? 'entry-switch' : 'entry-status'
                    );
                }
            } else if (receivedPacket.type === 'log') {
                if (receivedPacket.text !== undefined && receivedPacket.text !== null) {
                    appendLogItem(receivedPacket.text);
                }
            } else if (receivedPacket.type === 'verification_required') {
                const card = document.getElementById('humanVerificationCard');
                const promptDesc = document.getElementById('verificationPromptMessage');
                const confirmBtn = document.getElementById('btnConfirmVerification');

                if (card) {
                    card.style.display = 'block';
                    card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                }
                if (promptDesc) {
                    const challengeReason = receivedPacket.reason || 'CAPTCHA / bot-detection challenge detected on page.';
                    promptDesc.innerHTML = `<strong>${escapeHtml(challengeReason)}</strong><br>Please switch to your open <strong>Microsoft Edge</strong> browser window, complete the verification, and click <strong>Done</strong> below to continue.`;
                }
                if (confirmBtn) {
                    confirmBtn.disabled = false;
                    confirmBtn.innerHTML = `${SVG_ICONS.check}<span>Done (Continue Task)</span>`;
                }
                appendLogItem(`[Verification Required] ${receivedPacket.reason || 'Human verification required in Edge browser.'}`, 'entry-warn');
            } else if (receivedPacket.type === 'verification_completed') {
                const card = document.getElementById('humanVerificationCard');
                if (card) {
                    card.style.display = 'none';
                }
                appendLogItem(receivedPacket.text || 'Verification confirmed. Resuming browser agent...', 'entry-status');
            } else if (receivedPacket.type === 'missing_info_required') {
                const card = document.getElementById('missingInfoWarningCard');
                const fieldsEl = document.getElementById('missingInfoFieldsText');
                const promptDesc = document.getElementById('missingInfoPromptMessage');
                const continueBtn = document.getElementById('btnContinueMissingInfo');
                const missingFields = (receivedPacket.missing_fields || '').trim();
                const detailsText = (receivedPacket.details || '').trim();

                if (fieldsEl) {
                    if (missingFields) {
                        fieldsEl.style.display = 'block';
                        fieldsEl.textContent = `Missing field(s): ${missingFields}`;
                    } else {
                        fieldsEl.style.display = 'none';
                        fieldsEl.textContent = '';
                    }
                }
                if (promptDesc) {
                    const extra = detailsText ? `<br><span>${escapeHtml(detailsText)}</span>` : '';
                    promptDesc.innerHTML = `I don't know this information. Please enter it there in <strong>Microsoft Edge</strong> and press <strong>Continue</strong> — I will continue my work.${extra}`;
                }
                if (continueBtn) {
                    continueBtn.disabled = false;
                    continueBtn.innerHTML = `${SVG_ICONS.play}<span>Continue</span>`;
                }
                if (card) {
                    card.style.display = 'block';
                    card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                }
                const fieldPrefix = missingFields ? `[${missingFields}] ` : '';
                appendLogItem(
                    `[Missing Info] ${fieldPrefix}I don't know this information. Please enter it there and press Continue — I will continue my work.`,
                    'entry-warn'
                );
            } else if (receivedPacket.type === 'missing_info_completed') {
                hideMissingInfoWarningCard();
                appendLogItem(receivedPacket.text || 'Continue clicked — resuming browser agent...', 'entry-status');
            } else if (receivedPacket.type === 'result') {
                const card = document.getElementById('humanVerificationCard');
                if (card) card.style.display = 'none';
                hideMissingInfoWarningCard();
                const resultText = String(receivedPacket.text ?? '');
                retainedResearchOutput = resultText;
                if (summaryDisplayCard) summaryDisplayCard.style.display = 'flex';
                if (summaryContentContainer) summaryContentContainer.innerHTML = renderSafeMarkdown(resultText);
                const statusHeadingElement = document.getElementById('summaryStatusHeading');
                if (statusHeadingElement) {
                    if (receivedPacket.success) {
                        statusHeadingElement.innerHTML = `${SVG_ICONS.check}<span>Task Completed Successfully</span>`;
                        statusHeadingElement.style.color = '#38bdf8';
                    } else {
                        statusHeadingElement.innerHTML = '<span>Task Finished with Notice</span>';
                        statusHeadingElement.style.color = '#fbbf24';
                    }
                }
                refreshHistoryAfterOutcome();
            } else if (receivedPacket.type === 'stopped') {
                const card = document.getElementById('humanVerificationCard');
                if (card) card.style.display = 'none';
                hideMissingInfoWarningCard();
                appendLogItem(`${receivedPacket.text || 'Task and browser agent stopped by user.'}`, 'entry-err');
                refreshHistoryAfterOutcome();
            } else if (receivedPacket.type === 'error' || receivedPacket.type === 'api_limit') {
                const card = document.getElementById('humanVerificationCard');
                if (card) card.style.display = 'none';
                hideMissingInfoWarningCard();
                appendLogItem(receivedPacket.text || 'An error occurred during task execution.', 'entry-err');
                refreshHistoryAfterOutcome();
            } else if (receivedPacket.type === 'done') {
                finishTaskStreamUi();
            }
        } catch (parseFault) {
            appendLogItem(`Stream parsing notice: ${eventPacket.data}`);
        }
    };

    activeLiveStreamConnection.onerror = () => {
        if (!isStoppingTask && activeLiveStreamConnection !== null) {
            appendLogItem('Stream connection concluded.', 'entry-warn');
            finishTaskStreamUi();
        }
    };
}

async function stopBrowserWorkflow() {
    if (!isTaskRunning || isStoppingTask) return;
    isStoppingTask = true;

    const triggerTaskButton = document.getElementById('startExecutionButton');
    const stopTaskButton = document.getElementById('stopExecutionButton');
    const verificationCard = document.getElementById('humanVerificationCard');

    if (verificationCard) {
        verificationCard.style.display = 'none';
    }
    hideMissingInfoWarningCard();
    if (stopTaskButton) {
        stopTaskButton.disabled = true;
        stopTaskButton.innerHTML = '<span>Stopping...</span>';
    }

    appendLogItem('Stop requested — halting program and browser agent...', 'entry-warn');

    if (activeLiveStreamConnection) {
        const streamToClose = activeLiveStreamConnection;
        activeLiveStreamConnection = null;
        streamToClose.onmessage = null;
        streamToClose.onerror = null;
        streamToClose.close();
    }

    try {
        const res = await fetch('/api/stop', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({}),
        });
        const packet = await res.json().catch(() => ({}));
        if (res.ok && packet.success) {
            appendLogItem(`${packet.message || 'Task and browser agent stopped.'}`, 'entry-err');
        } else {
            appendLogItem(`${packet.message || 'Task execution stopped.'}`, 'entry-warn');
        }
    } catch (networkFault) {
        appendLogItem(`Stop request notice: ${networkFault.message}`, 'entry-warn');
    } finally {
        isStoppingTask = false;
        isTaskRunning = false;
        if (triggerTaskButton) {
            triggerTaskButton.disabled = false;
            triggerTaskButton.innerHTML = `${SVG_ICONS.play}<span>Run Task</span>`;
        }
        if (stopTaskButton) {
            stopTaskButton.disabled = true;
            stopTaskButton.innerHTML = `${SVG_ICONS.stop}<span>Stop</span>`;
        }
        fetchTaskHistory();
    }
}

function escapeHtml(rawString) {
    if (rawString === null || rawString === undefined) return '';
    return String(rawString)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function sanitizeRenderedHtml(htmlString) {
    return String(htmlString || '')
        .replace(/<script\b[^<]*(?:(?!<\/script>)<[^<]*)*<\/script>/gi, '')
        .replace(/<\/?(?:iframe|object|embed|form|meta|base|link|style)\b[^>]*>/gi, '')
        .replace(/\son[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '')
        .replace(/(href|src|action)\s*=\s*(["'])\s*(?:javascript|vbscript|data:text\/html)\s*:[^"']*\2/gi, '$1=$2#$2');
}

function renderSafeMarkdown(rawText) {
    const text = String(rawText ?? '');
    if (typeof marked !== 'undefined' && marked && typeof marked.parse === 'function') {
        try {
            return sanitizeRenderedHtml(marked.parse(text));
        } catch (err) {
            // Fall through to escaped plain text fallback
        }
    }
    return escapeHtml(text).replace(/\n/g, '<br>');
}

async function confirmVerificationDone() {
    const confirmBtn = document.getElementById('btnConfirmVerification');
    if (confirmBtn) {
        confirmBtn.disabled = true;
        confirmBtn.innerHTML = '<span>Resuming Agent...</span>';
    }

    try {
        const res = await fetch('/api/resume-verification', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({}),
        });
        const packet = await res.json().catch(() => ({}));
        if (!res.ok) {
            throw new Error(packet.error || `HTTP ${res.status}`);
        }
        if (packet.success) {
            appendLogItem(`${packet.message || 'Verification confirmation sent to browser agent.'}`, 'entry-status');
            const card = document.getElementById('humanVerificationCard');
            if (card) card.style.display = 'none';
        } else {
            appendLogItem(`Notice: ${packet.message || 'Agent not currently waiting on verification.'}`, 'entry-warn');
            const card = document.getElementById('humanVerificationCard');
            if (card) card.style.display = 'none';
        }
    } catch (networkFault) {
        appendLogItem(`Failed to notify agent: ${networkFault.message}`, 'entry-err');
        if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.innerHTML = `${SVG_ICONS.check}<span>Done (Continue Task)</span>`;
        }
    }
}

async function continueMissingInfo() {
    const continueBtn = document.getElementById('btnContinueMissingInfo');
    if (continueBtn) {
        continueBtn.disabled = true;
        continueBtn.innerHTML = '<span>Continuing...</span>';
    }

    try {
        const res = await fetch('/api/continue-missing-info', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({}),
        });
        const packet = await res.json().catch(() => ({}));
        if (!res.ok) {
            throw new Error(packet.error || `HTTP ${res.status}`);
        }
        if (packet.success) {
            appendLogItem(`${packet.message || 'Continue confirmed. Resuming browser agent...'}`, 'entry-status');
            hideMissingInfoWarningCard();
        } else {
            appendLogItem(`Notice: ${packet.message || 'Agent not currently waiting for missing info.'}`, 'entry-warn');
            hideMissingInfoWarningCard();
        }
    } catch (networkFault) {
        appendLogItem(`Failed to resume agent: ${networkFault.message}`, 'entry-err');
        if (continueBtn) {
            continueBtn.disabled = false;
            continueBtn.innerHTML = `${SVG_ICONS.play}<span>Continue</span>`;
        }
    }
}

async function duplicateSummaryContent() {
    if (!retainedResearchOutput) return;
    const copied = await copyTextToClipboard(retainedResearchOutput);
    showUiToast(copied ? 'Result summary copied to clipboard.' : 'Could not copy summary to clipboard.', copied ? 'success' : 'warn');
}

function routeFindingsToDialogue() {
    if (!retainedResearchOutput) return;
    const bannerBox = document.getElementById('researchMemoryBanner');
    const previewArea = document.getElementById('findingsSnippetBody');
    const chatInput = document.getElementById('chatQueryInputBox');

    if (previewArea) previewArea.innerHTML = renderSafeMarkdown(retainedResearchOutput);
    if (bannerBox) bannerBox.style.display = 'flex';

    switchApplicationView('chat');
    if (chatInput) chatInput.placeholder = 'Ask questions about the web research findings...';
}

function toggleMemoryPanel() {
    const findingsContainer = document.getElementById('findingsSnippetBody');
    const actionElement = document.getElementById('btnToggleMemory');
    if (!findingsContainer || !actionElement) return;
    if (findingsContainer.style.display === 'none') {
        findingsContainer.style.display = 'block';
        actionElement.textContent = 'Collapse';
    } else {
        findingsContainer.style.display = 'none';
        actionElement.textContent = 'Expand';
    }
}

async function duplicateContextToClipboard() {
    if (!retainedResearchOutput) return;
    const copied = await copyTextToClipboard(retainedResearchOutput);
    showUiToast(copied ? 'Research context copied to clipboard.' : 'Could not copy context to clipboard.', copied ? 'success' : 'warn');
}

function clearContextMemory() {
    retainedResearchOutput = '';
    const banner = document.getElementById('researchMemoryBanner');
    const chatInput = document.getElementById('chatQueryInputBox');
    if (banner) banner.style.display = 'none';
    if (chatInput) chatInput.placeholder = 'Ask AI anything... (Enter to send, Shift+Enter for newline)';
}

function resetDialogueHistory() {
    conversationHistoryRecords = [];
    const threadDisplay = document.getElementById('chatThreadDisplay');
    if (!threadDisplay) return;
    threadDisplay.innerHTML = `
        <div class="message-row row-ai">
            <div class="avatar avatar-ai" aria-hidden="true">${SVG_ICONS.aiAvatar}</div>
            <div class="bubble bubble-ai markdown-surface">
                <strong>Chat cleared.</strong> How can I assist you next?
            </div>
        </div>
    `;
}

function dispatchPresetChatQuestion(questionText) {
    const promptField = document.getElementById('chatQueryInputBox');
    if (!promptField) return;
    promptField.value = questionText;
    sendUserQuery();
}

function appendMessageBubble(speakerRole, bubbleHtml) {
    const threadDisplay = document.getElementById('chatThreadDisplay');
    if (!threadDisplay) return;
    const bubbleRow = document.createElement('div');
    bubbleRow.className = `message-row ${speakerRole === 'user' ? 'row-user' : 'row-ai'}`;

    const speakerIcon = document.createElement('div');
    speakerIcon.className = `avatar ${speakerRole === 'user' ? 'avatar-user' : 'avatar-ai'}`;
    speakerIcon.innerHTML = speakerRole === 'user' ? SVG_ICONS.userAvatar : SVG_ICONS.aiAvatar;

    const textBubble = document.createElement('div');
    textBubble.className = `bubble ${speakerRole === 'user' ? 'bubble-user' : 'bubble-ai markdown-surface'}`;
    if (speakerRole === 'user') {
        textBubble.textContent = String(bubbleHtml ?? '');
    } else {
        textBubble.innerHTML = renderSafeMarkdown(bubbleHtml);
    }

    bubbleRow.appendChild(speakerIcon);
    bubbleRow.appendChild(textBubble);
    threadDisplay.appendChild(bubbleRow);
    threadDisplay.scrollTop = threadDisplay.scrollHeight;
}

let isChatSending = false;

async function sendUserQuery() {
    if (isChatSending) return;
    const promptField = document.getElementById('chatQueryInputBox');
    if (!promptField) return;
    const userQueryText = promptField.value.trim();
    if (!userQueryText) return;

    isChatSending = true;
    appendMessageBubble('user', userQueryText);
    promptField.value = '';

    const thinkingBox = document.getElementById('thinkingIndicatorBox');
    const dispatchQueryButton = document.getElementById('dispatchQueryButton');
    const threadDisplay = document.getElementById('chatThreadDisplay');
    if (thinkingBox) thinkingBox.style.display = 'flex';
    if (dispatchQueryButton) dispatchQueryButton.disabled = true;

    try {
        const networkCallResult = await fetch('/api/chat', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                message: userQueryText,
                history: conversationHistoryRecords,
                context: retainedResearchOutput,
            }),
        });
        const serverPacket = await networkCallResult.json().catch(() => ({}));
        const replyText = serverPacket.reply || serverPacket.error || `Request failed (HTTP ${networkCallResult.status}).`;

        appendMessageBubble('ai', replyText);
        if (networkCallResult.ok && !serverPacket.error && !serverPacket.is_api_limit) {
            conversationHistoryRecords.push({ role: 'user', text: userQueryText });
            conversationHistoryRecords.push({ role: 'assistant', text: replyText });
        }
    } catch (networkFault) {
        appendMessageBubble('ai', `❌ Connection failure: ${networkFault.message}`);
    } finally {
        isChatSending = false;
        if (thinkingBox) thinkingBox.style.display = 'none';
        if (dispatchQueryButton) dispatchQueryButton.disabled = false;
        if (threadDisplay) threadDisplay.scrollTop = threadDisplay.scrollHeight;
    }
}

document.addEventListener('DOMContentLoaded', () => {
    fetchEnvKeys();
    fetchTaskHistory();
    fetchAttachedDocumentStatus();
    onOpenBrowserModeChanged();

    const dropZone = document.getElementById('documentDropZone');
    if (dropZone && dropZone.addEventListener) {
        dropZone.addEventListener('keydown', (evt) => {
            if (evt.key === 'Enter' || evt.key === ' ') {
                evt.preventDefault();
                triggerDocumentPicker();
            }
        });
        dropZone.addEventListener('dragover', (evt) => {
            evt.preventDefault();
            if (dropZone.classList) dropZone.classList.add('drag-over');
        });
        dropZone.addEventListener('dragleave', () => {
            if (dropZone.classList) dropZone.classList.remove('drag-over');
        });
        dropZone.addEventListener('drop', (evt) => {
            evt.preventDefault();
            if (dropZone.classList) dropZone.classList.remove('drag-over');
            const files = evt.dataTransfer && evt.dataTransfer.files;
            if (files && files[0]) {
                uploadDocumentFile(files[0]);
            }
        });
    }

    if (typeof window !== 'undefined' && window.addEventListener) {
        window.addEventListener('focus', () => {
            const openBrowserCheckbox = document.getElementById('useOpenBrowserCheckbox');
            if (openBrowserCheckbox && openBrowserCheckbox.checked) {
                refreshOpenBrowserStatus();
            }
        });
    }

    document.addEventListener('keydown', (keyboardEvent) => {
        if (keyboardEvent.key === 'Escape') {
            closeApiModal();
        }
    });

    const taskDirectiveBox = document.getElementById('taskDirectiveInputBox');
    if (taskDirectiveBox && taskDirectiveBox.addEventListener) {
        taskDirectiveBox.addEventListener('keydown', (keyboardEvent) => {
            if ((keyboardEvent.ctrlKey || keyboardEvent.metaKey) && keyboardEvent.key === 'Enter') {
                keyboardEvent.preventDefault();
                if (!isTaskRunning) {
                    triggerBrowserWorkflow();
                }
            }
        });
    }

    const promptTextareaField = document.getElementById('chatQueryInputBox');
    if (promptTextareaField) {
        promptTextareaField.addEventListener('keydown', (keyboardEvent) => {
            if (keyboardEvent.key === 'Enter' && !keyboardEvent.shiftKey) {
                keyboardEvent.preventDefault();
                sendUserQuery();
            }
        });
    }
});
