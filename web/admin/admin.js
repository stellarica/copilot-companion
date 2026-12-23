import { act, api, checkbox, clock, copy, dialog as openDialog, field, h, session, size, status, toast, when } from "/common.js";

let data = null;
let me = null;
let poll = 0;
let drawn = "";
const page = h("div");
document.body.append(page);

function signIn(message = "") {
  clearTimeout(poll);
  const error = h("p.error", { role: "alert" }, message);
  const form = h("form.card.stack", {
    onsubmit: async (event) => {
      event.preventDefault();
      try {
        const reply = await api("POST", "/api/login", Object.fromEntries(new FormData(form)));
        session.save("", reply.token);
        start();
      } catch (problem) { error.textContent = problem.message; }
    },
  },
    field("Name", h("input", { name: "name", required: true, autocomplete: "username" })),
    field("Password", h("input", { name: "password", type: "password", required: true, autocomplete: "current-password" })),
    error, h("button.primary", {}, "Sign in"));
  page.replaceChildren(h("header.bar", {}, h("h1", {}, "Companion server")), h("main", {}, form));
}

async function start() {
  try {
    me = await api("GET", "/api/me");
    if (me.role !== "admin") return signIn("This page is for admins.");
    await refresh();
  } catch (error) { signIn(error.status === 401 ? "" : error.message); }
}

async function refresh() {
  clearTimeout(poll);
  let offline = "";
  try {
    data = await api("GET", "/api/admin/overview");
  } catch (error) {
    if ([401, 403].includes(error.status)) return signIn("Sign in again.");
    offline = error.message;
  }
  // Redrawing would close an open menu or drop the focus of whoever is typing.
  if (!document.querySelector("dialog[open]") && document.activeElement?.tagName !== "SELECT") draw(offline);
  clearTimeout(poll);
  poll = setTimeout(refresh, document.hidden ? 15000 : 2000);
}

const change = (button, method, path, body) => act(button, async () => { await api(method, path, body); drawn = ""; document.activeElement?.blur(); await refresh(); });
const button = (label, onclick, kind = "") => h(`button${kind}`, { type: "button", onclick }, label);
// Fetches the new state before a form closes, so the next one starts from it.
function dialog(title, content, { submit, ...options } = {}) {
  const box = openDialog(title, content, { ...options, submit: submit && (async (form) => { await submit(form); await refresh(); }) });
  box.addEventListener("close", () => draw(""));
}
const table = (heads, rows, empty) => h("div.card.table", {}, rows.length
  ? h("table", {}, h("thead", {}, h("tr", {}, heads.map((t) => h("th", {}, t)))), h("tbody", {}, rows))
  : h("p.muted", { style: "padding:.85rem" }, empty));
const cells = (...content) => h("tr", {}, content.map((c, i) => h(i ? "td" : "td.name", {}, c)));

function draw(offline) {
  const { server, pcs, users, jobs, events, audio } = data;
  const { now, disk_free, ...fixed } = server;
  const next = JSON.stringify([fixed, Math.floor(now / 60), pcs.map((p) => ({ ...p, last_seen: 0 })), users, jobs, events[0], audio, offline]);
  if (next === drawn) return;
  drawn = next;
  const active = jobs.filter((j) => ["queued", "running"].includes(j.status));
  const up = now - server.started;
  const scroll = document.querySelector(".log")?.scrollTop || 0;
  page.replaceChildren(
    h("header.bar", {}, h("h1", {}, "Companion server"), h("a.button", { href: "/" }, "Open the app"),
      button("Sign out", async () => { await api("POST", "/api/logout").catch(() => {}); session.clear(); signIn(); }, ".plain")),
    h("main", {},
      offline && h("p.warn", { role: "status" }, `${offline}. Trying again…`),
      h("section.card", {}, h("dl.facts", {}, Object.entries({
        "Transcribing": jobs.filter((j) => j.status === "running").length,
        "Waiting": jobs.filter((j) => j.status === "queued").length,
        "PCs online": `${pcs.filter((p) => p.online && p.enabled).length} of ${pcs.filter((p) => p.enabled).length}`,
        "Audio stored": `${audio.files} ${audio.files === 1 ? "file" : "files"}, ${size(audio.bytes)}`,
        "Disk free": size(disk_free),
        "Up": up >= 86400 ? `${Math.floor(up / 86400)} days` : up >= 3600 ? `${Math.floor(up / 3600)} h` : `${Math.floor(up / 60)} min`,
        "Version": server.version,
      }).map(([k, v]) => h("div", {}, h("dt", {}, k), h("dd", {}, v))))),
      h("section", {}, h("h2", {}, "In progress"), table(["Recording", "User", "PC", "State", ""], active.map(jobRow), "Nothing is being transcribed.")),
      h("section", {}, h("div.row", {}, h("h2.grow", {}, "PCs"), button("Add a PC", addPc)),
        table(["PC", "State", "Model", "System", "Version", ""], pcs.map((pc) => pcRow(pc, jobs)))),
      h("section", {}, h("div.row", {}, h("h2.grow", {}, "Users"), button("Add a user", addUser)),
        table(["User", "Transcribes on", "Role", "Keeps audio", ""], users.map(userRow))),
      h("section", {}, h("h2", {}, "Finished"), table(["Recording", "User", "PC", "State", ""], jobs.filter((j) => !active.includes(j)).slice(0, 30).map(jobRow), "Nothing yet.")),
      h("section", {}, h("h2", {}, "Activity"), h("ul.card.log", {}, events.map((e) =>
        h("li", { className: e.level === "error" ? "error" : "" }, h("time", {}, when(e.at)), e.text))))));
  document.querySelector(".log").scrollTop = scroll;
}

const pcOptions = (selected) => data.pcs.filter((p) => p.enabled || p.id === selected || !data.pcs.some((q) => q.enabled))
  .map((p) => h("option", { value: p.id, selected: p.id === selected }, p.enabled ? p.name : `${p.name} (cannot transcribe)`));

function jobRow(job) {
  const unfinished = ["queued", "running"].includes(job.status);
  const state = {
    running: () => [`${Math.round(job.progress * 100)}%`, job.duration ? ` of ${clock(job.duration)}` : "", h("progress", { value: job.progress, ariaLabel: "Progress" })],
    queued: () => (job.pc_online ? "Waiting" : h("span.warn", {}, "Waiting: PC is offline")),
    failed: () => h("span.error", {}, `Failed: ${job.error}`),
  }[job.status]?.() ?? `${status[job.status]}${job.finished && job.started ? ` in ${clock(job.finished - job.started)}` : ""}`;
  return cells([job.filename, h("div.muted", {}, `${when(job.created)} · ${size(job.size)}${job.has_audio ? "" : " · audio deleted"}`)], job.user_name,
    job.pc_name, state, h("div.row", {},
      job.has_audio && button(unfinished ? "Move" : "Run again", () => move(job, unfinished)),
      unfinished && button("Cancel", (e) => change(e.target, "POST", `/api/admin/jobs/${job.id}/cancel`))));
}

function move(job, unfinished) {
  dialog(unfinished ? "Move to another PC" : "Transcribe again", h("div.stack", {}, h("p", {}, job.filename),
    field("PC", h("select", { name: "pc_id" }, pcOptions(job.pc_id))),
    job.status === "done" && h("p.muted", {}, "This replaces the current transcript.")),
  { confirm: unfinished ? "Move" : "Transcribe", submit: (form) => api("POST", `/api/admin/jobs/${job.id}/queue`, form) });
}

function pcRow(pc, jobs) {
  const own = pc.id === "server";
  const working = jobs.find((j) => j.pc_id === pc.id && j.status === "running");
  const state = !pc.enabled ? "Only forwards audio" : working ? `Transcribing ${working.filename}` : pc.online ? "Ready"
    : pc.last_seen ? `Offline since ${when(pc.last_seen)}` : "Never connected";
  return cells([pc.name, pc.info.host && h("div.muted", {}, pc.info.host)],
    [h("span", { className: `dot ${pc.online && pc.enabled ? "on" : ""}` }), " ", state], pc.info.model || "", pc.info.system || "", pc.info.version || "",
    !own && h("div.row", {},
      button("New token", () => dialog(`New token for ${pc.name}?`, h("p", {}, "The current token stops working at once."),
        { confirm: "Make a new token", submit: async () => showToken(pc.name, (await api("POST", `/api/admin/pcs/${pc.id}/token`)).token) })),
      button("Remove", () => dialog(`Remove ${pc.name}?`, h("p", {}, "It can no longer connect. Finished transcripts stay."),
        { confirm: "Remove", danger: true, submit: () => api("DELETE", `/api/admin/pcs/${pc.id}`) }), ".danger")));
}

function addPc() {
  dialog("Add a PC", field("Name", h("input", { name: "name", required: true, maxLength: 60, placeholder: "Gaming PC" })),
    { confirm: "Add", submit: async ({ name }) => showToken(name, (await api("POST", "/api/admin/pcs", { name })).token) });
}

function showToken(name, token) {
  const command = `python3 companion.py agent --server ${location.origin}`;
  dialog(`Connect ${name}`, h("div.stack", {},
    h("p", {}, "On that PC, in a copy of this repository, run:"), h("code.token", {}, command),
    h("p", {}, "It asks for this token once. The token is not shown again."), h("code.token", {}, token),
    ["localhost", "127.0.0.1"].includes(location.hostname) && h("p.warn", {}, "Replace the address with one that PC can reach."),
    h("button", { type: "button", onclick: (e) => act(e.target, async () => { await copy(token); toast("Copied"); }) }, "Copy the token")));
}

function userRow(user) {
  const path = `/api/admin/users/${user.id}`;
  return cells([user.name, user.disabled && h("div.muted", {}, "Disabled")],
    h("select", { ariaLabel: `PC for ${user.name}`, onchange: (e) => change(e.target, "PATCH", path, { pc_id: e.target.value }) }, pcOptions(user.pc_id)),
    user.role === "admin" ? "Admin" : "User", user.keep_audio ? "Yes" : "No",
    h("div.row", {}, button("Edit", () => editUser(user)),
      user.id !== me.id && button("Delete", () => dialog(`Delete ${user.name}?`, h("p", {}, "All of their transcripts and audio are deleted for good."),
        { confirm: "Delete", danger: true, submit: () => api("DELETE", path) }), ".danger")));
}

const roles = (selected) => [["user", "User"], ["admin", "Admin"]].map(([v, t]) => h("option", { value: v, selected: v === selected }, t));

function addUser() {
  dialog("Add a user", h("div.stack", {},
    field("Name", h("input", { name: "name", required: true, maxLength: 60, autocomplete: "off" })),
    field("Password (8 characters or more)", h("input", { name: "password", type: "password", required: true, minLength: 8, autocomplete: "new-password" })),
    field("Transcribes on", h("select", { name: "pc_id" }, pcOptions())),
    field("Role", h("select", { name: "role" }, roles("user")))),
  { confirm: "Add", submit: (form) => api("POST", "/api/admin/users", form) });
}

function editUser(user) {
  dialog(user.name, h("div.stack", {},
    field("New password (blank keeps the current one)", h("input", { name: "password", type: "password", minLength: 8, autocomplete: "new-password" })),
    field("Role", h("select", { name: "role" }, roles(user.role))),
    checkbox("Keep audio by default", { name: "keep_audio", checked: user.keep_audio }),
    checkbox("Disabled: cannot sign in", { name: "disabled", checked: user.disabled })),
  { submit: async (form) => {
    const changes = { role: form.role, keep_audio: "keep_audio" in form, disabled: "disabled" in form };
    for (const key of Object.keys(changes)) if (changes[key] === user[key]) delete changes[key];
    if (form.password) changes.password = form.password;
    await api("PATCH", `/api/admin/users/${user.id}`, changes);
  } });
}

document.addEventListener("visibilitychange", () => { if (!document.hidden && data) refresh(); });
if (session.token) start(); else signIn();
