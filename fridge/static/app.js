// Dates use the browser locale; 2024-01-01 was a Monday, so weeks start on Monday.
const WEEKDAYS = Array.from({ length: 7 }, (_, i) =>
  new Date(2024, 0, 1 + i).toLocaleDateString(undefined, { weekday: "short" }));
const $ = (id) => document.getElementById(id);

let events = [];             // [{id, name, emoji, message, weekday, reminders}]
let current = null;          // currently displayed event
let members = new Map();     // id -> {id, name, avatar}
let duties = {};             // "YYYY-MM-DD" -> [id, ...]
let viewMonth = startOfMonth(new Date());
let editing = null;          // { day, selected: Set }

function startOfMonth(d) { return new Date(d.getFullYear(), d.getMonth(), 1); }
function addDays(d, n) { const r = new Date(d); r.setDate(r.getDate() + n); return r; }
function iso(d) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
function fromIso(s) { const [y, m, d] = s.split("-").map(Number); return new Date(y, m - 1, d); }
function longDate(d) {
  return d.toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long", year: "numeric" });
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (res.status === 401) { location.href = "/"; throw new Error("Not logged in"); }
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  node.append(...children);
  return node;
}

function chip(userId) {
  const m = members.get(userId) || { name: "Former member", avatar: "" };
  return el("div", { class: "chip", title: m.name },
    el("img", { class: "avatar", src: m.avatar, alt: "" }),
    el("span", {}, m.name));
}

function gridRange() {
  const first = viewMonth;
  const start = addDays(first, -((first.getDay() + 6) % 7));  // back to Monday
  return { start, end: addDays(start, 41) };
}

async function loadMonth() {
  const { start, end } = gridRange();
  duties = await api(`/api/duties?event=${current.id}&from=${iso(start)}&to=${iso(end)}`);
  renderCalendar();
}

function renderCalendar() {
  $("month-title").textContent = viewMonth.toLocaleDateString(undefined, { month: "long", year: "numeric" });
  const cal = $("calendar");
  cal.replaceChildren(...WEEKDAYS.map((w) => el("div", { class: "weekday" }, w)));
  const { start } = gridRange();
  const today = iso(new Date());
  for (let i = 0; i < 42; i++) {
    const d = addDays(start, i);
    const key = iso(d);
    const classes = ["day"];
    if (d.getMonth() !== viewMonth.getMonth()) classes.push("other-month");
    if (current.weekday !== null && (d.getDay() + 6) % 7 === current.weekday) classes.push("friday");
    if (key === today) classes.push("today");
    cal.append(el("button", { class: classes.join(" "), type: "button", onclick: () => openEditor(key) },
      el("span", { class: "num" }, String(d.getDate())),
      el("div", { class: "people" }, ...(duties[key] || []).map(chip))));
  }
}

async function loadUpcoming() {
  const today = new Date();
  const upcoming = await api(`/api/duties?event=${current.id}&from=${iso(today)}&to=${iso(addDays(today, 60))}`);
  const list = $("upcoming");
  const entries = Object.entries(upcoming).slice(0, 8);
  if (!entries.length) {
    list.replaceChildren(el("li", {}, `Nobody scheduled for ${current.name}. Click a day to add someone.`));
    return;
  }
  list.replaceChildren(...entries.map(([day, ids]) =>
    el("li", {}, el("span", { class: "date" }, longDate(fromIso(day))), ...ids.map(chip))));
}

function openEditor(day) {
  editing = { day, selected: new Set(duties[day] || []) };
  $("editor-title").textContent = `${current.emoji} ${current.name} — ${longDate(fromIso(day))}`;
  $("editor-notice").hidden = day !== iso(new Date());
  $("search").value = "";
  renderMemberList();
  $("editor").showModal();
}

function renderMemberList() {
  const query = $("search").value.trim().toLowerCase();
  const sorted = [...members.values()]
    .filter((m) => !query || m.name.toLowerCase().includes(query))
    .sort((a, b) => editing.selected.has(b.id) - editing.selected.has(a.id));
  $("member-list").replaceChildren(...sorted.map((m) => {
    const box = el("input", { type: "checkbox" });
    box.checked = editing.selected.has(m.id);
    box.addEventListener("change", () => {
      box.checked ? editing.selected.add(m.id) : editing.selected.delete(m.id);
      updateCount();
    });
    return el("label", {}, box, el("img", { class: "avatar lg", src: m.avatar, alt: "" }), m.name);
  }));
  updateCount();
}

function updateCount() {
  const n = editing.selected.size;
  $("count").textContent = n === 0 ? "Nobody" : `${n} selected`;
}

async function save(userIds) {
  $("save").disabled = true;
  try {
    const result = await api(`/api/duties/${current.id}/${editing.day}`, { method: "PUT", body: JSON.stringify({ user_ids: userIds }) });
    $("editor").close();
    if (!result.notified) alert("Saved, but the bot could not post on Discord. Check the server logs.");
    await Promise.all([loadMonth(), loadUpcoming()]);
  } catch (err) {
    alert(`Could not save: ${err.message}`);
  } finally {
    $("save").disabled = false;
  }
}

async function init() {
  const [me, list] = await Promise.all([api("/api/me"), api("/api/members")]);
  members = new Map(list.map((m) => [m.id, m]));
  $("me").replaceChildren(
    el("img", { class: "avatar lg", src: me.avatar, alt: "" }),
    el("span", {}, me.name),
    el("a", { href: "/logout" }, "Log out"));

  $("prev").onclick = () => { viewMonth = new Date(viewMonth.getFullYear(), viewMonth.getMonth() - 1, 1); loadMonth(); };
  $("next").onclick = () => { viewMonth = new Date(viewMonth.getFullYear(), viewMonth.getMonth() + 1, 1); loadMonth(); };
  $("search").oninput = renderMemberList;
  $("cancel").onclick = () => $("editor").close();
  $("clear").onclick = () => save([]);
  $("editor-form").onsubmit = (e) => { e.preventDefault(); save([...editing.selected]); };

  $("open-events").onclick = openEvents;
  $("events-close").onclick = () => $("events-dialog").close();
  $("new-event").onclick = () => openEventForm(null);
  $("event-cancel").onclick = showEventList;
  $("add-reminder").onclick = () => $("reminder-rows").append(reminderRow(0, "09:00"));
  $("event-form").onsubmit = saveEvent;
  $("delete-event").onclick = deleteEvent;
  $("open-export").onclick = openExport;
  $("export-cancel").onclick = () => $("export-dialog").close();
  $("export-form").onsubmit = (e) => { e.preventDefault(); downloadExport(); };
  $("ev-weekday").replaceChildren(el("option", { value: "" }, "—"),
    ...WEEKDAYS.map((w, i) => el("option", { value: String(i) }, w)));

  await loadEvents();
}

// --- Events ---------------------------------------------------------------

async function loadEvents(selectId = current && current.id) {
  events = await api("/api/events");
  current = events.find((e) => e.id === selectId) || events[0];
  renderTabs();
  await Promise.all([loadMonth(), loadUpcoming()]);
}

function renderTabs() {
  $("tabs").replaceChildren(...events.map((e) => el("button", {
    type: "button", role: "tab", "aria-selected": String(e.id === current.id),
    onclick: async () => { current = e; renderTabs(); await Promise.all([loadMonth(), loadUpcoming()]); },
  }, `${e.emoji} ${e.name}`)));
}

function describeReminders(e) {
  if (!e.reminders.length) return "No reminders";
  const label = (r) => `${r.days_before === 0 ? "same day" : r.days_before + "d before"} ${r.at}`;
  return `${e.reminders.length} reminder${e.reminders.length > 1 ? "s" : ""}: ${e.reminders.map(label).join(", ")}`;
}

function openEvents() {
  showEventList();
  $("events-dialog").showModal();
}

function showEventList() {
  $("event-form").hidden = true;
  $("events-list-view").hidden = false;
  $("event-list").replaceChildren(...events.map((e) => el("li", {},
    el("div", {}, `${e.emoji} ${e.name}`, el("small", {}, describeReminders(e))),
    el("button", { type: "button", onclick: () => openEventForm(e) }, "Edit"))));
}

function reminderRow(daysBefore, at) {
  const days = el("input", { type: "number", min: "0", max: "30", value: String(daysBefore), "aria-label": "Days before" });
  const time = el("input", { type: "time", value: at, required: "", "aria-label": "Time" });
  const row = el("div", { class: "reminder-row" }, days, el("span", {}, "days before, at"), time,
    el("button", { type: "button", "aria-label": "Remove reminder", onclick: () => row.remove() }, "✕"));
  return row;
}

let formEvent = null;  // event being edited, null for a new one

function openEventForm(e) {
  formEvent = e;
  $("events-list-view").hidden = true;
  $("event-form").hidden = false;
  $("event-form-title").textContent = e ? `Edit “${e.name}”` : "New event";
  $("ev-name").value = e ? e.name : "";
  $("ev-emoji").value = e ? e.emoji : "📅";
  $("ev-message").value = e ? e.message : "";
  $("ev-weekday").value = e && e.weekday !== null ? String(e.weekday) : "";
  $("reminder-rows").replaceChildren(...(e ? e.reminders : [{ days_before: 0, at: "09:00" }])
    .map((r) => reminderRow(r.days_before, r.at)));
  $("delete-event").hidden = !e || events.length < 2;
}

async function saveEvent(ev) {
  ev.preventDefault();
  const reminders = [...$("reminder-rows").children].map((row) => {
    const [days, time] = row.querySelectorAll("input");
    return { days_before: Number(days.value || 0), at: time.value };
  });
  const body = {
    name: $("ev-name").value, emoji: $("ev-emoji").value, message: $("ev-message").value,
    weekday: $("ev-weekday").value, reminders,
  };
  $("event-save").disabled = true;
  try {
    const saved = formEvent
      ? await api(`/api/events/${formEvent.id}`, { method: "PUT", body: JSON.stringify(body) })
      : await api("/api/events", { method: "POST", body: JSON.stringify(body) });
    await loadEvents(saved.id);
    showEventList();
  } catch (err) {
    alert(`Could not save: ${err.message}`);
  } finally {
    $("event-save").disabled = false;
  }
}

async function deleteEvent() {
  if (!confirm(`Delete “${formEvent.name}” and everything scheduled for it? This cannot be undone.`)) return;
  try {
    await api(`/api/events/${formEvent.id}`, { method: "DELETE" });
    await loadEvents(current.id === formEvent.id ? null : current.id);
    showEventList();
  } catch (err) {
    alert(`Could not delete: ${err.message}`);
  }
}

// --- Export ---------------------------------------------------------------

function openExport() {
  const today = new Date();
  $("exp-from").value = iso(today);
  $("exp-to").value = iso(addDays(today, 30));
  $("exp-events").replaceChildren(...events.map((e) => {
    const box = el("input", { type: "checkbox", value: String(e.id) });
    box.checked = true;
    return el("label", {}, box, `${e.emoji} ${e.name}`);
  }));
  $("export-dialog").showModal();
}

function downloadExport() {
  const ids = [...$("exp-events").querySelectorAll("input:checked")].map((b) => b.value);
  if (!ids.length) { alert("Select at least one event."); return; }
  if ($("exp-to").value < $("exp-from").value) { alert("The end date is before the start date."); return; }
  const query = new URLSearchParams({ from: $("exp-from").value, to: $("exp-to").value, events: ids.join(","), format: $("exp-format").value });
  location.href = `/api/export?${query}`;  // same-origin GET with the session cookie: the browser downloads the file
  $("export-dialog").close();
}

init();
