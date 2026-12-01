"use strict";

/* ------------------------------------------------------------------ helpers */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  return data;
}

let toastTimer;
function toast(msg, err = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.toggle("err", err);
  t.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add("hidden"), 3200);
}

const S = {
  options: null,
  status: { running: false },
  scenario: null,
  mode: "voice",
  provider: "ollama",
  model: "",
  tts: "pocket",
  calendar: "mock",
  overrides: {}, // Call > Request: per-call changes to the scenario
  preview: null,
  google: null, // last /api/google/status
  live: null, // {lastAgent}
  timerStart: null,
};

/* ------------------------------------------------------------------ navigation */
$$(".nav-item").forEach((b) =>
  b.addEventListener("click", () => {
    $$(".nav-item").forEach((x) => x.classList.toggle("active", x === b));
    $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${b.dataset.view}`));
    if (b.dataset.view === "sessions") loadSessions();
    if (b.dataset.view === "evaluate") loadEvals();
    if (b.dataset.view === "settings") loadSettings();
  })
);

function segmented(id, onChange) {
  const seg = $(id);
  seg.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b || b.disabled) return;
    $$("button", seg).forEach((x) => x.classList.toggle("on", x === b));
    onChange(b.dataset.v);
  });
  return (v) => $$("button", seg).forEach((x) => x.classList.toggle("on", x.dataset.v === v));
}

/* ------------------------------------------------------------------ call setup */
const setMode = segmented("#modeSeg", (v) => { S.mode = v; refreshSetup(); if (v === "phone") loadPhone(); });
async function loadPhone() {
  S.phone = await api("/api/phone/status").catch(() => ({ asterisk: false, softphone: false }));
  refreshSetup();
}
const setProvider = segmented("#providerSeg", (v) => { S.provider = v; S.model = ""; refreshModels(); refreshSetup(); });
const setTts = segmented("#ttsSeg", (v) => { S.tts = v; refreshSetup(); });
const setCal = segmented("#calSeg", (v) => {
  // Practice scenarios have fixed November dates: switch to their real-dates twin instead of refusing.
  if (v === "google" && S.scenario?.calendar === "mock") {
    const twin = S.options.scenarios.find((s) => s.stem === "live_" + S.scenario.stem && !s.error);
    if (!twin) {
      setCal("mock");
      return toast("This practice scenario has fixed dates. Pick one marked REAL DATES to use Google.", true);
    }
    S.scenario = twin;
    S.overrides = {};
    S.tts = twin.tts || S.options?.env?.TTS_PROVIDER || "pocket";
    setTts(S.tts);
    renderScenarios();
    toast(`Switched to "${twin.business}", the real-dates version, for your Google Calendar.`);
  }
  S.calendar = v; refreshSetup(); loadCalendar(); loadRequest(true);
});

const MODE_HINT = {
  voice: "Talk through your microphone. Use headphones so the agent doesn't hear itself.",
  phone: "Rings your softphone through the phone system: answer it and play the business.",
  iphone: "A REAL call through your iPhone to the number below. The agent talks to whoever answers.",
  text: "Type what the business says. Fast for testing behaviour, no audio.",
  script: "Replays the scenario's practice script. No input needed.",
};

async function loadOptions() {
  S.options = await api("/api/options");
  const env = S.options.env || {};
  S.provider = env.LLM_PROVIDER || "ollama";
  S.tts = env.TTS_PROVIDER || "pocket";
  setProvider(S.provider);
  setTts(S.tts);
  pickCalendar();
  renderScenarios();
  refreshModels();
  refreshSetup();
  const om = S.options.ollama_models;
  $("#ollamaLine").textContent = om.length ? `Ollama · ${om.length} models` : "Ollama not reachable";
  if (!$("#evalModels").value) $("#evalModels").value = env.OLLAMA_MODEL || om[0] || "";
}

function renderScenarios() {
  const list = $("#scenarioList");
  list.innerHTML = "";
  for (const sc of S.options.scenarios) {
    if (sc.error) continue;
    const b = document.createElement("button");
    b.className = "scenario" + (S.scenario?.file === sc.file ? " on" : "");
    b.innerHTML = `<span class="lang ${sc.language}">${sc.language.toUpperCase()}</span>
      <span><div class="s-name">${esc(sc.business)}${sc.calendar === "mock" ? "" : `<span class="tag live" title="No fixed dates: works with your real calendar">REAL DATES</span>`}</div><div class="s-goal">${esc(sc.goal)}</div></span>`;
    b.onclick = () => {
      S.scenario = sc;
      S.tts = sc.tts || S.options?.env?.TTS_PROVIDER || "pocket";  // scenario's own voice, else your default
      setTts(S.tts);
      pickCalendar();
      S.overrides = {};
      renderScenarios(); refreshSetup(); loadCalendar(); loadRequest(true);
    };
    list.appendChild(b);
  }
  if (!S.scenario) {
    S.scenario = S.options.scenarios.find((s) => s.stem === "it_ristorante") || S.options.scenarios[0];
    renderScenarios();
  }
}

// Practice scenarios (fixed dates) always use the practice calendar; the others follow CALENDAR in Settings.
function pickCalendar() {
  const env = S.options?.env || {};
  S.calendar = S.scenario?.calendar || env.CALENDAR || "mock";
  setCal(S.calendar);
}

function refreshModels() {
  const p = S.options?.providers?.[S.provider];
  const env = S.options?.env || {};
  const list = $("#modelList");
  list.innerHTML = (p?.models || []).map((m) => `<option value="${esc(m)}">`).join("");
  const input = $("#modelInput");
  if (!S.model) {
    if (S.provider === "ollama") S.model = env.OLLAMA_MODEL || p?.models?.[0] || "";
    else if (S.provider === (env.LLM_PROVIDER || "") && env.LLM_MODEL) S.model = env.LLM_MODEL;
    else S.model = p?.models?.[0] || "";
  }
  input.value = S.model;
  input.placeholder = S.provider === "ollama" ? "Ollama model" : "Model name (required)";
}
$("#modelInput").addEventListener("input", (e) => (S.model = e.target.value.trim()));

function refreshSetup() {
  const env = S.options?.env || {};
  $("#modeHint").textContent = MODE_HINT[S.mode];
  if (S.mode === "script" && S.scenario && !S.scenario.script) $("#modeHint").textContent = "This scenario has no practice script. Use Voice or Text.";
  const voice = S.mode === "voice" || S.mode === "phone" || S.mode === "iphone";
  $("#numberField").classList.toggle("hidden", S.mode !== "iphone");
  $$("#ttsSeg button").forEach((b) => (b.disabled = !voice));
  if (S.mode === "phone") {
    const ph = S.phone;
    if (ph && !ph.asterisk) $("#modeHint").textContent = "The phone system isn't running. Start it in Settings > Phone.";
    else if (ph && !ph.softphone) $("#modeHint").textContent = "Your softphone isn't connected. See Settings > Phone.";
  }
  $("#voiceGroup").style.opacity = voice ? 1 : 0.5;

  const keyName = { anthropic: "ANTHROPIC_API_KEY", openai: "OPENAI_API_KEY", openrouter: "OPENROUTER_API_KEY" }[S.provider];
  const kh = $("#keyHint");
  kh.classList.toggle("hidden", !(keyName && !env[keyName]));
  if (keyName) kh.textContent = `Add your ${keyName.replace("_API_KEY", "").toLowerCase()} API key in Settings first.`;

  const th = $("#ttsHint");
  const lang = S.scenario?.language || "it";
  const voiceKey = `ELEVENLABS_VOICE_${lang.toUpperCase()}`;
  let msg = "";
  if (voice && S.tts === "elevenlabs") {
    if (!env.ELEVENLABS_API_KEY) msg = "Add your ElevenLabs API key in Settings.";
    else if (!env[voiceKey]) msg = `Pick an ElevenLabs voice for ${{ it: "Italian", pt: "Portuguese", en: "English" }[lang]} in Settings.`;
  }
  th.textContent = msg;
  th.classList.toggle("hidden", !msg);

  const practiceOnly = S.scenario?.calendar === "mock";
  const g = S.google;
  let ch = "";
  if (practiceOnly) ch = "Practice scenario (fixed dates). Pick Google to switch to its real-dates version.";
  else if (S.calendar === "google") {
    if (g && !g.connected) ch = "Google Calendar isn't connected. Connect it in Settings > Calendar.";
    else ch = (env.GOOGLE_CALENDAR_WRITE === "true" ? "Bookings are saved to your Google Calendar." : "Dry run: reads your real calendar, bookings are not saved.") + " Real clock.";
  } else ch = "Practice calendar on the practice clock.";
  $("#calHint").textContent = ch;
  $("#calHint").classList.toggle("warn", S.calendar === "google" && g && !g.connected);
  $("#resetRow").style.display = S.calendar === "mock" ? "" : "none";
  updateStartBtn();
}

function updateStartBtn() {
  const btn = $("#startBtn");
  const callRunning = S.status.running && S.status.kind !== "eval";
  btn.textContent = callRunning ? (S.mode === "phone" ? "Hang up" : "Stop call")
    : S.mode === "voice" ? "Start call" : S.mode === "phone" ? "Call softphone" : S.mode === "iphone" ? "Call this number"
    : S.mode === "text" ? "Start text call" : "Play script";
  btn.classList.toggle("stop", callRunning);
  btn.disabled = (S.status.running && S.status.kind === "eval") || (!callRunning && S.mode === "script" && !S.scenario?.script);
}

$("#startBtn").addEventListener("click", async () => {
  if (S.status.running) {
    $("#startBtn").disabled = true;
    try { await api("/api/stop", { method: "POST" }); } catch (e) { toast(e.message, true); }
    return;
  }
  if (!S.scenario) return toast("Pick a scenario first.", true);
  if (S.mode === "iphone" && !confirm(`Really call ${$("#numberInput").value} now? This is a real phone call.`)) return;
  try {
    beginConversation();
    await api("/api/run", {
      method: "POST",
      body: {
        scenario: S.scenario.file, mode: S.mode, provider: S.provider, model: S.model,
        tts: ["voice", "phone", "iphone"].includes(S.mode) ? S.tts : null, number: $("#numberInput").value, reset: S.calendar === "mock" && $("#resetToggle").checked,
        script: S.scenario.script, calendar: S.calendar,
        overrides: Object.keys(S.overrides).length ? S.overrides : null,
      },
    });
  } catch (e) {
    toast(e.message, true);
  }
});

$("#calResetBtn").addEventListener("click", async () => {
  try { await api("/api/calendar/reset", { method: "POST" }); loadCalendar(); toast("Practice calendar reset"); }
  catch (e) { toast(e.message, true); }
});

/* ------------------------------------------------------------------ request (dates, hours, instructions) */
const RQ = ["window_start", "window_end", "earliest_hour", "latest_hour", "party_size", "duration_minutes",
            "allow_weekends", "preferences", "opening", "notes"];
const WDS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const fmtDay = (iso) => { if (!iso) return "?"; const d = new Date(iso + "T12:00:00"); return `${WDS[d.getDay()]} ${d.getDate()} ${MONS[d.getMonth()]}`; };
let reqTimer = null;

async function loadRequest(fill = false) {
  if (!S.scenario) return;
  try {
    const p = await api("/api/scenario/preview", { method: "POST", body: { scenario: S.scenario.file, calendar: S.calendar, overrides: S.overrides } });
    S.preview = p;
    $("#reqErr").textContent = "";
    if (fill) fillRequest(p);
    renderRequest(p);
  } catch (e) { $("#reqErr").textContent = e.message; }
}

function fillRequest(p) {
  for (const k of RQ) {
    const el = $("#rq_" + k);
    const v = p.fields[k];
    if (el.type === "checkbox") el.checked = !!v; else el.value = v ?? "";
  }
  markChanged();
}

function markChanged() {
  for (const k of RQ) $("#rq_" + k).classList.toggle("changed", k in S.overrides);
}

function renderRequest(p) {
  const f = p.fields, edited = Object.keys(S.overrides).length;
  const hours = p.limit_start ? `start ${f.earliest_hour}:00–${f.latest_hour}:00` : `between ${f.earliest_hour}:00 and ${f.latest_hour}:00`;
  const people = f.party_size ? ` · ${f.party_size} people` : "";
  const wk = f.allow_weekends ? "" : " · weekdays only";
  $("#reqSummary").innerHTML = `${fmtDay(p.resolved[0])} → ${fmtDay(p.resolved[1])} · ${hours}${people}${wk}`
    + (f.preferences ? `<br><span class="muted">Prefers: ${esc(f.preferences)}</span>` : "")
    + (f.notes ? `<br><span class="muted">Instructions: ${esc(f.notes)}</span>` : "")
    + (edited ? ` <span class="edited">· edited for this call</span>` : "");
  $("#rqLatestLabel").textContent = p.limit_start ? "Latest start hour" : "Must end by (hour)";
  $("#reqClock").textContent = `· now: ${p.clock}`;
  $("#reqPrompt").textContent = p.prompt + "\n\nFirst sentence:\n" + p.opening;
}

function onRequestInput() {
  const d = S.preview?.defaults || {};
  for (const k of RQ) {
    const el = $("#rq_" + k);
    const v = el.type === "checkbox" ? el.checked : el.value;
    const def = d[k];
    const same = el.type === "checkbox" ? !!def === v : String(def ?? "") === String(v);
    if (same) delete S.overrides[k]; else S.overrides[k] = v;
  }
  markChanged();
  clearTimeout(reqTimer);
  reqTimer = setTimeout(() => loadRequest(false), 350);
}
RQ.forEach((k) => { $("#rq_" + k).addEventListener("input", onRequestInput); $("#rq_" + k).addEventListener("change", onRequestInput); });
$("#reqToggle").addEventListener("click", () => {
  const hidden = $("#reqPanel").classList.toggle("hidden");
  $("#reqToggle").textContent = hidden ? "Edit" : "Done";
});
$("#reqReset").addEventListener("click", () => { S.overrides = {}; loadRequest(true); });

/* ------------------------------------------------------------------ practice calendar */
const WD = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
async function loadCalendar() {
  const google = S.calendar === "google";
  $("#calTitle").textContent = google ? "Google Calendar · next 14 days" : "Practice calendar";
  $("#calResetBtn").style.display = google ? "none" : "";
  const r = await api(`/api/calendar?source=${google ? "google" : "mock"}`).catch((e) => ({ events: [], error: e.message }));
  if (google) {
    S.google = { connected: r.connected, error: r.error };
    refreshSetup();
    if (!r.connected) {
      $("#calendar").innerHTML = `<div class="cal-note">${esc(r.error || "Not connected.")}</div>`;
      return;
    }
  }
  const events = r.events || [];
  const byDay = {};
  for (const e of events) (byDay[e.start.slice(0, 10)] ||= []).push(e);
  const el = $("#calendar");
  el.innerHTML = Object.entries(byDay).map(([day, evs]) => {
    const d = new Date(day + "T12:00:00");
    return `<div class="cal-day"><div class="cal-date">${WD[d.getDay()]} ${d.getDate()} ${MON[d.getMonth()]}</div>${evs.map((e) => {
      const booked = e.created_by === "callagent";
      return `<div class="cal-ev ${booked ? "booked" : ""}"><span class="cal-time">${e.start.slice(11, 16)}–${e.end.slice(11, 16)}</span><span>${esc(booked ? "✓ " + e.title : e.title)}</span></div>`;
    }).join("")}</div>`;
  }).join("") || `<div class="cal-day muted">${google ? "Nothing busy" : "Empty"}</div>`;
}

/* ------------------------------------------------------------------ conversation rendering */
function latClass(s) { return s < 1.5 ? "" : s < 2.5 ? "slow" : "vslow"; }

function renderRecord(rec, box, ctx) {
  const add = (html) => {
    const div = document.createElement("div");
    div.innerHTML = html.trim();
    const el = div.firstChild;
    box.appendChild(el);
    return el;
  };
  if (rec.kind === "turn") {
    const us = rec.speaker === "agent";
    const el = add(`<div class="msg ${us ? "us" : "them"} ${rec.interrupted ? "interrupted" : ""}">
      <div class="who">${us ? "Agent" : "Business"}</div>
      <div class="bubble">${esc(rec.text)}</div>
      <div class="meta">${rec.interrupted ? '<span class="tag">interrupted</span>' : ""}</div></div>`);
    if (us) ctx.lastAgent = el;
  } else if (rec.kind === "latency") {
    const s = Number(rec.seconds);
    const target = ctx.lastAgent;
    const pill = `<span class="lat ${latClass(s)}">${s.toFixed(2)}s</span>`;
    if (target && !target.dataset.lat) { $(".meta", target).insertAdjacentHTML("afterbegin", pill); target.dataset.lat = 1; }
    else ctx.pendingLat = pill;
  } else if (rec.kind === "tool") {
    const r = rec.result || {};
    const ok = r.ok !== false;
    const arg = rec.args?.start || rec.args?.digits || rec.args?.date_from || rec.args?.outcome || rec.args?.reason || "";
    let res = ok ? "ok" : "no";
    if (rec.tool === "check_calendar") res = Object.entries(r.owner_is_free || {}).map(([d, v]) => `${d.slice(5)} ${v.join(", ")}`).join(" · ") || "nothing free";
    if (rec.tool === "book_event" && ok) res = "booked" + (r.reference ? ` · ref ${r.reference}` : "");
    if (rec.tool === "end_call") res = rec.args?.outcome || "";
    add(`<div class="event tool ${ok ? "" : "no"}"><span class="ic">ƒ</span><span><code>${esc(rec.tool)}</code>${arg ? " " + esc(arg).replace("T", " ") : ""} → ${esc(res)}</span></div>`);
  } else if (rec.kind === "system") {
    if (rec.event === "precheck") {
      add(`<div class="event ${rec.ok ? "ok" : "no"}"><span class="ic">${rec.ok ? "✓" : "✕"}</span><span>Calendar check · ${esc(String(rec.slot).slice(0, 16).replace("T", " "))} ${rec.ok ? "works" : "doesn't work"}</span></div>`);
    } else if (rec.event === "start") {
      add(`<div class="event start"><span>Call started · ${esc(rec.language || "")} · ${esc(rec.model || "")}${rec.voice ? " · voice " + esc(String(rec.voice).split("/").pop()) : ""}</span></div>`);
    } else if (rec.event === "auto_book") {
      add(`<div class="event ok"><span class="ic">✓</span><span>Booked automatically after the business confirmed</span></div>`);
    } else if (rec.event === "auto_end") {
      add(`<div class="event"><span class="ic">⏻</span><span>Hung up after the goodbye</span></div>`);
    } else {
      add(`<div class="event"><span>${esc(rec.event || "system")}</span></div>`);
    }
  }
}

function renderSummary(sum, card) {
  if (!sum) { card.classList.add("hidden"); return; }
  const b = sum.booking;
  const lat = sum.latency_s || {};
  card.innerHTML = `
    <div><div class="k">Outcome</div><div class="v"><span class="badge ${esc(sum.outcome)}">${esc(String(sum.outcome).replace("_", " "))}</span></div></div>
    <div><div class="k">Booking</div><div class="v">${b ? esc(b.start.slice(0, 16).replace("T", " ")) + (b.confirmation_reference ? " · " + esc(b.confirmation_reference) : "") : "—"}</div></div>
    <div><div class="k">Duration</div><div class="v">${sum.duration_s ?? "—"} s</div></div>
    <div><div class="k">Reply time</div><div class="v">${lat.median != null ? lat.median + " s median" : "—"}</div></div>
    <div></div>
    ${sum.summary ? `<div class="sum-text">${esc(sum.summary)}</div>` : ""}`;
  card.classList.remove("hidden");
}

function beginConversation() {
  $("#messages").innerHTML = "";
  $("#summaryCard").classList.add("hidden");
  $("#outcomeBadge").classList.add("hidden");
  $("#consoleBody").textContent = "";
  S.live = {};
  const sc = S.scenario;
  $("#convoTitle").textContent = sc.business;
  const brain = { ollama: "Local", anthropic: "Claude", openai: "OpenAI", openrouter: "OpenRouter", custom: "Custom" }[S.provider];
  const voice = ["voice", "phone", "iphone"].includes(S.mode) ? (S.tts === "elevenlabs" ? " · ElevenLabs voice" : " · your cloned voice") : "";
  $("#convoSub").textContent = `${S.mode[0].toUpperCase() + S.mode.slice(1)} · ${brain} ${S.model}${voice}`;
}

function setLiveUi() {
  const st = S.status;
  const call = st.running && st.kind !== "eval";
  $("#listening").classList.toggle("hidden", !(call && st.kind === "voice"));
  $("#listeningText").textContent = "Listening. Answer as the business.";
  $("#composer").classList.toggle("hidden", !(call && st.kind === "text"));
  if (call && st.kind === "text") setTimeout(() => $("#sayInput").focus(), 50);
  const pill = $("#runPill");
  pill.classList.toggle("live", call);
  pill.classList.toggle("eval", st.running && st.kind === "eval");
  $("#runPillText").textContent = call ? "Call in progress" : st.running ? "Evaluating" : "Idle";
  if (call) {
    $("#outcomeBadge").className = "badge live";
    $("#outcomeBadge").textContent = "Live";
    if (!S.timerStart) S.timerStart = (st.started || Date.now() / 1000) * 1000;
  } else S.timerStart = null;
  if (call && st.meta?.scenario && S.options && ($("#convoTitle").textContent === "No call yet" || !S.live?.started)) {
    const sc = S.options.scenarios.find((s) => s.file === st.meta.scenario);
    if (sc) {
      $("#convoTitle").textContent = sc.business;
      const brain = { ollama: "Local", anthropic: "Claude", openai: "OpenAI", openrouter: "OpenRouter", custom: "Custom" }[st.meta.provider] || "Default brain";
      $("#convoSub").textContent = `${st.kind[0].toUpperCase() + st.kind.slice(1)} · ${brain}${st.meta.model ? " " + st.meta.model : ""}`;
    }
  }
  updateStartBtn();
}

setInterval(() => {
  if (!S.timerStart) return;
  const s = Math.floor((Date.now() - S.timerStart) / 1000);
  $("#timer").textContent = `${String(Math.floor(s / 60)).padStart(2, "0")}:${String(s % 60).padStart(2, "0")}`;
}, 500);

$("#composer").addEventListener("submit", async (e) => {
  e.preventDefault();
  const inp = $("#sayInput");
  const text = inp.value.trim();
  if (!text) return;
  inp.value = "";
  try { await api("/api/say", { method: "POST", body: { text } }); } catch (err) { toast(err.message, true); }
});

$("#logToggle").addEventListener("click", () => { $("#console").classList.toggle("hidden"); $("#logToggle").classList.toggle("on"); });
$("#consoleClose").addEventListener("click", () => { $("#console").classList.add("hidden"); $("#logToggle").classList.remove("on"); });

/* ------------------------------------------------------------------ live events */
function connect() {
  const es = new EventSource("/api/events");
  es.onmessage = (m) => {
    const ev = JSON.parse(m.data);
    if (ev.type === "status") {
      const wasRunning = S.status.running;
      S.status = ev;
      if (ev.running && ev.kind !== "eval" && !wasRunning && !S.live) S.live = {};
      setLiveUi();
    } else if (ev.type === "log") {
      const target = S.status.kind === "eval" ? $("#evalConsole") : $("#consoleBody");
      target.textContent += ev.line + "\n";
      if (target.textContent.length > 200000) target.textContent = target.textContent.slice(-150000);
      target.scrollTop = target.scrollHeight;
    } else if (ev.type === "record") {
      if (!S.live) S.live = {};
      const box = $("#messages");
      $("#emptyState")?.remove();
      renderRecord(ev.record, box, S.live);
      box.scrollTop = box.scrollHeight;
    } else if (ev.type === "done") {
      if (ev.kind === "eval") { toast("Evaluation finished"); loadEvals(); return; }
      const sum = ev.summary;
      const badge = $("#outcomeBadge");
      const outcome = sum?.outcome || (ev.code ? "error" : "unfinished");
      badge.className = `badge ${outcome}`;
      badge.textContent = outcome.replace("_", " ");
      renderSummary(sum, $("#summaryCard"));
      $("#listening").classList.add("hidden");
      $("#composer").classList.add("hidden");
      if (ev.code && !sum) toast("The call ended with an error. Open the log for details.", true);
      loadCalendar();
      S.live = null;
    }
  };
  es.onerror = () => { $("#runPillText").textContent = "Reconnecting…"; };
}

/* ------------------------------------------------------------------ sessions */
function relTime(id) {
  const m = id.match(/^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})/);
  if (!m) return id;
  return `${m[3]} ${MON[+m[2] - 1]} · ${m[4]}:${m[5]}`;
}

async function loadSessions() {
  const { sessions } = await api("/api/sessions");
  const list = $("#sessionList");
  list.innerHTML = sessions.map((s) => `
    <button class="session-item" data-id="${esc(s.id)}">
      <span class="lang ${esc(s.language || "")}">${esc((s.language || "?").toUpperCase())}</span>
      <span><div class="s-title">${esc(s.business || s.scenario || "Session")}</div>
        <div class="s-sub">${s.booking ? "Booked " + esc(s.booking.slice(5, 16).replace("T", " ")) : esc(s.summary || "")}</div></span>
      <span><div class="s-time">${relTime(s.id)}</div><span class="badge ${esc(s.outcome)}">${esc(String(s.outcome || "").replace("_", " "))}</span></span>
    </button>`).join("") || `<div class="empty"><div class="empty-sub">No sessions yet.</div></div>`;
  $$(".session-item", list).forEach((b) => (b.onclick = () => openSession(b.dataset.id)));
}

async function openSession(id) {
  $$(".session-item").forEach((b) => b.classList.toggle("on", b.dataset.id === id));
  const data = await api(`/api/sessions/${encodeURIComponent(id)}`);
  const pane = $("#sessionDetail");
  const sc = data.summary?.scenario || {};
  pane.innerHTML = `
    <header class="convo-head"><div><div class="convo-title">${esc(sc.business_name || id)}</div>
      <div class="convo-sub">${relTime(id)} · ${esc(sc.goal || "")}</div></div>
      <div class="head-right"><button class="ghost" id="revealBtn">Show in Finder</button></div></header>
    <div class="summary-card hidden" id="detailSummary" style="margin-top:12px"></div>
    <div class="messages" id="detailMessages"></div>`;
  renderSummary(data.summary, $("#detailSummary"));
  const box = $("#detailMessages");
  const ctx = {};
  data.records.forEach((r) => renderRecord(r, box, ctx));
  if (!data.records.length) box.innerHTML = `<div class="empty"><div class="empty-sub">No transcript in this session.</div></div>`;
  $("#revealBtn").onclick = () => api(`/api/sessions/${encodeURIComponent(id)}/reveal`, { method: "POST" });
}

/* ------------------------------------------------------------------ evaluate */
$("#evalBtn").addEventListener("click", async () => {
  try {
    $("#evalConsole").textContent = "";
    $("#evalLive").classList.remove("hidden");
    await api("/api/eval", {
      method: "POST",
      body: { models: $("#evalModels").value, provider: $("#evalProvider").value || null, only: $("#evalOnly").value, runs: $("#evalRuns").value },
    });
  } catch (e) { toast(e.message, true); }
});
$("#evalProvider").addEventListener("change", (e) => {
  const v = e.target.value;
  $("#evalModels").value = v === "anthropic" ? "claude-haiku-4-5-20251001,claude-sonnet-4-6" : v ? "" : (S.options?.env?.OLLAMA_MODEL || "");
});

async function loadEvals() {
  const { evals } = await api("/api/evals");
  const el = $("#evalResults");
  if (!evals.length) { el.innerHTML = "No evaluations yet."; return; }
  el.classList.remove("muted");
  el.innerHTML = evals.slice(0, 8).map((ev) => {
    const rows = Object.entries(ev.results).map(([model, r]) => {
      const cases = Object.values(r.cases || {});
      const ok = cases.filter((c) => c.pass).length;
      const good = cases.filter((c) => !c.error);
      const med = (k) => good.length ? (good.map((c) => c[k]).sort((a, b) => a - b)[Math.floor(good.length / 2)]) : null;
      const words = good.length ? (good.reduce((a, c) => a + c.words_avg, 0) / good.length).toFixed(1) : "—";
      return `<tr><td>${esc(model)}</td><td class="${ok === cases.length && cases.length ? "pass" : "fail"}">${ok}/${cases.length}</td>
        <td class="num">${r.ttft?.warm_s ?? "—"} s</td><td class="num">${med("llm_median_s") ?? "—"} s</td><td class="num">${words}</td></tr>`;
    }).join("");
    return `<div class="eval-block"><div class="eval-id">${relTime(ev.id.replace("eval-", ""))}</div>
      <table><tr><th>Model</th><th>Pass</th><th>First word</th><th>Full reply</th><th>Words/turn</th></tr>${rows}</table></div>`;
  }).join("");
}

/* ------------------------------------------------------------------ settings */
let SETTINGS = null;
async function loadSettings() {
  SETTINGS = await api("/api/settings");
  const groups = {};
  for (const f of SETTINGS.fields) (groups[f.group] ||= []).push(f);
  const form = $("#settingsForm");
  form.innerHTML = Object.entries(groups).map(([g, fields]) => `
    <div class="settings-group"><h2>${esc(g)}</h2><div class="settings-rows">
      ${fields.map((f) => `<div class="s-row"><div><div class="s-label">${esc(f.label)}</div>${f.help ? `<div class="s-help">${esc(f.help)}</div>` : ""}</div>
        <div class="s-ctrl">${control(f, SETTINGS.values[f.key] ?? "", SETTINGS.defaults[f.key])}</div></div>`).join("")}
    </div></div>`).join("");
  $$("[data-load=voices]").forEach((b) => (b.onclick = loadVoices));
  $$("[data-load=devices]").forEach((b) => (b.onclick = loadDevices));
  $$("[data-load=gcals]").forEach((b) => (b.onclick = loadGoogleCalendars));
  addGoogleRow();
  addPhoneGroup();
}

/* Phone system (Asterisk in Docker + your softphone) */
async function addPhoneGroup() {
  const form = $("#settingsForm");
  const g = document.createElement("div");
  g.className = "settings-group";
  g.innerHTML = `<h2>Phone</h2><div class="settings-rows">
    <div class="s-row"><div><div class="s-label">Phone system</div><div class="s-help" id="phHelp">Checking…</div></div>
      <div class="s-ctrl"><span class="gcal-status" id="phAst"><span class="dot"></span><span>…</span></span>
      <button class="ghost" id="phStart">Start</button><button class="ghost" id="phStop">Stop</button></div></div>
    <div class="s-row"><div><div class="s-label">Softphone</div><div class="s-help">The app you answer as the business (Linphone or Zoiper).</div></div>
      <div class="s-ctrl"><span class="gcal-status" id="phSoft"><span class="dot"></span><span>…</span></span>
      <button class="ghost" id="phHow">Settings</button><button class="ghost" id="phTest">Test call</button></div></div>
    <div class="s-row hidden" id="phOutRow"><pre class="ph-out" id="phOut"></pre></div>
  </div>`;
  form.appendChild(g);
  const show = (text) => { $("#phOutRow").classList.remove("hidden"); $("#phOut").textContent = text; };
  const run = async (action, busy) => {
    const b = { start: "#phStart", stop: "#phStop", test: "#phTest", softphone: "#phHow" }[action];
    const old = $(b).textContent;
    $(b).textContent = busy; $(b).disabled = true;
    try { const r = await api(`/api/phone/${action}`, { method: "POST" }); show(r.output || "Done."); }
    catch (e) { show(e.message); }
    $(b).textContent = old; $(b).disabled = false;
    refreshPhone();
  };
  $("#phStart").onclick = () => run("start", "Starting… (first time: a few minutes)");
  $("#phStop").onclick = () => run("stop", "Stopping…");
  $("#phHow").onclick = () => run("softphone", "…");
  $("#phTest").onclick = () => { toast("Ringing your softphone: answer and speak, you'll hear yourself."); run("test", "Calling…"); };
  refreshPhone();
}

async function refreshPhone() {
  const st = await api("/api/phone/status").catch(() => ({ asterisk: false, softphone: false }));
  S.phone = st;
  const set = (id, ok, text) => { $(id).className = "gcal-status " + (ok ? "ok" : "bad"); $(id).lastElementChild.textContent = text; };
  set("#phAst", st.asterisk, st.asterisk ? "Running" : "Stopped");
  set("#phSoft", st.softphone, st.softphone ? "Connected" : "Not connected");
  $("#phHelp").textContent = st.asterisk
    ? `Asterisk in Docker · this Mac: ${st.lan_ip || "?"}`
    : "Asterisk in Docker (needs OrbStack or Docker Desktop running).";
  $("#phStop").disabled = !st.asterisk;
  $("#phTest").disabled = !st.softphone;
}

/* Google Calendar connection, shown at the top of Settings > Calendar */
async function addGoogleRow() {
  const group = $$("#settingsForm .settings-group").find((g) => g.querySelector("h2")?.textContent === "Calendar");
  if (!group) return;
  const row = document.createElement("div");
  row.className = "s-row";
  row.innerHTML = `<div><div class="s-label">Google account</div><div class="s-help" id="gHelp">Checking…</div></div>
    <div class="s-ctrl"><span class="gcal-status" id="gStatus"><span class="dot"></span><span id="gText">…</span></span>
    <button class="ghost" id="gBtn" disabled>Connect</button></div>`;
  group.querySelector(".settings-rows").prepend(row);
  const st = await api("/api/google/status?fresh=true").catch((e) => ({ connected: false, error: e.message }));
  S.google = st;
  const ok = st.connected;
  $("#gStatus").className = "gcal-status " + (ok ? "ok" : "bad");
  $("#gText").textContent = ok ? "Connected" : "Not connected";
  const primary = (st.calendars || []).find((c) => c.primary);
  $("#gHelp").textContent = ok
    ? `${primary ? primary.name + " · " : ""}${(st.calendars || []).length} calendars`
    : !st.client_file
      ? "First save your Google OAuth client file as secrets/google_client.json (see README > Google Calendar)."
      : (st.error || "Sign in once to let the agent read your calendar and add bookings.");
  const btn = $("#gBtn");
  btn.disabled = !ok && !st.client_file;
  btn.textContent = ok ? "Disconnect" : "Connect";
  btn.onclick = async () => {
    btn.disabled = true;
    try {
      if (ok) { await api("/api/google/disconnect", { method: "POST" }); toast("Disconnected from Google"); }
      else {
        btn.textContent = "Waiting for sign-in…";
        toast("Finish signing in in the browser tab that just opened.");
        await api("/api/google/connect", { method: "POST" });
        toast("Google Calendar connected");
      }
    } catch (e) { toast(e.message, true); }
    loadSettings();
  };
}

async function loadGoogleCalendars() {
  const st = S.google?.connected ? S.google : await api("/api/google/status?fresh=true");
  if (!st.connected) return toast("Connect your Google account first.", true);
  $$("[data-load=gcals]").forEach((btn) => {
    const input = btn.previousElementSibling;
    const multi = input.dataset.multi === "true";
    const chosen = new Set((input.value || "primary").split(",").map((x) => x.trim()));
    const sel = document.createElement("select");
    sel.dataset.key = input.dataset.key;
    if (multi) { sel.multiple = true; sel.dataset.multi = "true"; }
    const opts = [{ id: "primary", name: "Main calendar (primary)" }, ...st.calendars.filter((c) => !c.primary)];
    sel.innerHTML = opts.map((c) => `<option value="${esc(c.id)}" ${chosen.has(c.id) ? "selected" : ""}>${esc(c.name)}${c.access === "reader" || c.access === "freeBusyReader" ? " (read-only)" : ""}</option>`).join("");
    input.replaceWith(sel);
    btn.remove();
  });
}

function control(f, v, def) {
  const ph = def ? `placeholder="${esc(def)}"` : "";
  if (f.type === "select")
    return `<select data-key="${f.key}"><option value="">${def ? "Default (" + esc(def) + ")" : "—"}</option>${f.options.map((o) => `<option ${o === v ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
  if (f.type === "toggle") {
    const on = (v || def || "").toLowerCase() !== "false";
    // a <label>, so clicking the knob flips the (invisible) checkbox
    return `<label class="switch"><input type="checkbox" data-key="${f.key}" data-toggle ${on ? "checked" : ""}><span class="knob"></span></label>`;
  }
  if (f.type === "secret") return `<input type="password" data-key="${f.key}" value="${esc(v)}" placeholder="Not set" autocomplete="off">`;
  if (f.type === "number") return `<input type="number" step="${f.step || 0.1}" data-key="${f.key}" value="${esc(v)}" ${ph}>`;
  if (f.type === "model") {
    const ms = S.options?.ollama_models || [];
    return `<select data-key="${f.key}">${[...new Set([v, def, ...ms].filter(Boolean))].map((m) => `<option ${m === v ? "selected" : ""}>${esc(m)}</option>`).join("")}</select>`;
  }
  if (f.type === "voice")
    return `<input data-key="${f.key}" value="${esc(v)}" placeholder="Voice ID" spellcheck="false"><button class="ghost" data-load="voices">Browse</button>`;
  if (f.type === "gcal")
    return `<input data-key="${f.key}" data-multi="${!!f.multi}" value="${esc(v)}" placeholder="${esc(def || "primary")}" spellcheck="false"><button class="ghost" data-load="gcals">Choose</button>`;
  if (f.type === "device")
    return `<input data-key="${f.key}" data-dir="${f.dir}" value="${esc(v)}" placeholder="System default" style="max-width:120px"><button class="ghost" data-load="devices">Choose</button>`;
  return `<input data-key="${f.key}" value="${esc(v)}" ${ph} spellcheck="false">`;
}

async function loadVoices() {
  const r = await api("/api/elevenlabs/voices");
  if (r.error) return toast(r.error, true);
  if (!r.voices.length) return toast("No voices available for this key.", true);
  $$("[data-load=voices]").forEach((btn) => {
    const input = btn.previousElementSibling;
    const sel = document.createElement("select");
    sel.dataset.key = input.dataset.key;
    sel.innerHTML = `<option value="">—</option>` + r.voices.map((v) =>
      `<option value="${esc(v.id)}" ${v.id === input.value ? "selected" : ""}>${esc(v.name)} · ${esc(v.category)}${v.accent ? " · " + esc(v.accent) : ""}</option>`).join("");
    input.replaceWith(sel);
    btn.remove();
  });
  toast("Free plan: only 'premade' voices work through the API.");
}

async function loadDevices() {
  const r = await api("/api/devices");
  if (!r.devices.length) return toast("Couldn't list audio devices.", true);
  $$("[data-load=devices]").forEach((btn) => {
    const input = btn.previousElementSibling;
    const wantIn = input.dataset.dir === "in";
    const sel = document.createElement("select");
    sel.dataset.key = input.dataset.key;
    sel.innerHTML = `<option value="">System default</option>` + r.devices.filter((d) => (wantIn ? d.inp : d.out)).map((d) =>
      `<option value="${d.i}" ${String(d.i) === input.value ? "selected" : ""}>${esc(d.name)}</option>`).join("");
    input.replaceWith(sel);
    btn.remove();
  });
}

$("#saveSettings").addEventListener("click", async () => {
  const body = {};
  $$("#settingsForm [data-key]").forEach((el) => {
    body[el.dataset.key] = el.dataset.toggle !== undefined ? String(el.checked)
      : el.multiple ? [...el.selectedOptions].map((o) => o.value).join(",") : el.value;
  });
  try {
    const r = await api("/api/settings", { method: "PUT", body });
    toast(r.saved.length ? "Settings saved" : "Nothing changed");
    await loadOptions();
    loadSettings();
  } catch (e) { toast(e.message, true); }
});

/* ------------------------------------------------------------------ boot */
(async function boot() {
  try {
    await loadOptions();
  } catch (e) {
    toast("Couldn't load options: " + e.message, true);
  }
  loadCalendar();
  loadRequest(true);
  connect();
})();
