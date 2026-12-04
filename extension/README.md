# Web Agent — Real-Tab Browser Companion (MV3 Extension)

This extension lets **Web Agent** (`https://web-agent-five.vercel.app` or local `http://127.0.0.1:5000`) open a **real browser tab directly next to the Web Agent tab** and execute browsing tasks inside your own logged-in Chrome, Microsoft Edge, or Brave session — without running any local Python server or cloud-in-a-tab preview.

## Features
- Opens the working tab immediately beside the Web Agent tab (`index + 1`).
- Keeps logins, cookies, location settings, and sessions native to your browser.
- Streams real DOM + viewport observations to Web Agent's Gemini -> Groq -> OpenRouter failover planner (`/api/extension/step`).
- Automatically pauses and brings the tab forward when a CAPTCHA, 2FA, login, or payment confirmation is encountered.
- Handles `target="_blank"` links, OAuth popups, DevTools-open fallbacks, and instant Stop.

## One-Time Load (Unpacked / Enterprise Testing)
1. Download and unzip the `web-agent-extension` bundle (or use this `extension/` folder directly).
2. Open your browser's Extensions page:
   - **Microsoft Edge**: `edge://extensions`
   - **Google Chrome**: `chrome://extensions`
   - **Brave**: `brave://extensions`
3. Turn ON **Developer mode**.
4. Click **Load unpacked** and select this `extension/` folder.
5. Refresh `https://web-agent-five.vercel.app` — the status pill changes to **Ready: Extension**.

## Publishing
Once zipped (`extension/` contents at zip root), the same bundle can be submitted directly to the **Microsoft Edge Add-ons Store** and **Chrome Web Store** for one-click install by any user.
