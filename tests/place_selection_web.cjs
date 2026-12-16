/* Execute the production binding with a tiny DOM and deterministic async API. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(
  path.join(__dirname, "../flypingavia/web/static/app.js"), "utf8"
);
const start = source.indexOf("    function bindPlaceHint(");
const end = source.indexOf("    function switchTab(", start);
assert.ok(start >= 0 && end > start);

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.value = "";
    this.children = [];
    this.listeners = {};
    this.focused = false;
    this.textContent = "";
  }
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return this.text; }
  replaceChildren() { this.textContent = ""; }
  appendChild(child) { this.children.push(child); }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  trigger(name) { this.listeners[name](); }
  focus() { this.focused = true; }
}
const elements = Object.fromEntries(
  ["#origin", "#origin-hint", "#destination", "#destination-hint", "#depart"]
    .map(id => [id, new Element()])
);
const timers = new Map();
const requests = [];
let timerId = 0;
let dirty = 0;
const context = {
  $: id => elements[id],
  document: { createElement: tag => new Element(tag) },
  setTimeout: fn => { timers.set(++timerId, fn); return timerId; },
  clearTimeout: id => timers.delete(id),
  updateDirtyClosingConfirmation: () => { dirty++; },
  api: url => new Promise(resolve => requests.push({ url, resolve })),
};
vm.runInNewContext(source.slice(start, end), context);
context.bindPlaceHint("#origin", "#origin-hint", "#destination");
context.bindPlaceHint("#destination", "#destination-hint", "#depart");

function type(id, value) {
  elements[id].value = value;
  elements[id].trigger("input");
  for (const [id, run] of [...timers]) { timers.delete(id); run(); }
}
const item = (code, label, airports = [code]) => ({ code, label, airports });
const tick = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  type("#origin", "Но");
  assert.match(requests[0].url, /\/api\/resolve\?q=/);
  type("#origin", "Мо");
  requests[1].resolve([item("MOW", "Москва (MOW)", ["SVO", "DME"]), item("MOL", "Молде (MOL)")]);
  await tick();
  const hint = elements["#origin-hint"];
  assert.equal(hint.children.length, 2);
  assert.equal(hint.children[0].type, "button");
  assert.match(hint.children[0].textContent, /2 а\/п/);
  requests[0].resolve([item("OVB", "Новосибирск (OVB)")]);
  await tick();
  assert.equal(hint.children.length, 2); // late response ignored
  const oldButton = hint.children[0];
  oldButton.trigger("click");
  assert.equal(elements["#origin"].value, "MOW");
  assert.equal(hint.children.length, 0);
  assert.equal(elements["#destination"].focused, true);
  assert.equal(hint.textContent, "Москва (MOW)");

  type("#origin", "OVB");
  oldButton.trigger("click");
  assert.equal(elements["#origin"].value, "OVB"); // stale click ignored
  type("#origin", ""); // empty field invalidates outstanding request
  requests[2].resolve([item("OVB", "Новосибирск (OVB)")]);
  await tick();
  assert.equal(hint.children.length, 0);

  type("#destination", "Мах");
  requests[3].resolve([item("MCX", "Махачкала (MCX)")]);
  await tick();
  elements["#destination-hint"].children[0].trigger("click");
  assert.equal(elements["#destination"].value, "MCX");
  assert.equal(elements["#depart"].focused, true);
  assert.ok(dirty >= 6);
})().catch(error => { console.error(error); process.exitCode = 1; });
