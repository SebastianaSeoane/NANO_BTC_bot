from __future__ import annotations
import http.server
import json
import logging
import threading
from typing import Callable

logger = logging.getLogger(__name__)

# ── HTTP handler ──────────────────────────────────────────────────────────────

def _make_handler(get_stats: Callable[[], dict]):
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                body = _HTML.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/stats":
                body = json.dumps(get_stats()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args) -> None:  # silence HTTP logs
            pass

    return _Handler


class DashboardServer:
    """
    Threaded HTTP server that serves the signal diagnostics dashboard.
    Call .start() once; call .update_stats() (thread-safe) periodically.
    """

    def __init__(self, port: int = 8080) -> None:
        self._port = port
        self._stats: dict = {}
        self._lock = threading.Lock()

    def update_stats(self, stats: dict) -> None:
        with self._lock:
            self._stats = stats

    def _get_stats(self) -> dict:
        with self._lock:
            return self._stats

    def get_stats(self) -> dict:
        """Public accessor for stats (used by tests and external callers)."""
        return self._get_stats()

    def start(self) -> None:
        handler = _make_handler(self._get_stats)
        try:
            httpd = http.server.HTTPServer(("", self._port), handler)
        except OSError as exc:
            logger.warning("Dashboard could not bind to port %d: %s", self._port, exc)
            return
        t = threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard")
        t.start()
        logger.info("Dashboard running at http://localhost:%d", self._port)

    def set_startup_result(self, result) -> None:
        """Immediately publish startup result to stats (before first dashboard_task tick)."""
        with self._lock:
            self._stats["startup"] = {
                "source":           result.source,
                "bars_loaded":      result.bars_loaded,
                "init_time_s":      round(result.init_time_s, 2),
                "checkpoint_age_s": round(result.checkpoint_age_s, 1)
                                    if result.checkpoint_age_s is not None else None,
                "warmup_bars_now":  result.bars_loaded,
            }


# ── Embedded HTML ─────────────────────────────────────────────────────────────

_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Signal Diagnostics</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.3/dist/chart.umd.min.js"></script>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { max-width: 100vw; overflow-x: hidden; }
  body { background: #0d1117; color: #e6edf3; font: 12px/1.4 'SF Mono', monospace; }
  h1 { font-size: 14px; font-weight: 600; color: #58a6ff; letter-spacing: .04em; }
  h2 { font-size: 10px; font-weight: 600; color: #8b949e; text-transform: uppercase; letter-spacing: .08em; margin-bottom: 4px; }
  #header { padding: 8px 16px; border-bottom: 1px solid #21262d; display: flex; align-items: center; gap: 16px; flex-wrap: wrap; }
  #status { font-size: 10px; color: #8b949e; margin-left: auto; }
  .cards { display: flex; gap: 8px; flex-wrap: wrap; padding: 8px 16px; }
  .card { background: #161b22; border: 1px solid #21262d; border-radius: 6px; padding: 6px 12px; min-width: 90px; }
  .card .val { font-size: 18px; font-weight: 700; color: #f0f6fc; line-height: 1.1; }
  .card .lbl { font-size: 9px; color: #8b949e; margin-top: 1px; text-transform: uppercase; letter-spacing: .08em; }
  .grid { display: grid; gap: 8px; padding: 0 16px 8px; }
  .grid > * { min-width: 0; }
  .grid-2 { grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); }
  .grid-3 { grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); }
  .grid-5 { grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); }
  .grid-wide { grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); }
  .box { background: #161b22; border: 1px solid #21262d; border-radius: 6px; padding: 8px 10px; min-width: 0; overflow: hidden; }
  .chart-wrap { position: relative; height: 90px; }
  .chart-wrap-sm { position: relative; height: 70px; }
  .chart-wrap-md { position: relative; height: 110px; }
  .table-scroll { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 10px; }
  th { color: #8b949e; text-align: left; padding: 3px 6px; border-bottom: 1px solid #21262d; font-weight: 400; white-space: nowrap; }
  td { padding: 3px 6px; border-bottom: 1px solid #161b22; color: #c9d1d9; }
  tr:hover td { background: #1c2129; }
  .tag { display: inline-block; padding: 1px 5px; border-radius: 3px; font-size: 9px; }
  .tag-accepted { background: #1f6b1f; color: #56d364; }
  .tag-rejected { background: #3b1818; color: #f85149; }
  .tag-squeeze  { background: #1a3555; color: #58a6ff; }
  .shadow-stats { display: flex; gap: 12px; flex-wrap: wrap; }
  .shadow-stat { text-align: center; }
  .shadow-stat .sv { font-size: 15px; font-weight: 700; }
  .shadow-stat .sl { font-size: 9px; color: #8b949e; text-transform: uppercase; }
  .pos { color: #56d364; }
  .neg { color: #f85149; }
  .neu { color: #8b949e; }
  .section-label { font-size: 9px; color: #8b949e; text-transform: uppercase; letter-spacing: .08em; margin-bottom: 4px; margin-top: 6px; }
  .cards-row { display: flex; gap: 12px; flex-wrap: wrap; }
</style>
</head>
<body>
<div id="header">
  <h1>Signal Diagnostics &amp; Shadow Trading</h1>
  <div id="status">Loading…</div>
</div>

<div id="startupPanel" class="cards" style="padding-bottom:0;display:none">
  <div class="card" style="min-width:320px">
    <div class="lbl">Startup</div>
    <div id="startupSource" class="val" style="font-size:13px">—</div>
    <div id="startupDetail" style="font-size:10px;color:#8b949e;margin-top:2px"></div>
  </div>
</div>

<div class="cards" id="cards"></div>

<div class="grid grid-wide" style="padding-top:0">
  <div class="box">
    <h2>Rejection Breakdown</h2>
    <div class="chart-wrap-md"><canvas id="funnelChart"></canvas></div>
  </div>
  <div class="box">
    <h2>Regime Distribution</h2>
    <div class="chart-wrap-md"><canvas id="regimeChart"></canvas></div>
  </div>
</div>

<div class="grid grid-5">
  <div class="box">
    <h2>Long Score</h2>
    <div class="chart-wrap"><canvas id="longScoreChart"></canvas></div>
  </div>
  <div class="box">
    <h2>Short Score</h2>
    <div class="chart-wrap"><canvas id="shortScoreChart"></canvas></div>
  </div>
  <div class="box">
    <h2>Bandwidth %ile</h2>
    <div class="chart-wrap"><canvas id="bwChart"></canvas></div>
  </div>
  <div class="box">
    <h2>Volume %ile</h2>
    <div class="chart-wrap"><canvas id="volChart"></canvas></div>
  </div>
  <div class="box">
    <h2>Buy Aggression</h2>
    <div class="chart-wrap"><canvas id="aggChart"></canvas></div>
  </div>
</div>

<div class="grid" style="grid-template-columns:1fr 1fr">
  <div class="box" id="paperSection">
    <h2>Paper Trading</h2>
    <div class="section-label">Contract</div>
    <div id="instrumentCards" class="cards-row" style="margin-bottom:6px"></div>
    <div id="paperCards" class="shadow-stats" style="margin-bottom:6px"></div>
    <div id="positionBox" style="display:none;background:#0d1117;border:1px solid #21262d;border-radius:4px;padding:6px 10px;margin-bottom:6px">
      <div style="font-size:9px;color:#8b949e;text-transform:uppercase;letter-spacing:.08em;margin-bottom:4px">Open Position</div>
      <div id="positionDetail" style="display:flex;flex-wrap:wrap;gap:8px"></div>
    </div>
    <div id="perfBox" style="display:none">
      <div style="font-size:9px;color:#8b949e;text-transform:uppercase;letter-spacing:.08em;margin-bottom:4px">Closed Trades</div>
      <div id="perfDetail" class="shadow-stats"></div>
    </div>
  </div>
  <div class="box">
    <h2>Shadow P&amp;L Curve (USDC)</h2>
    <div id="shadowSummary" class="shadow-stats" style="margin-bottom:4px"></div>
    <div class="chart-wrap-sm"><canvas id="pnlChart"></canvas></div>
  </div>
</div>

<div class="grid" style="grid-template-columns:1fr;padding-bottom:8px">
  <div class="box">
    <h2>Strategy Performance</h2>
    <div id="strategy-perf"><span class="dim" style="color:#8b949e">No trades yet</span></div>
  </div>
</div>

<div class="grid" style="grid-template-columns:1fr;padding-bottom:8px">
  <div class="box">
    <h2>Trade Analytics (Paper)</h2>
    <div class="table-scroll">
    <table id="tradeTable">
      <thead>
        <tr>
          <th>Time (EDT)</th><th>Dir</th><th>Regime</th>
          <th>Score</th><th>BW%</th><th>Vol%</th><th>OFI</th>
          <th>Entry</th><th>Exit</th><th>Exit Reason</th>
          <th>P&amp;L</th><th>R Multiple</th><th>Duration</th><th>Strategy</th>
        </tr>
      </thead>
      <tbody id="tradeTableBody"></tbody>
    </table>
    </div>
    <div id="tradeEmpty" style="color:#8b949e;font-size:11px;padding:6px 0;display:none">No completed trades yet.</div>
  </div>
</div>

<div class="grid" style="grid-template-columns:1fr;padding-bottom:8px">
  <div class="box">
    <h2>Recent Evaluations</h2>
    <div class="table-scroll">
    <table>
      <thead>
        <tr>
          <th>Time</th><th>Regime</th><th>Squeeze</th>
          <th>Long</th><th>Short</th><th>Direction</th><th>Stage</th><th>Reason</th>
        </tr>
      </thead>
      <tbody id="evalTable"></tbody>
    </table>
    </div>
  </div>
</div>

<script>
const BINS = 20;
const BIN_LABELS = Array.from({length: BINS}, (_, i) => (i * 5).toString());

function mkBar(id, label, color) {
  return new Chart(document.getElementById(id), {
    type: 'bar',
    data: { labels: BIN_LABELS, datasets: [{ label, data: new Array(BINS).fill(0),
      backgroundColor: color, borderRadius: 2, borderSkipped: false }] },
    options: {
      animation: false, responsive: true, maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        x: { grid: { color: '#21262d' }, ticks: { color: '#8b949e', font: { size: 9 }, maxTicksLimit: 10 } },
        y: { grid: { color: '#21262d' }, ticks: { color: '#8b949e', font: { size: 9 } }, beginAtZero: true }
      }
    }
  });
}

function mkHBar(id, labels, color) {
  return new Chart(document.getElementById(id), {
    type: 'bar',
    data: { labels, datasets: [{ data: new Array(labels.length).fill(0),
      backgroundColor: color, borderRadius: 2, borderSkipped: false }] },
    options: {
      animation: false, responsive: true, maintainAspectRatio: false, indexAxis: 'y',
      plugins: { legend: { display: false } },
      scales: {
        x: { grid: { color: '#21262d' }, ticks: { color: '#8b949e', font: { size: 9 } }, beginAtZero: true },
        y: { grid: { color: '#21262d' }, ticks: { color: '#8b949e', font: { size: 9 } } }
      }
    }
  });
}

function mkPie(id, labels) {
  return new Chart(document.getElementById(id), {
    type: 'doughnut',
    data: { labels, datasets: [{ data: new Array(labels.length).fill(0),
      backgroundColor: ['#388bfd','#3fb950','#f85149'] }] },
    options: {
      animation: false, responsive: true, maintainAspectRatio: false,
      plugins: { legend: { position: 'right', labels: { color: '#8b949e', font: { size: 10 }, boxWidth: 12 } } }
    }
  });
}

function mkLine(id) {
  return new Chart(document.getElementById(id), {
    type: 'line',
    data: { labels: ['0'], datasets: [{
      label: 'Cumulative P&L',
      data: [0], borderColor: '#3fb950', backgroundColor: 'rgba(63,185,80,.12)',
      fill: true, tension: 0.3, pointRadius: 0, borderWidth: 2
    }] },
    options: {
      animation: false, responsive: true, maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        x: { display: false },
        y: { grid: { color: '#21262d' }, ticks: { color: '#8b949e', font: { size: 9 } } }
      }
    }
  });
}

const FUNNEL_LABELS = [
  'stale_data','open_position','cooldown','no_squeeze',
  'spread','depth','volume_pct','queue_imbalance','score','conditions','accepted'
];
const FUNNEL_COLORS = FUNNEL_LABELS.map(s => s === 'accepted' ? '#3fb950' : '#388bfd88');

const funnelChart   = mkHBar('funnelChart', FUNNEL_LABELS, FUNNEL_COLORS);
const regimeChart   = mkPie('regimeChart', ['A','B','C']);
const longScoreChart  = mkBar('longScoreChart', 'Count', '#388bfd66');
const shortScoreChart = mkBar('shortScoreChart', 'Count', '#f8514966');
const bwChart       = mkBar('bwChart', 'Count', '#d2a8ff66');
const volChart      = mkBar('volChart', 'Count', '#79c0ff66');
const aggChart      = mkBar('aggChart', 'Count', '#ffa65766');
const pnlChart      = mkLine('pnlChart');

function setBar(chart, data) {
  chart.data.datasets[0].data = data;
  chart.update('none');
}

function fmt(n) { return n == null ? '—' : n.toLocaleString(); }
function fmtPnl(n) {
  if (n == null) return '—';
  const cls = n > 0 ? 'pos' : n < 0 ? 'neg' : 'neu';
  return `<span class="${cls}">${n >= 0 ? '+' : ''}${n.toFixed(2)}</span>`;
}

async function refresh() {
  let d;
  try { d = await (await fetch('/api/stats')).json(); } catch { return; }

  const uptime = d.uptime_s || 0;
  const hh = String(Math.floor(uptime/3600)).padStart(2,'0');
  const mm = String(Math.floor((uptime%3600)/60)).padStart(2,'0');
  const ss = String(uptime%60).padStart(2,'0');
  document.getElementById('status').textContent =
    `Uptime ${hh}:${mm}:${ss}  ·  Updated ${new Date().toLocaleTimeString()}`;

  // Stat cards
  const acc = d.filter_counts?.accepted || 0;
  const rate = d.total_evals > 0 ? (acc / d.total_evals * 100).toFixed(2) : '0.00';
  const ss2 = d.shadow_stats;
  document.getElementById('cards').innerHTML = `
    <div class="card"><div class="val">${fmt(d.total_evals)}</div><div class="lbl">Evaluations</div></div>
    <div class="card"><div class="val" style="color:#3fb950">${fmt(acc)}</div><div class="lbl">Signals</div></div>
    <div class="card"><div class="val">${rate}%</div><div class="lbl">Signal Rate</div></div>
    <div class="card"><div class="val" style="color:#d2a8ff">${d.filter_counts?.no_squeeze||0}</div><div class="lbl">No Squeeze</div></div>
    <div class="card"><div class="val" style="color:#f85149">${d.filter_counts?.score||0}</div><div class="lbl">Score Fail</div></div>
    <div class="card"><div class="val" style="color:#ffa657">${d.filter_counts?.conditions||0}</div><div class="lbl">Cond. Fail</div></div>
    ${ss2?.total ? `<div class="card"><div class="val">${ss2.total}</div><div class="lbl">Shadow Trades</div></div>` : ''}
    ${ss2?.win_rate != null ? `<div class="card"><div class="val ${ss2.win_rate>=50?'pos':'neg'}">${ss2.win_rate}%</div><div class="lbl">Shadow Win%</div></div>` : ''}
    ${ss2?.total_pnl != null ? `<div class="card"><div class="val ${ss2.total_pnl>=0?'pos':'neg'}">${ss2.total_pnl>=0?'+':''}${ss2.total_pnl}</div><div class="lbl">Shadow P&L</div></div>` : ''}
  `;

  // Funnel
  const fv = d.funnel_values || new Array(FUNNEL_LABELS.length).fill(0);
  funnelChart.data.datasets[0].data = fv;
  funnelChart.update('none');

  // Regime
  const rc = d.regime_counts || {};
  regimeChart.data.datasets[0].data = ['A','B','C'].map(k => rc[k]||0);
  regimeChart.update('none');

  // Score / feature histograms
  setBar(longScoreChart,  d.score_long  || new Array(BINS).fill(0));
  setBar(shortScoreChart, d.score_short || new Array(BINS).fill(0));
  setBar(bwChart,  d.bw_hist  || new Array(BINS).fill(0));
  setBar(volChart, d.vol_hist || new Array(BINS).fill(0));
  setBar(aggChart, d.agg_hist || new Array(BINS).fill(0));

  // Shadow P&L
  const curve = d.pnl_curve || [0];
  pnlChart.data.labels   = curve.map((_, i) => i.toString());
  pnlChart.data.datasets[0].data = curve;
  pnlChart.data.datasets[0].borderColor = curve[curve.length-1] >= 0 ? '#3fb950' : '#f85149';
  pnlChart.data.datasets[0].backgroundColor = curve[curve.length-1] >= 0
    ? 'rgba(63,185,80,.12)' : 'rgba(248,81,73,.12)';
  pnlChart.update('none');

  // Shadow summary
  if (ss2?.total) {
    document.getElementById('shadowSummary').innerHTML = `
      <div class="shadow-stat"><div class="sv">${ss2.total}</div><div class="sl">Closed</div></div>
      <div class="shadow-stat"><div class="sv ${ss2.win_rate>=50?'pos':'neg'}">${ss2.win_rate}%</div><div class="sl">Win Rate</div></div>
      <div class="shadow-stat"><div class="sv">${ss2.profit_factor}</div><div class="sl">PF</div></div>
      <div class="shadow-stat"><div class="sv ${ss2.total_pnl>=0?'pos':'neg'}">${ss2.total_pnl>=0?'+':''}${ss2.total_pnl}</div><div class="sl">Total P&L</div></div>
      <div class="shadow-stat"><div class="sv ${ss2.avg_pnl>=0?'pos':'neg'}">${ss2.avg_pnl>=0?'+':''}${ss2.avg_pnl}</div><div class="sl">Avg P&L</div></div>
      <div class="shadow-stat"><div class="sv ${ss2.open>0?'pos':'neu'}">${ss2.open}</div><div class="sl">Open</div></div>
    `;
  }

  // Startup panel
  const su = d.startup;
  if (su) {
    const panel = document.getElementById('startupPanel');
    panel.style.display = '';
    const src = su.source;
    const srcEl = document.getElementById('startupSource');
    if (src === 'checkpoint') {
      srcEl.textContent = '✓ Checkpoint  (' + (su.checkpoint_age_s != null ? su.checkpoint_age_s.toFixed(0) + 's ago' : '') + ')';
      srcEl.style.color = '#56d364';
    } else if (src === 'preload') {
      srcEl.textContent = '✓ Preload  (' + su.bars_loaded + ' bars)';
      srcEl.style.color = '#58a6ff';
    } else {
      const need = 21, have = su.warmup_bars_now || 0;
      if (have >= need) {
        srcEl.textContent = '✓ Live warmup  (' + have + ' bars)';
        srcEl.style.color = '#56d364';
      } else {
        const eta = have > 0 ? Math.round((need - have) * 3) : '?';
        srcEl.textContent = '◌ Live warmup  ' + have + '/21 bars  (~' + eta + ' min)';
        srcEl.style.color = '#d29922';
      }
    }
    document.getElementById('startupDetail').textContent =
      'Init: ' + su.init_time_s + 's';
  }

  // ── Instrument info ───────────────────────────────────────────────────────
  const inst = d.instrument;
  if (inst) {
    const daysColor = inst.days_to_expiry <= 2 ? '#f85149' : inst.days_to_expiry <= 7 ? '#ffa657' : '#8b949e';
    const rollBadge = inst.needs_rollover
      ? '<span style="color:#f85149;font-weight:bold"> ROLLOVER REQUIRED</span>'
      : inst.is_near_expiry
      ? '<span style="color:#ffa657"> NEAR EXPIRY</span>'
      : '';
    const instEl = document.getElementById('instrumentCards');
    if (instEl) {
      instEl.innerHTML = `
        <div class="shadow-stat"><div class="sv" style="color:#58a6ff">${inst.symbol}</div><div class="sl">Contract${rollBadge}</div></div>
        <div class="shadow-stat"><div class="sv">${inst.expiry || '—'}</div><div class="sl">Expiry</div></div>
        <div class="shadow-stat"><div class="sv" style="color:${daysColor}">${inst.days_to_expiry}</div><div class="sl">Days Left</div></div>
        <div class="shadow-stat"><div class="sv">$${inst.tick_size.toFixed(2)}</div><div class="sl">Tick Size</div></div>
        <div class="shadow-stat"><div class="sv">${inst.contract_size} BTC</div><div class="sl">Contract</div></div>
        <div class="shadow-stat"><div class="sv">$${inst.tick_value.toFixed(2)}</div><div class="sl">Tick Value</div></div>
        <div class="shadow-stat"><div class="sv">${inst.settlement}</div><div class="sl">Settlement</div></div>
        <div class="shadow-stat"><div class="sv">${inst.has_funding ? 'Yes' : 'No'}</div><div class="sl">Funding</div></div>
        <div class="shadow-stat"><div class="sv">${inst.exchange}</div><div class="sl">Exchange</div></div>
      `;
    }
  }

  // ── Paper trading ────────────────────────────────────────────────────────
  const p = d.paper;
  if (p) {
    const pnlCls = p.daily_pnl >= 0 ? 'pos' : 'neg';
    const haltBadge = p.halt ? '<span style="color:#f85149"> HALTED</span>' : '';
    const btcPrice = p.mark_price > 0
      ? '$' + p.mark_price.toLocaleString('en-US', {minimumFractionDigits:2, maximumFractionDigits:2})
      : '—';
    document.getElementById('paperCards').innerHTML = `
      <div class="shadow-stat"><div class="sv">${p.balance.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2})}</div><div class="sl">Balance (USDC)</div></div>
      <div class="shadow-stat"><div class="sv ${pnlCls}">${p.daily_pnl>=0?'+':''}${p.daily_pnl.toFixed(2)}</div><div class="sl">Daily P&L</div></div>
      <div class="shadow-stat"><div class="sv ${p.daily_drawdown_pct>0?'neg':'neu'}">${p.daily_drawdown_pct.toFixed(2)}%</div><div class="sl">Daily DD</div></div>
      <div class="shadow-stat"><div class="sv ${p.consecutive_losses>0?'neg':'neu'}">${p.consecutive_losses}</div><div class="sl">Consec. Losses</div></div>
      <div class="shadow-stat"><div class="sv" style="color:#58a6ff">${btcPrice}</div><div class="sl">BTC Price</div></div>
      ${haltBadge}
    `;
    const pb = document.getElementById('positionBox');
    if (p.position) {
      pb.style.display = 'block';
      const pos = p.position;
      const upnlCls = pos.upnl >= 0 ? 'pos' : 'neg';
      const dirColor = pos.direction === 'long' ? '#3fb950' : '#f85149';
      const liqCell = '';  // BIT has no real-time liquidation price API
      document.getElementById('positionDetail').innerHTML = `
        <div><div class="shadow-stat"><div class="sv" style="color:${dirColor}">${pos.direction.toUpperCase()}</div><div class="sl">Direction</div></div></div>
        <div><div class="shadow-stat"><div class="sv">${pos.contracts}</div><div class="sl">Contracts</div></div></div>
        <div><div class="shadow-stat"><div class="sv">${pos.entry.toLocaleString()}</div><div class="sl">Entry</div></div></div>
        <div><div class="shadow-stat"><div class="sv">${pos.mark.toLocaleString()}</div><div class="sl">Mark</div></div></div>
        <div><div class="shadow-stat"><div class="sv ${upnlCls}">${pos.upnl>=0?'+':''}${pos.upnl.toFixed(4)}</div><div class="sl">Unreal. P&L</div></div></div>
        <div><div class="shadow-stat"><div class="sv" style="color:#f85149">${pos.stop.toLocaleString()}</div><div class="sl">Stop</div></div></div>
        <div><div class="shadow-stat"><div class="sv" style="color:#ffa657">${pos.tp1.toLocaleString()}</div><div class="sl">TP1</div></div></div>
        <div><div class="shadow-stat"><div class="sv" style="color:#3fb950">${pos.tp2.toLocaleString()}</div><div class="sl">TP2</div></div></div>
        ${liqCell}
        <div><div class="shadow-stat"><div class="sv" style="color:#8b949e">${pos.fsm}</div><div class="sl">State</div></div></div>
      `;
    } else {
      pb.style.display = 'none';
    }
  }
  const pf = d.perf;
  const perfBox = document.getElementById('perfBox');
  if (pf && pf.total_trades > 0) {
    perfBox.style.display = 'block';
    const n2 = v => v == null ? '—' : v.toFixed(2);
    const n1 = v => v == null ? '—' : v.toFixed(1);
    const pnlFmt = v => v == null ? '—' : (v >= 0 ? '+' : '') + v.toFixed(2);
    const pfCls = (pf.total_pnl ?? 0) >= 0 ? 'pos' : 'neg';
    const wrCls = (pf.win_rate ?? 0) >= 50 ? 'pos' : 'neg';
    document.getElementById('perfDetail').innerHTML = `
      <div class="shadow-stat"><div class="sv">${pf.total_trades}</div><div class="sl">Trades</div></div>
      <div class="shadow-stat"><div class="sv ${wrCls}">${n1(pf.win_rate)}%</div><div class="sl">Win Rate</div></div>
      <div class="shadow-stat"><div class="sv">${n2(pf.profit_factor)}</div><div class="sl">Profit Factor</div></div>
      <div class="shadow-stat"><div class="sv ${pfCls}">${pnlFmt(pf.total_pnl)}</div><div class="sl">Total P&L</div></div>
      <div class="shadow-stat"><div class="sv ${pfCls}">${pnlFmt(pf.avg_pnl)}</div><div class="sl">Avg P&L</div></div>
    `;
  } else {
    perfBox.style.display = 'none';
  }

  // Strategy performance breakdown
  const perStrat = d.per_strategy || {};
  const stratIds = Object.keys(perStrat);
  if (stratIds.length === 0) {
    document.getElementById('strategy-perf').innerHTML = '<span style="color:#8b949e">No trades yet</span>';
  } else {
    const rows = stratIds.map(sid => {
      const s = perStrat[sid];
      const label = sid === 'compression_breakout' ? 'Compression' : sid === 'trend_continuation' ? 'Trend' : sid;
      const wr  = s.win_rate != null ? s.win_rate.toFixed(1) + '%' : '—';
      const pnl = s.total_pnl != null ? (s.total_pnl >= 0 ? '+' : '') + s.total_pnl.toFixed(2) : '—';
      const pf  = s.profit_factor != null ? s.profit_factor.toFixed(2) : '—';
      return `<tr><td>${label}</td><td>${s.total_trades}</td><td class="${s.total_pnl>=0?'pos':'neg'}">${pnl}</td><td>${wr}</td><td>${pf}</td></tr>`;
    }).join('');
    document.getElementById('strategy-perf').innerHTML =
      `<table style="width:100%;font-size:0.85em"><thead><tr>
        <th>Strategy</th><th>Trades</th><th>PnL</th><th>Win%</th><th>PF</th>
      </tr></thead><tbody>${rows}</tbody></table>`;
  }

  // Trade analytics table
  const trades = d.trades || [];
  const tradeEmpty = document.getElementById('tradeEmpty');
  const tradeBody  = document.getElementById('tradeTableBody');
  document.getElementById('tradeTable').style.display = trades.length ? '' : 'none';
  tradeEmpty.style.display = trades.length ? 'none' : '';
  if (trades.length) {
    const _EXIT_COLORS = { 'TP2': '#3fb950', 'BE Stop': '#ffa657', 'Stop': '#f85149', 'Trail Stop': '#ffa657' };
    tradeBody.innerHTML = trades.map(t => {
      const dt = new Date(t.ts * 1000);
      const timeStr = dt.toLocaleTimeString('en-US', {hour:'2-digit', minute:'2-digit', timeZone:'America/New_York'});
      const dateStr = dt.toLocaleDateString('en-US', {month:'short', day:'numeric', timeZone:'America/New_York'});
      const dirColor = t.direction === 'long' ? '#3fb950' : '#f85149';
      const pnlCls   = t.pnl >= 0 ? 'pos' : 'neg';
      const rCls     = t.r_multiple >= 0 ? 'pos' : 'neg';
      const exitColor = _EXIT_COLORS[t.exit_reason] || '#8b949e';
      const ofiSign  = t.ofi >= 0 ? '+' : '';
      const stratLabel = t.strategy_id === 'compression_breakout' ? 'CB'
                       : t.strategy_id === 'trend_continuation'   ? 'TC'
                       : t.strategy_id || '—';
      return `<tr>
        <td style="white-space:nowrap">${dateStr} ${timeStr}</td>
        <td style="color:${dirColor};font-weight:600">${t.direction.toUpperCase()}</td>
        <td>${t.regime || '—'}</td>
        <td>${t.entry_score.toFixed(1)}</td>
        <td>${t.bandwidth_pct.toFixed(1)}%</td>
        <td>${t.volume_pct.toFixed(1)}%</td>
        <td>${ofiSign}${t.ofi.toFixed(3)}</td>
        <td>${t.entry.toLocaleString()}</td>
        <td>${t.exit.toLocaleString()}</td>
        <td style="color:${exitColor};font-weight:600">${t.exit_reason}</td>
        <td class="${pnlCls}">${t.pnl >= 0 ? '+' : ''}${t.pnl.toFixed(4)}</td>
        <td class="${rCls}" style="font-weight:600">${t.r_multiple >= 0 ? '+' : ''}${t.r_multiple.toFixed(2)}R</td>
        <td>${t.duration_min}min</td>
        <td style="color:#8b949e;font-weight:600">${stratLabel}</td>
      </tr>`;
    }).join('');
  }

  // Recent evals table
  const rows = (d.recent_evals || []).map(e => {
    const accepted = e.stage === 'accepted';
    const ts = new Date(e.ts * 1000).toLocaleTimeString();
    const sqz = e.squeeze ? '<span class="tag tag-squeeze">SQZ</span>' : '—';
    const stg = accepted
      ? '<span class="tag tag-accepted">accepted</span>'
      : `<span class="tag tag-rejected">${e.stage}</span>`;
    return `<tr>
      <td>${ts}</td>
      <td>${e.regime||'?'}</td>
      <td>${sqz}</td>
      <td>${e.long_score}</td>
      <td>${e.short_score}</td>
      <td>${e.direction || '—'}</td>
      <td>${stg}</td>
      <td style="color:#6e7681;max-width:260px;overflow:hidden;white-space:nowrap">${e.reason||''}</td>
    </tr>`;
  }).join('');
  document.getElementById('evalTable').innerHTML = rows || '<tr><td colspan="8" style="color:#8b949e;text-align:center;padding:16px">No evaluations yet — waiting for warm-up (21 three-minute bars)</td></tr>';
}

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>"""
