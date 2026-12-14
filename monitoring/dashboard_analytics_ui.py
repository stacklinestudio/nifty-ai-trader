"""Phase 2 Piece 19: front-end for the analytics sections of the Command Center.

Kept out of the 2,700-line `live_status_server.py` monolith: that module
only includes `analytics_sections_html()`, `ANALYTICS_CSS`, `analytics_js()`
and `analytics_nav_html()`.

Rendering rules (tested in a real browser):
- The page ships EMPTY skeletons; every value arrives as JSON from
  `/api/analytics/<panel>` and is rendered with createElement/textContent
  only -- no innerHTML, no Markdown, no HTML from any record or AI text.
- The front end never computes an evidence class, a classification, a rate
  or an eligibility; it renders the backend's view model verbatim.
- Each panel polls on its own: an in-flight guard (no overlap), a request
  sequence number (an older response never overwrites a newer one), a
  timeout, and its own LIVE / STALE / DISCONNECTED / NO_DATA badge with the
  last successful update time. One panel succeeding never marks another LIVE.
- Polling pauses while the tab is hidden and resumes with an immediate poll.
- Read-only: no <form>, no <button>; paging and date filters are links and
  date inputs that only change the GET query of a read-only endpoint.
"""

from __future__ import annotations

import json
from html import escape

from monitoring.dashboard_analytics import (
    ANALYTICS_DISCONNECT_AFTER_SECONDS,
    ANALYTICS_POLL_SECONDS,
    ANALYTICS_PREFIX,
    ANALYTICS_STALE_AFTER_SECONDS,
    DEFAULT_LIMIT,
    PANELS,
)

ANALYTICS_REQUEST_TIMEOUT_SECONDS = 15

# (panel, title, one-line purpose). Order = page order.
PANEL_TITLES: tuple[tuple[str, str, str], ...] = (
    ("command", "Command Center", "Operational state at a glance — each block names its own source."),
    ("trading", "Live Trading", "Signals, lifecycle stages, positions and trades — signals are never trades."),
    ("strategy", "Strategy Intelligence", "Registry eligibility/promotion (authoritative) and research results, kept separate."),
    ("regime", "Market Regime", "Regimes recorded by the live detector; unsupported regimes are labelled, never invented."),
    ("learning", "AI Learning", "Recorded learning evidence; rates only when the backend marks evidence sufficient."),
    ("review", "Multi-Model Review", "Recorded review runs; read-only, never triggers an AI call."),
    ("research", "Strategy Research", "Recorded research reports — underlying index proxy, assumed costs."),
    ("risk", "Risk & Execution", "Configured limits and recorded risk/execution state — display only."),
    ("health", "System Health", "Cached health-gate checks and recorded subsystem activity; UNKNOWN when not computed."),
    ("history", "Historical Analytics", "Daily activity by source; evidence classes are never blended."),
)
assert tuple(p for p, _, _ in PANEL_TITLES) == PANELS

_FILTER_PANELS = {"trading": True, "regime": True, "history": True}


def analytics_nav_html() -> str:
    """A separate link list (NOT inside the existing `side-nav`, whose
    anchor count is pinned by existing tests)."""
    links = "".join(
        f'<li><a href="#analytics-{p}" class="analytics-nav-link">{escape(title)}</a></li>' for p, title, _ in PANEL_TITLES
    )
    return f'<p class="analytics-nav-title">Analytics</p><ul class="analytics-links" aria-label="Analytics sections">{links}</ul>'


def _controls_html(panel: str) -> str:
    if panel not in _FILTER_PANELS:
        return ""
    return (
        f'<div class="analytics-controls" data-analytics-controls="{panel}">'
        f'<label>From <input type="date" data-analytics-start="{panel}" aria-label="{panel} start date"></label>'
        f'<label>To <input type="date" data-analytics-end="{panel}" aria-label="{panel} end date"></label>'
        f'<a href="#analytics-{panel}" class="analytics-link" role="button" data-analytics-apply="{panel}">Apply dates</a>'
        f'<a href="#analytics-{panel}" class="analytics-link" role="button" data-analytics-clear="{panel}">Clear</a>'
        f'<span class="analytics-filter-error" data-analytics-filter-error="{panel}" role="status"></span>'
        "</div>"
    )


def analytics_sections_html() -> str:
    sections = []
    for panel, title, purpose in PANEL_TITLES:
        sections.append(
            f'<section class="card card-wide analytics-panel" id="analytics-{panel}" data-analytics-panel="{panel}" '
            f'aria-labelledby="analytics-{panel}-title">'
            f'<div class="analytics-head"><h2 id="analytics-{panel}-title">{escape(title)}</h2>'
            f'<span class="badge badge-no-data analytics-fresh" data-analytics-fresh="{panel}" role="status">LOADING</span></div>'
            f'<p class="label">{escape(purpose)}</p>'
            f'<p class="analytics-meta" data-analytics-meta="{panel}">Waiting for first update…</p>'
            f"{_controls_html(panel)}"
            f'<div class="analytics-body" data-analytics-body="{panel}" aria-live="polite"><p class="not-yet">LOADING</p></div>'
            "</section>"
        )
    return '<div class="analytics-grid" id="analytics">' + "".join(sections) + "</div>"


ANALYTICS_CSS = """
.analytics-grid { display: grid; grid-template-columns: 1fr; gap: var(--sp-5); margin-top: var(--sp-5); }
.analytics-panel { min-width: 0; }
.analytics-head { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-3); flex-wrap: wrap; }
.analytics-head h2 { margin: 0; }
.analytics-meta { color: var(--muted); font-family: var(--font-mono); font-size: var(--fs-xs); margin: 0 0 var(--sp-3) 0; user-select: text; overflow-wrap: anywhere; }
.analytics-fresh.fresh-live { background: rgba(16,185,129,0.18); color: var(--ok); }
.analytics-body { display: flex; flex-direction: column; gap: var(--sp-4); min-width: 0; }
.a-banner { border-radius: var(--radius-sm); padding: var(--sp-2) var(--sp-3); font-size: var(--fs-sm); font-weight: 600; border: 1px solid var(--border); overflow-wrap: anywhere; user-select: text; }
.a-banner.tone-danger { background: rgba(239,68,68,0.12); color: var(--fail); border-color: rgba(239,68,68,0.4); }
.a-banner.tone-warn { background: rgba(245,158,11,0.12); color: var(--amber); border-color: rgba(245,158,11,0.4); }
.a-banner.tone-info { background: rgba(90,100,116,0.18); color: var(--text); }
.a-block-title { font-size: var(--fs-sm); color: var(--text-dim); font-weight: 600; margin: 0 0 var(--sp-2) 0; }
.a-kv { display: grid; grid-template-columns: minmax(180px, 34%) 1fr; gap: 4px var(--sp-3); margin: 0; }
.a-kv dt { color: var(--muted); font-size: var(--fs-sm); }
.a-kv dd { margin: 0; font-family: var(--font-mono); font-size: var(--fs-sm); user-select: text; overflow-wrap: anywhere; }
.a-kv dd.tone-danger { color: var(--fail); }
.a-table-wrap { overflow-x: auto; border: 1px solid var(--border-soft); border-radius: var(--radius-sm); }
.a-table { border-collapse: collapse; width: 100%; font-size: var(--fs-xs); }
.a-table th { text-align: left; color: var(--muted); font-weight: 600; padding: 6px 8px; border-bottom: 1px solid var(--border); white-space: nowrap; position: sticky; top: 0; background: var(--card); }
.a-table td { padding: 5px 8px; border-bottom: 1px solid var(--border-soft); font-family: var(--font-mono); vertical-align: top; user-select: text; overflow-wrap: anywhere; max-width: 420px; }
.a-empty { color: var(--muted); font-weight: 700; letter-spacing: 0.03em; font-size: var(--fs-sm); margin: 0; }
.a-note { color: var(--muted); font-size: var(--fs-xs); margin: var(--sp-1) 0 0 0; }
.a-pager { display: flex; gap: var(--sp-3); align-items: center; font-size: var(--fs-xs); margin-top: var(--sp-2); color: var(--muted); }
.analytics-link { color: var(--accent); text-decoration: none; font-size: var(--fs-xs); font-weight: 600; cursor: pointer; }
.analytics-link[aria-disabled="true"] { color: var(--muted); pointer-events: none; }
.analytics-controls { display: flex; gap: var(--sp-3); align-items: center; flex-wrap: wrap; font-size: var(--fs-xs); color: var(--muted); margin-bottom: var(--sp-3); }
.analytics-controls input { background: var(--card-alt); color: var(--text); border: 1px solid var(--border); border-radius: 4px; padding: 2px 6px; font-family: var(--font-mono); }
.analytics-filter-error { color: var(--fail); }
.a-bars { display: flex; flex-direction: column; gap: 4px; }
.a-bar-row { display: grid; grid-template-columns: minmax(120px, 28%) 1fr auto; gap: var(--sp-2); align-items: center; font-size: var(--fs-xs); font-family: var(--font-mono); }
.a-bar-track { background: var(--card-alt); border-radius: 3px; height: 10px; overflow: hidden; }
.a-bar-fill { background: var(--accent); height: 100%; }
.a-text { white-space: pre-wrap; font-family: var(--font-mono); font-size: var(--fs-xs); background: var(--card-alt); border-radius: var(--radius-sm); padding: var(--sp-2) var(--sp-3); margin: 0; user-select: text; overflow-wrap: anywhere; }
.a-text-label { font-size: var(--fs-xs); color: var(--amber); font-weight: 700; }
.a-list { margin: 0; padding-left: 1.2em; font-size: var(--fs-xs); font-family: var(--font-mono); user-select: text; }
.analytics-nav-title { color: var(--muted); font-size: var(--fs-xs); text-transform: uppercase; letter-spacing: 0.08em; margin: var(--sp-4) 0 var(--sp-1) 0; }
.analytics-links { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 2px; }
.analytics-nav-link { color: var(--text-dim); text-decoration: none; font-size: var(--fs-sm); padding: 3px 8px; display: block; border-radius: 4px; }
.analytics-nav-link:hover { background: var(--card-alt); color: var(--text); }
@media (max-width: 900px) {
  .analytics-links { flex-direction: row; flex-wrap: wrap; }
  .a-kv { grid-template-columns: 1fr; }
  .a-bar-row { grid-template-columns: 1fr; }
}
"""


_JS_TEMPLATE = r"""
(function() {
  // Phase 2 Piece 19: per-panel slow-tier analytics. See
  // monitoring/dashboard_analytics_ui.py for the rendering rules.
  var PANELS = __PANELS__;
  var PREFIX = __PREFIX__;
  var POLL_MS = __POLL_MS__;
  var STALE_AFTER_S = __STALE_S__;
  var DISCONNECT_AFTER_S = __DISCONNECT_S__;
  var TIMEOUT_MS = __TIMEOUT_MS__;
  var DEFAULT_LIMIT = __DEFAULT_LIMIT__;
  var FRESH = { LIVE: 'LIVE', STALE: 'STALE', DISCONNECTED: 'DISCONNECTED', NO_DATA: 'NO_DATA' };

  var state = {};
  PANELS.forEach(function(p) {
    var saved = null;
    try { saved = JSON.parse(window.sessionStorage.getItem('analytics-params-' + p) || 'null'); } catch (e) { saved = null; }
    state[p] = { inFlight: false, controller: null, seq: 0, appliedSeq: 0, appliedAsOf: null, lastSuccessAt: null,
                 lastAsOf: null, serverAgeS: null, receivedAt: null, lastStatus: null, lastError: null, attempts: 0, params: saved || {} };
  });

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = String(text);
    return e;
  }

  function q(attr, panel) { return document.querySelector('[' + attr + '="' + panel + '"]'); }

  function url(panel) {
    var params = state[panel].params, parts = [];
    Object.keys(params).sort().forEach(function(k) {
      if (params[k] !== null && params[k] !== undefined && params[k] !== '') {
        parts.push(encodeURIComponent(k) + '=' + encodeURIComponent(String(params[k])));
      }
    });
    return PREFIX + panel + (parts.length ? '?' + parts.join('&') : '');
  }

  function blockTitle(block) { return el('p', 'a-block-title', block.title || ''); }

  function renderKV(block) {
    var wrap = el('div', 'a-block a-block-kv'); wrap.appendChild(blockTitle(block));
    var dl = el('dl', 'a-kv');
    (block.items || []).forEach(function(item) {
      dl.appendChild(el('dt', null, item.label));
      dl.appendChild(el('dd', item.tone ? 'tone-' + item.tone : null, item.value));
    });
    wrap.appendChild(dl);
    return wrap;
  }

  function renderTable(panel, block) {
    var wrap = el('div', 'a-block a-block-table'); wrap.appendChild(blockTitle(block));
    var rows = block.rows || [];
    if (!rows.length) {
      wrap.appendChild(el('p', 'a-empty', block.empty || 'NO_DATA'));
    } else {
      var scroll = el('div', 'a-table-wrap');
      var table = el('table', 'a-table');
      var thead = el('thead'), hr = el('tr');
      (block.columns || []).forEach(function(c) { var th = el('th', null, c); th.setAttribute('scope', 'col'); hr.appendChild(th); });
      thead.appendChild(hr); table.appendChild(thead);
      var tbody = el('tbody');
      rows.forEach(function(r) {
        var tr = el('tr');
        r.forEach(function(cell) { tr.appendChild(el('td', null, cell)); });
        tbody.appendChild(tr);
      });
      table.appendChild(tbody); scroll.appendChild(table); wrap.appendChild(scroll);
    }
    if (block.note) wrap.appendChild(el('p', 'a-note', block.note));
    if (block.page) wrap.appendChild(renderPager(panel, block.page));
    return wrap;
  }

  function pagerLink(panel, label, offset, attr) {
    var a = el('a', 'analytics-link', label);
    a.setAttribute('href', '#analytics-' + panel);
    a.setAttribute('role', 'button');
    a.setAttribute(attr, panel);
    if (offset === null || offset === undefined) {
      a.setAttribute('aria-disabled', 'true');
    } else {
      a.addEventListener('click', function(ev) {
        ev.preventDefault();
        setParams(panel, Object.assign({}, state[panel].params, { offset: offset }));
      });
    }
    return a;
  }

  function renderPager(panel, page) {
    var div = el('div', 'a-pager');
    div.appendChild(pagerLink(panel, '‹ Newer', page.prev_offset, 'data-analytics-prev'));
    var shown = page.total ? (page.offset + 1) + '–' + Math.min(page.offset + page.limit, page.total) : '0';
    div.appendChild(el('span', 'a-page-info', shown + ' of ' + page.total));
    div.appendChild(pagerLink(panel, 'Older ›', page.next_offset, 'data-analytics-next'));
    return div;
  }

  function renderBars(block) {
    var wrap = el('div', 'a-block a-block-bars'); wrap.appendChild(blockTitle(block));
    wrap.appendChild(el('p', 'a-note', 'Metric: ' + (block.metric || '') + ' · Evidence: ' + (block.evidence_label || '')
      + ' · n = ' + (block.total || 0)));
    var items = block.items || [];
    if (!items.length) { wrap.appendChild(el('p', 'a-empty', block.empty || 'NO_DATA')); return wrap; }
    var list = el('div', 'a-bars');
    var max = Math.max.apply(null, items.map(function(i) { return i.count; }).concat([1]));
    items.forEach(function(i) {
      var row = el('div', 'a-bar-row');
      row.appendChild(el('span', null, i.label));
      var track = el('div', 'a-bar-track'); var fill = el('div', 'a-bar-fill');
      fill.style.width = Math.round((i.count / max) * 100) + '%';
      track.appendChild(fill); row.appendChild(track);
      row.appendChild(el('span', null, i.count + ' (' + i.share + ')'));
      list.appendChild(row);
    });
    wrap.appendChild(list);
    return wrap;
  }

  function renderText(block) {
    var wrap = el('div', 'a-block a-block-text'); wrap.appendChild(blockTitle(block));
    wrap.appendChild(el('span', 'a-text-label', block.label || 'UNTRUSTED TEXT'));
    wrap.appendChild(el('pre', 'a-text', block.text || ''));
    return wrap;
  }

  function renderList(block) {
    var wrap = el('div', 'a-block a-block-list'); wrap.appendChild(blockTitle(block));
    var items = block.items || [];
    if (!items.length) { wrap.appendChild(el('p', 'a-empty', block.empty || 'NONE')); return wrap; }
    var ul = el('ul', 'a-list');
    items.forEach(function(i) { ul.appendChild(el('li', null, i)); });
    wrap.appendChild(ul);
    return wrap;
  }

  function renderBody(panel, body) {
    var container = q('data-analytics-body', panel);
    if (!container) return;
    var frag = document.createDocumentFragment();
    var view = body.view || {};
    (view.banners || []).forEach(function(b) {
      var div = el('div', 'a-banner tone-' + (b.tone || 'info'), b.text); div.setAttribute('role', 'note'); frag.appendChild(div);
    });
    (view.blocks || []).forEach(function(block) {
      var node = block.type === 'kv' ? renderKV(block)
        : block.type === 'table' ? renderTable(panel, block)
        : block.type === 'bars' ? renderBars(block)
        : block.type === 'text' ? renderText(block)
        : block.type === 'list' ? renderList(block) : null;
      if (node) frag.appendChild(node);
    });
    if (!(view.banners || []).length && !(view.blocks || []).length) frag.appendChild(el('p', 'a-empty', 'NO_DATA'));
    container.replaceChildren(frag);
  }

  function fmtTime(ms) {
    if (ms === null || ms === undefined) return '—';
    var d = new Date(ms); return d.toLocaleTimeString('en-GB', { hour12: false });
  }

  function computeFreshness(panel) {
    var st = state[panel], now = Date.now();
    if (st.lastSuccessAt === null) return st.lastError ? FRESH.DISCONNECTED : null;
    if ((now - st.lastSuccessAt) / 1000 > DISCONNECT_AFTER_S) return FRESH.DISCONNECTED;
    if (st.lastStatus === 'NO_DATA' || st.lastStatus === 'ERROR') return FRESH.NO_DATA;
    // Age in server time (served_at - as_of) plus time since receipt -- never
    // client-clock minus server-clock, which a skewed device would distort.
    var age = st.serverAgeS !== null ? st.serverAgeS + (now - st.receivedAt) / 1000
      : (st.lastAsOf !== null ? (now - st.lastAsOf) / 1000 : 0);
    if (age > STALE_AFTER_S) return FRESH.STALE;
    return FRESH.LIVE;
  }

  function applyFreshness(panel) {
    var badge = q('data-analytics-fresh', panel), st = state[panel];
    var f = computeFreshness(panel);
    var section = q('data-analytics-panel', panel);
    if (section) section.setAttribute('data-freshness', f || 'LOADING');
    if (!badge) return;
    badge.className = 'badge analytics-fresh ' + (f === FRESH.LIVE ? 'fresh-live' : f === FRESH.STALE ? 'badge-stale'
      : f === FRESH.DISCONNECTED ? 'badge-disconnected' : 'badge-no-data');
    badge.textContent = f || 'LOADING';
    var meta = q('data-analytics-meta', panel);
    if (meta && st.lastError && f === FRESH.DISCONNECTED) {
      meta.textContent = 'Last successful update ' + fmtTime(st.lastSuccessAt) + ' · ' + st.lastError
        + (st.lastSuccessAt === null ? '' : ' · showing the last received data, marked ' + f);
    }
  }

  function renderMeta(panel, body) {
    var m = body.meta || {}, meta = q('data-analytics-meta', panel);
    if (!meta) return;
    var parts = ['Last successful update ' + fmtTime(state[panel].lastSuccessAt),
                 'server as of ' + (m.as_of || '—'),
                 'latest record ' + (m.data_as_of || '—'),
                 'evidence ' + (m.evidence_label || 'INSUFFICIENT_EVIDENCE — PROVENANCE MISSING')];
    if (m.source_id) parts.push('source ' + m.source_id);
    if (m.snapshot_id) parts.push('snapshot ' + m.snapshot_id);
    if (m.reason) parts.push('reason: ' + m.reason);
    if ((m.limitations || []).length) parts.push('limitations: ' + m.limitations.join(' | '));
    meta.textContent = parts.join(' · ');
  }

  // Applies one response for `panel`, issued as request number `seq`.
  // A response older than the newest one already applied (by request
  // order, then by server as_of) is dropped -- never overwrites newer data.
  function applyResponse(panel, body, seq) {
    var st = state[panel];
    if (!body || !body.meta) { st.lastError = 'malformed response'; applyFreshness(panel); return false; }
    var asOf = new Date(body.meta.as_of).getTime();
    if (seq < st.appliedSeq) return false;
    if (seq === st.appliedSeq && st.appliedAsOf !== null && asOf < st.appliedAsOf) return false;
    st.appliedSeq = seq; st.appliedAsOf = asOf;
    st.lastSuccessAt = Date.now(); st.lastAsOf = isNaN(asOf) ? null : asOf;
    var servedAt = body.served_at ? new Date(body.served_at).getTime() : NaN;
    st.serverAgeS = (!isNaN(servedAt) && !isNaN(asOf)) ? Math.max(0, (servedAt - asOf) / 1000) : null;
    st.receivedAt = st.lastSuccessAt;
    st.lastStatus = body.meta.status; st.lastError = null;
    renderBody(panel, body);
    renderMeta(panel, body);
    applyFreshness(panel);
    return true;
  }

  function fetchPanel(panel, force) {
    var st = state[panel];
    if (st.inFlight && !force) return;
    if (st.inFlight && st.controller) st.controller.abort();
    var seq = ++st.seq;
    st.inFlight = true; st.attempts += 1;
    var controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    st.controller = controller;
    var timer = setTimeout(function() { if (controller) controller.abort(); }, TIMEOUT_MS);
    fetch(url(panel), { cache: 'no-store', signal: controller ? controller.signal : undefined })
      .then(function(r) { return r.json().then(function(b) { return { ok: r.ok, status: r.status, body: b }; }); })
      .then(function(res) {
        clearTimeout(timer);
        if (seq === st.seq) { st.inFlight = false; st.controller = null; }
        if (!res.ok) {
          if (seq !== st.seq) return;
          st.lastError = 'HTTP ' + res.status + (res.body && res.body.detail ? ' — ' + res.body.detail : '');
          var err = q('data-analytics-filter-error', panel);
          if (err && res.status === 400) err.textContent = st.lastError;
          applyFreshness(panel);
          return;
        }
        var err2 = q('data-analytics-filter-error', panel); if (err2) err2.textContent = '';
        applyResponse(panel, res.body, seq);
      })
      .catch(function(e) {
        clearTimeout(timer);
        if (seq !== st.seq) return;  // superseded by a newer request
        st.inFlight = false; st.controller = null;
        st.lastError = (e && e.name === 'AbortError') ? 'request timed out' : 'connection failed';
        applyFreshness(panel);
      });
  }

  function setParams(panel, params) {
    state[panel].params = params;
    try { window.sessionStorage.setItem('analytics-params-' + panel, JSON.stringify(params)); } catch (e) { /* storage unavailable */ }
    fetchPanel(panel, true);
  }

  function wireControls(panel) {
    var apply = q('data-analytics-apply', panel), clear = q('data-analytics-clear', panel);
    var start = q('data-analytics-start', panel), end = q('data-analytics-end', panel);
    if (start && state[panel].params.start) start.value = state[panel].params.start;
    if (end && state[panel].params.end) end.value = state[panel].params.end;
    if (apply) apply.addEventListener('click', function(ev) {
      ev.preventDefault();
      var p = Object.assign({}, state[panel].params, { start: start ? start.value : '', end: end ? end.value : '' });
      delete p.offset;
      setParams(panel, p);
    });
    if (clear) clear.addEventListener('click', function(ev) {
      ev.preventDefault();
      if (start) start.value = ''; if (end) end.value = '';
      setParams(panel, {});
    });
  }

  function pollAll() { PANELS.forEach(function(p) { fetchPanel(p, false); }); }

  var intervalId = null;
  function start() { if (intervalId !== null) return; pollAll(); intervalId = setInterval(pollAll, POLL_MS); }
  function stop() { if (intervalId === null) return; clearInterval(intervalId); intervalId = null; }

  PANELS.forEach(wireControls);
  setInterval(function() { PANELS.forEach(applyFreshness); }, 1000);
  document.addEventListener('visibilitychange', function() { if (document.hidden) { stop(); } else { start(); } });
  window.addEventListener('pagehide', stop);
  start();

  // Test-only hooks (Playwright); never used by production code paths.
  window.__dashboardAnalytics = {
    fetchPanel: fetchPanel, applyResponse: applyResponse, setParams: setParams, stopPolling: stop, startPolling: start,
    freshness: computeFreshness, isInFlight: function(p) { return state[p].inFlight; },
    attempts: function(p) { return state[p].attempts; }, nextSeq: function(p) { return state[p].seq + 1; },
    url: url,
  };
})();
"""


def analytics_js() -> str:
    """The analytics client script. Values are JSON-encoded config only;
    no record data is ever embedded in the page."""
    replacements = {
        "__PANELS__": json.dumps(list(PANELS)),
        "__PREFIX__": json.dumps(ANALYTICS_PREFIX),
        "__POLL_MS__": str(ANALYTICS_POLL_SECONDS * 1000),
        "__STALE_S__": str(ANALYTICS_STALE_AFTER_SECONDS),
        "__DISCONNECT_S__": str(ANALYTICS_DISCONNECT_AFTER_SECONDS),
        "__TIMEOUT_MS__": str(ANALYTICS_REQUEST_TIMEOUT_SECONDS * 1000),
        "__DEFAULT_LIMIT__": str(DEFAULT_LIMIT),
    }
    js = _JS_TEMPLATE
    for token, value in replacements.items():
        js = js.replace(token, value)
    return js
