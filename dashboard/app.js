'use strict';
/* Strata dashboard — live wiring. Polls the local backend only
   (/api/*); never talks to the engine directly (no CORS there). */

const $ = (id) => document.getElementById(id);

/* ---------- formatters ---------- */
const fmtInt = (n) => (n == null ? '—' : Number(n).toLocaleString('en-US'));
const fmtTok = (n) => {
  if (n == null) return '—';
  if (n >= 1e9) return (n / 1e9).toFixed(2) + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1) + 'K';
  return String(n);
};
const fmtDur = (s) => {
  if (s == null || !isFinite(s)) return '—';
  s = Math.max(0, Math.round(s));
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600),
        m = Math.floor((s % 3600) / 60);
  if (d > 0) return d + 'd ' + h + 'h';
  if (h > 0) return h + 'h ' + m + 'm';
  if (m > 0) return m + 'm ' + (s % 60) + 's';
  return s + 's';
};
const fmtClock = (ts) =>
  ts == null ? '—' : new Date(ts * 1000).toLocaleTimeString('en-GB', { hour12: false });
const fmtBytes = (b) => {
  if (b == null) return '—';
  const g = b / 1073741824;
  return g >= 1 ? g.toFixed(1) + ' GiB' : (b / 1048576).toFixed(0) + ' MiB';
};
const esc = (s) =>
  String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const nowS = () => Date.now() / 1000;
let lastNet = null;   // {t, rx, tx} for NIC rate deltas
let hist = [];        // /api/history points
const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
const dpr = window.devicePixelRatio || 1;

/* ---------- live request chip (header, mockup design) ---------- */
function renderLiveChip(l) {
  const dot = $('liveDot'), ph = $('livePhase'), bar = $('liveBar');
  const busy = l && l.phase != null && l.state !== 'idle';
  if (!busy) {
    dot.className = 'dot idle';
    ph.textContent = 'idle — no in-flight request';
    bar.style.width = '0%';
    return;
  }
  dot.className = 'dot';
  let p = 0;
  if (l.phase === 'reading the prompt')
    p = l.prompt_total ? ((l.prompt_read || 0) / l.prompt_total) * 100 : 0;
  else if (l.phase === 'answering')
    p = l.max_tokens ? (l.generated / l.max_tokens) * 100 : 0;
  else p = 100;
  bar.style.width = Math.max(0, Math.min(100, p)) + '%';
  ph.textContent = l.phase + (l.queued ? ' · ' + l.queued + ' queued' : '');
}

/* ---------- KPI strip (mockup design, real data) ---------- */
const fmtF = (v, d) => Number(v).toFixed(d);
const fmtM = (v) => (v >= 10 ? v.toFixed(1) : v.toFixed(2));
let lastTotals = { prompt: 0, output: 0 };

function spark(cvId, arr, color) {
  const cv = $(cvId); if (!cv) return;
  const r = cv.getBoundingClientRect(); if (r.width < 4) return;
  const dpr = window.devicePixelRatio || 1;
  cv.width = Math.round(r.width * dpr); cv.height = Math.round(r.height * dpr);
  const c = cv.getContext('2d'); c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.clearRect(0, 0, r.width, r.height);
  if (!arr || arr.length < 2) return;
  const mn = Math.min(...arr), mx = Math.max(...arr), span = (mx - mn) || 1;
  c.beginPath();
  arr.forEach((v, i) => {
    const x = r.width * i / (arr.length - 1), y = r.height - 3 - (r.height - 8) * ((v - mn) / span);
    i ? c.lineTo(x, y) : c.moveTo(x, y);
  });
  c.strokeStyle = color; c.lineWidth = 1.2; c.globalAlpha = 0.85; c.stroke(); c.globalAlpha = 1;
}

function updateTokMean() {
  const series = hist.map((p) => p.tok_s).filter((v) => v != null);
  $('kTokMean').textContent = series.length
    ? fmtF(series.reduce((a, b) => a + b, 0) / series.length, 1) : '—';
  spark('sparkTok', series, 'rgba(53,230,255,0.8)');
}

function renderCost() {
  const promptUsd = lastTotals.prompt / 1e6 * rates.prompt;
  const outUsd = lastTotals.output / 1e6 * rates.output;
  const total = promptUsd + outUsd;
  setVal('costBig', '$' + fmtF(total, 2));
  setVal('costPromptTok', fmtM(lastTotals.prompt / 1e6) + 'M tok');
  setVal('costPromptUsd', '$' + fmtF(promptUsd, 2));
  setVal('costOutTok', fmtM(lastTotals.output / 1e6) + 'M tok');
  setVal('costOutUsd', '$' + fmtF(outUsd, 2));
  setVal('costRates', '$' + fmtF(rates.prompt, 2) + ' / $' + fmtF(rates.output, 2));
  setVal('kCost', '$' + fmtF(total, 2));
}

function renderKpis(j) {
  const l = j.live || {}, t = j.totals || {}, rq = (j.requests || []).slice(0, 12);
  // throughput — current decode speed (engine live block)
  $('kTok').textContent = l.tok_s != null ? fmtF(l.tok_s, 0) : '—';
  updateTokMean();
  // ttft — first engine token of the newest completed request
  const ttfts = rq.map((r) => r.first_engine_token_s).filter((v) => v != null);
  $('kTtft').textContent = ttfts.length ? fmtF(ttfts[0], 2) : '—';
  spark('sparkTtft', ttfts, 'rgba(255,200,87,0.8)');
  // expert hit — decode-cache hit rate, mean over recent requests
  const hits = rq.map((r) => r.hit_rate).filter((v) => v != null);
  $('kHit').textContent = hits.length
    ? fmtF(hits.reduce((a, b) => a + b, 0) / hits.length * 100, 1) : '—';
  spark('sparkHit', hits, 'rgba(61,255,169,0.8)');
  // pcie rx — measured MB/s from the engine hardware sample
  const rx = (j.gpu || {}).gpu_pcie_rx_mb;
  $('kPcie').textContent = rx != null ? fmtF(rx, 1) : '—';
  // queue
  $('kQueue').textContent = l.queued != null ? l.queued : '—';
  // tokens served since launch (engine totals; collector keeps the all-time view)
  lastTotals = { prompt: t.prompt_tokens || 0, output: t.output_tokens || 0 };
  $('kTokens').textContent = t.requests != null
    ? fmtM((lastTotals.prompt + lastTotals.output) / 1e6) + 'M' : '—';
  $('kPrompt').textContent = fmtM(lastTotals.prompt / 1e6) + 'M';
  $('kOut').textContent = fmtM(lastTotals.output / 1e6) + 'M';
  renderCost();
}

/* ---------- status + this-launch totals ---------- */
async function pollStatus() {
  try {
    const r = await fetch('/api/status');
    const j = await r.json();
    if (!r.ok || !j.ok) throw new Error(j.error || ('HTTP ' + r.status));

    $('statusDot').className = 'dot';
    $('statusText').textContent =
      j.health && j.health.loaded ? 'loaded' : (j.health && j.health.status) || 'up';
    const e = j.engine || {}, l = j.live || {}, t = j.totals || {};
    $('chipModel').textContent = e.model || '—';
    $('chipCtx').textContent = e.max_context != null ? fmtInt(e.max_context) : '—';
    $('chipVersion').textContent = e.version != null ? 'v' + e.version : '—';
    $('uptime').textContent = t.since ? fmtDur(nowS() - t.since) : '—';
    renderLiveChip(l);
    renderKpis(j);
    renderHero(j);
    renderCache(j);

    $('launchSince').textContent = t.since ? 'since ' + fmtClock(t.since) : '';
    $('tPrompt').textContent = fmtTok(t.prompt_tokens);
    $('lRequests').textContent = fmtInt(t.requests);
    $('lReused').textContent = fmtTok(t.reused);
    $('lOutput').textContent = fmtTok(t.output_tokens);
    $('lDrafts').textContent =
      `${fmtTok(t.drafts_accepted)} / ${fmtTok(t.drafts_offered)}`;
    $('lSpan').textContent = t.since ? fmtDur(nowS() - t.since) : '—';

    renderStream(j.requests || []);
    checkPressure(j);
  } catch (err) {
    $('statusDot').className = 'dot err';
    $('statusText').textContent = 'OFFLINE';
  }
}

/* ---------- pressure warning (#19) ---------- */
/* Fires on resource FLOORS, not utilisation. GPU at 95% while decoding is the
   machine working, not under pressure — warning on util would cry wolf. The
   engine pre-allocates VRAM, so vram_free_mib rests around ~700 MiB; the floor
   catches genuine starvation, not the normal steady state. */
const PRESS = {
  vramFloorMiB: 256,   // engine.vram_free_mib below this = VRAM pressure
  ramFloorPct: 3,      // system RAM available % below this = memory pressure
  queueHoldS: 10,      // live.queued > 0 continuously this long = compute pressure
  active: false,       // a floor is breached right now
  dismissed: false,    // acknowledged; re-arms once all floors clear
  queueSince: null,    // nowS() when the queue first went non-zero
  clearSince: null,    // nowS() when all-clear began (modal lingers 3 s past it)
};
window.__pressure = PRESS;   // test hook: raise a floor to exercise the overlay

function pressureReasons(j) {
  const eng = j.engine || {}, live = j.live || {}, gpu = j.gpu || {};
  const out = [];
  const free = eng.vram_free_mib;
  if (typeof free === 'number' && free < PRESS.vramFloorMiB)
    out.push('VRAM free ' + Math.round(free) + ' MiB — below the ' +
             PRESS.vramFloorMiB + ' MiB floor');
  if (gpu.ram_total) {
    const avail = (gpu.ram_total - gpu.ram_used) / gpu.ram_total * 100;
    if (avail < PRESS.ramFloorPct)
      out.push('System RAM available ' + avail.toFixed(1) + '% — below the ' +
               PRESS.ramFloorPct + '% floor');
  }
  if ((live.queued || 0) > 0) {
    if (PRESS.queueSince === null) PRESS.queueSince = nowS();
    const held = nowS() - PRESS.queueSince;
    if (held >= PRESS.queueHoldS)
      out.push('Queue ' + live.queued + ' — sustained ' + Math.round(held) + ' s');
  } else {
    PRESS.queueSince = null;
  }
  return out;
}
function checkPressure(j) {
  const modal = $('pressureModal');
  if (!modal) return;
  const reasons = pressureReasons(j);
  if (reasons.length) {
    PRESS.clearSince = null;
    if (!PRESS.active) { PRESS.active = true; PRESS.dismissed = false; }
    $('pressureReasons').innerHTML = reasons.map(r => '<li>' + r + '</li>').join('');
    if (!PRESS.dismissed) modal.hidden = false;
  } else if (PRESS.active) {
    if (PRESS.clearSince === null) PRESS.clearSince = nowS();
    else if (nowS() - PRESS.clearSince >= 3) {
      PRESS.active = false; PRESS.dismissed = false; PRESS.queueSince = null;
      modal.hidden = true;
    }
  }
}
function dismissPressure() {
  PRESS.dismissed = true;
  $('pressureModal').hidden = true;
}
$('pressureAck').addEventListener('click', dismissPressure);
$('pressureModal').addEventListener('click', (e) => {
  if (e.target === $('pressureModal')) dismissPressure();
});

/* ---------- Phase B: expert routing field + memory hierarchy ---------- */
/* The field is a routing-pressure PROXY. The engine exposes no per-expert or
   per-layer activation stream, so the cell grid is laid out from real engine
   config (one cell per expert; resident cells = expert_slots) and animated by
   measured throughput and hit-rate. Nothing drawn here is a measured
   activation — see the "routing-pressure proxy" label in the panel header. */
const FIELD = (() => {
  const COLS = 128, ROWS = 80, N = COLS * ROWS;   // 10,240 cells — one per engine expert
  const RM = matchMedia('(prefers-reduced-motion: reduce)').matches;
  let cv = null, c = null, w = 0, h = 0, statics = null, builtSlots = 0;
  let grid = new Uint8Array(N);
  let residentArr = [], nonResidentArr = [];
  let pulses = [], spawnAcc = 0, last = 0;
  const S = { hit: 0.9, tokS: 0 };

  function buildResident(count) {
    grid = new Uint8Array(N);
    let placed = 0, guard = 0;
    const centers = [];
    for (let i = 0; i < 16; i++) centers.push([Math.random() * COLS, Math.random() * ROWS]);
    while (placed < count && guard < N * 6) {
      guard++;
      const ctr = centers[(Math.random() * centers.length) | 0];
      let x = ctr[0] | 0, y = ctr[1] | 0;
      for (let s = 0; s < 50 && placed < count; s++) {
        const idx = y * COLS + x;
        if (!grid[idx]) { grid[idx] = 1; placed++; }
        x = clamp(x + ((Math.random() * 3) | 0) - 1, 0, COLS - 1);
        y = clamp(y + ((Math.random() * 3) | 0) - 1, 0, ROWS - 1);
      }
    }
    residentArr = []; nonResidentArr = [];
    for (let i = 0; i < N; i++) (grid[i] ? residentArr : nonResidentArr).push(i);
  }

  function drawStatics() {
    statics = document.createElement('canvas');
    statics.width = Math.max(1, Math.round(w * dpr));
    statics.height = Math.max(1, Math.round(h * dpr));
    const sc = statics.getContext('2d');
    sc.setTransform(dpr, 0, 0, dpr, 0, 0);
    const cw = w / COLS, ch = h / ROWS, pad = Math.min(cw, ch) * 0.22, s = Math.min(cw, ch) - pad;
    for (let i = 0; i < N; i++) {
      const x = (i % COLS) * cw + pad / 2, y = ((i / COLS) | 0) * ch + pad / 2;
      sc.fillStyle = grid[i] ? 'rgba(53,230,255,0.34)' : 'rgba(30,44,72,0.65)';
      sc.fillRect(x, y, s, s);
    }
  }

  function resize() {
    if (!cv) return;
    const r = cv.parentElement.getBoundingClientRect();
    w = Math.max(4, Math.floor(r.width));
    h = Math.max(4, Math.floor(r.height));
    cv.width = Math.max(1, Math.round(w * dpr));
    cv.height = Math.max(1, Math.round(h * dpr));
    drawStatics();
  }

  function frame(now) {
    requestAnimationFrame(frame);
    if (!c || w < 4) return;
    const dt = Math.min(0.05, (now - last) / 1000 || 0.016);
    last = now;
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, cv.width, cv.height);
    c.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (statics) c.drawImage(statics, 0, 0, w, h);
    spawnAcc += dt * (8 + S.tokS / 9);
    while (spawnAcc >= 1) {
      spawnAcc--;
      const hit = Math.random() < S.hit;
      const arr = hit ? residentArr : nonResidentArr;
      if (!arr.length) continue;
      pulses.push({ i: arr[(Math.random() * arr.length) | 0], t0: now, life: 480 + Math.random() * 420, hit });
    }
    const cw = w / COLS, ch = h / ROWS, pad = Math.min(cw, ch) * 0.22, s = Math.min(cw, ch) - pad;
    for (let k = pulses.length - 1; k >= 0; k--) {
      const p = pulses[k], age = (now - p.t0) / p.life;
      if (age >= 1) { pulses.splice(k, 1); continue; }
      const a = 1 - age;
      const x = (p.i % COLS) * cw + pad / 2 - 1, y = ((p.i / COLS) | 0) * ch + pad / 2 - 1;
      const col = p.hit ? '53,230,255' : '255,77,157';
      c.shadowColor = `rgba(${col},${a})`;
      c.shadowBlur = 11 * a;
      c.fillStyle = p.hit ? `rgba(255,255,255,${0.9 * a})` : `rgba(${col},${0.85 * a})`;
      c.fillRect(x, y, s + 2, s + 2);
    }
    c.shadowBlur = 0;
    if (RM) return; // RM: skip the decorative sweep (movement). Routing pulses above are
                    // opacity fades at fixed cells, not motion, so they stay under reduced-motion.
    const sx = ((now / 7000) % 1) * w;
    const g = c.createLinearGradient(sx - 70, 0, sx, 0);
    g.addColorStop(0, 'rgba(53,230,255,0)');
    g.addColorStop(1, 'rgba(53,230,255,0.09)');
    c.fillStyle = g;
    c.fillRect(sx - 70, 0, 70, h);
    c.fillStyle = 'rgba(53,230,255,0.30)';
    c.fillRect(sx, 0, 1.4, h);
  }

  function init() {
    cv = $('field');
    if (!cv) return;
    c = cv.getContext('2d');
    resize();
    window.addEventListener('resize', resize);
    requestAnimationFrame((t) => { last = t; frame(t); });
  }

  return {
    init,
    setResident(slots) {
      if (slots && slots !== builtSlots) { buildResident(slots); drawStatics(); builtSlots = slots; }
    },
    setState(hit, tokS) { S.hit = hit; S.tokS = tokS || 0; },
  };
})();

function renderHero(j) {
  const e = j.engine || {}, l = j.live || {}, t = j.totals || {};
  const rq = (j.requests || []).slice(0, 12);
  const slots = e.expert_slots, experts = e.experts;
  if (slots) FIELD.setResident(slots);
  const hits = rq.map((r) => r.hit_rate).filter((v) => v != null);
  const hit = hits.length ? hits.reduce((a, b) => a + b, 0) / hits.length : 0.9;
  FIELD.setState(hit, l.tok_s || 0);
  $('hHit').textContent = hits.length ? fmtF(hit * 100, 1) + '%' : '—';
  $('hResident').textContent = slots != null ? fmtInt(slots) : '—';
  const rx = (j.gpu || {}).gpu_pcie_rx_mb;
  $('hPcie').textContent = rx != null ? fmtF(rx, 1) : '—';
  $('heroAux').textContent = experts
    ? fmtInt(experts) + ' experts · ' + fmtInt(slots) + ' resident · routing-pressure proxy'
    : 'routing-pressure proxy';
  const acc = t.drafts_accepted, off = t.drafts_offered;
  if (off > 0) {
    const pct = clamp((acc / off) * 100, 0, 100);
    $('draftBar').style.width = pct.toFixed(1) + '%';
    $('draftAcc').textContent = fmtTok(acc);
    $('draftOff').textContent = fmtTok(off);
  }
}

function renderCache(j) {
  const e = j.engine || {}, cc = j.conversation_cache || {}, g = j.gpu || {};
  const parts = [];
  if (e.kv_resident != null) parts.push('KV resident ' + fmtInt(e.kv_resident) + ' blocks' + (e.kv ? ' (' + e.kv + ')' : ''));
  if (e.expert_cache_mib != null) parts.push('expert cache ' + fmtF(e.expert_cache_mib / 1024, 2) + ' GiB');
  if (e.arena_mib != null) parts.push('arena ' + fmtF(e.arena_mib / 1024, 1) + ' GiB');
  $('cacheVram').textContent = parts.length ? parts.join(' · ') : '—';
  const used = g.gpu_mem_used, tot = g.gpu_mem_total;
  $('cacheVramCap').textContent = (used != null && tot)
    ? fmtF(used / GB, 1) + ' / ' + fmtF(tot / GB, 1) + ' GiB' : '—';
  const budget = cc.budget_mib != null ? cc.budget_mib : e.conversation_cache_mib;
  $('convCacheCap').textContent = budget != null ? fmtInt(budget) + ' MiB' : '—';
  const ram = ['conversation cache'];
  if (cc.parked != null) ram.push('parked ' + fmtInt(cc.parked));
  if (cc.evictions != null) ram.push('evictions ' + fmtInt(cc.evictions));
  if (cc.refused_total != null) ram.push('refused ' + fmtInt(cc.refused_total));
  $('cacheRam').textContent = ram.join(' · ');
  $('cacheSsdCap').textContent = cc.disk_on ? 'disk tier on' : 'disk tier off';
  const ssd = [];
  if (cc.disk_files != null) ssd.push(fmtInt(cc.disk_files) + ' files');
  if (cc.disk_mib != null) ssd.push(fmtF(cc.disk_mib, 1) + ' MiB');
  $('cacheSsd').textContent = ssd.length ? ssd.join(' · ') : '—';
}

function renderStream(rows) {
  const tb = $('streamBody');
  if (!tb) return;
  tb.textContent = '';
  let errs = 0;
  const known = ['stop', 'cancel', 'length', 'error'];
  const visible = rows.slice(0, 12);
  for (const r of visible) {
    if (r.finish === 'error') errs++;
    const cls = known.includes(r.finish) ? r.finish : 'other';
    const reusePct = r.prompt_tokens ? Math.round((r.reused || 0) / r.prompt_tokens * 100) : 0;
    const hit = r.hit_rate;
    const hitCls = hit != null ? (hit >= 0.9 ? 'hit-hi' : 'hit-mid') : '';
    const drafts = (r.drafts_accepted != null && r.drafts_offered != null)
      ? fmtTok(r.drafts_accepted) + '/' + fmtTok(r.drafts_offered) : '—';
    const tr = document.createElement('tr');
    tr.innerHTML =
      `<td>${fmtClock(r.time)}</td>` +
      `<td><b>${esc(String(r.id || '').slice(0, 8))}</b></td>` +
      `<td>${fmtTok(r.prompt_tokens)}</td>` +
      `<td>${r.reused ? fmtTok(r.reused) + ' <span style="color:var(--dim)">(' + reusePct + '%)</span>' : '—'}</td>` +
      `<td>${fmtTok(r.output_tokens)}</td>` +
      `<td>${r.first_engine_token_s != null ? Number(r.first_engine_token_s).toFixed(2) + 's' : '—'}</td>` +
      `<td><b>${r.decode_tok_s != null ? Number(r.decode_tok_s).toFixed(0) : '—'}</b> tok/s</td>` +
      `<td class="${hitCls}">${hit != null ? (hit * 100).toFixed(1) + '%' : '—'}</td>` +
      `<td>${drafts}</td>` +
      `<td><span class="pill ${cls}">${esc(r.finish == null ? '?' : r.finish)}</span></td>`;
    tb.appendChild(tr);
  }
  const chip = $('errChip');
  if (chip) chip.textContent = `errors ${errs}/${visible.length}`;
}

/* ---------- all-time totals + collector coverage ---------- */
async function pollTotals() {
  try {
    const r = await fetch('/api/totals');
    const j = await r.json();
    if (!j.ok) throw new Error(j.error || 'store unavailable');
    const at = j.alltime || {};
    $('aPrompt').textContent = fmtTok(at.prompt_tokens);
    $('aRequests').textContent = fmtInt(at.requests);
    $('aReused').textContent = fmtTok(at.reused);
    $('aOutput').textContent = fmtTok(at.output_tokens);
    $('aDrafts').textContent =
      `${fmtTok(at.drafts_accepted)} / ${fmtTok(at.drafts_offered)}`;
    $('aLaunches').textContent = fmtInt(at.launches_count);
    $('aMissed').textContent = fmtInt(at.missed_launches);
    $('aMissed').style.color = at.missed_launches > 0 ? 'var(--amber)' : '';
    $('aSpan').textContent = at.first_capture ? fmtDur(nowS() - at.first_capture) : '—';

    const c = j.collector || {};
    $('footCollector').textContent =
      `collector: ${c.db_bytes != null ? (c.db_bytes / 1048576).toFixed(1) + ' MB' : '?'} store · ` +
      `${fmtInt(c.samples_total)} samples · last sample ${fmtClock(c.last_sample_t)}`;
  } catch (err) {
    /* collector store unavailable — totals keep their last values */
  }
}

/* ---------- hardware panels (GPU / CPU / RAM / disk / net) ---------- */
const GAUGE_C = 2 * Math.PI * 41;   // gauge arc circumference (circle r=41)
const GB = 1073741824;              // bytes per GiB (mockup uses this for "G")
let gaugeInit = false;

function setBar(id, pct) {
  const el = $(id);
  if (el) el.style.width = Math.max(0, Math.min(100, pct)) + '%';
}
function setVal(id, txt) {
  const el = $(id);
  if (el) el.textContent = txt;
}

async function pollHardware() {
  try {
    const j = await fetch('/api/hardware').then((r) => r.json());
    const g = j.gpu || {};
    const st = j.gpu_static || {};

    // ---- GPU panel ----
    setVal('gpuName', st.gpu_name || st.name || g.gpu_name || '\u2014');
    const util = g.gpu_util;
    setVal('gpuUtil', util != null ? String(Math.round(util)) : '\u2014');
    const arc = $('gaugeArc');
    if (arc) {
      if (!gaugeInit) { arc.style.strokeDasharray = GAUGE_C; gaugeInit = true; }
      arc.style.strokeDashoffset =
        GAUGE_C * (1 - (util != null ? Math.min(100, util) : 0) / 100);
    }
    setBar('bTemp', g.gpu_temp != null ? g.gpu_temp : 0);
    setVal('vTemp', g.gpu_temp != null ? fmtF(g.gpu_temp, 0) + '\u00b0C' : '\u2014');
    const plim = g.gpu_power_limit || 300;
    setBar('bPower', g.gpu_power != null ? (g.gpu_power / plim) * 100 : 0);
    setVal('vPower', g.gpu_power != null ? fmtF(g.gpu_power, 0) + ' W' : '\u2014');
    if (g.gpu_mem_used != null && g.gpu_mem_total) {
      setBar('bVram', (g.gpu_mem_used / g.gpu_mem_total) * 100);
      setVal('vVram', fmtF(g.gpu_mem_used / GB, 1) + '/' + fmtF(g.gpu_mem_total / GB, 1) + ' G');
    } else { setVal('vVram', '\u2014'); }
    setBar('bPcieRx', g.gpu_pcie_rx_mb != null ? (g.gpu_pcie_rx_mb / 8000) * 100 : 0);
    setVal('vPcieRx', g.gpu_pcie_rx_mb != null ? fmtF(g.gpu_pcie_rx_mb, 0) + ' MB' : '\u2014');
    setBar('bPcieTx', g.gpu_pcie_tx_mb != null ? (g.gpu_pcie_tx_mb / 2000) * 100 : 0);
    setVal('vPcieTx', g.gpu_pcie_tx_mb != null ? fmtF(g.gpu_pcie_tx_mb, 0) + ' MB' : '\u2014');
    const gmax = g.gpu_pcie_gen_max != null ? g.gpu_pcie_gen_max : g.gpu_pcie_gen;
    const wmax = g.gpu_pcie_width_max != null ? g.gpu_pcie_width_max : g.gpu_pcie_width;
    const atMax = (g.gpu_pcie_gen != null && g.gpu_pcie_gen >= gmax) &&
                  (g.gpu_pcie_width != null && g.gpu_pcie_width >= wmax);
    setVal('hwChip', 'PCIe gen' + (g.gpu_pcie_gen != null ? g.gpu_pcie_gen : '?') +
      ' \u00d7' + (g.gpu_pcie_width != null ? g.gpu_pcie_width : '?') +
      ' \u00b7 bottleneck: ' + (atMax ? 'none' : 'link'));

    // ---- CPU / RAM panel ----
    setVal('cpuName', st.cpu_name || '\u2014');
    setBar('bCpu', g.cpu != null ? g.cpu : 0);
    setVal('vCpu', g.cpu != null ? fmtF(g.cpu, 0) + '%' : '\u2014');
    if (g.ram_used != null && g.ram_total) {
      setBar('bRam', (g.ram_used / g.ram_total) * 100);
      setVal('vRam', fmtF(g.ram_used / GB, 1) + '/' + fmtF(g.ram_total / GB, 1) + ' G');
    } else { setVal('vRam', '\u2014'); }
    setBar('bDisk', g.disk_read_mb != null ? (g.disk_read_mb / 20) * 100 : 0);
    setVal('vDisk', g.disk_read_mb != null ? fmtF(g.disk_read_mb, 1) + ' MB' : '\u2014');

    // ---- Network panel (NIC counter deltas -> MB/s) ----
    if (j.net) {
      const ifaces = Object.keys(j.net);
      let rx = 0, tx = 0;
      for (const k of ifaces) { rx += j.net[k].rx_bytes; tx += j.net[k].tx_bytes; }
      setVal('netIface', (ifaces.join(' \u00b7 ') || '\u2014') +
        (j.net_source ? ' \u00b7 ' + j.net_source : ''));
      const t = j.t || nowS();
      if (lastNet && t > lastNet.t) {
        const rxMBs = (rx - lastNet.rx) / (t - lastNet.t) / 1e6;
        const txMBs = (tx - lastNet.tx) / (t - lastNet.t) / 1e6;
        setBar('bNetRx', (rxMBs / 2) * 100);
        setVal('vNetRx', fmtF(rxMBs, 2) + ' MB/s');
        setBar('bNetTx', (txMBs / 2) * 100);
        setVal('vNetTx', fmtF(txMBs, 2) + ' MB/s');
      } else {
        setVal('vNetRx', '\u2014'); setVal('vNetTx', '\u2014');
      }
      lastNet = { t, rx, tx };
    }
  } catch (err) { /* keep last values */ }
}

/* ---------- throughput history ---------- */
async function pollHistory() {
  try {
    const j = await fetch('/api/history?window=3600&points=360').then((r) => r.json());
    if (j.ok) { hist = j.points || []; drawChart(); updateTokMean(); }
  } catch (err) { /* keep last */ }
}

function fitChart() {
  const cv = $('chart'); if (!cv) return;
  const r = cv.parentElement.getBoundingClientRect();
  cv.width = Math.max(2, Math.round(r.width * dpr));
  cv.height = Math.max(2, Math.round(r.height * dpr));
}
function niceMax(v) {
  if (v == null || !isFinite(v) || v <= 0) return 1;
  const pow = Math.pow(10, Math.floor(Math.log10(v)));
  const n = v / pow;
  const step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10;
  return step * pow;
}
function fmtAxis(v) {
  v = Math.round(v);
  if (v >= 1000) return (v / 1000).toFixed(v >= 10000 ? 0 : 1) + 'k';
  return String(v);
}
function drawChart() {
  const cv = $('chart'); if (!cv) return;
  fitChart();
  const w = cv.width / dpr, h = cv.height / dpr;
  const c = cv.getContext('2d');
  c.setTransform(1, 0, 0, 1, 0, 0); c.clearRect(0, 0, cv.width, cv.height);
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  if (w < 10) return;
  const toks = hist.map((p) => p.tok_s).filter((v) => v != null);
  const pres = hist.map((p) => p.prefill_tok_s).filter((v) => v != null);
  const pl = 38, pr = 46, pt = 14, pb = 16, iw = w - pl - pr, ih = h - pt - pb;
  const tokMax = niceMax(Math.max(1, ...toks) * 1.05);
  const preMax = niceMax(Math.max(1, ...pres) * 1.05);
  c.strokeStyle = 'rgba(103,232,249,0.07)'; c.lineWidth = 1;
  c.font = '9px "JetBrains Mono",monospace'; c.fillStyle = 'rgba(113,128,159,0.75)';
  for (let i = 0; i <= 4; i++) {
    const y = pt + ih * i / 4;
    c.beginPath(); c.moveTo(pl, y); c.lineTo(pl + iw, y); c.stroke();
    c.textAlign = 'right'; c.fillText(String(Math.round(tokMax * (1 - i / 4))), pl - 6, y + 3);
    c.textAlign = 'left'; c.fillText(fmtAxis(preMax * (1 - i / 4)), pl + iw + 6, y + 3);
  }
  if (hist.length < 2) {
    c.fillStyle = '#7c8aa0'; c.textAlign = 'center';
    c.fillText('collecting samples…', pl + iw / 2, pt + ih / 2);
    return;
  }
  const X = (i) => pl + iw * i / (hist.length - 1);
  const Ytok = (v) => pt + ih * (1 - clamp(v, 0, tokMax) / tokMax);
  const Ypre = (v) => pt + ih * (1 - clamp(v, 0, preMax) / preMax);
  // prefill series (violet) across non-null points
  c.beginPath();
  let started = false;
  for (let i = 0; i < hist.length; i++) {
    const v = hist[i].prefill_tok_s;
    if (v == null) continue;
    const x = X(i), y = Ypre(v);
    if (started) c.lineTo(x, y); else c.moveTo(x, y);
    started = true;
  }
  c.strokeStyle = 'rgba(139,123,255,0.85)'; c.lineWidth = 1.3; c.stroke();
  // decode area + glow line (cyan)
  const grad = c.createLinearGradient(0, pt, 0, pt + ih);
  grad.addColorStop(0, 'rgba(53,230,255,0.28)'); grad.addColorStop(1, 'rgba(53,230,255,0)');
  let dStarted = false;
  c.beginPath();
  for (let i = 0; i < hist.length; i++) {
    const v = hist[i].tok_s;
    if (v == null) continue;
    const x = X(i), y = Ytok(v);
    if (dStarted) c.lineTo(x, y); else c.moveTo(x, y);
    dStarted = true;
  }
  if (dStarted) {
    c.strokeStyle = '#35e6ff'; c.lineWidth = 1.6;
    c.shadowColor = 'rgba(53,230,255,0.5)'; c.shadowBlur = 6; c.stroke(); c.shadowBlur = 0;
    c.lineTo(X(hist.length - 1), pt + ih); c.lineTo(X(0), pt + ih); c.closePath();
    c.fillStyle = grad; c.fill();
  }
  // current-value tags
  c.textAlign = 'left';
  if (toks.length) {
    c.fillStyle = '#35e6ff'; c.font = '700 10px "JetBrains Mono",monospace';
    c.fillText(fmtF(toks[toks.length - 1], 0) + ' tok/s', pl + 4, pt + 10);
  }
  if (pres.length && pres[pres.length - 1] > 1) {
    c.fillStyle = 'rgba(139,123,255,0.9)'; c.font = '500 9px "JetBrains Mono",monospace';
    c.fillText(fmtF(pres[pres.length - 1], 0) + ' prefill', pl + 4, pt + 22);
  }
}

window.addEventListener('resize', drawChart);

/* ---------- cost rates (persisted locally; cost display lands with the full design port) ---------- */
let rates = { prompt: 0.50, output: 2.00 };
try {
  const saved = JSON.parse(localStorage.getItem('strata-dashboard-rates'));
  if (saved && saved.prompt != null) rates = saved;
} catch (e) { /* first run or private mode */ }
const ratesDlg = $('ratesDlg');
function openRates() {
  $('inPrompt').value = rates.prompt;
  $('inOutput').value = rates.output;
  ratesDlg.showModal();
}
$('gearBtn').addEventListener('click', openRates);
$('rateLink').addEventListener('click', openRates);
const ratesBtnEl = $('ratesBtn');
if (ratesBtnEl) ratesBtnEl.addEventListener('click', openRates);
$('ratesCancel').addEventListener('click', () => ratesDlg.close());
$('ratesSave').addEventListener('click', () => {
  const p = parseFloat($('inPrompt').value);
  const o = parseFloat($('inOutput').value);
  if (isFinite(p) && p >= 0) rates.prompt = p;
  if (isFinite(o) && o >= 0) rates.output = o;
  try { localStorage.setItem('strata-dashboard-rates', JSON.stringify(rates)); } catch (e) { /* private mode */ }
  renderCost();
  ratesDlg.close();
});

/* ---------- boot ---------- */
FIELD.init();
/* 0.5 s refresh cadence for every panel. guard() skips a tick while the
   previous poll is still in flight, so a slow or hung engine can't stack
   overlapping requests (the server serialises engine fetches behind a lock). */
const POLL_MS = 500;
function guard(fn) {
  let busy = false;
  return async () => {
    if (busy) return;
    busy = true;
    try { await fn(); } finally { busy = false; }
  };
}
const pStatus = guard(pollStatus);
const pHardware = guard(pollHardware);
const pTotals = guard(pollTotals);
const pHistory = guard(pollHistory);
pStatus();
pHardware(); pTotals(); pHistory();
setInterval(pStatus, POLL_MS);
setInterval(pHardware, POLL_MS);
setInterval(pTotals, POLL_MS);
setInterval(pHistory, POLL_MS);