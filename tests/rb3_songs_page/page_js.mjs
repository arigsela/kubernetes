// Runs page.js in a stub DOM. A "reload" is a new page that shares the old one's sessionStorage.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const SCRIPT = readFileSync(new URL("../../scripts/rb3-songs-page/page.js", import.meta.url), "utf8");
const settle = async () => { for (let n = 0; n < 50; n++) await new Promise(setImmediate); };

class Element {
  constructor() { Object.assign(this, { textContent: "", value: "", children: [], on: {}, hidden: false, disabled: false }); }
  append(child) { this.children.push(child); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(name, handler) { this.on[name] = handler; }
  focus() {}
}

/** serve(method, path, body) -> [status, body], or throws for a lost network, or returns a promise. */
function open(storage, serve) {
  const elements = {}, timers = [];
  const page = {
    get: (id) => (elements[id] ??= new Element()), posts: [],
    talk: () => page.get("talk").children.map((line) => line.textContent),
    tick: async () => { timers.splice(0).forEach((run) => run()); await settle(); },
    ask: async (text) => { page.get("text").value = text; page.get("ask").on.submit({ preventDefault() {} }); await settle(); },
  };
  vm.runInNewContext(SCRIPT, {
    document: { getElementById: page.get, createElement: () => new Element(), hidden: false },
    sessionStorage: { getItem: (k) => storage[k] ?? null, setItem: (k, v) => { storage[k] = v; }, removeItem: (k) => { delete storage[k]; } },
    setTimeout: (run) => timers.push(run), setInterval() {}, crypto, console,
    fetch: async (path, { method = "GET", body } = {}) => {
      if (path === "/api/jobs") return { ok: true, status: 200, json: async () => ({ jobs: [] }) };
      if (method === "POST") page.posts.push(JSON.parse(body));
      const [status, reply] = await serve(method, path);
      return { ok: status < 300, status, json: async () => { if (reply === null) throw new Error("not JSON"); return reply; } };
    },
  });
  return page;
}

const sent = [202, { id: "r1" }];
const question = [200, { state: "answered", text: "Which one?", conversation: "c1" }];
const answers = (method) => (method === "POST" ? sent : question);

test("a reload after the answer keeps the talk and the conversation", async () => {
  const storage = {};
  const first = open(storage, answers);
  await first.ask("everlong");
  assert.deepEqual(first.talk(), ["everlong", "Which one?"]);
  const again = open(storage, answers);
  await settle();
  assert.deepEqual(again.talk(), ["everlong", "Which one?"]);
  await again.ask("the first one");
  assert.equal(again.posts[0].conversation, "c1");
});

test("a reload while the answer is on its way still shows it once", async () => {
  const storage = {};
  await open(storage, (method) => (method === "POST" ? sent : [200, { state: "working" }])).ask("everlong");
  const again = open(storage, answers);
  await settle();
  assert.deepEqual(again.talk(), ["everlong", "Which one?"]);
  assert.equal(again.posts.length, 0);
});

test("a reload while sending sends the same key again", async () => {
  const storage = {};
  const first = open(storage, () => new Promise(() => {}));
  await first.ask("everlong");
  const again = open(storage, answers);
  await settle();
  assert.equal(again.posts.length, 1);
  assert.equal(again.posts[0].key, first.posts[0].key);
  assert.deepEqual(again.talk(), ["everlong", "Which one?"]);
});

test("pressing the button again after a lost network keeps the key", async () => {
  let online = false;
  const page = open({}, (method) => { if (!online) throw new TypeError("offline"); return answers(method); });
  await page.ask("everlong");
  assert.match(page.get("note").textContent, /Wi-Fi/);
  assert.equal(page.get("send").disabled, false);
  online = true;
  await page.ask("everlong");
  assert.equal(page.posts[0].key, page.posts[1].key);
});

test("losing the network while waiting is said, and the answer still arrives", async () => {
  let online = true;
  const page = open({}, (method) => {
    if (method === "POST") return sent;
    return online ? question : [403, null]; // off the home network, the gateway refuses
  });
  online = false;
  await page.ask("everlong");
  for (let n = 0; n < 4; n++) await page.tick();
  assert.match(page.get("note").textContent, /Wi-Fi/);
  online = true;
  await page.tick();
  assert.deepEqual(page.talk(), ["everlong", "Which one?"]);
  assert.equal(page.get("note").textContent, "");
});

test("a refusal is shown, and the next try is a new request", async () => {
  const page = open({}, () => [429, { error: "Please wait." }]);
  await page.ask("everlong");
  assert.equal(page.get("note").textContent, "Please wait.");
  assert.equal(page.get("text").value, "everlong");
  await page.ask("everlong");
  assert.notEqual(page.posts[0].key, page.posts[1].key);
});

test("a forgotten conversation starts over, and a different song clears the talk for good", async () => {
  const storage = {};
  let forgotten = false;
  const page = open(storage, (method) => (forgotten ? [404, { error: "I forgot." }] : answers(method)));
  await page.ask("everlong");
  forgotten = true;
  await page.ask("yes");
  forgotten = false;
  await page.ask("everlong");
  assert.equal(page.posts[2].conversation, null);
  page.get("restart").on.click();
  assert.deepEqual(page.talk(), []);
  assert.deepEqual(open(storage, answers).talk(), []);
});
