"""
Master Dashboard Web per l'ecosistema ITA (Base L2).
Fornisce una vista consolidata in tempo reale su Net Worth, Regime di mercato,
Delta netto, stato dei 5 agenti, ribilanciamento dei capitali e storico operazioni.
"""

import json
import logging
import os
import socket
import sys
from functools import lru_cache
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from typing import Any, Dict

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import config
import dashboard_auth
import db_utils
import strategy_chat
from coordinator import Coordinator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("dashboard")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
STATIC_ROUTES = {
    "/static/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/static/dashboard.js": ("dashboard.js", "application/javascript; charset=utf-8"),
    "/static/icon.svg": ("icon.svg", "image/svg+xml"),
    "/static/icon-small.svg": ("icon-small.svg", "image/svg+xml"),
    "/static/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/static/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/static/site.webmanifest": ("site.webmanifest", "application/manifest+json"),
}

_coordinator_instance: Coordinator = None
_run_lock = threading.Lock()
_latest_status_cache: Dict[str, Any] = {}

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="it">
<head>
  <meta charset="UTF-8">
  <title>Master Coordinator | Intelligent Trading Agent Suite</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <link rel="icon" href="/static/favicon.ico">
  <link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
  <link rel="manifest" href="/static/site.webmanifest">
  <link rel="stylesheet" href="/static/dashboard.css?v=6">
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
  <style>
    :root {
      --primary: #8b5cf6;
      --accent: #a78bfa;
    }
    .grid-kpi {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 8px;
      margin-bottom: 10px;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 10px 12px;
    }
    .card h3 {
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: .5px;
      color: var(--muted);
      margin-bottom: 4px;
    }
    .card .val {
      font-size: 19px;
      font-weight: 700;
    }
    .card .sub {
      font-size: 11px;
      color: var(--muted);
      margin-top: 2px;
    }
    .agents-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
      gap: 8px;
      margin-bottom: 10px;
    }
    .agent-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .agent-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      border-bottom: 1px solid var(--border);
      padding-bottom: 6px;
    }
    .agent-title {
      display: flex;
      align-items: center;
      gap: 6px;
      font-weight: 600;
      font-size: 14px;
    }
    .prog-bar {
      height: 6px;
      background: var(--surface-2);
      border-radius: 3px;
      overflow: hidden;
      margin-top: 6px;
    }
    .prog-fill {
      height: 100%;
      background: var(--primary);
      border-radius: 3px;
    }
    .drift-pos { color: var(--success); }
    .drift-neg { color: var(--warning); }
    .panic-btn {
      background: rgba(239, 68, 68, 0.15);
      color: var(--danger);
      border: 1px solid rgba(239, 68, 68, 0.4);
      padding: 5px 10px;
      border-radius: 4px;
      cursor: pointer;
      font-weight: 600;
      font-size: 12px;
    }
    .panic-btn:hover {
      background: var(--danger);
      color: #fff;
    }
    .run-btn {
      background: var(--primary);
      color: #fff;
      border: none;
      padding: 5px 10px;
      border-radius: 4px;
      cursor: pointer;
      font-weight: 600;
      font-size: 12px;
    }
    .run-btn:hover { opacity: 0.9; }
    .ai-card {
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 10px 12px;
      margin-bottom: 10px;
    }
    .ai-top-badge {
      background: rgba(34, 197, 94, 0.15);
      color: var(--success);
      border: 1px solid rgba(34, 197, 94, 0.4);
      padding: 3px 8px;
      border-radius: 6px;
      font-size: 11px;
      font-weight: 700;
    }
    .ai-worst-badge {
      background: rgba(239, 68, 68, 0.15);
      color: var(--danger);
      border: 1px solid rgba(239, 68, 68, 0.4);
      padding: 3px 8px;
      border-radius: 6px;
      font-size: 11px;
      font-weight: 700;
    }
    /* Chat strategia */
    #chat-log { display: flex; flex-direction: column; gap: 8px; max-height: 360px; overflow-y: auto; margin-bottom: 10px; }
    #chat-log:empty { display: none; }
    .chat-msg {
      max-width: 80%;
      padding: 8px 12px;
      border-radius: 8px;
      background: var(--surface-2);
      line-height: 1.5;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
    }
    .chat-msg.user { align-self: flex-end; background: var(--surface-3); }
    .chat-msg.error { color: var(--danger); }
    .chat-proposal {
      align-self: flex-start;
      max-width: 80%;
      border: 1px solid var(--primary);
      border-radius: 8px;
      padding: 10px 12px;
    }
    .chat-proposal ul { margin: 6px 0 10px 16px; color: var(--muted); font-size: 12px; line-height: 1.5; }
    .chat-form { display: flex; gap: 8px; }
    .chat-form input {
      flex: 1;
      min-width: 0;
      background: var(--surface-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 4px;
      padding: 8px 10px;
      font: inherit;
    }
    @media (max-width: 600px) {
      .chat-msg, .chat-proposal { max-width: 100%; }
      .chat-form input { font-size: 16px; } /* sotto i 16px iOS ingrandisce la pagina */
    }
    /* PnL Badge per Agent Card */
    .pnl-badge {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 8px;
      border-radius: 4px;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.3px;
    }
    .pnl-badge.profit {
      background: rgba(34, 197, 94, 0.12);
      color: #22c55e;
      border: 1px solid rgba(34, 197, 94, 0.35);
    }
    .pnl-badge.loss {
      background: rgba(239, 68, 68, 0.12);
      color: #ef4444;
      border: 1px solid rgba(239, 68, 68, 0.35);
    }
    .pnl-badge.neutral {
      background: rgba(148, 163, 184, 0.12);
      color: var(--muted);
      border: 1px solid rgba(148, 163, 184, 0.25);
    }
    .pnl-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      background: rgba(0,0,0,0.15);
      border-radius: 4px;
      padding: 4px 8px;
    }
    .pnl-detail {
      font-size: 11px;
      color: var(--muted);
    }
  </style>
</head>
<body>

  <!-- HEADER -->
  <header class="header">
    <div class="brand">
      <img src="/static/icon.svg" alt="Coordinator Logo">
      <div>
        <h1>Master Coordinator <span id="mode-badge" class="badge b-paper">PAPER</span></h1>
        <div class="tagline">Orchestratore Centrale Multi-Strategia su Base L2 (Chain ID 8453)</div>
      </div>
    </div>
    <div class="header-actions">
      <span class="updated" id="last-update">Aggiornamento in corso...</span>
      <button class="run-btn" id="btn-run" onclick="triggerCycle()">⚡ Esegui Ciclo Ora</button>
      <button class="run-btn" style="background: var(--success); padding: 7px 14px; font-size: 12px;" onclick="emergencyResume()">🟢 Resume All</button>
      <button class="run-btn" id="btn-reset-stats" onclick="resetStats()" style="background: rgba(245, 158, 11, 0.15); border: 1px solid rgba(245, 158, 11, 0.4); color: var(--warning);">🗑️ Reset Statistiche</button>
      <button class="panic-btn" id="btn-panic" onclick="emergencyPanic()">🚨 Emergency Stop</button>
    </div>
  </header>

  <!-- KPI GLOBALI -->
  <div class="grid-kpi">
    <div class="card">
      <h3>Net Worth Consolidato</h3>
      <div class="val" id="total-net-worth">--</div>
      <div class="sub" id="pnl-24h">PnL 24h: --</div>
      <div class="sub" id="net-worth-note" style="font-size: 11px; margin-top: 4px; color: var(--accent);">Fondi operativi + riserve gas ETH</div>
    </div>
    <div class="card">
      <h3>Regime di Mercato</h3>
      <div class="val" id="regime-name">--</div>
      <div class="sub" id="regime-sub">Fear & Greed: --</div>
    </div>
    <div class="card">
      <h3>Delta Netto (Esposizione)</h3>
      <div class="val" id="net-delta">--</div>
      <div class="sub" id="net-delta-sub">Esposizione: --</div>
    </div>
    <div class="card">
      <h3>Master Treasury (Cassa Totale)</h3>
      <div class="val" id="treasury-cash">--</div>
      <div class="sub" id="treasury-gas">USDC + ETH Gas: --</div>
    </div>
  </div>

  <!-- AI MACRO STRATEGIST & PERFORMANCE OPTIMIZER -->
  <div class="ai-card" id="ai-section">
    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; flex-wrap: wrap; gap: 8px;">
      <div style="display: flex; align-items: center; gap: 10px;">
        <span style="font-size: 20px;">🧠</span>
        <h3 style="margin: 0; font-size: 13px; text-transform: uppercase; letter-spacing: .5px; color: var(--text);">
          AI Macro Strategist & Performance Optimizer
        </h3>
        <span id="ai-source-badge" style="background: rgba(139, 92, 246, 0.2); color: var(--accent); border: 1px solid rgba(139, 92, 246, 0.4); padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: 600;">AI Engine</span>
      </div>
      <div style="display: flex; gap: 10px; align-items: center;">
        <span id="ai-best-badge" class="ai-top-badge">🏆 Top: --</span>
        <span id="ai-worst-badge" class="ai-worst-badge">🔻 Underperforming: --</span>
      </div>
    </div>
    <div id="ai-reasoning" style="font-size: 13px; line-height: 1.6; color: var(--text); background: rgba(0,0,0,0.25); padding: 12px 14px; border-radius: 8px; border-left: 3px solid var(--primary); margin-bottom: 12px;">
      Inizializzazione intelligenza artificiale in corso...
    </div>
    <div style="display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--muted); flex-wrap: wrap; gap: 8px;">
      <span>⚡ <strong>Ribilanciamento Dinamico:</strong> Spostamento automatico fino a ±10% di peso verso la strategia con migliore rendimento.</span>
      <span id="ai-gas-note">⛽ <strong>Auto-Refuel Gas:</strong> Trasferisce ETH solo se la Tesoreria Master ha saldo disponibile (&ge; 0.0015 ETH, buffer di 0.0005 incluso) a un bot sotto 0.0015 ETH.</span>
    </div>
  </div>

  <!-- CHAT STRATEGIA -->
  <div class="card" style="margin-bottom: 10px;">
    <h3>Parla della strategia</h3>
    <div class="sub" id="manual-note" style="margin-bottom: 8px;"></div>
    <div id="chat-log" role="log" aria-live="polite"></div>
    <div class="pills" id="chat-examples" style="margin-bottom: 8px;">
      <button class="pill">Possiamo rivedere i token del DCA?</button>
      <button class="pill">Possiamo fare uno short?</button>
      <button class="pill">Come dividiamo il capitale fra i bot?</button>
    </div>
    <form class="chat-form" id="chat-form">
      <input id="chat-input" maxlength="2000" autocomplete="off" placeholder="Fai una domanda o chiedi una modifica" aria-label="Messaggio per la strategia">
      <button class="run-btn" id="chat-send">Invia</button>
    </form>
  </div>

  <!-- SEZIONE GRAFICO EQUITY -->
  <div class="card" style="margin-bottom: 24px;">
    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px;">
      <h3 style="margin: 0;">Andamento del Valore Complessivo (Equity Curve)</h3>
      <span id="chart-info" style="font-size: 11px; color: var(--muted);">Caricamento dati...</span>
    </div>
    <div class="chart-box" style="height: 240px; position: relative;">
      <canvas id="equity-chart"></canvas>
      <div id="chart-empty" style="display: none; position: absolute; inset: 0; background: var(--surface); align-items: center; justify-content: center; color: var(--muted); font-size: 13px;">
        In attesa del primo snapshot di equity... Esegui un ciclo o attendi l'intervallo automatico.
      </div>
    </div>
  </div>

  <!-- STATO DEI 5 AGENTI SUBORDINATI -->
  <h2 style="font-size: 16px; margin-bottom: 12px; display: flex; align-items: center; gap: 8px;">
    🤖 Nodi Operativi Subordinati (<span id="agents-count">…</span> Agenti)
  </h2>
  <div class="agents-grid" id="agents-container">
    <!-- Popolato dinamicamente da JS -->
  </div>

  <!-- ALLOCAZIONE TARGET VS REALE -->
  <div class="card" style="margin-bottom: 24px;">
    <h3>Matrice di Allocazione Strategica (Regime Corrente)</h3>
    <table style="width: 100%; border-collapse: collapse; margin-top: 10px;">
      <thead>
        <tr style="text-align: left; color: var(--muted); border-bottom: 1px solid var(--border);">
          <th style="padding: 8px;">Strategia</th>
          <th>Tipo</th>
          <th>Target %</th>
          <th>Attuale %</th>
          <th>Valore Target</th>
          <th>Valore Attuale</th>
          <th>Scostamento (Drift)</th>
        </tr>
      </thead>
      <tbody id="alloc-table">
        <tr><td colspan="7" class="empty">Caricamento allocazione...</td></tr>
      </tbody>
    </table>
  </div>

  <!-- OPERAZIONI RECENTI -->
  <div class="card">
    <h3>Ultime Operazioni & Ribilanciamenti Tesoreria</h3>
    <table style="width: 100%; border-collapse: collapse; margin-top: 10px;">
      <thead>
        <tr style="text-align: left; color: var(--muted); border-bottom: 1px solid var(--border);">
          <th style="padding: 8px;">Data (UTC)</th>
          <th>Operazione</th>
          <th>Da</th>
          <th>A</th>
          <th>Importo</th>
          <th>Stato</th>
          <th>Motivazione</th>
        </tr>
      </thead>
      <tbody id="ops-table">
        <tr><td colspan="7" class="empty">Nessuna operazione registrata.</td></tr>
      </tbody>
    </table>
  </div>

  <script src="/static/dashboard.js?v=2"></script>
  <script>
    let chartInstance = null;

    function renderStatus(s) {
      if (!s) return;

      // Mode badge
      const mb = document.getElementById('mode-badge');
      if (s.mode === 'live') {
        mb.className = 'badge b-live'; mb.textContent = 'LIVE';
      } else if (s.mode === 'dry_run') {
        mb.className = 'badge b-dry'; mb.textContent = 'DRY-RUN';
      } else {
        mb.className = 'badge b-paper'; mb.textContent = 'PAPER';
      }

      // Net Worth & PnL
      document.getElementById('total-net-worth').textContent = ITA.usd(s.total_net_worth_usd);
      const sign = (s.pnl_24h_usd >= 0) ? '+' : '';
      const pnlEl = document.getElementById('pnl-24h');
      pnlEl.textContent = `PnL 24h: ${sign}${ITA.usd(s.pnl_24h_usd)} (${sign}${s.pnl_24h_pct.toFixed(2)}%)`;
      pnlEl.style.color = (s.pnl_24h_usd >= 0) ? 'var(--success)' : 'var(--danger)';

      const gasNote = document.getElementById('net-worth-note');
      if (gasNote) {
        const totGasEth = s.risk_data?.total_gas_eth;
        const totGasUsd = s.risk_data?.total_gas_usd;
        if (totGasEth !== undefined && totGasEth > 0) {
          gasNote.textContent = `Inclusi ${totGasEth.toFixed(4)} ETH gas fee (~${ITA.usd(totGasUsd || 0)})`;
        } else {
          gasNote.textContent = `Include fondi operativi + riserve gas ETH`;
        }
      }

      // Regime
      document.getElementById('regime-name').textContent = s.regime || '--';
      const fg = s.fear_and_greed || 50;
      document.getElementById('regime-sub').textContent = `Fear & Greed: ${fg} (${s.regime_data?.fear_and_greed_label || 'Neutral'})`;

      // Delta Netto
      const r = s.risk_data || {};
      document.getElementById('net-delta').textContent = ITA.usd(r.net_delta_usd);
      const ratio = ((r.net_delta_ratio || 0) * 100).toFixed(1);
      document.getElementById('net-delta-sub').textContent = `Esposizione: ${ratio}% Long`;

      // Treasury
      const tr = s.treasury || {};
      const ethPrice = s.regime_data?.eth_price || 2690;
      const trEthUsd = (tr.eth_usd !== undefined) ? tr.eth_usd : ((tr.eth || 0) * ethPrice);
      const trTotal = (tr.total_usd !== undefined) ? tr.total_usd : ((tr.usdc || 0) + trEthUsd);
      document.getElementById('treasury-cash').textContent = ITA.usd(trTotal);
      const ethSubStr = trEthUsd > 0 ? ` (~${ITA.usd(trEthUsd)})` : '';
      document.getElementById('treasury-gas').textContent = `${ITA.usd(tr.usdc || 0)} USDC + ${(tr.eth || 0).toFixed(4)} ETH${ethSubStr}`;

      // AI Strategist
      const ai = s.ai_strategist || {};
      const aiBadge = document.getElementById('ai-source-badge');
      if (aiBadge) {
        aiBadge.textContent = ai.source && ai.source !== 'deterministic' ? (ai.ai_engine || 'LLM') : 'Algoritmo Quantitativo';
      }
      const bestEl = document.getElementById('ai-best-badge');
      if (bestEl) {
        bestEl.textContent = '🏆 Top: ' + (ai.best_strategy ? ai.best_strategy.toUpperCase() : '--');
      }
      const worstEl = document.getElementById('ai-worst-badge');
      if (worstEl) {
        worstEl.textContent = '🔻 Scaling: ' + (ai.worst_strategy ? ai.worst_strategy.toUpperCase() : '--');
      }
      const reasonEl = document.getElementById('ai-reasoning');
      if (reasonEl) {
        reasonEl.textContent = ai.reasoning || 'Nessun briefing disponibile.';
      }

      const pctList = w => Object.entries(w).filter(([, v]) => v > 0).sort((a, b) => b[1] - a[1])
        .map(([k, v]) => `${k.toUpperCase()} ${+(v * 100).toFixed(1)}%`).join(', ');
      const dcaManual = s.agents?.dca?.raw?.manual_weights;
      document.getElementById('manual-note').textContent = [
        s.manual_weights ? 'Quote fra i bot scelte da te: ' + pctList(s.manual_weights) + '.' : '',
        dcaManual ? 'Pesi DCA scelti da te: ' + pctList(dcaManual) + '.' : ''
      ].filter(Boolean).join(' ') || "Ogni modifica parte solo dopo la tua conferma.";

      // Render 5 Agents Cards
      window.publicHost = s.public_host || location.hostname;
      renderAgents(s.agents || {}, s.allocation_plan?.allocations || {}, ai, s.regime_data?.eth_price || 2690, s.performance || {});

      renderAllocTable(s.allocation_plan?.allocations || {}, ai);
    }

    function renderAgents(agents, allocs, ai, ethPrice = 2690, perf = {}) {
      const container = document.getElementById('agents-container');
      const html = Object.keys(agents).map(aid => {
        const a = agents[aid];
        const al = allocs[aid] || {};
        const isBest = (ai && ai.best_strategy === aid);
        const isWorst = (ai && ai.worst_strategy === aid);
        const aiRankBadge = isBest
          ? '<span class="ai-top-badge" style="font-size: 10px; padding: 2px 6px;">🏆 TOP</span>'
          : (isWorst ? '<span class="ai-worst-badge" style="font-size: 10px; padding: 2px 6px;">🔻 SCALED</span>' : '');
        const onlineBadge = a.online ? '<span class="badge b-ok">ONLINE</span>' : '<span class="badge b-bad">OFFLINE</span>';
        const pauseBadge = a.is_paused ? '<span class="badge b-warn">PAUSA</span>' : '';
        const pauseBtn = a.is_paused
          ? `<button onclick="toggleAgentPause('${aid}', false)" style="background: rgba(34, 197, 94, 0.15); border: 1px solid rgba(34, 197, 94, 0.4); border-radius: 6px; color: var(--success); padding: 3px 8px; font-size: 11px; cursor: pointer; font-weight: 600;">▶️ Ripristina</button>`
          : `<button onclick="toggleAgentPause('${aid}', true)" style="background: rgba(245, 158, 11, 0.15); border: 1px solid rgba(245, 158, 11, 0.4); border-radius: 6px; color: var(--warning); padding: 3px 8px; font-size: 11px; cursor: pointer;">⏸️ Pausa</button>`;
        const actualPct = (al.actual_pct ? (al.actual_pct * 100).toFixed(1) : 0);
        const targetPct = (al.target_pct ? (al.target_pct * 100).toFixed(1) : 0);
        const gasEth = (a.gas_eth || 0);
        const gasUsd = (a.gas_usd !== undefined) ? a.gas_usd : (gasEth * ethPrice);
        const gasUsdStr = gasUsd > 0 ? ` (~${ITA.usd(gasUsd)})` : '';
        const opEquity = (a.equity_usd || 0);
        const totalVal = (a.total_val_usd !== undefined) ? a.total_val_usd : (opEquity + gasUsd);
        const pf = perf[aid];
        const pfCell = (label, pct, usd) => {
          const color = pct > 0 ? 'var(--success)' : (pct < 0 ? 'var(--danger)' : 'var(--muted)');
          const sign = pct > 0 ? '+' : '';
          return `<div><div style="font-size: 10px; color: var(--muted);">${label}</div><div style="font-size: 13px; font-weight: 700; color: ${color};">${sign}${pct.toFixed(2)}% <span style="font-size: 11px; font-weight: 500;">(${sign}${ITA.usd(usd)})</span></div></div>`;
        };
        const perfHtml = pf
          ? `<div style="display: flex; justify-content: space-between; gap: 8px;" title="Rendimento al netto dei trasferimenti di capitale tra bot e Master (dal primo snapshot: ${pf.since || '--'})">
               ${pfCell('RENDIMENTO ' + Math.round(pf.window_hours) + 'H', pf.pnl_window_pct, pf.pnl_window_usd)}
               ${pfCell('RENDIMENTO TOTALE', pf.pnl_pct, pf.pnl_usd)}
             </div>`
          : '';

        // PnL storico del bot
        const hasPnl = (a.pnl_pct !== undefined && a.pnl_pct !== null);
        const pnlPct = hasPnl ? Number(a.pnl_pct) : 0;
        const pnlUsd = hasPnl ? Number(a.pnl_usd || 0) : 0;
        const pnlClass = !hasPnl ? 'neutral' : (pnlPct >= 0 ? 'profit' : 'loss');
        const pnlSign = pnlPct >= 0 ? '+' : '';
        const pnlIcon = !hasPnl ? '📊' : (pnlPct > 0 ? '📈' : (pnlPct < 0 ? '📉' : '➖'));
        const pnlUsdSign = pnlUsd > 0 ? '+' : (pnlUsd < 0 ? '-' : '');
        const initialEq = a.initial_equity_usd ? ITA.usd(a.initial_equity_usd) : '--';
        const snapsCount = a.snapshots_count || 0;
        const pnlTooltip = hasPnl ? `Da ${initialEq} iniziale (${snapsCount} snapshot), al netto dei trasferimenti` : 'In attesa del primo finanziamento...';

        return `
          <div class="agent-card">
            <div class="agent-header">
              <div class="agent-title">
                <span style="font-size: 18px;">${a.icon || '🤖'}</span>
                <span>${a.name}</span>
              </div>
              <div style="display: flex; gap: 6px; align-items: center;">
                ${aiRankBadge}
                ${pauseBadge}
                ${onlineBadge}
              </div>
            </div>
            <div style="font-size: 12px; color: var(--muted);">${a.description || ''}</div>
            <div class="pnl-row" title="${pnlTooltip}">
              <div style="display: flex; align-items: center; gap: 8px;">
                <span style="font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .5px;">Performance</span>
                <span class="pnl-badge ${pnlClass}">
                  ${pnlIcon} ${hasPnl ? pnlSign + pnlPct.toFixed(2) + '%' : 'N/A'}
                </span>
              </div>
              <div style="text-align: right;">
                <span style="font-size: 12px; font-weight: 600; color: ${pnlUsd >= 0 ? 'var(--success)' : 'var(--danger)'}">
                  ${hasPnl ? pnlUsdSign + ITA.usd(Math.abs(pnlUsd)) : '--'}
                </span>
              </div>
            </div>
            <div style="display: flex; justify-content: space-between; align-items: baseline;">
              <div>
                <div style="font-size: 11px; color: var(--muted);">VALORE TOTALE (FONDI + ETH)</div>
                <div style="font-size: 20px; font-weight: 700;">${ITA.usd(totalVal)}</div>
                <div style="font-size: 11px; color: var(--muted);">${ITA.usd(opEquity)} operativo + ${gasEth.toFixed(4)} ETH fee</div>
              </div>
              <div style="text-align: right;">
                <div style="font-size: 11px; color: var(--muted);">QUOTA PORTAFOGLIO</div>
                <div style="font-size: 14px; font-weight: 600;">${actualPct}% <span style="font-size: 11px; color: var(--muted);">(tgt ${targetPct}%)</span></div>
              </div>
            </div>
            ${perfHtml}
            <div class="prog-bar">
              <div class="prog-fill" style="width: ${Math.min(100, actualPct)}%; background: ${a.color || 'var(--primary)'};">${''}</div>
            </div>
            <div style="display: flex; justify-content: space-between; font-size: 12px; border-top: 1px solid var(--border); padding-top: 8px;">
              <span>Posizioni: <strong>${a.positions_count || 0}</strong></span>
              <span>Gas ETH: <strong>${gasEth.toFixed(4)}</strong>${gasUsdStr}</span>
            </div>
            <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 6px; gap: 6px;">
              ${(a.url || a.port) ? `<a href="${a.url || `/agent/${encodeURIComponent(aid)}/`}" target="_blank" rel="noopener" style="border: 1px solid var(--border); border-radius: 6px; color: var(--text); padding: 3px 8px; font-size: 11px; text-decoration: none;">Apri Dashboard ↗</a>` : '<span></span>'}
              <div style="display: flex; gap: 6px;">
                <button onclick="releaseAgentFunds('${aid}')" title="Svincola liquidità USDC (vende token o chiude posizioni)" style="background: rgba(14, 165, 233, 0.15); border: 1px solid rgba(14, 165, 233, 0.4); border-radius: 6px; color: var(--primary); padding: 3px 8px; font-size: 11px; cursor: pointer; font-weight: 500;">💸 Libera USDC</button>
                ${pauseBtn}
                <button onclick="triggerAgentRun('${aid}')" ${a.is_paused ? 'disabled style="opacity: 0.5; cursor: not-allowed; padding: 3px 8px; font-size: 11px; border-radius: 6px;" title="Bot in pausa"' : 'style="background: none; border: 1px solid var(--border); border-radius: 6px; color: var(--text); padding: 3px 8px; font-size: 11px; cursor: pointer;"'}>Avvia Ciclo</button>
              </div>
            </div>
          </div>
        `;
      }).join('');
      container.innerHTML = html;
      document.getElementById('agents-count').textContent = Object.keys(agents).length;
    }

    function renderAllocTable(allocs, ai) {
      const tbody = document.getElementById('alloc-table');
      if (!allocs || Object.keys(allocs).length === 0) {
        tbody.innerHTML = '<tr><td colspan="7" class="empty">Nessuna allocazione disponibile.</td></tr>';
        return;
      }
      tbody.innerHTML = Object.keys(allocs).map(aid => {
        const al = allocs[aid];
        const driftCls = (al.drift_usd >= 0) ? 'drift-pos' : 'drift-neg';
        const sign = (al.drift_usd >= 0) ? '+' : '';
        const dynNote = (ai && ai.best_strategy === aid) ? ' <span style="color: var(--success); font-weight: 700;">(+boost)</span>' : ((ai && ai.worst_strategy === aid) ? ' <span style="color: var(--danger); font-weight: 700;">(-cut)</span>' : '');
        const roleBadge = al.pruned ? `<span style="color: #f59e0b; font-size: 11px; background: rgba(245, 158, 11, 0.12); padding: 2px 6px; border-radius: 4px;" title="Capitale insufficiente per operare (minimo $${al.min_viable_usd || 0})">⚠️ Sotto soglia (&lt;$${al.min_viable_usd || 0})</span>` : (al.target_pct > 0.2 ? 'Core Strategy' : 'Satellite');
        return `
          <tr style="border-bottom: 1px solid var(--border);">
            <td style="padding: 10px 8px; font-weight: 600;">${aid.toUpperCase()}${dynNote}</td>
            <td style="color: var(--muted); font-size: 12px;">${roleBadge}</td>
            <td>${(al.target_pct * 100).toFixed(1)}%</td>
            <td>${(al.actual_pct * 100).toFixed(1)}%</td>
            <td>${ITA.usd(al.target_usd)}</td>
            <td>${ITA.usd(al.actual_usd)}</td>
            <td class="${driftCls}"><strong>${sign}${ITA.usd(al.drift_usd)}</strong> (${sign}${al.drift_pct.toFixed(1)}%)</td>
          </tr>
        `;
      }).join('');
    }

    function renderOps(ops) {
      const tbody = document.getElementById('ops-table');
      if (!ops || ops.length === 0) {
        tbody.innerHTML = '<tr><td colspan="7" class="empty">Nessuna operazione registrata.</td></tr>';
        return;
      }
      tbody.innerHTML = ops.map(o => `
        <tr style="border-bottom: 1px solid var(--border);">
          <td style="padding: 8px;">${ITA.time(o.created_at)}</td>
          <td><span class="badge b-ok">${o.operation_type}</span></td>
          <td>${o.from_agent || 'Master'}</td>
          <td>${o.to_agent || '--'}</td>
          <td style="font-weight: 600;">${o.asset === 'ETH' ? o.amount + ' ETH' : ITA.usd(o.amount)}</td>
          <td>${ITA.statusBadge(o.status)}</td>
          <td style="color: var(--muted); font-size: 12px;">${ITA.esc(o.reason || '')}</td>
        </tr>
      `).join('');
    }

    function renderChart(snaps) {
      const el = document.getElementById('equity-chart');
      const emptyEl = document.getElementById('chart-empty');
      const infoEl = document.getElementById('chart-info');
      if (!el) return;

      if (!window.Chart) {
        console.warn('Chart.js non ancora caricato, nuovo tentativo a breve...');
        setTimeout(() => renderChart(snaps), 250);
        return;
      }

      let data = Array.isArray(snaps) ? snaps.slice() : [];
      if (data.length === 0 && window.currentStatus && window.currentStatus.total_net_worth_usd) {
        data = [{
          created_at: new Date().toISOString(),
          total_net_worth_usd: window.currentStatus.total_net_worth_usd
        }];
      }

      if (data.length === 0) {
        if (emptyEl) emptyEl.style.display = 'flex';
        if (infoEl) infoEl.textContent = '0 snapshot';
        return;
      }

      if (emptyEl) emptyEl.style.display = 'none';

      if (infoEl) {
        infoEl.textContent = `${data.length} rilevazioni storiche`;
      }

      // Se c'è solo un dato storico, replichiamo con timestamp precedente per visualizzare una linea orizzontale
      let chartData = data;
      if (chartData.length === 1) {
        const s = chartData[0];
        const prevTime = new Date(new Date(s.created_at || Date.now()).getTime() - 60000).toISOString();
        chartData = [{ created_at: prevTime, total_net_worth_usd: s.total_net_worth_usd }, s];
      }

      const labels = chartData.map(s => ITA.time(s.created_at));
      const values = chartData.map(s => Number(s.total_net_worth_usd) || 0);

      chartInstance = ITA.lineChart(chartInstance, el, labels, [
        { label: 'Net Worth Totale ($)', data: values }
      ]);
    }

    async function refresh() {
      try {
        const [stRes, snapRes, opRes] = await Promise.all([
          fetch('/api/status').then(r => r.json()),
          fetch('/api/snapshots').then(r => r.json()),
          fetch('/api/operations').then(r => r.json())
        ]);
        window.currentStatus = stRes;
        renderStatus(stRes);
        renderOps(opRes);
        renderChart(snapRes);
        document.getElementById('last-update').textContent = 'Aggiornato: ' + new Date().toLocaleTimeString();
      } catch(err) {
        console.error('Errore refresh:', err);
      }
    }

    // Same token flow as the agent dashboards: saved token, else ask once; a 403 forgets it.
    async function postCmd(url, body) {
      let token = '';
      try { token = localStorage.getItem('runToken') || ''; } catch (e) {}
      if (!token) token = prompt('Token di autorizzazione (DASHBOARD_RUN_TOKEN):') || '';
      if (!token) throw new Error('token non inserito');
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Run-Token': token },
        body: JSON.stringify(body || {})
      });
      try {
        if (res.ok) localStorage.setItem('runToken', token);
        else if (res.status === 403) localStorage.removeItem('runToken');
      } catch (e) {}
      return res;
    }

    async function cmdError(res) {
      const data = await res.json().catch(() => ({}));
      return data.message || data.error || ('HTTP ' + res.status);
    }

    async function triggerCycle() {
      const btn = document.getElementById('btn-run');
      btn.disabled = true;
      btn.textContent = '⏳ Invio richiesta...';
      try {
        const res = await postCmd('/api/run');
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          alert('Attenzione: ' + (data.message || data.error || ('HTTP ' + res.status)));
          btn.disabled = false;
          btn.textContent = '⚡ Esegui Ciclo Ora';
        } else {
          btn.textContent = '🔄 Ciclo in elaborazione...';
          let count = 0;
          const poll = setInterval(async () => {
            count++;
            await refresh();
            if (count >= 5) {
              clearInterval(poll);
              btn.disabled = false;
              btn.textContent = '⚡ Esegui Ciclo Ora';
            }
          }, 2500);
        }
      } catch(e) {
        alert('Errore di connessione durante esecuzione ciclo: ' + e);
        btn.disabled = false;
        btn.textContent = '⚡ Esegui Ciclo Ora';
      }
    }

    async function emergencyPanic() {
      if (!confirm('ATTENZIONE: Attivare il blocco di emergenza globale? Tutti i 5 bot verranno messi in PAUSA.')) return;
      try {
        const res = await postCmd('/api/emergency_stop');
        if (!res.ok) { alert('Errore: ' + await cmdError(res)); return; }
        alert('Blocco di emergenza attivato su tutti i bot!');
        setTimeout(refresh, 1000);
      } catch(e) {
        alert('Errore: ' + e);
      }
    }

    async function emergencyResume() {
      if (!confirm('Riattivare tutti i bot subordinati?')) return;
      try {
        const res = await postCmd('/api/emergency_resume');
        if (!res.ok) { alert('Errore: ' + await cmdError(res)); return; }
        alert('Ripresa globale inviata con successo!');
        setTimeout(refresh, 1000);
      } catch(e) {
        alert('Errore: ' + e);
      }
    }

    async function resetStats() {
      if (!confirm('Azzerare snapshot, grafici PnL, storico operazioni ed errori del Coordinator? Posizioni e saldi non verranno toccati.')) return;
      try {
        const res = await postCmd('/api/reset_stats');
        if (!res.ok) { alert('Errore: ' + await cmdError(res)); return; }
        if (chartInstance) {
          chartInstance.destroy();
          chartInstance = null;
        }
        await refresh();
        alert('Statistiche del Coordinator azzerate.');
      } catch(e) {
        alert('Errore: ' + e);
      }
    }

    async function toggleAgentPause(aid, shouldPause) {
      const endpoint = shouldPause ? '/api/agent_pause/' + aid : '/api/agent_resume/' + aid;
      try {
        const res = await (await postCmd(endpoint, { reason: 'Richiesta manuale da Master Dashboard' })).json();
        if (res.status === 'success') {
          setTimeout(refresh, 1000);
        } else {
          alert('Errore operazione: ' + (res.message || JSON.stringify(res)));
        }
      } catch(e) {
        alert('Errore: ' + e);
      }
    }

    async function triggerAgentRun(aid) {
      try {
        const res = await postCmd('/api/agent_run/' + aid);
        const data = await res.json().catch(() => ({}));
        if (res.ok && (data.status === 'success' || data.success || !data.error)) {
          alert('Segnale di avvio ciclo inviato con successo a ' + aid);
          setTimeout(refresh, 2000);
        } else {
          alert('Errore invio segnale a ' + aid + ': ' + (data.message || data.error || JSON.stringify(data)));
        }
      } catch(e) {
        alert('Errore: ' + e);
      }
    }

    async function releaseAgentFunds(aid) {
      if (!confirm(`Vuoi richiedere a ${aid.toUpperCase()} di svincolare capitale (vendere token o chiudere posizioni) per liberare USDC?`)) return;
      try {
        const res = await (await postCmd('/api/agent_release_funds/' + aid, { amount_usd: 0 })).json();
        if (res.status === 'success') {
          const detail = res.data?.message || (res.data ? JSON.stringify(res.data) : 'Fondi svincolati con successo.');
          alert(`Svincolo riuscito per ${aid.toUpperCase()}:\n${detail}`);
          setTimeout(refresh, 2000);
        } else {
          alert('Errore svincolo: ' + (res.message || JSON.stringify(res)));
        }
      } catch(e) {
        alert('Errore chiamata svincolo: ' + e);
      }
    }

    // Chat strategia: la cronologia resta nella pagina, il server non la conserva
    const chatHistory = [];
    const chatLog = document.getElementById('chat-log');
    const chatInput = document.getElementById('chat-input');
    const chatSend = document.getElementById('chat-send');

    function chatAdd(text, cls) {
      const el = document.createElement('div');
      el.className = 'chat-msg ' + (cls || '');
      el.textContent = text;
      chatLog.appendChild(el);
      chatLog.scrollTop = chatLog.scrollHeight;
      return el;
    }

    function chatProposal(p) {
      const said = chatHistory[chatHistory.length - 1];
      said.content += `\\n[Proposta mostrata: ${p.title}]`;
      const box = document.createElement('div');
      box.className = 'chat-proposal';
      box.innerHTML = `<strong>${ITA.esc(p.title)}</strong><ul>${p.details.map(d => `<li>${ITA.esc(d)}</li>`).join('')}</ul>
        <div style="display: flex; gap: 8px;"><button class="run-btn">Conferma</button><button class="pill">Annulla</button></div>`;
      const [ok, no] = box.querySelectorAll('button');
      const close = (text) => { ok.parentElement.textContent = text; };
      no.onclick = () => { said.content += '\\n[Annullata]'; close('Annullata.'); };
      ok.onclick = async () => {
        ok.disabled = no.disabled = true;
        ok.textContent = 'Applico...';
        try {
          const res = await postCmd('/api/strategy/apply', { action: p.action });
          if (!res.ok) throw new Error(await cmdError(res));
          said.content += '\\n[Confermata e applicata]';
          close('✅ Applicata.');
          refresh();
        } catch (e) {
          ok.disabled = no.disabled = false;
          ok.textContent = 'Conferma';
          chatAdd('Modifica non applicata: ' + e.message, 'error');
        }
      };
      chatLog.appendChild(box);
      chatLog.scrollTop = chatLog.scrollHeight;
    }

    async function chatAsk(text) {
      if (!text || chatSend.disabled) return;
      chatSend.disabled = true;
      chatInput.value = '';
      const mine = chatAdd(text, 'user');
      const wait = chatAdd('Sto guardando i dati dei bot...');
      chatHistory.push({ role: 'user', content: text });
      try {
        const res = await postCmd('/api/chat', { messages: chatHistory.slice(-12) });
        if (!res.ok) throw new Error(await cmdError(res));
        const data = await res.json();
        wait.textContent = data.reply;
        chatHistory.push({ role: 'assistant', content: data.reply });
        document.getElementById('chat-examples').hidden = true;
        if (data.proposal) chatProposal(data.proposal);
      } catch (e) {
        // il messaggio torna nel campo: si riprova senza riscriverlo
        chatHistory.pop();
        mine.remove();
        wait.classList.add('error');
        wait.textContent = e.message;
        if (!chatInput.value) chatInput.value = text;
      }
      chatSend.disabled = false;
      chatInput.focus();
    }

    document.getElementById('chat-form').onsubmit = (e) => { e.preventDefault(); chatAsk(chatInput.value.trim()); };
    document.querySelectorAll('#chat-examples button').forEach(b => { b.onclick = () => chatAsk(b.textContent); });

    refresh();
    setInterval(refresh, 20000); // Auto-refresh ogni 20 secondi
  </script>
</body>
</html>
"""


@lru_cache(maxsize=8)
def _public_host(request_host: str) -> str:
    """Host for the agent dashboard links (http on their own ports).
    The page domain can't be reused: e.g. .dev is HSTS-preloaded, browsers force https on every port.
    PUBLIC_HOST wins; otherwise the domain is resolved to the VPS IP (wrong behind a CDN proxy: set PUBLIC_HOST)."""
    explicit = os.getenv("PUBLIC_HOST", "").strip()
    if explicit:
        return explicit
    try:
        return socket.gethostbyname(request_host) if request_host else ""
    except OSError:
        return request_host

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_PROXY_OPENER = urllib.request.build_opener(_NoRedirect)
_MAX_PROXY_BODY = 200_000


def _rewrite_proxied_html(aid: str, body: bytes) -> bytes:
    """Rewrites static asset links and shims window.fetch so sub-agent pages served
    under /agent/<aid>/ keep working on the coordinator's single HTTPS port."""
    prefix = f"/agent/{aid}"
    html = body.decode("utf-8", "replace")
    html = html.replace('href="/static/', f'href="{prefix}/static/')
    html = html.replace('src="/static/', f'src="{prefix}/static/')
    html = html.replace('href="/favicon.ico"', f'href="{prefix}/favicon.ico"')
    shim = (
        f"<script>(function(){{var p={json.dumps(prefix)};var f=window.fetch;"
        "window.fetch=function(u,o){if(typeof u==='string'&&(u.startsWith('/api/')||u.startsWith('/static/')))"
        "u=p+u;return f.call(this,u,o);};})();</script>"
    )
    if "<head>" in html:
        html = html.replace("<head>", "<head>" + shim, 1)
    else:
        html = shim + html
    return html.encode("utf-8")


def _parse_agent_proxy_path(path: str):
    """Returns (agent_id, subpath, needs_slash_redirect) or None if not an /agent/ route."""
    if not path.startswith("/agent/"):
        return None
    rest = path[len("/agent/"):]
    aid, sep, tail = rest.partition("/")
    if not aid:
        return None
    if not sep:
        return aid, "/", True
    subpath = "/" + tail
    return aid, subpath, False


class SafeThreadingHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        exc_type, exc_value, _ = sys.exc_info()
        # Silenzia disconnessioni tipiche da parte dei client/browser/healthcheck (BrokenPipe, ConnectionReset)
        if exc_type in (BrokenPipeError, ConnectionResetError) or (isinstance(exc_value, OSError) and getattr(exc_value, "errno", None) in (32, 104)):
            return
        super().handle_error(request, client_address)

class MasterDashboardHandler(BaseHTTPRequestHandler):
    coordinator: Coordinator = None

    def log_message(self, format, *args):
        pass  # Silenzia access logs per pulizia terminale

    def _json(self, code: int, payload: Any):
        try:
            body = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_GET(self):
        try:
            self._do_GET_internal()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _proxy_agent(self, method: str, path: str, query: str) -> bool:
        """Proxies /agent/<id>/... to the local loopback sub-agent dashboard.
        Strict allowlist on config.AGENTS (zero SSRF surface); auth is enforced by caller."""
        parsed_proxy = _parse_agent_proxy_path(path)
        if not parsed_proxy:
            return False
        aid, subpath, needs_slash = parsed_proxy
        agent_cfg = config.AGENTS.get(aid)
        if not agent_cfg or not agent_cfg.get("url"):
            self._json(404, {"error": "unknown_agent", "message": f"Agente sconosciuto: {aid}"})
            return True
        if method == "GET" and needs_slash:
            loc = f"/agent/{aid}/" + (f"?{query}" if query else "")
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if ".." in subpath.split("/"):
            self._json(400, {"error": "bad_path", "message": "Percorso non valido"})
            return True

        target = agent_cfg["url"].rstrip("/") + subpath + (f"?{query}" if query else "")
        fwd_headers: Dict[str, str] = {}
        if method == "GET":
            internal = os.getenv("DASHBOARD_INTERNAL_TOKEN", "")
            if internal:
                fwd_headers["X-Internal-Token"] = internal
        for hdr in ("X-Run-Token", "X-Admin-Token", "Authorization", "Content-Type"):
            val = self.headers.get(hdr)
            if val:
                fwd_headers[hdr] = val

        req_body = None
        if method == "POST":
            try:
                clen = int(self.headers.get("Content-Length", 0))
            except ValueError:
                clen = 0
            if clen < 0 or clen > _MAX_PROXY_BODY:
                self._json(413, {"error": "payload_too_large"})
                return True
            req_body = self.rfile.read(clen) if clen > 0 else b""

        req = urllib.request.Request(target, data=req_body, headers=fwd_headers, method=method)
        try:
            with _PROXY_OPENER.open(req, timeout=15) as resp:
                status = resp.status
                ctype = resp.headers.get("Content-Type", "application/octet-stream")
                cache_ctrl = resp.headers.get("Cache-Control")
                body = resp.read()
        except urllib.error.HTTPError as err:
            status = err.code
            ctype = err.headers.get("Content-Type", "application/json") if err.headers else "application/json"
            cache_ctrl = err.headers.get("Cache-Control") if err.headers else None
            body = err.read()
        except (urllib.error.URLError, OSError) as exc:
            logger.warning("Proxy verso agente %s (%s) fallito: %s", aid, target, exc)
            self._json(502, {"error": "agent_unreachable", "message": f"Agente {aid} non raggiungibile"})
            return True

        ctype_lower = ctype.lower()
        if method == "GET" and status == 200:
            if "text/html" in ctype_lower:
                body = _rewrite_proxied_html(aid, body)
            elif "manifest+json" in ctype_lower:
                body = body.decode("utf-8", "replace").replace('"/static/', f'"/agent/{aid}/static/').encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if cache_ctrl:
            self.send_header("Cache-Control", cache_ctrl)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return True

    def _do_GET_internal(self):
        if dashboard_auth.deny_read(self, config.DASHBOARD_RUN_TOKEN):
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if self._proxy_agent("GET", path, parsed.query):
            return

        if path in ("/", "/index.html"):
            body = HTML_TEMPLATE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path in STATIC_ROUTES:
            fname, ctype = STATIC_ROUTES[path]
            fpath = os.path.join(STATIC_DIR, fname)
            try:
                with open(fpath, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            except OSError:
                self.send_response(404)
                self.end_headers()
                return

        if path == "/api/status":
            global _latest_status_cache
            # Se la cache e' vuota, eseguiamo o leggiamo l'ultimo snapshot
            # The coordinator loop runs in another process and writes snapshots: reload when a newer one exists.
            snaps = db_utils.get_recent_snapshots(limit=1)
            if snaps and snaps[0]["id"] != (_latest_status_cache or {}).get("_snapshot_id"):
                last_snap = snaps[0]
                try:
                    conn = db_utils.get_connection()
                    cur = conn.cursor()
                    cur.execute("SELECT details_json FROM portfolio_snapshots WHERE id = ?", (last_snap["id"],))
                    row = cur.fetchone()
                    conn.close()
                    if row and row["details_json"]:
                        _latest_status_cache = json.loads(row["details_json"])
                        _latest_status_cache["_snapshot_id"] = last_snap["id"]
                except Exception:
                    pass

            if not _latest_status_cache:
                # First cycle not done yet. A page load must not run one: it would rebalance
                # in parallel with the coordinator loop.
                self._json(200, {
                    "error": "Primo ciclo del coordinator in corso",
                    "total_net_worth_usd": 0.0,
                    "regime": "BALANCED",
                    "agents": {},
                    "treasury": {},
                    "mode": "paper" if config.PAPER_TRADING else ("dry_run" if config.DRY_RUN else "live"),
                })
                return

            if _latest_status_cache:
                _latest_status_cache["mode"] = "paper" if config.PAPER_TRADING else ("dry_run" if config.DRY_RUN else "live")
                if "ai_strategist" not in _latest_status_cache and self.coordinator:
                    try:
                        _latest_status_cache["ai_strategist"] = self.coordinator.ai_strategist.analyze_and_optimize(
                            regime_data=_latest_status_cache.get("regime_data", {}),
                            agents_status=_latest_status_cache.get("agents", {}),
                            treasury_balances=_latest_status_cache.get("treasury", {}),
                            risk_data=_latest_status_cache.get("risk_data", {})
                        )
                    except Exception:
                        pass
            if _latest_status_cache:
                _latest_status_cache["performance"] = db_utils.get_agents_adjusted_performance()
            # Aggiorna PnL storico agenti dal DB (include l'ultimo snapshot appena salvato)
            if _latest_status_cache and _latest_status_cache.get("agents"):
                try:
                    agents = _latest_status_cache["agents"]
                    agents_pnl = db_utils.get_agents_historical_pnl()
                    for aid, pnl_data in agents_pnl.items():
                        if aid in agents:
                            agents[aid]["pnl_usd"] = pnl_data.get("pnl_usd", 0.0)
                            agents[aid]["pnl_pct"] = pnl_data.get("pnl_pct")
                            agents[aid]["initial_equity_usd"] = pnl_data.get("initial_equity_usd", 0.0)
                            agents[aid]["snapshots_count"] = pnl_data.get("snapshots_count", 0)
                except Exception:
                    pass
            payload = dict(_latest_status_cache or {})
            payload["manual_weights"] = db_utils.get_manual_weights()
            payload["public_host"] = _public_host((self.headers.get("Host") or "").rsplit(":", 1)[0])
            self._json(200, payload)
            return

        if path == "/api/snapshots":
            snaps = db_utils.get_recent_snapshots(limit=100)
            self._json(200, snaps)
            return

        if path == "/api/operations":
            ops = db_utils.get_recent_operations(limit=50)
            self._json(200, ops)
            return

        if path == "/health":
            self._json(200, {"status": "healthy", "service": "coordinator"})
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if dashboard_auth.handle_login(self, config.DASHBOARD_RUN_TOKEN):
            return
        parsed = urlparse(self.path)
        path = parsed.path

        # Every command moves money or stops bots: same token check as the agent dashboards.
        if not dashboard_auth.is_run_token_valid(self.headers, config.DASHBOARD_RUN_TOKEN):
            msg = ("Token mancante o errato" if config.DASHBOARD_RUN_TOKEN
                   else "Comandi disattivati: imposta DASHBOARD_RUN_TOKEN")
            self._json(403, {"error": "unauthorized", "message": msg})
            return

        if self._proxy_agent("POST", path, parsed.query):
            return

        if path in ("/api/chat", "/api/strategy/apply"):
            coord = self.coordinator or _coordinator_instance
            try:
                clen = int(self.headers.get("Content-Length", 0))
                if not 0 < clen <= 200_000:
                    raise ValueError("dimensione non valida")
                body = json.loads(self.rfile.read(clen))
                if path == "/api/chat":
                    self._json(200, strategy_chat.answer(body.get("messages"), coord))
                else:
                    self._json(200, {"status": "success", "message": strategy_chat.apply(body.get("action"), coord)})
            except strategy_chat.ChatError as exc:
                self._json(422, {"status": "error", "message": str(exc)})
            except (ValueError, AttributeError) as exc:
                logger.warning("Richiesta chat non valida: %s", exc)
                self._json(400, {"status": "error", "message": "Richiesta non valida."})
            except Exception as exc:
                logger.error("Errore chat strategia: %s", exc, exc_info=True)
                self._json(500, {"status": "error", "message": "Errore interno: vedi i log del coordinator."})
            return

        if path == "/api/run":
            if _run_lock.locked():
                self._json(409, {"status": "already_running", "message": "Un ciclo è già in corso di esecuzione."})
                return

            def _bg_run():
                global _latest_status_cache
                with _run_lock:
                    try:
                        logger.info("⚡ [MANUAL RUN] Avvio manuale del ciclo Coordinator richiesto da Web Dashboard...")
                        coord = self.coordinator or _coordinator_instance
                        if not coord:
                            coord = Coordinator()
                        _latest_status_cache = coord.run_cycle()
                        logger.info("⚡ [MANUAL RUN] Ciclo completato con successo.")
                    except Exception as e:
                        logger.error("Errore esecuzione run coordinator: %s", e, exc_info=True)

            threading.Thread(target=_bg_run, daemon=True).start()
            self._json(200, {"status": "started", "message": "Ciclo avviato con successo in background."})
            return

        if path.startswith("/api/agent_run/"):
            aid = path.replace("/api/agent_run/", "").strip()
            if self.coordinator:
                res = self.coordinator.agent_client.trigger_agent_run(aid)
                self._json(200, res)
            else:
                self._json(500, {"error": "Coordinator non inizializzato"})
            return

        if path.startswith("/api/agent_pause/"):
            aid = path.replace("/api/agent_pause/", "").strip()
            reason = "Pausa richiesta da Master Dashboard"
            try:
                clen = int(self.headers.get("Content-Length", 0))
                if clen > 0:
                    body = json.loads(self.rfile.read(clen).decode("utf-8"))
                    reason = body.get("reason", reason)
            except Exception:
                pass
            if self.coordinator:
                res = self.coordinator.agent_client.pause_agent(aid, reason=reason)
                self._json(200, res)
            else:
                self._json(500, {"error": "Coordinator non inizializzato"})
            return

        if path.startswith("/api/agent_resume/"):
            aid = path.replace("/api/agent_resume/", "").strip()
            if self.coordinator:
                res = self.coordinator.agent_client.resume_agent(aid)
                self._json(200, res)
            else:
                self._json(500, {"error": "Coordinator non inizializzato"})
            return

        if path.startswith("/api/agent_release_funds/"):
            aid = path.replace("/api/agent_release_funds/", "").strip()
            amount_usd = 0.0
            try:
                clen = int(self.headers.get("Content-Length", 0))
                if clen > 0:
                    body = json.loads(self.rfile.read(clen).decode("utf-8"))
                    amount_usd = float(body.get("amount_usd", 0.0) or 0.0)
            except Exception:
                pass
            coord = self.coordinator or _coordinator_instance
            if coord:
                res = coord.agent_client.release_agent_funds(aid, amount_usd)
                self._json(200, res)
            else:
                self._json(500, {"error": "Coordinator non inizializzato"})
            return

        if path == "/api/emergency_stop":
            logger.warning("🚨 EMERGENCY STOP RICHIESTO DA DASHBOARD!")
            db_utils.log_error("EMERGENCY_STOP_TRIGGERED", "Attivato blocco globale dalla dashboard", source="dashboard")
            if self.coordinator:
                res = self.coordinator.agent_client.emergency_stop_all(reason="Blocco di emergenza richiesto da Master Dashboard")
                self._json(200, {"status": "emergency_activated", "details": res})
            else:
                self._json(200, {"status": "emergency_activated"})
            return

        if path == "/api/emergency_resume":
            logger.info("🟢 RIPRESA GLOBALE RICHIESTA DA DASHBOARD!")
            if self.coordinator:
                res = self.coordinator.agent_client.resume_all()
                self._json(200, {"status": "resumed_all", "details": res})
            else:
                self._json(200, {"status": "resumed_all"})
            return

        if path == "/api/reset_stats":
            global _latest_status_cache
            try:
                deleted = db_utils.reset_stats()
                _latest_status_cache = {}
                logger.info("🗑️ Statistiche coordinator resettate dalla dashboard: %s", deleted)
                self._json(200, {"status": "success", "message": "Statistiche azzerate.", "deleted": deleted})
            except Exception as exc:
                logger.error("Errore reset statistiche coordinator: %s", exc)
                self._json(500, {"error": "reset_failed", "message": str(exc)})
            return

        self.send_response(404)
        self.end_headers()

def run_dashboard():
    global _coordinator_instance
    _coordinator_instance = Coordinator()
    MasterDashboardHandler.coordinator = _coordinator_instance

    ports_to_listen = [config.DASHBOARD_PORT]
    if config.DASHBOARD_PORT != 3000:
        ports_to_listen.append(3000)

    servers = []
    for port in ports_to_listen:
        try:
            srv = SafeThreadingHTTPServer((config.DASHBOARD_HOST, port), MasterDashboardHandler)
            print(f"🚀 Master Coordinator Dashboard attiva su http://{config.DASHBOARD_HOST}:{port}", flush=True)
            logger.info("🌐 Master Coordinator Dashboard avviata su http://%s:%s", config.DASHBOARD_HOST, port)
            servers.append(srv)
        except Exception as exc:
            print(f"⚠️ Impossibile avviare dashboard su porta {port}: {exc}", flush=True)

    if not servers:
        raise RuntimeError("Impossibile avviare il server HTTP su nessuna porta.")

    threads = []
    for srv in servers[1:]:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        threads.append(t)

    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        logger.info("Chiusura dashboard...")
    finally:
        for srv in servers:
            try:
                srv.server_close()
            except Exception:
                pass

if __name__ == "__main__":
    run_dashboard()
