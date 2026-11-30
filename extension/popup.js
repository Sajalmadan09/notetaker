const $ = id => document.getElementById(id);
const send = m => chrome.runtime.sendMessage(m);
const clock = ms => { const s = Math.floor(ms / 1000); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
const hhmm = ms => new Date(ms).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
const MEET_ROOM = /^https:\/\/meet\.google\.com\/[a-z]{3}-[a-z]{4}-[a-z]{3}/i;
const STAGES = { uploading: "Saving the recording", queued: "Waiting", loading: "Loading audio",
  diarizing: "Telling speakers apart", transcribing: "Writing it down" };
let st = { phase: "idle" }, cfg = {}, tab = null, timer = null, appPoll = null;

// Ask Chrome for the extension's real mic permission (a saved flag goes stale if the extension
// is reinstalled); keep the flag the recorder reads in sync.
async function micAllowed() {
  const ok = (await navigator.permissions.query({ name: "microphone" }).catch(() => ({ state: "prompt" }))).state === "granted";
  await chrome.storage.local.set({ micGranted: ok });
  return ok;
}

function banner(msg) { $("banner").hidden = !msg; $("banner").textContent = msg || ""; }
const level = v => `${Math.min(100, Math.round(Math.sqrt(v || 0) * 260))}%`;
const recordingId = () => st.via === "app" ? st.meetingId : st.jobId;

function render() {
  const onMeet = !!tab && MEET_ROOM.test(tab.url || "");
  $("meetIdle").hidden = !(st.phase === "idle" && onMeet);
  $("otherIdle").hidden = !(st.phase === "idle" && !onMeet);
  $("rec").hidden = st.phase !== "recording";
  $("proc").hidden = st.phase !== "processing";
  $("pill").textContent = { recording: "● REC", processing: "Writing" }[st.phase] || "Ready";
  $("pill").className = "pill" + (st.phase === "recording" ? " rec" : st.phase === "processing" ? " busy" : "");

  if (st.phase === "idle" && onMeet) {
    $("mtitle").textContent = (tab.title || "Google Meet").replace(/^Meet - /, "");
    $("mhint").textContent = cfg.autoRecord ? "Automatic recording is on: it starts 5 s after you join."
      : "Or press ⌥⇧R on the Meet tab.";
  }
  clearInterval(timer);
  if (st.phase !== "recording") { clearInterval(appPoll); appPoll = null; }
  if (st.phase === "recording") {
    const tick = () => $("timer").textContent = clock(Date.now() - st.startedAt);
    tick(); timer = setInterval(tick, 500);
    $("rtitle").textContent = st.title || "Meeting";
    $("micname").textContent = st.mic === false ? "Your mic is off: only the meeting is recorded."
      : `${st.via === "app" ? "Recorded by the Kiroku app" : "Recorded in Chrome"} · ${st.micLabel || "your mic"}`;
    if (st.levels) { $("lvlMic").style.width = level(st.levels.mic); $("lvlTab").style.width = level(st.levels.tab); }
    $("live").hidden = !st.preview;
    $("live").textContent = st.preview || "";
    $("live").scrollTop = 1e6;
    if (st.via === "app" && !appPoll) appPoll = setInterval(async () => {  // levels come from the app
      const m = await fetch(`${cfg.server}/api/meeting/${st.meetingId}`).then(r => r.json()).catch(() => null);
      if (m?.levels) { $("lvlMic").style.width = level(m.levels.mic); $("lvlTab").style.width = level(m.levels.others); }
      if (m?.warnings?.length) banner(m.warnings.join(" · ") + (m.warnings.some(w => /meeting audio/.test(w))
        ? " (System Settings → Privacy & Security → Screen & System Audio Recording → allow Kiroku)" : ""));
    }, 1500);
  }
  if (st.phase === "processing") {
    $("stage").textContent = STAGES[st.stage] || "Working…";
    $("pbar").style.width = `${Math.max(4, (st.progress || 0) * 100)}%`;
    $("opennotes").hidden = !recordingId();
  }
  if (st.message && st.phase === "idle") banner(st.message);
}

async function refresh() {
  ({ state: st, settings: cfg } = await send({ type: "status" }));
  render();
  if (st.phase === "idle" && !st.message) {  // say it before recording, not after a silent meeting
    banner(!cfg.mic ? "Your own voice won't be recorded: “Include my voice” is off in Settings."
      : !(await micAllowed()) ? "The first recording asks once for the microphone, so your voice is included." : "");
  }
}

async function loadUpcoming(force) {
  $("upWrap").hidden = !cfg.icsUrl;
  if (!cfg.icsUrl) return;
  const note = t => { $("up").innerHTML = ""; $("up").append(Object.assign(document.createElement("div"), { className: "hint", textContent: t })); };
  note("Loading…");
  const { items, error } = await send({ type: "upcoming", force });
  if (error && !items.length) return note("Calendar: " + error);
  if (!items.length) return note("Nothing in the next 12 hours.");
  $("up").innerHTML = "";
  for (const o of items.slice(0, 5)) {
    const row = document.createElement("div"); row.className = "ev";
    const live = o.start <= Date.now();
    row.innerHTML = `<span class="w ${live ? "now" : ""}">${live ? "now" : hhmm(o.start)}</span><span class="t"></span>`;
    row.querySelector(".t").textContent = o.summary || "(no title)";
    if (o.meetUrl) { const b = document.createElement("button"); b.className = "btn"; b.textContent = "Join";
      b.onclick = () => send({ type: "join", url: o.meetUrl }); row.appendChild(b); }
    $("up").appendChild(row);
  }
}

// Settings save as you change them.
async function saveSettings() {
  const settings = { server: $("server").value.trim().replace(/\/$/, "") || "http://127.0.0.1:8010", lang: $("lang").value,
    mode: $("mode").value, mic: $("mic").checked, autoCapture: $("auto").checked, icsUrl: $("ics").value.trim(),
    suggest: $("suggest").checked, autoRecord: $("autorec").checked };
  const icsChanged = settings.icsUrl !== cfg.icsUrl;
  await send({ type: "save-settings", settings });
  $("saved").textContent = "Saved ✓"; setTimeout(() => $("saved").textContent = "", 1200);
  await refresh();
  if (icsChanged) loadUpcoming(true);
}
const showSettings = on => { $("home").hidden = on; $("settings").hidden = !on; };

async function init() {
  [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  await refresh();
  $("server").value = cfg.server; $("lang").value = cfg.lang; $("mode").value = cfg.mode || "";
  $("mic").checked = cfg.mic; $("auto").checked = cfg.autoCapture; $("suggest").checked = cfg.suggest;
  $("autorec").checked = cfg.autoRecord; $("ics").value = cfg.icsUrl;
  for (const id of ["autorec", "mic", "suggest", "auto", "lang", "mode", "server", "ics"]) $(id).onchange = saveSettings;
  fetch(cfg.server + "/api/health").catch(() => banner("The Kiroku app isn't running. Open Kiroku first."));
  loadUpcoming(false);
}

$("start").onclick = async () => {
  banner(""); $("start").disabled = true;
  if (cfg.mic && !(await micAllowed())) {  // one-time: grant the mic, then that window starts recording
    const url = chrome.runtime.getURL(`mic.html?tab=${tab.id}&title=${encodeURIComponent(tab.title || "")}`);
    await chrome.windows.create({ url, type: "popup", width: 460, height: 300, focused: true });
    return window.close();
  }
  const r = await send({ type: "start", tabId: tab.id, title: tab.title });
  $("start").disabled = false;
  if (!r.ok) banner(r.error);
  await refresh();
};
$("stop").onclick = async () => { await send({ type: "stop" }); await refresh(); };
$("opennotes").onclick = () => { chrome.tabs.create({ url: `${cfg.server}/app/#/r/${recordingId()}` }); window.close(); };
$("instant").onclick = () => { send({ type: "instant-meet" }); window.close(); };
$("dash").onclick = () => { chrome.tabs.create({ url: cfg.server + "/app/" }); window.close(); };
$("join").onclick = async () => { const r = await send({ type: "join", url: $("link").value }); if (r.ok) window.close(); else banner(r.error); };
$("link").onkeydown = e => { if (e.key === "Enter") $("join").click(); };
$("refresh").onclick = () => loadUpcoming(true);
$("grant").onclick = e => { e.preventDefault(); send({ type: "grant-mic" }); };
$("gear").onclick = () => showSettings(true);
$("back").onclick = () => showSettings(false);
chrome.storage.session.onChanged.addListener(c => { if (c.st) { st = c.st.newValue; render(); } });
init();
