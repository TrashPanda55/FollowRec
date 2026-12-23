"use strict";
// FollowRec window logic. Python owns all state; this page renders api.poll() results and
// sends user actions back through window.pywebview.api. Open with ?mock=<state> to preview
// the page in a plain browser without Python.

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const app = $("#app");

let api = null;
let settings = null;
let hotkeys = { start: "Ctrl+Alt+R", stop: "Ctrl+Alt+R", mute: "Ctrl+Alt+M" };
let hotkeyErrors = {};
let listening = null; // shortcut name being recorded
let last = { state: "starting" };
let reviewKey = null;
let trim = { start: 0, end: 0, dur: 0 };
let backgrounds = {};
let appVersion = "";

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
  const size = $("#cursor-size"), sv = String(+fx.cursor_size);
  if (![...size.options].some(o => o.value === sv)) size.add(new Option(`${sv}×`, sv));
  size.value = sv;
  const cd = settings.countdown;
  $("#cd-value").textContent = cd ? `${cd} s` : "Off";
  $("#cd-down").disabled = cd <= 0;
  $("#cd-up").disabled = cd >= 10;
  $$("#swatches .swatch").forEach(s => s.setAttribute("aria-checked", String(s.dataset.bg === fx.background_style)));
  $$(".corners [data-corner]").forEach(b => b.setAttribute("aria-checked", String(b.dataset.corner === fx.webcam_corner)));
  $("#mic-device").value = settings.mic_device;
  $("#monitor").value = settings.monitor;
  $("#out-dir").textContent = settings.out_dir;
  $("#out-dir").title = settings.out_dir;
  renderBackground(fx);
  renderHotkeys();
  previewSettingsChanged();
}

function renderHotkeys() {
  $$("[data-hk-btn]").forEach(b => {
    const name = b.dataset.hkBtn;
    if (listening === name) return;
    const label = hotkeys[name];
    b.textContent = label || "Not set";
    b.classList.toggle("empty", !label);
    b.classList.remove("listening");
    b.setAttribute("aria-label", `${$("#l-hk-" + name).textContent}: ${label || "not set"}. Click to change.`);
    $("#e-hk-" + name).textContent = hotkeyErrors[name] || "";
  });
}

// Shortcut recorder: click a keycap, press keys. Global shortcuts are paused meanwhile so
// pressing the current combination doesn't start a recording.
const CODE_KEYS = { Space: "space", Insert: "insert", Delete: "delete", Home: "home", End: "end",
  PageUp: "pageup", PageDown: "pagedown", Pause: "pause", ScrollLock: "scrolllock", PrintScreen: "printscreen" };
function keyName(e) {
  if (/^Key[A-Z]$/.test(e.code)) return e.code.slice(3).toLowerCase();
  if (/^Digit\d$/.test(e.code)) return e.code.slice(5);
  if (/^F([1-9]|1\d|2[0-4])$/.test(e.code)) return e.code.toLowerCase();
  return CODE_KEYS[e.code] || null;
}
function startListening(name) {
  stopListening(false);
  listening = name;
  const b = $(`[data-hk-btn="${name}"]`);
  b.classList.add("listening");
  b.classList.remove("empty");
  b.textContent = "Press keys…";
  api.pause_hotkeys(true);
}
function stopListening(resume = true) {
  if (!listening) return;
  listening = null;
  if (resume) api.pause_hotkeys(false);
  renderHotkeys();
}
async function saveHotkey(name, spec) {
  listening = null;
  const res = await api.set_hotkey(name, spec);
  if (res && res.ok) {
    settings = res.settings;
    hotkeys = res.hotkeys;
    hotkeyErrors = res.hotkey_errors || {};
  } else if (res) {
    toast({ id: "hk" + Date.now(), kind: "error", text: res.error });
  }
  renderSettings();
  $(`[data-hk-btn="${name}"]`).focus({ preventScroll: true });
}
document.addEventListener("keydown", e => {
  if (!listening) return;
  if (e.key === "Tab") { stopListening(); return; }
  e.preventDefault();
  e.stopPropagation();
  const name = listening;
  if (e.key === "Escape") { stopListening(); return; }
  if ((e.key === "Backspace" || e.key === "Delete") && !e.ctrlKey && !e.altKey && !e.shiftKey) { saveHotkey(name, ""); return; }
  const mods = [e.ctrlKey && "ctrl", e.altKey && "alt", e.shiftKey && "shift", e.metaKey && "win"].filter(Boolean);
  const key = keyName(e);
  const b = $(`[data-hk-btn="${name}"]`);
  if (!key) { // a modifier on its own: show what's held so far
    b.textContent = mods.length ? mods.map(m => m[0].toUpperCase() + m.slice(1)).join("+") + "+…" : "Press keys…";
    return;
  }
  saveHotkey(name, [...mods, key].join("+"));
}, true);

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
  $("#cursor-size").addEventListener("change", e => setSetting("effects.cursor_size", +e.target.value));
  $("#cd-down").addEventListener("click", () => setSetting("countdown", Math.max(0, settings.countdown - 1)));
  $("#cd-up").addEventListener("click", () => setSetting("countdown", Math.min(10, settings.countdown + 1)));
  $$("[data-hk-btn]").forEach(b => {
    b.addEventListener("click", () => (listening === b.dataset.hkBtn ? stopListening() : startListening(b.dataset.hkBtn)));
    b.addEventListener("blur", () => { if (listening === b.dataset.hkBtn) stopListening(); });
  });
  $("#mute").addEventListener("click", () => api.toggle_mute());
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
  $("#copy-last").addEventListener("click", () => api.copy_last());
  $("#rec").addEventListener("click", () => api.toggle());
  $("#up-install").addEventListener("click", () => api.install_update());
  $("#up-later").addEventListener("click", () => api.dismiss_update());
  $("#up-skip").addEventListener("click", () => api.skip_update());
  $("#up-notes").addEventListener("click", () => api.open_release());
  $("#upd-now").addEventListener("click", () => {
    if (last.update && last.update.state === "available") api.install_update(); else api.check_updates();
  });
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
  if (s.hotkeys && JSON.stringify([s.hotkeys, s.hotkey_errors]) !== JSON.stringify([hotkeys, hotkeyErrors])) {
    hotkeys = s.hotkeys;
    hotkeyErrors = s.hotkey_errors || {};
    renderHotkeys();
  }

  const rec = $("#rec"), title = $("#hero-title"), sub = $("#hero-sub");
  rec.disabled = !["ready", "recording", "countdown"].includes(s.state);
  rec.setAttribute("aria-label", s.state === "recording" ? "Stop recording" : s.state === "countdown" ? "Cancel countdown" : "Start recording");
  $("#meter").hidden = true;
  const mute = $("#mute");
  mute.hidden = !(settings && settings.mic && ["countdown", "arming", "recording"].includes(s.state));
  mute.setAttribute("aria-pressed", String(!!s.muted));
  mute.setAttribute("aria-label", s.muted ? "Unmute microphone" : "Mute microphone");
  $("#mute use").setAttribute("href", s.muted ? "#i-mic-off" : "#i-mic");
  mute.title = (s.muted ? "Unmute" : "Mute") + (hotkeys.mute ? ` (${hotkeys.mute})` : "");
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
      sub.innerHTML = hotkeys.start && !hotkeyErrors.start ? `${kbd(hotkeys.start)} from anywhere, ${where}` : `Click the button to start, ${where}`;
      break;
    }
    case "countdown":
      title.textContent = `Starting in ${s.countdown || 1}`;
      sub.innerHTML = hotkeys.stop ? `${kbd(hotkeys.stop)} or the button cancels` : "The button cancels";
      break;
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
      if (s.muted) bits.push("mic muted");
      sub.innerHTML = bits.join(" · ") + (hotkeys.stop ? ` · ${kbd(hotkeys.stop)} stops` : "");
      if (st.mic_level != null) {
        $("#meter").hidden = false;
        $("#meter").classList.toggle("muted", !!s.muted);
        $("#meter-fill").style.transform = `scaleX(${s.muted ? 0 : Math.min(1, Math.sqrt(st.mic_level) * 1.2).toFixed(3)})`;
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
    case "updating":
      title.textContent = "Updating…";
      sub.textContent = "FollowRec restarts in a moment";
      break;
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
  $("#copy-last").disabled = !s.last;
  $("#copy-last").title = s.last ? `Copy ${s.last} to paste into a chat, an email or a folder` : "No recording yet";
  renderUpdate(s.update);
  (s.toasts || []).forEach(toast);
  if (prev.state !== s.state && s.state === "ready" && prev.state === "rendering") $("#rec").focus({ preventScroll: true });
}

function setText(el, text) {
  if (el.textContent !== text) el.textContent = text;
}

function ago(t) {
  const m = Math.round((Date.now() / 1000 - t) / 60);
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  return h < 24 ? `${h} h ago` : `${Math.round(h / 24)} d ago`;
}

function renderUpdate(u) {
  u = u || { state: "idle" };
  const busy = u.state === "downloading" || u.state === "installing";
  const banner = $("#update");
  banner.hidden = !(u.show && (u.state === "available" || busy));
  if (!banner.hidden) {
    const install = $("#up-install"), later = $("#up-later"), msg = $("#up-msg"), sub = $("#up-sub");
    const p = u.state === "installing" ? 1 : u.progress || 0;
    setText($("#up-title"), u.state === "downloading" ? `Downloading FollowRec ${u.version}`
      : u.state === "installing" ? `Installing FollowRec ${u.version}` : `FollowRec ${u.version} is available`);
    $("#up-bar").hidden = !busy;
    $("#up-fill").style.transform = `scaleX(${p.toFixed(3)})`;
    install.hidden = busy;
    later.hidden = u.state === "installing";
    setText(later, busy ? "Cancel" : "Later");
    setText(install, u.blocked ? "Download" : u.error ? "Try again" : "Update");
    install.title = u.blocked || "";
    $("#up-links").hidden = busy || !!u.error;
    setText($("#up-size"), u.size_mb ? ` · ${u.size_mb} MB` : "");
    if (u.error) sub.dataset.kind = "error"; else delete sub.dataset.kind;
    setText(msg, u.state === "downloading" ? `${Math.floor(p * 100)}% of ${u.size_mb} MB`
      : u.state === "installing" ? "FollowRec restarts in a moment" : u.error || "");
  }
  // Updates card
  const now = $("#upd-now");
  now.disabled = u.state === "checking" || busy;
  setText(now, u.state === "available" ? `Update to ${u.version}` : "Check now");
  const checked = settings && settings.last_update_check;
  const status = {
    checking: "Checking…",
    current: "Up to date",
    available: `Version ${u.version} is available`,
    downloading: `Downloading ${u.version}…`,
    installing: `Installing ${u.version}…`,
    error: u.error || "Couldn't check for updates",
  }[u.state] || (checked ? `Last checked ${ago(checked)}` : "Not checked yet");
  setText($("#upd-status"), status);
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
    closePreview();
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
  closePreview();
  loadPreview(true);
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

// ------------------------------------------------------------------ live effects preview
// Python sends the same per-frame plans the export uses (camera, cursor, opacity, clicks,
// shortcuts); this draws them over the video on a canvas in 1920x1080 output space, mirroring
// polish.Renderer.compose. Settings that only change drawing redraw at once; the ones that
// change a plan (zoom, smoothing, idle hide) fetch a new plan.
const FULL_W = 1920, FULL_H = 1080;
// Output size: 1920x1080 with a background; without one, the recorded display's own size.
let OUT_W = FULL_W, OUT_H = FULL_H;
const canvas = $("#canvas");
const ctx = canvas.getContext("2d");
const camVideo = $("#cam-video");
const pv = { plan: null, sprites: {}, images: {}, planKey: "", bgCache: new Map(), loading: false, session: null };

function planKey(fx) {
  return [fx.auto_zoom, fx.zoom, fx.smooth_cursor, fx.hide_idle_cursor].join("|");
}

async function loadPreview(withSprites) {
  if (!api.preview || !settings) return;
  const session = reviewKey;
  const key = planKey(settings.effects);
  pv.planKey = key;
  const res = await api.preview(withSprites);
  if (session !== reviewKey || key !== pv.planKey) return; // superseded
  if (!res || res.error || !res.plan) {
    if (res && res.error) console.warn("preview:", res.error);
    $("#stage").classList.remove("live");
    return;
  }
  pv.plan = res.plan;
  if (withSprites) {
    pv.sprites = res.sprites || {};
    pv.images = {};
    for (const [k, s] of Object.entries(pv.sprites)) {
      const img = new Image(); img.src = s.img; img.onload = () => drawPreview();
      const inv = s.inv ? Object.assign(new Image(), { src: s.inv }) : null;
      pv.images[k] = { img, inv };
    }
    if (res.webcam) { camVideo.src = res.webcam; } else { camVideo.removeAttribute("src"); camVideo.load(); }
  }
  $("#stage").classList.add("live");
  sizeCanvas();
  drawPreview();
}

// Match the stage's shape and the drawing space to the size the export will have.
function applyOutSize(fx) {
  const [w, h] = fx.background || !pv.plan || !pv.plan.native ? [FULL_W, FULL_H] : pv.plan.native;
  if (w === OUT_W && h === OUT_H) return;
  OUT_W = w; OUT_H = h;
  $("#stage").style.setProperty("--ar", String(w / h));
  pv.bgCache.clear();
  sizeCanvas();
}
const outScale = () => Math.min(OUT_W / FULL_W, OUT_H / FULL_H);  // webcam and badge size

function closePreview() {
  OUT_W = FULL_W; OUT_H = FULL_H;
  $("#stage").style.removeProperty("--ar");
  pv.plan = null; pv.sprites = {}; pv.images = {}; pv.planKey = "";
  $("#stage").classList.remove("live");
  camVideo.pause(); camVideo.removeAttribute("src"); camVideo.load();
}

// Called from renderSettings: redraw, or refetch the plan if a plan setting changed.
function previewSettingsChanged() {
  if (!reviewKey || !settings) return;
  if (pv.plan && planKey(settings.effects) !== pv.planKey) loadPreview(false);
  else drawPreview();
}

function sizeCanvas() {
  const r = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(1, Math.round(r.width * dpr)), h = Math.max(1, Math.round(r.height * dpr));
  if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
}
new ResizeObserver(() => { if (pv.plan) { sizeCanvas(); drawPreview(); } }).observe(canvas);

function letterbox(w, h, ow, oh) {
  const s = Math.min(ow / w, oh / h);
  const nw = Math.min(ow, Math.round(w * s)), nh = Math.min(oh, Math.round(h * s));
  return [nw, nh, Math.floor((ow - nw) / 2), Math.floor((oh - nh) / 2)];
}

function monitorEntry(m) {
  const p = pv.plan;
  if (m >= 0 && p.monitors[m]) return p.monitors[m];
  return { x0: 0, y0: 0, nw: p.source[0], nh: p.source[1], s: 1 };
}

function windowRect(e, framed) {
  if (framed) {
    const pad = pv.plan.pad;
    const [ww, wh, wx, wy] = letterbox(e.nw, e.nh, OUT_W - 2 * pad, OUT_H - 2 * pad);
    return [wx + pad, wy + pad, ww, wh];
  }
  const [ww, wh, wx, wy] = letterbox(e.nw, e.nh, OUT_W, OUT_H);
  return [wx, wy, ww, wh];
}

// Gradient, glow and drop shadow, as polish.make_background and Renderer.window draw them.
function background(style, rect) {
  const key = `${style}|${rect.join(",")}|${canvas.width}`;
  let c = pv.bgCache.get(key);
  if (c) return c;
  if (pv.bgCache.size > 8) pv.bgCache.clear();
  c = document.createElement("canvas");
  c.width = canvas.width; c.height = canvas.height;
  const g = c.getContext("2d");
  const q = c.width / OUT_W;
  g.setTransform(q, 0, 0, q, 0, 0);
  const [c1, c2] = backgrounds[style] || Object.values(backgrounds)[0] || ["#1e1b4b", "#6d28d9"];
  const a = 0.62 / OUT_W, b = 0.38 / OUT_H, s = a * a + b * b;
  const lin = g.createLinearGradient(0, 0, a / s, b / s);
  lin.addColorStop(0, c1); lin.addColorStop(1, c2);
  g.fillStyle = lin; g.fillRect(0, 0, OUT_W, OUT_H);
  // glow: +22 * exp(-(dx/0.55W)^2 - (dy/0.8H)^2), added on top
  g.save();
  g.translate(OUT_W * 0.18, -OUT_H * 0.1); g.scale(OUT_W * 0.55, OUT_H * 0.8);
  const rad = g.createRadialGradient(0, 0, 0, 0, 0, 3);
  for (let k = 0; k <= 12; k++) { const r = (k / 12) * 3; rad.addColorStop(k / 12, `rgba(255,255,255,${(22 / 255) * Math.exp(-r * r)})`); }
  g.globalCompositeOperation = "lighter";
  g.fillStyle = rad; g.fillRect(-1, -1, 4, 4);
  g.restore();
  // shadow: 50% black, Gaussian sigma 26, 14 px down. The rect itself is drawn off-canvas.
  const [wx, wy, ww, wh] = rect;
  g.setTransform(1, 0, 0, 1, 0, 0);
  g.shadowColor = "rgba(0,0,0,0.5)"; g.shadowBlur = 52 * q; g.shadowOffsetX = 20000; g.shadowOffsetY = 14 * q;
  g.fillStyle = "#000";
  g.fillRect(wx * q - 20000, wy * q, ww * q, wh * q);
  pv.bgCache.set(key, c);
  return c;
}

function roundRect(g, x, y, w, h, r) {
  g.beginPath();
  if (g.roundRect) g.roundRect(x, y, w, h, r);
  else g.rect(x, y, w, h);
}

function autoCursorSize(spriteH, baseUnit) {
  if (spriteH <= 0 || baseUnit <= 0) return 1;
  return Math.min(3, Math.max(1, pv.plan.auto_cursor_px / (spriteH * baseUnit)));
}

function badgeAt(i, fps) {
  for (const s of pv.plan.badges) {
    if (s.start <= i && i < s.end) {
      let a = 1;
      if (s.fade_in) a = Math.min(a, (i - s.start + 1) / (0.12 * fps));
      if (s.fade_out) a = Math.min(a, (s.end - i) / (0.25 * fps));
      return [s.label, Math.max(0, Math.min(1, a))];
    }
  }
  return null;
}

// Key caps on a dark pill, laid out like polish.render_badge.
function drawBadge(g, text, alpha) {
  let label = text, count = "";
  if (text.includes(" ×")) [label, count] = text.split(" ×");
  const parts = label.split("+");
  const font = '600 30px "Segoe UI Semibold", "Segoe UI", sans-serif';
  const small = '600 26px "Segoe UI Semibold", "Segoe UI", sans-serif';
  const pad = 14, gap = 10, capPx = 18, capH = 50;
  g.font = font;
  const widths = parts.map(p => Math.max(capH, g.measureText(p).width + capPx * 2));
  g.font = small;
  const plusW = g.measureText("+").width;
  const countW = count ? g.measureText("×" + count).width + gap : 0;
  const w = Math.round(pad * 2 + widths.reduce((x, y) => x + y, 0) + (parts.length - 1) * (plusW + gap * 2) + countW);
  const h = pad * 2 + capH;
  const k = outScale();
  const bx = Math.floor((OUT_W - Math.round(w * k)) / 2), by = OUT_H - Math.round(36 * k) - Math.round(h * k);
  const x0 = 0, y0 = 0;
  g.save();
  g.translate(bx, by); g.scale(k, k);
  g.globalAlpha = alpha;
  g.fillStyle = "rgba(16,16,20,0.882)";
  roundRect(g, x0, y0, w, h, h / 2 - 4); g.fill();
  g.textBaseline = "middle";
  let x = x0 + pad;
  parts.forEach((p, k) => {
    if (k) {
      g.font = small; g.textAlign = "left"; g.fillStyle = "rgba(150,150,158,0.92)";
      g.fillText("+", x + gap, y0 + pad + capH / 2 + 3);
      x += plusW + gap * 2;
    }
    const cw = widths[k];
    g.fillStyle = "rgba(42,42,48,0.94)"; g.strokeStyle = "rgb(74,74,82)"; g.lineWidth = 1;
    roundRect(g, x + 0.5, y0 + pad + 0.5, cw, capH, 10); g.fill(); g.stroke();
    g.font = font; g.textAlign = "center"; g.fillStyle = "#fff";
    g.fillText(p, x + cw / 2, y0 + pad + capH / 2 + 4);
    x += cw;
  });
  if (count) {
    g.font = small; g.textAlign = "left"; g.fillStyle = "rgba(186,186,194,0.92)";
    g.fillText("×" + count, x + gap, y0 + pad + capH / 2 + 3);
  }
  g.restore();
}

function drawWebcam(g, fx) {
  const k = outScale();
  const d = Math.round(+fx.webcam_size * k), ring = Math.max(1, Math.round(5 * k)), spad = Math.round(24 * k);
  const p = d + 2 * ring + 2 * spad, margin = Math.round(36 * k);
  const corner = fx.webcam_corner;
  let bx = corner.includes("l") ? margin - spad : OUT_W - margin - p + spad;
  let by = corner.includes("t") ? margin - spad : OUT_H - margin - p + spad;
  bx = Math.max(0, Math.min(bx, OUT_W - p)); by = Math.max(0, Math.min(by, OUT_H - p));
  const cx = bx + spad + ring + d / 2, cy = by + spad + ring + d / 2;
  const q = canvas.width / OUT_W;
  g.save();
  g.shadowColor = "rgba(0,0,0,0.45)"; g.shadowBlur = 24 * k * q; g.shadowOffsetY = Math.round(8 * k) * q;
  g.fillStyle = "#fff";
  g.beginPath(); g.arc(cx, cy, d / 2 + ring, 0, Math.PI * 2); g.fill();
  g.restore();
  g.save();
  g.beginPath(); g.arc(cx, cy, d / 2, 0, Math.PI * 2); g.clip();
  g.drawImage(camVideo, cx - d / 2, cy - d / 2, d, d);
  g.restore();
}

function frameIndex(mediaTime) {
  const p = pv.plan;
  const t = mediaTime != null ? mediaTime : video.currentTime || 0;
  return Math.max(0, Math.min(p.frames - 1, Math.floor(t * p.fps + 0.5 * (mediaTime != null) + 0.001)));
}

function drawPreview(mediaTime) {
  const p = pv.plan;
  if (!p || !settings || canvas.width < 2) return;
  if (video.readyState < 2) return;
  const fx = settings.effects;
  const framed = !!fx.background;
  applyOutSize(fx);
  const i = frameIndex(mediaTime);
  const fps = p.fps;
  const m = p.frame_mon[i];
  const e = monitorEntry(m);
  const [wx, wy, ww, wh] = windowRect(e, framed);
  const z = p.cam[i * 3], cx = p.cam[i * 3 + 1], cy = p.cam[i * 3 + 2];
  const vw = e.nw / z, vh = e.nh / z;
  const kx = ww / vw, ky = wh / vh;
  const left = cx - vw / 2, top = cy - vh / 2;
  const q = canvas.width / OUT_W;
  const g = ctx;
  g.setTransform(1, 0, 0, 1, 0, 0);
  g.globalAlpha = 1; g.globalCompositeOperation = "source-over";
  if (framed) g.drawImage(background(fx.background_style, [wx, wy, ww, wh]), 0, 0);
  else { g.fillStyle = "#000"; g.fillRect(0, 0, canvas.width, canvas.height); }
  g.setTransform(q, 0, 0, q, 0, 0);
  g.imageSmoothingEnabled = true; g.imageSmoothingQuality = "high";

  g.save();
  if (framed) roundRect(g, wx, wy, ww, wh, p.radius); else { g.beginPath(); g.rect(wx, wy, ww, wh); }
  g.clip();
  g.drawImage(video, left, top, vw, vh, wx, wy, ww, wh);
  const unit = (e.s || 1) * (ww / e.nw) * Math.sqrt(z);
  const toOut = (px, py) => [wx + (px - left) * kx, wy + (py - top) * ky];

  const rings = fx.click_rings ? p.clicks : [];
  for (const [f, rx, ry] of rings) {
    const pr = (i - f) / (p.ring_s * fps);
    if (!(pr >= 0 && pr < 1)) continue;
    const [ox, oy] = toOut(rx, ry);
    const ease = 1 - (1 - pr) ** 3;
    const rad = (8 + 30 * ease) * unit * 1.2;
    g.beginPath(); g.arc(ox, oy, rad, 0, Math.PI * 2);
    g.globalAlpha = 0.22 * (1 - pr); g.fillStyle = "rgb(251,191,36)"; g.fill();
    g.globalAlpha = 0.9 * (1 - pr); g.strokeStyle = "rgb(251,191,36)";
    g.lineWidth = Math.max(2, Math.round(3 * unit)); g.stroke();
  }
  g.globalAlpha = 1;

  const key = p.cursor[i * 4 + 2], alpha = p.cursor[i * 4 + 3];
  if (key >= 0 && alpha > 0.01) {
    const sk = pv.sprites[key] ? String(key) : "0";
    const sp = pv.sprites[sk], im = pv.images[sk];
    if (sp && im && im.img.complete) {
      let press = 1;
      for (const [f] of rings) {
        const dtp = (i - f) / fps;
        if (dtp >= 0 && dtp < 0.3) press = Math.min(press, dtp > 0.08 ? 0.82 + 0.18 * (dtp / 0.3) : 0.82);
      }
      let size = +fx.cursor_size;
      if (size <= 0) size = autoCursorSize(sp.h, unit / Math.sqrt(z));
      const sc = Math.max(0.25, Math.round(unit * size * press * 16) / 16);
      const [ox, oy] = toOut(p.cursor[i * 4], p.cursor[i * 4 + 1]);
      const dx = Math.round(ox - sp.hx * sc), dy = Math.round(oy - sp.hy * sc);
      g.globalAlpha = alpha;
      g.drawImage(im.img, dx, dy, sp.w * sc, sp.h * sc);
      if (im.inv && im.inv.complete) {
        g.globalCompositeOperation = "difference";
        g.drawImage(im.inv, dx, dy, sp.w * sc, sp.h * sc);
        g.globalCompositeOperation = "source-over";
      }
      g.globalAlpha = 1;
    }
  }
  g.restore();

  if (camVideo.getAttribute("src") && camVideo.readyState >= 2 && p.webcam_ok[i]) drawWebcam(g, fx);
  if (fx.show_keys) {
    const b = badgeAt(i, fps);
    if (b) drawBadge(g, b[0], b[1]);
  }
}

// Redraw on every decoded frame while playing, and after seeks.
function onVideoFrame(now, meta) {
  if (pv.plan) {
    syncCam();
    drawPreview(meta && meta.mediaTime);
  }
  video.requestVideoFrameCallback(onVideoFrame);
}
if ("requestVideoFrameCallback" in HTMLVideoElement.prototype) video.requestVideoFrameCallback(onVideoFrame);
else video.addEventListener("timeupdate", () => drawPreview());
video.addEventListener("seeked", () => { syncCam(true); drawPreview(); });
video.addEventListener("loadeddata", () => drawPreview());
camVideo.addEventListener("seeked", () => { if (video.paused) drawPreview(); });

function syncCam(force) {
  if (!camVideo.getAttribute("src") || camVideo.readyState < 1) return;
  if (force || Math.abs(camVideo.currentTime - video.currentTime) > 0.12) camVideo.currentTime = video.currentTime;
  if (video.paused && !camVideo.paused) camVideo.pause();
  else if (!video.paused && camVideo.paused) camVideo.play().catch(() => {});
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
canvas.addEventListener("click", togglePlay);
$("#play").addEventListener("click", togglePlay);
$("#big-play").addEventListener("click", togglePlay);
$("#export").addEventListener("click", () => { video.pause(); api.export(trim.start, trim.end); });
$("#export-copy").addEventListener("click", () => { video.pause(); api.export(trim.start, trim.end, true); });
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
  hotkeys = init.hotkeys;
  hotkeyErrors = init.hotkey_errors || {};
  buildSwatches(init.backgrounds);
  buildMics(init.mics);
  appVersion = init.version || "";
  setText($("#version"), appVersion ? `FollowRec ${appVersion}` : "FollowRec");
  renderSettings();
  if (hotkeyErrors.start) {
    toast({ id: "hk", kind: "warn", text: `The ${hotkeys.start} shortcut is taken by another app. Pick another under Shortcuts, or use the button.` });
  }
  const loop = async () => {
    try {
      const s = await api.poll();
      render(s);
    } catch (err) {
      console.error(err);
    }
    const fast = ["recording", "rendering", "arming", "saving", "countdown"].includes(last.state);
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
    effects: { auto_zoom: true, zoom: 1.8, smooth_cursor: true, cursor_size: 0, click_rings: true,
      hide_idle_cursor: true, background: true, background_style: "indigo", show_keys: true, webcam_corner: "br", webcam_size: 260 },
    mic: true, mic_device: "", webcam: false, webcam_index: 0, review: true, minimize: false, monitor: "",
    out_dir: "C:\\Users\\you\\Videos\\FollowRec",
    key_start: "ctrl+alt+r", key_stop: "ctrl+alt+r", key_mute: "ctrl+alt+m", countdown: 3, open_after_save: false, tray_icon: true,
    check_updates: true, skip_version: "", last_update_check: Date.now() / 1000 - 3 * 3600,
  };
  const upd = state === "update" ? { state: "available", show: true, version: "1.3.0", size_mb: 112, page: "", blocked: "" }
    : state === "updating" ? { state: "downloading", show: true, version: "1.3.0", size_mb: 112, progress: 0 } : { state: "idle", show: false };
  if (state === "update" || state === "updating") state = "ready";
  const hk = { start: "Ctrl+Alt+R", stop: "Ctrl+Alt+R", mute: "Ctrl+Alt+M" };
  const label = spec => spec.split("+").map(p => p.length === 1 || /^f\d/.test(p) ? p.toUpperCase() : p[0].toUpperCase() + p.slice(1)).join("+");
  const t0 = Date.now();
  const set = (obj, path, v) => { const k = path.split("."); let o = obj; while (k.length > 1) o = o[k.shift()]; o[k[0]] = v; };
  return {
    init: async () => ({ version: "1.2.0", can_update: true, settings: s, hotkeys: hk, hotkey_errors: {}, mics: ["Microphone Array (Intel® Smart Sound Technology for Digital Microphones)"],
      backgrounds: { indigo: ["#1e1b4b", "#6d28d9"], ocean: ["#082f49", "#0e7490"], forest: ["#052e16", "#4d7c0f"], ember: ["#450a0a", "#c2410c"], graphite: ["#0a0a0a", "#3f3f46"], paper: ["#f4f4f5", "#d4d4d8"] }, last: "" }),
    poll: async () => ({ state, countdown: 3 - (Math.floor((Date.now() - t0) / 1000) % 3), muted: false, hotkeys: hk, hotkey_errors: {}, monitors: [{ device: "a", label: "Monitor 1", size: "1920×1080" }, { device: "b", label: "Monitor 2 (main)", size: "1920×1200" }],
      status: { elapsed: (Date.now() - t0) / 1000 + 83, monitor_index: 2, dropped: 0, mic_level: 0.1 + Math.random() * 0.2, webcam: null },
      render: { progress: ((Date.now() - t0) / 30000) % 1, eta: 24, file: "FollowRec_2026-12-16_09-12-44.mp4" },
      review: { url: "", duration: 42.3, fps: 30, clicks: [3.2, 8.9, 9.4, 21.0, 33.3], monitors: [{ start: 0, end: 14, label: "#2" }, { start: 14, end: 30, label: "#1" }, { start: 30, end: 42.3, label: "#2" }] },
      toasts: [], last: "FollowRec_2026-12-16_08-40-02.mp4", fatal: "",
      update: (upd.state === "downloading" && (upd.progress = Math.min(1, upd.progress + 0.02)), upd) }),
    set: async (k, v) => { set(s, k, v); return { ok: true, settings: s }; },
    set_hotkey: async (n, spec) => { s["key_" + n] = spec; hk[n] = spec ? label(spec) : ""; return { ok: true, settings: s, hotkeys: hk, hotkey_errors: {} }; },
    pause_hotkeys: async () => {}, toggle_mute: async () => {},
    check_updates: async () => { upd.state = "current"; upd.show = false; }, install_update: async () => { upd.state = "downloading"; upd.progress = 0; },
    dismiss_update: async () => { upd.show = false; }, skip_update: async () => { upd.show = false; }, open_release: async () => {},
    toggle: async () => {}, export: async () => {}, copy_last: async () => {}, discard: async () => {}, cancel_render: async () => {},
    open_folder: async () => {}, play_last: async () => {}, show_last: async () => {}, choose_folder: async () => ({ settings: s }),
  };
}
