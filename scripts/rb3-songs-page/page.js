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
let conversation = null;
let unsent = null; // a submit whose reply never arrived: sent again with the same key

function add(parent, tag, text, className) {
  const element = document.createElement(tag);
  element.textContent = text;
  if (className) element.className = className;
  parent.append(element);
  return element;
}

function remember(value) { // survives a reload while an answer is on its way
  try {
    if (value) sessionStorage.setItem("waiting", JSON.stringify(value));
    else sessionStorage.removeItem("waiting");
  } catch { /* private browsing */ }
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
  $("text-label").textContent = conversation ? "Answer, or say more" : "Which song do you want in Rock Band?";
  $("text").placeholder = conversation ? "" : "Everlong by Foo Fighters";
  $("restart").hidden = !conversation;
}

async function read(response) {
  let body = {};
  try { body = await response.json(); } catch { /* the gateway's own error page */ }
  return { ok: response.ok, status: response.status, body };
}

async function follow(id, asked) {
  working(true);
  remember({ id, asked });
  for (;;) {
    let reply = null;
    try { reply = await read(await fetch(`/api/requests/${encodeURIComponent(id)}`)); } catch { /* try again */ }
    const lost = reply && reply.status === 404;
    if (lost || (reply && reply.ok && reply.body.state !== "working")) {
      add($("talk"), "li", lost ? reply.body.error || OFFLINE : reply.body.text, "helper");
      conversation = lost ? null : reply.body.conversation;
      break;
    }
    await wait(2500);
  }
  remember(null);
  working(false);
  nextTurn();
  showJobs();
}

async function ask(event) {
  event.preventDefault();
  const text = $("text").value.trim();
  if (!text || $("send").disabled) return;
  const same = unsent && unsent.text === text && unsent.conversation === conversation;
  const request = same ? unsent : { text, name: $("name").value.trim(), conversation, key: newKey() };
  working(true);
  let reply;
  try {
    reply = await read(await fetch("/api/requests", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(request),
    }));
  } catch {
    reply = { ok: false, status: 0, body: {} };
  }
  if (!reply.ok) {
    unsent = reply.body.error ? null : request;
    if (reply.status === 404) conversation = null;
    working(false);
    nextTurn();
    $("note").textContent = reply.body.error || OFFLINE;
    return;
  }
  unsent = null;
  $("text").value = "";
  add($("talk"), "li", text, "you");
  await follow(reply.body.id, text);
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
  conversation = null;
  $("talk").replaceChildren();
  nextTurn();
  $("text").focus();
});

showJobs();
setInterval(() => { if (!document.hidden) showJobs(); }, 15000);
try {
  const waiting = JSON.parse(sessionStorage.getItem("waiting") || "null");
  if (waiting) {
    add($("talk"), "li", waiting.asked, "you");
    follow(waiting.id, waiting.asked);
  }
} catch { remember(null); }
