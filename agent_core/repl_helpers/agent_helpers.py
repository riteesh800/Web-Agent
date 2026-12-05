"""General-purpose browser interaction and inspection helpers for the REPL.

Loaded automatically into the REPL namespace when BH_AGENT_WORKSPACE points
to this directory. All browser calls route dynamically through
browser_harness.helpers so worker-level dialog handling, domain checks,
tab activation, and stats tracking remain intact.
"""

from __future__ import annotations

import json
import time
from typing import Any, Optional, Set, Union

from browser_harness import helpers as _bh


def _tabs_snapshot() -> list[dict[str, Any]]:
    try:
        return list(_bh.list_tabs(include_chrome=False) or [])
    except Exception:
        try:
            return list(_bh.list_tabs() or [])
        except Exception:
            return []


def _page_url_and_dialogs() -> dict[str, Any]:
    try:
        info = _bh.js(
            """(() => {
                const dialogs = [...document.querySelectorAll('dialog[open], [role="dialog"], [aria-modal="true"]')]
                    .filter(el => el.checkVisibility ? el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) : (el.offsetWidth > 0 && el.offsetHeight > 0));
                const dText = dialogs.slice(-2).map(d => (d.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 220)).filter(Boolean);
                return {url: location.href, title: document.title, dialogs: dText};
            })()"""
        )
        return info if isinstance(info, dict) else {}
    except Exception:
        return {}


def dismiss_overlays() -> str:
    """Send Escape to close any open dropdowns, tooltips, or dismissible overlays."""
    try:
        _bh.cdp("Input.dispatchKeyEvent", type="keyDown", key="Escape", code="Escape", windowsVirtualKeyCode=27)
        _bh.cdp("Input.dispatchKeyEvent", type="keyUp", key="Escape", code="Escape", windowsVirtualKeyCode=27)
    except Exception as exc:
        return f"dismiss_overlays failed: {exc}"
    time.sleep(0.12)
    info = _page_url_and_dialogs()
    return f"Pressed Escape. URL: {info.get('url', '')} | Open dialogs: {len(info.get('dialogs') or [])}"


def scroll_page(dy: int = 500, dx: int = 0) -> dict[str, Any]:
    """Scroll the viewport cleanly by (dx, dy) pixels and return updated scroll metrics."""
    res = _bh.js(
        f"""(() => {{
            window.scrollBy({int(dx)}, {int(dy)});
            return {{
                sx: Math.round(window.scrollX),
                sy: Math.round(window.scrollY),
                w: window.innerWidth,
                h: window.innerHeight,
                pw: document.documentElement.scrollWidth,
                ph: document.documentElement.scrollHeight
            }};
        }})()"""
    )
    time.sleep(0.08)
    return res if isinstance(res, dict) else {"scrolled": dy}


def wait_for_new_tab(known_ids: Optional[Set[str] | list[str]] = None, timeout: float = 5.0) -> Optional[dict[str, Any]]:
    """Poll briefly for a newly opened tab or OAuth/SSO popup window and return its tab dict."""
    baseline = set(known_ids or ())
    if not baseline:
        try:
            cur = _bh.current_tab()
            if cur and cur.get("targetId"):
                baseline.add(cur["targetId"])
        except Exception:
            pass
    deadline = time.monotonic() + max(0.2, float(timeout))
    while time.monotonic() < deadline:
        tabs = _tabs_snapshot()
        for tab in tabs:
            tid = tab.get("targetId") or tab.get("target_id")
            if tid and tid not in baseline:
                url = (tab.get("url") or "").strip()
                if url and url != "about:blank":
                    return tab
        time.sleep(0.25)
    for tab in _tabs_snapshot():
        tid = tab.get("targetId") or tab.get("target_id")
        if tid and tid not in baseline:
            return tab
    return None


def _click_node_by_id(backend_node_id: int) -> dict[str, Any]:
    obj = _bh.cdp("DOM.resolveNode", backendNodeId=int(backend_node_id)).get("object") or {}
    object_id = obj.get("objectId")
    if not object_id:
        raise RuntimeError(f"Node [{backend_node_id}] could not be resolved.")

    fn = r"""function() {
        const el = this.nodeType === 1 ? this : this.parentElement;
        if (!el || !el.isConnected) return {ok: false, reason: 'detached'};
        if (el.matches(':disabled') || el.closest('[inert]') || el.getAttribute('aria-disabled') === 'true') {
            return {ok: false, reason: 'disabled'};
        }
        el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});

        const adjustScroll = () => {
            const r = el.getBoundingClientRect();
            if (r.top < 110) window.scrollBy(0, -(130 - r.top));
            else if (r.bottom > window.innerHeight - 90) window.scrollBy(0, r.bottom - (window.innerHeight - 110));
        };

        const checkPoints = () => {
            const r = el.getBoundingClientRect();
            if (!r.width || !r.height) return {ok: false, reason: 'hidden_or_zero_box'};
            const root = el.getRootNode();
            const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
            const pts = [
                [0.5, 0.5], [0.25, 0.5], [0.75, 0.5], [0.5, 0.25], [0.5, 0.75]
            ];
            let lastHit = null;
            for (const [fx, fy] of pts) {
                const vx = r.left + r.width * fx;
                const vy = r.top + r.height * fy;
                if (vx < 0 || vy < 0 || vx >= win.innerWidth || vy >= win.innerHeight) continue;
                const hit = (root && root.elementFromPoint ? root : document).elementFromPoint(vx, vy);
                lastHit = hit;
                if (!hit) continue;
                const interactive = 'a,button,[role="button"],[role="option"],[role="tab"],[role="menuitem"],[role="radio"],[role="checkbox"],[tabindex]';
                const elHost = el.closest(interactive);
                const hitHost = hit.closest ? hit.closest(interactive) : null;
                if (el.contains(hit) || hit.contains(el) || (elHost && hitHost && elHost === hitHost)) {
                    let px = vx, py = vy;
                    try {
                        for (let w = el.ownerDocument && el.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {
                            const f = w.frameElement, fr = f.getBoundingClientRect(), cs = getComputedStyle(f);
                            px += fr.left + f.clientLeft + (parseFloat(cs.paddingLeft) || 0);
                            py += fr.top + f.clientTop + (parseFloat(cs.paddingTop) || 0);
                        }
                    } catch {}
                    const label = (el.innerText || el.getAttribute('aria-label') || el.value || '').replace(/\s+/g, ' ').trim().slice(0, 80);
                    return {ok: true, x: px, y: py, label};
                }
            }
            if (!lastHit) return {ok: false, reason: 'outside_viewport'};
            const hr = lastHit.getBoundingClientRect();
            const fullOverlay = hr.width > win.innerWidth * 0.6 && hr.height > win.innerHeight * 0.6;
            const stickyBar = hr.height <= 180 && (hr.top <= 20 || hr.bottom >= win.innerHeight - 20);
            const coverDesc = `${lastHit.tagName}${(lastHit.className && typeof lastHit.className === 'string') ? '.' + lastHit.className.trim().split(/\s+/).slice(0, 2).join('.') : ''} "${(lastHit.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 50)}"`;
            return {
                ok: false,
                reason: fullOverlay ? 'covered_by_overlay' : (stickyBar ? 'covered_by_sticky_bar' : 'covered'),
                cover: coverDesc,
                coverHeight: Math.round(hr.height),
                coverTop: Math.round(hr.top),
                elTop: Math.round(r.top)
            };
        };

        let probe = checkPoints();
        if (!probe.ok && (probe.reason === 'covered_by_sticky_bar' || probe.reason === 'outside_viewport')) {
            adjustScroll();
            probe = checkPoints();
        }
        return probe;
    }"""
    try:
        res = _bh.cdp(
            "Runtime.callFunctionOn",
            objectId=object_id,
            functionDeclaration=fn,
            returnByValue=True,
            awaitPromise=True,
        )
        if res.get("exceptionDetails"):
            exc = res["exceptionDetails"]
            raise RuntimeError((exc.get("exception") or {}).get("description") or exc.get("text") or "callFunctionOn failed")
        return (res.get("result") or {}).get("value") or {"ok": False, "reason": "unknown"}
    finally:
        try:
            _bh.cdp("Runtime.releaseObject", objectId=object_id)
        except Exception:
            pass


def _find_and_prepare_target(query: str) -> dict[str, Any]:
    """Find a visible clickable element by CSS selector or visible text/aria-label and return its click coordinates."""
    res = _bh.js(
        f"""(() => {{
            const raw = {json.dumps(query)};
            const q = raw.trim().toLowerCase();
            if (!q) return {{ok: false, reason: 'empty_query'}};

            const isVis = (el) => {{
                if (!el || !el.isConnected) return false;
                if (el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true' || el.closest('[inert]')) return false;
                if (el.checkVisibility) return el.checkVisibility({{checkOpacity: true, checkVisibilityCSS: true}});
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }};

            const roots = [document];
            const all = [];
            for (let i = 0; i < roots.length; i++) {{
                const root = roots[i];
                const walk = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
                for (let n = walk.nextNode(); n; n = walk.nextNode()) {{
                    if (n.shadowRoot) roots.push(n.shadowRoot);
                    try {{ if (n.contentDocument) roots.push(n.contentDocument); }} catch {{}}
                    all.push(n);
                }}
            }}

            let chosen = null;
            if (/^[#.\\[]|[a-z]+\\[/.test(raw.trim())) {{
                try {{
                    const matches = [...document.querySelectorAll(raw.trim())].filter(isVis);
                    if (matches.length) chosen = matches[0];
                }} catch {{}}
            }}

            if (!chosen) {{
                const sel = 'button, a, input[type="submit"], input[type="button"], [role="button"], [role="link"], [role="option"], [role="radio"], [role="checkbox"], [role="tab"], [role="menuitem"], label, [tabindex], [onclick]';
                const openDialogs = all.filter(el => el.matches && el.matches('dialog[open], [role="dialog"], [aria-modal="true"]') && isVis(el));
                const topDialog = openDialogs.length ? openDialogs[openDialogs.length - 1] : null;
                let bestScore = -1;
                for (const el of all) {{
                    if (!el.matches || !el.matches(sel)) continue;
                    if (!isVis(el)) continue;
                    const alt = el.getAttribute('alt') || (el.querySelector && el.querySelector('img[alt]') ? el.querySelector('img[alt]').getAttribute('alt') : '');
                    const txt = (el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || el.getAttribute('title') || alt || '').replace(/\\s+/g, ' ').trim();
                    const low = txt.toLowerCase();
                    if (!low) continue;
                    let score = 0;
                    if (low === q) score = 100;
                    else if (low.startsWith(q)) score = 70;
                    else if (low.includes(q)) score = 45 - Math.min(25, Math.floor((low.length - q.length) / 8));
                    else continue;
                    if (topDialog && topDialog.contains(el)) score += 40;
                    if (el.tagName === 'BUTTON' || el.tagName === 'A' || el.getAttribute('role') === 'button') score += 10;
                    if (score > bestScore) {{
                        bestScore = score;
                        chosen = el;
                    }}
                }}
            }}

            if (!chosen) return {{ok: false, reason: 'not_found', query: raw}};

            chosen.scrollIntoView({{block: 'center', inline: 'center', behavior: 'instant'}});
            let r = chosen.getBoundingClientRect();
            if (r.top < 110) window.scrollBy(0, -(130 - r.top));
            else if (r.bottom > window.innerHeight - 90) window.scrollBy(0, r.bottom - (window.innerHeight - 110));
            r = chosen.getBoundingClientRect();

            const root = chosen.getRootNode();
            const win = (chosen.ownerDocument && chosen.ownerDocument.defaultView) || window;
            const pts = [[0.5, 0.5], [0.25, 0.5], [0.75, 0.5], [0.5, 0.25], [0.5, 0.75]];
            let chosenPt = null;
            let lastHit = null;
            for (const [fx, fy] of pts) {{
                const vx = r.left + r.width * fx;
                const vy = r.top + r.height * fy;
                if (vx < 0 || vy < 0 || vx >= win.innerWidth || vy >= win.innerHeight) continue;
                const hit = (root && root.elementFromPoint ? root : document).elementFromPoint(vx, vy);
                lastHit = hit;
                if (!hit) continue;
                if (chosen.contains(hit) || hit.contains(chosen)) {{
                    chosenPt = [vx, vy];
                    break;
                }}
            }}
            if (!chosenPt) {{
                const hr = lastHit ? lastHit.getBoundingClientRect() : null;
                const fullOverlay = hr && hr.width > win.innerWidth * 0.6 && hr.height > win.innerHeight * 0.6;
                const coverDesc = lastHit ? `${{lastHit.tagName}} "${{(lastHit.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 50)}}"` : 'viewport';
                return {{ok: false, reason: fullOverlay ? 'covered_by_overlay' : 'covered', cover: coverDesc}};
            }}

            let [px, py] = chosenPt;
            try {{
                for (let w = chosen.ownerDocument && chosen.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {{
                    const f = w.frameElement, fr = f.getBoundingClientRect(), cs = getComputedStyle(f);
                    px += fr.left + f.clientLeft + (parseFloat(cs.paddingLeft) || 0);
                    py += fr.top + f.clientTop + (parseFloat(cs.paddingTop) || 0);
                }}
            }} catch {{}}
            const label = (chosen.innerText || chosen.getAttribute('aria-label') || chosen.value || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
            return {{ok: true, x: px, y: py, label}};
        }})()"""
    )
    return res if isinstance(res, dict) else {"ok": False, "reason": "eval_failed"}


def smart_click(target: Union[int, str], text_hint: Optional[str] = None) -> str:
    """Click a node id, visible text label, or CSS selector while handling sticky headers and scroll offsets.

    Also detects newly opened tabs/popups and visible modals after clicking.
    """
    before_tabs = {t.get("targetId") for t in _tabs_snapshot() if t.get("targetId")}
    before_info = _page_url_and_dialogs()
    before_url = before_info.get("url", "")

    prep: dict[str, Any]
    if isinstance(target, int):
        try:
            prep = _click_node_by_id(target)
        except Exception:
            if text_hint:
                prep = _find_and_prepare_target(text_hint)
            else:
                raise
        if not prep.get("ok") and text_hint and prep.get("reason") in ("detached", "not_found", "hidden_or_zero_box"):
            prep = _find_and_prepare_target(text_hint)
    else:
        prep = _find_and_prepare_target(str(target))

    if not prep.get("ok"):
        reason = prep.get("reason", "unknown")
        cover = prep.get("cover")
        detail = f" ({cover})" if cover else ""
        raise RuntimeError(f"smart_click({target!r}) did not click: {reason}{detail}")

    _bh.click_at_xy(float(prep["x"]), float(prep["y"]))
    time.sleep(0.25)

    after_tabs = _tabs_snapshot()
    new_tabs = [t for t in after_tabs if t.get("targetId") and t.get("targetId") not in before_tabs]
    after_info = _page_url_and_dialogs()
    after_url = after_info.get("url", "")

    parts = [f'[ok] smart_click "{prep.get("label") or target}" at ({round(prep["x"])}, {round(prep["y"])})']
    if after_url and after_url != before_url:
        parts.append(f"navigated to {after_url}")
    if new_tabs:
        tab_desc = ", ".join(f"{t['targetId']} ({t.get('title') or t.get('url') or 'new tab'})" for t in new_tabs)
        parts.append(f"[NEW TAB OPENED: {tab_desc}]")
    dialogs = after_info.get("dialogs") or []
    if dialogs:
        parts.append(f"[VISIBLE DIALOG: {dialogs[-1]}]")
    return " -> ".join(parts)


def dom_overview(query: str = "", max_items: int = 80) -> str:
    """Return a compact, non-truncated summary of open dialogs, inputs, and clickable elements with (x, y) coords."""
    cap = max(10, min(int(max_items), 150))
    res = _bh.js(
        f"""(() => {{
            const rawQ = {json.dumps(query or '')}.trim().toLowerCase();
            const terms = rawQ ? rawQ.split(/[\\s|]+/).filter(Boolean) : [];
            const isVis = (el) => {{
                if (!el || !el.isConnected) return false;
                if (el.checkVisibility) return el.checkVisibility({{checkOpacity: true, checkVisibilityCSS: true}});
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }};
            const clean = (s, n = 120) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, n);
            const coords = (el) => {{
                const r = el.getBoundingClientRect();
                let x = r.left + r.width / 2, y = r.top + r.height / 2;
                try {{
                    for (let w = el.ownerDocument && el.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {{
                        const f = w.frameElement, fr = f.getBoundingClientRect(), cs = getComputedStyle(f);
                        x += fr.left + f.clientLeft + (parseFloat(cs.paddingLeft) || 0);
                        y += fr.top + f.clientTop + (parseFloat(cs.paddingTop) || 0);
                    }}
                }} catch {{}}
                return [Math.round(x), Math.round(y)];
            }};

            const roots = [document];
            const all = [];
            for (let i = 0; i < roots.length; i++) {{
                const walk = document.createTreeWalker(roots[i], NodeFilter.SHOW_ELEMENT);
                for (let n = walk.nextNode(); n; n = walk.nextNode()) {{
                    if (n.shadowRoot) roots.push(n.shadowRoot);
                    try {{ if (n.contentDocument) roots.push(n.contentDocument); }} catch {{}}
                    all.push(n);
                }}
            }}

            const dialogsOut = [];
            const dialogs = all.filter(el => el.matches && el.matches('dialog[open], [role="dialog"], [aria-modal="true"]') && isVis(el));
            for (const d of dialogs.slice(-2)) {{
                const btns = [...d.querySelectorAll('button, a, input, select, [role="button"], [role="option"], [tabindex]')]
                    .filter(isVis)
                    .slice(0, 25)
                    .map(el => {{
                        const [x, y] = coords(el);
                        const lbl = clean(el.innerText || el.value || el.getAttribute('aria-label') || el.placeholder || '', 70);
                        return lbl ? `  * <${{el.tagName.toLowerCase()}}> "${{lbl}}" @(${{x}},${{y}})` : null;
                    }}).filter(Boolean);
                dialogsOut.push({{text: clean(d.innerText, 350), controls: btns}});
            }}

            const inputsOut = [];
            for (const el of all.filter(e => e.matches && e.matches('input, textarea, select') && isVis(e)).slice(0, 25)) {{
                const [x, y] = coords(el);
                const labelText = (el.labels && el.labels[0]) ? el.labels[0].innerText : '';
                const lbl = clean(el.getAttribute('aria-label') || el.placeholder || labelText || el.name || el.id || '', 60);
                const val = el.type === 'password' ? '***' : clean(el.value || '', 40);
                inputsOut.push(`- <${{el.tagName.toLowerCase()}} type="${{el.type || ''}}"> "${{lbl}}" val="${{val}}" @(${{x}},${{y}})`);
            }}

            const ctaWords = ['pay', 'proceed', 'book', 'continue', 'submit', 'skip', 'accept', 'confirm', 'sign in', 'login', 'google', 'next', 'checkout', 'buy', 'select'];
            const items = [];
            const seen = new Set();
            const sel = 'h1, h2, h3, button, a, [role="button"], [role="tab"], [role="option"], [role="radio"], [role="checkbox"], [tabindex]';
            for (const el of all) {{
                if (!el.matches || !el.matches(sel) || !isVis(el)) continue;
                const txt = clean(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '', 110);
                if (!txt) continue;
                const low = txt.toLowerCase();
                const isCta = ctaWords.some(w => low.includes(w));
                if (terms.length && !isCta && !terms.some(t => low.includes(t))) continue;
                const [x, y] = coords(el);
                const key = `${{el.tagName}}|${{txt}}|${{x}}|${{y}}`;
                if (seen.has(key)) continue;
                seen.add(key);
                const disabled = el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true';
                const tag = el.tagName.toLowerCase();
                items.push(`- ${{tag}}${{disabled ? '[disabled]' : ''}} "${{txt}}" @(${{x}},${{y}})`);
                if (items.length >= {cap}) break;
            }}

            return {{
                url: location.href,
                title: document.title,
                sy: Math.round(window.scrollY),
                ph: document.documentElement.scrollHeight,
                h: window.innerHeight,
                dialogs: dialogsOut,
                inputs: inputsOut,
                items
            }};
        }})()"""
    )
    if not isinstance(res, dict):
        return str(res)

    url_short = (res.get("url") or "")[:240]
    lines = [
        f"[dom_overview] {res.get('title', '')[:100]} | {url_short} | scroll {res.get('sy', 0)}/{res.get('ph', 0)} (vh={res.get('h', 0)}) | tabs={len(_tabs_snapshot())}"
    ]
    for idx, d in enumerate(res.get("dialogs") or [], 1):
        lines.append(f"## OPEN DIALOG #{idx}: {d.get('text', '')}")
        lines.extend(d.get("controls") or [])
    if res.get("inputs"):
        lines.append("## INPUTS:")
        lines.extend(res["inputs"])
    if res.get("items"):
        lines.append(f"## INTERACTIVE ITEMS ({len(res['items'])}):")
        lines.extend(res["items"])
    out = "\n".join(lines)
    return out[:6500]


def inspect_visual_grid(filter_text: str = "") -> str:
    """Inspect visual grids, seat maps, calendars, canvases, SVGs, price legends, and clickable cell coordinates."""
    res = _bh.js(
        f"""(() => {{
            const filter = {json.dumps(filter_text or '')}.trim().toLowerCase();
            const isVis = (el) => {{
                if (!el || !el.isConnected) return false;
                if (el.checkVisibility) return el.checkVisibility({{checkOpacity: true, checkVisibilityCSS: true}});
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }};
            const clean = (s, n = 80) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, n);

            const roots = [document];
            const all = [];
            for (let i = 0; i < roots.length; i++) {{
                const walk = document.createTreeWalker(roots[i], NodeFilter.SHOW_ELEMENT);
                for (let n = walk.nextNode(); n; n = walk.nextNode()) {{
                    if (n.shadowRoot) roots.push(n.shadowRoot);
                    try {{ if (n.contentDocument) roots.push(n.contentDocument); }} catch {{}}
                    all.push(n);
                }}
            }}

            const canvases = all.filter(el => el.tagName === 'CANVAS' && isVis(el)).map(c => {{
                const r = c.getBoundingClientRect();
                return {{x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height), id: c.id || ''}};
            }});

            const headings = all
                .filter(el => el.matches && el.matches('h1,h2,h3,h4,[class*="legend" i],[class*="tier" i],[class*="category" i],[class*="screen" i],[class*="price" i]') && isVis(el))
                .map(el => clean(el.innerText, 120))
                .filter(Boolean)
                .slice(0, 25);

            const gridAncSel = '[role="grid"],table,[class*="seat" i],[class*="grid" i],[class*="slot" i],[class*="calendar" i],[class*="showtime" i],[class*="timing" i]';
            const cells = [];
            const seen = new Set();
            const primaryCand = all.filter(el => el.matches && el.matches('[data-seat],[role="gridcell"],td,a,button'));
            const secondaryCand = all.filter(el => el.matches && el.matches('[class*="seat" i],[class*="slot" i],span,div') && !el.matches('a,button,td,[role="gridcell"],[data-seat]') && !el.closest('a,button,td,[data-seat],[role="gridcell"]'));
            for (const el of [...primaryCand, ...secondaryCand]) {{
                if (!isVis(el)) continue;
                if (el.closest && el.closest('header,nav,footer,[role="banner"],[role="navigation"]')) continue;
                if (el.querySelector && el.querySelector('a,button,td,[data-seat],[role="gridcell"]')) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 10 || r.height < 10 || r.width > 220 || r.height > 90) continue;
                if (el.children.length > 4) continue;
                const txt = clean(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || el.dataset?.seat || '', 50);
                const cls = typeof el.className === 'string' ? el.className : '';
                const inGridContainer = !!(el.parentElement && el.parentElement.closest && el.parentElement.closest(gridAncSel));
                const shortGridToken = /^[A-Z]{{0,2}}\\d{{1,3}}$|^\\d{{1,2}}:\\d{{2}}/.test(txt);
                const looksLikeGridItem = (
                    el.hasAttribute('data-seat') ||
                    el.getAttribute('role') === 'gridcell' ||
                    el.tagName === 'TD' ||
                    /seat|row|slot|cell|day|date|avail|sold|block|tier|time|show/i.test(cls) ||
                    (inGridContainer && !!txt) ||
                    shortGridToken
                );
                if (!filter && !looksLikeGridItem) continue;
                if (!txt && !looksLikeGridItem) continue;
                if (filter && !txt.toLowerCase().includes(filter) && !cls.toLowerCase().includes(filter)) continue;
                const style = getComputedStyle(el);
                const disabled = (
                    el.matches(':disabled') ||
                    el.getAttribute('aria-disabled') === 'true' ||
                    style.pointerEvents === 'none' ||
                    /sold|booked|occupied|unavail|disabled|blocked|_blocked|_sold/i.test(cls)
                );
                const selected = el.getAttribute('aria-selected') === 'true' || /selected|active/i.test(cls);
                let cx = r.left + r.width / 2, cy = r.top + r.height / 2;
                try {{
                    for (let w = el.ownerDocument && el.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {{
                        const f = w.frameElement, fr = f.getBoundingClientRect(), cs = getComputedStyle(f);
                        cx += fr.left + f.clientLeft + (parseFloat(cs.paddingLeft) || 0);
                        cy += fr.top + f.clientTop + (parseFloat(cs.paddingTop) || 0);
                    }}
                }} catch {{}}
                cx = Math.round(cx); cy = Math.round(cy);
                const key = `${{cx}},${{cy}}`;
                if (seen.has(key)) continue;
                seen.add(key);
                cells.push({{t: txt || cls.slice(0, 20), x: cx, y: cy, dis: disabled, sel: selected}});
                if (cells.length >= 160) break;
            }}
            cells.sort((a, b) => (Math.abs(a.y - b.y) <= 8 ? a.x - b.x : a.y - b.y));
            return {{url: location.href, canvases, headings: [...new Set(headings)], cells}};
        }})()"""
    )
    if not isinstance(res, dict):
        return str(res)

    lines = [f"[inspect_visual_grid] {(res.get('url') or '')[:240]}"]
    if res.get("canvases"):
        lines.append(f"CANVASES (use screenshot() + click_at_xy): {res['canvases']}")
    if res.get("headings"):
        lines.append("LABELS/TIERS/LEGEND: " + " | ".join(res["headings"][:15]))
    cells = res.get("cells") or []
    avail = [c for c in cells if not c.get("dis")]
    sold_cnt = len(cells) - len(avail)
    lines.append(f"GRID ITEMS: total={len(cells)}, clickable={len(avail)}, disabled_or_sold={sold_cnt}")
    for c in avail[:110]:
        tag = "[SEL]" if c.get("sel") else ""
        lines.append(f"  {tag}{c['t']} @({c['x']},{c['y']})")
    if len(avail) > 110:
        lines.append(f"  ... ({len(avail) - 110} more clickable items; pass filter_text or call screenshot())")
    return "\n".join(lines)[:6500]
