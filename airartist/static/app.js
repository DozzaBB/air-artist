"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

const S = {
  state: null,          // last /api/state snapshot (merged with status events)
  file: null,           // opened design with points
  machine: null,        // design on the machine with points
  view: "file",
  gotoPreview: null,    // stitch index being previewed with the slider
  jogStep: 50,
  notify: localStorage.getItem("notify") === "1",
  lastGuideKey: null,
  moveConfirmedAt: 0,
  log: [],
};

const STATE = { NO_DATA: 0, RUNNING: 1, COLOR_CHANGE: 3, PAUSED: 4, COMPLETED: 5, THREAD_BREAK: 6,
  UPPER_SHAFT_LOCK: 7, AREA_CONFIRM: 8, BOBBIN_WINDING: 11, JUMP: 12, HOOP_RETRACTED: 13,
  XY_INIT_INCOMPLETE: 15 };
const ICONS = { ok: "✓", info: "i", action: "!", error: "✕" };
const ACTION_LABELS = { pause: "Pause", back: "Back 10 stitches", rewind: "Go to start",
  retract: "Retract hoop", trace_rect: "Trace area" };

// ------------------------------------------------------------------ API

async function api(path, { method = "GET", body, headers = {} } = {}) {
  const opts = { method, headers: { ...headers } };
  if (body instanceof Blob || body instanceof ArrayBuffer) {
    opts.body = body;
  } else if (body !== undefined) {
    opts.body = JSON.stringify(body);
    opts.headers["Content-Type"] = "application/json";
  }
  const res = await fetch(path, opts);
  const data = res.headers.get("Content-Type")?.includes("json") ? await res.json() : null;
  if (!res.ok) throw new Error(data?.error || `${res.status} ${res.statusText}`);
  return data;
}

async function action(name, args = {}) {
  try {
    const res = await api(`/api/action/${name}`, { method: "POST", body: args });
    return res;
  } catch (err) {
    toast(err.message, true);
    throw err;
  }
}

function toast(message, isError = false) {
  const el = $("#toast");
  el.textContent = message;
  el.className = "toast" + (isError ? " err" : "");
  el.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (el.hidden = true), isError ? 6000 : 3500);
}

function confirmDialog(title, text, okLabel = "OK") {
  const dlg = $("#confirm");
  $("#confirm-title").textContent = title;
  $("#confirm-text").textContent = text;
  $("#confirm-ok").textContent = okLabel;
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"), { once: true });
    dlg.showModal();
  });
}

// ------------------------------------------------------------------ live updates

function connectEvents() {
  const es = new EventSource("/api/events");
  es.addEventListener("state", (e) => {
    const prevMachineCrc = S.state?.machine_design?.crc;
    const prevFileCrc = S.state?.design?.crc;
    S.state = JSON.parse(e.data);
    if (S.state.design?.crc !== prevFileCrc) loadFileDesign();
    if (S.state.machine_design?.crc !== prevMachineCrc) loadMachineDesign();
    render();
  });
  es.addEventListener("status", (e) => {
    if (!S.state) return;
    Object.assign(S.state, JSON.parse(e.data));
    if (S.state.machine_design?.crc !== S.machine?.crc && S.state.status?.has_design) {
      refreshState();
    }
    render();
  });
  es.addEventListener("machine_design", () => refreshState());
  es.addEventListener("upload", (e) => {
    if (!S.state) return;
    S.state.upload = JSON.parse(e.data);
    renderUpload();
  });
  es.addEventListener("log", (e) => addLog(JSON.parse(e.data)));
  es.onerror = () => {
    $("#conn-text").textContent = "Lost contact with the controller…";
    $("#conn-dot").className = "dot";
  };
}

async function refreshState() {
  try {
    S.state = await api("/api/state");
    if (S.state.machine_design?.crc !== S.machine?.crc) await loadMachineDesign();
    render();
  } catch { /* the event stream will retry */ }
}

async function loadFileDesign() {
  if (!S.state?.design) { S.file = null; render(); return; }
  try { S.file = await api("/api/design"); } catch { S.file = null; }
  render();
}

async function loadMachineDesign() {
  if (!S.state?.machine_design) { S.machine = null; render(); return; }
  try { S.machine = await api("/api/machine-design"); } catch { S.machine = null; }
  render();
}

// ------------------------------------------------------------------ rendering

function render() {
  const st = S.state;
  if (!st) return;
  renderHeader();
  renderFinder();
  renderGuide();
  renderDesign();
  renderMachine();
  renderUpload();
  draw();
}

function renderHeader() {
  const st = S.state;
  const m = st.machine;
  const dot = $("#conn-dot");
  if (st.connected && m) {
    $("#conn-text").textContent = `${m.name} · ${m.host}`;
    dot.className = "dot " + (m.busy ? "busy" : "on");
  } else if (st.connecting) {
    $("#conn-text").textContent = "Connecting…";
    dot.className = "dot busy";
  } else {
    $("#conn-text").textContent = "Not connected";
    dot.className = "dot";
  }
  $("#btn-disconnect").hidden = !st.connected;
  $("#btn-notify").classList.toggle("on", S.notify);
  $("#btn-notify").textContent = S.notify ? "🔔 Notifying" : "🔔 Notify me";

  const p = st.progress;
  let title = "Air Artist";
  if (st.connected && st.guidance) {
    title = `${st.guidance.title} — Air Artist`;
    if (st.status?.state === STATE.RUNNING && p?.percent != null) title = `${Math.round(p.percent)}% · ${title}`;
  }
  document.title = title;
}

function renderFinder() {
  const st = S.state;
  const show = !st.connected;
  $("#finder").hidden = !show;
  if (!show) return;
  $("#scan-spinner").hidden = !(st.connecting || renderFinder.scanning);
  const list = $("#machine-list");
  list.replaceChildren(...st.discovered.map((m) => {
    const li = document.createElement("li");
    li.innerHTML = `<div><div class="mname"></div><div class="msub"></div></div>
      <button class="primary small">Connect</button>`;
    li.querySelector(".mname").textContent = m.name || "Air Artist";
    li.querySelector(".msub").textContent =
      `${m.host}${m.access_point ? " · access-point mode" : ""} · model ${m.model} · ${m.mac}`;
    li.querySelector("button").onclick = () => connectTo(m.host);
    return li;
  }));
  let note = "";
  if (st.connecting) note = "Connecting…";
  else if (renderFinder.scanning) note = "Searching the network…";
  else if (!st.discovered.length) note = "No machine found yet.";
  $("#scan-note").textContent = note;
  $("#connect-error").textContent = st.last_error || "";
  if (!$("#input-host").value && st.last_host) $("#input-host").value = st.last_host;
}

function renderGuide() {
  const st = S.state;
  const g = st.connected ? st.guidance : null;
  $("#guide").hidden = !g;
  if (!g) return;
  const el = $("#guide");
  el.className = `guide ${g.level}` + (g.level === "action" ? " pulse" : "");
  $("#guide-icon").textContent = ICONS[g.level] || "i";
  $("#guide-title").textContent = g.title;
  $("#guide-detail").textContent = g.detail;
  const acts = g.actions.filter((a) => ACTION_LABELS[a]).map((a) => {
    const b = document.createElement("button");
    b.className = "secondary small";
    b.textContent = a === "retract" && st.status?.state === STATE.HOOP_RETRACTED ? "Return hoop" : ACTION_LABELS[a];
    b.onclick = () => runAction(a);
    return b;
  });
  $("#guide-actions").replaceChildren(...acts);

  const key = `${g.level}|${g.title}`;
  if (S.lastGuideKey && key !== S.lastGuideKey && (g.level === "action" || g.level === "error" || g.title === "Finished!")) {
    alertUser(g);
  }
  S.lastGuideKey = key;
}

function shownDesign() {
  const st = S.state;
  if (S.view === "machine" && S.machine) return { d: S.machine, live: true };
  if (S.file) return { d: S.file, live: !!st.design_on_machine };
  if (S.machine) return { d: S.machine, live: true };
  return { d: null, live: false };
}

function renderDesign() {
  const st = S.state;
  const both = S.file && S.machine && !st.design_on_machine;
  $("#view-switch").hidden = !both;
  if (!both && S.view === "machine" && S.file && st.design_on_machine) S.view = "file";
  $$("#view-switch button").forEach((b) => b.classList.toggle("active", b.dataset.view === (both ? S.view : "file")));

  const { d, live } = shownDesign();
  $("#empty-preview").hidden = !!d;
  $("#design-meta").hidden = !d;
  if (!d) {
    $("#send-row").hidden = true;
    $("#rotation-controls").hidden = true;
    return;
  }

  $("#design-name").textContent = d.name;
  const badge = $("#design-badge");
  const onMachine = live && st.connected;
  badge.hidden = !onMachine;
  badge.textContent = "On the machine";

  const facts = [
    ["Size", `${d.width_mm} × ${d.height_mm} mm`],
    ["Stitches", d.stitches.toLocaleString()],
    ["Colours", d.colors.length],
  ];
  if (d.converted) facts.push(["From", d.source_format.toUpperCase()]);
  $("#design-facts").innerHTML = facts.map(([k, v]) => `<span>${k} <b>${v}</b></span>`).join("");

  const notes = [...d.errors.map((t) => ({ t, err: true })), ...d.warnings.map((t) => ({ t }))];
  $("#design-notes").replaceChildren(...notes.map(({ t, err }) => {
    const li = document.createElement("li");
    li.textContent = t;
    if (err) li.className = "err";
    return li;
  }));

  const current = onMachine ? st.status?.color : null;
  const left = onMachine && st.status?.has_design ? st.progress?.colors_left : null;
  $("#design-colors").replaceChildren(...d.colors.map((c) => {
    const el = document.createElement("span");
    const info = left?.[c.number - 1];
    const done = info ? info.stitches_left === 0 : current && c.number < current;
    el.className = "chip" + (current === c.number && !done ? " current" : "") + (done ? " done" : "");
    el.innerHTML = `<span class="sw"></span><span></span>`;
    el.querySelector(".sw").style.background = c.hex;
    el.lastChild.textContent = `${c.number}. ${c.name || "Thread " + c.index}`;
    if (info && !done) {
      const eta = document.createElement("span");
      eta.className = "eta";
      eta.textContent = `· ${fmtDuration(info.seconds_left)}`;
      el.append(eta);
    }
    el.title = `Janome thread #${c.index}`;
    return el;
  }));

  const isFile = d === S.file;
  $("#rotation-controls").hidden = !isFile;
  $("#send-row").hidden = !isFile;
  $("#link-jef").href = "/api/design.jef";
}

function renderUpload() {
  const st = S.state;
  if (!st) return;
  const up = st.upload;
  const running = up?.running;
  const d = S.file;
  const s = st.status;
  const btn = $("#btn-send");
  btn.disabled = !d || !d.sendable || !st.connected || running || s?.state === STATE.RUNNING || !!st.machine?.busy;
  btn.textContent = st.design_on_machine ? "Send again" : "Send to machine";
  btn.title = !st.connected ? "Connect to the machine first"
    : s?.state === STATE.RUNNING ? "Pause the machine first" : "";
  $("#upload-progress").hidden = !running;
  if (running) {
    const pct = up.total ? Math.round((100 * up.sent) / up.total) : 0;
    $("#upload-bar").style.width = pct + "%";
    $("#upload-text").textContent = `Sending… ${pct}%`;
  }
  const res = $("#upload-result");
  const stale = up?.ok && st.status && st.status.stitch > 0;  // sewing has started
  if (up && !running && up.message && up.name === d?.name && !stale) {
    res.hidden = false;
    res.className = "result " + (up.ok ? "ok" : "err");
    res.textContent = (up.ok ? "✓ " : "") + up.message;
  } else {
    res.hidden = true;
  }
}

function fmtDuration(sec) {
  if (sec == null) return "—";
  if (sec <= 0) return "now";
  const m = Math.round(sec / 60);
  if (m < 1) return "< 1 min";
  if (m < 60) return `~${m} min`;
  return `~${Math.floor(m / 60)} h ${m % 60} min`;
}

function renderMachine() {
  const st = S.state;
  const s = st.status;
  $("#machine-card").hidden = !st.connected;
  if (!st.connected || !s) return;
  const g = st.guidance;
  const pill = $("#state-pill");
  pill.textContent = s.state === STATE.PAUSED && s.stitch === 0 ? "Ready" : s.state_label;
  pill.className = "state-pill " + (g?.level || "");

  const p = st.progress;
  const hasDesign = s.has_design;
  $("#progress-block").hidden = !hasDesign;
  if (hasDesign) {
    const total = p.total || 0;
    $("#prog-percent").textContent = p.percent != null ? `${Math.floor(p.percent)}%` : "—";
    $("#prog-stitches").textContent = total ? `${s.stitch.toLocaleString()} of ${total.toLocaleString()} stitches` : `stitch ${s.stitch.toLocaleString()}`;
    $("#prog-bar").style.width = (p.percent || 0) + "%";
    const colors = S.machine?.colors || [];
    const c = colors[s.color - 1];
    $("#prog-color").innerHTML = "";
    if (c) {
      const chip = document.createElement("span");
      chip.className = "chip current";
      chip.innerHTML = `<span class="sw"></span><span></span>`;
      chip.querySelector(".sw").style.background = c.hex;
      chip.lastChild.textContent = `Colour ${c.number}${colors.length > 1 ? " of " + colors.length : ""}: ${c.name}`;
      $("#prog-color").append(chip);
    }
    renderEta(p, s);
  }

  const running = s.state === STATE.RUNNING || s.state === STATE.JUMP;
  const busy = !!st.machine?.busy;
  const stuck = [STATE.UPPER_SHAFT_LOCK, STATE.AREA_CONFIRM, STATE.BOBBIN_WINDING].includes(s.state);
  const canMove = !running && !busy && !stuck && s.state !== STATE.HOOP_RETRACTED && s.state !== STATE.XY_INIT_INCOMPLETE;
  $("#btn-pause").disabled = !running || busy;
  $("#btn-back").disabled = !hasDesign || !canMove || s.stitch === 0;
  $("#btn-rewind").disabled = !hasDesign || !canMove || s.stitch === 0;
  $("#btn-retract").disabled = running || busy || stuck;
  $("#btn-retract").textContent = s.state === STATE.HOOP_RETRACTED ? "Return hoop" : "Retract hoop";
  $$("[data-jog]").forEach((b) => (b.disabled = !canMove));
  const canTrace = hasDesign && !busy && (s.state === STATE.PAUSED || s.state === STATE.COMPLETED);
  $$("[data-action^=trace]").forEach((b) => (b.disabled = !canTrace));

  const total = S.machine?.stitches || 0;
  $("#goto-group").hidden = !hasDesign || !total;
  const range = $("#goto-range");
  range.max = total;
  $("#goto-number").max = total;
  if (S.gotoPreview == null && document.activeElement !== $("#goto-number")) {
    range.value = s.stitch;
    $("#goto-number").value = s.stitch;
  }
  $("#btn-goto").disabled = !canMove;
  range.disabled = !canMove;
  $("#pos-text").textContent = `x ${(s.x / 10).toFixed(1)} mm · y ${(s.y / 10).toFixed(1)} mm`;
  renderMachineInfo();
}

function renderEta(p, s) {
  // Times are computed from the stitches left and the measured rate, so they hold still
  // while the machine is paused.
  const frozen = !p.sewing;
  const waiting = [STATE.COLOR_CHANGE, STATE.THREAD_BREAK].includes(s.state);
  const why = s.state === STATE.COMPLETED || !frozen ? "" : waiting ? " · waiting for you" : " · paused";
  const changeTile = $("#tile-change");
  const hasChange = p.color_change_seconds != null;
  changeTile.classList.toggle("frozen", frozen);
  $("#eta-change").textContent = hasChange ? fmtDuration(p.color_change_seconds) : "—";
  const sub = $("#eta-change-sub");
  sub.replaceChildren();
  if (hasChange && p.next_color) {
    const sw = document.createElement("span");
    sw.className = "sw";
    sw.style.background = p.next_color.hex;
    const label = document.createElement("span");
    label.textContent = `then ${p.next_color.number}. ${p.next_color.name} · ${p.color_stitches_left.toLocaleString()} stitches`;
    sub.append(sw, label);
  } else {
    sub.textContent = p.colors > 1 ? "last colour" : "single colour";
  }
  $("#eta-finish").textContent = s.state === STATE.COMPLETED ? "Done" : fmtDuration(p.eta_seconds);
  $("#eta-finish").parentElement.classList.toggle("frozen", frozen);
  $("#eta-rate").textContent = p.rate_estimated
    ? `estimate at ${p.stitches_per_minute} stitches/min${why}`
    : `${p.stitches_per_minute} stitches/min${why}`;
}

function renderMachineInfo() {
  const st = S.state;
  const m = st.machine;
  const s = st.status;
  if (!m) return;
  const rows = [
    ["Name", m.name], ["Address", m.host], ["Wi-Fi", m.access_point ? "Access point" : "Home network"],
    ["Model", m.model || "?"], ["MAC", m.mac || "?"], ["Firmware", s?.firmware || "?"],
    ["Hoop code", s?.hoop ?? "?"], ["Hoop moves", m.remote_move ? "Remote" : "Trace button"],
  ];
  $("#machine-info").innerHTML = rows.map(([k, v]) => `<dt>${k}</dt><dd></dd>`).join("");
  $$("#machine-info dd").forEach((dd, i) => (dd.textContent = String(rows[i][1])));
  $("#link-machine-jef").href = "/api/design.jef?source=machine";
  $("#link-machine-jef").setAttribute("aria-disabled", String(!S.machine));
  $("#btn-open-machine").disabled = !S.machine;
  $("#btn-clear").disabled = !s?.has_design || s.stitch !== 0 || s.state === STATE.RUNNING;
}

// ------------------------------------------------------------------ preview canvas

const VIEW_HALF = 570; // 0.1 mm shown either side of the hoop centre

function draw() {
  const canvas = $("#preview");
  const wrap = canvas.parentElement;
  const dpr = window.devicePixelRatio || 1;
  const size = wrap.clientWidth;
  if (canvas.width !== Math.round(size * dpr)) {
    canvas.width = canvas.height = Math.round(size * dpr);
  }
  const W = canvas.width;
  const ctx = canvas.getContext("2d");
  const k = W / (2 * VIEW_HALF);
  const tx = (x) => W / 2 + x * k;
  const ty = (y) => W / 2 - y * k;

  ctx.fillStyle = "#f2eee6";
  ctx.fillRect(0, 0, W, W);

  // grid every 10 mm
  ctx.lineWidth = Math.max(1, dpr * 0.6);
  ctx.strokeStyle = "rgba(90,70,50,.10)";
  ctx.beginPath();
  for (let v = -500; v <= 500; v += 100) {
    ctx.moveTo(tx(v), ty(-510)); ctx.lineTo(tx(v), ty(510));
    ctx.moveTo(tx(-510), ty(v)); ctx.lineTo(tx(510), ty(v));
  }
  ctx.stroke();

  // hoop frame and embroidery area
  ctx.strokeStyle = "rgba(60,50,40,.30)";
  ctx.lineWidth = 16 * k;
  roundRect(ctx, tx(-548), ty(548), 1096 * k, 1096 * k, 60 * k);
  ctx.stroke();
  ctx.setLineDash([6 * dpr, 5 * dpr]);
  ctx.lineWidth = 1.2 * dpr;
  ctx.strokeStyle = "rgba(194,24,91,.55)";
  ctx.strokeRect(tx(-510), ty(510), 1020 * k, 1020 * k);
  ctx.setLineDash([]);
  ctx.fillStyle = "rgba(194,24,91,.7)";
  ctx.font = `${11 * dpr}px -apple-system, sans-serif`;
  ctx.fillText("102 × 102 mm", tx(-505), ty(495));

  // centre mark
  ctx.strokeStyle = "rgba(60,50,40,.35)";
  ctx.lineWidth = dpr;
  ctx.beginPath();
  ctx.moveTo(tx(-25), ty(0)); ctx.lineTo(tx(25), ty(0));
  ctx.moveTo(tx(0), ty(-25)); ctx.lineTo(tx(0), ty(25));
  ctx.stroke();

  const { d, live } = shownDesign();
  const st = S.state;
  const s = st?.connected ? st.status : null;
  if (!d) {
    if (s) drawNeedle(ctx, tx(s.x), ty(s.y), dpr);
    return;
  }
  const pts = d.points;
  const flags = d.flags;
  const n = pts.length / 2;
  const showProgress = live && s && s.has_design;
  const stitch = showProgress ? Math.min(s.stitch, n - 1) : n;
  // Where the design sits in the hoop: the machine reports the needle position.
  let ox = 0, oy = 0;
  if (showProgress) {
    ox = s.x - pts[2 * stitch];
    oy = s.y - pts[2 * stitch + 1];
  }
  const blocks = [...d.block_starts, n];
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.lineWidth = Math.max(dpr * 0.9, 3.2 * k);
  for (const pass of showProgress ? ["todo", "done"] : ["done"]) {
    for (let b = 0; b < d.block_starts.length; b++) {
      const from = Math.max(1, blocks[b]);
      const to = blocks[b + 1];
      const lo = pass === "done" ? from : Math.max(from, stitch + 1);
      const hi = pass === "done" && showProgress ? Math.min(to, stitch + 1) : to;
      if (lo >= hi) continue;
      ctx.strokeStyle = d.colors[b]?.hex || "#555";
      ctx.globalAlpha = pass === "todo" ? 0.22 : 1;
      ctx.beginPath();
      for (let i = lo; i < hi; i++) {
        const x = tx(pts[2 * i] + ox), y = ty(pts[2 * i + 1] + oy);
        if (flags[i] & 1 || i === lo) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
  }
  ctx.globalAlpha = 1;
  if (S.gotoPreview != null && S.gotoPreview < n) {
    const i = S.gotoPreview;
    drawTarget(ctx, tx(pts[2 * i] + ox), ty(pts[2 * i + 1] + oy), dpr);
  }
  if (s) drawNeedle(ctx, tx(s.x), ty(s.y), dpr);
}

function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

function drawNeedle(ctx, x, y, dpr) {
  ctx.save();
  ctx.strokeStyle = "#c2185b";
  ctx.fillStyle = "rgba(194,24,91,.18)";
  ctx.lineWidth = 2 * dpr;
  ctx.beginPath();
  ctx.arc(x, y, 9 * dpr, 0, Math.PI * 2);
  ctx.fill();
  ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(x - 14 * dpr, y); ctx.lineTo(x - 4 * dpr, y);
  ctx.moveTo(x + 4 * dpr, y); ctx.lineTo(x + 14 * dpr, y);
  ctx.moveTo(x, y - 14 * dpr); ctx.lineTo(x, y - 4 * dpr);
  ctx.moveTo(x, y + 4 * dpr); ctx.lineTo(x, y + 14 * dpr);
  ctx.stroke();
  ctx.restore();
}

function drawTarget(ctx, x, y, dpr) {
  ctx.save();
  ctx.strokeStyle = "#3b6ea8";
  ctx.lineWidth = 2.5 * dpr;
  ctx.setLineDash([4 * dpr, 3 * dpr]);
  ctx.beginPath();
  ctx.arc(x, y, 12 * dpr, 0, Math.PI * 2);
  ctx.stroke();
  ctx.restore();
}

// ------------------------------------------------------------------ actions

async function connectTo(host) {
  $("#connect-error").textContent = "";
  try {
    S.state = await api("/api/connect", { method: "POST", body: { host } });
    render();
  } catch (err) {
    $("#connect-error").textContent = err.message;
  }
}

async function scan() {
  renderFinder.scanning = true;
  renderFinder();
  try {
    await api("/api/discover", { method: "POST" });
  } catch (err) {
    $("#connect-error").textContent = err.message;
  } finally {
    renderFinder.scanning = false;
    refreshState();
  }
}

async function confirmMove() {
  if (Date.now() - S.moveConfirmedAt < 120_000) return true;
  const ok = await confirmDialog("The hoop will move", "Keep your hands clear of the needle and the hoop.", "Move the hoop");
  if (ok) S.moveConfirmedAt = Date.now();
  return ok;
}

async function runAction(name, args = {}) {
  const moves = ["back", "rewind", "move_stitch", "jog", "move", "trace_rect", "trace_outline"];
  if (moves.includes(name) && !(await confirmMove())) return;
  try {
    await action(name, args);
    if (name.startsWith("trace")) toast("Outline sent. Press the trace button on the machine.");
  } catch { /* toast already shown */ }
}

async function openFile(file) {
  if (!file) return;
  try {
    S.file = await api("/api/design", {
      method: "POST", body: file, headers: { "X-Filename": encodeURIComponent(file.name) },
    });
    S.view = "file";
    await refreshState();
  } catch (err) {
    toast(err.message, true);
  }
}

async function sendDesign() {
  const s = S.state.status;
  let replace = false;
  if (s?.has_design && s.stitch > 0 && s.state !== STATE.COMPLETED && !S.state.design_on_machine) {
    replace = await confirmDialog("Replace the design on the machine?",
      `The machine is ${s.stitch.toLocaleString()} stitches into its current design. Sending this one replaces it.`, "Replace it");
    if (!replace) return;
  }
  try {
    S.state.upload = await api("/api/send", { method: "POST", body: { replace } });
    renderUpload();
  } catch (err) {
    toast(err.message, true);
  }
}

async function rotateDesign(quarterTurns) {
  try {
    S.file = await api("/api/design/rotate", {
      method: "POST", body: { quarter_turns: quarterTurns },
    });
    S.gotoPreview = null;
    render();
  } catch (err) {
    toast(err.message, true);
  }
}

function alertUser(g) {
  if (!S.notify) return;
  chime(g.level === "error" ? 3 : 2);
  if ("Notification" in window && Notification.permission === "granted" && document.hidden) {
    new Notification(g.title, { body: g.detail, tag: "airartist" });
  }
}

function chime(times = 2) {
  try {
    const ac = new (window.AudioContext || window.webkitAudioContext)();
    for (let i = 0; i < times; i++) {
      const o = ac.createOscillator();
      const gain = ac.createGain();
      o.frequency.value = 880;
      o.connect(gain).connect(ac.destination);
      const t = ac.currentTime + i * 0.35;
      gain.gain.setValueAtTime(0.0001, t);
      gain.gain.exponentialRampToValueAtTime(0.2, t + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.3);
      o.start(t);
      o.stop(t + 0.32);
    }
  } catch { /* audio not available */ }
}

function addLog(entry) {
  S.log.push(entry);
  if (S.log.length > 400) S.log.shift();
  const li = document.createElement("li");
  li.className = entry.level || "info";
  li.innerHTML = `<time></time><span></span>`;
  li.firstChild.textContent = entry.time || "";
  li.lastChild.textContent = entry.message;
  const ol = $("#log");
  ol.prepend(li);
  while (ol.children.length > 400) ol.lastChild.remove();
  $("#log-count").textContent = `(${S.log.filter((e) => e.level !== "debug").length})`;
}

async function openHistory() {
  const drawer = $("#drawer-history");
  drawer.hidden = false;
  const list = $("#history-list");
  list.innerHTML = `<li class="muted">Loading…</li>`;
  try {
    const items = await api("/api/history");
    if (!items.length) {
      list.innerHTML = `<li class="muted">Designs you send appear here.</li>`;
      return;
    }
    list.replaceChildren(...items.map((h) => {
      const li = document.createElement("li");
      li.innerHTML = `<div class="hmeta"><div class="hname"></div><div class="hsub"></div></div><button class="secondary small">Open</button>`;
      li.querySelector(".hname").textContent = h.name;
      li.querySelector(".hsub").textContent = `${h.sent_at} · ${h.width_mm} × ${h.height_mm} mm · ${h.stitches.toLocaleString()} stitches`;
      li.querySelector("button").onclick = async () => {
        try {
          S.file = await api("/api/history/open", { method: "POST", body: { id: h.id } });
          S.view = "file";
          drawer.hidden = true;
          refreshState();
        } catch (err) { toast(err.message, true); }
      };
      return li;
    }));
  } catch (err) {
    list.innerHTML = "";
    toast(err.message, true);
  }
}

// ------------------------------------------------------------------ wiring

function wire() {
  $("#btn-scan").onclick = scan;
  $("#form-connect").onsubmit = (e) => { e.preventDefault(); connectTo($("#input-host").value.trim()); };
  $("#btn-disconnect").onclick = () => api("/api/disconnect", { method: "POST" }).then(refreshState);
  $("#file-input").onchange = (e) => { openFile(e.target.files[0]); e.target.value = ""; };
  $("#btn-send").onclick = sendDesign;
  $("#rotate-left").onclick = () => rotateDesign(-1);
  $("#rotate-right").onclick = () => rotateDesign(1);

  const zone = $("#drop-zone");
  let depth = 0;
  zone.addEventListener("dragenter", (e) => { e.preventDefault(); depth++; zone.classList.add("dragging"); });
  zone.addEventListener("dragover", (e) => e.preventDefault());
  zone.addEventListener("dragleave", () => { if (--depth <= 0) { depth = 0; zone.classList.remove("dragging"); } });
  zone.addEventListener("drop", (e) => {
    e.preventDefault(); depth = 0; zone.classList.remove("dragging");
    openFile(e.dataTransfer.files[0]);
  });

  $$("#view-switch button").forEach((b) => (b.onclick = () => { S.view = b.dataset.view; render(); }));

  $$("[data-action]").forEach((b) => (b.onclick = () => {
    const name = b.dataset.action;
    runAction(name, name === "back" ? { stitches: 10 } : {});
  }));

  $$("#jog-step button").forEach((b) => (b.onclick = () => {
    S.jogStep = Number(b.dataset.step);
    $$("#jog-step button").forEach((x) => x.classList.toggle("active", x === b));
  }));
  $$("[data-jog]").forEach((b) => (b.onclick = () => {
    if (b.dataset.jog === "center") return runAction("move", { x: 0, y: 0 });
    const [dx, dy] = b.dataset.jog.split(",").map(Number);
    runAction("jog", { dx: dx * S.jogStep, dy: dy * S.jogStep });
  }));

  const range = $("#goto-range");
  const num = $("#goto-number");
  range.oninput = () => { S.gotoPreview = Number(range.value); num.value = range.value; draw(); };
  num.oninput = () => { S.gotoPreview = Number(num.value); range.value = num.value; draw(); };
  $("#btn-goto").onclick = async () => {
    const stitch = Number(num.value);
    await runAction("move_stitch", { stitch });
    S.gotoPreview = null;
    render();
  };
  range.onchange = () => {}; // keep preview until "Go"
  num.onblur = () => {};

  $("#btn-notify").onclick = async () => {
    S.notify = !S.notify;
    if (S.notify && "Notification" in window && Notification.permission === "default") {
      await Notification.requestPermission();
    }
    if (S.notify) chime(1);
    localStorage.setItem("notify", S.notify ? "1" : "0");
    renderHeader();
  };

  $("#btn-history").onclick = openHistory;
  $("#btn-machine-info").onclick = () => {
    if (!S.state?.connected) return toast("Connect to the machine first.");
    $("#drawer-machine").hidden = false;
  };
  $$("[data-close]").forEach((b) => (b.onclick = () => (b.closest(".drawer").hidden = true)));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") $$(".drawer").forEach((d) => (d.hidden = true));
  });

  $("#toggle-buzzer").onchange = (e) => action("buzzer", { on: e.target.checked }).catch(() => (e.target.checked = !e.target.checked));
  $("#btn-stats").onclick = async () => {
    const r = await action("stats");
    const hm = (m) => `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, "0")} min`;
    $("#stats-text").textContent = `Switched on for ${hm(r.power_on_minutes)}, sewing for ${hm(r.drive_minutes)}.`;
  };
  $("#btn-clear").onclick = async () => {
    if (await confirmDialog("Clear the machine's memory?", "The design on the machine will be removed.", "Clear")) action("clear");
  };
  $("#btn-open-machine").onclick = async () => {
    const res = await fetch("/api/design.jef?source=machine");
    if (!res.ok) return toast("No design on the machine.", true);
    const blob = await res.blob();
    openFile(new File([blob], "design-from-machine.jef"));
  };
  $("#link-machine-jef").onclick = (e) => { if (!S.machine) e.preventDefault(); };
  $("#form-wifi").onsubmit = async (e) => {
    e.preventDefault();
    const ssid = $("#wifi-ssid").value.trim();
    if (!ssid) return toast("Enter the network name.", true);
    if (await confirmDialog("Join another Wi-Fi network?",
      `The machine will disconnect and try to join “${ssid}”. Make sure the name and password are right.`, "Join network")) {
      action("wifi_client", { ssid, password: $("#wifi-pass").value }).then(() => toast("The machine is switching networks."));
    }
  };
  $("#btn-wifi-ap").onclick = async () => {
    if (await confirmDialog("Switch to access-point mode?",
      "The machine will leave this network and start its own JANOME-XX-XX-XX Wi-Fi network (password 12345678).", "Switch")) {
      action("wifi_ap").then(() => toast("The machine is switching to access-point mode."));
    }
  };
  $("#log-debug").onchange = (e) => $("#log").classList.toggle("show-debug", e.target.checked);

  new ResizeObserver(() => draw()).observe($(".preview-wrap"));
}

wire();
connectEvents();
