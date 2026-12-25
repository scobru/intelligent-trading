"""
Dashboard web per DCA & Portfolio Rebalancer su Base.

Standard library HTTP server (senza Flask/FastAPI), identica struttura ai bot fratelli:
  - Valore totale portafoglio ed equity curve
  - Crypto Fear & Greed Index e moltiplicatore DCA dinamico
  - Pesi attuali vs Pesi target con indicatore visuale del drift
  - Storico operazioni DCA e ribilanciamento
  - Pulsante 'Esegui ciclo ora'
"""

import json
import logging
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()

import config
import dashboard_auth
import db_utils
from base_client import BaseClient
from dca_manager import DcaManager

logger = logging.getLogger("dashboard")

HOST = os.getenv("DASHBOARD_HOST", "127.0.0.1")
PORT = int(os.getenv("DASHBOARD_PORT", os.getenv("PORT", "3000")))
RUN_TOKEN = os.getenv("DASHBOARD_RUN_TOKEN", "")
_run_lock = threading.Lock()


def _get_coordinator_allocation(agent_id: str):
    """Legge l'allocazione virtuale corrente dal ledger del Master Coordinator (se presente)."""
    candidates = [
        os.getenv("COORDINATOR_PAPER_LEDGER", "").strip(),
        "/data/coordinator/paper_treasury.json",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "coordinator", "data", "paper_treasury.json"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "coordinator", "paper_treasury.json"),
    ]
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                allocs = (json.load(fh) or {}).get("virtual_allocations") or {}
            if agent_id in allocs and allocs[agent_id] is not None:
                return float(allocs[agent_id])
        except Exception:
            continue
    return None


def _scale_dca_status(status: Dict[str, Any]) -> Dict[str, Any]:
    """Allinea il paper book DCA al budget reale assegnato dal Coordinator (senza gas ETH nell'equity)."""
    if not isinstance(status, dict) or status.get("mode") != "paper":
        return status
    status = dict(status)
    op_total = float(status.get("total_value_usd") or 0.0)
    paper = dict(status.get("paper") or {})
    raw_init = float(paper.get("initial_usdc") or 0.0)
    if paper:
        paper["current_value_usd"] = round(op_total, 2)
        if raw_init > 0:
            paper["pnl_usd"] = round(op_total - raw_init, 2)
            paper["pnl_pct"] = round(paper["pnl_usd"] / raw_init * 100.0, 2)

    alloc_usd = _get_coordinator_allocation("dca")
    if alloc_usd is not None and alloc_usd >= 0 and raw_init > 0 and abs(alloc_usd - raw_init) > 0.01:
        scale = alloc_usd / raw_init
        scaled_total = round(op_total * scale, 2)
        status["total_value_usd"] = scaled_total
        bals = dict(status.get("balances") or {})
        for sym, qty in list(bals.items()):
            if sym != "ETH" and qty is not None:
                bals[sym] = float(qty) * scale
        status["balances"] = bals
        if paper:
            paper["initial_usdc"] = round(alloc_usd, 2)
            paper["current_value_usd"] = scaled_total
            paper["pnl_usd"] = round(scaled_total - alloc_usd, 2)
            paper["pnl_pct"] = round(paper["pnl_usd"] / alloc_usd * 100.0, 2) if alloc_usd > 0 else 0.0
            if paper.get("gas_spent_usd") is not None:
                paper["gas_spent_usd"] = round(float(paper["gas_spent_usd"]) * scale, 4)
        portfolio = dict(status.get("portfolio") or {})
        if portfolio:
            portfolio["total_value_usd"] = scaled_total
            assets = portfolio.get("assets")
            if isinstance(assets, dict):
                scaled_assets = {}
                for sym, a in assets.items():
                    if isinstance(a, dict):
                        na = dict(a)
                        if na.get("amount") is not None:
                            na["amount"] = float(na["amount"]) * scale
                        if na.get("value_usd") is not None:
                            na["value_usd"] = round(float(na["value_usd"]) * scale, 4)
                        if na.get("diff_usd") is not None:
                            na["diff_usd"] = round(float(na["diff_usd"]) * scale, 2)
                        scaled_assets[sym] = na
                    else:
                        scaled_assets[sym] = a
                portfolio["assets"] = scaled_assets
            status["portfolio"] = portfolio

    if paper:
        status["paper"] = paper
    return status


class StatusCache:
    """
    Cache di /api/status condivisa tra tutte le richieste.

    Ogni refresh legge saldi (e periodicamente prezzi) dall'RPC: senza cache
    ogni tab aperta ogni 15 s moltiplica le chiamate e fa scattare i 429.
    Il lock fa si' che richieste concorrenti aspettino un solo refresh.
    Se il refresh fallisce si continua a servire l'ultimo stato buono.
    """

    def __init__(self, ttl: float, prices_ttl: float):
        self.ttl = ttl
        self.prices_ttl = prices_ttl
        self._lock = threading.Lock()
        self._status: Optional[Dict[str, Any]] = None
        self._fetched_at = 0.0
        self._prices_at = 0.0
        self._last_error: Optional[str] = None
        self._error_at = 0.0

    def get(self, manager: DcaManager) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            # Dopo un errore non ritentare prima del TTL: evita di martellare un RPC in 429
            fresh = now - max(self._fetched_at, self._error_at) < self.ttl
            if not fresh:
                if now - self._prices_at >= self.prices_ttl:
                    manager.invalidate_prices()
                    self._prices_at = now
                try:
                    self._status = manager.get_status()
                    self._fetched_at = now
                    self._last_error = None
                except Exception as exc:
                    logger.warning("Refresh stato dashboard fallito: %s", exc)
                    self._last_error = str(exc)
                    self._error_at = now

            if self._status is None:
                raise RuntimeError(self._last_error or "Stato non disponibile")
            status = dict(self._status)
            status["cached_at"] = self._fetched_at
            status["stale"] = self._last_error is not None
            if self._last_error:
                status["stale_reason"] = self._last_error
            return status


_status_cache = StatusCache(config.DASHBOARD_STATUS_TTL, config.DASHBOARD_PRICES_TTL)


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # Il browser ha chiuso la connessione prima della risposta (tab chiusa,
        # refresh, timeout del proxy): niente traceback nei log
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC_ROUTES = {
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/static/icon.svg": ("icon.svg", "image/svg+xml"),
    "/static/icon-small.svg": ("icon-small.svg", "image/svg+xml"),
    "/static/icon-192.png": ("icon-192.png", "image/png"),
    "/static/icon-512.png": ("icon-512.png", "image/png"),
    "/static/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/static/site.webmanifest": ("site.webmanifest", "application/manifest+json"),
    "/static/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/static/dashboard.js": ("dashboard.js", "application/javascript; charset=utf-8"),
}

HTML = r"""<!DOCTYPE html>
<html lang="it">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>DCA &amp; Rebalancer Agent</title>
<link rel="icon" href="/favicon.ico" sizes="48x48">
<link rel="icon" href="/static/icon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/static/dashboard.css?v=6">
<style>
:root { --primary: #3b82f6; --accent: #60a5fa; }
.fng-card { display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
.fng-gauge { font-size: 2.2rem; font-weight: 800; font-family: 'JetBrains Mono', monospace; }
.bar-wrap { background: rgba(255,255,255,0.06); border-radius: 6px; height: 10px; width: 100%; overflow: hidden; position: relative; margin-top: 4px; }
.bar-fill { height: 100%; border-radius: 6px; transition: width 0.3s; }
.drift-tag { font-size: 0.8rem; font-weight: 600; padding: 2px 6px; border-radius: 4px; }
.tag-over { background: rgba(239,68,68,0.2); color: #ef4444; }
.tag-under { background: rgba(16,185,129,0.2); color: #10b981; }
.tag-ok { background: rgba(59,130,246,0.2); color: #3b82f6; }
</style>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<script src="/static/dashboard.js?v=7"></script>
</head>
<body>
<header class="header">
  <div class="brand">
    <img src="/static/icon.svg" alt="">
    <div>
      <h1>DCA &amp; Rebalancer <span class="badge b-no" id="mode">…</span></h1>
      <p class="tagline">Accumulo dinamico &amp; Ribilanciamento pesi su Base • Fear &amp; Greed • Uniswap V3</p>
    </div>
  </div>
  <div class="header-actions">
    <span class="updated" id="updated"></span>
    <button class="btn" id="recal-btn" style="background: rgba(99, 102, 241, 0.15); border: 1px solid rgba(99, 102, 241, 0.4); color: #818cf8; margin-right: 6px;">🧠 Ricalibra Pesi AI</button>
    <button class="btn" id="reset-stats" style="background: rgba(245, 158, 11, 0.15); border: 1px solid rgba(245, 158, 11, 0.4); color: var(--warning); margin-right: 6px;">🗑️ Reset Statistiche</button>
    <button class="btn" id="run">⚡ Esegui ciclo ora</button>
  </div>
</header>

<section class="card paper-panel" id="paper-panel" hidden>
  <div class="card-head"><h2>📝 Paper trading <small>portafoglio virtuale</small></h2></div>
  <div class="paper-grid" id="paper-grid"></div>
</section>

<section class="card wallet-bar" id="wallet-panel" hidden>
  <div class="wallet-items" id="wallet-items"></div>
  <p class="note" id="wallet-note" hidden></p>
</section>

<section class="stats">
  <div class="card"><h3>Valore totale</h3><div class="value" id="total">--</div><div class="sub" id="total-sub"></div></div>
  <div class="card">
    <h3>Crypto Fear &amp; Greed</h3>
    <div class="fng-card">
      <div class="fng-gauge" id="fng-val">--</div>
      <div style="text-align: right;">
        <span class="badge" id="fng-class">--</span>
        <div class="sub" id="fng-mult">Moltiplicatore DCA: --</div>
      </div>
    </div>
  </div>
  <div class="card"><h3>Stato Ribilanciamento</h3><div class="value" id="reb-status">--</div><div class="sub" id="reb-sub">Soglia drift: &plusmn;5%</div></div>
  <div class="card"><h3>Ultima decisione</h3><div class="value" id="last-op">--</div><div class="sub" id="last-op-time">nessuna operazione registrata</div></div>
</section>

<section class="card section">
  <div class="card-head">
    <div class="tabs" data-tabs="chart">
      <button class="tab active" data-tab="equity">💼 Andamento capitale</button>
    </div>
  </div>
  <div class="chart-box tall"><canvas id="equity"></canvas></div>
</section>

<div class="grid-2">
  <section class="card">
    <div class="card-head"><h2>📊 Composizione Portafoglio vs Target</h2><small id="weights-sub" style="display:block; color:var(--text-muted); font-size:0.75rem; margin-top:2px;">Asset detenuti su Base</small></div>
    <div class="table-wrap"><table>
      <thead><tr><th>Asset</th><th>Saldo</th><th>Prezzo</th><th>Valore</th><th>Attuale</th><th>Target</th><th>Drift</th><th>Stato</th></tr></thead>
      <tbody id="assets"></tbody>
    </table></div>
  </section>
  <section class="card">
    <div class="card-head">
      <h2>🧠 Ultima decisione AI</h2>
      <small id="ai-time" style="color:var(--text-muted); font-size:0.75rem; margin-top:2px;"></small>
    </div>
    <div class="decision-box">
      <div class="title" id="ai-action">In attesa del primo ciclo...</div>
      <div class="desc" id="ai-reason">L'agente valuterà il portafoglio al prossimo intervallo o con "Esegui ciclo ora".</div>
    </div>
    <div class="kv">
      <div><b>Modello:</b> <span id="ai-model">OpenRouter</span></div>
      <div><b>Strategia:</b> DCA modulato dal sentiment + ribilanciamento automatico</div>
    </div>
  </section>
</div>

<section class="card section">
  <div class="card-head"><h2>📜 Storico operazioni DCA &amp; Ribilanciamento</h2></div>
  <div class="table-wrap"><table>
    <thead><tr><th>Data (UTC)</th><th>Operazione</th><th>Dettaglio</th><th>Importo</th><th>Esito</th><th>Motivazione</th></tr></thead>
    <tbody id="ops"></tbody>
  </table></div>
</section>

<footer class="footer">DCA &amp; Rebalancer Agent • Base Network &amp; Uniswap V3 • OpenRouter AI</footer>

<script>
const { $, esc, usd, signedUsd, pct, big, cls, time, empty } = ITA;
let chart = null, stateData = null;

function renderStatus(s) {
  if (!s) return;
  $('total').textContent = usd(s.total_value_usd);
  $('mode').textContent = s.mode.toUpperCase();
  $('mode').className = 'badge ' + (s.mode === 'live' ? 'b-ok' : 'b-no');

  const paper = s.paper;
  if (paper && s.mode === 'paper') {
    $('paper-panel').hidden = false;
    $('total-sub').innerHTML = `<span class="${cls(paper.pnl_usd)}">${signedUsd(paper.pnl_usd)} (${paper.pnl_pct}%)</span> da inizio`;
    const pnlPct = paper.initial_usdc > 0 ? (paper.pnl_usd / paper.initial_usdc * 100) : null;
    const cells = [
      ['Capitale iniziale', usd(paper.initial_usdc)],
      ['Valore attuale', usd(paper.current_value_usd ?? s.total_value_usd)],
      ['P&L', `<span class="${cls(paper.pnl_usd)}">${signedUsd(paper.pnl_usd)} <small>${ITA.signedPct(pnlPct)}</small></span>`],
      ['Operazioni simulate', paper.operations ?? '--'],
      ['Gas simulato', usd(paper.gas_spent_usd)],
      ['Attivo da', ITA.since(paper.created_at)],
    ];
    $('paper-grid').innerHTML = cells.map(([k, v]) => `<div class="cell"><span>${esc(k)}</span><b>${v}</b></div>`).join('');
  } else {
    $('total-sub').textContent = 'Live wallet Base';
  }
  if (ITA.renderPause) ITA.renderPause(Boolean(s.is_paused), s.pause_info);

  // Sentiment F&G
  const fng = s.sentiment || {};
  const fngVal = fng.value != null ? fng.value : '--';
  $('fng-val').textContent = fngVal;
  $('fng-class').textContent = fng.classification || 'Neutral';
  $('fng-class').className = 'badge ' + (fngVal <= 30 ? 'tag-under' : fngVal >= 70 ? 'tag-over' : 'tag-ok');
  $('fng-mult').textContent = 'Moltiplicatore DCA: ' + (fng.dca_multiplier || 1.0).toFixed(2) + 'x';

  // Rebalance status
  const p = s.portfolio || {};
  $('reb-status').textContent = p.needs_rebalance ? '⚠️ Ribilanciamento dovuto' : '✅ In equilibrio';
  $('reb-status').style.color = p.needs_rebalance ? '#ef4444' : '#10b981';

  // Wallet panel
  if (s.wallet) {
    ITA.renderWallet(s.mode === 'paper' ? null : s.wallet);
  }
  if ($('weights-sub')) {
    $('weights-sub').textContent = (p.manual_weights ? '' : 'AI Allocator: ') + (s.weights_rationale || 'Pesi bilanciati di default');
  }

  // Assets table
  const assets = Object.values(p.assets || {});
  $('assets').innerHTML = assets.map(a => {
    const isOver = a.drift_pct >= 5.0;
    const isUnder = a.drift_pct <= -5.0;
    const tagCls = isOver ? 'tag-over' : isUnder ? 'tag-under' : 'tag-ok';
    const tagTxt = isOver ? 'Sovrappeso' : isUnder ? 'Sottopeso' : 'In target';
    return `<tr>
      <td><b>${esc(a.symbol)}</b>${a.category ? `<small style="color:var(--text-muted); display:block; font-size:0.75rem;">${esc(a.category)}</small>` : ''}</td>
      <td class="num">${Number(a.amount).toFixed(4)}</td>
      <td class="num">${usd(a.price_usd)}</td>
      <td class="num"><b>${usd(a.value_usd)}</b></td>
      <td class="num">${(a.current_weight * 100).toFixed(1)}%</td>
      <td class="num">${(a.target_weight * 100).toFixed(1)}%</td>
      <td class="num"><span class="${cls(-a.drift_pct)}">${a.drift_pct > 0 ? '+' : ''}${a.drift_pct.toFixed(1)}%</span></td>
      <td><span class="drift-tag ${tagCls}">${tagTxt}</span></td>
    </tr>`;
  }).join('') || empty(8, 'Nessun asset trovato.');
}

function formatOpAction(op) {
  if (!op) return 'DECISIONE AI';
  const name = String(op.operation || '').toLowerCase();
  if (name === 'dca') {
    const amt = op.amount_usd ? ` (${usd(op.amount_usd)})` : '';
    return 'DCA • ACCUMULO' + amt;
  }
  if (name === 'rebalance') {
    let pair = '';
    try {
      const d = typeof op.details_json === 'string' ? JSON.parse(op.details_json) : (op.details_json || op);
      if (d && d.from_asset && d.to_asset) pair = ` (${d.from_asset} ➔ ${d.to_asset})`;
    } catch(e) {}
    return 'RIBILANCIAMENTO PORTAFOGLIO' + pair;
  }
  if (name === 'hold') {
    return 'HOLD • NESSUNA AZIONE';
  }
  if (name === 'recalibrate_weights' || name === 'ai_recalibrate') {
    return '🧠 RICALIBRAZIONE PESI TARGET';
  }
  return (op.operation || 'DECISIONE AI').toUpperCase();
}

function renderDecision(s, ops) {
  s = s || {};
  ops = ops || [];
  const p = s.portfolio || {};

  if ($('ai-model') && s.model) {
    $('ai-model').textContent = s.model;
  }

  let best = null;

  // 1. Operazione piu' recente da storico operazioni
  if (ops.length > 0 && ops[0].created_at) {
    const op = ops[0];
    best = {
      action: formatOpAction(op),
      reason: op.reason || 'Nessuna motivazione registrata.',
      time: op.created_at,
    };
  }

  // 2. Ultima decisione esplicita registrata dal bot nel portfolio state
  const dec = s.last_decision;
  if (dec && dec.created_at && (!best || dec.created_at >= best.time)) {
    best = {
      action: formatOpAction(dec),
      reason: dec.reason || 'Nessuna motivazione registrata.',
      time: dec.created_at,
    };
  }

  // 3. Ricalibrazione tattica pesi dell'AI Allocator
  const recalTime = p.last_weight_recalibrate_time || (s.hours_since_last_recalibrate ? (Date.now()/1000 - s.hours_since_last_recalibrate * 3600) : 0);
  const recalRationale = s.weights_rationale || p.weights_rationale;
  if (recalRationale && recalRationale !== 'Pesi di default' && recalRationale !== 'Pesi bilanciati di default') {
    if (!best || (recalTime && recalTime >= best.time)) {
      best = {
        action: '🧠 ALLOCAZIONE TATTICA AI',
        reason: recalRationale,
        time: recalTime,
      };
    }
  }

  if (best) {
    $('ai-action').textContent = best.action;
    $('ai-reason').textContent = best.reason;
    if ($('ai-time') && best.time) {
      $('ai-time').textContent = '• ' + time(best.time);
    }
  }
}

function renderOps(ops) {
  $('ops').innerHTML = ops.map(o => {
    let detail = '--';
    try {
      const d = typeof o.details_json === 'string' ? JSON.parse(o.details_json || '{}') : (o.details_json || {});
      if (d.operation === 'dca') {
        detail = (d.purchases || []).map(p => `${p.asset}: $${p.amount_usd}`).join(', ');
      } else if (d.operation === 'rebalance') {
        detail = `${d.from_asset} ➔ ${d.to_asset}`;
      } else if (d.operation === 'recalibrate_weights') {
        const tw = d.target_weights || {};
        detail = Object.entries(tw).map(([k, v]) => `${k} ${(Number(v)*100).toFixed(0)}%`).join(' ');
      }
    } catch(e) {}

    const isGood = o.operation === 'dca' || o.operation === 'rebalance' || o.operation === 'recalibrate_weights';
    const isBad = o.status === 'error' || o.status === 'rejected' || o.status === 'failed';
    const stBadge = isBad ? 'b-bad' : (o.status === 'hold' ? 'b-no' : 'b-ok');
    const opBadge = isGood ? 'b-ok' : (o.operation === 'hold' ? 'b-no' : 'b-bad');

    return `<tr>
      <td>${time(o.created_at)}</td>
      <td><span class="badge ${opBadge}">${(o.operation || '').toUpperCase()}</span></td>
      <td>${esc(detail)}</td>
      <td class="num">${o.amount_usd ? usd(o.amount_usd) : '--'}</td>
      <td><span class="badge ${stBadge}">${esc(o.status)}</span></td>
      <td class="reason">${esc(o.reason)}</td>
    </tr>`;
  }).join('') || empty(6, 'Nessuna operazione registrata.');

  if (ops.length > 0) {
    const last = ops[0];
    $('last-op').textContent = (last.operation || '--').toUpperCase();
    $('last-op-time').textContent = time(last.created_at);
  }
}

function renderChart(points) {
  if (!points || !points.length) return;
  let list = points.slice();
  if (list.length === 1) {
    const p = list[0];
    const t = String(p.created_at || '');
    const d = new Date(t.includes('T') || t.includes(' ') ? t.replace(' ', 'T') + (t.endsWith('Z') ? '' : 'Z') : Date.now());
    const prev = isNaN(d.getTime()) ? t : new Date(d.getTime() - 60000).toISOString().slice(0, 19).replace('T', ' ');
    list = [{ created_at: prev, total_value_usd: p.total_value_usd }, p];
  }
  chart = ITA.lineChart(chart, $('equity'), list.map(p => time(p.created_at)), [
    { label: 'Valore totale', data: list.map(p => p.total_value_usd) }
  ]);
}

async function refresh() {
  try {
    const [sRes, snapRes, opRes] = await Promise.all([
      fetch('/api/status').then(r => r.json()),
      fetch('/api/snapshots').then(r => r.json()),
      fetch('/api/operations').then(r => r.json())
    ]);
    renderStatus(sRes);
    renderOps(opRes);
    renderDecision(sRes, opRes);
    renderChart(snapRes);
    $('updated').textContent = 'Aggiornato: ' + new Date().toLocaleTimeString();
  } catch(e) {
    console.error(e);
  }
}

function getStoredToken() {
  let token = '';
  try { token = localStorage.getItem('runToken') || ''; } catch (e) {}
  if (!token) token = prompt('Inserisci il DASHBOARD_RUN_TOKEN (se configurato):') || '';
  return token;
}

$('run').addEventListener('click', async () => {
  const token = getStoredToken();
  if (!token) return;
  try {
    const res = await fetch('/api/run', {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + token, 'X-Run-Token': token }
    });
    if (res.ok) {
      try { localStorage.setItem('runToken', token); } catch (e) {}
      alert('Ciclo avviato in background.');
      setTimeout(refresh, 2500);
      setTimeout(refresh, 6000);
      setTimeout(refresh, 10000);
    } else {
      if (res.status === 403) try { localStorage.removeItem('runToken'); } catch (e) {}
      alert('Avvio rifiutato (token non valido).');
    }
  } catch(e) { alert('Errore: ' + e); }
});

$('recal-btn').addEventListener('click', async () => {
  const token = getStoredToken();
  if (!token) return;
  try {
    const res = await fetch('/api/ai_recalibrate', {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + token, 'X-Run-Token': token }
    });
    const data = await res.json();
    if (res.ok && data.status === 'success') {
      try { localStorage.setItem('runToken', token); } catch (e) {}
      alert('🎯 Pesi aggiornati con successo dall\'AI!\n\nRationale: ' + (data.rationale || ''));
      refresh();
      setTimeout(refresh, 2000);
    } else {
      if (res.status === 403) try { localStorage.removeItem('runToken'); } catch (e) {}
      alert('Ricalibrazione: ' + (data.message || data.error || 'Errore o autorizzazione negata'));
    }
  } catch(e) { alert('Errore: ' + e); }
});

$('reset-stats').addEventListener('click', async () => {
  if (!confirm('Azzerare snapshot, grafici e storico operazioni? Posizioni e saldi non verranno toccati.')) return;
  const token = getStoredToken();
  if (!token) return;
  try {
    const res = await fetch('/api/reset_stats', {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + token, 'X-Run-Token': token }
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
      try { localStorage.setItem('runToken', token); } catch (e) {}
      alert(data.message || 'Statistiche azzerate.');
      refresh();
    } else {
      if (res.status === 403) try { localStorage.removeItem('runToken'); } catch (e) {}
      alert('Errore: ' + (data.message || data.error || res.statusText));
    }
  } catch(e) { alert('Errore: ' + e); }
});

refresh();
// Niente polling dalle tab in background: ogni poll costa chiamate RPC
setInterval(() => { if (!document.hidden) refresh(); }, 15000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
</script>
</body>
</html>
"""


class DashboardHandler(BaseHTTPRequestHandler):
    client: Optional[BaseClient] = None
    manager: Optional[DcaManager] = None

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if dashboard_auth.deny_read(self, RUN_TOKEN):
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path in STATIC_ROUTES:
            rel, ctype = STATIC_ROUTES[path]
            fpath = os.path.join(STATIC_DIR, rel)
            if os.path.isfile(fpath):
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                with open(fpath, "rb") as f:
                    self.wfile.write(f.read())
                return
            self.send_error(404)
            return

        if path == "/api/status":
            try:
                status = db_utils.fetch_latest_status()
                if not status:
                    status = _status_cache.get(self.manager)
                status = _scale_dca_status(status)
                status["is_paused"] = db_utils.is_bot_paused()
                status["pause_info"] = db_utils.get_pause_info()
                # Letti ora: lo snapshot puo' essere precedente all'ultima scelta dell'utente
                status["manual_weights"] = db_utils.get_manual_weights()
                status["available_assets"] = list(config.KNOWN_ASSETS)

                # Popola oggetto wallet compatibile con ITA.renderWallet()
                bals = status.get("balances") or {}
                pxs = status.get("prices") or {}
                gas_eth = status.get("gas_eth") or {}
                eth_amt = float(bals.get("ETH") or gas_eth.get("amount") or 0.0)
                eth_px = float(pxs.get("ETH") or pxs.get("WETH") or gas_eth.get("price_usd") or 2600.0)
                eth_usd = gas_eth.get("value_usd")
                if eth_usd is None and eth_px:
                    eth_usd = eth_amt * eth_px
                addr = status.get("wallet") if isinstance(status.get("wallet"), str) else getattr(self.client, "address", "")
                usdc_val = float(bals.get("USDC") or 0.0)
                status["wallet"] = {
                    "address": addr,
                    "eth": eth_amt,
                    "eth_usd": eth_usd,
                    "min_eth": getattr(config, "MIN_ETH_RESERVE", 0.001),
                    "warn_eth": getattr(config, "GAS_WARN_ETH", 0.002),
                    "extra": [["USDC nel wallet", f"${usdc_val:,.2f}"]],
                }
                self._send_json(200, status)
            except (BrokenPipeError, ConnectionResetError):
                logger.debug("Client disconnesso durante /api/status")
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if path == "/api/snapshots":
            try:
                snaps = db_utils.get_recent_snapshots(100)
                if config.PAPER_TRADING and snaps:
                    alloc_usd = _get_coordinator_allocation("dca")
                    latest = db_utils.fetch_latest_status() or {}
                    raw_init = float((latest.get("paper") or {}).get("initial_usdc") or config.PAPER_START_USDC)
                    if alloc_usd is not None and alloc_usd >= 0 and raw_init > 0 and abs(alloc_usd - raw_init) > 0.01:
                        scale = alloc_usd / raw_init
                        for s in snaps:
                            if s.get("total_value_usd") is not None:
                                s["total_value_usd"] = round(float(s["total_value_usd"]) * scale, 2)
                self._send_json(200, snaps)
            except (BrokenPipeError, ConnectionResetError):
                logger.debug("Client disconnesso durante /api/snapshots")
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if path == "/api/operations":
            try:
                ops = db_utils.get_recent_operations(50)
                self._send_json(200, ops)
            except (BrokenPipeError, ConnectionResetError):
                logger.debug("Client disconnesso durante /api/operations")
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if path == "/" or path == "/index.html":
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(HTML.encode("utf-8"))
            except (BrokenPipeError, ConnectionResetError):
                logger.debug("Client disconnesso durante l'invio della pagina principale")
            return

        self.send_error(404)

    def _is_auth_valid(self) -> bool:
        return dashboard_auth.is_run_token_valid(self.headers, RUN_TOKEN)

    def _send_json(self, status: int, data: Any):
        try:
            body = json.dumps(data, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("Client disconnesso prima dell'invio JSON")

    def do_POST(self):
        if dashboard_auth.handle_login(self, RUN_TOKEN):
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path not in ("/api/run", "/api/pause", "/api/resume", "/api/release_funds", "/api/recalibrate_weights", "/api/ai_recalibrate", "/api/reset_stats", "/api/target_weights"):
            self.send_error(404)
            return

        if not self._is_auth_valid():
            self._send_json(403, {"error": "unauthorized", "message": "Token non valido o mancante"})
            return

        if path == "/api/reset_stats":
            try:
                deleted = db_utils.reset_stats()
                self._send_json(200, {"status": "success", "message": "Statistiche azzerate.", "deleted": deleted})
            except Exception as exc:
                logger.error("Errore reset statistiche DCA: %s", exc)
                self._send_json(500, {"status": "error", "message": str(exc)})
            return

        if path == "/api/target_weights":  # {"weights": {...}} li fissa, {"weights": null} li ridà all'AI
            try:
                raw = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["weights"]
                weights = None if raw is None else config.validate_weights(raw)
            except (KeyError, TypeError, ValueError) as exc:
                self._send_json(400, {"status": "error", "message": f"Pesi non validi: {exc}"})
                return
            try:
                db_utils.set_manual_weights(weights)
            except Exception as exc:
                logger.error("Pesi scelti dall'utente non salvati: %s", exc)
                self._send_json(500, {"status": "error", "message": str(exc)})
                return
            reason = "Pesi scelti dall'utente" if weights else "Pesi di nuovo gestiti dall'AI"
            db_utils.log_operation({"operation": "set_weights", "target_weights": weights, "reason": reason},
                                   {"status": "success"})
            logger.info("%s: %s", reason, weights)
            self._send_json(200, {"status": "success", "message": reason, "weights": weights})
            return

        if path in ("/api/recalibrate_weights", "/api/ai_recalibrate"):
            try:
                from base_client import BaseClient
                from dca_manager import DcaManager
                client = DashboardHandler.client or BaseClient()
                manager = DashboardHandler.manager or DcaManager(client)
                res = manager.recalibrate_weights(force=True)
                self._send_json(200, res)
            except Exception as exc:
                logger.error("Errore ricalibrazione pesi: %s", exc)
                self._send_json(500, {"status": "error", "message": str(exc)})
            return

        if path == "/api/pause":
            reason = "Pausa richiesta da API"
            try:
                clen = int(self.headers.get("Content-Length", 0))
                if clen > 0:
                    body = json.loads(self.rfile.read(clen).decode("utf-8"))
                    reason = body.get("reason", reason)
            except Exception:
                pass
            db_utils.set_bot_paused(True, reason=reason)
            self._send_json(200, {"status": "success", "is_paused": True, "message": f"Bot DCA in pausa: {reason}"})
            return

        if path == "/api/resume":
            db_utils.set_bot_paused(False)
            self._send_json(200, {"status": "success", "is_paused": False, "message": "Bot DCA riattivato con successo."})
            return

        if path == "/api/run":
            if db_utils.is_bot_paused():
                pinfo = db_utils.get_pause_info()
                self._send_json(200, {
                    "status": "paused",
                    "is_paused": True,
                    "message": f"Bot DCA attualmente in PAUSA ({pinfo.get('reason', 'Pausa attiva')}). Ciclo ignorato."
                })
                return

            def _target():
                with _run_lock:
                    try:
                        project_dir = os.path.dirname(os.path.abspath(__file__))
                        main_py = os.path.join(project_dir, "main.py")
                        res = subprocess.run(
                            [sys.executable, main_py],
                            cwd=project_dir,
                            env=os.environ.copy(),
                            capture_output=True,
                            text=True,
                            check=False
                        )
                        if res.returncode == 0:
                            logger.info("Ciclo main.py terminato con successo:\n%s", res.stdout[-400:] if res.stdout else "")
                        else:
                            logger.error("Ciclo main.py fallito (code %d):\nSTDOUT: %s\nSTDERR: %s",
                                         res.returncode, res.stdout, res.stderr)
                    except Exception as e:
                        logger.error("Errore esecuzione main.py: %s", e)

            threading.Thread(target=_target, daemon=True).start()
            self._send_json(200, {"status": "started", "message": "Ciclo DCA avviato in background."})
            return

        if path == "/api/release_funds":
            target_amount = 0.0
            try:
                clen = int(self.headers.get("Content-Length", 0))
                if clen > 0:
                    body = json.loads(self.rfile.read(clen).decode("utf-8"))
                    target_amount = float(body.get("amount_usd", 0.0) or body.get("amount", 0.0))
            except Exception:
                pass
            try:
                from base_client import BaseClient
                from dca_manager import DcaManager
                client = BaseClient()
                manager = DcaManager(client)
                res = manager.release_funds(target_usdc=target_amount)
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(500, {"status": "error", "message": str(exc)})
            return


def run_dashboard():
    client = BaseClient()
    DashboardHandler.client = client
    manager = DcaManager(client)
    DashboardHandler.manager = manager

    # Se il DB e' vuoto al primo avvio, salva lo stato iniziale per servire la dashboard istantaneamente
    if not db_utils.fetch_latest_status():
        try:
            initial_st = manager.get_status()
            if initial_st:
                db_utils.log_snapshot(initial_st)
        except Exception as exc:
            logger.debug("Impossibile salvare snapshot iniziale DCA: %s", exc)

    server = QuietThreadingHTTPServer((HOST, PORT), DashboardHandler)
    print(f"🚀 Dashboard DCA attiva su http://{HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run_dashboard()
