(() => {
  if (window.__webAgentExt && window.__webAgentExt.version === 1) {
    return;
  }

  const nodesMap = new Map();

  const clean = (s, n = 120) => String(s || '').replace(/\s+/g, ' ').trim().slice(0, n);

  const isVisible = (el) => {
    if (!el || !el.isConnected) return false;
    try {
      if (typeof el.checkVisibility === 'function') {
        if (!el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
      }
      const r = el.getBoundingClientRect();
      return r.width > 1 && r.height > 1;
    } catch {
      return false;
    }
  };

  const getCoords = (el) => {
    const r = el.getBoundingClientRect();
    let x = r.left + r.width / 2;
    let y = r.top + r.height / 2;
    try {
      for (let w = el.ownerDocument && el.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {
        const f = w.frameElement;
        const fr = f.getBoundingClientRect();
        const cs = getComputedStyle(f);
        x += fr.left + f.clientLeft + (parseFloat(cs.paddingLeft) || 0);
        y += fr.top + f.clientTop + (parseFloat(cs.paddingTop) || 0);
      }
    } catch {
      // Cross-origin ancestor guard
    }
    return [Math.round(x), Math.round(y)];
  };

  const walkAllElements = () => {
    const roots = [document];
    const all = [];
    for (let i = 0; i < roots.length && all.length < 5000; i++) {
      const root = roots[i];
      if (!root) continue;
      const walk = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
      for (let n = walk.nextNode(); n && all.length < 5000; n = walk.nextNode()) {
        if (n.shadowRoot) roots.push(n.shadowRoot);
        try {
          if (n.contentDocument) roots.push(n.contentDocument);
        } catch {
          // Cross-origin iframe
        }
        all.push(n);
      }
    }
    return all;
  };

  const getLabelForControl = (el) => {
    const aria = el.getAttribute('aria-label') || el.getAttribute('data-tooltip') || el.getAttribute('title') || '';
    if (aria) return clean(aria, 80);
    const labelledBy = el.getAttribute('aria-labelledby') || '';
    if (labelledBy) {
      try {
        const parts = labelledBy
          .split(/\s+/)
          .map((id) => {
            const ref = document.getElementById(id);
            return ref ? (ref.innerText || ref.textContent || '') : '';
          })
          .filter(Boolean);
        if (parts.length) return clean(parts.join(' '), 80);
      } catch {
        // Ignore
      }
    }
    const placeholder = el.getAttribute('placeholder') || '';
    let labelTxt = '';
    try {
      if (el.labels && el.labels.length > 0) {
        labelTxt = Array.from(el.labels).map((l) => l.innerText || l.textContent || '').join(' ');
      }
    } catch {
      // Ignore
    }
    if (!labelTxt && el.id) {
      try {
        const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (lbl) labelTxt = lbl.innerText || lbl.textContent || '';
      } catch {
        // Ignore
      }
    }
    return clean(labelTxt || placeholder || el.name || el.id || '', 80);
  };

  const findFallbackElement = (queryText, preferInput = false) => {
    const q = String(queryText || '').trim().toLowerCase();
    if (!q) return null;
    const all = walkAllElements();
    const sel = preferInput
      ? 'input, textarea, select, [contenteditable="true"], [contenteditable=""], [contenteditable="plaintext-only"], [role="textbox"]'
      : 'button, a, input, textarea, select, [role="button"], [role="link"], [role="option"], [role="radio"], [role="checkbox"], [role="tab"], [role="menuitem"], [tabindex]';
    let best = null;
    let bestScore = -1;
    for (const el of all) {
      if (!el.matches || !el.matches(sel) || !isVisible(el)) continue;
      const lbl = getLabelForControl(el);
      const txt = clean(el.innerText || el.textContent || el.value || lbl || '', 100);
      const low = txt.toLowerCase();
      const lblLow = lbl.toLowerCase();
      let score = 0;
      if (low === q || lblLow === q) score = 100;
      else if (low.startsWith(q) || lblLow.startsWith(q)) score = 75;
      else if (low.includes(q) || lblLow.includes(q)) score = 50;
      else continue;
      if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') score += 8;
      if (el.tagName === 'BUTTON' || el.tagName === 'A') score += 5;
      if (score > bestScore) {
        bestScore = score;
        best = el;
      }
    }
    return best;
  };

  const resolveNode = (id, textHint = '', preferInput = false) => {
    if (id !== undefined && id !== null && id !== '') {
      let numericId = Number(id);
      if (Number.isNaN(numericId) && typeof id === 'string') {
        const match = id.trim().match(/^(?:el|in)_(\d+)$/i);
        if (match) numericId = Number(match[1]);
      }
      if (!Number.isNaN(numericId)) {
        const cached = nodesMap.get(numericId);
        if (cached && cached.isConnected) return cached;
      }
    }
    if (textHint) {
      return findFallbackElement(textHint, preferInput);
    }
    return null;
  };

  const collectSnapshot = (opts = {}) => {
    nodesMap.clear();
    let nextId = 1;
    const register = (el) => {
      const id = nextId++;
      nodesMap.set(id, el);
      return id;
    };

    const all = walkAllElements();
    const dialogsOut = [];
    const dialogs = all.filter(
      (el) => el.matches && el.matches('dialog[open], [role="dialog"], [aria-modal="true"]') && isVisible(el)
    );
    for (const d of dialogs.slice(-2)) {
      const controls = Array.from(
        d.querySelectorAll('button, a, input, select, textarea, [role="button"], [role="option"], [role="radio"], [tabindex]')
      )
        .filter(isVisible)
        .slice(0, 25)
        .map((el) => {
          const id = register(el);
          const [x, y] = getCoords(el);
          const label = clean(el.innerText || getLabelForControl(el) || el.value || '', 80);
          return { id, tag: el.tagName.toLowerCase(), label, x, y };
        });
      dialogsOut.push({ text: clean(d.innerText, 400), controls });
    }

    const inputsOut = [];
    const inputSelector = 'input:not([type="hidden"]), textarea, select, [contenteditable="true"], [contenteditable=""], [contenteditable="plaintext-only"], [role="textbox"]';
    const rawInputEls = all.filter((e) => e.matches && e.matches(inputSelector) && isVisible(e));
    const inputSet = new Set(rawInputEls);
    const inputEls = rawInputEls.filter((e) => {
      let cur = e.parentElement;
      while (cur) {
        if (inputSet.has(cur)) return false;
        cur = cur.parentElement;
      }
      return true;
    });
    for (const el of inputEls.slice(0, 35)) {
      const id = register(el);
      const [x, y] = getCoords(el);
      const type = (el.getAttribute('type') || (el.isContentEditable ? 'contenteditable' : el.tagName.toLowerCase())).toLowerCase();
      const label = getLabelForControl(el);
      let val = '';
      if (type === 'password') val = el.value ? '***' : '';
      else if (type === 'checkbox' || type === 'radio') val = el.checked ? 'checked' : 'unchecked';
      else if (el.tagName === 'SELECT') {
        const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
        val = clean((opt && opt.text) || el.value || '', 60);
      } else {
        val = clean(el.value !== undefined ? el.value : el.innerText || '', 60);
      }
      const entry = {
        id,
        tag: el.tagName.toLowerCase(),
        type,
        label,
        value: val,
        required: Boolean(el.required || el.getAttribute('aria-required') === 'true'),
        x,
        y,
      };
      if (el.tagName === 'SELECT' && el.options) {
        entry.options = Array.from(el.options).slice(0, 25).map((o) => clean(o.text || o.value, 50));
      }
      inputsOut.push(entry);
    }

    const itemsOut = [];
    const seen = new Set();
    const clickSel = 'button, a[href], [role="button"], [role="link"], [role="tab"], [role="option"], [role="menuitem"], [role="radio"], [role="checkbox"], summary, [onclick]';
    for (const el of all) {
      if (!el.matches || !el.matches(clickSel) || !isVisible(el)) continue;
      if (el.matches('input, textarea, select')) continue;
      const altImg = el.querySelector ? el.querySelector('img[alt]') : null;
      const txt = clean(
        el.innerText || el.getAttribute('aria-label') || el.getAttribute('data-tooltip') || el.getAttribute('title') || (altImg && altImg.getAttribute('alt')) || '',
        100
      );
      if (!txt) continue;
      const [x, y] = getCoords(el);
      const dedupKey = `${el.tagName}|${txt}|${Math.round(x / 8)}|${Math.round(y / 8)}`;
      if (seen.has(dedupKey)) continue;
      seen.add(dedupKey);
      const id = register(el);
      const disabled = Boolean(el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true');
      const item = {
        id,
        tag: el.tagName.toLowerCase(),
        text: txt,
        disabled,
        x,
        y,
      };
      if (el.tagName === 'A' && el.getAttribute('href')) {
        item.href = String(el.getAttribute('href')).slice(0, 120);
      }
      itemsOut.push(item);
      if (itemsOut.length >= 90) break;
    }

    const canvases = all
      .filter((el) => el.tagName === 'CANVAS' && isVisible(el))
      .slice(0, 6)
      .map((c) => {
        const r = c.getBoundingClientRect();
        return { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height), id: c.id || '' };
      });

    let gridSummary = '';
    if (opts.includeGrid || canvases.length > 0) {
      const gridCells = [];
      for (const el of all) {
        if (!el.matches || !el.matches('[data-seat],[role="gridcell"],td,[class*="seat" i],[class*="slot" i]') || !isVisible(el)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 10 || r.height < 10 || r.width > 220 || r.height > 90) continue;
        const txt = clean(el.innerText || el.getAttribute('aria-label') || el.dataset?.seat || '', 40);
        if (!txt) continue;
        const cls = typeof el.className === 'string' ? el.className : '';
        const disabled = el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true' || /sold|booked|occupied|unavail|disabled/i.test(cls);
        const [cx, cy] = getCoords(el);
        gridCells.push({ t: txt, x: cx, y: cy, dis: disabled });
        if (gridCells.length >= 100) break;
      }
      if (canvases.length || gridCells.length) {
        gridSummary = JSON.stringify({ canvases, grid_items: gridCells.slice(0, 80) });
      }
    }

    const maxText = Number(opts.maxTextChars || 4500);
    const bodyText = document.body ? String(document.body.innerText || '').replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim() : '';

    return {
      url: location.href,
      title: document.title || '',
      readyState: document.readyState,
      scroll: {
        sx: Math.round(window.scrollX),
        sy: Math.round(window.scrollY),
        vw: window.innerWidth,
        vh: window.innerHeight,
        pw: document.documentElement ? document.documentElement.scrollWidth : 0,
        ph: document.documentElement ? document.documentElement.scrollHeight : 0,
      },
      dialogs: dialogsOut,
      inputs: inputsOut,
      items: itemsOut,
      grid_summary: gridSummary,
      text_excerpt: bodyText.slice(0, maxText),
    };
  };

  const prepareTarget = (id, textHint = '', preferInput = false) => {
    const el = resolveNode(id, textHint, preferInput);
    if (!el) return { ok: false, reason: 'not_found' };
    if (el.matches(':disabled') || el.getAttribute('aria-disabled') === 'true' || el.closest('[inert]')) {
      return { ok: false, reason: 'disabled' };
    }
    el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
    let r = el.getBoundingClientRect();
    if (r.top < 100) window.scrollBy(0, -(120 - r.top));
    else if (r.bottom > window.innerHeight - 80) window.scrollBy(0, r.bottom - (window.innerHeight - 100));

    const checkPoints = () => {
      r = el.getBoundingClientRect();
      if (!r.width || !r.height) return { ok: false, reason: 'hidden' };
      const root = el.getRootNode();
      const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
      const pts = [
        [0.5, 0.5],
        [0.25, 0.5],
        [0.75, 0.5],
        [0.5, 0.25],
        [0.5, 0.75],
      ];
      let lastHit = null;
      for (const [fx, fy] of pts) {
        const vx = r.left + r.width * fx;
        const vy = r.top + r.height * fy;
        if (vx < 0 || vy < 0 || vx >= win.innerWidth || vy >= win.innerHeight) continue;
        const hit = (root && typeof root.elementFromPoint === 'function' ? root : document).elementFromPoint(vx, vy);
        lastHit = hit;
        if (!hit) continue;
        const interactive = 'a,button,[role="button"],[role="option"],[role="tab"],[role="menuitem"],[role="radio"],[role="checkbox"],input,textarea,select,label,[tabindex]';
        const elHost = el.closest(interactive);
        const hitHost = hit.closest ? hit.closest(interactive) : null;
        if (el === hit || el.contains(hit) || hit.contains(el) || (elHost && hitHost && elHost === hitHost)) {
          let px = vx;
          let py = vy;
          try {
            for (let w = el.ownerDocument && el.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {
              const f = w.frameElement;
              const fr = f.getBoundingClientRect();
              const cs = getComputedStyle(f);
              px += fr.left + f.clientLeft + (parseFloat(cs.paddingLeft) || 0);
              py += fr.top + f.clientTop + (parseFloat(cs.paddingTop) || 0);
            }
          } catch {
            // Ignore
          }
          return {
            ok: true,
            x: Math.round(px),
            y: Math.round(py),
            tag: el.tagName.toLowerCase(),
            type: (el.getAttribute('type') || '').toLowerCase(),
            label: clean(el.innerText || getLabelForControl(el) || el.value || '', 80),
            isInput: el.matches('input, textarea, select, [contenteditable="true"]'),
            isSelect: el.tagName === 'SELECT',
          };
        }
      }
      return {
        ok: false,
        reason: 'covered',
        cover: lastHit ? `${lastHit.tagName} "${clean(lastHit.innerText, 40)}"` : 'viewport',
        x: Math.round(r.left + r.width / 2),
        y: Math.round(r.top + r.height / 2),
      };
    };

    return checkPoints();
  };

  const domClickFallback = (id, textHint = '') => {
    const prep = prepareTarget(id, textHint, false);
    const el = resolveNode(id, textHint, false);
    if (!el) return { ok: false, reason: 'not_found' };
    try {
      el.focus();
      el.click();
      return { ok: true, label: prep.label || textHint || id };
    } catch (err) {
      return { ok: false, reason: String(err) };
    }
  };

  const setNativeValue = (el, val) => {
    const proto = el.tagName === 'TEXTAREA'
      ? HTMLTextAreaElement.prototype
      : el.tagName === 'SELECT'
        ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype;
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && typeof desc.set === 'function') {
      desc.set.call(el, val);
    } else {
      el.value = val;
    }
  };

  const domSetValue = (id, textHint, value, options = {}) => {
    const el = resolveNode(id, textHint, true);
    if (!el) return { ok: false, reason: 'input_not_found' };
    el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
    el.focus();

    if (el.tagName === 'SELECT') {
      const targetStr = String(value ?? '').trim().toLowerCase();
      let matched = Array.from(el.options).find(
        (o) => String(o.value).trim().toLowerCase() === targetStr || clean(o.text, 120).toLowerCase() === targetStr
      );
      if (!matched) {
        matched = Array.from(el.options).find((o) => clean(o.text, 120).toLowerCase().includes(targetStr));
      }
      if (!matched) return { ok: false, reason: `option_not_found:${value}` };
      setNativeValue(el, matched.value);
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
      return { ok: true, selected: clean(matched.text, 80) };
    }

    if (el.isContentEditable) {
      if (options.clear !== false) el.textContent = '';
      el.textContent = options.clear === false ? `${el.textContent || ''}${value}` : String(value ?? '');
      el.dispatchEvent(new InputEvent('input', { bubbles: true, data: String(value ?? '') }));
      return { ok: true };
    }

    const nextVal = options.clear === false ? `${el.value || ''}${value}` : String(value ?? '');
    setNativeValue(el, nextVal);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    if (options.submit) {
      el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
      el.dispatchEvent(new KeyboardEvent('keypress', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
      el.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
      if (el.form && typeof el.form.requestSubmit === 'function') {
        try {
          el.form.requestSubmit();
        } catch {
          el.form.submit();
        }
      }
    }
    return { ok: true };
  };

  window.__webAgentExt = {
    version: 1,
    collectSnapshot,
    prepareTarget,
    domClickFallback,
    domSetValue,
  };
})();
