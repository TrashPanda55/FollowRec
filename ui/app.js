"use strict";
// FollowRec window logic. Python owns all state; this page renders api.poll() results and
// sends user actions back through window.pywebview.api. Open with ?mock=<state> to preview
// the page in a plain browser without Python.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const app = $("#app");

let api = null;
let settings = null;
let hotkey = "Ctrl+Alt+R";
let last = { state: "starting" };
let reviewKey = null;
let trim = { start: 0, end: 0, dur: 0 };
let backgrounds = {};

// ------------------------------------------------------------------ helpers
function fmtClock(s) {
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
}
function fmtShort(s) {
  s = Math.max(0, s);
  const m = Math.floor(s / 60), sec = s - m * 60;
  return `${m}:${sec.toFixed(1).padStart(4, "0")}`;
}
function fmtEta(s) {
  if (s == null) return "Estimating time left";
  if (s < 60) return `About ${Math.max(1, Math.round(s))} s left`;
  return `About ${Math.round(s / 60)} min left`;
}
function kbd(text) {
  return text.split("+").map(k => `<kbd>${k}</kbd>`).join("+");
}
function get(path) {
  return path.split(".").reduce((o, k) => (o == null ? o : o[k]), settings);
}

// ------------------------------------------------------------------ settings UI
async function setSetting(key, value) {
  const res = await api.set(key, value);
  if (res && res.ok) {
    settings = res.settings;
    renderSettings();
  } else if (res) {
    toast({ id: "e" + Date.now(), kind: "error", text: res.error });
  }
}

function renderSettings() {
  if (!settings) return;
  $$(".switch[data-key]").forEach(sw => sw.setAttribute("aria-checked", String(!!get(sw.dataset.key))));
  $$("[data-needs]").forEach(el => {
    if (get(el.dataset.needs)) el.removeAttribute("data-off"); else el.setAttribute("data-off", "");
  });
  const fx = settings.effects;
  $$("#zoom-level [data-zoom]").forEach(b => b.setAttribute("aria-checked", String(Math.abs(+b.dataset.zoom - fx.zoom) < 0.01)));
  $("#cursor-size").value = fx.cursor_size;
  $("#cursor-size-out").textContent = `${(+fx.cursor_size).toFixed(2).replace(/\.?0+$/, "")}×`;
  $$("#swatches .swatch").forEach(s => s.setAttribute("aria-checked", String(s.dataset.bg === fx.background_style)));
  $$(".corners [data-corner]").forEach(b => b.setAttribute("aria-checked", String(b.dataset.corner === fx.webcam_corner)));
  $("#mic-device").value = settings.mic_device;
  $("#monitor").value = settings.monitor;
  $("#out-dir").textContent = settings.out_dir;
  $("#out-dir").title = settings.out_dir;
  renderBackground(fx);
}

// Show the chosen background where people look: the swatch preview and the review player.
function renderBackground(fx) {
  const pair = backgrounds[fx.background_style] || Object.values(backgrounds)[0];
  if (pair) {
    document.documentElement.style.setProperty("--bg-a", pair[0]);
    document.documentElement.style.setProperty("--bg-b", pair[1]);
  }
  $("#bg-name").textContent = fx.background_style;
  $("#stage").classList.toggle("framed", !!fx.background);
}

function buildSwatches(bgs) {
  backgrounds = bgs;
  const wrap = $("#swatches");
  wrap.innerHTML = "";
  Object.entries(bgs).forEach(([name, [a, b]]) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "swatch";
    btn.setAttribute("role", "radio");
    btn.setAttribute("aria-label", name[0].toUpperCase() + name.slice(1));
    btn.title = btn.getAttribute("aria-label");
    btn.dataset.bg = name;
    btn.style.background = `linear-gradient(135deg, ${a}, ${b})`;
    btn.addEventListener("click", () => setSetting("effects.background_style", name));
    wrap.append(btn);
  });
}

function buildMics(mics) {
  const sel = $("#mic-device");
  sel.innerHTML = "";
  const opts = [["", "Default microphone"], ...mics.map(m => [m, m])];
  if (settings.mic_device && !mics.includes(settings.mic_device)) opts.push([settings.mic_device, settings.mic_device + " (not found)"]);
  for (const [v, t] of opts) sel.add(new Option(t, v));
}

function buildMonitors(mons) {
  const sel = $("#monitor");
  const key = JSON.stringify(mons);
  if (sel.dataset.key === key) return;
  sel.dataset.key = key;
  sel.innerHTML = "";
  sel.add(new Option("Follow the cursor", ""));
  for (const m of mons) sel.add(new Option(`Only ${m.label}, ${m.size}`, m.device));
  if (settings && settings.monitor && !mons.some(m => m.device === settings.monitor)) {
    sel.add(new Option("Saved monitor (not connected)", settings.monitor));
  }
  if (settings) sel.value = settings.monitor;
}

function wireSettings() {
  $$(".switch[data-key]").forEach(sw => sw.addEventListener("click", () => setSetting(sw.dataset.key, sw.getAttribute("aria-checked") !== "true")));
  $$("#zoom-level [data-zoom]").forEach(b => b.addEventListener("click", () => setSetting("effects.zoom", +b.dataset.zoom)));
  $$(".corners [data-corner]").forEach(b => b.addEventListener("click", () => setSetting("effects.webcam_corner", b.dataset.corner)));
  const size = $("#cursor-size");
  size.addEventListener("input", () => { $("#cursor-size-out").textContent = `${(+size.value).toFixed(2).replace(/\.?0+$/, "")}×`; });
  size.addEventListener("change", () => setSetting("effects.cursor_size", +size.value));
  $("#mic-device").addEventListener("change", e => setSetting("mic_device", e.target.value));
  $("#monitor").addEventListener("change", e => setSetting("monitor", e.target.value));
  $("#change-folder").addEventListener("click", async () => {
    const before = settings.out_dir;
    const res = await api.choose_folder();
    if (res && res.settings) {
      settings = res.settings;
      renderSettings();
      if (settings.out_dir !== before) toast({ id: "f" + Date.now(), kind: "success", text: `Videos now save to ${settings.out_dir}` });
    }
  });
  $("#open-folder").addEventListener("click", () => api.open_folder());
  $("#play-last").addEventListener("click", () => api.play_last());
  $("#rec").addEventListener("click", () => api.toggle());
  $("#cancel-render").addEventListener("click", () => api.cancel_render());
  // Radio groups move with the arrow keys.
  $$('[role="radiogroup"]').forEach(group => group.addEventListener("keydown", e => {
    const items = $$('[role="radio"]', group);
    const i = items.indexOf(document.activeElement);
    if (i < 0) return;
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (!step) return;
    e.preventDefault();
    const next = items[(i + step + items.length) % items.length];
    next.focus();
    next.click();
  }));
}

// ------------------------------------------------------------------ status rendering
function render(s) {
  const prev = last;
  last = s;
  app.dataset.state = s.state;
  const view = s.state === "review" && s.review ? "review" : "main";
  if (app.dataset.view !== view) switchView(view, s);
  buildMonitors(s.monitors || []);

  const rec = $("#rec"), title = $("#hero-title"), sub = $("#hero-sub");
  const pill = { starting: "Starting", ready: "Ready", arming: "Starting", recording: "Recording",
    saving: "Saving", review: "Review", rendering: "Saving video", fatal: "Can't record" }[s.state] || s.state;
  $("#pill-text").textContent = s.closing ? "Closing" : pill;
  rec.disabled = !["ready", "recording"].includes(s.state);
  rec.setAttribute("aria-label", s.state === "recording" ? "Stop recording" : "Start recording");
  $("#meter").hidden = true;
  $("#progress").hidden = true;
  title.classList.remove("fatal-text");

  switch (s.state) {
    case "starting":
      title.textContent = "Starting up";
      sub.textContent = "Finding your monitors";
      break;
    case "ready": {
      title.textContent = "Start recording";
      const where = settings && settings.monitor ? "on one monitor" : "follows your cursor";
      sub.innerHTML = s.hotkey_error ? "Click the button to start" : `${kbd(hotkey)} from anywhere, ${where}`;
      break;
    }
    case "arming":
      title.textContent = "Starting…";
      sub.textContent = "Opening capture" + (settings && (settings.mic || settings.webcam) ? ", microphone and camera" : "");
      break;
    case "recording": {
      const st = s.status || {};
      title.textContent = fmtClock(st.elapsed || 0);
      const bits = [st.monitor_index ? `Monitor ${st.monitor_index}` : "Recording"];
      if (st.dropped) bits.push(`${st.dropped} frames repeated`);
      if (st.webcam === "starting") bits.push("camera starting");
      if (st.webcam === "error") bits.push("camera unavailable");
      sub.innerHTML = `${bits.join(" · ")} · ${kbd(hotkey)} stops`;
      if (st.mic_level != null) {
        $("#meter").hidden = false;
        $("#meter-fill").style.transform = `scaleX(${Math.min(1, Math.sqrt(st.mic_level) * 1.2).toFixed(3)})`;
      }
      break;
    }
    case "saving":
      title.textContent = "Finishing recording…";
      sub.textContent = "Writing the last frames";
      break;
    case "rendering": {
      const r = s.render || { progress: 0 };
      title.textContent = `Saving video ${Math.floor(r.progress * 100)}%`;
      sub.textContent = `${fmtEta(r.eta)} · ${r.file || ""}`;
      $("#progress").hidden = false;
      $("#bar-fill").style.transform = `scaleX(${r.progress.toFixed(3)})`;
      break;
    }
    case "fatal":
      title.textContent = "FollowRec can't record";
      title.classList.add("fatal-text");
      sub.textContent = s.fatal;
      sub.title = s.fatal;
      break;
  }
  const locked = ["arming", "recording", "saving"].includes(s.state);
  $$("[data-lock-recording]").forEach(el => { el.disabled = locked; });
  $("#play-last").disabled = !s.last;
  $("#play-last").title = s.last ? `Play ${s.last}` : "No recording yet";
  (s.toasts || []).forEach(toast);
  if (prev.state !== s.state && s.state === "ready" && prev.state === "rendering") $("#rec").focus({ preventScroll: true });
}

function switchView(view, s) {
  app.dataset.view = view;
  const fx = $("#effects");
  $("#view-main").hidden = view !== "main";
  $("#view-review").hidden = view !== "review";
  if (view === "review") {
    $("#effects-review").append(fx);
    openReview(s.review);
  } else {
    $("#effects-home").append(fx);
    const v = $("#video");
    v.pause();
    v.removeAttribute("src");
    v.load();
    reviewKey = null;
  }
}

// ------------------------------------------------------------------ toasts
const shownToasts = new Set();
function toast(t) {
  if (shownToasts.has(t.id)) return;
  shownToasts.add(t.id);
  const el = document.createElement("div");
  el.className = "toast";
  el.dataset.kind = t.kind || "info";
  el.setAttribute("role", t.kind === "error" ? "alert" : "status");
  const text = document.createElement("span");
  text.className = "toast-text";
  text.textContent = t.text;
  el.append(text);
  if (t.action === "show") {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn small";
    b.textContent = "Show in folder";
    b.addEventListener("click", () => { api.show_last(); el.remove(); });
    el.append(b);
  }
  const close = document.createElement("button");
  close.type = "button";
  close.className = "close";
  close.setAttribute("aria-label", "Dismiss");
  close.innerHTML = '<svg class="ico"><use href="#i-x"/></svg>';
  close.addEventListener("click", () => el.remove());
  el.append(close);
  $("#toasts").append(el);
  const toasts = $$("#toasts .toast");
  if (toasts.length > 3) toasts[0].remove();
  if (t.kind !== "error") setTimeout(() => el.remove(), t.action ? 8000 : 4500);
}

// ------------------------------------------------------------------ review and trim
const video = $("#video");
const timeline = $("#timeline");

function openReview(rv) {
  if (!rv || reviewKey === rv.url) return;
  reviewKey = rv.url;
  trim = { start: 0, end: rv.duration, dur: rv.duration };
  video.src = rv.url;
  const clicks = rv.clicks.length;
  $("#rv-meta").textContent = `${fmtShort(rv.duration)} recorded · ${clicks} click${clicks === 1 ? "" : "s"}`;
  const track = $("#tl-track");
  track.innerHTML = "";
  for (const seg of rv.monitors) {
    const d = document.createElement("div");
    d.className = "tl-seg";
    d.style.width = `${((seg.end - seg.start) / rv.duration) * 100}%`;
    d.textContent = seg.label.replace("#", "Monitor ");
    track.append(d);
  }
  $$(".tl-click", timeline).forEach(e => e.remove());
  for (const c of rv.clicks) {
    const tick = document.createElement("div");
    tick.className = "tl-click";
    tick.style.left = `${(c / rv.duration) * 100}%`;
    timeline.append(tick);
  }
  drawTrim();
  setTimeout(() => $("#big-play").focus({ preventScroll: true }), 50);
}

function drawTrim() {
  const pct = t => `${(t / (trim.dur || 1)) * 100}%`;
  $("#h-in").style.left = pct(trim.start);
  $("#h-out").style.left = pct(trim.end);
  $("#tl-sel").style.left = pct(trim.start);
  $("#tl-sel").style.width = `${((trim.end - trim.start) / (trim.dur || 1)) * 100}%`;
  $("#tl-shade-l").style.width = pct(trim.start);
  $("#tl-shade-r").style.width = `${((trim.dur - trim.end) / (trim.dur || 1)) * 100}%`;
  $("#t-len").textContent = fmtShort(trim.end - trim.start);
  $("#h-in").setAttribute("aria-valuetext", fmtShort(trim.start));
  $("#h-out").setAttribute("aria-valuetext", fmtShort(trim.end));
  drawHead();
}

function drawHead() {
  const t = video.currentTime || 0;
  $("#tl-head").style.left = `${(t / (trim.dur || 1)) * 100}%`;
  $("#t-cur").textContent = fmtShort(t);
}

const MIN_LEN = 0.5;
function setIn(t) { trim.start = Math.min(Math.max(0, t), trim.end - MIN_LEN); drawTrim(); }
function setOut(t) { trim.end = Math.max(Math.min(trim.dur, t), trim.start + MIN_LEN); drawTrim(); }
function timeAt(clientX) {
  const r = timeline.getBoundingClientRect();
  return Math.min(1, Math.max(0, (clientX - r.left) / r.width)) * trim.dur;
}
function seek(t) { video.currentTime = Math.min(Math.max(0, t), trim.dur); drawHead(); }

function dragHandle(el, setter) {
  el.addEventListener("pointerdown", e => {
    e.stopPropagation();
    el.setPointerCapture(e.pointerId);
    const move = ev => { setter(timeAt(ev.clientX)); seek(setter === setIn ? trim.start : trim.end); };
    const up = () => { el.removeEventListener("pointermove", move); el.removeEventListener("pointerup", up); };
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", up);
  });
  el.addEventListener("keydown", e => {
    const step = e.shiftKey ? 1 : 0.1;
    const cur = setter === setIn ? trim.start : trim.end;
    if (e.key === "ArrowLeft") { e.preventDefault(); setter(cur - step); seek(setter === setIn ? trim.start : trim.end); }
    if (e.key === "ArrowRight") { e.preventDefault(); setter(cur + step); seek(setter === setIn ? trim.start : trim.end); }
  });
}
dragHandle($("#h-in"), setIn);
dragHandle($("#h-out"), setOut);

timeline.addEventListener("pointerdown", e => {
  timeline.setPointerCapture(e.pointerId);
  seek(timeAt(e.clientX));
  const move = ev => seek(timeAt(ev.clientX));
  const up = () => { timeline.removeEventListener("pointermove", move); timeline.removeEventListener("pointerup", up); };
  timeline.addEventListener("pointermove", move);
  timeline.addEventListener("pointerup", up);
});

function togglePlay() {
  if (video.paused) {
    if (video.currentTime < trim.start || video.currentTime >= trim.end - 0.05) video.currentTime = trim.start;
    video.play();
  } else {
    video.pause();
  }
}
function syncPlay() {
  const playing = !video.paused;
  $(".player").classList.toggle("playing", playing);
  const label = playing ? "Pause" : "Play";
  $("#play").setAttribute("aria-label", label);
  $("#big-play").setAttribute("aria-label", label);
  $("#play use").setAttribute("href", playing ? "#i-pause" : "#i-play");
}
video.addEventListener("play", syncPlay);
video.addEventListener("pause", syncPlay);
video.addEventListener("timeupdate", () => {
  if (!video.paused && video.currentTime >= trim.end) { video.pause(); video.currentTime = trim.end; }
  drawHead();
});
video.addEventListener("click", togglePlay);
$("#play").addEventListener("click", togglePlay);
$("#big-play").addEventListener("click", togglePlay);
$("#export").addEventListener("click", () => { video.pause(); api.export(trim.start, trim.end); });
$("#discard").addEventListener("click", () => {
  if (confirm("Discard this recording? It won't be saved.")) { video.pause(); api.discard(); }
});

document.addEventListener("keydown", e => {
  if (app.dataset.view !== "review") return;
  const tag = (document.activeElement && document.activeElement.tagName) || "";
  if (["INPUT", "SELECT", "TEXTAREA"].includes(tag)) return;
  if (e.key === " " && !["BUTTON"].includes(tag)) { e.preventDefault(); togglePlay(); }
  else if (e.key === "i" || e.key === "I") setIn(video.currentTime);
  else if (e.key === "o" || e.key === "O") setOut(video.currentTime);
});

// ------------------------------------------------------------------ boot
async function boot(bridge) {
  api = bridge;
  wireSettings();
  const init = await api.init();
  settings = init.settings;
  hotkey = init.hotkey;
  buildSwatches(init.backgrounds);
  buildMics(init.mics);
  renderSettings();
  if (init.hotkey_error) {
    toast({ id: "hk", kind: "warn", text: `The ${init.hotkey} shortcut is taken by another app. Use the button instead.` });
  }
  const loop = async () => {
    try {
      const s = await api.poll();
      s.hotkey_error = init.hotkey_error;
      render(s);
    } catch (err) {
      console.error(err);
    }
    const fast = ["recording", "rendering", "arming", "saving"].includes(last.state);
    setTimeout(loop, fast ? 200 : 400);
  };
  loop();
}

if (window.pywebview && window.pywebview.api) boot(window.pywebview.api);
else window.addEventListener("pywebviewready", () => boot(window.pywebview.api));

// Browser preview without Python: index.html?mock=ready|recording|rendering|review
const mockState = new URLSearchParams(location.search).get("mock");
if (mockState) setTimeout(() => { if (!api) boot(makeMock(mockState)); }, 200);

function makeMock(state) {
  const s = {
    effects: { auto_zoom: true, zoom: 1.8, smooth_cursor: true, cursor_size: 1.5, click_rings: true,
      hide_idle_cursor: true, background: true, background_style: "indigo", show_keys: true, webcam_corner: "br", webcam_size: 260 },
    mic: true, mic_device: "", webcam: false, webcam_index: 0, review: true, minimize: false, monitor: "",
    out_dir: "C:\\Users\\you\\Videos\\FollowRec",
  };
  const t0 = Date.now();
  const set = (obj, path, v) => { const k = path.split("."); let o = obj; while (k.length > 1) o = o[k.shift()]; o[k[0]] = v; };
  return {
    init: async () => ({ settings: s, hotkey: "Ctrl+Alt+R", hotkey_error: "", mics: ["Microphone Array (Intel® Smart Sound Technology for Digital Microphones)"],
      backgrounds: { indigo: ["#1e1b4b", "#6d28d9"], ocean: ["#082f49", "#0e7490"], forest: ["#052e16", "#4d7c0f"], ember: ["#450a0a", "#c2410c"], graphite: ["#0a0a0a", "#3f3f46"], paper: ["#f4f4f5", "#d4d4d8"] }, last: "" }),
    poll: async () => ({ state, monitors: [{ device: "a", label: "Monitor 1", size: "1920×1080" }, { device: "b", label: "Monitor 2 (main)", size: "1920×1200" }],
      status: { elapsed: (Date.now() - t0) / 1000 + 83, monitor_index: 2, dropped: 0, mic_level: 0.1 + Math.random() * 0.2, webcam: null },
      render: { progress: ((Date.now() - t0) / 30000) % 1, eta: 24, file: "FollowRec_2026-12-16_09-12-44.mp4" },
      review: { url: "", duration: 42.3, fps: 30, clicks: [3.2, 8.9, 9.4, 21.0, 33.3], monitors: [{ start: 0, end: 14, label: "#2" }, { start: 14, end: 30, label: "#1" }, { start: 30, end: 42.3, label: "#2" }] },
      toasts: [], last: "FollowRec_2026-12-16_08-40-02.mp4", fatal: "" }),
    set: async (k, v) => { set(s, k, v); return { ok: true, settings: s }; },
    toggle: async () => {}, export: async () => {}, discard: async () => {}, cancel_render: async () => {},
    open_folder: async () => {}, play_last: async () => {}, show_last: async () => {}, choose_folder: async () => ({ settings: s }),
  };
}
