import { act, api, ApiError, checkbox, clock, copy, dialog, field, h, native, session, size, status, toast, when } from "./common.js";

const LANGUAGES = {
  auto: "Detect language", en: "English", es: "Spanish", pt: "Portuguese", fr: "French", de: "German", it: "Italian",
  nl: "Dutch", pl: "Polish", ru: "Russian", uk: "Ukrainian", tr: "Turkish", ar: "Arabic", hi: "Hindi",
  ja: "Japanese", ko: "Korean", zh: "Chinese",
};

let user = null;
let jobs = [];
let open = null; // the recording on screen, with its segments
let uploads = []; // { file, options, sent, error, request }
let recorder = null;
let poll = 0;
let drawn = "";

const page = h("div");
document.body.append(page);
const show = (title, back, actions, ...content) => page.replaceChildren(
  h("header.bar", {}, back && h("a.button", { href: "#/", ariaLabel: "Back" }, "←"), h("h1", {}, title), actions),
  h("main", {}, content));

// -- signing in ---------------------------------------------------------------

function signIn(message = "") {
  clearTimeout(poll);
  user = open = null;
  jobs = [];
  const error = h("p.error", { role: "alert" }, message);
  const form = h("form.card.stack", {
    onsubmit: async (event) => {
      event.preventDefault();
      error.textContent = "";
      const data = Object.fromEntries(new FormData(form));
      let server = (data.server || "").trim().replace(/\/+$/, "");
      if (server && !/^https?:\/\//.test(server)) server = `http://${server}`;
      try {
        const reply = await api("POST", "/api/login", { name: data.name, password: data.password }, server);
        session.save(server, reply.token);
        user = reply.user;
        refresh();
      } catch (problem) {
        error.textContent = problem.message;
      }
    },
  },
    native && field("Server address", h("input", { name: "server", required: true, value: session.server, placeholder: "192.168.1.20:8770", inputMode: "url", autocapitalize: "none" })),
    field("Name", h("input", { name: "name", required: true, autocomplete: "username", autocapitalize: "none" })),
    field("Password", h("input", { name: "password", type: "password", required: true, autocomplete: "current-password" })),
    error, h("button.primary", {}, "Sign in"));
  show("Copilot Companion", false, null, form);
}

// -- keeping up with the server --------------------------------------------------

const openId = () => location.hash.match(/^#\/job\/(\w+)$/)?.[1];

async function refresh() {
  clearTimeout(poll);
  const id = openId();
  let offline = false;
  try {
    if (id) {
      const job = await api("GET", `/api/jobs/${id}`);
      if (id !== openId()) return;
      open = job;
    } else {
      ({ jobs, user } = await api("GET", "/api/jobs"));
      if (openId()) return;
      open = null;
    }
  } catch (error) {
    if (error.status === 401) { session.clear(); return signIn(user ? "Your session ended. Sign in again." : ""); }
    if (error.status === 404 && id) { location.hash = "#/"; return; }
    offline = error.message;
  }
  draw(offline);
  const busy = open ? ["queued", "running"].includes(open.status) : jobs.some((j) => ["queued", "running"].includes(j.status));
  clearTimeout(poll);
  poll = setTimeout(refresh, document.hidden ? 30000 : busy ? 2000 : 10000);
}

function draw(offline = false) {
  if (recorder) return; // the recording screen keeps itself up to date
  const next = JSON.stringify([open, jobs, user, offline, uploads.map((u) => u.error)]);
  if (next === drawn) return;
  drawn = next;
  if (open) drawJob(offline); else drawHome(offline);
}
const redraw = () => { drawn = ""; draw(); };

// -- home -----------------------------------------------------------------------

const options = { language: localStorage.getItem("language") || "auto", keep: null };

function drawHome(offline) {
  const picker = h("input", { type: "file", accept: "audio/*,.m4a,.ogg,.opus,.webm", multiple: true, hidden: true, onchange: () => {
    for (const file of picker.files) upload(file);
  } });
  show("Transcripts", false, user && h("button.plain", { onclick: account }, user.name),
    offline && h("p.warn", { role: "status" }, `${offline}. Trying again…`),
    h("section.card.stack", {},
      user && h("p.muted", {}, h("span", { className: `dot ${user.pc.online ? "on" : ""}` }), " ",
        user.pc.online ? `Transcribed on ${user.pc.name}` : `${user.pc.name} is offline. Recordings wait until it is back.`),
      h("div.sources", {},
        h("button.primary", { onclick: (e) => act(e.target, record) }, "Record"),
        h("button", { onclick: () => picker.click() }, "Choose files"), picker),
      h("div.row", {},
        h("select", { ariaLabel: "Language", onchange: (e) => localStorage.setItem("language", options.language = e.target.value) },
          Object.entries(LANGUAGES).map(([code, name]) => h("option", { value: code, selected: code === options.language }, name))),
        checkbox("Keep the audio on the server", { checked: options.keep ?? user?.keep_audio, onchange: (e) => { options.keep = e.target.checked; } }))),
    h("ul.list", {}, uploads.map(uploadRow), jobs.map((job) => h("li", {}, h("a.card", { href: `#/job/${job.id}` },
      h("strong", {}, job.title), h("span.muted", {}, summary(job)),
      job.status === "running" && h("progress", { value: job.progress, ariaLabel: "Progress" }))))),
    !jobs.length && !uploads.length && !offline && h("p.muted", {}, "Record something or choose an audio file. The transcript appears here."));
}

function summary(job) {
  const parts = [when(job.created)];
  if (job.duration) parts.push(clock(job.duration));
  if (job.status === "running") parts.push(`${Math.round(job.progress * 100)}% on ${job.pc_name}`);
  else if (job.status === "queued") parts.push(job.pc_online ? `Waiting for ${job.pc_name}` : `Waiting: ${job.pc_name} is offline`);
  else if (job.status !== "done") parts.push(status[job.status]);
  return parts.join(" · ");
}

// -- uploading --------------------------------------------------------------------

function upload(file) {
  const item = { file, options: { ...options, keep: options.keep ?? user?.keep_audio ?? false }, sent: 0, error: "" };
  uploads.push(item);
  send(item);
}

function send(item) {
  item.error = "";
  item.sent = 0;
  const query = new URLSearchParams({ filename: item.file.name, language: item.options.language, keep_audio: item.options.keep ? "1" : "0" });
  const request = item.request = new XMLHttpRequest();
  request.open("POST", `${session.server}/api/jobs?${query}`);
  request.setRequestHeader("Authorization", `Bearer ${session.token}`);
  request.upload.onprogress = (e) => { item.sent = e.loaded / e.total; if (item.bar) item.bar.value = item.sent; };
  request.onload = () => {
    let reply = {};
    try { reply = JSON.parse(request.responseText); } catch { /* a proxy's error page */ }
    if (request.status === 201) { uploads = uploads.filter((u) => u !== item); refresh(); return; }
    item.error = reply.error || (request.status === 413 ? "The file is too large for the server or its proxy" : `Error ${request.status}`);
    redraw();
  };
  request.onerror = () => { item.error = "The upload was interrupted"; redraw(); };
  request.send(item.file);
  redraw();
}

function uploadRow(item) {
  const drop = () => { item.request.abort(); uploads = uploads.filter((u) => u !== item); redraw(); };
  item.bar = item.error ? null : h("progress", { value: item.sent, ariaLabel: "Upload progress" });
  return h("li.card", {}, h("strong", {}, item.file.name),
    item.error ? h("p.error", {}, item.error) : h("span.muted", {}, `Uploading ${size(item.file.size)}`), item.bar,
    h("div.row", {},
      item.error && h("button", { onclick: () => send(item) }, "Try again"),
      item.error && !native && h("a.button", { href: URL.createObjectURL(item.file), download: item.file.name }, "Save the file"),
      h("button", { onclick: () => (item.error ? discard(drop) : drop()) }, item.error ? "Discard" : "Cancel")));
}

const discard = (drop) => dialog("Discard this file?", h("p", {}, "It was not uploaded. A recording made here exists nowhere else."),
  { confirm: "Discard", danger: true, submit: async () => drop() });

addEventListener("beforeunload", (event) => { if (uploads.length || recorder) event.preventDefault(); });

// -- recording ----------------------------------------------------------------------

async function record() {
  if (!navigator.mediaDevices?.getUserMedia) {
    throw new Error("Browsers only allow recording on https pages. Use https, or upload a file");
  }
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true }).catch(() => { throw new Error("The microphone is not available. Check its permission"); });
  const type = ["audio/webm;codecs=opus", "audio/mp4"].find((t) => MediaRecorder.isTypeSupported(t));
  const parts = [];
  const started = new Date();
  let keep = true;
  let elapsed = 0;
  recorder = new MediaRecorder(stream, { mimeType: type, audioBitsPerSecond: 48000 });
  recorder.ondataavailable = (e) => e.data.size && parts.push(e.data);
  let lock = null;
  const stayAwake = async () => { lock = await navigator.wakeLock?.request("screen").catch(() => null); };
  const onVisible = () => { if (!document.hidden) stayAwake(); };
  document.addEventListener("visibilitychange", onVisible);
  stayAwake();

  const time = h("p.recording", {}, "0:00");
  const timer = setInterval(() => { if (recorder?.state === "recording") time.textContent = clock(elapsed += 1); }, 1000);
  recorder.onstop = () => {
    clearInterval(timer);
    document.removeEventListener("visibilitychange", onVisible);
    lock?.release();
    stream.getTracks().forEach((t) => t.stop());
    const mime = recorder.mimeType;
    recorder = null;
    if (keep && parts.length) {
      const pad = (n) => String(n).padStart(2, "0");
      const stamp = `${started.getFullYear()}-${pad(started.getMonth() + 1)}-${pad(started.getDate())} ${pad(started.getHours())}.${pad(started.getMinutes())}`;
      upload(new File(parts, `Recording ${stamp}.${mime.includes("mp4") ? "m4a" : "webm"}`, { type: mime }));
    }
    redraw();
  };
  recorder.start(1000);
  const pause = h("button", { onclick: () => {
    if (recorder.state === "recording") { recorder.pause(); pause.textContent = "Resume"; } else { recorder.resume(); pause.textContent = "Pause"; }
  } }, "Pause");
  show("Recording", false, null, h("section.card.stack", {}, time,
    h("p.muted", {}, "Keep the app open and the screen on while recording."),
    h("div.sources", {}, pause, h("button.primary", { onclick: () => recorder.stop() }, "Stop and transcribe")),
    h("button.plain.danger", { onclick: () => dialog("Discard this recording?", h("p", {}, "It cannot be recovered."),
      { confirm: "Discard", danger: true, submit: async () => { keep = false; recorder?.stop(); } }) }, "Discard")));
}

// -- one transcript --------------------------------------------------------------------

const plain = (job) => job.segments.map((s) => s.text).join("\n");
const link = async (id, kind) => session.server + (await api("POST", `/api/jobs/${id}/ticket`, { kind })).path;

async function download(id, kind) {
  const url = await link(id, kind);
  if (native) window.open(url); // opens the phone's browser, which saves the file
  else h("a", { href: url, download: "" }).click();
}

let player = null; // reused by redraws, so it keeps its position

function drawJob(offline) {
  const job = open;
  const finished = !["queued", "running"].includes(job.status);
  if (player?.dataset.job !== job.id || !job.has_audio) player = null;
  const seek = (at) => act(null, async () => {
    if (!player.src) player.src = await link(job.id, "audio");
    player.currentTime = at;
    player.play().catch(() => {}); // leaving the page interrupts it
  });
  if (job.has_audio && finished && !player) {
    player = h("audio", { controls: true, preload: "none" });
    player.dataset.job = job.id;
    link(job.id, "audio").then((url) => { if (player && !player.src) player.src = url; }).catch(() => {});
  }
  const run = (path) => (event) => act(event.target, async () => { await api("POST", `/api/jobs/${job.id}/${path}`); await refresh(); });
  const playing = player && !player.paused;
  show(job.title, true, h("button.plain", { onclick: rename }, "Rename"),
    offline && h("p.warn", { role: "status" }, `${offline}. Trying again…`),
    h("section.card.stack", {},
      h("p.muted", {}, summary(job), job.detected && ` · ${job.detected}`),
      job.status === "running" && h("progress", { value: job.progress, ariaLabel: "Progress" }),
      job.error && h("p.error", {}, job.error),
      job.status === "failed" && job.has_audio && h("p.muted", {}, "The audio stays on the server until you try again or delete this."),
      job.segments.length > 0 && h("div.row", {},
        h("button", { onclick: (e) => act(e.target, async () => { await copy(plain(job)); toast("Copied"); }) }, "Copy text"),
        job.status === "done" && ["txt", "srt", "vtt", "json"].map((kind) =>
          h("button", { ariaLabel: `Download ${kind.toUpperCase()}`, onclick: (e) => act(e.target, () => download(job.id, kind)) }, `↓ ${kind.toUpperCase()}`))),
      player,
      h("div.row", {},
        !finished && h("button", { onclick: run("cancel") }, "Cancel"),
        finished && job.has_audio && h("button", { onclick: job.status === "done" ? () => again(job) : run("retry") }, job.status === "done" ? "Transcribe again" : "Try again"),
        finished && job.has_audio && h("button", { onclick: (e) => act(e.target, () => download(job.id, "audio")) }, `↓ Audio (${size(job.size)})`),
        job.status === "done" && job.has_audio && h("button", { onclick: () => dropAudio(job) }, "Delete audio"),
        h("button.danger", { onclick: () => remove(job) }, "Delete"))),
    h("section.transcript", { ariaLabel: "Transcript" }, job.segments.map((s) => h("p", {},
      player ? h("button", { onclick: () => seek(s.start), ariaLabel: `Play from ${clock(s.start)}` }, clock(s.start)) : h("time", {}, clock(s.start)),
      h("span", {}, s.text)))),
    job.status === "done" && !job.segments.length && h("p.muted", {}, "No speech was found in this recording."));
  if (playing) player.play().catch(() => {}); // moving it in the page paused it
}

function rename() {
  const job = open;
  dialog("Rename", field("Title", h("input", { name: "title", required: true, maxLength: 200, value: job.title })),
    { submit: async ({ title }) => { await api("PATCH", `/api/jobs/${job.id}`, { title }); refresh(); } });
}
const again = (job) => dialog("Transcribe again?", h("p", {}, "This replaces the current transcript."),
  { confirm: "Transcribe again", submit: async () => { await api("POST", `/api/jobs/${job.id}/retry`); refresh(); } });
const dropAudio = (job) => dialog("Delete the audio?", h("p", {}, "The transcript stays. The audio cannot be recovered."),
  { confirm: "Delete audio", danger: true, submit: async () => { await api("PATCH", `/api/jobs/${job.id}`, { keep_audio: false }); refresh(); } });
const remove = (job) => dialog("Delete this recording?", h("p", {}, "The transcript and any audio on the server are deleted for good."),
  { confirm: "Delete", danger: true, submit: async () => { await api("DELETE", `/api/jobs/${job.id}`); location.hash = "#/"; } });

// -- account -----------------------------------------------------------------------------

function account() {
  const box = dialog(user.name, h("div.stack", {},
    h("p.muted", {}, `Your recordings are transcribed on ${user.pc.name}. An admin can change that.`),
    session.server && h("p.muted", {}, `Server: ${session.server}`),
    checkbox("Keep audio by default", { checked: user.keep_audio, onchange: (e) => act(e.target, async () => {
      user = await api("PATCH", "/api/me", { keep_audio: e.target.checked });
      options.keep = null;
      redraw();
    }) }),
    user.role === "admin" && !native && h("a.button", { href: "/admin/" }, "Server admin"),
    h("button", { type: "button", onclick: () => { box.close(); password(); } }, "Change password"),
    h("button", { type: "button", onclick: async () => {
      if (uploads.length) return toast("Wait for the uploads, or discard them first");
      box.close();
      await api("POST", "/api/logout").catch(() => {});
      session.clear();
      location.hash = "#/";
      signIn();
    } }, "Sign out")));
}

function password() {
  dialog("Change password", h("div.stack", {},
    field("Current password", h("input", { name: "old", type: "password", required: true, autocomplete: "current-password" })),
    field("New password (8 characters or more)", h("input", { name: "new", type: "password", required: true, minLength: 8, autocomplete: "new-password" })),
    h("p.muted", {}, "Your other devices will be signed out.")),
  { submit: async (data) => { session.save(session.server, (await api("POST", "/api/password", data)).token); toast("Password changed"); } });
}

// ------------------------------------------------------------------------------------------

addEventListener("hashchange", () => { if (session.token) { drawn = ""; refresh(); } });
document.addEventListener("visibilitychange", () => { if (!document.hidden && session.token) refresh(); });
if (session.token) refresh(); else signIn();
