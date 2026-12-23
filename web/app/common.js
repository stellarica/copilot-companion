// Shared by the app and the admin page.

export const native = Boolean(window.Capacitor?.isNativePlatform?.());

const saved = (key) => localStorage.getItem(key) || "";
export const session = {
  get server() { return native ? saved("server") : ""; },
  get token() { return saved("token"); },
  save(server, token) {
    if (native) localStorage.setItem("server", server);
    localStorage.setItem("token", token);
  },
  clear() { localStorage.removeItem("token"); },
};

export class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

export async function api(method, path, body, server = session.server) {
  let reply;
  try {
    reply = await fetch(server + path, {
      method,
      headers: { "Content-Type": "application/json", ...(session.token && { Authorization: `Bearer ${session.token}` }) },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(30000),
    });
  } catch {
    throw new ApiError(0, "The server cannot be reached");
  }
  const data = await reply.json().catch(() => null);
  if (!reply.ok) throw new ApiError(reply.status, data?.error || `The server answered with error ${reply.status}`);
  if (data === null) throw new ApiError(0, "That address is not a companion server");
  return data;
}

// h("button.primary", { onclick }, "Text"). Children are text or nodes, never markup.
export function h(tag, props = {}, ...children) {
  const [name, ...classes] = tag.split(".");
  const node = document.createElement(name);
  if (classes.length) node.className = classes.join(" ");
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value);
  }
  node.append(...children.flat(3).filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

export function toast(message) {
  const node = h("div.toast", { role: "status" }, message);
  document.body.append(node);
  setTimeout(() => node.remove(), 5000);
}

// Runs an action with its button disabled, and shows what went wrong.
export async function act(button, action) {
  if (button) button.disabled = true;
  try {
    return await action();
  } catch (error) {
    if (!(error instanceof ApiError)) console.error(error);
    toast(error.message);
  } finally {
    if (button) button.disabled = false;
  }
}

// A modal form. `submit` gets the fields; throwing keeps the dialog open and shows the message.
export function dialog(title, content, { confirm = "Save", danger = false, submit } = {}) {
  const error = h("p.error", { role: "alert", hidden: true });
  const ok = submit && h(danger ? "button.danger" : "button.primary", { type: "submit" }, confirm);
  const form = h("form", {
    onsubmit: async (event) => {
      event.preventDefault();
      ok.disabled = true;
      try {
        await submit(Object.fromEntries(new FormData(form)));
        box.close();
      } catch (problem) {
        error.textContent = problem.message;
        error.hidden = false;
      }
      ok.disabled = false;
    },
  }, h("h2", {}, title), content, error,
    h("div.actions", {}, h("button", { type: "button", onclick: () => box.close() }, submit ? "Cancel" : "Close"), ok));
  const box = h("dialog", { onclose: () => box.remove() }, form);
  document.body.append(box);
  box.showModal();
  return box;
}

export const field = (label, input) => h("label.field", {}, h("span", {}, label), input);
export const checkbox = (label, props) => h("label.check", {}, h("input", { type: "checkbox", ...props }), h("span", {}, label));

export async function copy(text) {
  if (navigator.clipboard) return navigator.clipboard.writeText(text);
  // Plain http pages have no clipboard API.
  const area = h("textarea", { value: text });
  document.body.append(area);
  area.select();
  const done = document.execCommand("copy");
  area.remove();
  if (!done) throw new Error("Copying was blocked. Select the text by hand");
}

export const status = { queued: "Waiting", running: "Transcribing", done: "Done", failed: "Failed", cancelled: "Cancelled" };

export function clock(seconds) {
  const s = Math.floor(seconds);
  const pad = (n) => String(n).padStart(2, "0");
  return s >= 3600 ? `${Math.floor(s / 3600)}:${pad(Math.floor(s / 60) % 60)}:${pad(s % 60)}` : `${Math.floor(s / 60)}:${pad(s % 60)}`;
}

export const when = (at) => new Date(at * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

export function size(bytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (bytes >= 1000 && i < units.length - 1) { bytes /= 1000; i++; }
  return `${bytes >= 10 || i === 0 ? Math.round(bytes) : bytes.toFixed(1)} ${units[i]}`;
}
