# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Claude browser use via the Anthropic Messages API (``browser_toolset_20260801``).

Anthropic's browser-native toolset (accessibility tree with element refs, ``find``,
``form_input``, ``get_page_text`` as well as mouse and keyboard) on the same Claude models.
Every call runs in AX Launchpad's own sandboxed Playwright session, so scope rules,
traffic identification and evidence are exactly as for every other agent.

Fidelity is "simulated": this is Anthropic's documented developer toolset, not the Claude in
Chrome product. The API doesn't filter the URLs Claude opens, so ``navigate`` enforces the test
scope here (and the session's network rules re-check every request and redirect).

The session keeps one tab: tab management members are switched off. Element refs live in a
private (isolated) script world of the executor, not in the page: the page can't see, forge or
move them. Refs are never handed out twice in a job; a ref whose element is gone (navigation,
re-render) is reported as stale, never resolved to another element.

Experimental: the toolset is new, and this executor is ours, not Anthropic's reference driver.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Any
from urllib.parse import urlsplit

from ..browser import PageUnresponsive, well_formed
from .base import AgentContext
from .claude_cu import ClaudeComputerUse, _mods
from .computer import ActionError, ComputerExecutor

TOOLSET = "browser"
TAB_ID = "tab-1"
MAX_READ = 50_000
FIELD_MAX = 4096
MAX_FIND = 20
# One tab per job: tab management and the members that widen what a page could make Claude do stay off.
DISABLED = ("new_tab", "switch_tab", "close_tab", "javascript_exec", "file_upload", "read_console", "read_network")
# Characters that would break or reorder a one-line field (as the Anthropic SDK's own toolset sanitiser).
_LINE_UNSAFE = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]+")
_REF_RE = re.compile(r"ref_\d{1,9}")
STALE = "{ref} is stale or not found on the current page. Re-read the page to get fresh references."
NO_VALUE_TYPES = ("date", "datetime-local", "month", "time", "week", "color", "range")
TRUE_WORDS = ("true", "1", "yes", "on", "checked", "check", "y")
_STOP = {"the", "a", "an", "to", "of", "for", "on", "in", "with", "and", "or", "that", "this", "please", "element",
         "which", "is", "it", "me", "my", "i", "at", "by", "from", "into", "then", "where", "you", "your", "page",
         "find", "click", "press", "tap", "select", "choose", "open", "go", "use"}
_ROLE_WORDS = {
    "button": {"button"}, "btn": {"button"}, "link": {"link"}, "links": {"link"},
    "checkbox": {"checkbox", "switch", "menuitemcheckbox"}, "check": {"checkbox"}, "toggle": {"switch", "checkbox"},
    "switch": {"switch"}, "radio": {"radio", "menuitemradio"}, "dropdown": {"combobox", "listbox"},
    "combobox": {"combobox"}, "listbox": {"listbox"}, "menu": {"menuitem", "menuitemcheckbox", "menuitemradio"},
    "field": {"textbox", "searchbox", "combobox", "spinbutton"}, "input": {"textbox", "searchbox", "spinbutton"},
    "textbox": {"textbox"}, "box": {"textbox", "searchbox", "checkbox"}, "heading": {"heading"},
    "title": {"heading"}, "tab": {"tab"}, "image": {"img"}, "img": {"img"}, "picture": {"img"}, "slider": {"slider"},
    "option": {"option"}, "table": {"table"}, "dialog": {"dialog"}, "search": {"searchbox"},
}

# The executor's private script world: element refs, the tree walk and the form helpers.
WORLD_JS = r"""
(() => {
  if (globalThis.AXL) return true;
  const byRef = new Map();      // ref -> WeakRef(element)
  const byEl = new WeakMap();   // element -> ref
  const UNSAFE = /[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]+/g;
  const wf = (s) => { s = String(s == null ? '' : s); return s.toWellFormed ? s.toWellFormed() : s; };
  const cut = (s, n) => { s = wf(s); if (s.length <= n) return s; let e = n;
    const c = s.charCodeAt(e - 1); if (c >= 0xD800 && c <= 0xDBFF) e--; return s.slice(0, e); };
  const clean = (s, max) => { s = wf(s).replace(UNSAFE, ' ').replace(/\s+/g, ' ').trim();
    return s.length > max ? cut(s, max) + '…' : s; };
  // Page text that imitates our own markup ("[ref_12]") is shown with parentheses instead.
  const q = (s) => s.replace(/"/g, "'").replace(/\[(\s*ref_\d+\s*)\]/gi, '($1)');
  const INTERACTIVE = new Set(['link','button','textbox','searchbox','checkbox','radio','combobox','listbox',
    'option','menuitem','menuitemcheckbox','menuitemradio','tab','switch','slider','spinbutton']);
  const TEXT_NAMED = new Set(['link','button','heading','paragraph','listitem','cell','columnheader','label',
    'term','definition','option','menuitem','menuitemcheckbox','menuitemradio','tab','alert','status','switch',
    'checkbox','radio']);
  const SKIP = new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','SVG','IFRAME','HEAD','META','LINK','OPTION','OPTGROUP']);
  const implicit = (el) => {
    const t = el.tagName.toLowerCase(), type = (el.getAttribute('type') || 'text').toLowerCase();
    if (t === 'a') return el.hasAttribute('href') ? 'link' : null;
    if (t === 'button' || t === 'summary' || (t === 'input' && ['button','submit','reset','image'].includes(type))) return 'button';
    if (t === 'input') return type === 'hidden' ? null : ({checkbox:'checkbox', radio:'radio', search:'searchbox',
      range:'slider', number:'spinbutton'}[type] || 'textbox');
    if (t === 'textarea') return 'textbox';
    if (t === 'select') return (el.multiple || el.size > 1) ? 'listbox' : 'combobox';
    if (/^h[1-6]$/.test(t)) return 'heading';
    if (t === 'img') return el.getAttribute('alt') === '' ? null : 'img';
    if (el.isContentEditable && (!el.parentElement || !el.parentElement.isContentEditable)) return 'textbox';
    return {nav:'navigation', main:'main', header:'banner', footer:'contentinfo', form:'form', table:'table',
      tr:'row', th:'columnheader', td:'cell', ul:'list', ol:'list', li:'listitem', dialog:'dialog',
      aside:'complementary', p:'paragraph', label:'label', dt:'term', dd:'definition',
      fieldset:'group'}[t] || null;
  };
  // A label's own text, without the text of the controls inside it (a select's options, a textarea).
  const labelText = (l) => { const c = l.cloneNode(true);
    c.querySelectorAll('select,textarea,input,option,button,script,style').forEach(e => e.remove());
    return c.textContent || ''; };
  const byId = (el, id) => { const r = el.getRootNode && el.getRootNode();
    return (r && r.getElementById && r.getElementById(id)) || document.getElementById(id); };
  const nameOf = (el, role) => {
    const al = el.getAttribute('aria-label'); if (al && al.trim()) return clean(al, 200);
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const s = lb.split(/\s+/).map(id => { const n = byId(el, id); return n ? labelText(n) : ''; }).join(' ');
      if (s.trim()) return clean(s, 200); }
    if (el.labels && el.labels.length) return clean(Array.from(el.labels).map(labelText).join(' '), 200);
    if (el.tagName === 'IMG') return clean(el.getAttribute('alt') || el.getAttribute('title'), 200);
    if (['textbox','searchbox','combobox','spinbutton','listbox'].includes(role))
      return clean(el.getAttribute('placeholder') || el.getAttribute('title'), 200);
    if (el.tagName === 'INPUT' && role === 'button') return clean(el.value || el.getAttribute('alt'), 200);
    if (TEXT_NAMED.has(role)) return clean(el.innerText || el.textContent, role === 'paragraph' ? 400 : 200);
    return clean(el.getAttribute('title'), 200);
  };
  const vis = (el) => {
    const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return null;
    const cs = getComputedStyle(el); if (cs.visibility === 'hidden' || cs.display === 'none') return null;
    return r;
  };
  const refOf = (el, st) => { let r = byEl.get(el);
    if (!r) { r = 'ref_' + (++st.next); byEl.set(el, r); byRef.set(r, new WeakRef(el)); } return r; };
  const resolve = (ref) => { const w = byRef.get(ref); const el = w && w.deref();
    if (!el || !el.isConnected) { if (w) byRef.delete(ref); return null; } return el; };
  const checkedOf = (el) => (el.tagName === 'INPUT' ? el.checked : el.getAttribute('aria-checked') === 'true');

  const readPage = (filter, maxDepth, rootRef, next) => {
    const vw = innerWidth, vh = innerHeight, st = {next};
    const shown = (el) => { const r = vis(el); if (!r) return false;
      return filter === 'all' || (r.bottom > 0 && r.right > 0 && r.top < vh && r.left < vw); };
    const lines = [], items = []; let truncated = false;
    const walk = (el, level) => {
      if (SKIP.has(el.tagName)) return;
      if (lines.length >= 4000) { truncated = true; return; }
      if (el.getAttribute('aria-hidden') === 'true') return;
      const role = (el.getAttribute('role') || '').split(/\s+/)[0] || implicit(el);
      let next = level;
      if (role && role !== 'presentation' && role !== 'none' && shown(el)
          && (filter !== 'interactive' || INTERACTIVE.has(role))) {
        const name = nameOf(el, role), ref = refOf(el, st);
        let extra = '';
        if (role === 'heading') extra += ' level=' + (el.getAttribute('aria-level') || el.tagName.slice(1));
        if (['textbox','searchbox','spinbutton','slider'].includes(role)) {
          const v = el.isContentEditable ? el.innerText : el.value;
          if (v) extra += ' value="' + q(clean(el.type === 'password' ? '••••' : v, 120)) + '"';
        }
        if (el.tagName === 'SELECT') {
          const sel = Array.from(el.selectedOptions || []).map(o => clean(o.text, 120));
          if (sel.length) extra += ' value="' + q(sel.join(', ')) + '"';
        }
        if (['checkbox','radio','switch','menuitemcheckbox','menuitemradio'].includes(role)) extra += checkedOf(el) ? ' checked' : ' unchecked';
        if (role === 'link') { const h = el.getAttribute('href') || ''; if (h && !h.startsWith('javascript:')) extra += ' href="' + q(clean(h, 120)) + '"'; }
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') extra += ' disabled';
        if (el.required || el.getAttribute('aria-required') === 'true') extra += ' required';
        if (el.getAttribute('aria-expanded')) extra += el.getAttribute('aria-expanded') === 'true' ? ' expanded' : ' collapsed';
        const line = role + (name ? ' "' + q(name) + '"' : '') + extra + ' [' + ref + ']';
        const indent = filter === 'interactive' ? '' : '  '.repeat(level);
        lines.push(indent + line);
        items.push({role, name, ref, line, interactive: INTERACTIVE.has(role)});
        next = level + 1;
        if (el.tagName === 'SELECT') {
          // Options: what form_input accepts (their text or value).
          const opts = Array.from(el.options || []);
          for (const o of opts.slice(0, 50)) {
            const v = o.value !== o.text.trim() ? ' value="' + q(clean(o.value, 80)) + '"' : '';
            lines.push((filter === 'interactive' ? '  ' : '  '.repeat(next)) + 'option "' + q(clean(o.text, 120)) + '"' + v
              + (o.selected ? ' selected' : '') + (o.disabled ? ' disabled' : ''));
          }
          if (opts.length > 50) lines.push((filter === 'interactive' ? '  ' : '  '.repeat(next)) + '(' + (opts.length - 50) + ' more options)');
          return;
        }
        if (next > maxDepth) return;
      } else if (filter !== 'interactive' && !role && shown(el)) {
        const own = Array.from(el.childNodes).filter(c => c.nodeType === 3).map(c => c.textContent).join(' ');
        const t = clean(own, 300);
        if (t) lines.push('  '.repeat(level) + 'text "' + q(t) + '"');
      }
      for (const c of el.children) walk(c, next);
      if (el.shadowRoot) for (const c of el.shadowRoot.children) walk(c, next);
    };
    let root = document.body;
    if (rootRef) { root = resolve(rootRef); if (!root) return {stale: true, next: st.next}; }
    if (root) walk(root, 0);
    return {text: lines.join('\n'), items, truncated, next: st.next};
  };

  // Where to click an element: scrolled into view, its centre, and what is on top at that point.
  const box = (ref) => {
    const el = resolve(ref); if (!el) return {stale: true};
    let r = vis(el); if (!r) return {hidden: true};
    if (r.top < 0 || r.left < 0 || r.bottom > innerHeight || r.right > innerWidth) {
      el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
      r = vis(el); if (!r) return {hidden: true};
    }
    const x = Math.min(Math.max(r.left + r.width / 2, 0), innerWidth - 1);
    const y = Math.min(Math.max(r.top + r.height / 2, 0), innerHeight - 1);
    let top = document.elementFromPoint(x, y);
    while (top && top.shadowRoot) { const inner = top.shadowRoot.elementFromPoint(x, y); if (!inner || inner === top) break; top = inner; }
    let covered = '';
    if (top && top !== el && !el.contains(top)) {
      let n = top, inside = false;
      while (n) { if (n === el) { inside = true; break; } n = n.parentNode || n.host; }
      if (!inside) { const nm = clean(top.getAttribute('aria-label') || top.innerText || '', 60);
        covered = top.tagName.toLowerCase() + (nm ? ' "' + q(nm) + '"' : ''); }
    }
    return {x, y, covered};
  };
  const info = (ref) => {
    const el = resolve(ref); if (!el) return {stale: true};
    const role = (el.getAttribute('role') || '').split(/\s+/)[0] || implicit(el) || '';
    return {tag: el.tagName.toLowerCase(), type: (el.getAttribute('type') || '').toLowerCase(), role,
      editable: !!el.isContentEditable, name: clean(nameOf(el, role) || el.getAttribute('name') || '', 80),
      disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
      readonly: !!el.readOnly, checked: checkedOf(el), multiple: !!el.multiple};
  };
  const selectOption = (ref, values) => {
    const el = resolve(ref); if (!el) return {stale: true};
    if (el.tagName !== 'SELECT') return {error: 'not a select'};
    const opts = Array.from(el.options);
    const pick = (v) => { v = String(v); const t = v.trim(), lo = t.toLowerCase();
      return opts.find(o => o.value === v) || opts.find(o => o.text.trim() === t)
        || opts.find(o => o.text.trim().toLowerCase() === lo) || opts.find(o => o.value.toLowerCase() === lo) || null; };
    const chosen = values.map(pick);
    if (chosen.some(o => !o) || (!el.multiple && chosen.length !== 1))
      return {missing: values.filter((v, i) => !chosen[i]).map(String),
              options: opts.slice(0, 30).map(o => clean(o.text, 80) + (o.value !== o.text.trim() ? ' (value ' + clean(o.value, 40) + ')' : ''))};
    if (chosen.some(o => o.disabled)) return {error: 'option is disabled'};
    if (el.multiple) for (const o of opts) o.selected = chosen.includes(o); else el.value = chosen[0].value;
    el.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    return {ok: true, shown: chosen.map(o => clean(o.text, 80)).join(', ')};
  };
  const deepActive = () => { let a = document.activeElement; while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement; return a; };
  const focusSelect = (ref) => {
    const el = resolve(ref); if (!el) return {stale: true};
    el.focus({preventScroll: false});
    if (deepActive() !== el) return {nofocus: true};
    if (el.isContentEditable) { const rg = document.createRange(); rg.selectNodeContents(el);
      const s = getSelection(); s.removeAllRanges(); s.addRange(rg); }
    else if (typeof el.select === 'function') { try { el.select(); } catch (e) {} }
    return {ok: true};
  };
  const isFocused = (ref) => { const el = resolve(ref); return !!el && deepActive() === el; };
  const setValue = (ref, v) => {  // date, time, color, range: no typing
    const el = resolve(ref); if (!el) return {stale: true};
    el.focus(); el.value = String(v);
    el.dispatchEvent(new Event('input', {bubbles: true, composed: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
    return {ok: el.value === String(v), value: el.value};
  };
  const valueOf = (ref) => { const el = resolve(ref); if (!el) return {stale: true};
    return {value: cut(el.isContentEditable ? el.innerText : (el.value == null ? '' : String(el.value)), 500), checked: checkedOf(el)}; };
  const domClick = (ref) => { const el = resolve(ref); if (!el) return {stale: true}; el.click(); return {ok: true}; };
  const scrollTo = (ref) => { const el = resolve(ref); if (!el) return {stale: true};
    el.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'}); return {ok: true}; };
  const pageText = (max) => { const m = document.querySelector('main, [role=main]');
    const t = ((m && m.innerText.trim().length > 200) ? m : document.body);
    return cut(t ? t.innerText : '', max); };
  globalThis.AXL = {readPage, box, info, selectOption, focusSelect, isFocused, setValue, valueOf, domClick, scrollTo, pageText};
  return true;
})()
"""


def one_line(text: Any, limit: int = FIELD_MAX) -> str:
    """A page-supplied value on one line: controls, line breaks and bidi marks folded to a space."""
    return _LINE_UNSAFE.sub(" ", well_formed(str(text or ""))).strip()[:limit]


def tab_url(url: str) -> str:
    """A URL as the model reads it: one line, and a padded one keeps no host to parse (as the SDK does)."""
    line = _LINE_UNSAFE.sub(" ", well_formed(url or "")).strip()
    return line if len(line) <= FIELD_MAX else "\u2026" + line[: FIELD_MAX - 1]


class ClaudeBrowserUse(ClaudeComputerUse):
    adapter = "claude_browser"
    batch_fail_text = "Not executed: an earlier action in this turn failed."

    def tools(self) -> list[dict[str, Any]]:
        return [{"type": "browser_toolset_20260801", "configs": {m: {"enabled": False} for m in DISABLED}}]

    async def run(self, ctx: AgentContext):
        self._state_url = ""
        self._state_title = ""
        return await super().run(ctx)

    # ------------------------------------------------------------------ batch plumbing

    async def _finish_batch(self, ex: ComputerExecutor, results: list[dict[str, Any]]) -> None:
        """Claude reads the page with read_page/screenshot itself; we only report tab changes."""
        for r in reversed(results):
            if r.get("is_error"):
                continue
            c = r.get("content")
            if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "browser_state" for b in c):
                return  # this turn already carries the current state
            if await self._state_changed(ex):
                blocks = [{"type": "text", "text": c}] if isinstance(c, str) else list(c or [])
                r["content"] = [*blocks, await self._browser_state(ex)]
            return

    async def _title(self, ex: ComputerExecutor) -> str:
        return await ex.s.title()

    async def _state_changed(self, ex: ComputerExecutor) -> bool:
        return ex.page.url != self._state_url or await self._title(ex) != self._state_title

    async def _browser_state(self, ex: ComputerExecutor) -> dict[str, Any]:
        url, title = ex.page.url, await self._title(ex)
        self._state_url, self._state_title = url, title
        return {"type": "browser_state", "tabs": [{
            "tab_id": TAB_ID, "title": one_line(title), "url": tab_url(url), "active": True,
        }]}

    # ------------------------------------------------------------------ the private world

    async def _world(self, ex: ComputerExecutor, fn: str, *args: Any, what: str = "page") -> Any:
        """Call AXL.<fn>(*args) in the executor's isolated world on the current document (created on first
        use and again after each cross-document navigation, which also makes every older ref stale)."""
        page = ex.page
        if getattr(self, "_cdp_page", None) is not page:
            self._cdp = await page.context.new_cdp_session(page)
            self._cdp_page = page
            self._ctx_id = None
            self._world_name = "axl_" + secrets.token_hex(6)
        expr = f"AXL.{fn}(...{json.dumps(list(args))})"
        for attempt in (0, 1):
            try:
                if self._ctx_id is None:
                    tree = await ex.s.bounded(self._cdp.send("Page.getFrameTree"), what)
                    w = await ex.s.bounded(self._cdp.send("Page.createIsolatedWorld", {
                        "frameId": tree["frameTree"]["frame"]["id"], "worldName": self._world_name}), what)
                    self._ctx_id = w["executionContextId"]
                    await ex.s.bounded(self._cdp.send("Runtime.evaluate", {
                        "expression": WORLD_JS, "contextId": self._ctx_id, "returnByValue": True}), what)
                res = await ex.s.bounded(self._cdp.send("Runtime.evaluate", {
                    "expression": expr, "contextId": self._ctx_id, "returnByValue": True}), what)
            except PageUnresponsive as e:
                raise ActionError(f"{e}; try again later or take a screenshot") from None
            except Exception as e:  # noqa: BLE001 - e.g. "Cannot find context": the document changed
                self._ctx_id = None
                if attempt == 0:
                    continue
                raise ActionError(f"could not read the page: {type(e).__name__}") from None
            if "exceptionDetails" in res:
                if "AXL is not defined" in json.dumps(res["exceptionDetails"]) and attempt == 0:
                    self._ctx_id = None  # a new document reused the id: set the world up again
                    continue
                raise ActionError("could not read the page (a script error)")
            return res.get("result", {}).get("value")
        raise ActionError("could not read the page")

    def _check_ref(self, target: Any) -> str:
        if not isinstance(target, dict) or target.get("type") != "ref" or not isinstance(target.get("ref"), str):
            raise ActionError("this action needs a ref target {type: ref, ref: ref_N} from read_page or find")
        ref = target["ref"]
        if not _REF_RE.fullmatch(ref):
            raise ActionError(f"{one_line(ref, 80)} is not a valid ref")
        return ref

    async def _ref_call(self, ex: ComputerExecutor, fn: str, ref: str, *args: Any) -> dict[str, Any]:
        res = await self._world(ex, fn, ref, *args) or {}
        if res.get("stale"):
            raise ActionError(STALE.format(ref=ref))
        return res

    # ------------------------------------------------------------------ member dispatch

    async def _execute(self, ex: ComputerExecutor, name: str, inp: dict[str, Any], toolset: str | None) -> Any:
        if toolset != TOOLSET:
            raise ActionError(f"unknown tool {one_line(name, 80)}")
        tab = inp.get("tab_id")
        if tab is not None and tab != TAB_ID:
            raise ActionError(f"tab {one_line(tab, 80)} doesn't exist; this session has one tab, {TAB_ID}")
        if name in DISABLED:
            raise ActionError(f"{name} isn't available in this test harness (one tab, no scripts or files)")

        if name == "navigate":
            return await self._navigate(ex, str(inp.get("url", "")))
        if name == "screenshot":
            png, _ = await ex.screenshot()
            return [self._img(png)]
        if name == "zoom":
            return [self._img(await ex.zoom(self._region_to_viewport(ex, inp.get("region"))))]
        if name in ("left_click", "right_click", "middle_click", "double_click", "triple_click"):
            x, y, note = await self._point(ex, inp.get("target"))
            button = {"right_click": "right", "middle_click": "middle"}.get(name, "left")
            clicks = {"double_click": 2, "triple_click": 3}.get(name, 1)
            await ex.click(x, y, button=button, clicks=clicks, modifiers=_mods(inp.get("modifiers")))
            await ex.screenshot()
            return f"Clicked {_where(inp.get('target'))}.{note}"
        if name == "hover":
            x, y, note = await self._point(ex, inp.get("target"))
            ex.ctx.tick()
            await ex.move(x, y)
            await ex._after("hover", {"x": x, "y": y})
            return f"Hovered over {_where(inp.get('target'))}.{note}"
        if name == "mouse_move":
            x, y = self._coord(ex, inp.get("target"))
            await ex.move(x, y)
            return "OK"
        if name in ("left_mouse_down", "left_mouse_up"):
            x, y = self._coord(ex, inp.get("target"))
            await ex.move(x, y)
            await (ex.mouse_down() if name == "left_mouse_down" else ex.mouse_up())
            return "OK"
        if name == "left_click_drag":
            await ex.drag([self._coord(ex, inp.get("from")), self._coord(ex, inp.get("target"))])
            await ex.screenshot()
            return "Dragged."
        if name == "scroll":
            x, y = self._coord(ex, inp.get("target"))
            asked = int(inp.get("scroll_amount", 3))
            amount = max(1, min(asked, 10))
            step = 100 * amount
            direction = inp.get("scroll_direction", "down")
            dx, dy = {"up": (0, -step), "down": (0, step), "left": (-step, 0), "right": (step, 0)}.get(direction, (0, step))
            await ex.scroll(x, y, dx, dy)
            note = "" if amount == asked else f" (by {amount}, not {asked}: scroll_amount is 1 to 10)"
            return f"Scrolled {one_line(direction, 20)}{note}."
        if name == "scroll_to":
            ref = self._check_ref(inp.get("target"))
            ex.ctx.tick()
            await self._ref_call(ex, "scrollTo", ref)
            await ex._after("scroll_to", {"ref": ref})
            return f"Scrolled {ref} into view."
        if name == "type":
            await ex.type_text(str(inp.get("text", "")))
            await ex.screenshot()
            return "Typed text."
        if name == "key":
            text = str(inp.get("text", ""))
            note = await ex.key(text, int(inp.get("repeat", 1)))
            await ex.screenshot()
            return f"Pressed {one_line(text, 200)}." + (f" {note}" if note else "")
        if name == "hold_key":
            text = str(inp.get("text", ""))
            d, note = await ex.hold_key(text, float(inp.get("duration", 1)))
            return f"Held {one_line(text, 200)} for {d:g}s{note}."
        if name == "wait":
            d, note = await ex.wait(float(inp.get("duration", 1)))
            return f"Waited {d:g}s{note}."
        if name == "read_page":
            return await self._read_page(ex, inp.get("filter"), inp.get("depth"), inp.get("ref"))
        if name == "find":
            return await self._find(ex, str(inp.get("query", "")))
        if name == "get_page_text":
            return await self._page_text(ex)
        if name == "form_input":
            return await self._form_input(ex, inp.get("target"), inp.get("value"))
        if name == "list_tabs":
            return [await self._browser_state(ex)]
        raise ActionError(f"{one_line(name, 80)} isn't supported by this executor")

    # ------------------------------------------------------------------ members

    async def _navigate(self, ex: ComputerExecutor, raw: str) -> Any:
        raw = raw.strip()
        if raw in ("back", "forward", "reload"):
            ex.ctx.tick()
            try:
                if raw == "back":
                    await ex.page.go_back(timeout=15_000)
                elif raw == "forward":
                    await ex.page.go_forward(timeout=15_000)
                else:
                    await ex.page.reload(timeout=15_000)
            except Exception as e:  # noqa: BLE001
                raise ActionError(f"{raw} failed: {type(e).__name__}") from None
            await ex._after(raw, {})
        else:
            url = _with_scheme(raw, ex.s.absolute)
            scheme = urlsplit(url).scheme.lower()
            if scheme not in ("http", "https"):
                raise ActionError(f"only http and https URLs can be opened, not {one_line(scheme, 40)}:")
            msg = await ex.navigate(url)  # scope-checked; redirects re-checked by the session's network rules
            if not msg.startswith("Loaded"):
                raise ActionError(msg)
        await ex.screenshot()
        return [{"type": "text", "text": f"Navigated to {tab_url(ex.page.url)}"}, await self._browser_state(ex)]

    def _coord(self, ex: ComputerExecutor, target: Any) -> tuple[int, int]:
        if not isinstance(target, dict) or target.get("type") != "coordinate":
            raise ActionError("this action needs a coordinate target {type: coordinate, x, y}")
        try:
            return self._to_viewport(ex, [target.get("x", -1), target.get("y", -1)])
        except ActionError as e:
            raise ActionError(str(e).replace(" screen", " viewport")) from None

    async def _point(self, ex: ComputerExecutor, target: Any) -> tuple[int, int, str]:
        """A click point for a coordinate or a ref (scrolled into view), and a note when something else is on
        top of the element there."""
        if isinstance(target, dict) and target.get("type") == "coordinate":
            x, y = self._coord(ex, target)
            return x, y, ""
        ref = self._check_ref(target)
        res = await self._ref_call(ex, "box", ref)
        if res.get("hidden"):
            raise ActionError(f"{ref} isn't visible, so it can't be clicked")
        note = ""
        if res.get("covered"):
            note = (f" Another element ({one_line(res['covered'], 120)}) is on top of {ref} at that point, so the "
                    "click may have gone to it.")
        return round(res["x"]), round(res["y"]), note

    async def _snapshot(self, ex: ComputerExecutor, filt: str, depth: int, ref: str | None) -> dict[str, Any]:
        res = await self._world(ex, "readPage", filt, depth, ref, getattr(self, "_next_ref", 0), what="read page")
        res = res or {}
        # Refs only ever count up, across documents too: a ref is never given to a second element.
        self._next_ref = max(getattr(self, "_next_ref", 0), int(res.get("next") or 0))
        return res

    async def _read_page(self, ex: ComputerExecutor, filt: Any, depth: Any, ref: Any) -> str:
        ex.ctx.check_time()
        filt = filt if filt in ("interactive", "all") else "visible"
        depth = max(1, min(int(depth or 15), 60))
        if ref is not None and not (isinstance(ref, str) and _REF_RE.fullmatch(ref)):
            raise ActionError(f"{one_line(repr(ref), 80)} is not a valid ref")
        res = await self._snapshot(ex, filt, depth, ref)
        if res.get("stale"):
            raise ActionError(STALE.format(ref=ref))
        text = well_formed(res.get("text") or "") or "(no visible elements)"
        ex.ctx.log.add("note", action="read_page", detail={"filter": filt, "elements": len(res.get("items", []))})
        if len(text) > MAX_READ:
            text = text[:MAX_READ] + "\n[Output truncated at 50,000 characters. Narrow it with depth or ref.]"
        elif res.get("truncated"):
            text += "\n[Tree truncated at 4,000 lines. Narrow it with depth or ref.]"
        return text

    async def _find(self, ex: ComputerExecutor, query: str) -> str:
        ex.ctx.check_time()
        raw = [w for w in re.findall(r"[a-z0-9%$.,]+", query.lower()) if w.strip(".,")]
        raw = [w.strip(".,") for w in raw]
        roles = set().union(*(_ROLE_WORDS[w] for w in raw if w in _ROLE_WORDS)) if raw else set()
        words = list(dict.fromkeys(w for w in raw if w not in _STOP and w not in _ROLE_WORDS and len(w) > 1))
        if not words and not roles:
            raise ActionError("find needs a description of the element")
        res = await self._snapshot(ex, "all", 60, None)
        scored: list[tuple[float, int, dict[str, Any]]] = []
        seen: set[str] = set()
        for i, it in enumerate(res.get("items", [])):
            if it.get("ref") in seen:
                continue
            seen.add(it.get("ref"))
            name = (it.get("name") or "").lower()
            toks = set(re.findall(r"[a-z0-9%$.]+", name))
            hits = sum(2.0 if w in toks else 1.0 if w in name else 0.0 for w in words)
            role_hit = it.get("role") in roles
            if not hits and not role_hit:
                continue
            if words and not hits:
                continue  # the role alone says little when the query names the element
            score = hits + (3.0 if role_hit else 0.0) + (0.5 if it.get("interactive") else 0.0)
            score -= min(2.0, len(name) / 120)  # long texts (paragraphs) mention everything
            scored.append((score, i, it))
        scored.sort(key=lambda p: (-p[0], p[1]))
        top = [it for _, _, it in scored[:MAX_FIND]]
        ex.ctx.log.add("note", action="find", detail={"query": query, "matches": len(scored)})
        if not top:
            return f'No elements matched "{one_line(query, 200)}". Try read_page.'
        out = "\n".join(well_formed(it.get("line") or f'{it["role"]} [{it["ref"]}]') for it in top)
        if len(scored) > MAX_FIND:
            out += f"\n[{len(scored) - MAX_FIND} more matches not shown. Describe the element more precisely.]"
        if res.get("truncated"):
            out += "\n[The page is very large; only its first 4,000 elements were searched.]"
        return out

    async def _page_text(self, ex: ComputerExecutor) -> str:
        ex.ctx.check_time()
        text = await self._world(ex, "pageText", MAX_READ + 1, what="page text") or ""
        text = re.sub(r"\n{3,}", "\n\n", well_formed(text)).strip()
        ex.ctx.log.add("note", action="get_page_text", detail={"chars": len(text)})
        if len(text) > MAX_READ:
            text = text[:MAX_READ] + "\n[Text truncated at 50,000 characters.]"
        return text or "(the page has no visible text)"

    async def _form_input(self, ex: ComputerExecutor, target: Any, value: Any) -> str:
        ref = self._check_ref(target)
        info = await self._ref_call(ex, "info", ref)
        ex.ctx.tick()
        if info.get("disabled"):
            raise ActionError(f"{ref} is disabled")
        tag, typ, role = info.get("tag"), info.get("type"), info.get("role")
        shown: str
        if tag == "select":
            values = value if isinstance(value, list) else [value]
            res = await self._ref_call(ex, "selectOption", ref, [str(v) for v in values])
            if res.get("missing") is not None:
                opts = "; ".join(one_line(o, 100) for o in res.get("options") or [])
                raise ActionError(f"{ref} has no option {one_line(', '.join(res['missing']), 200)!r}. "
                                  f"Its options: {opts}")
            if res.get("error"):
                raise ActionError(f"could not set {ref}: {res['error']}")
            shown = one_line(res.get("shown", ""), 200)
        elif typ in ("checkbox", "radio") or role in ("checkbox", "radio", "switch", "menuitemcheckbox",
                                                       "menuitemradio"):
            want = bool(value) if not isinstance(value, str) else value.strip().lower() in TRUE_WORDS
            if bool(info.get("checked")) != want:
                await self._toggle(ex, ref)
                if bool((await self._ref_call(ex, "valueOf", ref)).get("checked")) != want:
                    raise ActionError(f"could not {'check' if want else 'uncheck'} {ref}: it did not change")
            shown = "checked" if want else "unchecked"
        elif tag in ("input", "textarea") or info.get("editable") or role in ("textbox", "searchbox", "spinbutton",
                                                                              "combobox"):
            if info.get("readonly"):
                raise ActionError(f"{ref} is read-only")
            text = "" if value is None else str(value)
            if typ in NO_VALUE_TYPES:
                res = await self._ref_call(ex, "setValue", ref, text)
                if not res.get("ok"):
                    raise ActionError(f"{ref} did not accept {one_line(text, 100)!r} (it shows "
                                      f"{one_line(res.get('value', ''), 100)!r})")
            else:
                res = await self._ref_call(ex, "focusSelect", ref)
                if res.get("nofocus"):
                    raise ActionError(f"{ref} can't take focus, so it can't be filled")
                if not await self._world(ex, "isFocused", ref):
                    raise ActionError(f"focus moved away from {ref}; nothing was entered")
                if text:
                    await ex.page.keyboard.insert_text(text)
                else:
                    await ex.page.keyboard.press("Delete")
            shown = "••••" if typ == "password" else text
        elif tag == "label":
            raise ActionError(f"{ref} is a label; use the ref of its field (read_page lists it next to the label)")
        else:
            raise ActionError(f"{ref} ({one_line(role or tag, 40)}) isn't a form field; click it instead")
        after = await self._world(ex, "valueOf", ref) or {}
        await ex._after("form_input", {"field": info.get("name") or tag, "ref": ref, "value": shown})
        await ex.screenshot()
        msg = f"Set the value of {ref} to {shown!r}." if typ != "password" else f"Set the value of {ref}."
        now = after.get("value")
        if tag not in ("select",) and typ not in ("checkbox", "radio", "password") and role not in (
                "checkbox", "radio", "switch") and isinstance(now, str) and now != (str(value) if value is not None
                                                                                       else ""):
            msg += f" The field now shows {one_line(now, 200)!r}."
        return msg

    async def _toggle(self, ex: ComputerExecutor, ref: str) -> None:
        """Click a checkbox/radio/switch like a user; a visually hidden native input gets a DOM click."""
        res = await self._ref_call(ex, "box", ref)
        if res.get("hidden") or res.get("covered"):
            await self._ref_call(ex, "domClick", ref)
            return
        await ex.page.mouse.click(round(res["x"]), round(res["y"]))
        ex.mouse = (round(res["x"]), round(res["y"]))


def _where(target: Any) -> str:
    if isinstance(target, dict) and target.get("type") == "ref":
        return f"element {one_line(target.get('ref'), 40)}"
    if isinstance(target, dict):
        return f"({one_line(target.get('x'), 20)}, {one_line(target.get('y'), 20)})"
    return "the target"


def _with_scheme(raw: str, absolute: Any) -> str:
    """Paths resolve against the site; a URL without a scheme means https:// (as the toolset docs say)."""
    if raw.startswith("/"):
        return absolute(raw)
    return raw if "://" in raw or raw.split(":", 1)[0].lower() in ("javascript", "data", "file", "about", "chrome") \
        else "https://" + raw
