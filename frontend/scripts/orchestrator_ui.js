let selectedViewMode = 'browser';
let activeChatMode = 'agent';
let lastWebAgentTask = '';
let retainedResearchOutput = '';
let conversationHistoryRecords = [];
let normalChatHistoryRecords = [];
let activeLiveStreamConnection = null;
let isTaskRunning = false;
let isStoppingTask = false;
let activeExecutionBaseUrl = '';
let localBridgeUrl = 'http://127.0.0.1:5000';
let localBridgeConnected = false;
let useCloudBrowserSelected = false;
let activeRunToken = '';
let activeLiveBrowserTab = null;
let activeLiveViewUrl = '';
let cloudBrowserAvailable = true;
let extensionConnected = false;
let extensionVersion = '';
let extensionActiveTabId = null;
let lastExtensionTaskDirective = '';
let activeRunMode = 'server';
let sessionOverrideApiKeys = {};
let currentAuthUser = null;
let authStatusKnown = false;
let googleOAuthEnabled = true;
let authModalMode = 'login';
let authPopupWindow = null;
let firstOpenSetupAcknowledged = false;
let unsupportedModalDismissed = false;
let cloudPermissionsPromptShown = false;
let cloudPermPopupGranted = false;
let cloudPermClipboardState = 'ready';
let pendingRunAfterPermissions = false;
let pendingRunRequiresExtension = false;
let attachedDocumentState = {
    hasDocument: false,
    docId: null,
    filename: '',
    sizeBytes: 0,
    lineCount: 0,
    fieldCount: 0,
    preview: '',
    rawContent: '',
    useDocument: false,
};

const SUPPORTED_BROWSER_META = {
    chrome: {
        id: 'chrome',
        name: 'Google Chrome',
        shortName: 'Chrome',
        inspectUrl: 'chrome://inspect/#remote-debugging',
        supported: true,
    },
    edge: {
        id: 'edge',
        name: 'Microsoft Edge',
        shortName: 'Edge',
        inspectUrl: 'edge://inspect/#remote-debugging',
        supported: true,
    },
    brave: {
        id: 'brave',
        name: 'Brave',
        shortName: 'Brave',
        inspectUrl: 'brave://inspect/#remote-debugging',
        supported: true,
    },
};

function detectClientBrowserSync(userAgentOverride) {
    const hasNavigator = typeof navigator !== 'undefined';
    if (!hasNavigator && !userAgentOverride) {
        return {
            id: null,
            name: 'Microsoft Edge',
            shortName: 'Edge',
            inspectUrl: 'edge://inspect/#remote-debugging',
            supported: true,
            isMobile: false,
            isTestSandbox: true,
        };
    }

    const ua = String(userAgentOverride || (hasNavigator ? navigator.userAgent : '') || '');
    const uaLower = ua.toLowerCase();
    const brands = (hasNavigator && navigator.userAgentData && Array.isArray(navigator.userAgentData.brands))
        ? navigator.userAgentData.brands.map((b) => String(b.brand || '').toLowerCase())
        : [];
    const isMobile = /android|iphone|ipad|ipod|mobile|iemobile|blackberry|opera mini|crios|fxios|edgios|tablet/i.test(ua)
        || Boolean(hasNavigator && navigator.userAgentData && navigator.userAgentData.mobile)
        || Boolean(hasNavigator && /macintosh/i.test(ua) && Number(navigator.maxTouchPoints || 0) > 1);

    if (/samsungbrowser\//i.test(ua) || brands.some((b) => b.includes('samsung'))) {
        return { id: 'samsung', name: 'Samsung Internet', shortName: 'Samsung', inspectUrl: '', supported: false, isMobile: true, isTestSandbox: false };
    }
    if (/opr\/|opera\//i.test(ua) || brands.some((b) => b.includes('opera'))) {
        return { id: 'opera', name: 'Opera', shortName: 'Opera', inspectUrl: '', supported: false, isMobile, isTestSandbox: false };
    }
    if (/vivaldi\//i.test(ua) || brands.some((b) => b.includes('vivaldi'))) {
        return { id: 'vivaldi', name: 'Vivaldi', shortName: 'Vivaldi', inspectUrl: '', supported: false, isMobile, isTestSandbox: false };
    }
    if (/firefox\/|fxios\//i.test(ua)) {
        return { id: 'firefox', name: 'Mozilla Firefox', shortName: 'Firefox', inspectUrl: '', supported: false, isMobile, isTestSandbox: false };
    }
    if (/duckduckgo\//i.test(ua) || brands.some((b) => b.includes('duckduckgo'))) {
        return { id: 'duckduckgo', name: 'DuckDuckGo', shortName: 'DuckDuckGo', inspectUrl: '', supported: false, isMobile, isTestSandbox: false };
    }
    if (/whale\//i.test(ua) || brands.some((b) => b.includes('whale'))) {
        return { id: 'whale', name: 'Naver Whale', shortName: 'Whale', inspectUrl: '', supported: false, isMobile, isTestSandbox: false };
    }
    if (
        /yabrowser\/|ucbrowser\/|silk\/|qqbrowser\/|baidubrowser\/|miuibrowser\/|huaweibrowser\/|heytapbrowser\//i.test(ua)
        || brands.some((b) => /yandex|ucbrowser|qqbrowser|baidu|miui|huawei/.test(b))
    ) {
        return { id: 'other', name: 'this browser', shortName: 'Other', inspectUrl: '', supported: false, isMobile, isTestSandbox: false };
    }
    if (/edg(?:a|ios|e)?\//i.test(ua) || brands.some((b) => b.includes('microsoft edge'))) {
        return { ...SUPPORTED_BROWSER_META.edge, supported: !isMobile, isMobile, isTestSandbox: false };
    }
    if (brands.some((b) => b.includes('brave'))) {
        return { ...SUPPORTED_BROWSER_META.brave, supported: !isMobile, isMobile, isTestSandbox: false };
    }
    if (
        /chrome\/|crios\//i.test(ua)
        || brands.some((b) => b.includes('google chrome') || b.includes('chromium'))
    ) {
        return { ...SUPPORTED_BROWSER_META.chrome, supported: !isMobile, isMobile, isTestSandbox: false };
    }
    if (/safari\//i.test(ua) && !uaLower.includes('android')) {
        return { id: 'safari', name: 'Safari', shortName: 'Safari', inspectUrl: '', supported: false, isMobile, isTestSandbox: false };
    }
    return { id: 'other', name: 'this browser', shortName: 'Other', inspectUrl: '', supported: false, isMobile, isTestSandbox: false };
}

let detectedClientBrowser = detectClientBrowserSync();

async function detectClientBrowserAsync() {
    detectedClientBrowser = detectClientBrowserSync();
    try {
        if (
            typeof navigator !== 'undefined'
            && navigator.brave
            && typeof navigator.brave.isBrave === 'function'
        ) {
            const isBrave = await navigator.brave.isBrave();
            if (isBrave) {
                detectedClientBrowser = {
                    ...SUPPORTED_BROWSER_META.brave,
                    supported: !detectedClientBrowser.isMobile,
                    isMobile: detectedClientBrowser.isMobile,
                    isTestSandbox: false,
                };
            }
        }
    } catch (err) {
        // Ignore Brave probe errors
    }
    applyClientBrowserUi();
    return detectedClientBrowser;
}

function getActiveBrowserLabel() {
    return (detectedClientBrowser && detectedClientBrowser.name) || 'your browser';
}

function getActiveInspectUrl() {
    return (detectedClientBrowser && detectedClientBrowser.inspectUrl) || 'edge://inspect/#remote-debugging';
}

function isRemoteHosted() {
    if (typeof window === 'undefined' || !window.location) return false;
    const host = String(window.location.hostname || '').toLowerCase();
    const proto = String(window.location.protocol || '').toLowerCase();
    if (!host || proto === 'file:') return false;
    return host !== '127.0.0.1' && host !== 'localhost' && host !== '::1' && host !== '[::1]';
}

function getBrowserApiBaseUrl() {
    return '';
}

function safeStorageGet(key) {
    try {
        if (typeof localStorage !== 'undefined' && localStorage.getItem) {
            return localStorage.getItem(key);
        }
    } catch (err) {
        // Ignore storage errors
    }
    return null;
}

function safeStorageSet(key, value) {
    try {
        if (typeof localStorage !== 'undefined' && localStorage.setItem) {
            localStorage.setItem(key, value);
        }
    } catch (err) {
        // Ignore storage errors
    }
}

function openUnsupportedBrowserModal(browser) {
    const modal = document.getElementById('unsupportedBrowserModal');
    const title = document.getElementById('unsupportedModalTitle');
    const msg = document.getElementById('unsupportedModalMessage');
    if (!modal || unsupportedModalDismissed) return;
    if (title) {
        title.textContent = 'Switch to Chrome, Edge, or Brave';
    }
    if (msg && browser) {
        msg.innerHTML = browser.isMobile
            ? `<strong>${escapeHtml(browser.name)}</strong> (mobile) is not supported. Open in <strong>Google Chrome</strong>, <strong>Microsoft Edge</strong>, or <strong>Brave</strong> on desktop.`
            : `<strong>${escapeHtml(browser.name)}</strong> is not supported. Switch to <strong>Google Chrome</strong>, <strong>Microsoft Edge</strong>, or <strong>Brave</strong>.`;
    }
    modal.style.display = 'block';
}

function closeUnsupportedBrowserModal() {
    unsupportedModalDismissed = true;
    if (typeof document !== 'undefined' && document.documentElement && document.documentElement.classList) {
        document.documentElement.classList.remove('unsupported-browser-boot');
    }
    const modal = document.getElementById('unsupportedBrowserModal');
    if (modal) modal.style.display = 'none';
}

function dismissUnsupportedModalToChat() {
    closeUnsupportedBrowserModal();
    switchApplicationView('chat');
}

async function copyCurrentSiteUrl() {
    const url = (typeof window !== 'undefined' && window.location && window.location.href)
        ? window.location.href
        : 'https://web-agent-five.vercel.app/';
    const copied = await copyTextToClipboard(url);
    const btn = document.getElementById('btnCopySiteForBrowser');
    if (btn) {
        btn.innerHTML = `<span>${copied ? 'Copied! Open in Chrome / Edge / Brave' : 'Copy Failed'}</span>`;
        setTimeout(() => {
            btn.innerHTML = '<span>Copy Link</span>';
        }, 3000);
    }
    showUiToast(copied ? 'Link copied — open in Chrome, Edge, or Brave.' : 'Copy failed — copy the URL from the address bar.', copied ? 'success' : 'warn');
}

function setPermBadgeState(badgeId, state, labelText) {
    const el = document.getElementById(badgeId);
    if (!el) return;
    el.className = `perm-status-pill perm-${state}`;
    el.textContent = labelText;
}

const LOGGED_IN_SESSION_PATTERNS = [
    /\b(?:already|currently|existing)\s+(?:logged|signed)\s*-?\s*in\b/i,
    /\b(?:logged|signed)\s*-?\s*in\s+(?:account|session|profile|browser|tab|user|mail|email|gmail|site|app)\b/i,
    /\buse\s+(?:the\s+)?(?:already\s+)?(?:logged|signed)\s*-?\s*in\b/i,
    /\bfrom\s+(?:my|the)\s+(?:already\s+)?(?:logged|signed)\s*-?\s*in\b/i,
    /\buse\s+my\s+(?:existing\s+|current\s+)?(?:account|session|login|profile)\b/i,
    /\b(?:in|on|using|use)\s+(?:this|that|the\s+same|current|my|open)\s+(?:specific\s+)?(?:chrome|edge|brave|browser)\b/i,
    /\balready\s+(?:logged|signed)\b/i,
];

function taskRequiresLoggedInSession(taskText) {
    const cleaned = String(taskText || '').trim();
    if (!cleaned) return false;
    return LOGGED_IN_SESSION_PATTERNS.some((pattern) => pattern.test(cleaned));
}

function getMissingRunPermissionsSync(options = {}) {
    if (!isRemoteHosted()) {
        return [];
    }
    const requireExtension = Boolean(options && options.requireExtension);
    const missing = [];
    if (!extensionConnected && (!cloudBrowserAvailable || requireExtension)) {
        missing.push('extension');
    }
    if (!extensionConnected && !(cloudPermPopupGranted || safeStorageGet('web_agent_popup_granted') === '1')) {
        missing.push('popups');
    }
    if (cloudPermClipboardState === 'denied') {
        missing.push('clipboard');
    }
    return missing;
}

function buildMissingPermissionsMessage(missingList, fromRunAttempt = false, requireExtensionReason = false) {
    const steps = [];
    if (missingList.includes('extension')) {
        if (requireExtensionReason) {
            steps.push('This task needs your already logged-in browser session (Cloud Browser is a fresh guest session with no saved logins). Install the Extension above (Download .zip, Load unpacked) and refresh this page so tasks run in a real tab with your logins.');
        } else {
            steps.push('1) Install the Extension above (Download, unzip, Load unpacked) and refresh this page.');
        }
    }
    if (missingList.includes('popups')) {
        steps.push('2) Pop-ups: Click Allow Permissions (if blocked, allow in the address bar).');
    }
    if (missingList.includes('clipboard')) {
        steps.push('3) Clipboard blocked: Click the icon left of the URL → set Clipboard to Allow.');
    }
    if (requireExtensionReason && missingList.includes('extension')) {
        return steps.join(' ');
    }
    const prefix = fromRunAttempt
        ? 'Give all required permissions before starting your task: '
        : 'Still needed: ';
    return `${prefix}${steps.join(' ')}`;
}

async function syncCloudPermissionBadges() {
    const extDownloadBtn = document.getElementById('btnModalDownloadExt');
    const extCopyUrlBtn = document.getElementById('btnCopyModalExtUrl');
    const extStepsEl = document.getElementById('modalExtInstallSteps');
    const extPageCode = document.getElementById('modalExtPageCode');
    const browser = detectedClientBrowser || detectClientBrowserSync();
    const extPageUrl = browser && browser.id === 'chrome'
        ? 'chrome://extensions'
        : (browser && browser.id === 'brave' ? 'brave://extensions' : 'edge://extensions');

    if (extPageCode) {
        extPageCode.textContent = extPageUrl;
    }
    if (extensionConnected) {
        setPermBadgeState('permExtBadge', 'allowed', 'Connected');
        if (extDownloadBtn) extDownloadBtn.style.display = 'none';
        if (extCopyUrlBtn) extCopyUrlBtn.style.display = 'none';
        if (extStepsEl) extStepsEl.style.display = 'none';
    } else {
        setPermBadgeState('permExtBadge', 'pending', cloudBrowserAvailable ? 'Download Once' : 'Required');
        if (extDownloadBtn) extDownloadBtn.style.display = 'inline-flex';
        if (extCopyUrlBtn) extCopyUrlBtn.style.display = 'inline-flex';
        if (extStepsEl) extStepsEl.style.display = 'block';
    }

    const popupGranted = cloudPermPopupGranted || safeStorageGet('web_agent_popup_granted') === '1';
    if (extensionConnected) {
        setPermBadgeState('permPopupBadge', 'allowed', popupGranted ? 'Allowed' : 'Not Needed');
    } else if (popupGranted) {
        setPermBadgeState('permPopupBadge', 'allowed', 'Allowed');
    } else {
        setPermBadgeState('permPopupBadge', 'pending', 'Click Allow');
    }

    try {
        if (typeof navigator !== 'undefined' && navigator.permissions && navigator.permissions.query) {
            const clipStatus = await navigator.permissions.query({ name: 'clipboard-write' });
            if (clipStatus && clipStatus.state === 'granted') {
                cloudPermClipboardState = 'granted';
                setPermBadgeState('permClipboardBadge', 'allowed', 'Allowed');
            } else if (clipStatus && clipStatus.state === 'denied') {
                cloudPermClipboardState = 'denied';
                setPermBadgeState('permClipboardBadge', 'blocked', 'Blocked');
            } else {
                cloudPermClipboardState = 'ready';
                setPermBadgeState('permClipboardBadge', 'allowed', 'Ready');
            }
            return;
        }
    } catch (err) {
        // Some Chromium versions don't expose clipboard-write in permissions.query
    }
    cloudPermClipboardState = 'ready';
    setPermBadgeState('permClipboardBadge', 'allowed', 'Ready');
}

async function copyModalExtensionsUrl() {
    const browser = detectedClientBrowser || detectClientBrowserSync();
    const extPageUrl = browser && browser.id === 'chrome'
        ? 'chrome://extensions'
        : (browser && browser.id === 'brave' ? 'brave://extensions' : 'edge://extensions');
    const copied = await copyTextToClipboard(extPageUrl);
    const btn = document.getElementById('btnCopyModalExtUrl');
    if (btn) {
        btn.textContent = copied ? 'Copied!' : extPageUrl;
        setTimeout(() => {
            btn.textContent = 'Copy Setup URL';
        }, 2500);
    }
    showUiToast(copied ? `Copied ${extPageUrl} — paste it in a new tab.` : `Open ${extPageUrl} in a new tab.`, copied ? 'success' : 'warn');
}

function onModalExtensionDownloadClicked() {
    const browser = detectedClientBrowser || detectClientBrowserSync();
    const extPageUrl = browser && browser.id === 'chrome'
        ? 'chrome://extensions'
        : (browser && browser.id === 'brave' ? 'brave://extensions' : 'edge://extensions');
    const feedback = document.getElementById('cloudPermsFeedbackBox');
    if (feedback) {
        feedback.className = 'api-feedback-msg api-feedback-success';
        feedback.textContent = `Unzip download → open ${extPageUrl} → turn ON Developer mode → Load unpacked → select unzipped folder → refresh this tab.`;
        feedback.style.display = 'block';
    }
    firstOpenSetupAcknowledged = true;
    safeStorageSet('web_agent_setup_ext_v1', '1');
    syncAuthUi();
}

function openCloudPermissionsModal(missingPerms = null, options = {}) {
    const browser = detectedClientBrowser || detectClientBrowserSync();
    if (browser && !browser.isTestSandbox && !browser.supported) {
        openUnsupportedBrowserModal(browser);
        return;
    }
    const requireExtReason = Boolean(options && options.requireExtensionReason);
    const modal = document.getElementById('cloudPermissionsModal');
    const feedback = document.getElementById('cloudPermsFeedbackBox');
    if (feedback) {
        if (Array.isArray(missingPerms) && missingPerms.length > 0) {
            feedback.className = 'api-feedback-msg api-feedback-error';
            feedback.textContent = buildMissingPermissionsMessage(missingPerms, true, requireExtReason);
            feedback.style.display = 'block';
        } else {
            feedback.style.display = 'none';
            feedback.textContent = '';
        }
    }
    syncCloudPermissionBadges();
    if (modal) modal.style.display = 'block';
}

function closeCloudPermissionsModal(markAck = false) {
    pendingRunAfterPermissions = false;
    pendingRunRequiresExtension = false;
    if (markAck) {
        firstOpenSetupAcknowledged = true;
        safeStorageSet('web_agent_setup_ext_v1', '1');
    }
    const modal = document.getElementById('cloudPermissionsModal');
    if (modal) modal.style.display = 'none';
    syncAuthUi();
}

function canShowAuthPrompt() {
    if (currentAuthUser) return true;
    const browser = detectedClientBrowser || detectClientBrowserSync();
    if (browser && !browser.isTestSandbox && !browser.supported) {
        return false;
    }
    if (!isRemoteHosted()) {
        return true;
    }
    return Boolean(
        extensionConnected
        || cloudPermPopupGranted
        || firstOpenSetupAcknowledged
        || safeStorageGet('web_agent_setup_ext_v1') === '1'
    );
}

function syncAuthUi() {
    const area = document.getElementById('authHeaderArea');
    const loginBtn = document.getElementById('btnOpenAuthModal');
    const userPill = document.getElementById('authUserPill');
    const avatarEl = document.getElementById('authUserAvatar');
    const initialEl = document.getElementById('authUserInitial');
    const nameEl = document.getElementById('authUserNameLabel');
    const googleBtn = document.getElementById('btnContinueWithGoogle');

    const visible = canShowAuthPrompt();
    if (area) {
        area.style.display = visible ? 'flex' : 'none';
    }

    if (currentAuthUser) {
        if (loginBtn) loginBtn.style.display = 'none';
        if (userPill) userPill.style.display = 'inline-flex';
        const displayName = String(currentAuthUser.name || currentAuthUser.email || 'User');
        if (nameEl) {
            nameEl.textContent = displayName;
            nameEl.title = `${displayName} (${currentAuthUser.email || ''})`;
        }
        if (avatarEl && initialEl) {
            if (currentAuthUser.avatar_url) {
                avatarEl.src = currentAuthUser.avatar_url;
                avatarEl.style.display = 'inline-block';
                initialEl.style.display = 'none';
            } else {
                avatarEl.style.display = 'none';
                initialEl.style.display = 'inline-flex';
                initialEl.textContent = displayName.trim().charAt(0).toUpperCase() || 'U';
            }
        }
    } else {
        if (userPill) userPill.style.display = 'none';
        if (loginBtn) loginBtn.style.display = visible ? 'inline-flex' : 'none';
    }

    if (googleBtn) {
        googleBtn.title = googleOAuthEnabled
            ? 'Choose from signed-in Google accounts'
            : 'Requires GOOGLE_OAUTH_CLIENT_ID & GOOGLE_OAUTH_CLIENT_SECRET on server';
    }

    const docLocked = Boolean(authStatusKnown && !currentAuthUser);
    const lockBox = document.getElementById('documentAuthLockBox');
    const dropZone = document.getElementById('documentDropZone');
    const docToggle = document.getElementById('useAttachedDocToggle');
    if (lockBox) lockBox.style.display = docLocked ? 'flex' : 'none';
    if (dropZone) dropZone.style.display = docLocked ? 'none' : '';
    if (docToggle) {
        docToggle.disabled = docLocked;
        if (docLocked) {
            docToggle.checked = false;
        }
    }
    renderOwnApiPanel();
}

function setAuthFeedback(message, isError = true) {
    const box = document.getElementById('authFeedbackBox');
    if (!box) return;
    if (!message) {
        box.style.display = 'none';
        box.textContent = '';
        return;
    }
    box.className = `api-feedback-msg ${isError ? 'api-feedback-error' : 'api-feedback-success'}`;
    box.textContent = message;
    box.style.display = 'block';
}

function switchAuthTab(mode = 'login') {
    authModalMode = mode === 'signup' ? 'signup' : 'login';
    const isSignup = authModalMode === 'signup';
    const loginTab = document.getElementById('authTabLogin');
    const signupTab = document.getElementById('authTabSignup');
    const loginPanel = document.getElementById('authLoginPanel');
    const signupPanel = document.getElementById('authSignupPanel');
    const heading = document.getElementById('authModalHeading');

    if (loginTab) loginTab.className = `auth-tab${!isSignup ? ' active' : ''}`;
    if (signupTab) signupTab.className = `auth-tab${isSignup ? ' active' : ''}`;
    if (loginPanel) loginPanel.style.display = isSignup ? 'none' : 'flex';
    if (signupPanel) signupPanel.style.display = isSignup ? 'flex' : 'none';
    if (heading) heading.textContent = isSignup ? 'Create Web Agent Account' : 'Sign In to Web Agent';
    setAuthFeedback('', false);
}

function openAuthModal(mode = 'login') {
    const browser = detectedClientBrowser || detectClientBrowserSync();
    if (browser && !browser.isTestSandbox && !browser.supported) {
        openUnsupportedBrowserModal(browser);
        return;
    }
    const modal = document.getElementById('authModal');
    switchAuthTab(mode);
    if (modal) modal.style.display = 'block';
    const focusEl = mode === 'signup'
        ? document.getElementById('authSignupName')
        : document.getElementById('authLoginEmail');
    if (focusEl && typeof focusEl.focus === 'function') {
        focusEl.focus();
    }
}

function closeAuthModal() {
    const modal = document.getElementById('authModal');
    if (modal) modal.style.display = 'none';
    setAuthFeedback('', false);
}

function toggleAuthPasswordVisibility(inputId, btn) {
    const input = document.getElementById(inputId);
    if (!input) return;
    const isPassword = input.type === 'password';
    input.type = isPassword ? 'text' : 'password';
    if (btn) btn.textContent = isPassword ? 'Hide' : 'Show';
}

function clearDocumentAfterQuery(silentToast = false) {
    const hadDoc = Boolean(attachedDocumentState.hasDocument || attachedDocumentState.useDocument);
    attachedDocumentState = {
        hasDocument: false,
        docId: null,
        filename: '',
        sizeBytes: 0,
        lineCount: 0,
        fieldCount: 0,
        preview: '',
        rawContent: '',
        useDocument: false,
    };
    const fileInput = document.getElementById('documentFileInput');
    if (fileInput) fileInput.value = '';
    clearDocumentUploadFeedback();
    renderAttachedDocumentPanel();
    if (hadDoc && !silentToast) {
        showUiToast('Attached document permanently deleted after query completion.', 'success');
    }
}

async function fetchChatHistory() {
    if (!currentAuthUser) return;
    const threadDisplay = document.getElementById('chatThreadDisplay');
    if (!threadDisplay) return;
    try {
        const res = await fetch('/api/chat/history');
        if (!res.ok) return;
        const data = await res.json();
        const messages = Array.isArray(data.messages) ? data.messages : [];
        conversationHistoryRecords = [];
        messages.forEach((m) => {
            const txt = String(m.text || '');
            conversationHistoryRecords.push({ role: m.role === 'user' ? 'user' : 'assistant', text: txt });
        });
        if (activeChatMode === 'agent') {
            renderActiveChatThread();
        }
    } catch (err) {
        console.warn('Failed to fetch chat history:', err);
    }
}

async function onAuthenticatedUserChanged(user) {
    currentAuthUser = user || null;
    authStatusKnown = true;
    syncAuthUi();
    if (currentAuthUser) {
        await Promise.all([
            fetchTaskHistory(),
            fetchAttachedDocumentStatus(),
            fetchChatHistory(),
            fetchUserApiKeys(),
        ]);
    } else {
        lastWebAgentTask = '';
        retainedResearchOutput = '';
        conversationHistoryRecords = [];
        normalChatHistoryRecords = [];
        renderActiveChatThread();
        clearDocumentAfterQuery(true);
        hideTaskHistory();
        resetUserApiKeysState();
        renderOwnApiPanel();
        syncCurrentProviderDisplay();
        syncStandbyModelIndicator();
    }
}

async function fetchAuthSession() {
    try {
        const res = await fetch('/api/auth/me');
        if (!res.ok) {
            authStatusKnown = true;
            syncAuthUi();
            return null;
        }
        const data = await res.json();
        googleOAuthEnabled = data.google_oauth_enabled !== false;
        currentAuthUser = data.authenticated && data.user ? data.user : null;
        authStatusKnown = true;
        syncAuthUi();
        if (currentAuthUser) {
            fetchChatHistory();
            fetchUserApiKeys();
        }
        return currentAuthUser;
    } catch (err) {
        authStatusKnown = true;
        syncAuthUi();
        return null;
    }
}

async function submitAuthLogin(evt) {
    if (evt && typeof evt.preventDefault === 'function') evt.preventDefault();
    const emailInput = document.getElementById('authLoginEmail');
    const passwordInput = document.getElementById('authLoginPassword');
    const submitBtn = document.getElementById('btnSubmitLogin');
    const email = String(emailInput ? emailInput.value : '').trim();
    const password = String(passwordInput ? passwordInput.value : '');

    if (submitBtn) submitBtn.disabled = true;
    setAuthFeedback('', false);
    try {
        const res = await fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email, password }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.status === 'ok' && data.user) {
            closeAuthModal();
            await onAuthenticatedUserChanged(data.user);
            showUiToast(`Welcome back, ${data.user.name || data.user.email}!`, 'success');
            return;
        }
        if (res.status === 404 && data.code === 'ACCOUNT_NOT_FOUND') {
            switchAuthTab('signup');
            const sEmail = document.getElementById('authSignupEmail');
            const sPass = document.getElementById('authSignupPassword');
            const sName = document.getElementById('authSignupName');
            if (sEmail) sEmail.value = email;
            if (sPass) sPass.value = password;
            if (sName && typeof sName.focus === 'function') sName.focus();
            setAuthFeedback('No account found for this Gmail — enter your name below to create a new account.', false);
            return;
        }
        setAuthFeedback(data.error || 'Could not sign in. Please try again.', true);
    } catch (err) {
        setAuthFeedback(`Network error: ${err.message}`, true);
    } finally {
        if (submitBtn) submitBtn.disabled = false;
    }
}

async function submitAuthSignup(evt) {
    if (evt && typeof evt.preventDefault === 'function') evt.preventDefault();
    const nameInput = document.getElementById('authSignupName');
    const emailInput = document.getElementById('authSignupEmail');
    const passwordInput = document.getElementById('authSignupPassword');
    const submitBtn = document.getElementById('btnSubmitSignup');
    const name = String(nameInput ? nameInput.value : '').trim();
    const email = String(emailInput ? emailInput.value : '').trim();
    const password = String(passwordInput ? passwordInput.value : '');

    if (submitBtn) submitBtn.disabled = true;
    setAuthFeedback('', false);
    try {
        const res = await fetch('/api/auth/signup', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, email, password }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.status === 'ok' && data.user) {
            closeAuthModal();
            await onAuthenticatedUserChanged(data.user);
            showUiToast(`Account created! Welcome, ${data.user.name || data.user.email}.`, 'success');
            return;
        }
        if (res.status === 409 && data.code === 'EMAIL_EXISTS') {
            switchAuthTab('login');
            const lEmail = document.getElementById('authLoginEmail');
            if (lEmail) lEmail.value = email;
            setAuthFeedback(data.error || 'Account already exists. Please sign in.', true);
            return;
        }
        setAuthFeedback(data.error || 'Could not create account.', true);
    } catch (err) {
        setAuthFeedback(`Network error: ${err.message}`, true);
    } finally {
        if (submitBtn) submitBtn.disabled = false;
    }
}

function startGoogleSignIn() {
    if (typeof window === 'undefined') return;
    setAuthFeedback('', false);
    if (typeof window.open === 'function') {
        try {
            const win = window.open(
                '/api/auth/google/start?mode=popup',
                'web_agent_google_auth',
                'width=500,height=640,menubar=no,toolbar=no,status=no'
            );
            if (win && !win.closed) {
                authPopupWindow = win;
                if (typeof win.focus === 'function') win.focus();
                return;
            }
        } catch (err) {
            // Fall through to full-page redirect when popup blocked
        }
    }
    window.location.href = '/api/auth/google/start?mode=redirect';
}

async function signOutAccount() {
    try {
        await fetch('/api/auth/logout', { method: 'POST' });
    } catch (err) {
        // Ignore network faults on sign out
    }
    await onAuthenticatedUserChanged(null);
    showUiToast('Signed out.', 'success');
}

async function requestCloudBrowserPermissions() {
    const feedback = document.getElementById('cloudPermsFeedbackBox');
    const allowBtn = document.getElementById('btnAllowCloudPerms');
    if (allowBtn) allowBtn.disabled = true;

    let popupOk = extensionConnected || cloudPermPopupGranted || safeStorageGet('web_agent_popup_granted') === '1';
    if (!popupOk && typeof window !== 'undefined' && typeof window.open === 'function') {
        try {
            const testTab = window.open('about:blank', 'web_agent_perm_check', 'width=320,height=180');
            if (testTab && !testTab.closed) {
                popupOk = true;
                cloudPermPopupGranted = true;
                safeStorageSet('web_agent_popup_granted', '1');
                try { testTab.close(); } catch (err) { /* ignore */ }
            }
        } catch (err) {
            popupOk = false;
        }
    }

    if (extensionConnected) {
        setPermBadgeState('permPopupBadge', 'allowed', popupOk && (cloudPermPopupGranted || safeStorageGet('web_agent_popup_granted') === '1') ? 'Allowed' : 'Not Needed');
    } else if (!popupOk) {
        setPermBadgeState('permPopupBadge', 'blocked', 'Blocked');
    } else {
        setPermBadgeState('permPopupBadge', 'allowed', 'Allowed');
    }

    await syncCloudPermissionBadges();

    if (allowBtn) allowBtn.disabled = false;

    const missing = getMissingRunPermissionsSync({ requireExtension: pendingRunRequiresExtension });
    if (missing.length === 0) {
        const shouldAutoRun = pendingRunAfterPermissions;
        firstOpenSetupAcknowledged = true;
        safeStorageSet('web_agent_setup_ext_v1', '1');
        syncAuthUi();
        if (feedback) {
            feedback.className = 'api-feedback-msg api-feedback-success';
            feedback.textContent = extensionConnected
                ? 'All permissions granted! Ready for Real Next-Tab Mode.'
                : 'Permissions allowed! Install the extension above for Real Next-Tab Mode, or continue.';
            feedback.style.display = 'block';
        }
        if (shouldAutoRun) {
            pendingRunAfterPermissions = false;
            pendingRunRequiresExtension = false;
            closeCloudPermissionsModal(true);
            triggerBrowserWorkflow();
        } else if (extensionConnected) {
            setTimeout(() => {
                closeCloudPermissionsModal(true);
            }, 650);
        }
    } else if (feedback) {
        feedback.className = 'api-feedback-msg api-feedback-error';
        feedback.textContent = buildMissingPermissionsMessage(missing, false, pendingRunRequiresExtension);
        feedback.style.display = 'block';
    }
}

function maybeShowFirstTimeCloudPermissions() {
    if (extensionConnected || cloudPermissionsPromptShown || !isRemoteHosted()) return;
    const browser = detectedClientBrowser || detectClientBrowserSync();
    if (!browser || browser.isTestSandbox || !browser.supported) return;
    if (safeStorageGet('web_agent_setup_ext_v1') === '1') return;
    cloudPermissionsPromptShown = true;
    openCloudPermissionsModal();
}

function buildLiveLoadingHtml() {
    return '<!DOCTYPE html><html><head><meta charset="utf-8"><title>Web Agent — Live Browser</title>' +
        '<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#080a0f;color:#f1f5f9;font-family:Inter,system-ui,sans-serif;}' +
        '.box{max-width:440px;text-align:center;padding:32px;border-radius:16px;background:#0e121b;border:1px solid rgba(255,255,255,0.12);}' +
        '.spin{width:34px;height:34px;margin:0 auto 18px;border:3px solid rgba(56,189,248,0.2);border-top-color:#38bdf8;border-radius:50%;animation:s 0.9s linear infinite;}' +
        '@keyframes s{to{transform:rotate(360deg);}}h2{margin:0 0 10px;font-size:18px;}p{margin:0;color:#94a3b8;font-size:14px;line-height:1.5;}</style></head>' +
        '<body><div class="box"><div class="spin"></div><h2>Launching Cloud Browser Tab...</h2>' +
        '<p>Please wait a few seconds while the AI agent starts your live browser session.</p></div></body></html>';
}

function openLiveBrowserPlaceholderTab() {
    if (typeof window === 'undefined' || typeof window.open !== 'function') return null;
    try {
        const useHttpPlaceholder = Boolean(
            window.location && window.location.protocol && window.location.protocol.startsWith('http')
        );
        const placeholderUrl = useHttpPlaceholder ? '/live-loading' : 'about:blank';
        const win = window.open(placeholderUrl, 'web_agent_live_tab');
        if (win && !win.closed) {
            cloudPermPopupGranted = true;
            safeStorageSet('web_agent_popup_granted', '1');
            activeLiveBrowserTab = win;
            if (!useHttpPlaceholder) {
                try {
                    if (win.document && win.document.open) {
                        win.document.open();
                        win.document.write(buildLiveLoadingHtml());
                        win.document.close();
                    }
                } catch (docErr) {
                    // Ignore cross-origin document write if reusing an active live tab
                }
            }
            return win;
        }
    } catch (err) {
        // Blocked by popup blocker
    }
    return null;
}

function endLiveBrowserSession() {
    const hadLiveUrl = Boolean(activeLiveViewUrl);
    activeLiveViewUrl = '';
    const liveBtn = document.getElementById('btnOpenLiveTab');
    if (liveBtn) liveBtn.style.display = 'none';
    if (!hadLiveUrl && activeLiveBrowserTab && !activeLiveBrowserTab.closed) {
        try {
            if (typeof activeLiveBrowserTab.close === 'function') {
                activeLiveBrowserTab.close();
            }
        } catch (err) {
            // Ignore cross-origin close restrictions
        }
        activeLiveBrowserTab = null;
    }
}

function formatCleanLiveUrl(liveUrl) {
    if (!liveUrl) return '';
    try {
        const parsed = new URL(liveUrl);
        if (parsed.hostname && parsed.hostname.endsWith('browser-use.com')) {
            parsed.searchParams.set('ui', 'false');
        }
        return parsed.toString();
    } catch (err) {
        return liveUrl;
    }
}

function navigateLiveBrowserTab(liveUrl) {
    if (!liveUrl) return;
    const cleanUrl = formatCleanLiveUrl(liveUrl);
    activeLiveViewUrl = cleanUrl;
    const liveBtn = document.getElementById('btnOpenLiveTab');
    if (liveBtn) liveBtn.style.display = 'inline-flex';
    if (activeLiveBrowserTab && !activeLiveBrowserTab.closed) {
        try {
            activeLiveBrowserTab.location.href = cleanUrl;
            if (typeof activeLiveBrowserTab.focus === 'function') {
                activeLiveBrowserTab.focus();
            }
            return;
        } catch (err) {
            // Fall through to window.open
        }
    }
    if (typeof window !== 'undefined' && typeof window.open === 'function') {
        try {
            const win = window.open(cleanUrl, 'web_agent_live_tab');
            if (win) {
                activeLiveBrowserTab = win;
                if (typeof win.focus === 'function') win.focus();
            }
        } catch (err) {
            // User can click Open Live Tab button
        }
    }
}

function focusOrOpenLiveTab() {
    if (activeRunMode === 'extension' && extensionActiveTabId) {
        postToWebAgentExtension('WEB_AGENT_EXT_FOCUS_TAB', { tabId: extensionActiveTabId });
        return;
    }
    if (!activeLiveViewUrl) {
        showUiToast('Run a task first to open a live browser tab.', 'warn');
        return;
    }
    navigateLiveBrowserTab(activeLiveViewUrl);
}

function postToWebAgentExtension(type, payload = {}) {
    if (typeof window === 'undefined' || typeof window.postMessage !== 'function') {
        return false;
    }
    try {
        window.postMessage(
            { source: 'web-agent-page', type, payload },
            window.location && window.location.origin ? window.location.origin : '*'
        );
        return true;
    } catch (err) {
        return false;
    }
}

function pingWebAgentExtension() {
    postToWebAgentExtension('WEB_AGENT_EXT_PING', { ts: Date.now() });
}

function resetTaskControlsToIdle(succeededOutcome, recordOnServerIfNeeded = false) {
    isTaskRunning = false;
    isStoppingTask = false;
    const finishedTaskText = lastExtensionTaskDirective;
    lastExtensionTaskDirective = '';
    activeRunMode = 'server';
    extensionActiveTabId = null;
    const card = document.getElementById('humanVerificationCard');
    if (card) card.style.display = 'none';
    hideMissingInfoWarningCard();
    const triggerTaskButton = document.getElementById('startExecutionButton');
    const stopTaskButton = document.getElementById('stopExecutionButton');
    const liveTabBtn = document.getElementById('btnOpenLiveTab');
    if (triggerTaskButton) {
        triggerTaskButton.disabled = false;
        triggerTaskButton.innerHTML = `${SVG_ICONS.play}<span>Run Task</span>`;
    }
    if (stopTaskButton) {
        stopTaskButton.disabled = true;
        stopTaskButton.innerHTML = `${SVG_ICONS.stop}<span>Stop</span>`;
    }
    if (liveTabBtn && !activeLiveViewUrl) {
        liveTabBtn.style.display = 'none';
    }
    if (typeof succeededOutcome === 'boolean') {
        if (recordOnServerIfNeeded && currentAuthUser && finishedTaskText) {
            fetch('/api/history', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ task: finishedTaskText, succeeded: succeededOutcome }),
            }).catch(() => {}).finally(() => fetchTaskHistory());
        } else {
            fetchTaskHistory();
        }
    }
}

function handleExtensionWindowMessage(event) {
    if (typeof window === 'undefined') return;
    if (event.source === authPopupWindow || (window.location && event.origin === window.location.origin)) {
        const authData = event.data;
        if (authData && typeof authData === 'object') {
            if (authData.type === 'WEB_AGENT_AUTH_SUCCESS' && authData.user) {
                authPopupWindow = null;
                closeAuthModal();
                onAuthenticatedUserChanged(authData.user);
                showUiToast(`Signed in with Google as ${authData.user.name || authData.user.email}`, 'success');
                return;
            }
            if (authData.type === 'WEB_AGENT_AUTH_ERROR') {
                authPopupWindow = null;
                setAuthFeedback(authData.error || 'Google sign-in failed.', true);
                return;
            }
        }
    }
    if (event.source !== window) return;
    const data = event.data;
    if (!data || typeof data !== 'object' || data.source !== 'web-agent-extension') return;

    if (data.type === 'WEB_AGENT_EXT_READY' || data.type === 'WEB_AGENT_EXT_PONG') {
        const wasConnected = extensionConnected;
        extensionConnected = true;
        extensionVersion = String(data.version || extensionVersion || '1.0.0');
        const missing = isRemoteHosted() ? getMissingRunPermissionsSync() : [];
        if (missing.length === 0) {
            const shouldAutoRun = pendingRunAfterPermissions;
            closeCloudPermissionsModal(false);
            if (shouldAutoRun) {
                triggerBrowserWorkflow();
            }
        } else {
            syncCloudPermissionBadges();
        }
        syncAuthUi();
        if (!wasConnected) {
            applyClientBrowserUi();
            refreshOpenBrowserStatus();
        }
        return;
    }

    if (data.type !== 'WEB_AGENT_EXT_EVENT') return;
    const eventType = String(data.eventType || '');
    const payload = data.payload && typeof data.payload === 'object' ? data.payload : {};

    if (activeRunMode !== 'extension' && eventType !== 'EXT_STARTED') {
        return;
    }

    const activeBrowserName = getActiveBrowserLabel();
    if (eventType === 'EXT_STARTED') {
        activeRunMode = 'extension';
        appendLogItem('Extension active — opening a real browser tab directly next to Web Agent...', 'entry-status');
    } else if (eventType === 'EXT_STATUS') {
        if (payload.tabId) {
            extensionActiveTabId = payload.tabId;
            const liveTabBtn = document.getElementById('btnOpenLiveTab');
            if (liveTabBtn) {
                liveTabBtn.style.display = 'inline-flex';
                liveTabBtn.textContent = 'Switch to Working Tab ↗';
            }
        }
    } else if (eventType === 'EXT_MODEL') {
        updateActiveModelDisplay(payload);
    } else if (eventType === 'EXT_LOG') {
        if (payload.message) {
            const msg = String(payload.message);
            const cls = msg.startsWith('[WARN]') ? 'entry-warn'
                : msg.startsWith('[ERROR]') ? 'entry-err'
                : msg.startsWith('[ACTION]') || msg.startsWith('[TAB]') || msg.startsWith('[RESUME]') ? 'entry-status'
                : '';
            appendLogItem(msg, cls);
        }
    } else if (eventType === 'EXT_VERIFICATION_REQUIRED') {
        const card = document.getElementById('humanVerificationCard');
        const promptDesc = document.getElementById('verificationPromptMessage');
        const confirmBtn = document.getElementById('btnConfirmVerification');
        if (card) {
            card.style.display = 'block';
            card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
        if (promptDesc) {
            const challengeReason = payload.reason || 'Verification required.';
            promptDesc.innerHTML = `<strong>${escapeHtml(challengeReason)}</strong> Complete in your adjacent <strong>${escapeHtml(activeBrowserName)}</strong> tab, then click <strong>Done</strong>.`;
        }
        if (confirmBtn) {
            confirmBtn.disabled = false;
            confirmBtn.innerHTML = `${SVG_ICONS.check}<span>Done</span>`;
        }
        appendLogItem(`[Verification Required] ${payload.reason || 'Complete verification in the open tab.'}`, 'entry-warn');
    } else if (eventType === 'EXT_MISSING_INFO_REQUIRED') {
        const card = document.getElementById('missingInfoWarningCard');
        const fieldsEl = document.getElementById('missingInfoFieldsText');
        const promptDesc = document.getElementById('missingInfoPromptMessage');
        const continueBtn = document.getElementById('btnContinueMissingInfo');
        const detail = String(payload.prompt || payload.reason || 'Required information is missing from your attached document.');
        if (fieldsEl) {
            fieldsEl.style.display = 'block';
            fieldsEl.textContent = detail;
        }
        if (promptDesc) {
            promptDesc.innerHTML = `Fill the requested field(s) in your adjacent <strong>${escapeHtml(activeBrowserName)}</strong> tab and click <strong>Continue</strong>.`;
        }
        if (continueBtn) {
            continueBtn.disabled = false;
            continueBtn.innerHTML = `${SVG_ICONS.play}<span>Continue</span>`;
        }
        if (card) {
            card.style.display = 'block';
            card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
        appendLogItem(`[Missing Info] ${detail}`, 'entry-warn');
    } else if (eventType === 'EXT_DONE') {
        const resultText = String(payload.result || 'Task completed.');
        const succeeded = payload.succeeded !== false;
        retainedResearchOutput = resultText;
        const summaryDisplayCard = document.getElementById('summaryDisplayCard');
        const summaryContentContainer = document.getElementById('summaryContentContainer');
        const statusHeadingElement = document.getElementById('summaryStatusHeading');
        if (summaryDisplayCard) summaryDisplayCard.style.display = 'flex';
        if (summaryContentContainer) summaryContentContainer.innerHTML = renderSafeMarkdown(resultText);
        if (statusHeadingElement) {
            if (succeeded) {
                statusHeadingElement.innerHTML = `${SVG_ICONS.check}<span>Task Completed Successfully</span>`;
                statusHeadingElement.style.color = '#38bdf8';
            } else {
                statusHeadingElement.innerHTML = '<span>Task Finished with Notice</span>';
                statusHeadingElement.style.color = '#fbbf24';
            }
        }
        appendLogItem(`Completed in ${payload.steps || 1} step(s).`, 'entry-status');
        if (payload.documentConsumed) {
            clearDocumentAfterQuery(false);
        }
        resetTaskControlsToIdle(succeeded, !payload.recordedOnServer);
    } else if (eventType === 'EXT_STOPPED') {
        appendLogItem(payload.result || 'Task stopped by user.', 'entry-err');
        if (payload.documentConsumed) {
            clearDocumentAfterQuery(false);
        }
        resetTaskControlsToIdle(false, true);
    } else if (eventType === 'EXT_ERROR') {
        appendLogItem(payload.error || 'Extension execution failed.', 'entry-err');
        if (payload.documentConsumed) {
            clearDocumentAfterQuery(false);
        }
        resetTaskControlsToIdle(false, true);
    }
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('message', handleExtensionWindowMessage);
}

function applyClientBrowserUi() {
    const browser = detectedClientBrowser || detectClientBrowserSync();
    const unsupportedBanner = document.getElementById('unsupportedBrowserBanner');
    const unsupportedTitle = document.getElementById('unsupportedBrowserTitle');
    const unsupportedMessage = document.getElementById('unsupportedBrowserMessage');
    const navBadge = document.getElementById('navBrowserBadge');
    const identityPill = document.getElementById('browserIdentityPill');
    const identityDot = document.getElementById('browserIdentityDot');
    const identityText = document.getElementById('browserIdentityText');
    const composerHint = document.getElementById('composerBrowserHint');
    const openBrowserLabel = document.getElementById('useOpenBrowserLabel');
    const openBrowserCheckbox = document.getElementById('useOpenBrowserCheckbox');
    const startBtn = document.getElementById('startExecutionButton');
    const noticeTitleText = document.getElementById('openBrowserTitleText');
    const copyBtn = document.getElementById('btnCopyEdgeInspect');
    const inspectCode = document.getElementById('inspectUrlCode');
    const warningLead = document.getElementById('permissionWarningLead');
    const stepsList = document.getElementById('permissionStepsList');

    if (browser.isTestSandbox) {
        return;
    }

    if (!browser.supported) {
        if (navBadge) navBadge.textContent = 'Unsupported';
        if (identityPill) identityPill.className = 'pill pill-unsupported';
        if (identityDot) identityDot.className = 'status-dot dot-rose';
        if (identityText) identityText.textContent = `Unsupported: ${browser.name}`;
        if (unsupportedBanner) unsupportedBanner.style.display = 'flex';
        if (unsupportedTitle) {
            unsupportedTitle.textContent = `${browser.name} not supported`;
        }
        if (unsupportedMessage) {
            unsupportedMessage.innerHTML = browser.isMobile
                ? `Mobile (${escapeHtml(browser.name)}) not supported. Use <strong>Chrome</strong>, <strong>Edge</strong>, or <strong>Brave</strong> on desktop.`
                : `<strong>${escapeHtml(browser.name)}</strong> is not supported. Use <strong>Chrome</strong>, <strong>Edge</strong>, or <strong>Brave</strong>.`;
        }
        if (openBrowserCheckbox) {
            if (openBrowserCheckbox.checked && openBrowserCheckbox.dataset) {
                openBrowserCheckbox.dataset.restoreChecked = '1';
            }
            openBrowserCheckbox.checked = false;
            openBrowserCheckbox.disabled = true;
        }
        if (startBtn && !isTaskRunning) {
            startBtn.disabled = true;
            startBtn.title = 'Switch to Google Chrome, Microsoft Edge, or Brave to run browser tasks';
        }
        const noticeBox = document.getElementById('openBrowserSetupNotice');
        if (noticeBox) noticeBox.style.display = 'none';
        syncAuthUi();
        openUnsupportedBrowserModal(browser);
        return;
    }

    if (typeof document !== 'undefined' && document.documentElement && document.documentElement.classList) {
        document.documentElement.classList.remove('unsupported-browser-boot');
    }
    const unsupportedModal = document.getElementById('unsupportedBrowserModal');
    if (unsupportedModal) unsupportedModal.style.display = 'none';
    if (unsupportedBanner) unsupportedBanner.style.display = 'none';
    if (openBrowserCheckbox) {
        openBrowserCheckbox.disabled = false;
        if (openBrowserCheckbox.dataset && openBrowserCheckbox.dataset.restoreChecked === '1') {
            openBrowserCheckbox.checked = true;
            delete openBrowserCheckbox.dataset.restoreChecked;
        }
    }
    if (startBtn && !isTaskRunning) {
        startBtn.disabled = false;
        startBtn.title = 'Start browser task';
    }

    const remoteHosted = isRemoteHosted();
    const cloudNote = document.getElementById('cloudReadyNote');
    const permsBtn = document.getElementById('btnOpenCloudPerms');
    const recheckBtn = document.getElementById('btnRecheckBrowserStatus');
    const downloadExtBtn = document.getElementById('btnDownloadExtension');
    const instructions = document.getElementById('openBrowserInstructions');

    if (navBadge) {
        navBadge.textContent = extensionConnected
            ? `${browser.shortName} · Extension`
            : (remoteHosted ? `${browser.shortName} · Cloud` : browser.shortName);
    }
    if (identityPill) identityPill.className = 'pill pill-edge';
    if (identityDot) identityDot.className = extensionConnected ? 'status-dot dot-emerald' : 'status-dot dot-sky';
    if (identityText) {
        identityText.textContent = extensionConnected
            ? `${browser.name} (Extension)`
            : (remoteHosted ? `${browser.name} (Cloud)` : browser.name);
    }
    if (composerHint) {
        composerHint.textContent = '';
    }
    if (openBrowserLabel) {
        openBrowserLabel.textContent = extensionConnected
            ? `Real Next Tab (${browser.shortName})`
            : (remoteHosted ? 'Open Live Browser Tab' : `Use Open ${browser.name}`);
    }
    if (noticeTitleText) {
        noticeTitleText.textContent = extensionConnected
            ? `Browser Extension · ${browser.name}`
            : (remoteHosted ? `Browser Companion · ${browser.name}` : `${browser.name} Setup`);
    }
    if (downloadExtBtn) {
        downloadExtBtn.style.display = 'none';
    }
    if (cloudNote) {
        if (extensionConnected) {
            cloudNote.style.display = 'block';
            cloudNote.textContent = 'Extension connected — tasks run in an adjacent tab with your logins.';
        } else {
            cloudNote.style.display = remoteHosted ? 'block' : 'none';
            cloudNote.textContent = 'Guest Cloud Browser ready (no saved logins) — open Permissions to install Extension (.zip) once for real tabs with your logins.';
        }
    }
    if (permsBtn) permsBtn.style.display = remoteHosted ? 'inline-flex' : 'none';
    if (recheckBtn) recheckBtn.style.display = 'inline-flex';
    if (instructions && extensionConnected) instructions.style.display = 'none';
    syncAuthUi();

    if (!remoteHosted) {
        if (copyBtn && !copyBtn.textContent.startsWith('Copied!')) {
            copyBtn.textContent = 'Copy Link';
        }
        if (inspectCode) {
            inspectCode.textContent = browser.inspectUrl;
        }
        if (warningLead) {
            warningLead.innerHTML = '';
        }
        if (stepsList) {
            stepsList.innerHTML = `
                <li>Copy <code>${escapeHtml(browser.inspectUrl)}</code></li>
                <li>Open new tab, paste &amp; press <strong>Enter</strong></li>
                <li>Enable <strong>Allow remote debugging</strong></li>
                <li>Run task &amp; click <strong>Allow</strong></li>
            `;
        }
    }
}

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
    if (historyItems && historyItems.length > 0 && !lastWebAgentTask) {
        lastWebAgentTask = String(historyItems[0].task || '').trim();
    }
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
let cachedKeyConfigured = {};
let isServerlessHost = false;
let userApiKeysState = {
    authenticated: false,
    use_own_api: false,
    has_all_required: false,
    missing_required: ['gemini', 'groq', 'openrouter'],
    provider_counts: { gemini: 0, groq: 0, openrouter: 0, openai: 0, anthropic: 0 },
    keys: [],
};

const providerPortalMap = {
    openrouter: 'https://openrouter.ai/keys',
    gemini: 'https://aistudio.google.com/app/apikey',
    groq: 'https://console.groq.com/keys',
    openai: 'https://platform.openai.com/api-keys',
    anthropic: 'https://console.anthropic.com/settings/keys',
};

function resetUserApiKeysState() {
    userApiKeysState = {
        authenticated: false,
        use_own_api: false,
        has_all_required: false,
        missing_required: ['gemini', 'groq', 'openrouter'],
        provider_counts: { gemini: 0, groq: 0, openrouter: 0, openai: 0, anthropic: 0 },
        keys: [],
    };
}

function applyUserApiKeysPayload(data) {
    if (!data || typeof data !== 'object') return;
    userApiKeysState = {
        authenticated: Boolean(data.authenticated),
        use_own_api: Boolean(data.use_own_api),
        has_all_required: Boolean(data.has_all_required),
        missing_required: Array.isArray(data.missing_required) ? data.missing_required : ['gemini', 'groq', 'openrouter'],
        provider_counts: (data.provider_counts && typeof data.provider_counts === 'object')
            ? data.provider_counts
            : { gemini: 0, groq: 0, openrouter: 0, openai: 0, anthropic: 0 },
        keys: Array.isArray(data.keys) ? data.keys : [],
    };
    renderOwnApiPanel();
    syncCurrentProviderDisplay();
    syncStandbyModelIndicator();
}

async function fetchUserApiKeys() {
    try {
        const res = await fetch('/api/user-keys');
        if (!res.ok) return;
        const data = await res.json();
        if (data.auth_required || !data.authenticated) {
            resetUserApiKeysState();
            renderOwnApiPanel();
            syncCurrentProviderDisplay();
            syncStandbyModelIndicator();
            return;
        }
        applyUserApiKeysPayload(data);
    } catch (err) {
        console.warn('Failed to fetch user API keys:', err);
    }
}

function renderOwnApiPanel() {
    const toggle = document.getElementById('useOwnApiToggle');
    const stateBadge = document.getElementById('ownApiStateBadge');
    const lockNotice = document.getElementById('apiAuthLockNotice');
    const listWrap = document.getElementById('userAddedApiKeysSection');
    const listEl = document.getElementById('userAddedApiKeysList');

    const isOwnOn = Boolean(currentAuthUser && userApiKeysState.use_own_api);
    if (toggle) {
        toggle.checked = isOwnOn;
    }
    if (stateBadge) {
        stateBadge.className = `doc-state-badge ${isOwnOn ? 'state-on' : 'state-off'}`;
        stateBadge.textContent = isOwnOn ? 'ON · Your APIs Only' : 'OFF · Default Server';
    }
    if (lockNotice) {
        const showLock = Boolean(authStatusKnown && !currentAuthUser);
        lockNotice.style.display = showLock ? 'flex' : 'none';
    }

    const counts = userApiKeysState.provider_counts || {};
    [
        ['gemini', 'reqKeyChipGemini', 'Gemini'],
        ['groq', 'reqKeyChipGroq', 'Groq'],
        ['openrouter', 'reqKeyChipOpenrouter', 'OpenRouter'],
    ].forEach(([pid, chipId, label]) => {
        const chip = document.getElementById(chipId);
        if (!chip) return;
        const ready = Boolean(currentAuthUser && (counts[pid] || 0) > 0);
        chip.className = `own-req-chip${ready ? ' is-ready' : ''}`;
        chip.textContent = ready ? `✓ ${label}${counts[pid] > 1 ? ` (${counts[pid]})` : ''}` : label;
    });

    if (listWrap && listEl) {
        const items = (currentAuthUser && Array.isArray(userApiKeysState.keys)) ? userApiKeysState.keys : [];
        if (items.length === 0) {
            listWrap.style.display = 'none';
            listEl.innerHTML = '';
        } else {
            listWrap.style.display = 'flex';
            listEl.innerHTML = '';
            items.forEach((item) => {
                const row = document.createElement('div');
                row.className = 'user-key-row';

                const meta = document.createElement('div');
                meta.className = 'user-key-meta';
                const provEl = document.createElement('span');
                provEl.className = 'user-key-provider';
                provEl.textContent = item.provider_label || item.provider || '';
                const maskEl = document.createElement('span');
                maskEl.className = 'user-key-masked';
                maskEl.textContent = item.masked || '••••••';
                meta.appendChild(provEl);
                meta.appendChild(maskEl);

                const actions = document.createElement('div');
                actions.className = 'user-key-actions';

                const testBtn = document.createElement('button');
                testBtn.type = 'button';
                testBtn.className = 'btn btn-subtle';
                testBtn.textContent = 'Test';
                testBtn.addEventListener('click', () => testSavedUserKey(item.id, testBtn));

                const delBtn = document.createElement('button');
                delBtn.type = 'button';
                delBtn.className = 'btn btn-danger-subtle';
                delBtn.textContent = 'Remove';
                delBtn.addEventListener('click', () => deleteUserApiKey(item.id));

                actions.appendChild(testBtn);
                actions.appendChild(delBtn);
                row.appendChild(meta);
                row.appendChild(actions);
                listEl.appendChild(row);
            });
        }
    }
}

function selectNextMissingRequiredProvider() {
    const select = document.getElementById('apiProviderSelect');
    if (!select) return;
    const missing = Array.isArray(userApiKeysState.missing_required) ? userApiKeysState.missing_required : [];
    if (missing.length > 0 && missing[0] !== select.value) {
        select.value = missing[0];
        syncCurrentProviderDisplay();
    }
}

async function onOwnApiToggleChanged() {
    const toggle = document.getElementById('useOwnApiToggle');
    const feedbackBox = document.getElementById('apiFeedbackBox');
    if (!toggle) return;
    const wantEnable = Boolean(toggle.checked);

    if (!currentAuthUser) {
        toggle.checked = false;
        if (feedbackBox) {
            feedbackBox.className = 'api-feedback-msg api-feedback-error';
            feedbackBox.textContent = 'Sign in or create an account to use your own API keys.';
            feedbackBox.style.display = 'block';
        }
        openAuthModal('login');
        showUiToast('Sign in to use your own API keys.', 'warn');
        return;
    }

    if (wantEnable && !userApiKeysState.has_all_required) {
        toggle.checked = false;
        const missingLabels = (userApiKeysState.missing_required || []).map((p) => (
            p === 'gemini' ? 'Google Gemini' : (p === 'groq' ? 'Groq' : 'OpenRouter')
        ));
        if (feedbackBox) {
            feedbackBox.className = 'api-feedback-msg api-feedback-error';
            feedbackBox.textContent = `Add all 3 required keys (Gemini, Groq, OpenRouter) before turning ON. Missing: ${missingLabels.join(', ')}.`;
            feedbackBox.style.display = 'block';
        }
        selectNextMissingRequiredProvider();
        renderOwnApiPanel();
        return;
    }

    toggle.disabled = true;
    try {
        const res = await fetch('/api/user-keys/toggle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ enabled: wantEnable }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.status === 401 || data.auth_required) {
            toggle.checked = false;
            openAuthModal('login');
            return;
        }
        if (!res.ok || !data.success) {
            toggle.checked = false;
            if (feedbackBox) {
                feedbackBox.className = 'api-feedback-msg api-feedback-error';
                feedbackBox.textContent = data.error || 'Could not update Use My Own API toggle.';
                feedbackBox.style.display = 'block';
            }
            renderOwnApiPanel();
            return;
        }
        applyUserApiKeysPayload(data);
        if (feedbackBox) {
            feedbackBox.className = 'api-feedback-msg api-feedback-success';
            feedbackBox.textContent = data.use_own_api
                ? 'Use My Own API is ON — requests now use only your saved API keys.'
                : 'Use My Own API is OFF — using default server APIs.';
            feedbackBox.style.display = 'block';
        }
    } catch (err) {
        toggle.checked = Boolean(userApiKeysState.use_own_api);
        if (feedbackBox) {
            feedbackBox.className = 'api-feedback-msg api-feedback-error';
            feedbackBox.textContent = `Network error: ${err.message}`;
            feedbackBox.style.display = 'block';
        }
    } finally {
        toggle.disabled = false;
    }
}

async function testSavedUserKey(keyId, btnEl) {
    const feedbackBox = document.getElementById('apiFeedbackBox');
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.textContent = '...';
    }
    try {
        const res = await fetch('/api/user-keys/test', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: keyId }),
        });
        const data = await res.json().catch(() => ({}));
        if (feedbackBox) {
            feedbackBox.className = `api-feedback-msg ${res.ok && data.success ? 'api-feedback-success' : 'api-feedback-error'}`;
            feedbackBox.textContent = (res.ok && data.success) ? 'api test success' : (data.error || 'API validation failed');
            feedbackBox.style.display = 'block';
        }
    } catch (err) {
        if (feedbackBox) {
            feedbackBox.className = 'api-feedback-msg api-feedback-error';
            feedbackBox.textContent = `Network error: ${err.message}`;
            feedbackBox.style.display = 'block';
        }
    } finally {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.textContent = 'Test';
        }
    }
}

async function deleteUserApiKey(keyId) {
    const feedbackBox = document.getElementById('apiFeedbackBox');
    try {
        const res = await fetch(`/api/user-keys/${encodeURIComponent(keyId)}`, { method: 'DELETE' });
        const data = await res.json().catch(() => ({}));
        if (res.status === 401 || data.auth_required) {
            openAuthModal('login');
            return;
        }
        if (!res.ok || !data.success) {
            if (feedbackBox) {
                feedbackBox.className = 'api-feedback-msg api-feedback-error';
                feedbackBox.textContent = data.error || 'Failed to remove API key.';
                feedbackBox.style.display = 'block';
            }
            return;
        }
        applyUserApiKeysPayload(data);
        if (feedbackBox) {
            feedbackBox.className = `api-feedback-msg ${data.auto_disabled_toggle ? 'api-feedback-error' : 'api-feedback-success'}`;
            feedbackBox.textContent = data.auto_disabled_toggle
                ? 'Key removed. Use My Own API turned OFF (missing required key) — using default server API.'
                : 'API key removed.';
            feedbackBox.style.display = 'block';
        }
    } catch (err) {
        if (feedbackBox) {
            feedbackBox.className = 'api-feedback-msg api-feedback-error';
            feedbackBox.textContent = `Network error: ${err.message}`;
            feedbackBox.style.display = 'block';
        }
    }
}

async function fetchEnvKeys() {
    try {
        const response = await fetch('/api/keys');
        if (response.ok) {
            const keysData = await response.json();
            cachedEnvKeys = { ...cachedEnvKeys, ...keysData };
            cachedKeyConfigured = (keysData && keysData.configured && typeof keysData.configured === 'object')
                ? keysData.configured
                : {};
            isServerlessHost = Boolean(keysData && keysData.serverless);
            syncCurrentProviderDisplay();
            syncStandbyModelIndicator();
        }
    } catch (err) {
        console.warn('Failed to load keys from env:', err);
    }
}

function hasConfiguredProvider(providerId) {
    if (currentAuthUser && userApiKeysState.use_own_api) {
        const counts = userApiKeysState.provider_counts || {};
        return Boolean((counts[providerId] || 0) > 0);
    }
    return Boolean(cachedEnvKeys[providerId] || cachedKeyConfigured[providerId]);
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
    const ownPrefix = Boolean(currentAuthUser && userApiKeysState.use_own_api);
    const tag = ownPrefix ? 'Own API' : 'Ready';
    if (hasConfiguredProvider('gemini')) return { provider: 'gemini', label: 'Google Gemini', short: `${tag}: Gemini` };
    if (hasConfiguredProvider('groq')) return { provider: 'groq', label: 'Groq', short: `${tag}: Groq` };
    if (hasConfiguredProvider('openrouter')) return { provider: 'openrouter', label: 'OpenRouter', short: `${tag}: OpenRouter` };
    if (hasConfiguredProvider('openai')) return { provider: 'openai', label: 'OpenAI', short: `${tag}: OpenAI` };
    if (hasConfiguredProvider('anthropic')) return { provider: 'anthropic', label: 'Anthropic Claude', short: `${tag}: Anthropic` };
    return { provider: '', label: 'Initializing', short: 'No API Key' };
}

function syncStandbyModelIndicator() {
    if (isTaskRunning) return;
    const configured = [];
    if (hasConfiguredProvider('gemini')) configured.push('Gemini');
    if (hasConfiguredProvider('groq')) configured.push('Groq');
    if (hasConfiguredProvider('openrouter')) configured.push('OpenRouter');
    const ownSuffix = (currentAuthUser && userApiKeysState.use_own_api) ? ' (Yours)' : '';

    const chainPill = document.getElementById('engineChainPill');
    if (chainPill) {
        if (configured.length > 0) {
            chainPill.innerHTML = `${SVG_ICONS.bolt}<span>${escapeHtml(configured.join(' · ') + ownSuffix)}</span>`;
        } else if (hasConfiguredProvider('openai') || hasConfiguredProvider('anthropic')) {
            const single = hasConfiguredProvider('openai') ? 'OpenAI' : 'Anthropic';
            chainPill.innerHTML = `${SVG_ICONS.bolt}<span>${escapeHtml(single + ownSuffix)}</span>`;
        } else {
            chainPill.innerHTML = `${SVG_ICONS.bolt}<span>No Engine</span>`;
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

    const currentProvider = select.value || 'gemini';
    const savedKey = (!currentAuthUser && !isRemoteHosted() && !isServerlessHost) ? (cachedEnvKeys[currentProvider] || '') : '';
    const userCount = (currentAuthUser && userApiKeysState.provider_counts) ? (userApiKeysState.provider_counts[currentProvider] || 0) : 0;

    if (!isRemoteHosted() && !isServerlessHost && !currentAuthUser) {
        input.value = savedKey;
    }

    if (portalLink && providerPortalMap[currentProvider]) {
        portalLink.href = providerPortalMap[currentProvider];
    }

    if (statusTag) {
        if (userCount > 0) {
            statusTag.className = 'env-tag-badge badge-set';
            statusTag.textContent = `Saved (${userCount})`;
        } else if (savedKey) {
            statusTag.className = 'env-tag-badge badge-set';
            statusTag.textContent = 'Set in .env';
        } else if (cachedKeyConfigured[currentProvider]) {
            statusTag.className = 'env-tag-badge badge-set';
            statusTag.textContent = 'Configured on Server';
        } else {
            statusTag.className = 'env-tag-badge badge-empty';
            statusTag.textContent = (isServerlessHost || isRemoteHosted()) ? 'Not configured' : 'Not in .env';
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
        if (currentAuthUser) {
            fetchUserApiKeys();
        } else {
            renderOwnApiPanel();
        }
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

    const useAccountStorage = Boolean(currentAuthUser || isRemoteHosted() || isServerlessHost);
    if (useAccountStorage && !currentAuthUser) {
        feedbackBox.className = 'api-feedback-msg api-feedback-error';
        feedbackBox.textContent = 'Please sign in or create an account to save your own API keys.';
        feedbackBox.style.display = 'block';
        openAuthModal('login');
        return;
    }

    setBtn.disabled = true;
    const originalText = setBtn.innerHTML;
    setBtn.innerHTML = '<span>Adding...</span>';

    try {
        if (useAccountStorage) {
            const response = await fetch('/api/user-keys', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ provider, key }),
            });
            const result = await response.json().catch(() => ({}));
            if (response.status === 401 || result.auth_required) {
                feedbackBox.className = 'api-feedback-msg api-feedback-error';
                feedbackBox.textContent = result.error || 'Please sign in to save your own API keys.';
                feedbackBox.style.display = 'block';
                openAuthModal('login');
                return;
            }
            if (response.ok && result.success) {
                applyUserApiKeysPayload(result);
                input.value = '';
                selectNextMissingRequiredProvider();
                feedbackBox.className = 'api-feedback-msg api-feedback-success';
                const extraHint = (result.has_all_required && !result.use_own_api)
                    ? ' All 3 required keys added — turn ON "Use My Own API" above to activate them.'
                    : '';
                feedbackBox.textContent = `${result.message || 'API key added.'}${extraHint}`;
                feedbackBox.style.display = 'block';
            } else {
                feedbackBox.className = 'api-feedback-msg api-feedback-error';
                feedbackBox.textContent = result.error || 'Failed to add API key.';
                feedbackBox.style.display = 'block';
            }
            return;
        }

        const response = await fetch('/api/save-key', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ provider, key }),
        });

        const result = await response.json().catch(() => ({}));

        if (response.ok && result.success) {
            cachedEnvKeys[provider] = key;
            sessionOverrideApiKeys[provider] = key;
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
        const supported = detectedClientBrowser.isTestSandbox || detectedClientBrowser.supported;
        noticeBox.style.display = (supported && (useOpen || isRemoteHosted())) ? 'flex' : 'none';
    }

    if ((useOpen || isRemoteHosted()) && (detectedClientBrowser.isTestSandbox || detectedClientBrowser.supported)) {
        refreshOpenBrowserStatus();
    }
}

async function refreshOpenBrowserStatus() {
    const badge = document.getElementById('openBrowserStatusBadge');
    const copyBtn = document.getElementById('btnCopyEdgeInspect');
    const openInspectBtn = document.getElementById('btnOpenBrowserInspect');
    const instructions = document.getElementById('openBrowserInstructions');
    const cloudNote = document.getElementById('cloudReadyNote');
    const permsBtn = document.getElementById('btnOpenCloudPerms');
    const liveTabBtn = document.getElementById('btnOpenLiveTab');
    const downloadExtBtn = document.getElementById('btnDownloadExtension');
    const stepsList = document.getElementById('permissionStepsList');
    if (!badge) return;

    const browser = detectedClientBrowser || detectClientBrowserSync();
    const browserLabel = getActiveBrowserLabel();
    const inspectUrl = getActiveInspectUrl();
    const querySuffix = browser.id ? `?browser=${encodeURIComponent(browser.id)}` : '';

    if (extensionConnected) {
        if (copyBtn) copyBtn.style.display = 'none';
        if (openInspectBtn) openInspectBtn.style.display = 'none';
        if (instructions) instructions.style.display = 'none';
        if (downloadExtBtn) downloadExtBtn.style.display = 'none';
        if (permsBtn) permsBtn.style.display = isRemoteHosted() ? 'inline-flex' : 'none';
        if (cloudNote) {
            cloudNote.style.display = 'block';
            cloudNote.textContent = `Extension v${extensionVersion || '1.0.0'} connected — tasks open a real ${browserLabel} tab right next to Web Agent.`;
        }
        if (liveTabBtn) liveTabBtn.style.display = extensionActiveTabId ? 'inline-flex' : 'none';
        badge.className = 'open-browser-status-badge status-ready';
        badge.textContent = `Ready: Real Next-Tab Mode`;
        return;
    }

    badge.className = 'open-browser-status-badge status-pending';
    badge.textContent = isRemoteHosted() ? 'Checking Extension / Cloud...' : `Checking ${browserLabel}...`;

    if (isRemoteHosted()) {
        pingWebAgentExtension();
        try {
            const serverRes = await fetch(`/api/browser-status${querySuffix}`);
            if (serverRes.ok) {
                const serverStatus = await serverRes.json();
                cloudBrowserAvailable = Boolean(serverStatus && serverStatus.cloud_browser_available);
            }
        } catch (err) {
            cloudBrowserAvailable = false;
        }

        if (copyBtn) copyBtn.style.display = 'none';
        if (openInspectBtn) openInspectBtn.style.display = 'none';
        if (downloadExtBtn) downloadExtBtn.style.display = 'none';
        if (permsBtn) permsBtn.style.display = 'inline-flex';
        if (liveTabBtn) liveTabBtn.style.display = activeLiveViewUrl ? 'inline-flex' : 'none';

        const extPageUrl = browser.id === 'edge'
            ? 'edge://extensions'
            : browser.id === 'brave'
                ? 'brave://extensions'
                : 'chrome://extensions';

        if (cloudBrowserAvailable) {
            if (instructions) instructions.style.display = 'none';
            if (cloudNote) {
                cloudNote.style.display = 'block';
                cloudNote.textContent = 'Guest Cloud Browser ready (no saved logins), or open Permissions to download Extension (.zip) once for real tabs with your logins.';
            }
            badge.className = 'open-browser-status-badge status-ready';
            badge.textContent = 'Cloud Ready · Install Extension for Real Tabs';
        } else {
            if (cloudNote) cloudNote.style.display = 'none';
            if (instructions) instructions.style.display = 'block';
            if (stepsList) {
                stepsList.innerHTML = `
                    <li>Click <strong>Permissions</strong> above → <strong>Download Extension (.zip)</strong> &amp; unzip</li>
                    <li>Open <code>${escapeHtml(extPageUrl)}</code> → turn ON <strong>Developer mode</strong></li>
                    <li>Click <strong>Load unpacked</strong> → select unzipped folder</li>
                    <li>Refresh this tab</li>
                `;
            }
            badge.className = 'open-browser-status-badge status-warn';
            badge.textContent = 'Install Extension (1-Time)';
        }
        return;
    }

    if (downloadExtBtn) downloadExtBtn.style.display = 'none';
    if (cloudNote) cloudNote.style.display = 'none';
    if (permsBtn) permsBtn.style.display = 'none';
    try {
        const res = await fetch(`/api/browser-status${querySuffix}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const status = await res.json();
        renderBrowserStatusResult(status, browserLabel, inspectUrl, badge, copyBtn, openInspectBtn, instructions, !browser.isTestSandbox);
    } catch (err) {
        badge.className = 'open-browser-status-badge status-pending';
        badge.textContent = 'Status unavailable';
    }
}

function renderBrowserStatusResult(status, browserLabel, inspectUrl, badge, copyBtn, openInspectBtn, instructions, allowOpenButton) {
    if (status && status.supported === false) {
        badge.className = 'open-browser-status-badge status-warn';
        badge.textContent = status.message || `${browserLabel} is not supported`;
        if (copyBtn) copyBtn.style.display = 'none';
        if (openInspectBtn) openInspectBtn.style.display = 'none';
        if (instructions) instructions.style.display = 'none';
        return;
    }

    if (status.ambiguous) {
        badge.className = 'open-browser-status-badge status-warn';
        badge.textContent = `Multiple browsers ready (${(status.browsers || []).join(', ')})`;
        if (copyBtn) copyBtn.style.display = 'none';
        if (openInspectBtn) openInspectBtn.style.display = 'none';
        if (instructions) instructions.style.display = 'block';
    } else if (status.ready) {
        badge.className = 'open-browser-status-badge status-ready';
        badge.textContent = `Ready: ${(status.browsers || [browserLabel]).join(', ')}`;
        if (copyBtn) copyBtn.style.display = 'none';
        if (openInspectBtn) openInspectBtn.style.display = 'none';
        if (instructions) instructions.style.display = 'none';
    } else {
        badge.className = 'open-browser-status-badge status-warn';
        badge.textContent = `Needs Permission (${browserLabel})`;
        if (copyBtn) {
            copyBtn.style.display = 'inline-flex';
            copyBtn.textContent = 'Copy Link';
        }
        if (openInspectBtn) openInspectBtn.style.display = allowOpenButton ? 'inline-flex' : 'none';
        if (instructions) instructions.style.display = 'block';
    }
}

async function saveAndRecheckLocalBridge() {
    const input = document.getElementById('localBridgeUrlInput');
    if (input && input.value.trim()) {
        localBridgeUrl = input.value.trim().replace(/\/+$/, '');
        try {
            if (typeof localStorage !== 'undefined') {
                localStorage.setItem('web_agent_bridge_url', localBridgeUrl);
            }
        } catch (err) {
            // Ignore storage errors
        }
    }
    await refreshOpenBrowserStatus();
}

function enableCloudBrowserMode() {
    useCloudBrowserSelected = true;
    applyClientBrowserUi();
    const openBrowserCheckbox = document.getElementById('useOpenBrowserCheckbox');
    if (openBrowserCheckbox) {
        openBrowserCheckbox.checked = false;
        onOpenBrowserModeChanged();
    } else {
        refreshOpenBrowserStatus();
    }
    showUiToast('Switched to Cloud Browser mode.', 'success');
}

async function openBrowserInspectTab() {
    const browser = detectedClientBrowser || detectClientBrowserSync();
    const browserId = browser.id || 'edge';
    const baseUrl = getBrowserApiBaseUrl();
    try {
        const res = await fetch(`${baseUrl}/api/open-browser-inspect`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ browser: browserId }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok && data.success) {
            showUiToast(`Opened ${getActiveInspectUrl()} in ${getActiveBrowserLabel()}. Tick Allow remote debugging!`, 'success');
            return;
        }
    } catch (err) {
        // Fallback to copy instructions below
    }
    await copyEdgeInspectUrl();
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
    const inspectUrl = getActiveInspectUrl();
    const browserLabel = getActiveBrowserLabel();
    const copyBtn = document.getElementById('btnCopyEdgeInspect');
    const badge = document.getElementById('openBrowserStatusBadge');
    const copied = await copyTextToClipboard(inspectUrl);

    if (copyBtn) {
        copyBtn.textContent = copied ? 'Copied!' : inspectUrl;
        setTimeout(() => {
            copyBtn.textContent = 'Copy Link';
        }, 3500);
    }
    if (badge) {
        badge.className = 'open-browser-status-badge status-warn';
        badge.textContent = copied
            ? `Copied! Paste in new ${browserLabel} tab`
            : `Open ${inspectUrl} in ${browserLabel}`;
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
        if (isOn && !hasDoc) {
            hintEl.style.display = 'block';
            hintEl.className = 'doc-mode-hint hint-warn';
            hintEl.textContent = 'No .txt or .md attached.';
        } else {
            hintEl.style.display = 'none';
            hintEl.textContent = '';
        }
    }
}

function applyDocumentStatusFromServer(data) {
    if (!data || typeof data !== 'object') return;
    const prevRaw = attachedDocumentState.rawContent || '';
    attachedDocumentState = {
        hasDocument: Boolean(data.has_document),
        docId: data.doc_id || null,
        filename: data.filename || '',
        sizeBytes: Number(data.size_bytes || 0),
        lineCount: Number(data.line_count || 0),
        fieldCount: Number(data.field_count || 0),
        preview: data.preview || '',
        rawContent: data.has_document ? prevRaw : '',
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
    if (authStatusKnown && !currentAuthUser) {
        openAuthModal('login');
        showUiToast('Sign in to attach .txt or .md documents.', 'warn');
        return;
    }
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
    if (authStatusKnown && !currentAuthUser) {
        showDocumentUploadFeedback('Sign in or create an account to upload documents.', true);
        openAuthModal('login');
        return false;
    }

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
        if (res.status === 401 || packet.auth_required) {
            authStatusKnown = true;
            currentAuthUser = null;
            syncAuthUi();
            showDocumentUploadFeedback(packet.error || 'Please sign in to attach documents.', true);
            openAuthModal('login');
            return false;
        }
        if (!res.ok || !packet.success) {
            showDocumentUploadFeedback(packet.error || 'Failed to upload document.', true);
            return false;
        }
        attachedDocumentState.rawContent = textContent;
        applyDocumentStatusFromServer(packet);
        showDocumentUploadFeedback(`Attached "${packet.filename}"`, false);
        if (activeRunMode === 'extension' && isTaskRunning) {
            postToWebAgentExtension('WEB_AGENT_EXT_DOC_UPDATE', {
                document: {
                    enabled: Boolean(attachedDocumentState.useDocument),
                    name: attachedDocumentState.filename || '',
                    doc_id: attachedDocumentState.docId || null,
                    content: attachedDocumentState.useDocument ? (attachedDocumentState.rawContent || '') : '',
                },
            });
        }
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
    if (authStatusKnown && !currentAuthUser) {
        const toggle = document.getElementById('useAttachedDocToggle');
        if (toggle) toggle.checked = false;
        openAuthModal('login');
        showUiToast('Sign in to enable attached documents.', 'warn');
        return;
    }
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

    if (activeRunMode === 'extension' && isTaskRunning) {
        postToWebAgentExtension('WEB_AGENT_EXT_DOC_UPDATE', {
            document: {
                enabled: Boolean(attachedDocumentState.useDocument),
                name: attachedDocumentState.filename || '',
                doc_id: attachedDocumentState.docId || null,
                content: attachedDocumentState.rawContent || '',
            },
        });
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

    if (detectedClientBrowser && !detectedClientBrowser.isTestSandbox && !detectedClientBrowser.supported) {
        showUiToast(
            `We currently do not allow ${getActiveBrowserLabel()}. Please switch to Google Chrome, Microsoft Edge, or Brave.`,
            'warn'
        );
        openUnsupportedBrowserModal(detectedClientBrowser);
        const banner = document.getElementById('unsupportedBrowserBanner');
        if (banner && banner.scrollIntoView) banner.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        return;
    }

    const needsLoggedInSession = taskRequiresLoggedInSession(directiveQuery);

    if (isRemoteHosted()) {
        const missingPerms = getMissingRunPermissionsSync({ requireExtension: needsLoggedInSession });
        if (missingPerms.length > 0) {
            pendingRunAfterPermissions = true;
            pendingRunRequiresExtension = needsLoggedInSession && !extensionConnected;
            openCloudPermissionsModal(missingPerms, { requireExtensionReason: pendingRunRequiresExtension });
            showUiToast(
                pendingRunRequiresExtension
                    ? 'Install & connect the Extension once to use your already logged-in browser session.'
                    : 'Please grant all required permissions first.',
                'warn'
            );
            return;
        }
    }
    pendingRunAfterPermissions = false;
    pendingRunRequiresExtension = false;

    const ownApiToggle = document.getElementById('useOwnApiToggle');
    const useOwnApiRequested = Boolean(userApiKeysState.use_own_api || (ownApiToggle && ownApiToggle.checked));
    if (useOwnApiRequested) {
        if (!currentAuthUser || !userApiKeysState.has_all_required) {
            showUiToast('Use My Own API requires signing in and saving Gemini, Groq, and OpenRouter keys.', 'warn');
            const modal = document.getElementById('apiConfigModal');
            if (modal) modal.style.display = 'block';
            renderOwnApiPanel();
            return;
        }
    }

    const useDocToggle = document.getElementById('useAttachedDocToggle');
    const useDocument = Boolean(useDocToggle ? useDocToggle.checked : attachedDocumentState.useDocument);
    if (useDocument && !attachedDocumentState.hasDocument) {
        showDocumentUploadFeedback('Please upload a .txt or .md file first, or turn OFF the toggle.', true);
        showUiToast('Upload a .txt or .md document first, or turn OFF the document toggle.', 'warn');
        return;
    }
    lastWebAgentTask = directiveQuery;
    retainedResearchOutput = '';

    const backgroundCheckbox = document.getElementById('backgroundModeCheckbox');
    const isBackground = Boolean(backgroundCheckbox && backgroundCheckbox.checked);
    const openBrowserCheckbox = document.getElementById('useOpenBrowserCheckbox');
    let useOpenBrowser = Boolean(openBrowserCheckbox && openBrowserCheckbox.checked);
    const remoteHost = isRemoteHosted();
    if (!remoteHost && !extensionConnected && !useOpenBrowser && needsLoggedInSession) {
        useOpenBrowser = true;
        if (openBrowserCheckbox) {
            openBrowserCheckbox.checked = true;
            onOpenBrowserModeChanged();
        }
        showUiToast('Switched to Open Browser mode so your already logged-in session is used.', 'success');
    }
    const effectiveBackground = useOpenBrowser ? false : isBackground;
    const browserApiBase = getBrowserApiBaseUrl();
    const useExtensionBridge = Boolean(extensionConnected && (remoteHost || useOpenBrowser));

    activeRunToken = `run_${Math.random().toString(36).slice(2, 10)}_${Date.now()}`;
    activeLiveViewUrl = '';
    extensionActiveTabId = null;
    const liveTabBtn = document.getElementById('btnOpenLiveTab');
    if (liveTabBtn) liveTabBtn.style.display = 'none';

    let popupBlockedNotice = false;
    if (!useExtensionBridge && remoteHost && useOpenBrowser && !isBackground) {
        const openedTab = openLiveBrowserPlaceholderTab();
        if (!openedTab && typeof window !== 'undefined' && typeof window.open === 'function') {
            popupBlockedNotice = true;
            showUiToast('Pop-up blocked — allow pop-ups or click "Open Live Tab" once ready.', 'warn');
        }
    }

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
    activeRunMode = useExtensionBridge ? 'extension' : 'server';
    activeExecutionBaseUrl = browserApiBase;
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
    if (popupBlockedNotice) {
        appendLogItem('⚠️ Pop-up blocked by browser — allow pop-ups or click "Open Live Tab ↗" above once ready.', 'entry-warn');
    }

    if (activeLiveStreamConnection) {
        activeLiveStreamConnection.close();
        activeLiveStreamConnection = null;
    }

    if (useExtensionBridge) {
        lastExtensionTaskDirective = directiveQuery;
        const cleanSessionKeys = {};
        if (!useOwnApiRequested && !remoteHost && !currentAuthUser) {
            for (const [k, v] of Object.entries(sessionOverrideApiKeys || {})) {
                if (v && typeof v === 'string' && !v.includes('...')) {
                    cleanSessionKeys[k] = v;
                }
            }
        }
        const apiOrigin = (typeof window !== 'undefined' && window.location && window.location.origin && window.location.origin !== 'null')
            ? window.location.origin
            : '';
        postToWebAgentExtension('WEB_AGENT_EXT_START', {
            task: directiveQuery,
            silentMode: effectiveBackground,
            history: conversationHistoryRecords.slice(-6),
            document: {
                enabled: useDocument,
                name: attachedDocumentState.filename || '',
                doc_id: attachedDocumentState.docId || null,
                content: useDocument ? (attachedDocumentState.rawContent || '') : '',
            },
            apiBase: browserApiBase || apiOrigin,
            maxSteps: 20,
            apiKeys: cleanSessionKeys,
            useOwnApi: useOwnApiRequested,
            runToken: activeRunToken,
        });
        return;
    }

    let hasFetchedOutcomeHistory = false;
    const refreshHistoryAfterOutcome = (outcomeSuccess) => {
        isTaskRunning = false;
        if (!hasFetchedOutcomeHistory) {
            hasFetchedOutcomeHistory = true;
            if (activeExecutionBaseUrl && typeof outcomeSuccess === 'boolean') {
                fetch('/api/history', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ task: directiveQuery, succeeded: outcomeSuccess }),
                }).catch(() => {}).finally(() => fetchTaskHistory());
            } else {
                fetchTaskHistory();
            }
        }
    };

    const finishTaskStreamUi = () => {
        const card = document.getElementById('humanVerificationCard');
        if (card) card.style.display = 'none';
        hideMissingInfoWarningCard();
        endLiveBrowserSession();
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

    const modeValue = remoteHost ? 'cloud' : (useOpenBrowser ? 'attached' : 'isolated');
    let connectionUrl = `${browserApiBase}/api/run?task=${encodeURIComponent(directiveQuery)}&background_mode=${effectiveBackground}&headless=${effectiveBackground}&browser_mode=${modeValue}&use_document=${useDocument}&run_token=${encodeURIComponent(activeRunToken)}`;
    if (useOwnApiRequested) {
        connectionUrl += '&use_own_api=true';
    } else if (currentAuthUser || remoteHost) {
        connectionUrl += '&use_own_api=false';
    }
    if (detectedClientBrowser && detectedClientBrowser.id) {
        connectionUrl += `&browser=${encodeURIComponent(detectedClientBrowser.id)}`;
    }
    if (useDocument && attachedDocumentState.docId) {
        connectionUrl += `&doc_id=${encodeURIComponent(attachedDocumentState.docId)}`;
    }

    const openTaskEventSource = () => {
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
                const activeBrowserName = getActiveBrowserLabel();
                if (receivedPacket.type === 'status') {
                    appendLogItem(receivedPacket.text || '', 'entry-status');
                } else if (receivedPacket.type === 'live_view') {
                    if (receivedPacket.text) {
                        appendLogItem(receivedPacket.text, 'entry-status');
                    }
                    if (receivedPacket.url) {
                        navigateLiveBrowserTab(receivedPacket.url);
                    }
                } else if (receivedPacket.type === 'live_view_ended') {
                    endLiveBrowserSession();
                    if (receivedPacket.text) {
                        appendLogItem(receivedPacket.text, 'entry-status');
                    }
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
                        const challengeReason = receivedPacket.reason || 'CAPTCHA detected.';
                        promptDesc.innerHTML = `<strong>${escapeHtml(challengeReason)}</strong> Complete in <strong>${escapeHtml(activeBrowserName)}</strong>, then click <strong>Done</strong>.`;
                    }
                    if (confirmBtn) {
                        confirmBtn.disabled = false;
                        confirmBtn.innerHTML = `${SVG_ICONS.check}<span>Done</span>`;
                    }
                    appendLogItem(`[Verification Required] ${receivedPacket.reason || `Human verification required in ${activeBrowserName}.`}`, 'entry-warn');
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
                        promptDesc.innerHTML = `I don't know this information. Fill in <strong>${escapeHtml(activeBrowserName)}</strong> and click <strong>Continue</strong>.${extra}`;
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
                    refreshHistoryAfterOutcome(Boolean(receivedPacket.success));
                } else if (receivedPacket.type === 'stopped') {
                    const card = document.getElementById('humanVerificationCard');
                    if (card) card.style.display = 'none';
                    hideMissingInfoWarningCard();
                    appendLogItem(`${receivedPacket.text || 'Task and browser agent stopped by user.'}`, 'entry-err');
                    refreshHistoryAfterOutcome(false);
                } else if (receivedPacket.type === 'error' || receivedPacket.type === 'api_limit') {
                    const card = document.getElementById('humanVerificationCard');
                    if (card) card.style.display = 'none';
                    hideMissingInfoWarningCard();
                    appendLogItem(receivedPacket.text || 'An error occurred during task execution.', 'entry-err');
                    refreshHistoryAfterOutcome(false);
                } else if (receivedPacket.type === 'document_consumed') {
                    clearDocumentAfterQuery(false);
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
    };

    // If running via a remote bridge and Attached Document Mode is ON with locally-read text, sync to bridge first
    if (browserApiBase && useDocument && attachedDocumentState.rawContent) {
        fetch(`${browserApiBase}/api/document`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                filename: attachedDocumentState.filename || 'document.txt',
                content: attachedDocumentState.rawContent,
            }),
        })
            .then((r) => r.json())
            .then((docData) => {
                if (docData && docData.doc_id) {
                    connectionUrl = connectionUrl.replace(/([?&])doc_id=[^&]*/, `$1doc_id=${encodeURIComponent(docData.doc_id)}`);
                    if (!connectionUrl.includes('doc_id=')) {
                        connectionUrl += `&doc_id=${encodeURIComponent(docData.doc_id)}`;
                    }
                }
                return fetch(`${browserApiBase}/api/document/toggle`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled: true }),
                });
            })
            .catch(() => {})
            .finally(() => openTaskEventSource());
        return;
    }

    openTaskEventSource();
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

    if (activeRunMode === 'extension') {
        postToWebAgentExtension('WEB_AGENT_EXT_STOP', { runToken: activeRunToken });
        setTimeout(() => {
            if (isStoppingTask && activeRunMode === 'extension') {
                resetTaskControlsToIdle(false);
            }
        }, 1200);
        return;
    }

    if (activeLiveStreamConnection) {
        const streamToClose = activeLiveStreamConnection;
        activeLiveStreamConnection = null;
        streamToClose.onmessage = null;
        streamToClose.onerror = null;
        streamToClose.close();
    }

    try {
        const res = await fetch(`${activeExecutionBaseUrl || ''}/api/stop`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ run_token: activeRunToken }),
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
        .replace(/([\s/])on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)/gi, '$1')
        .replace(/(href|src|action|formaction|xlink:href)\s*=\s*(?:(["'])\s*(?:javascript|vbscript|data:text\/html)\s*:[^"']*\2|(?:javascript|vbscript|data:text\/html)\s*:[^\s>]*)/gi, '$1="#"');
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

    if (activeRunMode === 'extension') {
        postToWebAgentExtension('WEB_AGENT_EXT_RESUME_VERIFICATION', { runToken: activeRunToken });
        const card = document.getElementById('humanVerificationCard');
        if (card) card.style.display = 'none';
        appendLogItem('Verification confirmation sent to browser extension.', 'entry-status');
        return;
    }

    try {
        const res = await fetch(`${activeExecutionBaseUrl || ''}/api/resume-verification`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ run_token: activeRunToken }),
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
            confirmBtn.innerHTML = `${SVG_ICONS.check}<span>Done</span>`;
        }
    }
}

async function continueMissingInfo() {
    const continueBtn = document.getElementById('btnContinueMissingInfo');
    if (continueBtn) {
        continueBtn.disabled = true;
        continueBtn.innerHTML = '<span>Continuing...</span>';
    }

    if (activeRunMode === 'extension') {
        postToWebAgentExtension('WEB_AGENT_EXT_CONTINUE_MISSING_INFO', { runToken: activeRunToken });
        hideMissingInfoWarningCard();
        appendLogItem('Continue confirmation sent to browser extension.', 'entry-status');
        return;
    }

    try {
        const res = await fetch(`${activeExecutionBaseUrl || ''}/api/continue-missing-info`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ run_token: activeRunToken }),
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

function buildWebAgentChatContext() {
    const taskPart = String(lastWebAgentTask || '').trim();
    const resultPart = String(retainedResearchOutput || '').trim();
    if (taskPart && resultPart) {
        return `LAST WEB AGENT TASK (what the user asked the Web Agent to do):\n${taskPart}\n\nLAST WEB AGENT RESULT:\n${resultPart}`;
    }
    if (resultPart) {
        return resultPart;
    }
    if (taskPart) {
        return `LAST WEB AGENT TASK (what the user asked the Web Agent to do):\n${taskPart}\n\nLAST WEB AGENT RESULT:\n(No result output recorded in the current session yet.)`;
    }
    return '';
}

function renderActiveChatThread(emptyMessage = null) {
    const threadDisplay = document.getElementById('chatThreadDisplay');
    if (!threadDisplay) return;
    const isNormal = activeChatMode === 'normal';
    const records = isNormal ? normalChatHistoryRecords : conversationHistoryRecords;
    threadDisplay.innerHTML = '';
    if (!records || records.length === 0) {
        const greeting = emptyMessage || (isNormal
            ? 'Normal Chatbot ready. Ask any general question like Gemini — no Web Agent history or results attached.'
            : 'Web Agent Work assistant ready. Ask about your last Web Agent task and its result.');
        appendMessageBubble('ai', greeting);
        return;
    }
    records.forEach((m) => {
        const role = m.role === 'user' ? 'user' : 'ai';
        appendMessageBubble(role, String(m.text || ''));
    });
}

function switchChatMode(modeName) {
    activeChatMode = modeName === 'normal' ? 'normal' : 'agent';
    const isNormal = activeChatMode === 'normal';
    const agentBtn = document.getElementById('btnChatModeAgent');
    const normalBtn = document.getElementById('btnChatModeNormal');
    if (agentBtn) {
        agentBtn.classList.toggle('active', !isNormal);
        if (typeof agentBtn.setAttribute === 'function') {
            agentBtn.setAttribute('aria-selected', isNormal ? 'false' : 'true');
        }
    }
    if (normalBtn) {
        normalBtn.classList.toggle('active', isNormal);
        if (typeof normalBtn.setAttribute === 'function') {
            normalBtn.setAttribute('aria-selected', isNormal ? 'true' : 'false');
        }
    }

    const bannerBox = document.getElementById('researchMemoryBanner');
    if (bannerBox) {
        bannerBox.style.display = (!isNormal && retainedResearchOutput) ? 'flex' : 'none';
    }
    const quickPrompts = document.getElementById('chatQuickPrompts');
    if (quickPrompts) {
        quickPrompts.style.display = isNormal ? 'flex' : 'none';
    }
    const chatInput = document.getElementById('chatQueryInputBox');
    if (chatInput) {
        if (isNormal) {
            chatInput.placeholder = 'Ask anything directly like Gemini...';
        } else {
            chatInput.placeholder = retainedResearchOutput
                ? 'Ask questions about the web research findings...'
                : 'Ask AI...';
        }
    }
    renderActiveChatThread();
}

function routeFindingsToDialogue() {
    if (!retainedResearchOutput) return;
    const bannerBox = document.getElementById('researchMemoryBanner');
    const previewArea = document.getElementById('findingsSnippetBody');
    const chatInput = document.getElementById('chatQueryInputBox');

    if (previewArea) previewArea.innerHTML = renderSafeMarkdown(retainedResearchOutput);
    switchChatMode('agent');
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
    lastWebAgentTask = '';
    const banner = document.getElementById('researchMemoryBanner');
    const chatInput = document.getElementById('chatQueryInputBox');
    if (banner) banner.style.display = 'none';
    if (chatInput) chatInput.placeholder = 'Ask about your last Web Agent task and result...';
}

function resetDialogueHistory() {
    if (activeChatMode === 'normal') {
        normalChatHistoryRecords = [];
        renderActiveChatThread('Chat cleared.');
        return;
    }
    conversationHistoryRecords = [];
    if (currentAuthUser) {
        fetch('/api/chat/history', { method: 'DELETE' }).catch(() => {});
    }
    renderActiveChatThread('Chat cleared.');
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

    const ownApiToggle = document.getElementById('useOwnApiToggle');
    const useOwnApiRequested = Boolean(userApiKeysState.use_own_api || (ownApiToggle && ownApiToggle.checked));
    if (useOwnApiRequested && (!currentAuthUser || !userApiKeysState.has_all_required)) {
        showUiToast('Use My Own API requires signing in and saving Gemini, Groq, and OpenRouter keys.', 'warn');
        const modal = document.getElementById('apiConfigModal');
        if (modal) modal.style.display = 'block';
        renderOwnApiPanel();
        return;
    }

    const sendMode = activeChatMode === 'normal' ? 'normal' : 'agent';
    const historyToSend = sendMode === 'normal' ? normalChatHistoryRecords : conversationHistoryRecords;
    const requestPayload = {
        message: userQueryText,
        history: historyToSend,
        context: sendMode === 'normal' ? '' : buildWebAgentChatContext(),
        use_own_api: useOwnApiRequested,
    };
    if (sendMode === 'normal') {
        requestPayload.mode = 'normal';
    }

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
            body: JSON.stringify(requestPayload),
        });
        const serverPacket = await networkCallResult.json().catch(() => ({}));
        const replyText = serverPacket.reply || serverPacket.error || `Request failed (HTTP ${networkCallResult.status}).`;

        if (activeChatMode === sendMode) {
            appendMessageBubble('ai', replyText);
        }
        if (sendMode !== 'normal' && serverPacket.document_consumed) {
            clearDocumentAfterQuery(false);
        }
        if (networkCallResult.ok && !serverPacket.error && !serverPacket.is_api_limit) {
            const targetHistory = sendMode === 'normal' ? normalChatHistoryRecords : conversationHistoryRecords;
            targetHistory.push({ role: 'user', text: userQueryText });
            targetHistory.push({ role: 'assistant', text: replyText });
            if (targetHistory.length > 10) {
                if (sendMode === 'normal') {
                    normalChatHistoryRecords = targetHistory.slice(-10);
                } else {
                    conversationHistoryRecords = targetHistory.slice(-10);
                }
            }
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
    pingWebAgentExtension();
    setTimeout(pingWebAgentExtension, 350);
    applyClientBrowserUi();
    fetchEnvKeys();
    fetchAuthSession().then(() => {
        fetchTaskHistory();
        fetchAttachedDocumentStatus();
    });
    if (typeof window !== 'undefined' && window.location && window.location.search && window.location.search.includes('auth=success')) {
        try {
            const cleanUrl = `${window.location.pathname || '/'}`;
            if (window.history && typeof window.history.replaceState === 'function') {
                window.history.replaceState({}, '', cleanUrl);
            }
        } catch (_urlErr) {
            // Ignore history replace errors.
        }
    }
    onOpenBrowserModeChanged();
    detectClientBrowserAsync().then(() => {
        const openBrowserCheckbox = document.getElementById('useOpenBrowserCheckbox');
        if ((isRemoteHosted() || (openBrowserCheckbox && openBrowserCheckbox.checked)) && detectedClientBrowser.supported) {
            refreshOpenBrowserStatus();
        }
        setTimeout(() => {
            maybeShowFirstTimeCloudPermissions();
        }, 180);
    });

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
            if (isRemoteHosted()) {
                const modal = document.getElementById('cloudPermissionsModal');
                if (modal && modal.style && modal.style.display && modal.style.display !== 'none') {
                    syncCloudPermissionBadges();
                }
            } else {
                const openBrowserCheckbox = document.getElementById('useOpenBrowserCheckbox');
                if (openBrowserCheckbox && openBrowserCheckbox.checked) {
                    refreshOpenBrowserStatus();
                }
            }
        });
    }

    document.addEventListener('keydown', (keyboardEvent) => {
        if (keyboardEvent.key === 'Escape') {
            const isVisibleModal = (id) => {
                const el = document.getElementById(id);
                return Boolean(el && el.style && el.style.display && el.style.display !== 'none');
            };
            if (isVisibleModal('apiConfigModal')) closeApiModal();
            if (isVisibleModal('unsupportedBrowserModal')) closeUnsupportedBrowserModal();
            if (isVisibleModal('cloudPermissionsModal')) closeCloudPermissionsModal(true);
            if (isVisibleModal('authModal')) closeAuthModal();
        }
    });

    const taskDirectiveBox = document.getElementById('taskDirectiveInputBox');
    if (taskDirectiveBox && taskDirectiveBox.addEventListener) {
        taskDirectiveBox.addEventListener('keydown', (keyboardEvent) => {
            if (keyboardEvent.key === 'Enter' && !keyboardEvent.shiftKey && !keyboardEvent.isComposing) {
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
            if (keyboardEvent.key === 'Enter' && !keyboardEvent.shiftKey && !keyboardEvent.isComposing) {
                keyboardEvent.preventDefault();
                sendUserQuery();
            }
        });
    }
});
