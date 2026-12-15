"""Bounded DOM snapshot primitives shared by the CDP surface."""
from types import SimpleNamespace

STATES = SimpleNamespace(STATE_SHOWING="showing", STATE_VISIBLE="visible", STATE_ENABLED="enabled",
                         STATE_CHECKED="checked", STATE_EDITABLE="editable", STATE_SELECTED="selected")

SNAPSHOT = r'''([key, nonce]) => {
  const state = window[key] ??= {nonce, ids: new WeakMap(), refs: new Map(), next: 0};
  for (const [id, ref] of state.refs) if (!ref.deref()?.isConnected) state.refs.delete(id);
  const nodes = [];
  function visit(el, parent, depth) {
    if (nodes.length >= 6000 || depth > 45) throw new Error('surface limit');
    if (['SCRIPT','STYLE','NOSCRIPT','TEMPLATE'].includes(el.tagName)) return;
    const visible = !!el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    if (!visible && getComputedStyle(el).display === 'none') return;
    const index = nodes.length, tag = el.tagName.toLowerCase();
    const declared = el.getAttribute('role');
    const roles = {button:'push button', checkbox:'check box', tab:'page tab', textbox:'entry',
                   row:'table row', listitem:'list item', menuitem:'menu item', status:'status bar',
                   dialog:'dialog', alert:'alert', link:'link'};
    let role = roles[declared] || ({a:'link',button:'push button',textarea:'entry',img:'image',
                                  tr:'table row',li:'list item',select:'combo box'})[tag] || 'static';
    if (tag === 'input') role = el.type === 'checkbox' ? 'check box' : 'entry';
    if (el === document.body) role = 'document web';
    let name = el.getAttribute('aria-label') || (el.getAttribute('aria-labelledby') || '').split(/\s+/)
      .map(id => document.getElementById(id)?.textContent || '').join(' ').trim();
    if (!name && role === 'entry') name = el.labels?.[0]?.innerText || el.getAttribute('placeholder') || '';
    if (!name && tag === 'img') name = el.getAttribute('alt') || '';
    if (!name && ['link','push button','menu item','page tab','check box'].includes(role)) name = el.innerText || '';
    if (!name && role === 'static') name = [...el.childNodes].filter(n => n.nodeType === Node.TEXT_NODE).map(n => n.textContent).join(' ');
    name = name.trim().replace(/\s+/g, ' ').slice(0, 1024);
    const flags = visible ? ['visible','showing'] : [];
    if (!el.matches(':disabled') && el.getAttribute('aria-disabled') !== 'true') flags.push('enabled');
    if (el.matches('input:not([type=checkbox]),textarea,[contenteditable=true]') && !el.readOnly) flags.push('editable');
    if (el.checked || el.getAttribute('aria-checked') === 'true') flags.push('checked');
    if (el.selected || el.getAttribute('aria-selected') === 'true') flags.push('selected');
    const attrs = ['class','src'].flatMap(k => el.getAttribute(k) ? [k + ':' + el.getAttribute(k).slice(0, 1024)] : []);
    const value = el.matches('input,textarea,select,[contenteditable=true]') ? (el.value ?? el.textContent).slice(0, 8192) : name;
    if (!state.ids.has(el)) state.ids.set(el, ++state.next);
    const id = state.ids.get(el);
    state.refs.set(id, new WeakRef(el));
    nodes.push({id,parent,role,name,flags,attrs,value,children:[]});
    if (parent !== null) nodes[parent].children.push(index);
    for (const child of el.children) visit(child, index, depth + 1);
  }
  visit(document.body, null, 0);
  return {nodes, nonce: state.nonce};
}'''


class State:
    def __init__(self, flags):
        self.flags = flags

    def contains(self, flag):
        return flag in self.flags