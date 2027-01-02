"use strict";
// Text from the agent and the jobs is other people's: it only ever goes in through textContent.
const $ = (id) => document.getElementById(id);
const wait = (ms) => new Promise((done) => setTimeout(done, ms));
const STATES = {
  queued: "Waiting for the gaming PC", claimed: "Being added now", downloading: "Being added now",
  installing: "Being added now", installed: "Ready to play!", needs_manual: "An adult will finish this one",
  failed: "This didn't work. Ask an adult",
};
const OFFLINE = "I can't reach the song helper. Check the Wi-Fi, then press the button again.";
const TRYING = "I can't reach the song helper. Check the Wi-Fi. I'll keep trying.";
// Kept in the tab's storage and read back on load, because phones drop background tabs. `unsent` is a
// submit with no reply yet, sent again with the same key; `waiting` is the id of a request in progress.
let state = { talk: [], conversation: null, unsent: null, waiting: null };

function save() {
  try { sessionStorage.setItem("songs", JSON.stringify(state)); } catch { /* private browsing */ }
}

function say(text, who) {
  state.talk.push({ text, who });
  add($("talk"), "li", text, who);
}

function add(parent, tag, text, className) {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  parent.append(element);
  return element;
}

function newKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) => n.toString(16).padStart(2, "0")).join("");
}

function working(on) {
  $("send").disabled = on;
  $("restart").disabled = on;
  $("text").readOnly = on;
  $("note").textContent = on ? "Looking for your song. This can take a few minutes." : "";
}

function nextTurn() {
  const { conversation } = state;
  $("text-label").textContent = conversation ? "Answer, or say more" : "Which song do you want in Rock Band?";
  $("text").placeholder = conversation ? "" : "Everlong by Foo Fighters";
  $("restart").hidden = !conversation;
}

async function read(response) {
  let body = {};
  try { body = await response.json(); } catch { /* the gateway's own error page */ }
  return { ok: response.ok, status: response.status, body };
}

async function follow() {
  working(true);
  for (let failures = 0; ;) {
    let reply = null;
    try { reply = await read(await fetch(`/api/requests/${encodeURIComponent(state.waiting)}`)); } catch { /* try again */ }
    const lost = reply && reply.status === 404;
    if (lost || (reply && reply.ok && reply.body.state !== "working")) {
      say((lost ? reply.body.error : reply.body.text) || OFFLINE, "helper");
      state.conversation = lost ? null : reply.body.conversation;
      break;
    }
    failures = reply && reply.ok ? 0 : failures + 1;
    if (failures === 0) working(true);
    if (failures === 3) $("note").textContent = TRYING;
    await wait(2500);
  }
  state.waiting = null;
  save();
  working(false);
  nextTurn();
  showJobs();
}

async function send() {
  working(true);
  save();
  let reply;
  try {
    reply = await read(await fetch("/api/requests", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(state.unsent),
    }));
  } catch {
    reply = { ok: false, status: 0, body: {} };
  }
  if (!reply.ok) {
    if (reply.body.error) state.unsent = null;
    if (reply.status === 404) state.conversation = null;
    save();
    working(false);
    nextTurn();
    $("note").textContent = reply.body.error || OFFLINE;
    return;
  }
  say(state.unsent.text, "you");
  state.unsent = null;
  state.waiting = reply.body.id;
  save();
  $("text").value = "";
  await follow();
}

async function ask(event) {
  event.preventDefault();
  const text = $("text").value.trim(), name = $("name").value.trim();
  if (!text || $("send").disabled) return;
  const { unsent, conversation } = state;
  if (!unsent || unsent.text !== text || unsent.name !== name || unsent.conversation !== conversation) {
    state.unsent = { text, name, conversation, key: newKey() };
  }
  await send();
}

async function showJobs() {
  let reply;
  try { reply = await read(await fetch("/api/jobs")); } catch { reply = { ok: false, body: {} }; }
  if (!reply.ok) {
    $("jobs-note").textContent = reply.body.error || "I can't see the song list right now.";
    return; // keep showing the last list
  }
  const jobs = reply.body.jobs;
  $("jobs-note").textContent = jobs.length ? "" : "No songs yet.";
  $("jobs").replaceChildren(...jobs.map((job) => {
    const item = document.createElement("li");
    add(item, "strong", `${job.title} by ${job.artist}`);
    add(item, "span", STATES[job.status] || job.status, "state");
    if (job.message) add(item, "small", job.message);
    const when = new Date(job.created_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
    add(item, "small", `Asked ${when} (${job.id})`);
    return item;
  }));
}

$("ask").addEventListener("submit", ask);
$("restart").addEventListener("click", () => {
  state = { talk: [], conversation: null, unsent: null, waiting: null };
  save();
  $("talk").replaceChildren();
  nextTurn();
  $("text").focus();
});

try { state = { ...state, ...JSON.parse(sessionStorage.getItem("songs") || "{}") }; } catch { /* start afresh */ }
state.talk.forEach((line) => add($("talk"), "li", line.text, line.who));
nextTurn();
showJobs();
setInterval(() => { if (!document.hidden) showJobs(); }, 15000);
if (state.waiting) {
  follow();
} else if (state.unsent) {
  $("text").value = state.unsent.text;
  $("name").value = state.unsent.name;
  send();
}
