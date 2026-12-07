// agentbus review UI. Plain JS, no build step.
// Everything agent-supplied is rendered with textContent via h(); never innerHTML.
"use strict";

const TOKEN_KEY = "agentbus.adminToken";
const GROUP_KEY = "agentbus.group";
const PAGE_KEY = "agentbus.page";
const LANES_KEY = "agentbus.exploreLanes";
// Top-level pages.
const PAGES = ["explore", "threads", "manage"];
const REVIEWER_PREAMBLE =
  "Below is a transcript of AI agents collaborating over agentbus (a message bus between " +
  "coding agents). Review it as a post-mortem:\n" +
  "1. What went wrong, or less well than it should have? Cite message ids.\n" +
  "2. What went well (briefly)?\n" +
  "3. What concrete changes to the agents' instructions (skills) would have helped? Propose " +
  "exact text edits, and only changes the transcript motivates.\n\n---\n\n";

const $ = (id) => document.getElementById(id);

const state = {
  token: null,
  groups: [],
  group: null,
  threads: new Map(), // id -> summary
  freshThreads: new Set(),
  thread: null, // the open thread's loaded messages and snapshot metadata
  agents: [],
  tab: "messages",
  page: "threads", // top-level page
  threadsSeq: 0, // bumped on every thread-list request
  removedThreads: new Set(), // archived or deleted this group session (threads_removed)
  stream: null, // AbortController
  agentsTimer: null,
  // Staleness guards: results started under an older generation/selection are discarded.
  gen: 0, // bumped on every group switch
  conn: 0, // bumped on every stream connection; a dead connection's resync must not apply
  openSeq: 0, // bumped on every openThread
  searchSeq: 0,
  loadingThread: null,
  threadLoad: null,
  loadingResync: false,
  viewSeen: new Set(), // message frames newer than the view snapshot
  pendingMsgs: [], // live messages for loadingThread, applied once it loads
  // The open thread under a time filter: "show all" pressed, and whether the first message in
  // the range is marked (not when a specific message was asked for). Kept across a resync.
  rangeView: { since: null, until: null, showAll: false, mark: false },
  // The thread list's filter, sent whole to the hub. Kept for the session only: a deep
  // link from Explore is a glance, not a mode.
  threadFilter: noFilter(""),
  reloadTimer: null, // a coalesced list reload (frames the page can't decide exactly)
  // Thread frames are ordered by `rev`: the highest seen per thread, listed or
  // not, and the frames that arrive while a list request is in flight, applied after it.
  seenRev: new Map(),
  threadsLoading: false,
  threadFrames: [],
  // The open thread's own rev and the thread frames that raced the snapshot:
  // each consumer orders frames against its own snapshot.
  viewRev: 0,
  pendingThreadFrames: [],
  pendingFor: null, // the thread the pending messages and summaries belong to
  // The Participants pane: the open thread's people, the latest request, and message
  // frames that raced it.
  people: null,
  peopleSeq: 0,
  peopleTimer: null,
  peopleRaced: null,
  peopleDirty: false,
};

function noFilter(status) {
  return { status, agents: [], match: "any", kinds: [], since: null, until: null };
}

const timeFiltered = (f = state.threadFilter) => f.since !== null || f.until !== null;
const inRange = (iso, f = state.threadFilter) =>
  (f.since === null || iso >= f.since) && (f.until === null || iso <= f.until); // ISO, same format

// ---------- small helpers ----------

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

function toast(message, isError = false) {
  const t = $("toast");
  t.textContent = message;
  t.className = isError ? "toast error" : "toast";
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (t.hidden = true), isError ? 6000 : 2500);
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })
    : d.toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

function ago(iso) {
  if (!iso) return "never";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return `${Math.round(s)}s ago`;
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}

function hue(name) {
  let x = 0;
  for (const ch of name || "") x = (x * 31 + ch.codePointAt(0)) >>> 0;
  return x % 360;
}

function senderEl(name, retired) {
  const el = h("span", { class: "sender" });
  el.style.setProperty("--sender-hue", hue(name)); // CSSOM, which the CSP allows (style attributes it doesn't)
  el.append(h("span", { class: retired ? "retired" : null, title: retired ? "retired" : null }, name + (retired ? "†" : "")));
  return el;
}

function fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

// ---------- API ----------

class ApiError extends Error {
  constructor(status, error, detail) {
    super(`${status} ${error}${detail ? ": " + JSON.stringify(detail) : ""}`);
    this.status = status;
    this.error = error;
  }
}

async function api(path, { method = "GET", body, raw = false, headers = {} } = {}) {
  const init = { method, headers: { Authorization: `Bearer ${state.token}`, ...headers } };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers["Content-Type"] = "application/json";
  }
  const res = await fetch(path, init);
  if (!res.ok) {
    let err = { error: "http_error", detail: res.statusText };
    try { err = await res.json(); } catch (_) { /* not JSON */ }
    if (res.status === 401 && path.startsWith("/v1/admin")) showLogin("That token was rejected.");
    throw new ApiError(res.status, err.error, err.detail);
  }
  return raw ? res : res.json();
}

const q = (params) =>
  new URLSearchParams(Object.entries(params).filter(([, v]) => v !== null && v !== undefined && v !== "")).toString();

async function guarded(fn) {
  try {
    return await fn();
  } catch (e) {
    toast(e.message || String(e), true);
    return undefined;
  }
}

// ---------- login ----------

function showLogin(message) {
  state.token = null;
  try { localStorage.removeItem(TOKEN_KEY); } catch (_) { /* storage unavailable */ }
  stopStream();
  $("app").hidden = true;
  $("login").hidden = false;
  $("login-error").hidden = !message;
  $("login-error").textContent = message || "";
  $("token-input").focus();
}

async function login(token) {
  state.token = token;
  try {
    state.groups = await api("/v1/admin/groups");
  } catch (e) {
    showLogin(e.status === 401 ? "That token was rejected." : `Can't reach the hub: ${e.message}`);
    return;
  }
  try { localStorage.setItem(TOKEN_KEY, token); } catch (_) { /* storage unavailable */ }
  $("login").hidden = true;
  $("app").hidden = false;
  let saved = null;
  try { saved = localStorage.getItem(GROUP_KEY); } catch (_) { /* storage unavailable */ }
  const fromHash = decodeURIComponent(location.hash.slice(1)).split("/")[0];
  const names = state.groups.map((g) => g.name);
  const group = [fromHash, saved, "default", names[0]].find((g) => g && names.includes(g));
  renderGroups();
  await selectGroup(group);
  const threadFromHash = decodeURIComponent(location.hash.slice(1)).split("/")[1];
  let page = null;
  try { page = localStorage.getItem(PAGE_KEY); } catch (_) { /* storage unavailable */ }
  // A thread link means Threads; otherwise the page last used (default Threads).
  showPage(threadFromHash || !PAGES.includes(page) ? "threads" : page);
  if (threadFromHash) openThread(threadFromHash);
}

// ---------- pages and account ----------

function showPage(name) {
  state.page = name;
  try { localStorage.setItem(PAGE_KEY, name); } catch (_) { /* storage unavailable */ }
  for (const tab of document.querySelectorAll(".page-tab")) {
    const on = tab.dataset.page === name;
    tab.classList.toggle("active", on);
    tab.setAttribute("aria-selected", String(on));
  }
  const managing = name === "manage";
  const exploring = name === "explore";
  // Leaving Threads drops a thread from the link, so a reload restores this page.
  if (name !== "threads" && state.group && location.hash.includes("/")) {
    history.replaceState(null, "", `#${encodeURIComponent(state.group)}`);
  }
  $("app").classList.toggle("managing", managing);
  $("manage").hidden = !managing;
  $("app").classList.toggle("exploring", exploring);
  $("explore").hidden = !exploring;
  if (exploring) startExplore();
  else stopExplore();
  // Manage is hub-wide: the picker stays in place (no layout shift) but is dimmed.
  $("group-select").disabled = managing;
  $("group-select").title = managing ? "Manage is hub-wide: it isn't tied to a group" : "";
  renderLock();
  if (managing) loadManage();
  else hideConfirm();
}

function toggleAccount(open = $("account-menu").hidden) {
  $("account-menu").hidden = !open;
  $("account-btn").setAttribute("aria-expanded", String(open));
  if (!open) return;
  $("account-hub").textContent = location.origin;
  fetch("/v1/health")
    .then((r) => r.json())
    .then((hd) => { $("account-version").textContent = hd.version || "?"; })
    .catch(() => { $("account-version").textContent = "unreachable"; });
}

// ---------- groups ----------

function renderGroups() {
  const sel = $("group-select");
  sel.replaceChildren(...state.groups.map((g) => h("option", { value: g.name }, g.name)));
  if (state.group) sel.value = state.group;
  renderLock();
}

// Read-only: locking is done in Manage. Shown on group-scoped pages only.
function renderLock() {
  const g = state.groups.find((x) => x.name === state.group);
  $("lock-badge").hidden = !(g && g.locked);
  // On Manage it keeps its space (invisible, not removed), so the picker doesn't move.
  $("lock-badge").classList.toggle("invisible", state.page === "manage");
}

async function selectGroup(name) {
  if (!name) return;
  const gen = ++state.gen;
  stopStream(); // before anything else: no old-group frame may land in the new group
  clearInterval(state.agentsTimer);
  state.group = name;
  state.removedThreads = new Set();
  state.threadFilter = noFilter(state.threadFilter.status); // its names and kinds were the old group's
  Object.assign(state, { seenRev: new Map(), threadsLoading: false, threadFrames: [] });
  renderChips();
  resetExplore(); // a new group: new nodes, new window data
  try { localStorage.setItem(GROUP_KEY, name); } catch (_) { /* storage unavailable */ }
  $("group-select").value = name;
  renderLock();
  closeThread();
  state.threads = new Map();
  state.agents = [];
  state.freshThreads.clear();
  $("thread-list").replaceChildren(h("li", { class: "hint" }, "Loading…"));
  $("people-list").replaceChildren(h("li", { class: "hint" }, "Loading…"));
  // Subscribe first; the snapshot loads once the hub confirms the subscription (gap-free).
  startStream(gen);
  // Presence is streamed; "waiting for messages" and "last bus call" are not, so poll for those.
  state.agentsTimer = setInterval(() => loadAgents(gen), 15000);
}

// ---------- threads list ----------

async function loadThreads(gen = state.gen, conn = null) {
  const group = state.group;
  const seq = ++state.threadsSeq; // a filter change mid-request: only the latest may land
  const f = state.threadFilter;
  const params = new URLSearchParams(q({ group, status: f.status, since: f.since, until: f.until }));
  for (const a of f.agents) params.append("agent", a);
  if (f.agents.length) params.set("match", f.match);
  for (const k of f.kinds) params.append("kind", k);
  state.threadsLoading = true;
  const list = await guarded(() => api(`/v1/admin/threads?${params}`));
  // stale: a newer request (another filter) was made, which owns the frame buffer; the group
  // changed (selectGroup dropped the buffer); or the connection that asked for it is gone
  if (seq !== state.threadsSeq || gen !== state.gen) return;
  state.threadsLoading = false;
  const raced = state.threadFrames; // frames that arrived while this was in flight
  state.threadFrames = [];
  if (list && (conn === null || conn === state.conn)) {
    // a list fetched before a removal must not bring the removed threads back
    state.threads = new Map(list.filter((t) => !state.removedThreads.has(t.id)).map((t) => [t.id, t]));
    for (const t of list) state.seenRev.set(t.id, Math.max(state.seenRev.get(t.id) ?? 0, t.rev ?? 0));
  }
  for (const t of raced) applyThreadFrame(t); // newer than the snapshot only, by rev
  renderThreads();
}

// Shared by the thread list, the thread header and search hints so the fallback can't diverge.
function threadLabel(t, names) {
  return t.title || (names || t.participants || []).join(", ") || t.id;
}

// The list's predicate on what a frame can tell: status and participants. Time and
// kind need the thread's messages; see applyThreadFrame.
function threadPasses(t, f = state.threadFilter) {
  if (f.status && t.status !== f.status) return false;
  if (!f.agents.length) return true;
  const people = new Set(t.participants || []);
  return f.match === "all" ? f.agents.every((a) => people.has(a)) : f.agents.some((a) => people.has(a));
}

function renderThreads() {
  const ranged = timeFiltered();
  const items = [...state.threads.values()]
    .filter((t) => threadPasses(t))
    .sort((a, b) => (b.last_activity || "").localeCompare(a.last_activity || ""));
  const ul = $("thread-list");
  if (!items.length) {
    const any = state.threadFilter.agents.length || state.threadFilter.kinds.length || ranged;
    ul.replaceChildren(h("li", { class: "hint" }, any ? "No threads match these filters." : "No threads yet."));
    return;
  }
  ul.replaceChildren(
    ...items.map((t) =>
      h(
        "li",
        {
          class: [
            state.thread && state.thread.thread.id === t.id ? "selected" : "",
            state.freshThreads.has(t.id) ? "fresh" : "",
          ].join(" "),
          onclick: () => openThread(t.id),
          "data-thread": t.id,
        },
        h("span", { class: "t-title" }, threadLabel(t)),
        h(
          "span",
          { class: "t-sub" },
          h("span", { class: "who" }, `${t.message_count} msg · ${(t.participants || []).join(", ")}`),
          ranged && t.in_range !== null && t.in_range !== undefined ? h("span", { class: "in-range" }, `${t.in_range} in range`) : null,
          t.status === "closed" ? h("span", { class: "badge" }, "closed") : null,
          h("span", null, fmtTime(t.last_activity)),
        ),
      ),
    ),
  );
}

// The active filters as chips above the list; status stays a select.
function renderChips() {
  const f = state.threadFilter;
  const box = $("thread-chips");
  const chip = (label, remove) => h("span", { class: "chip" }, h("span", { title: label }, label),
    h("button", { type: "button", "aria-label": `Remove filter: ${label}`, onclick: remove }, "×"));
  const parts = [];
  if (f.agents.length) {
    parts.push(chip(`${f.match === "all" && f.agents.length > 1 ? "between" : "with"}: ${f.agents.join(", ")}`,
      () => setThreadFilter({ agents: [], match: "any" })));
    if (f.agents.length > 1) {
      parts.push(h("button", { type: "button", class: "link", id: "chip-match",
        title: "any: threads with any of them; all: threads with every one of them",
        onclick: () => setThreadFilter({ match: f.match === "all" ? "any" : "all" }) },
      f.match === "all" ? "all of them" : "any of them"));
    }
  }
  if (f.kinds.length) parts.push(chip(`kind: ${f.kinds.map(kindName).join(", ")}`, () => setThreadFilter({ kinds: [] })));
  if (timeFiltered(f)) {
    const label = f.since && f.until ? `${fmtTime(f.since)} – ${fmtTime(f.until)}`
      : f.since ? `since ${fmtTime(f.since)}` : `until ${fmtTime(f.until)}`;
    parts.push(chip(label, () => setThreadFilter({ since: null, until: null })));
  }
  if (parts.length) parts.push(h("button", { type: "button", class: "link", id: "chips-clear", onclick: () => setThreadFilter(noFilter(f.status)) }, "Clear"));
  box.replaceChildren(...parts);
  box.hidden = !parts.length;
}

function setThreadFilter(change) {
  replaceThreadFilter({ ...state.threadFilter, ...change });
  loadThreads();
}

// A new filter, and the open thread's range view with it: a changed range shows (and marks)
// afresh, whatever "show all" said about the old one.
function replaceThreadFilter(f, { navigate = true } = {}) {
  const old = state.threadFilter;
  state.threadFilter = f;
  $("status-filter").value = f.status;
  renderChips();
  if (old.since === f.since && old.until === f.until) return;
  const id = state.loadingThread || state.thread?.thread.id;
  if (navigate && id && (timeFiltered(f) || state.loadingThread)) openThread(id);
  applyRange();
}

// Under a time or kind filter, a frame can't say whether a thread not in the list now matches
// (its other messages decide); the hub can. Reloads are coalesced, and the guard in
// loadThreads drops all but the latest.
function scheduleThreadsReload() {
  if (state.reloadTimer) return;
  state.reloadTimer = setTimeout(() => {
    state.reloadTimer = null;
    loadThreads();
  }, 250);
}

// ---------- thread view ----------

function showOnly(id) {
  for (const v of ["empty", "thread-view", "search-view", "new-thread-view"]) $(v).hidden = v !== id;
}

function closeThread() {
  state.openSeq += 1; // an in-flight snapshot must not reopen it
  state.loadingThread = null;
  state.thread = null;
  state.people = null;
  state.peopleSeq += 1; // a request in flight is for the closed thread
  renderPeople();
  applyRange();
  showOnly("empty");
  renderThreads();
}

function openThread(id, highlight, options = {}) {
  state.threadLoad = loadThreadView(id, highlight, options);
  return state.threadLoad;
}

async function loadThreadView(id, highlight, { resync = false, direction = null, latest = false, conn = null } = {}) {
  const current = state.thread?.thread.id === id ? state.thread : null;
  if (direction && (!current || state.loadingThread)) return;
  const merge = current && (resync || direction);
  const forward = direction === "newer" || (resync && current?.follow);
  const first = current?.messages[0], last = current?.messages.at(-1);
  const { since, until } = state.threadFilter;
  const params = { since, until };
  if (direction === "older") params.before = first.seq;
  else if (forward) params.after = current.loadedSeq;
  else if (resync && current) {
    params.around = last?.id;
  } else if (highlight) params.around = highlight;
  else if (!latest && timeFiltered()) params.focus = "range";

  const seq = ++state.openSeq;
  const gen = state.gen;
  state.loadingThread = id;
  state.loadingResync = resync;
  if (state.pendingFor !== id) {
    Object.assign(state, { pendingFor: id, pendingMsgs: [], pendingThreadFrames: [] });
  }
  const data = await guarded(() => api(`/v1/admin/threads/${encodeURIComponent(id)}/view?${q(params)}`));
  if (seq !== state.openSeq || gen !== state.gen) return; // a newer open or group switch won
  state.loadingThread = null;
  if (state.removedThreads.has(id)) return; // archived or deleted meanwhile
  if (!data || (conn !== null && conn !== state.conn)) {
    if (state.thread?.thread.id === id) drainPending();
    return;
  }

  const box = $("messages");
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  const boxTop = box.getBoundingClientRect().top;
  const anchor = merge && Array.from($("message-list").children).find((el) =>
    el.getBoundingClientRect().bottom > boxTop,
  );
  const anchorY = anchor?.getBoundingClientRect().top;
  // The snapshot counts the whole thread, but only guarantees coverage through this page.
  const through = data.messages.at(-1)?.seq ?? 0;
  data.loadedSeq = merge ? Math.max(current.loadedSeq, forward ? through : 0) : through;
  if (merge) {
    const rows = new Map(current.messages
      .filter((m) => !forward || !data.has_newer || m.seq <= data.loadedSeq)
      .map((m) => [m.id, m]));
    for (const m of data.messages) {
      if (direction || forward || rows.has(m.id)) rows.set(m.id, m);
    }
    data.messages = [...rows.values()].sort((a, b) => a.seq - b.seq);
    data.blobs = { ...current.blobs, ...data.blobs };
    if (direction !== "older") data.has_older = current.has_older;
    data.has_newer = data.latest_seq > (data.messages.at(-1)?.seq ?? 0);
  }
  // Loading older messages keeps following live, including frames that raced that snapshot.
  data.follow = !data.has_newer || (direction === "older" && current.follow);
  if (!current) $("rename-form").hidden = true;
  if (!state.people || state.people.thread !== id) state.people = null;
  if (!merge) state.rangeView = { since, until, showAll: latest && state.rangeView.showAll, mark: !highlight };
  const previousRev = state.viewRev;
  state.thread = data;
  state.viewSeen.clear();
  state.viewRev = data.rev ?? 0;
  if (!merge || resync || state.viewRev !== previousRev) loadPeople(); // before raced messages
  state.freshThreads.delete(id);
  history.replaceState(null, "", `#${encodeURIComponent(state.group)}/${encodeURIComponent(id)}`);
  showOnly("thread-view");
  renderThreadHead();
  renderMessages(merge ? current.messages : null);
  renderThreads();
  setTab(state.tab);
  drainPending();
  applyRange();
  const focus = data.messages.find((m) => m.seq === data.focus_seq);
  if (!merge && focus) {
    const el = box.querySelector(`[data-msg="${CSS.escape(focus.id)}"]`);
    el.scrollIntoView({ block: highlight ? "center" : "start" });
    if (highlight) flash(el, "flash", 2000);
  } else if (anchor?.dataset.msg && (!resync || !nearBottom || !current.follow)) {
    const el = box.querySelector(`[data-msg="${CSS.escape(anchor.dataset.msg)}"]`);
    if (el) box.scrollTop += el.getBoundingClientRect().top - anchorY;
  } else {
    box.scrollTop = box.scrollHeight;
  }
}

function rangeOn() {
  const { since, until, showAll } = state.rangeView;
  return Boolean(state.thread?.range) && !showAll
    && since === state.threadFilter.since && until === state.threadFilter.until;
}

function markMessage(el, m, on) {
  el.classList.toggle("out-of-range", on && !inRange(m.created_at));
  el.classList.toggle("range-start", on && state.rangeView.mark && m.seq === state.thread.range.first_seq);
}

function applyRange() {
  const on = rangeOn();
  state.thread?.messages.forEach((m, i) => markMessage($("message-list").children[i], m, on));
  renderRangeBanner(on);
}

function renderRangeBanner(on) {
  const banner = $("range-banner");
  const f = state.threadFilter;
  if (!on) {
    banner.hidden = true;
    return;
  }
  const span = f.since && f.until ? `between ${fmtTime(f.since)} and ${fmtTime(f.until)}`
    : f.since ? `since ${fmtTime(f.since)}` : `until ${fmtTime(f.until)}`;
  const { count, total } = state.thread.range;
  fill(banner, h("span", { id: "range-count" }, `${count} of ${total} message${total === 1 ? "" : "s"} ${span}`),
    h("button", { type: "button", class: "link", id: "range-show-all", onclick: () => {
      state.rangeView.showAll = true;
      applyRange();
    } }, "show all"));
  banner.hidden = false;
}

function renderThreadHead() {
  const t = state.thread.thread;
  $("thread-title").textContent = threadLabel(
    t,
    state.thread.participants.filter((p) => p.current && !p.retired).map((p) => p.name),
  );
  $("thread-status").textContent = t.status;
  $("status-btn").textContent = t.status === "closed" ? "Reopen" : "Close";
  const people = state.thread.participants.map((p) => {
    const bits = [];
    if (p.origin === "human") bits.push("human");
    if (!p.current && !p.retired) bits.push("left");
    return h(
      "span",
      null,
      senderEl(p.name, p.retired),
      bits.length ? h("span", { class: "hint" }, ` (${bits.join(", ")})`) : null,
    );
  });
  const sep = (arr) => arr.flatMap((x, i) => (i ? [", ", x] : [x]));
  $("thread-meta").replaceChildren(
    h("code", null, t.id),
    h("span", null, `started ${fmtTime(t.created_at)} by ${t.created_by}`),
    h("span", null, "participants: ", ...sep(people)),
  );
}

function messageEl(m) {
  const blobs = state.thread.blobs || {};
  return h(
    "article",
    { class: "msg", "data-msg": m.id },
    h(
      "div",
      { class: "msg-head" },
      senderEl(m.from, m.from_retired),
      m.to ? h("span", null, "→ ", senderEl(m.to, m.to_retired)) : null,
      m.kind ? h("span", { class: "badge kind" }, m.kind) : null,
      h("span", { class: "time", title: m.created_at }, fmtTime(m.created_at)),
      h("span", { class: "mid", title: "Copy id", onclick: () => copy(m.id, "Message id copied") }, m.id),
    ),
    h("pre", { class: "body" }, m.body),
    m.refs && m.refs.length ? h("div", { class: "refs" }, m.refs.map((id) => blobEl(id, blobs[id]))) : null,
  );
}

function blobEl(id, meta) {
  const label = meta ? `${meta.name || id} · ${meta.mime} · ${fmtBytes(meta.size)}` : `${id} (unavailable)`;
  const box = h("div", { class: "ref" });
  const isText = meta && /^(text\/|application\/(json|xml|yaml|x-yaml|javascript|toml|x-sh))|\+(json|xml)$/.test(meta.mime.split(";")[0]);
  const head = h(
    "div",
    { class: "ref-head" },
    h("span", null, "📎 ", label),
    meta && isText ? h("button", { type: "button", class: "ghost", onclick: () => toggleBlob(id, box) }, "Show") : null,
    meta ? h("button", { type: "button", class: "ghost", onclick: () => downloadBlob(id, meta) }, "Download") : null,
  );
  box.append(head);
  return box;
}

async function toggleBlob(id, box) {
  const existing = box.querySelector("pre");
  if (existing) {
    existing.remove();
    return;
  }
  const res = await guarded(() => api(`/v1/admin/blobs/${encodeURIComponent(id)}?max_bytes=65536`, { raw: true }));
  if (!res) return;
  const text = new TextDecoder("utf-8", { fatal: false }).decode(await res.arrayBuffer());
  const total = Number(res.headers.get("X-Blob-Size") || 0);
  box.append(h("pre", null, text + (total > 65536 ? `\n… (${fmtBytes(total)} total; download for the rest)` : "")));
}

async function downloadBlob(id, meta) {
  const res = await guarded(() => api(`/v1/admin/blobs/${encodeURIComponent(id)}`, { raw: true }));
  if (!res) return;
  // Always octet-stream + download attribute: agent-supplied content is never rendered here.
  saveFile(new Blob([await res.arrayBuffer()], { type: "application/octet-stream" }), meta.name || id);
}

function saveFile(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = h("a", { href: url, download: filename });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function renderMessages(previous) {
  const msgs = state.thread.messages;
  const box = $("message-list");
  const existing = new Map(previous?.map((m, i) => [m.id, { m, el: box.children[i] }]));
  const fragment = document.createDocumentFragment();
  for (const m of msgs) {
    const old = existing.get(m.id);
    const reuse = old && old.m.from_retired === m.from_retired && old.m.to_retired === m.to_retired;
    fragment.append(reuse ? old.el : messageEl(m));
  }
  if (!msgs.length) fragment.append(h("p", { class: "hint" }, "No messages."));
  box.replaceChildren(fragment);
  renderMessageNavigation();
}

function renderMessageNavigation() {
  $("older-messages").hidden = !state.thread.has_older;
  $("newer-messages").hidden = !state.thread.has_newer;
  $("latest-messages").hidden = !state.thread.has_newer;
}

async function fillLiveBlobs(m, article) {
  const pending = m.refs.filter((id) => !(id in state.thread.blobs));
  if (!pending.length) return;
  const gen = state.gen;
  const metas = await Promise.all(pending.map((id) =>
    guarded(() => api(`/v1/admin/blobs/${encodeURIComponent(id)}/meta`)),
  ));
  if (gen !== state.gen || !article.isConnected || state.thread?.thread.id !== m.thread) return;
  for (const [i, meta] of metas.entries()) if (meta) state.thread.blobs[pending[i]] = meta;
  const refs = article.querySelector(".refs");
  const missing = new Set(pending);
  for (const [i, id] of m.refs.entries()) {
    if (missing.has(id) && state.thread.blobs[id]) refs.children[i].replaceWith(blobEl(id, state.thread.blobs[id]));
  }
}

function appendMessage(m) {
  if (state.loadingThread === m.thread) {
    state.pendingMsgs.push(m);
    return;
  }
  const t = state.thread;
  if (!t || t.thread.id !== m.thread || state.viewSeen.has(m.seq)) return;
  const count = m.seq > t.latest_seq;
  const display = m.seq > t.loadedSeq && (t.follow || m.seq < t.messages.at(-1)?.seq);
  if (!count && !display) return;
  if (count) state.viewSeen.add(m.seq);
  bumpPeople(m);
  const on = rangeOn();
  let changedStart = false;
  if (count && t.range && state.rangeView.since === state.threadFilter.since && state.rangeView.until === state.threadFilter.until) {
    t.range.total += 1;
    if (inRange(m.created_at)) {
      t.range.count += 1;
      if (t.range.first_seq === null || m.seq < t.range.first_seq) {
        t.range.first_seq = m.seq;
        changedStart = true;
      }
    }
  }
  if (display) {
    const box = $("messages"), list = $("message-list");
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
    const i = t.messages.findLastIndex((x) => x.seq <= m.seq) + 1;
    if (t.messages[i - 1]?.seq === m.seq) return;
    if (!t.messages.length) list.replaceChildren();
    t.messages.splice(i, 0, m);
    const el = messageEl(m);
    list.insertBefore(el, list.children[i] || null);
    markMessage(el, m, on);
    if (t.follow && t.has_newer && m.seq >= t.latest_seq) {
      t.has_newer = false;
      renderMessageNavigation();
    }
    if (m.refs?.length) fillLiveBlobs(m, el);
    if (nearBottom) box.scrollTop = box.scrollHeight;
  }
  if (changedStart) applyRange();
  else renderRangeBanner(on);
  if (state.tab === "events") loadEvents();
}

// ---------- events tab ----------

function setTab(tab) {
  state.tab = tab;
  $("tab-messages").classList.toggle("active", tab === "messages");
  $("tab-events").classList.toggle("active", tab === "events");
  $("messages").hidden = tab !== "messages";
  $("events").hidden = tab !== "events";
  $("post-form").hidden = tab !== "messages";
  if (tab === "events" && state.thread) loadEvents();
}

async function loadEvents() {
  const id = state.thread.thread.id;
  const gen = state.gen;
  const [ev, deliveries] = await Promise.all([
    guarded(() => api(`/v1/admin/events?${q({ thread: id, last_n: 500 })}`)),
    guarded(() => api(`/v1/admin/threads/${encodeURIComponent(id)}/deliveries`)),
  ]);
  if (!ev || !deliveries || gen !== state.gen || !state.thread || state.thread.thread.id !== id) return;
  const stateClass = { acked: "ok", leased: "warn", expired: "bad", cancelled: "" };
  $("events").replaceChildren(
    h("div", { class: "toolbar" }, h("button", { type: "button", class: "ghost", onclick: loadEvents }, "Refresh")),
    h("h4", null, `Deliveries (${deliveries.length})`),
    deliveries.length
      ? h("div", { class: "table-wrap" }, h(
          "table",
          null,
          h("thead", null, h("tr", null, ...["Agent", "State", "Leased", "Lease until", "Acked / cancelled", "Messages"].map((x) => h("th", null, x)))),
          h(
            "tbody",
            null,
            deliveries.map((d) =>
              h(
                "tr",
                null,
                h("td", null, d.agent),
                h("td", null, h("span", { class: `badge ${stateClass[d.state]}` }, d.state)),
                h("td", { title: d.created_at }, fmtTime(d.created_at)),
                h("td", { title: d.lease_expires }, fmtTime(d.lease_expires)),
                h("td", null, fmtTime(d.acked_at || d.cancelled_at)),
                h("td", { class: "payload" }, d.messages.join(" ")),
              ),
            ),
          ),
        ))
      : h("p", { class: "hint" }, "No deliveries yet."),
    h("h4", null, `Events (${ev.events.length}${ev.has_more ? ", most recent" : ""})`),
    h("div", { class: "table-wrap" }, h(
      "table",
      null,
      h("thead", null, h("tr", null, ...["Time", "Type", "Agent", "Details"].map((x) => h("th", null, x)))),
      h(
        "tbody",
        null,
        ev.events.map((e) =>
          h(
            "tr",
            null,
            h("td", { title: e.ts }, fmtTime(e.ts)),
            h("td", null, e.type),
            h("td", null, e.agent || "–"),
            h("td", { class: "payload" }, Object.entries(e.payload).map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`).join("  ")),
          ),
        ),
      ),
    )),
  );
}

// Keep the open thread's participant list current from a live `thread` event (names only).
function syncParticipants(names) {
  // A retired identity keeps its own row; a successor with its name is another one.
  const known = new Map(state.thread.participants.filter((p) => !p.retired).map((p) => [p.name, p]));
  for (const p of state.thread.participants) if (!p.retired) p.current = names.includes(p.name);
  for (const name of names) {
    if (known.has(name)) continue;
    const agent = state.agents.find((a) => a.name === name);
    state.thread.participants.push({ name, origin: agent ? agent.origin : "agent", current: true, retired: false });
  }
}

// ---------- export / prompt ----------

async function exportThread(format) {
  const id = state.thread.thread.id;
  const res = await guarded(() => api(`/v1/admin/export/thread/${encodeURIComponent(id)}?${q({ format, inline_blobs: "true", events: format === "json" ? "true" : "" })}`, { raw: true }));
  if (!res) return;
  saveFile(new Blob([await res.text()], { type: "application/octet-stream" }), `${id}.${format}`);
}

async function copy(text, done) {
  try {
    await navigator.clipboard.writeText(text);
    toast(done);
  } catch (_) {
    toast("Couldn't copy: the browser blocked clipboard access", true);
  }
}

async function copyReviewerPrompt() {
  const id = state.thread.thread.id;
  const res = await guarded(() => api(`/v1/admin/export/thread/${encodeURIComponent(id)}?${q({ format: "md", inline_blobs: "true", events: "true" })}`, { raw: true }));
  if (!res) return;
  copy(REVIEWER_PREAMBLE + (await res.text()), "Reviewer prompt copied: paste it into a fresh agent");
}

// ---------- posting ----------

async function postToThread(ev) {
  ev.preventDefault();
  const body = $("post-body").value;
  if (!body.trim() || !state.thread) return;
  const payload = { as: { group: state.group, name: $("post-as").value.trim() || "human" }, body, thread: state.thread.thread.id };
  if ($("post-kind").value.trim()) payload.kind = $("post-kind").value.trim();
  const res = await guarded(() => api("/v1/admin/messages", { method: "POST", body: payload, headers: { "Idempotency-Key": crypto.randomUUID() } }));
  if (res) {
    $("post-body").value = "";
    toast("Sent");
  }
}

async function startThread(ev) {
  ev.preventDefault();
  const payload = { as: { group: state.group, name: $("nt-as").value.trim() || "human" }, body: $("nt-body").value, to: $("nt-to").value.trim() };
  if ($("nt-kind").value.trim()) payload.kind = $("nt-kind").value.trim();
  if ($("nt-title").value.trim()) payload.title = $("nt-title").value.trim();
  if ($("nt-queue").checked && payload.to !== "*") payload.queue = true;
  const res = await guarded(() => api("/v1/admin/messages", { method: "POST", body: payload, headers: { "Idempotency-Key": crypto.randomUUID() } }));
  if (res) {
    if (res.recipient_active === false) toast(`${payload.to} is offline; it's waiting in their inbox`);
    $("nt-body").value = "";
    $("nt-title").value = "";
    await loadThreads();
    openThread(res.thread);
  }
}

// ---------- thread title and status ----------

function showRename(on) {
  $("rename-form").hidden = !on;
  if (on) {
    $("rename-input").value = state.thread.thread.title || "";
    $("rename-input").focus();
  }
}

// Thread summaries carry no revision, so edits are ordered by what the stream has delivered:
// a PATCH response is applied only if no thread event for that thread arrived after the
// request started. Otherwise the stream's state is at least as new (it also carries this
// edit), and applying the response could revert a newer one.
const threadEventSeen = new Map();
let threadEventCount = 0;
function noteThreadEvent(id) {
  threadEventSeen.set(id, ++threadEventCount);
}

async function patchThread(patch) {
  const id = state.thread && state.thread.thread.id;
  if (!id) return null;
  const seenBefore = threadEventSeen.get(id);
  const res = await guarded(() => api(`/v1/admin/threads/${encodeURIComponent(id)}`, { method: "PATCH", body: patch }));
  // The live stream also delivers the change; apply it now in case the stream is down.
  if (res && threadEventSeen.get(id) === seenBefore && state.thread && state.thread.thread.id === id) {
    Object.assign(state.thread.thread, { title: res.title, status: res.status });
    const row = state.threads.get(id);
    if (row) Object.assign(row, { title: res.title, status: res.status }); // its frame will follow
    renderThreadHead();
    renderThreads();
  }
  return res;
}

async function renameThread(ev) {
  ev.preventDefault();
  const id = state.thread && state.thread.thread.id;
  const title = $("rename-input").value.trim();
  if (!title) return;
  // Close the form only if it still belongs to this thread (the user may have moved on).
  if ((await patchThread({ title })) && state.thread && state.thread.thread.id === id) showRename(false);
}

async function toggleStatus() {
  const closing = state.thread && state.thread.thread.status !== "closed";
  if (closing && !window.confirm("Close this thread? Nobody can post to a closed thread until it is reopened.")) return;
  await patchThread({ status: closing ? "closed" : "open" });
}

// ---------- search ----------

function snippetEl(snippet) {
  // The hub marks matches with [ and ]; render those as <mark> without trusting any markup.
  const out = h("span");
  const re = /\[([^\]]*)\]/g;
  let last = 0;
  let m;
  while ((m = re.exec(snippet))) {
    out.append(snippet.slice(last, m.index), h("mark", null, m[1]));
    last = m.index + m[0].length;
  }
  out.append(snippet.slice(last));
  return out;
}

async function runSearch(ev) {
  if (ev) ev.preventDefault();
  const text = $("search-input").value.trim();
  if (!text) return;
  const seq = ++state.searchSeq;
  const gen = state.gen;
  const res = await guarded(() =>
    api(`/v1/admin/search?${q({ group: state.group, q: text, raw: $("search-raw").checked ? "true" : "", agent: $("search-agent").value, last_n: 100 })}`));
  if (!res || seq !== state.searchSeq || gen !== state.gen) return;
  showOnly("search-view");
  const titled = res.threads || [];
  $("search-title").textContent = `${res.results.length}${res.has_more ? "+" : ""} result${res.results.length === 1 ? "" : "s"} for “${text}”` +
    (titled.length ? ` · ${titled.length} thread title${titled.length === 1 ? "" : "s"}` : "");
  const titleHits = titled.map((t) =>
    h(
      "li",
      { class: "thread-hit", onclick: () => openThread(t.id) },
      h("div", { class: "msg-head" }, h("span", { class: "badge kind" }, "thread"), h("span", { class: "t-title" }, t.title), h("span", { class: "time" }, fmtTime(t.last_activity))),
      h("span", { class: "hint" }, (t.participants || []).join(", ")),
    ),
  );
  $("search-results").replaceChildren(
    ...titleHits,
    ...(res.results.length
      ? res.results.reverse().map((r) =>
          h(
            "li",
            { onclick: () => openThread(r.message.thread, r.message.id) },
            h("div", { class: "msg-head" }, senderEl(r.message.from, false), h("span", { class: "time" }, fmtTime(r.message.created_at)), h("span", { class: "hint" }, threadLabel(state.threads.get(r.message.thread) || { id: r.message.thread }))),
            snippetEl(r.snippet),
          ),
        )
      : titleHits.length ? [] : [h("li", { class: "hint" }, "No matches.")]),
  );
}

// ---------- agents ----------

async function loadAgents(gen = state.gen, conn = null) {
  const group = state.group;
  if (!group) return;
  const agents = await guarded(() => api(`/v1/admin/agents?${q({ group })}`));
  if (!agents || gen !== state.gen || (conn !== null && conn !== state.conn)) return; // stale
  state.agents = agents;
  renderPeople();
  if (state.page === "manage") loadManageAgents(); // the poll keeps Manage's table live too
  syncExploreAgents(); // presence frames carry only `active`; this poll also has `listening`
  const sel = $("search-agent");
  const current = sel.value;
  sel.replaceChildren(h("option", { value: "" }, "anyone"), ...agents.map((a) => h("option", { value: a.name }, a.name)));
  sel.value = current;
}

// ---------- the Participants pane ----------
// Scoped to the open thread: its people with stats relative to it, from the hub, kept current
// by frames. No controls: managing agents is on Manage. With no thread open, the group's
// agents, read-only.

function renderPeople() {
  const ul = $("people-list");
  const presence = (name) => state.agents.find((a) => a.name === name);
  const dot = (a) => h("span", { class: `presence ${a && a.active ? "active" : ""}`, title: a && a.active ? "active" : "offline" });
  const p = state.people;
  if (!state.thread || !p || p.thread !== state.thread.thread.id) {
    $("people-hint").textContent = state.thread ? "Loading…" : "No thread open: the group's agents.";
    if (state.thread) return ul.replaceChildren();
    ul.replaceChildren(...(state.agents.length
      ? state.agents.map((a) => h("li", { class: "agent", "data-agent": a.name },
          h("div", { class: "agent-name" }, dot(a), senderEl(a.name, false),
            a.origin === "human" ? h("span", { class: "badge" }, "human") : null),
          h("div", { class: "agent-sub" }, agentActivity(a))))
      : [h("li", { class: "hint" }, "No one has joined this group yet.")]));
    return;
  }
  $("people-hint").textContent = `${plural(p.rows.filter((r) => r.current).length, "participant")} in this thread`;
  ul.replaceChildren(...p.rows.map((r) => {
    const a = r.current ? presence(r.name) : null;
    const status = !r.current ? null : r.origin !== "agent" ? (a && a.active ? "active" : "offline")
      : !a || !a.active ? "offline" : a.listening ? "waiting" : "active";
    return h("li", { class: `agent${r.current ? "" : " former"}`, "data-person": r.name },
      h("div", { class: "agent-name" }, dot(a),
        h("button", { type: "button", class: "link", title: `Threads with ${r.name}`,
          onclick: () => setThreadFilter({ agents: [r.name], match: "any" }) }, senderEl(r.name, r.retired)),
        r.origin === "human" ? h("span", { class: "badge" }, "human") : null,
        r.retired ? h("span", { class: "badge" }, "retired") : !r.current ? h("span", { class: "badge" }, "left") : null),
      status ? h("div", { class: "agent-sub" }, status) : null,
      h("div", { class: "agent-stats" },
        h("span", { "data-stat": "sent" }, `sent ${r.sent}`),
        r.last_sent ? h("span", null, `last ${ago(r.last_sent)}`) : null,
        r.current ? h("span", null, `joined ${ago(r.joined_at)}`) : r.left_at ? h("span", null, `left ${ago(r.left_at)}`) : null,
        r.unread !== null ? h("span", { "data-stat": "unread" }, `unread ${r.unread}`) : null,
        r.leased ? h("span", null, "reading") : null));
  }));
}

// Latest request wins, for the open thread only; a response older than the view's state is
// dropped and asked again.
async function loadPeople() {
  const id = state.thread && state.thread.thread.id;
  if (!id) return;
  const seq = ++state.peopleSeq;
  state.peopleRaced = []; // message frames for this thread while the request is out
  state.peopleDirty = false; // a delivery or identity change while it's out
  const r = await guarded(() => api(`/v1/admin/threads/${encodeURIComponent(id)}/participants`));
  if (seq !== state.peopleSeq || !state.thread || state.thread.thread.id !== id) return;
  const raced = state.peopleRaced;
  state.peopleRaced = null;
  if (!r) return;
  if (r.rev < state.viewRev) return schedulePeople(); // older than the open thread's state
  state.people = { thread: id, rev: r.rev, seq: r.seq, rows: r.participants, counted: new Set() };
  for (const m of raced) bumpPeople(m); // past the snapshot's seq only
  renderPeople();
  // Unread changes (acks, leases) don't move the thread's rev, so the answer can't be ordered
  // against them: one that arrived while it was out may postdate it. Ask again.
  if (state.peopleDirty) schedulePeople();
}

// A delivery (unread) or identity change naming someone: refetch if they're in the pane, or,
// while the pane's request is out (its rows unknown yet), once it lands.
function peopleChanged(name, currentOnly) {
  if (state.peopleRaced) state.peopleDirty = true;
  const p = state.people;
  if (p && p.rows.some((r) => r.name === name && (r.current || !currentOnly))) schedulePeople();
}

function schedulePeople() {
  if (state.peopleTimer) return;
  state.peopleTimer = setTimeout(() => {
    state.peopleTimer = null;
    loadPeople();
  }, 250);
}

// A message in the open thread, as the hub will count it: the sender sent one more, and every
// other current agent has one more unread until it acks (the next delivery frame or refetch
// corrects that). Messages the snapshot already counts (seq), or seen already, are skipped.
function bumpPeople(m) {
  if (state.peopleRaced) state.peopleRaced.push(m);
  const p = state.people;
  if (!p || p.thread !== m.thread || m.seq <= p.seq || p.counted.has(m.id)) return;
  p.counted.add(m.id);
  const sender = p.rows.find((r) => r.current && r.name === m.from);
  if (!sender) return schedulePeople(); // joined by sending: the hub knows its row
  sender.sent += 1;
  if (!sender.last_sent || m.created_at > sender.last_sent) sender.last_sent = m.created_at;
  for (const r of p.rows) if (r !== sender && r.current && r.unread !== null) r.unread += 1;
  renderPeople();
}

// What peers can tell about an agent: blocked in a read, or when it last
// used the bus. Whether it's working or idle in between isn't visible to the hub.
function agentActivity(a) {
  if (a.origin !== "agent") return a.active ? "active now" : `last seen ${ago(a.last_seen)}`;
  if (!a.active) return `offline · last seen ${ago(a.last_seen)}`;
  if (a.listening) return "waiting for messages";
  return `active · last bus call ${ago(a.last_call)}`;
}

// ---------- explore ----------
// One group, one time window. Live mode: the window's right edge is now; one aggregate request,
// then stream frames keep it current. History mode: a brushed range; frames only count as
// "new since paused", and going back to live refetches. Agent text is only ever text nodes.

const SVGNS = "http://www.w3.org/2000/svg";
const WINDOW_MS = { "15m": 15 * 60e3, "1h": 3600e3, "7d": 7 * 86400e3, "30d": 30 * 86400e3 };
const LIFECYCLE = new Set(["thread_created", "thread_closed", "thread_join", "thread_leave"]);
const GRAPH_W = 860, GRAPH_H = 360, LANES_MAX = 12, LANE_H = 22, LABEL_W = 150;

const ex = {
  win: "1h", // preset of the live window
  mode: "live", // "live" | "history"
  since: null, until: null, // the loaded window (ISO; since null = all)
  data: null, series: null, msgs: [], events: [],
  newSince: 0, seq: 0, nodeKey: "", pos: new Map(), sel: null,
  loadedSince: 0, ticker: null, brush: null,
  // Frames that arrive while a snapshot loads wait here and are replayed onto it. The snapshot's
  // message seqs say which messages it already counts (none lost, none counted twice).
  // actSeq/serSeq: the newest message each snapshot counts (they can differ: two requests).
  // seenAct/seenSer: messages counted since, by seq. Frames can arrive out of seq order (each
  // publishes after its own commit), so sets, not high-water marks.
  loading: false, pending: [], actSeq: 0, serSeq: 0, seenAct: new Set(), seenSer: new Set(),
  openThreads: new Set(), hover: false, seenRev: new Map(),
  // motion: when each node last rang, count tweens in flight, and what tiles showed
  rung: new Map(), tweens: new Map(), tweening: false, tweenGen: 0, tileSeq: -1, lastShown: null,
  graphView: null,
  lanes: "threads", // timeline lane mode: "threads" | "agents"
};

const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// --- motion
// CSS animations on classes, transform/opacity/stroke only. Nothing starts under reduced
// motion or while the page is hidden. Each event moves at most one thing per element, and
// bursts coalesce: `flash` restarts a class, `ping` ignores a retrigger while it's on.
const calm = () => reducedMotion() || document.hidden;

function flash(el, cls, ms) {
  if (!el || calm()) return;
  el.classList.remove(cls);
  void el.getBoundingClientRect(); // restart the animation
  el.classList.add(cls);
  clearTimeout(el[`__${cls}`]);
  el[`__${cls}`] = setTimeout(() => el.classList.remove(cls), ms);
}

function ping(el, cls, ms) {
  if (el && !el.classList.contains(cls)) flash(el, cls, ms);
}

// The timeline redraws every second and the tiles on every frame, so their motion is kept by
// key and re-applied on each redraw with a negative delay: it carries on rather than restart.
const moving = new Map(); // key -> { cls, start, ms }

function startMotion(key, cls, ms) {
  if (calm()) return;
  const now = performance.now();
  // A key is otherwise only forgotten when it's drawn again after it ends, and a tick that
  // scrolled out never is: sweep the ended ones here (the map stays small).
  for (const [k, m] of moving) if (now - m.start >= m.ms) moving.delete(k);
  moving.set(key, { cls, start: now, ms });
}

function applyMotion(el, key) {
  const m = moving.get(key);
  if (!m) return el;
  const t = performance.now() - m.start;
  if (t >= m.ms || calm()) {
    moving.delete(key);
    return el;
  }
  el.classList.add(m.cls);
  el.style.animationDelay = `${-t}ms`;
  return el;
}

// A recipient's ring: a circle at its centre that grows by 24 while it fades, then goes. One
// per recipient per 300 ms, however many messages arrive.
function ringNode(name) {
  const p = ex.pos.get(name), a = ex.data.agents.find((x) => x.name === name);
  if (!p || !a || calm() || performance.now() - (ex.rung.get(name) || -1e9) < 300) return;
  ex.rung.set(name, performance.now());
  const r = nodeRadius(a);
  const ring = svg("circle", { class: "ring", cx: p.x.toFixed(1), cy: p.y.toFixed(1), r, "data-ring": name });
  ring.style.setProperty("--ring-scale", ((r + 24) / r).toFixed(3));
  ring.addEventListener("animationend", () => ring.remove());
  setTimeout(() => ring.remove(), 1000); // in case the animation never runs
  $("x-graph").append(ring);
}

const nodeEl = (name) => document.querySelector(`#x-graph .node[data-agent="${CSS.escape(name)}"]`);

// After the tiles redraw: a count that changed within the same snapshot tweens from the
// old value to the new one in integer steps (rAF) and flashes its tile; a grown last sparkline
// bar grows from 0; a new last message slides in. A fresh snapshot just shows its numbers.
function tileMotion() {
  const same = ex.tileSeq === ex.seq;
  if (!same || calm()) dropTweens(); // the numbers just drawn are shown as they are
  const prev = ex.lastShown || new Map();
  const shown = new Map();
  for (const el of document.querySelectorAll("#x-tiles .x-big[id]")) {
    const now = el.textContent;
    shown.set(el.id, now);
    const was = prev.get(el.id);
    const a = /^(\d+)(.*)$/.exec(was || ""), b = /^(\d+)(.*)$/.exec(now);
    if (same && a && b && was !== now) {
      startMotion(`tile:${el.id}`, "flash", 600);
      const tw = ex.tweens.get(el.id);
      const from = tw ? Math.round(tw.from + (tw.to - tw.from) * Math.min(1, (performance.now() - tw.start) / 400)) : Number(a[1]);
      if (!calm() && from !== Number(b[1])) ex.tweens.set(el.id, { from, to: Number(b[1]), rest: b[2], start: performance.now() });
      else ex.tweens.delete(el.id); // back where it is shown: the old target must not run on
    }
    const tw = ex.tweens.get(el.id);
    if (tw) el.textContent = `${Math.round(tw.from + (tw.to - tw.from) * Math.min(1, (performance.now() - tw.start) / 400))}${tw.rest}`;
    applyMotion(el.closest(".x-tile"), `tile:${el.id}`);
  }
  const buckets = ex.series.buckets, last = buckets[buckets.length - 1];
  if (last) {
    const key = `spark:${last.ts}`;
    shown.set("sparkTs", last.ts); // kept apart: an ISO time has colons
    shown.set("sparkN", last.total);
    const grew = last.total > (prev.get("sparkTs") === last.ts ? prev.get("sparkN") : 0);
    if (same && grew) startMotion(key, "grow", 400);
    const rects = document.querySelectorAll("#x-total ~ .x-spark rect");
    if (rects.length && last.total) applyMotion(rects[rects.length - 1], key);
  }
  const m = ex.data.last_message;
  shown.set("last", m ? m.id : "");
  if (same && m && prev.get("last") !== m.id) startMotion("last", "slide", 200);
  if ($("x-last")) applyMotion($("x-last"), "last");
  ex.lastShown = shown;
  ex.tileSeq = ex.seq;
  runTweens();
}

// One rAF loop per generation: a new snapshot, a group switch or calm motion bumps it, so a
// loop already queued can't write an older target over the authoritative count.
function runTweens() {
  if (ex.tweening || !ex.tweens.size) return;
  ex.tweening = true;
  const gen = ex.tweenGen;
  const step = (now) => {
    if (gen !== ex.tweenGen) return;
    if (calm()) return finishTweens();
    for (const [id, tw] of ex.tweens) {
      const el = $(id), k = Math.min(1, (now - tw.start) / 400);
      if (el) el.textContent = `${Math.round(tw.from + (tw.to - tw.from) * k)}${tw.rest}`;
      if (k >= 1 || !el) ex.tweens.delete(id);
    }
    if (ex.tweens.size) requestAnimationFrame(step);
    else ex.tweening = false;
  };
  requestAnimationFrame(step);
}

// Stop counting up: each number shows its target, which is the latest count drawn.
function finishTweens() {
  for (const [id, tw] of ex.tweens) if ($(id)) $(id).textContent = `${tw.to}${tw.rest}`;
  dropTweens();
}

// Forget the tweens without writing: the tiles were just drawn with the authoritative counts.
function dropTweens() {
  ex.tweens.clear();
  ex.tweenGen += 1;
  ex.tweening = false;
}

// The page went into the background (or a new snapshot replaced what was moving): end what's
// moving now, so nothing runs while hidden; the data carries on.
const TRANSIENT = ["ping", "arrive", "leave", "pulse", "reverse", "landing", "lit", "blink", "flash", "grow", "slide"];
function stopMotion() {
  finishTweens();
  moving.clear();
  for (const el of document.querySelectorAll("#explore .ring")) el.remove();
  for (const el of document.querySelectorAll(TRANSIENT.map((c) => `#explore .${c}`).join(","))) {
    el.classList.remove(...TRANSIENT);
    el.style.animationDelay = "";
  }
}

function svg(tag, attrs, ...children) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.setAttribute("class", v);
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

const tip = (text) => svg("title", null, text);
const kindName = (k) => (k ? k : "untagged");

function liveSince() {
  if (ex.win === "all") return null;
  if (ex.win === "today") {
    const d = new Date();
    d.setHours(0, 0, 0, 0);
    return d.toISOString();
  }
  return new Date(Date.now() - WINDOW_MS[ex.win]).toISOString();
}

function startExplore() {
  clearInterval(ex.ticker);
  // The live window's right edge slides at wall-clock speed; its left edge is refetched once it
  // has moved by a tenth of the window (counts are aggregates, so old messages must drop out).
  ex.ticker = setInterval(() => {
    if (state.page !== "explore" || ex.mode !== "live" || !ex.data) return;
    // Not under the pointer: redrawing would swap a tick or label out from under a click.
    if (!ex.hover) renderTimeline();
    const span = ex.win in WINDOW_MS ? WINDOW_MS[ex.win] : 0;
    if (span && Date.now() - ex.loadedSince > Math.max(60e3, span / 10)) loadExplore();
  }, 1000);
  loadExplore();
}

function stopExplore() {
  clearInterval(ex.ticker);
  ex.ticker = null;
}

function resetExplore() {
  ex.seq += 1;
  // A load in flight belongs to the old group: its buffered frames must not reach the new one.
  Object.assign(ex, { data: null, series: null, msgs: [], events: [], nodeKey: "", sel: null,
    loading: false, pending: [] });
  ex.pos = new Map();
  if (ex.mode !== "live") Object.assign(ex, { mode: "live", newSince: 0 });
  // the old group's graph and motion go with it
  stopMotion();
  $("x-graph").replaceChildren();
  Object.assign(ex, { rung: new Map(), lastShown: null, graphView: null });
}

async function loadExplore() {
  if (state.page !== "explore" || !state.group) return;
  const seq = ++ex.seq;
  const gen = state.gen;
  const group = state.group;
  const live = ex.mode === "live";
  const params = { group, since: live ? liveSince() : ex.since, until: live ? null : ex.until };
  // Buffered frames are kept until a snapshot (new or, if this load fails, the current one)
  // has absorbed them: a failed load must not strand them.
  ex.loading = live;
  const [data, series, evs] = await Promise.all([
    guarded(() => api(`/v1/admin/activity?${q(params)}`)),
    guarded(() => api(`/v1/admin/activity/series?${q(params)}`)),
    guarded(() => api(`/v1/admin/events?${q({ group, last_n: 500 })}`)),
  ]);
  if (seq !== ex.seq || gen !== state.gen) return; // stale: a newer load owns `loading`
  ex.loading = false;
  if (!data || !series) {
    // Failed: apply what arrived meanwhile to the snapshot we still have (seqs dedupe).
    const pending = ex.pending;
    ex.pending = [];
    if (ex.data) for (const f of pending) applyExploreBuffered(f);
    else ex.pending = pending; // nothing to apply them to yet; the next load will
    return;
  }
  ex.data = data;
  ex.series = series;
  ex.actSeq = data.seq;
  ex.serSeq = series.seq;
  ex.seenAct = new Set();
  ex.seenSer = new Set();
  ex.openThreads = new Set(data.open_threads); // the group's, whatever the Threads filter
  ex.seenRev = new Map(Object.entries(data.thread_revs || {})); // frames older than this are stale
  if (ex.sel && ex.sel.msg && !data.recent.some((m) => m.id === ex.sel.msg)) {
    delete ex.sel.msg; // a selected tick outside the new window
  }
  ex.since = series.window.since; // for "all", the series knows where the group starts
  ex.until = data.window.until;
  ex.loadedSince = Date.now();
  ex.msgs = data.recent; // the window's latest messages, from the same snapshot as the counts
  ex.events = (evs ? evs.events : []).filter((e) => LIFECYCLE.has(e.type) && e.thread);
  if (live) ex.newSince = 0;
  renderExplore();
  const pending = ex.pending;
  ex.pending = [];
  for (const f of pending) applyExploreBuffered(f); // what arrived meanwhile, deduped by seq
}

// A buffered frame may concern a thread removed while it waited.
function applyExploreBuffered(frame) {
  const { event, payload } = frame;
  const thread = event === "message" ? payload.thread : event === "thread" ? payload.id : null;
  if (!(thread && state.removedThreads.has(thread))) exploreFrame(frame);
}

function inWindow(m) {
  const [t0, t1] = windowBounds();
  const t = Date.parse(m.created_at);
  return t >= t0 && t <= t1;
}

function windowBounds() {
  const t0 = ex.since ? Date.parse(ex.since) : Date.now() - 3600e3;
  const t1 = ex.mode === "live" ? Date.now() : Date.parse(ex.until);
  return [t0, Math.max(t1, t0 + 1000)];
}

function renderExplore() {
  renderExploreHead();
  if (!ex.data) return;
  renderTiles();
  renderGraph();
  renderTimeline();
  renderContext();
}

function renderExploreHead() {
  for (const b of document.querySelectorAll(".x-win")) {
    b.classList.toggle("active", ex.mode === "live" && b.dataset.win === ex.win);
  }
  const live = ex.mode === "live";
  $("x-mode").textContent = live ? "Live" : "Paused";
  $("x-mode").classList.toggle("live", live); // classes, so a blink in progress survives
  $("x-mode").classList.toggle("paused", !live);
  $("x-back").hidden = live;
  $("x-new").hidden = live || !ex.newSince;
  $("x-new").textContent = `${ex.newSince} new since paused`;
  $("x-range").textContent = live
    ? (ex.win === "all" ? "everything, live" : "live")
    : `${fmtTime(ex.since)} – ${fmtTime(ex.until)}`;
}

// --- tiles

function tile(title, ...body) {
  return h("div", { class: "x-tile" }, h("h4", null, title), ...body);
}

function sparkline(values, label) {
  const max = Math.max(1, ...values);
  const w = 100 / Math.max(1, values.length);
  return svg("svg", { class: "x-spark", viewBox: "0 0 100 28", preserveAspectRatio: "none", role: "img", "aria-label": label },
    ...values.map((v, i) => (v ? svg("rect", { x: i * w, y: 28 - (26 * v) / max, width: Math.max(w * 0.85, 0.4), height: (26 * v) / max }) : null)));
}

function renderTiles() {
  const d = ex.data;
  const agents = d.agents.filter((a) => a.origin !== "human");
  const active = agents.filter((a) => a.active);
  // the group's open threads from the snapshot, kept current by `thread` frames
  const open = ex.openThreads.size;
  const tiles = [
    tile("Agents",
      h("div", { class: "x-big", id: "x-active" }, `${active.length}/${agents.length}`),
      h("div", { class: "x-sub" }, active.length
        ? active.map((a) => a.name + (a.listening ? " (waiting)" : "")).join(", ")
        : "no one active")),
    tile("Threads",
      h("div", { class: "x-big", id: "x-open-threads" }, `${open} open`),
      h("div", { class: "x-sub" }, `${d.threads.length} with traffic in the window`)),
  ];
  if (ex.mode === "live") {
    const waiting = d.agents.filter((a) => a.unread).sort((a, b) => b.unread - a.unread);
    tiles.push(tile("Unread",
      h("div", { class: "x-big", id: "x-unread-total" }, waiting.reduce((n, a) => n + a.unread, 0)),
      waiting.length
        ? waiting.slice(0, 4).map((a) => h("div", { class: "x-sub", "data-unread": a.name },
            `${a.name}: ${a.unread}${a.leased ? ` (${a.leased} being read)` : ""}`))
        : h("div", { class: "x-sub" }, "nobody is waiting")));
  }
  tiles.push(tile("Messages",
    h("div", { class: "x-big", id: "x-total" }, d.total),
    sparkline(ex.series.buckets.map((b) => b.total), "messages over the window")));
  const kinds = Object.entries(d.kinds).sort((a, b) => b[1] - a[1]);
  const total = kinds.reduce((n, [, v]) => n + v, 0) || 1;
  const bar = h("div", { class: "x-kinds", role: "img", "aria-label": "kinds" });
  for (const [k, v] of kinds) {
    const seg = h("span", { title: `${kindName(k)}: ${v}`, onclick: () => select({ type: "kind", kind: k }) });
    seg.style.width = `${(100 * v) / total}%`;
    seg.style.background = `hsl(${hue(kindName(k))} 55% 55%)`;
    bar.append(seg);
  }
  tiles.push(tile("Kinds", bar, h("div", { class: "x-kind-legend" },
    kinds.slice(0, 6).map(([k, v]) => h("button", { type: "button", onclick: () => select({ type: "kind", kind: k }) }, `${kindName(k)} ${v}`)))));
  const m = d.last_message;
  tiles.push(tile("Last message", m
    ? h("button", { type: "button", class: "link", id: "x-last", onclick: () => gotoThreads({ thread: m.thread, msg: m.id }) },
        h("div", null, `${m.from} → ${m.to || "thread"} · ${ago(m.created_at)}`),
        h("div", { class: "x-sub" }, m.thread_title || m.thread),
        h("div", { class: "x-sub" }, m.preview))
    : h("div", { class: "x-sub" }, "nothing in this window")));
  $("x-tiles").replaceChildren(...tiles);
  tileMotion();
}

// --- graph

function layout(names, pairs) {
  // A circle for small groups; otherwise a short, deterministic force layout. It runs once per
  // set of nodes, never on weight changes (jiggle is the opposite of subtle).
  const pos = new Map();
  const cx = GRAPH_W / 2, cy = GRAPH_H / 2, rx = cx - 110, ry = cy - 55; // an ellipse fills the wide box
  names.forEach((n, i) => {
    const a = (2 * Math.PI * i) / Math.max(1, names.length) - Math.PI / 2;
    pos.set(n, { x: cx + rx * Math.cos(a), y: cy + ry * Math.sin(a) });
  });
  if (names.length <= 4) return pos;
  const k = Math.sqrt((GRAPH_W * GRAPH_H) / names.length) * 0.6;
  for (let it = 0; it < 250; it++) {
    const disp = new Map(names.map((n) => [n, { x: 0, y: 0 }]));
    for (const a of names) for (const b of names) {
      if (a === b) continue;
      const pa = pos.get(a), pb = pos.get(b);
      const dx = pa.x - pb.x, dy = pa.y - pb.y, d = Math.max(1, Math.hypot(dx, dy));
      disp.get(a).x += (dx / d) * (k * k) / d;
      disp.get(a).y += (dy / d) * (k * k) / d;
    }
    for (const p of pairs) {
      const pa = pos.get(p.a), pb = pos.get(p.b);
      if (!pa || !pb) continue;
      const dx = pa.x - pb.x, dy = pa.y - pb.y, d = Math.max(1, Math.hypot(dx, dy));
      const f = (d * d) / k / 2;
      disp.get(p.a).x -= (dx / d) * f; disp.get(p.a).y -= (dy / d) * f;
      disp.get(p.b).x += (dx / d) * f; disp.get(p.b).y += (dy / d) * f;
    }
    const temp = 30 * (1 - it / 250) + 1;
    for (const n of names) {
      const p = pos.get(n), dv = disp.get(n), d = Math.max(1, Math.hypot(dv.x, dv.y));
      p.x = Math.min(GRAPH_W - 50, Math.max(50, p.x + (dv.x / d) * Math.min(d, temp) + (cx - p.x) * 0.01));
      p.y = Math.min(GRAPH_H - 40, Math.max(40, p.y + (dv.y / d) * Math.min(d, temp) + (cy - p.y) * 0.01));
    }
  }
  return pos;
}

const nodeRadius = (a) => Math.min(30, 9 + 3.5 * Math.sqrt(a.sent));
const edgeWidth = (count) => 1.2 + 2 * Math.log2(1 + count);

// Pairs are undirected: one straight path per pair, keyed by the sorted names.
const pairKey = (x, y) => (x < y ? `${x}↔${y}` : `${y}↔${x}`);
const findPair = (x, y) => { const [a, b] = x < y ? [x, y] : [y, x]; return ex.data.pairs.find((p) => p.a === a && p.b === b); };

function edgePath(p) {
  const a = ex.pos.get(p.a), b = ex.pos.get(p.b);
  const ra = nodeRadius(ex.data.agents.find((x) => x.name === p.a) || { sent: 0 });
  const rb = nodeRadius(ex.data.agents.find((x) => x.name === p.b) || { sent: 0 });
  const dx = b.x - a.x, dy = b.y - a.y, d = Math.max(1, Math.hypot(dx, dy));
  const ux = dx / d, uy = dy / d;
  const sx = a.x + ux * ra, sy = a.y + uy * ra, tx = b.x - ux * rb, ty = b.y - uy * rb;
  return `M${sx.toFixed(1)},${sy.toFixed(1)} L${tx.toFixed(1)},${ty.toFixed(1)}`;
}

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

function edgeTitle(p) {
  const kinds = Object.entries(p.kinds).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${kindName(k)} ${v}`).join(", ");
  return `${p.a} ↔ ${p.b}: ${plural(p.count, "message")} (${p.a} ${p.from_a}, ${p.b} ${p.from_b}) in ${plural(p.threads.length, "thread")}; kinds: ${kinds}`;
}

function renderGraph() {
  const d = ex.data;
  const names = d.agents.map((a) => a.name);
  // nodes new to this snapshot's graph (not a first draw) scale in
  // Only within the same view: another group, window or parked range isn't a join.
  const view = [state.group, ex.mode, ex.win, ex.mode === "live" ? "" : `${ex.since}|${ex.until}`].join("\u0000");
  const had = view === ex.graphView
    ? new Set([...document.querySelectorAll("#x-graph .node")].map((n) => n.dataset.agent)) : new Set();
  ex.graphView = view;
  const key = names.join("\u0000");
  if (key !== ex.nodeKey) {
    ex.pos = layout(names, d.pairs);
    ex.nodeKey = key;
  }
  const sel = ex.sel || {};
  const g = $("x-graph");
  g.replaceChildren(
    // behind everything: a click on empty space deselects (wireExplore)
    svg("rect", { class: "backdrop", x: 0, y: 0, width: GRAPH_W, height: GRAPH_H }),
    ...d.pairs.map((p) => svg("path", {
      class: `edge${sel.type === "pair" && sel.a === p.a && sel.b === p.b ? " selected" : ""}`,
      d: edgePath(p), "stroke-width": edgeWidth(p.count),
      "data-pair": pairKey(p.a, p.b), onclick: () => select({ type: "pair", a: p.a, b: p.b }),
    }, tip(edgeTitle(p)))),
    ...d.agents.map((a) => {
      const p = ex.pos.get(a.name);
      const r = nodeRadius(a);
      const node = svg("g", {
        class: `node${a.active ? " active" : ""}${a.listening ? " listening" : ""}${sel.type === "agent" && sel.name === a.name ? " selected" : ""}`,
        "data-agent": a.name, transform: `translate(${p.x.toFixed(1)},${p.y.toFixed(1)})`,
        onclick: () => select({ type: "agent", name: a.name }),
      },
        svg("circle", { class: "halo", r: r + 5 }),
        svg("circle", { class: "dot", r }),
        svg("text", { y: r + 15 }, a.name),
        tip(`${a.name}: sent ${a.sent}, received ${a.received}, in ${threadsOf(a.name).length} thread(s)` +
          (a.unread !== null && ex.mode === "live" ? `; unread ${a.unread}` : "")));
      node.style.setProperty("--sender-hue", hue(a.name));
      node.style.setProperty("--breathe", ((r + 7) / (r + 5)).toFixed(3)); // the halo's radius +2
      return node;
    }),
  );
  if (had.size) for (const n of names) if (!had.has(n)) flash(nodeEl(n), "arrive", 500);
  if (!d.agents.length) g.append(svg("text", { x: GRAPH_W / 2, y: GRAPH_H / 2, "text-anchor": "middle", class: "hint" }, "No one in this group yet."));
}

function threadsOf(name) {
  return ex.data.threads.filter((t) => (t.participants || []).includes(name));
}

// An agent's `threads` is the window's threads it's a participant of, as the hub counts it
//; kept so as frames add threads or change participants.
function recountAgentThreads() {
  for (const a of ex.data.agents) a.threads = threadsOf(a.name).length;
}

// The path runs a -> b; a message from b runs the dash the other way.
function pulseEdge(from, to) {
  const el = document.querySelector(`#x-graph .edge[data-pair="${CSS.escape(pairKey(from, to))}"]`);
  if (!el || calm()) return;
  el.style.setProperty("--len", `${el.getTotalLength().toFixed(1)}px`);
  el.style.setProperty("--w", `${el.getAttribute("stroke-width")}px`);
  el.classList.toggle("reverse", from > to);
  flash(el, "pulse", 700);
  setTimeout(() => el.classList.remove("reverse"), 700);
}

// --- timeline

// Lanes are mode x selection, computed here only: threads mode shows the window's
// threads the selection restricts to, agents mode its agents. Kinds never restrict lanes.
function lanes() {
  const threads = selThreads(ex.sel), agents = selAgents(ex.sel);
  if (ex.lanes === "agents") {
    return { kind: "agent", items: ex.data.agents.filter((a) => !agents || agents.has(a.name)).slice(0, LANES_MAX)
      .map((a) => ({ key: a.name, label: a.name })) };
  }
  return { kind: "thread", items: ex.data.threads.filter((t) => !threads || threads.has(t.id)).slice(0, LANES_MAX)
    .map((t) => ({ key: t.id, label: t.title || t.participants.join(", ") || t.id })) };
}

// Axis steps, aligned to the local wall clock. `ms` steps divide a day and are counted from
// local midnight; `days` are calendar days; `months` start on the 1st. Sub-minute and long
// steps go beyond the brief: a short brush or a long "all" would otherwise get two marks or
// fifty. `min` is the shortest real length, so marks <= (span + 1 h of DST) / min + 1.
const AXIS_STEPS = [
  ...[5, 10, 15, 30].map((n) => ({ ms: n * 1e3 })), ...[1, 2, 5, 10, 15, 30].map((n) => ({ ms: n * 60e3 })),
  ...[1, 2, 3, 6, 12].map((n) => ({ ms: n * 3600e3 })), ...[1, 2, 7, 14].map((n) => ({ days: n })),
  ...[1, 3, 6, 12].map((n) => ({ months: n })),
].map((st) => ({ ...st, min: st.ms || (st.days ? st.days * 23 : st.months * 28 * 24) * 3600e3 }));
const AXIS_LIMIT = 200; // marks generated per step, whatever the window

// One step's marks in [t0, t1]. Each mark is built from local calendar fields, so a DST change
// inside the window doesn't shift the marks after it off the clock.
function stepMarks(st, t0, t1) {
  const out = [];
  const push = (t) => { if (t >= t0 && t <= t1 && t > (out[out.length - 1] ?? -Infinity)) out.push(t); };
  const d0 = new Date(t0);
  let y = d0.getFullYear(), mo = d0.getMonth(), d = d0.getDate();
  if (st.ms) {
    // A wall time in the hour a DST change repeats exists twice, and `new Date(fields)` gives
    // the first; the second is found by its offset. Starting an hour of wall time early covers
    // a window that begins in the second occurrence.
    const wall = ((d0.getHours() * 60 + d0.getMinutes()) * 60 + d0.getSeconds()) * 1000 + d0.getMilliseconds();
    let k = Math.ceil(Math.max(0, wall - 3600e3) / st.ms);
    const found = [];
    for (;;) {
      if (k * st.ms >= 86400e3) { k = 0; d += 1; }
      const t = new Date(y, mo, d, 0, 0, 0, k * st.ms).getTime();
      if (t > t1 || found.length >= AXIS_LIMIT) break;
      if (t >= t0) found.push(t);
      const later = (new Date(t + 3 * 3600e3).getTimezoneOffset() - new Date(t).getTimezoneOffset()) * 60e3;
      if (later > 0) {
        const a = new Date(t), b = new Date(t + later);
        const same = a.getDate() === b.getDate() && a.getHours() === b.getHours()
          && a.getMinutes() === b.getMinutes() && a.getSeconds() === b.getSeconds();
        if (same && t + later >= t0 && t + later <= t1) found.push(t + later);
      }
      k += 1;
    }
    found.sort((p, q) => p - q).forEach(push);
    out.splice(AXIS_LIMIT);
  } else if (st.days) {
    if (new Date(y, mo, d).getTime() < t0) d += 1;
    // whole calendar days since the epoch, so 2- and 7-day marks don't depend on the window
    while (Math.round(Date.UTC(y, mo, d) / 86400e3) % st.days) d += 1;
    for (let t; (t = new Date(y, mo, d).getTime()) <= t1 && out.length < AXIS_LIMIT; d += st.days) push(t);
  } else {
    if (new Date(y, mo, 1).getTime() < t0) mo += 1;
    while ((y * 12 + mo) % st.months) mo += 1;
    for (let t; (t = new Date(y, mo, 1).getTime()) <= t1 && out.length < AXIS_LIMIT; mo += st.months) push(t);
  }
  return out;
}

// Marks for [t0, t1] on a W-wide timeline: the largest step giving at least the wanted count.
// Steps that can't give enough are skipped by arithmetic, so only a couple are generated
// (`tried` counts the timestamps built, for tests).
function axisMarks(t0, t1, W) {
  const want = Math.min(7, Math.max(3, Math.floor((W - LABEL_W) / 160)));
  let tried = 0;
  for (let i = AXIS_STEPS.length - 1; i >= 0; i--) {
    const st = AXIS_STEPS[i];
    if (i > 0 && (t1 - t0 + 3600e3) / st.min + 1 < want) continue;
    const marks = stepMarks(st, t0, t1);
    tried += marks.length;
    if (marks.length >= want || i === 0) return { step: st, marks, tried };
  }
}

function axisLabel(t, step, span, first) {
  const d = new Date(t);
  if (step.months) return d.toLocaleDateString([], { month: "short", year: "numeric" });
  const date = d.toLocaleDateString([], { day: "numeric", month: "short" });
  if (step.days) return date;
  const time = d.toLocaleTimeString([], step.ms < 60e3
    ? { hour: "2-digit", minute: "2-digit", second: "2-digit" } : { hour: "2-digit", minute: "2-digit" });
  return first || span > 86400e3 ? `${date} ${time}` : time;
}

function renderTimeline() {
  hideTip(); // its tick is about to be replaced
  const el = $("x-timeline");
  const W = Math.max(400, el.clientWidth || 900);
  const { kind, items } = lanes();
  const H = Math.max(1, items.length) * LANE_H + 30;
  el.setAttribute("viewBox", `0 0 ${W} ${H}`);
  el.setAttribute("height", H);
  el.setAttribute("aria-label", kind === "agent" ? "Timeline of messages per agent" : "Timeline of messages per thread");
  const [t0, t1] = windowBounds();
  const x = (t) => LABEL_W + ((t - t0) / (t1 - t0)) * (W - LABEL_W - 8);
  const laneOf = new Map(items.map((it, i) => [it.key, i]));
  const y = (i) => 14 + i * LANE_H + LANE_H / 2;
  const axisY = H - 6;
  const parts = [];
  // grid first, so lanes and ticks sit on top
  const { step, marks } = axisMarks(t0, t1, W);
  marks.forEach((t, i) => {
    const mx = x(t);
    parts.push(svg("line", { class: "grid", x1: mx, x2: mx, y1: 6, y2: H - 18 }));
    const anchor = mx > W - 50 ? "end" : "middle";
    parts.push(svg("text", { class: "axis-label", x: mx, y: axisY, "text-anchor": anchor }, axisLabel(t, step, t1 - t0, i === 0)));
  });
  items.forEach((it, i) => {
    parts.push(svg("line", { class: "lane-line", x1: LABEL_W, x2: W - 8, y1: y(i), y2: y(i) }));
    const pick = kind === "thread" ? { type: "thread", id: it.key } : { type: "agent", name: it.key };
    parts.push(applyMotion(svg("text", { class: "lane-label", x: 4, y: y(i) + 4, "data-lane": it.key, onclick: () => select(pick) },
      it.label.length > 22 ? it.label.slice(0, 21) + "…" : it.label, tip(it.label)), `lane:${it.key}`)); // lit on arrival
  });
  const threads = selThreads(ex.sel), kinds = selKinds(ex.sel);
  // Density from the series (covers windows with more messages than the loaded ticks). The
  // series is split by thread and by sender, not by kind: under a kind filter, ticks alone are
  // honest. Per-sender buckets are group-wide, so restricted agent lanes get ticks only.
  const density = !kinds && (kind === "thread" || !threads);
  if (density) {
    const size = ex.series.bucket_s * 1000;
    const by = (b) => (kind === "thread" ? b.by_thread : b.by_sender);
    let maxN = 1;
    for (const b of ex.series.buckets) for (const [key, v] of Object.entries(by(b))) if (laneOf.has(key)) maxN = Math.max(maxN, v);
    for (const b of ex.series.buckets) {
      const bx = Date.parse(b.ts);
      for (const [key, n] of Object.entries(by(b))) {
        if (!laneOf.has(key)) continue;
        const x0 = Math.max(LABEL_W, x(bx)), x1 = Math.min(W - 8, x(bx + size));
        if (x1 <= x0) continue;
        parts.push(svg("rect", { class: "density", x: x0, y: y(laneOf.get(key)) - 7, width: x1 - x0, height: 14, opacity: (0.08 + 0.3 * n / maxN).toFixed(2) }));
      }
    }
  }
  // ticks: one per loaded message the selection keeps, coloured by sender, the kind as a label
  // when there's room. The hover infobox (#x-tip) describes them.
  const lastLabel = new Map();
  for (const m of ex.msgs) {
    const t = Date.parse(m.created_at);
    if (t < t0 || t > t1) continue;
    if ((threads && !threads.has(m.thread)) || (kinds && !kinds.has(m.kind || ""))) continue;
    const lane = laneOf.get(kind === "thread" ? m.thread : m.from);
    if (lane === undefined) continue;
    const tx = x(t);
    const tick = svg("line", { class: "tick", x1: tx, x2: tx, y1: y(lane) - 8, y2: y(lane) + 8, "data-msg": m.id,
      onclick: (e) => { e.stopPropagation(); select({ type: "thread", id: m.thread, msg: m.id }); } });
    tick.style.setProperty("--sender-hue", hue(m.from));
    parts.push(applyMotion(tick, `tick:${m.id}`)); // a live tick lands
    if (m.kind && tx - (lastLabel.get(lane) ?? -1e9) > 48) {
      const right = tx > W - 70; // near the right edge, the label goes to the left of the tick
      parts.push(svg("text", { class: "tick-label", x: right ? tx - 3 : tx + 3, y: y(lane) - 9, "text-anchor": right ? "end" : "start" }, m.kind.slice(0, 10)));
      lastLabel.set(lane, tx);
    }
  }
  for (const e of ex.events) {
    const t = Date.parse(e.ts);
    const lane = kind === "thread" ? laneOf.get(e.thread) : undefined;
    if (lane === undefined || t < t0 || t > t1) continue;
    parts.push(svg("circle", { class: "marker", cx: x(t), cy: y(lane) + 10, r: 2.2 }, tip(`${e.type.replace("thread_", "")}${e.agent ? " · " + e.agent : ""} · ${fmtTime(e.ts)}`)));
  }
  if (ex.mode === "live") {
    // the "now" line has a short trail behind it, and blinks when a live message arrives
    parts.unshift(svg("defs", null, svg("linearGradient", { id: "x-now-trail", x1: 0, x2: 1, y1: 0, y2: 0 },
      svg("stop", { offset: 0, class: "trail-from" }), svg("stop", { offset: 1, class: "trail-to" }))));
    parts.push(svg("rect", { class: "now-trail", x: W - 18, y: 6, width: 10, height: Math.max(0, H - 24) }));
    parts.push(applyMotion(svg("line", { class: "now", x1: W - 8, x2: W - 8, y1: 6, y2: H - 18 }), "now"));
  }
  if (!items.length) parts.push(svg("text", { class: "lane-label", x: LABEL_W, y: 18 }, "No messages in this window."));
  if (ex.brush) parts.push(svg("rect", { class: "brush", x: Math.min(ex.brush.a, ex.brush.b), y: 0, width: Math.abs(ex.brush.b - ex.brush.a), height: H }));
  el.replaceChildren(...parts);
  el.dataset.x0 = LABEL_W;
  el.dataset.w = W;
}

// --- the hover infobox: one element, delegated handlers that survive re-renders

function showTip(tick) {
  const m = ex.msgs.find((x) => x.id === tick.dataset.msg);
  const box = $("x-tip");
  if (!m) return hideTip();
  const t = threadOf(m.thread);
  const full = new Date(m.created_at).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  fill(box,
    h("div", { class: "x-sub" }, full),
    h("div", { class: "x-tip-line" }, m.to ? `${m.from} → ${m.to}` : `${m.from} (reply)`),
    h("div", { class: "x-tip-long" }, (t && t.title) || m.thread),
    h("div", { class: "x-sub x-tip-line" }, kindName(m.kind || "")),
    m.preview ? h("div", { class: "x-tip-long x-tip-preview" }, m.preview) : null,
    h("div", { class: "x-sub" }, "click for details"));
  box.hidden = false;
  // beside the tick, flipped left near the right edge, kept inside the card
  const card = box.parentElement.getBoundingClientRect(), r = tick.getBoundingClientRect();
  const bw = box.offsetWidth, bh = box.offsetHeight;
  let left = r.right - card.left + 10;
  if (left + bw > card.width - 4) left = r.left - card.left - 10 - bw;
  left = Math.max(4, Math.min(left, card.width - bw - 4));
  const top = Math.max(4, Math.min(r.top - card.top + r.height / 2 - bh / 2, card.height - bh - 4));
  box.style.left = `${left}px`;
  box.style.top = `${top}px`;
}

function hideTip() {
  const box = $("x-tip");
  if (box) box.hidden = true;
}

function setLanes(mode) {
  ex.lanes = mode === "agents" ? "agents" : "threads";
  try { localStorage.setItem(LANES_KEY, ex.lanes); } catch (_) { /* storage unavailable */ }
  for (const b of document.querySelectorAll(".x-lane")) b.setAttribute("aria-pressed", String(b.dataset.lanes === ex.lanes));
  if (ex.data) renderTimeline();
}

function timelineTime(clientX) {
  const el = $("x-timeline");
  const rect = el.getBoundingClientRect();
  const W = Number(el.dataset.w);
  const px = ((clientX - rect.left) / rect.width) * W;
  const [t0, t1] = windowBounds();
  const frac = (px - LABEL_W) / (W - LABEL_W - 8);
  return { px, t: t0 + Math.min(1, Math.max(0, frac)) * (t1 - t0) };
}

function wireBrush() {
  const el = $("x-timeline");
  el.addEventListener("pointerenter", () => { ex.hover = true; });
  el.addEventListener("pointerleave", () => { ex.hover = false; });
  el.addEventListener("pointerdown", (e) => {
    // Lane labels and ticks are clicked, not brushed (capturing the pointer would eat the click).
    if (!ex.data || e.button !== 0 || e.target.closest(".lane-label, .tick")) return;
    hideTip();
    const { px, t } = timelineTime(e.clientX);
    ex.brush = { a: px, b: px, ta: t, tb: t };
    el.setPointerCapture(e.pointerId);
  });
  el.addEventListener("pointermove", (e) => {
    if (!ex.brush) return;
    const { px, t } = timelineTime(e.clientX);
    Object.assign(ex.brush, { b: px, tb: t });
    renderTimeline();
  });
  el.addEventListener("pointerup", () => {
    const b = ex.brush;
    ex.brush = null;
    if (!b) return;
    if (Math.abs(b.b - b.a) < 6) {
      renderTimeline();
      return;
    }
    // Brushing parks the view on that range (history mode).
    ex.mode = "history";
    ex.newSince = 0;
    ex.since = new Date(Math.min(b.ta, b.tb)).toISOString();
    ex.until = new Date(Math.max(b.ta, b.tb)).toISOString();
    loadExplore();
  });
}

function backToLive() {
  ex.mode = "live";
  ex.newSince = 0;
  loadExplore(); // cheaper and more correct than replaying what was buffered
}

// --- selection and the context panel

// The selection: {type:"agent", name}, {type:"pair", a, b} (a < b), {type:"thread",
// id, msg?}, {type:"kind", kind}, or null. Views ask selThreads/selAgents/selKinds what it
// restricts to; nothing else interprets it.
function select(sel) {
  ex.sel = sel;
  renderGraph();
  renderTimeline();
  renderContext();
}

function threadOf(id) {
  return ex.data.threads.find((t) => t.id === id) || state.threads.get(id);
}

// The thread ids the selection restricts to, or null for all.
function selThreads(sel) {
  if (!sel || !ex.data) return null;
  if (sel.type === "agent") return new Set(threadsOf(sel.name).map((t) => t.id));
  if (sel.type === "pair") return new Set(findPair(sel.a, sel.b)?.threads || []);
  if (sel.type === "thread") return new Set([sel.id]);
  return null;
}

// The agent names the selection restricts to, or null for all.
function selAgents(sel) {
  if (!sel || !ex.data) return null;
  if (sel.type === "agent") return new Set([sel.name]);
  if (sel.type === "pair") return new Set([sel.a, sel.b]);
  if (sel.type === "thread") return new Set(threadOf(sel.id)?.participants || []);
  return null;
}

// The message kinds the selection restricts to ("" is untagged), or null for all.
function selKinds(sel) {
  return sel && sel.type === "kind" ? new Set([sel.kind]) : null;
}

// To the Threads page with a list filter, opening a thread (at a message) if given.
// It replaces the whole filter, status included, and Explore always passes the window the
// thing was counted in, so a link never lands on an empty list.
function gotoThreads({ thread = null, msg = null, agents = [], match = "any", kinds = [], since = null, until = null } = {}) {
  replaceThreadFilter({ status: "", agents: [...agents], match, kinds: [...kinds], since, until }, { navigate: !thread });
  showPage("threads");
  loadThreads();
  if (thread) openThread(thread, msg);
}

// replaceChildren doesn't flatten arrays (it would print them); this does, and skips nulls.
function fill(el, ...parts) {
  el.replaceChildren(...parts.flat(Infinity).filter((x) => x !== null && x !== undefined && x !== false));
}

// The window a panel's numbers were counted in, for its link: a live "all" has no start.
function windowFilter() {
  if (ex.mode === "live") return { since: ex.win === "all" ? null : ex.since, until: null };
  return { since: ex.since, until: ex.until };
}

// Each panel ends with one link to the Threads page, which holds the lists.
function panelLink(id, label, target) {
  return h("button", { type: "button", class: "primary", id, onclick: () => gotoThreads(target) }, label);
}

function kindsBar(kinds) {
  const entries = Object.entries(kinds).sort((a, b) => b[1] - a[1]);
  const total = entries.reduce((n, [, v]) => n + v, 0) || 1;
  const bar = h("div", { class: "x-kinds", role: "img", "aria-label": entries.map(([k, v]) => `${kindName(k)} ${v}`).join(", ") });
  for (const [k, v] of entries) {
    const seg = h("span", { title: `${kindName(k)}: ${v}` });
    seg.style.width = `${(100 * v) / total}%`;
    seg.style.background = `hsl(${hue(kindName(k))} 55% 55%)`;
    bar.append(seg);
  }
  return bar;
}

const stat = (label, value) => h("div", { class: "x-stat" }, h("span", { class: "x-sub" }, label), h("span", null, value));

// The details panel: stats and the one thing clicked, never a list.
function renderContext() {
  const box = $("x-context");
  const sel = ex.sel;
  const d = ex.data;
  if (!sel || !d) {
    fill(box, h("p", { class: "hint" }, "Click an agent, a link between two, a thread or a kind for details."));
    return;
  }
  const win = windowFilter();
  if (sel.type === "agent") {
    const a = d.agents.find((x) => x.name === sel.name);
    if (!a) return fill(box, h("p", { class: "hint" }, `${sel.name} isn't in this window.`));
    const status = a.listening ? "waiting" : a.active ? "active" : "offline";
    const live = ex.mode === "live" && a.unread !== null ? ` · unread ${a.unread} · leased ${a.leased}` : "";
    fill(box,
      h("h3", null, a.name),
      h("div", { class: "x-sub", id: "x-agent-status" }, `${a.origin || "agent"} · ${status}${live}`),
      h("div", { class: "x-stats" },
        stat("joined", ago(a.joined_at)),
        stat("sent", a.sent), stat("received", a.received),
        stat("threads it's in", a.threads),
        stat("last sent", a.last_sent ? ago(a.last_sent) : "—"),
        stat("last received", a.last_received ? ago(a.last_received) : "—")),
      sparkline(ex.series.buckets.map((b) => b.by_sender[a.name] || 0), `${a.name}'s messages`),
      panelLink("x-link", `Threads with ${a.name}`, { agents: [a.name], match: "any", ...win }));
  } else if (sel.type === "pair") {
    const p = findPair(sel.a, sel.b);
    if (!p) return fill(box, h("p", { class: "hint" }, "No messages between them in this window."));
    fill(box,
      h("h3", null, `${p.a} ↔ ${p.b}`),
      h("div", { class: "x-sub" }, `${plural(p.count, "message")}: ${p.a} ${p.from_a}, ${p.b} ${p.from_b}`),
      h("div", { class: "x-stats" },
        stat("threads", p.threads.length),
        stat("first", ago(p.first_at)), stat("last", ago(p.last_at))),
      kindsBar(p.kinds),
      panelLink("x-link", `Threads between ${p.a} and ${p.b}`, { agents: [p.a, p.b], match: "all", ...win }));
  } else if (sel.type === "kind") {
    const k = d.kind_stats[sel.kind];
    const n = d.kinds[sel.kind] || 0;
    if (!k || !n) return fill(box, h("p", { class: "hint" }, `No ${kindName(sel.kind)} messages in this window.`));
    const senders = Object.entries(k.by_sender).sort((x, y) => y[1] - x[1]);
    fill(box,
      h("h3", null, `Kind: ${kindName(sel.kind)}`),
      h("div", { class: "x-sub" }, `${plural(n, "message")}, ${Math.round((100 * n) / Math.max(1, d.total))}% of the window`),
      h("div", { class: "x-stats" },
        senders.slice(0, 6).map(([name, v]) => stat(name, v)),
        stat("threads", k.threads.length), stat("last", ago(k.last_at))),
      panelLink("x-link", `Threads with ${kindName(sel.kind)}`, { kinds: [sel.kind], ...win }));
  } else if (sel.type === "thread") {
    const t = threadOf(sel.id);
    // Only what's in the window, from the same messages as the ticks, so a clicked tick is
    // always here; a parked view never shows later messages.
    const all = ex.msgs.filter((x) => x.thread === sel.id && inWindow(x));
    const at = sel.msg ? all.findIndex((m) => m.id === sel.msg) : -1;
    const i = at >= 0 ? at : all.length - 1; // a lane label: the window's last message
    const target = all[i];
    const shown = all.slice(Math.max(0, i - 2), i + 3);
    const more = t && t.count !== undefined ? t.count - all.length : 0;
    fill(box,
      h("h3", null, t ? t.title || t.id : sel.id),
      t ? h("div", { class: "x-sub" }, `${t.status} · ${(t.participants || []).join(", ")}` + (t.count !== undefined ? ` · ${plural(t.count, "message")} in the window` : "")) : null,
      shown.length
        ? shown.map((m) => h("div", { class: `x-msg${m === target ? " target" : ""}`, "data-msg": m.id },
            h("div", { class: "x-sub" }, `${m.from}${m.to ? " → " + m.to : ""} · ${m.kind || "untagged"} · ${ago(m.created_at)}`), m.preview))
        : h("p", { class: "hint" }, "No messages of this thread among the window's latest."),
      more > 0 ? h("p", { class: "hint", id: "x-more" }, `${more} more in this window: open the thread.`) : null,
      target ? panelLink("x-open", "Open in Threads", { thread: sel.id, msg: target.id })
        : h("p", { class: "hint" }, "Nothing to open in this window."));
  }
}

// --- live frames

// The agents poll (every 15 s, and on resync) knows `listening`, which frames don't carry; copy
// it (and `active`) into the live view so the halo and "waiting" match the Agents pane.
function syncExploreAgents() {
  if (state.page !== "explore" || !ex.data || ex.mode !== "live") return;
  let changed = false;
  for (const a of ex.data.agents) {
    const s = state.agents.find((x) => x.name === a.name);
    if (!s || (s.active === a.active && Boolean(s.listening) === a.listening)) continue;
    const was = a.active;
    a.active = s.active;
    a.listening = Boolean(s.listening);
    changed = true;
    refreshDetails({ agent: a.name });
    const node = nodeEl(a.name);
    if (node) {
      node.classList.toggle("active", a.active);
      node.classList.toggle("listening", a.listening);
      if (was !== a.active) flash(node, a.active ? "arrive" : "leave", 500);
    }
  }
  if (changed) renderTiles();
}

// The details panel shows live stats; a frame that changes what the selection shows redraws it
//. The panel isn't the timeline, so this never swaps anything under its pointer.
// `participants`: thread participants changed, which changes agents' thread counts.
function refreshDetails({ agent = null, thread = null, participants = false }) {
  const sel = ex.sel;
  if (!sel) return;
  if ((sel.type === "agent" && (sel.name === agent || participants))
      || (sel.type === "thread" && sel.id === thread)) renderContext();
}

function exploreFrame(frame) {
  const { event, payload } = frame;
  if (state.page !== "explore") return;
  if (ex.loading) {
    ex.pending.push(frame); // replayed onto the snapshot when it arrives
    return;
  }
  if (!ex.data) return;
  if (ex.mode !== "live") {
    if (event === "message") {
      ex.newSince += 1;
      renderExploreHead();
    } else if (event === "threads_removed" || event === "identity") {
      loadExplore(); // a correction, not new traffic: recount the same parked range
    }
    return;
  }
  const d = ex.data;
  ping($("x-mode"), "blink", 200); // the live pill blinks once per frame
  if (event === "message") {
    const m = { ...payload, preview: (payload.body.split("\n")[0] || "").slice(0, 140) };
    if (!m.to && !d.threads.some((t) => t.id === m.thread) && !state.threads.has(m.thread)) {
      // A reply goes to its thread's participants, and nothing here knows them (a quiet
      // thread, a filtered Threads list): ask the hub rather than guess.
      loadExplore();
      return;
    }
    // Each snapshot is reconciled on its own: activity and series can be a message apart.
    if (m.seq > ex.serSeq && !ex.seenSer.has(m.seq)) {
      ex.seenSer.add(m.seq);
      addToSeries(m);
    }
    if (m.seq <= ex.actSeq || ex.seenAct.has(m.seq)) { // activity (and recent) already has it
      renderTiles();
      renderTimeline();
      return;
    }
    ex.seenAct.add(m.seq);
    const thread = d.threads.find((t) => t.id === m.thread);
    const participants = thread ? thread.participants : (state.threads.get(m.thread)?.participants || [m.from]);
    const to = m.to ? [m.to] : participants.filter((n) => n !== m.from);
    if ([m.from, ...to].some((n) => !d.agents.some((a) => a.name === n))) {
      loadExplore(); // someone new: their node needs a layout
      return;
    }
    d.total += 1;
    d.kinds[m.kind || ""] = (d.kinds[m.kind || ""] || 0) + 1;
    const ks = d.kind_stats[m.kind || ""] ||= { by_sender: {}, threads: [], last_at: m.created_at };
    ks.by_sender[m.from] = (ks.by_sender[m.from] || 0) + 1;
    if (!ks.threads.includes(m.thread)) ks.threads.push(m.thread);
    if (m.created_at > ks.last_at) ks.last_at = m.created_at;
    const sender = d.agents.find((a) => a.name === m.from);
    sender.sent += 1;
    if (!sender.last_sent || m.created_at > sender.last_sent) sender.last_sent = m.created_at;
    const fresh = [];
    for (const n of to) {
      const r = d.agents.find((a) => a.name === n);
      r.received += 1;
      if (!r.last_received || m.created_at > r.last_received) r.last_received = m.created_at;
      if (n === m.from) continue; // a retired name's successor: counted, not a pair
      let p = findPair(m.from, n);
      if (!p) {
        const [a, b] = m.from < n ? [m.from, n] : [n, m.from];
        p = { a, b, count: 0, from_a: 0, from_b: 0, threads: [], kinds: {}, first_at: m.created_at, last_at: m.created_at };
        d.pairs.push(p);
        fresh.push(p);
      }
      if (m.created_at < p.first_at) p.first_at = m.created_at; // frames can arrive out of order
      if (m.created_at > p.last_at) p.last_at = m.created_at;
      p.count += 1;
      p[m.from === p.a ? "from_a" : "from_b"] += 1;
      if (!p.threads.includes(m.thread)) p.threads.push(m.thread);
      p.kinds[m.kind || ""] = (p.kinds[m.kind || ""] || 0) + 1;
    }
    if (thread) {
      thread.count += 1;
      if (m.created_at >= thread.last_activity) { // frames can arrive out of order
        thread.last_activity = m.created_at;
        d.threads.splice(d.threads.indexOf(thread), 1);
        d.threads.unshift(thread);
      }
    } else {
      const s = state.threads.get(m.thread);
      d.threads.unshift({ id: m.thread, title: s?.title ?? null, status: s?.status || "open", count: 1, last_activity: m.created_at, participants });
      recountAgentThreads();
    }
    if (!d.last_message || m.seq > d.last_message.seq) {
      d.last_message = { id: m.id, seq: m.seq, thread: m.thread, thread_title: (thread || state.threads.get(m.thread))?.title ?? null, from: m.from, to: m.to, kind: m.kind, created_at: m.created_at, preview: m.preview };
    }
    // kept in seq order, whatever order frames arrive in
    let at = ex.msgs.length;
    while (at > 0 && ex.msgs[at - 1].seq > m.seq) at--;
    ex.msgs.splice(at, 0, m);
    renderTiles();
    if (fresh.length) {
      renderGraph();
    } else {
      for (const n of to) {
        const p = findPair(m.from, n);
        const el = p && document.querySelector(`#x-graph .edge[data-pair="${CSS.escape(pairKey(p.a, p.b))}"]`);
        if (el) {
          el.setAttribute("stroke-width", edgeWidth(p.count)); // eases up (CSS transition)
          el.querySelector("title").textContent = edgeTitle(p);
        }
      }
    }
    // motion: the sender pings, recipients ring, the edge pulses; the tick lands, its
    // lane lights up and the "now" line blinks (kept across the timeline's redraws)
    ping(nodeEl(m.from), "ping", 600);
    for (const n of to) {
      pulseEdge(m.from, n);
      if (n !== m.from) ringNode(n);
    }
    startMotion(`tick:${m.id}`, "landing", 400);
    startMotion(`lane:${m.thread}`, "lit", 800);
    startMotion(`lane:${m.from}`, "lit", 800);
    startMotion("now", "blink", 2000);
    renderTimeline();
    renderContext();
  } else if (event === "threads_removed") {
    loadExplore(); // their messages no longer count: the hub recounts
  } else if (event === "identity") {
    // An identity created or retired: agents are aggregated by name, and a successor brings a
    // new join time and participants that frames don't carry. The hub recounts.
    loadExplore();
  } else if (event === "presence") {
    const a = d.agents.find((x) => x.name === payload.name);
    if (!a) {
      loadExplore(); // a new identity: it needs a node
      return;
    }
    const was = a.active;
    a.active = payload.active;
    if (!a.active) a.listening = false;
    const node = nodeEl(a.name);
    if (node) {
      node.classList.toggle("active", a.active); // the halo fades (CSS transition)
      node.classList.toggle("listening", a.listening);
      if (was !== a.active) flash(node, a.active ? "arrive" : "leave", 500);
    }
    renderTiles();
    refreshDetails({ agent: a.name });
  } else if (event === "delivery") {
    const a = d.agents.find((x) => x.name === payload.identity);
    if (!a) return;
    a.unread = payload.unread;
    a.leased = payload.leased;
    renderTiles();
    refreshDetails({ agent: a.name });
  } else if (event === "thread") {
    // Ordered by rev against this snapshot (its own, not the Threads list's): publishers race
    // after commit, so an older summary can arrive last.
    if ((payload.rev ?? 0) <= (ex.seenRev.get(payload.id) ?? -1)) return;
    ex.seenRev.set(payload.id, payload.rev ?? 0);
    const t = d.threads.find((x) => x.id === payload.id);
    if (t) {
      Object.assign(t, { title: payload.title, status: payload.status, participants: payload.participants || t.participants });
      recountAgentThreads();
    }
    if (payload.status === "open") ex.openThreads.add(payload.id);
    else ex.openThreads.delete(payload.id);
    renderTiles(); // the open count
    renderTimeline();
    refreshDetails({ thread: payload.id, participants: true });
  }
}

// Into the bucket its timestamp falls in, opening new (empty) buckets as the clock moves.
function addToSeries(m) {
  const size = ex.series.bucket_s * 1000;
  const buckets = ex.series.buckets;
  const t = Date.parse(m.created_at);
  while (buckets.length && t >= Date.parse(buckets[buckets.length - 1].ts) + size) {
    const ts = new Date(Date.parse(buckets[buckets.length - 1].ts) + size).toISOString();
    buckets.push({ ts, total: 0, by_thread: {}, by_sender: {} });
  }
  const b = buckets.length ? buckets[Math.floor((t - Date.parse(buckets[0].ts)) / size)] : null;
  if (b) {
    b.total += 1;
    b.by_thread[m.thread] = (b.by_thread[m.thread] || 0) + 1;
    b.by_sender[m.from] = (b.by_sender[m.from] || 0) + 1;
  }
}

function wireExplore() {
  for (const b of document.querySelectorAll(".x-win")) {
    b.addEventListener("click", () => {
      ex.win = b.dataset.win;
      ex.mode = "live";
      ex.newSince = 0;
      loadExplore();
    });
  }
  $("x-back").addEventListener("click", backToLive);
  let savedLanes = null;
  try { savedLanes = localStorage.getItem(LANES_KEY); } catch (_) { /* storage unavailable */ }
  setLanes(savedLanes);
  for (const b of document.querySelectorAll(".x-lane")) b.addEventListener("click", () => setLanes(b.dataset.lanes));
  const tl = $("x-timeline");
  tl.addEventListener("pointerover", (e) => {
    const tick = e.target.closest(".tick");
    if (tick && !ex.brush) showTip(tick);
  });
  tl.addEventListener("pointerout", (e) => { if (e.target.closest(".tick")) hideTip(); });
  // Empty graph space deselects; nodes and edges select (their own handlers).
  $("x-graph").addEventListener("click", (e) => {
    if (ex.data && !e.target.closest(".node, .edge")) select(null);
  });
  wireBrush();
}

// ---------- manage ----------
// Hub-wide. Only reads happen on open; every removal is preview -> confirm, and a
// `retry` is "something changed, preview again", not an error.

const manage = { selected: new Set(), statsFor: null, flow: 0, threadsSeq: 0, agents: [], agentsSeq: 0 };

function scopeText(scope) {
  if (!scope) return "?";
  if (scope.whole_group) return `group ${scope.group}`;
  if (scope.threads && scope.threads.length) return `${scope.threads.length} thread(s)`;
  const age = scope.older_than_days ? `older than ${scope.older_than_days}d` : "by age";
  return scope.group ? `${age}, ${scope.group}` : `${age}, all groups`;
}

function countsText(counts) {
  const parts = Object.entries(counts || {}).filter(([, n]) => n).map(([t, n]) => `${n} ${t}`);
  return parts.join(", ") || "nothing";
}

async function loadManage() {
  await Promise.all([loadOverview(), loadManageGroups(), loadManageAgents()]);
  if (manage.statsFor) await loadGroupStats(manage.statsFor);
  await loadManageThreads();
}

async function loadOverview() {
  const [stats, archives, orphans] = await Promise.all([
    guarded(() => api("/v1/admin/stats")),
    guarded(() => api("/v1/admin/archives")),
    guarded(() => api("/v1/admin/blobs/orphans")),
  ]);
  if (stats) {
    const b = stats.bytes, d = stats.deliveries, t = stats.tables;
    $("m-overview").replaceChildren(h("div", { class: "m-stats" },
      h("span", null, "database ", h("b", null, fmtBytes(b.db)), ` (+ WAL ${fmtBytes(b.wal)})`),
      h("span", null, "blobs ", h("b", null, fmtBytes(b.blobs))),
      h("span", null, h("b", null, t.messages), " messages"),
      h("span", null, h("b", null, t.threads), " threads"),
      h("span", null, h("b", null, t.events), " events"),
      h("span", null, h("b", null, t.sessions), " sessions"),
      h("span", null, `events ${fmtTime(stats.events.oldest)} – ${fmtTime(stats.events.newest)}`),
      h("span", null, `deliveries: ${d.acked} acked, ${d.leased} leased, ${d.expired} expired, ${d.redelivered_messages} redelivered`),
    ));
  }
  if (orphans) {
    const n = orphans.counts.blobs + orphans.counts.files;
    const files = orphans.counts.files ? `; ${orphans.counts.files} stray file(s), ${fmtBytes(orphans.file_bytes)}` : "";
    $("m-orphans").replaceChildren(h("div", { class: "m-row" },
      h("span", { title: `Blobs no remaining message in their group refers to (e.g. after an archive), and files in the blob store with no blob at all, older than ${orphans.grace_s}s` },
        n ? `${orphans.counts.blobs} orphan blob(s), ${fmtBytes(orphans.blob_bytes)}${files}` : "No orphan blobs."),
      n ? h("button", { type: "button", class: "danger", id: "m-orphans-btn", onclick: deleteOrphansFlow }, "Delete…") : null,
    ));
  }
  if (archives) {
    $("m-archives").replaceChildren(archives.length
      ? h("table", { id: "m-archive-table" },
          h("tr", null, ...["Archive", "Action", "Scope", "Rows", "Size", ""].map((x) => h("th", null, x))),
          ...archives.map((a) => h("tr", null,
            h("td", null, h("code", null, a.name)),
            h("td", null, a.action || "?"),
            h("td", null, scopeText(a.scope)),
            h("td", null, a.counts ? countsText(a.counts) : (a.manifest_error ? `manifest: ${a.manifest_error}` : "")),
            h("td", null, fmtBytes(a.bytes)),
            h("td", null, a.partial ? h("span", { class: "badge warn", title: "Interrupted: its rows may already be gone from the database. Keep it." }, "partial") : null),
          )))
      : h("p", { class: "hint" }, "No archives yet."));
  }
}

async function loadManageGroups() {
  const groups = await guarded(() => api("/v1/admin/groups"));
  if (!groups) return;
  state.groups = groups;
  renderGroups();
  const sel = $("m-thread-group");
  const keep = sel.value || state.group;
  sel.replaceChildren(...groups.map((g) => h("option", { value: g.name }, g.name)));
  if (groups.some((g) => g.name === keep)) sel.value = keep;
  $("m-groups").replaceChildren(h("table", { id: "m-group-table" },
    h("tr", null, ...["Group", "Joins", "Agents act/all", "Threads open/closed", "Messages", "Blobs", "Last activity", ""].map((x) => h("th", null, x))),
    ...groups.map((g) => {
      const days = h("input", { type: "number", min: "1", step: "1", value: "30", "aria-label": `Archive ${g.name} older than days` });
      return h("tr", { "data-group": g.name, class: manage.statsFor === g.name ? "m-selected" : null },
        h("td", { class: "m-name" }, h("button", { type: "button", onclick: () => loadGroupStats(g.name) }, g.name)),
        h("td", null, g.locked ? "locked" : "open"),
        h("td", null, `${g.agents_active}/${g.agents_total}` + (g.humans ? ` +${g.humans} human` : "")),
        h("td", null, `${g.threads_open}/${g.threads_closed}`),
        h("td", null, g.messages),
        h("td", null, `${g.blobs} (${fmtBytes(g.blob_bytes)})`),
        h("td", null, g.last_activity ? ago(g.last_activity) : "never"),
        h("td", { class: "m-actions" },
          h("button", { type: "button", "data-action": "lock-group", onclick: () => lockFromManage(g) }, g.locked ? "Unlock" : "Lock"),
          h("span", null, "older than"), days, h("span", null, "days"),
          h("button", { type: "button", "data-action": "archive-group", onclick: () => archiveGroupFlow(g.name, Number(days.value)) }, "Archive…"),
          h("button", { type: "button", class: "danger", "data-action": "delete-group", onclick: () => deleteGroupFlow(g.name) }, "Delete…"),
        ),
      );
    })));
}

// ---------- Manage: agents ----------
// Hub-wide, like the rest of Manage. The one implementation of the three agent actions; each
// targets the agent's own group from the hub's row, never the group selected now.

async function loadManageAgents() {
  const seq = ++manage.agentsSeq; // only the latest answer renders
  const agents = await guarded(() => api("/v1/admin/agents"));
  if (!agents || seq !== manage.agentsSeq) return;
  manage.agents = agents;
  renderManageAgents();
}

function renderManageAgents() {
  const agents = [...manage.agents].sort((a, b) => a.group.localeCompare(b.group) || a.name.localeCompare(b.name));
  $("m-agents").replaceChildren(agents.length
    ? h("table", { id: "m-agent-table" },
        h("tr", null, ...["Group", "Name", "Origin", "Presence", "Notifications", "Flags", ""].map((x) => h("th", null, x))),
        ...agents.map((a) => h("tr", { "data-group": a.group, "data-agent": a.name },
          h("td", null, a.group),
          h("td", { class: "m-name" }, a.name),
          h("td", null, a.origin),
          h("td", null, agentActivity(a)),
          h("td", null, a.origin !== "agent" ? "—" : a.push ? `on (${a.push})` : "off"),
          h("td", null, [a.read_only ? "read-only" : null, a.released ? "released" : null].filter(Boolean).join(", ") || "—"),
          h("td", { class: "m-agent-actions" },
            h("button", { type: "button", "data-action": "read-only", onclick: () => agentAction(a, "read-only", { read_only: !a.read_only }) },
              a.read_only ? "Allow writes" : "Make read-only"),
            a.origin === "agent" && !a.released
              ? h("button", { type: "button", "data-action": "release", onclick: () => confirmAgent(a, "release",
                  `Release ${a.name} in ${a.group}? Its session ends, and the next join with any secret takes over the same identity and its history.`) }, "Release…")
              : null,
            h("button", { type: "button", class: "danger", "data-action": "retire", onclick: () => confirmAgent(a, "retire",
              `Retire ${a.name} in ${a.group}? The identity ends, it leaves every thread, and the name is free for a new, unrelated one. Its messages stay.`) }, "Retire…")))))
    : h("p", { class: "hint" }, "No one has joined any group yet."));
}

async function agentAction(a, path, body) {
  const ok = await guarded(async () => {
    await api(`/v1/admin/identities/${encodeURIComponent(a.group)}/${encodeURIComponent(a.name)}/${path}`, { method: "POST", body });
    return true;
  });
  if (ok) toast(`${a.name}: done`);
  await loadManageAgents();
  if (a.group === state.group) loadAgents();
  return ok;
}

// The two destructive actions go through Manage's confirm box, not window.confirm.
function confirmAgent(a, path, sentence) {
  const flow = ++manage.flow;
  const panel = $("m-confirm");
  const title = `${path === "retire" ? "Retire" : "Release"} ${a.name}`;
  const go = h("button", { type: "button", class: "danger", id: "m-agent-confirm" }, "Confirm");
  go.addEventListener("click", async () => {
    go.disabled = true; // one request per confirm
    const ok = await agentAction(a, path);
    if (flow !== manage.flow) return;
    if (ok) hideConfirm();
    else go.disabled = false;
  });
  panel.hidden = false;
  panel.replaceChildren(h("h3", null, title), h("p", null, sentence),
    h("div", { class: "m-row" }, go, h("button", { type: "button", onclick: hideConfirm }, "Cancel")));
  panel.scrollIntoView({ block: "nearest" });
}

async function lockFromManage(g) {
  await guarded(async () => {
    await api(`/v1/admin/groups/${encodeURIComponent(g.name)}/${g.locked ? "unlock" : "lock"}`, { method: "POST" });
    await loadManageGroups();
  });
}

async function loadGroupStats(name) {
  manage.statsFor = name;
  for (const tr of document.querySelectorAll("#m-group-table tr[data-group]")) {
    tr.classList.toggle("m-selected", tr.dataset.group === name);
  }
  const s = await guarded(() => api(`/v1/admin/stats?${q({ group: name })}`));
  if (!s || manage.statsFor !== name) return;
  const d = s.deliveries;
  $("m-group-stats").replaceChildren(
    h("h4", null, `${name}: rows`),
    h("div", { class: "m-stats" },
      ...Object.entries(s.tables).map(([t, n]) => h("span", null, h("b", null, n), ` ${t}`)),
      h("span", null, "blobs ", h("b", null, fmtBytes(s.blob_bytes))),
      h("span", null, `events ${fmtTime(s.events.oldest)} – ${fmtTime(s.events.newest)}`),
      h("span", null, `deliveries: ${d.acked} acked, ${d.leased} leased, ${d.expired} expired`),
    ),
  );
}

async function loadManageThreads(e) {
  if (e) e.preventDefault();
  const seq = ++manage.threadsSeq; // only the latest filter's answer may render
  const group = $("m-thread-group").value;
  if (!group) {
    $("m-threads").replaceChildren(h("p", { class: "hint" }, "No groups."));
    return;
  }
  const idle = Number($("m-thread-idle").value) || null;
  const list = await guarded(() => api(`/v1/admin/threads?${q({ group, status: $("m-thread-status").value, idle_days: idle, limit: 1000 })}`));
  if (!list || seq !== manage.threadsSeq) return;
  manage.selected = new Set([...manage.selected].filter((id) => list.some((t) => t.id === id)));
  const box = (t) => h("input", {
    type: "checkbox", "aria-label": `Select ${threadLabel(t)}`, "data-thread": t.id,
    checked: manage.selected.has(t.id),
    onchange: (ev) => (ev.target.checked ? manage.selected.add(t.id) : manage.selected.delete(t.id)),
  });
  $("m-threads").replaceChildren(list.length
    ? h("table", { id: "m-thread-table" },
        h("tr", null, ...["", "Thread", "Status", "Messages", "Last activity"].map((x) => h("th", null, x))),
        ...list.map((t) => h("tr", null,
          h("td", null, box(t)),
          h("td", null, threadLabel(t)),
          h("td", null, t.status),
          h("td", null, t.message_count),
          h("td", null, `${fmtTime(t.last_activity)} (${ago(t.last_activity)})`),
        )))
    : h("p", { class: "hint" }, "No threads match."));
}

async function closeSelected() {
  const ids = [...manage.selected];
  if (!ids.length) return toast("Select threads first.", true);
  await guarded(async () => {
    for (const id of ids) {
      await api(`/v1/admin/threads/${encodeURIComponent(id)}`, { method: "PATCH", body: { status: "closed" } });
    }
    toast(`Closed ${ids.length} thread(s)`);
  });
  await loadManage();
}

function threadsFlow(dump) {
  const ids = [...manage.selected];
  if (!ids.length) return toast("Select threads first.", true);
  const body = { threads: ids, include_open: $("m-include-open").checked, dump };
  confirmFlow({
    title: dump ? `Archive ${ids.length} thread(s)` : `Delete ${ids.length} thread(s)`,
    dump,
    typed: dump ? null : "delete",
    run: (dry) => api("/v1/admin/archive", { method: "POST", body: { ...body, dry_run: dry } }),
  });
}

function archiveGroupFlow(name, days) {
  if (!(days > 0)) return toast("Give a number of days.", true);
  confirmFlow({
    title: `Archive ${name}: rows older than ${days} days`,
    dump: true,
    typed: null,
    run: (dry) => api("/v1/admin/archive", { method: "POST", body: { older_than_days: days, group: name, dry_run: dry } }),
  });
}

function deleteGroupFlow(name) {
  confirmFlow({
    title: `Delete group ${name}`,
    dump: true,
    typed: name,
    group: name,
    run: (dry, { force = false, dump = true } = {}) =>
      api(`/v1/admin/groups/${encodeURIComponent(name)}?${q({ dry_run: dry, force: force || null, dump: dump ? null : "false" })}`, { method: "DELETE" }),
  });
}

function deleteOrphansFlow() {
  confirmFlow({
    title: "Delete orphan blobs",
    dump: false,
    typed: "delete",
    run: (dry) => api(`/v1/admin/blobs/orphans?${q({ dry_run: dry })}`, { method: "DELETE" }),
  });
}

function hideConfirm() {
  manage.flow += 1;
  $("m-confirm").hidden = true;
  $("m-confirm").replaceChildren();
}

function previewLines(p, dump) {
  const out = [];
  if (p.blocked_by && (p.blocked_by.active_agents.length || p.blocked_by.open_threads)) {
    out.push(h("p", { class: "bad" }, `In use: ${p.blocked_by.active_agents.length ? "active agents " + p.blocked_by.active_agents.join(", ") : "no active agents"}; ${p.blocked_by.open_threads} open thread(s). The safe way: lock the group, retire its agents, close its threads, then delete. Confirming now deletes it anyway and cuts the agents off.`));
  }
  if (p.live_leases) out.push(h("p", { class: "warn" }, `An agent is reading ${p.live_leases === 1 ? "one of these" : "some of these"} right now; confirming may come back as "preview again".`));
  for (const [name, n] of Object.entries(p.unread_in_selected_threads || {})) {
    out.push(h("p", { class: "warn" }, `${n} unread message(s) for ${name} go with them.`));
  }
  if ((p.skipped_open_threads || []).length) {
    out.push(h("p", { class: "warn" }, `${p.skipped_open_threads.length} open thread(s) skipped: tick "Include open threads" to take them too.`));
  }
  if (p.idle_open_threads) out.push(h("p", { class: "hint" }, `${p.idle_open_threads} open thread(s) idle that long stay (close them to archive them).`));
  for (const g of p.groups || []) out.push(h("p", null, `${g.group}: ${g.count} blob(s), ${fmtBytes(g.bytes)}`));
  if (p.counts && p.counts.files) out.push(h("p", null, `${p.counts.files} stray file(s) with no blob, ${fmtBytes(p.file_bytes)}.`));
  if (p.blob_bytes) out.push(h("p", null, `Blobs: ${fmtBytes(p.blob_bytes)}${dump ? ", copied into the archive" : ", deleted"}.`));
  out.push(dump
    ? h("p", { class: "hint" }, "Everything removed is written to the hub's archive directory first.")
    : h("p", { class: "bad" }, "Nothing is written to disk: this can't be undone. The event log still records what went."));
  return out;
}

// spec: { title, dump, typed (text to type, or null), group (for a group delete), run(dry, opts) }
// `opts` is what's sent ({ dump }). The hub's preview doesn't depend on `dump`, so "Don't
// archive" redraws the wording in place and keeps what was typed; the preview always says
// what Confirm sends.
async function confirmFlow(spec, opts = { dump: spec.dump }) {
  const flow = ++manage.flow;
  let dump = opts.dump;
  const panel = $("m-confirm");
  panel.hidden = false;
  panel.replaceChildren(h("h3", null, spec.title), h("p", { class: "hint" }, "Previewing…"));
  panel.scrollIntoView({ block: "nearest" });
  const p = await guarded(() => spec.run(true, opts));
  if (flow !== manage.flow) return;
  if (!p) return hideConfirm();
  const cancel = h("button", { type: "button", onclick: hideConfirm }, "Cancel");
  if (!Object.values(p.counts).some((n) => n)) {
    panel.replaceChildren(h("h3", null, spec.title), h("p", null, "Nothing to remove."), ...previewLines(p, dump).slice(0, -1), h("div", { class: "m-row" }, cancel));
    return;
  }
  // A group in use is deleted anyway once its name is typed: the warning above says what that
  // does, and typing the name is the deliberate step; a second checkbox added nothing.
  const blocked = Boolean(p.blocked_by && (p.blocked_by.active_agents.length || p.blocked_by.open_threads));
  const typed = spec.typed ? h("input", { "aria-label": "Type to confirm", placeholder: spec.typed, autocomplete: "off" }) : null;
  const noDump = spec.group ? h("input", { type: "checkbox", "aria-label": "Don't archive", checked: !dump }) : null;
  const go = h("button", { type: "button" }, "Confirm");
  let sending = false; // one request per preview: nothing re-enables Confirm while it runs
  const ready = () => {
    go.disabled = sending || (typed && typed.value.trim() !== spec.typed);
  };
  if (typed) for (const ev of ["input", "change"]) typed.addEventListener(ev, ready);
  ready();
  const threads = p.threads || [];
  const summary = h("div", { class: "m-preview" }); // the wording that depends on `dump`
  const drawSummary = () => {
    fill(summary,
      h("p", null, `${dump ? "Moves" : "Deletes"}: ${countsText(p.counts)}.`),
      threads.length
        ? h("ul", null, ...threads.map((t) => h("li", null, `${t.title || t.id} · ${t.status} · ${t.message_count} msg · ${ago(t.last_activity)}`)), p.threads_truncated ? h("li", null, "… and more") : null)
        : null,
      ...previewLines(p, dump));
    go.className = dump && !spec.typed ? "primary" : "danger";
  };
  drawSummary();
  if (noDump) {
    noDump.addEventListener("change", () => {
      dump = !noDump.checked;
      drawSummary();
    });
  }
  panel.replaceChildren(
    h("h3", null, spec.title),
    summary,
    noDump ? h("label", null, noDump, " Don't archive: delete without writing files") : null,
    typed ? h("label", null, `Type ${spec.typed === "delete" ? "the word" : "the group name"} `, h("code", null, spec.typed), " to confirm: ", typed) : null,
    h("div", { class: "m-row" }, go, cancel),
  );
  go.addEventListener("click", async () => {
    if (sending) return;
    sending = true;
    for (const el of [typed, noDump]) if (el) el.disabled = true;
    ready();
    opts = { ...opts, dump };
    let r;
    try {
      r = await spec.run(false, { ...opts, force: blocked });
    } catch (e) {
      if (flow !== manage.flow) return;
      panel.replaceChildren(h("h3", null, spec.title),
        h("p", { class: "bad" }, e.error === "group_in_use" ? "Refused: the group is in use now (an agent became active, or a thread opened). Preview again." : (e.message || String(e))),
        h("div", { class: "m-row" }, h("button", { type: "button", onclick: () => confirmFlow(spec, opts) }, "Preview again"), cancel));
      return;
    }
    if (flow !== manage.flow) return;
    if (r.status === "retry") {
      panel.replaceChildren(h("h3", null, spec.title),
        h("p", { class: "warn", id: "m-retry" }, "Something changed meanwhile (a message arrived, a thread reopened, an agent read). Nothing was removed. Preview again."),
        h("div", { class: "m-row" }, h("button", { type: "button", class: "primary", onclick: () => confirmFlow(spec, opts) }, "Preview again"), cancel));
      return;
    }
    panel.replaceChildren(h("h3", null, spec.title),
      h("p", { id: "m-result" }, r.status === "deleted" ? `Deleted ${countsText(r.counts)}. Nothing was written to disk.` : r.status === "archived" ? `Archived ${countsText(r.counts)} to ` : "Nothing to remove.", r.archive_dir ? h("code", null, r.archive_dir) : null),
      (r.unlink_failed || []).length
        ? h("p", { class: "warn", id: "m-unlink-failed" }, `${r.unlink_failed.length} file(s) couldn't be removed; the next run finds them again as stray files: ${r.unlink_failed.slice(0, 10).join(", ")}`)
        : null,
      h("div", { class: "m-row" }, h("button", { type: "button", onclick: hideConfirm }, "Done")));
    manage.selected.clear();
    if (spec.group && manage.statsFor === spec.group) {
      manage.statsFor = null;
      $("m-group-stats").replaceChildren();
    }
    if (spec.group) await groupGone(spec.group);
    await loadManage();
    if (!spec.group && state.group) loadThreads();
  });
}

// The selected group was deleted (here, elsewhere, or by the CLI): move off it rather than
// reconnecting to a group that no longer exists.
async function groupGone(name) {
  const groups = await guarded(() => api("/v1/admin/groups"));
  if (!groups) return;
  state.groups = groups;
  renderGroups();
  if (state.group !== name) return;
  const next = groups.map((g) => g.name).find((g) => g !== name);
  if (next) {
    await selectGroup(next);
  } else {
    stopStream();
    clearInterval(state.agentsTimer);
    state.group = null;
    closeThread();
    $("thread-list").replaceChildren(h("li", { class: "hint" }, "No groups left."));
    $("people-list").replaceChildren();
    setLive("off", "no group");
  }
  toast(`Group ${name} was deleted`);
}

// ---------- live stream ----------

function setLive(status, label) {
  $("live").className = `live ${status}`;
  $("live").querySelector(".label").textContent = label;
}

function stopStream() {
  if (state.stream) state.stream.abort();
  state.stream = null;
  state.conn += 1; // invalidates any in-flight resync of the old connection
}

async function resync(gen, conn = null) {
  const current = () => gen === state.gen && (conn === null || conn === state.conn);
  await Promise.all([loadThreads(gen, conn), loadAgents(gen, conn)]);
  if (current() && state.loadingThread && !state.loadingResync) await state.threadLoad;
  if (current() && state.thread && (!state.loadingThread || state.loadingResync)) {
    await openThread(state.thread.thread.id, null, { resync: true, conn });
  }
  // A (re)connect: refetch the aggregate before the stream's buffered frames are replayed.
  if (current() && state.page === "explore") await loadExplore();
  return current();
}

function parseFrame(frame) {
  let event = "message";
  const data = [];
  for (const line of frame.split("\n")) {
    if (line.startsWith(":")) continue;
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
  }
  if (!data.length) return null;
  try { return { event, payload: JSON.parse(data.join("\n")) }; } catch (_) { return null; }
}

// The Threads view first, then Explore, which reads the thread list it just updated.
function applyFrame(frame) {
  // A late frame about a thread already archived or deleted (publishers race after commit)
  // must not bring it back, in either view.
  const { event, payload } = frame;
  const thread = event === "message" ? payload.thread : event === "thread" ? payload.id : null;
  if (thread && state.removedThreads.has(thread)) return;
  applyThreadsFrame(frame);
  exploreFrame(frame);
}

function applyThreadsFrame(frame) {
  const { event, payload } = frame;
  if (event === "message") {
    appendMessage(payload);
    if (!state.thread || state.thread.thread.id !== payload.thread) state.freshThreads.add(payload.thread);
  } else if (event === "presence") {
    const agent = state.agents.find((a) => a.name === payload.name);
    if (!agent) {
      loadAgents(); // someone new joined
      return;
    }
    agent.active = payload.active;
    agent.last_seen = payload.last_seen;
    renderPeople();
    if (state.page === "manage") loadManageAgents();
  } else if (event === "group_deleted") {
    groupGone(payload.group);
  } else if (event === "identity") {
    loadAgents(); // created or retired; also refreshes Manage's table
    if (payload.action === "retired") loadThreads(); // its participations are gone
    peopleChanged(payload.name, false);
  } else if (event === "delivery") {
    // a participant's unread changed (an ack, a lease, a cancel): the hub counts it per thread
    peopleChanged(payload.identity, true);
  } else if (event === "threads_removed") {
    // archived or deleted: gone from the list, and from the view if it was open
    for (const id of payload.threads) {
      state.removedThreads.add(id);
      state.threads.delete(id);
    }
    const open = state.thread ? state.thread.thread.id : state.loadingThread;
    if (open && payload.threads.includes(open)) closeThread(); // also cancels its snapshot
    else renderThreads();
  } else if (event === "thread") {
    noteThreadEvent(payload.id);
    applyThreadFrame(payload);
    renderThreads();
    if (state.loadingThread === payload.id) state.pendingThreadFrames.push(payload);
    else applyThreadView(payload);
  }
}

// A `thread` frame under the list's filter, exactly, never approximately. Frames can
// arrive out of order and race a list request, so they're ordered by `rev`: one no newer than
// what's been seen for the thread is ignored, and one arriving mid-request waits for it.
// - A listed row is replaced, and drops out if status or participants no longer pass. Time and
//   kind can't un-match it (its matching messages remain). Its in_range grows by the new
//   messages when they're all in the range, and is recounted by the hub when a range edge
//   falls among them.
// - A thread not listed that passes status and participants is added when there's no time or
//   kind filter. Otherwise the hub decides with a reload: a frame also follows a close,
//   reopen, join or leave, which can make a thread with earlier in-range messages match.
function applyThreadFrame(t) {
  if (state.removedThreads.has(t.id)) return; // also for a frame replayed after a removal
  if (state.threadsLoading) {
    state.threadFrames.push(t);
    return;
  }
  if ((t.rev ?? 0) <= (state.seenRev.get(t.id) ?? -1)) return; // stale, or a state already seen
  state.seenRev.set(t.id, t.rev ?? 0);
  const f = state.threadFilter;
  const cur = state.threads.get(t.id);
  if (cur) {
    if (!threadPasses(t)) {
      state.threads.delete(t.id);
      return;
    }
    let inRangeNow = null;
    if (timeFiltered(f)) {
      // The new messages fall in (cur.last_activity, t.last_activity]: all in the range, none,
      // or (a range edge between them) the hub counts them.
      const grew = Math.max(0, (t.message_count || 0) - (cur.message_count || 0));
      const all = (f.since === null || cur.last_activity >= f.since) && (f.until === null || t.last_activity <= f.until);
      const none = (f.until !== null && cur.last_activity >= f.until) || (f.since !== null && t.last_activity < f.since);
      if (grew && !all && !none) scheduleThreadsReload();
      inRangeNow = (cur.in_range ?? 0) + (grew && all ? grew : 0);
    }
    state.threads.set(t.id, { ...t, in_range: inRangeNow });
    return;
  }
  if (!threadPasses(t)) return;
  if (!timeFiltered(f) && !f.kinds.length) state.threads.set(t.id, { ...t, in_range: null });
  else scheduleThreadsReload();
}

// Apply what raced the open thread's snapshot: messages, then summaries newer
// than what it shows, by rev.
function drainPending() {
  const msgs = state.pendingMsgs, frames = state.pendingThreadFrames;
  Object.assign(state, { pendingFor: null, pendingMsgs: [], pendingThreadFrames: [] });
  for (const m of msgs) appendMessage(m);
  for (const t of frames) applyThreadView(t);
}

// The open thread's header and participants, from a frame newer than what it shows.
function applyThreadView(t) {
  if (!state.thread || state.thread.thread.id !== t.id || (t.rev ?? 0) <= state.viewRev) return;
  state.viewRev = t.rev ?? 0;
  // A join or leave changes the pane's rows; a message's frame doesn't (bumpPeople counts it).
  // Compared with the frame's own names: the view's list can hide a change, e.g. a retired
  // name's successor joining.
  const names = (list) => [...new Set(list)].sort().join();
  const before = names(state.thread.participants.filter((p) => p.current && !p.retired).map((p) => p.name));
  Object.assign(state.thread.thread, { title: t.title, status: t.status });
  syncParticipants(t.participants || []);
  renderThreadHead();
  if (before !== names(t.participants || [])) schedulePeople();
}

// fetch-based SSE: EventSource can't send the Authorization header.
// Gap-free: the hub subscribes before sending `hello`; only then is the snapshot loaded, and
// frames arriving meanwhile are buffered and applied after it (messages dedupe by id).
async function startStream(gen = state.gen) {
  stopStream();
  const controller = new AbortController();
  state.stream = controller;
  const live = () => !controller.signal.aborted && gen === state.gen;
  let delay = 1000;
  let everSynced = false;
  // If the stream can't be established, still show the snapshot rather than an empty page.
  const fallback = setTimeout(() => { if (live() && !everSynced) resync(gen, state.conn); }, 3000);
  while (live()) {
    let buffered = null;
    const conn = ++state.conn; // this connection; snapshots it started die with it
    try {
      setLive("", "connecting");
      const res = await fetch(`/v1/admin/stream?${q({ group: state.group })}`, {
        headers: { Authorization: `Bearer ${state.token}` },
        signal: controller.signal,
      });
      if (res.status === 401) {
        showLogin("That token was rejected.");
        return;
      }
      if (!res.ok || !res.body) throw new Error(`stream ${res.status}`);
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = "";
      let ended = false;
      while (!ended) {
        const { value, done } = await reader.read();
        if (done || !live()) break;
        buf += value;
        let i;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          const f = parseFrame(buf.slice(0, i));
          buf = buf.slice(i + 2);
          if (!f || !live()) continue;
          if (f.event === "hello") {
            buffered = [];
            resync(gen, conn).then((stillCurrent) => {
              if (!live() || !stillCurrent || conn !== state.conn) return;
              const pending = buffered || [];
              buffered = null;
              everSynced = true;
              pending.forEach(applyFrame);
              setLive("on", "live");
              delay = 1000;
            });
          } else if (f.event === "overflow" || f.event === "error") {
            ended = true; // reconnect; the next hello re-syncs
            break;
          } else if (buffered) {
            buffered.push(f);
          } else {
            applyFrame(f);
          }
        }
      }
      reader.cancel().catch(() => {});
    } catch (e) {
      if (!live()) break;
    }
    if (!live()) break;
    setLive("off", "reconnecting");
    await new Promise((r) => setTimeout(r, delay));
    delay = Math.min(delay * 2, 15000);
  }
  clearTimeout(fallback);
}

// ---------- wiring ----------

function wire() {
  $("login-form").addEventListener("submit", (e) => {
    e.preventDefault();
    login($("token-input").value.trim());
  });
  $("logout-btn").addEventListener("click", () => {
    toggleAccount(false);
    showLogin();
  });
  $("account-btn").addEventListener("click", () => toggleAccount());
  document.addEventListener("click", (e) => {
    if (!$("account-menu").hidden && !e.target.closest(".account")) toggleAccount(false);
  });
  // Nothing moves in the background: what's running stops, and the CSS class switches off
  // the endless ones (the listening breath) until the page is shown again.
  const syncVisibility = () => {
    if (document.hidden) stopMotion();
    document.documentElement.classList.toggle("motion-off", document.hidden);
  };
  syncVisibility(); // a page that starts hidden gets no change event until it's shown
  document.addEventListener("visibilitychange", syncVisibility);
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!$("account-menu").hidden) {
      toggleAccount(false);
      $("account-btn").focus();
    } else if (state.page === "explore" && ex.sel) {
      select(null);
    }
  });
  for (const tab of document.querySelectorAll(".page-tab")) {
    tab.addEventListener("click", () => showPage(tab.dataset.page));
  }
  $("lock-badge").addEventListener("click", () => showPage("manage"));
  wireExplore();
  $("group-select").addEventListener("change", (e) => selectGroup(e.target.value));
  $("status-filter").addEventListener("change", (e) => setThreadFilter({ status: e.target.value }));
  $("search-form").addEventListener("submit", runSearch);
  $("search-raw").addEventListener("change", () => runSearch());
  $("search-agent").addEventListener("change", () => runSearch());
  $("search-close").addEventListener("click", () => (state.thread ? showOnly("thread-view") : showOnly("empty")));
  $("tab-messages").addEventListener("click", () => setTab("messages"));
  $("older-messages").addEventListener("click", () => openThread(state.thread.thread.id, null, { direction: "older" }));
  $("newer-messages").addEventListener("click", () => openThread(state.thread.thread.id, null, { direction: "newer" }));
  $("latest-messages").addEventListener("click", () => openThread(state.thread.thread.id, null, { latest: true }));
  $("tab-events").addEventListener("click", () => setTab("events"));
  $("export-md").addEventListener("click", () => exportThread("md"));
  $("export-json").addEventListener("click", () => exportThread("json"));
  $("copy-prompt").addEventListener("click", copyReviewerPrompt);
  $("post-form").addEventListener("submit", postToThread);
  $("post-body").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) postToThread(e);
  });
  $("new-thread-btn").addEventListener("click", () => showOnly("new-thread-view"));
  $("nt-cancel").addEventListener("click", () => (state.thread ? showOnly("thread-view") : showOnly("empty")));
  $("new-thread-form").addEventListener("submit", startThread);
  $("rename-btn").addEventListener("click", () => showRename($("rename-form").hidden));
  $("rename-cancel").addEventListener("click", () => showRename(false));
  $("rename-form").addEventListener("submit", renameThread);
  $("status-btn").addEventListener("click", toggleStatus);
  $("manage-refresh").addEventListener("click", loadManage);
  $("manage-agents-link").addEventListener("click", () => {
    showPage("manage");
    $("m-agents-card").scrollIntoView({ block: "start" });
  });
  $("m-thread-filter").addEventListener("submit", loadManageThreads);
  $("m-thread-group").addEventListener("change", () => loadManageThreads());
  $("m-close-btn").addEventListener("click", closeSelected);
  $("m-archive-btn").addEventListener("click", () => threadsFlow(true));
  $("m-delete-btn").addEventListener("click", () => threadsFlow(false));
}

wire();
let saved = null;
try { saved = localStorage.getItem(TOKEN_KEY); } catch (_) { /* storage unavailable */ }
if (saved) login(saved);
else showLogin();
