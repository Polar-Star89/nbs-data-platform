/**
 * 给 test_page.py 用的假浏览器：只有 app.js 用到的那一小部分网页功能
 * A very small browser for test_page.py, with only the parts of a web page that app.js uses
 * 每行一条消息：Python 发来命令，这里发回请求或结果 / one message per line: Python sends commands, we send requests or results
 */
const send = (message) => print(JSON.stringify(message));
const receive = () => JSON.parse(readline());

class Node {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), attributes: {}, children: [], parentElement: null, listeners: {}, style: {}, dataset: {},
      className: "", hidden: false, disabled: false, checked: false, indeterminate: false, type: "", colSpan: 1, scrollTop: 0, scrollHeight: 0, clientHeight: 0, own: "" });
    this.classList = {
      add: (c) => { if (!this.classList.contains(c)) this.className += ` ${c}`; },
      remove: (c) => { this.className = this.className.split(/\s+/).filter((x) => x && x !== c).join(" "); },
      contains: (c) => this.className.split(/\s+/).includes(c),
      toggle: (c, on) => (on ? this.classList.add(c) : this.classList.remove(c))
    };
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
    if (name === "class") this.className = value;
    if (["hidden", "disabled", "checked"].includes(name)) this[name] = true;
    if (name === "value") this.own = String(value);
    if (name === "type") this.type = value;
    if (name.startsWith("data-")) this.dataset[name.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase())] = String(value);
  }
  removeAttribute(name) { delete this.attributes[name]; }
  getAttribute(name) { return name in this.attributes ? this.attributes[name] : null; }
  append(...nodes) {
    nodes.forEach((x) => {
      const node = x instanceof Node ? x : Object.assign(new Node("#text"), { text: String(x) });
      node.remove();
      node.parentElement = this;
      this.children.push(node);
    });
  }
  replaceChildren(...nodes) { this.children.forEach((c) => { c.parentElement = null; }); this.children = []; this.append(...nodes); }
  remove() { if (this.parentElement) { this.parentElement.children = this.parentElement.children.filter((c) => c !== this); this.parentElement = null; } }
  get textContent() { return this.tagName === "#TEXT" ? this.text : this.children.map((c) => c.textContent).join(""); }
  set textContent(value) { this.replaceChildren(String(value)); }
  get options() { return this.all().filter((x) => x.tagName === "OPTION"); }
  // 下拉框只能是某个选项的值，和浏览器一样 / like a browser, a select can only have the value of an option
  get value() {
    if (this.tagName !== "SELECT") return this.own;
    const list = this.options;
    if (list.some((o) => o.own === this.own)) return this.own;
    return this.empty || !list.length ? "" : list[0].own;
  }
  set value(value) {
    this.own = String(value === null ? "" : value);
    if (this.tagName === "SELECT") this.empty = !this.options.some((o) => o.own === this.own);
  }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  matches(selector) {
    const [, tag, more] = selector.match(/^([a-z]*)(.*)$/);
    if (tag && this.tagName !== tag.toUpperCase()) return false;
    return (more.match(/#[\w-]+|\.[\w-]+|\[[^\]]+\]/g) || []).every((part) => {
      if (part[0] === "#") return this.attributes.id === part.slice(1);
      if (part[0] === ".") return this.classList.contains(part.slice(1));
      const [name, value] = part.slice(1, -1).split("=");
      return name in this.attributes && (value === undefined || this.attributes[name] === value.replace(/"/g, ""));
    });
  }
  querySelectorAll(selector) {
    const steps = selector.split(" ");
    return steps.reduce((found, step) => [...new Set(found.flatMap((x) => x.all().filter((y) => y.matches(step))))], [this]);
  }
  addEventListener(name, action) { (this.listeners[name] = this.listeners[name] || []).push(action); }
  dispatch(name, more) { (this.listeners[name] || []).forEach((action) => action({ target: this, ...more })); }
  focus() { document.activeElement = this; }
  blur() { document.activeElement = null; }
  // 点击：不能点的按钮没有反应，勾选框会先变 / a disabled button does nothing, a checkbox changes first
  click() {
    if (this.disabled) return;
    if (this.type === "checkbox" || this.type === "radio") { this.checked = this.type === "radio" || !this.checked; this.dispatch("input"); this.dispatch("change"); }
    this.dispatch("click");
  }
  put(value) { this.value = value; this.dispatch("input"); this.dispatch("change"); }
}

function build([tag, attributes, children]) {
  const node = new Node(tag);
  Object.entries(attributes).forEach(([name, value]) => node.setAttribute(name, value));
  children.forEach((c) => node.append(typeof c === "string" ? c : build(c)));
  if (tag === "option" && !("value" in attributes)) node.own = node.textContent;
  return node;
}

const first = receive();
const document = build(first.page);
Object.assign(document, { documentElement: new Node("html"), activeElement: null, createElement: (tag) => new Node(tag), getElementById: (id) => document.all().find((x) => x.attributes.id === id) || null });
const window = globalThis;
const store = first.storage;
const localStorage = { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; } };
const console = { error: (e) => send({ problem: String(e && e.stack ? `${e} ${e.stack}` : JSON.stringify(e)) }) };
// 兼容假浏览器环境缺少 AbortController 的情况 / Minimal AbortController shim for JavaScriptCore
if (typeof globalThis.AbortController === "undefined") {
  globalThis.AbortController = class AbortController {
    constructor() {
      this.signal = { aborted: false, listeners: [], addEventListener(name, fn) { if (name === "abort") this.listeners.push(fn); } };
    }
    abort() {
      if (this.signal.aborted) return;
      this.signal.aborted = true;
      this.signal.listeners.forEach((fn) => fn());
    }
  };
}
let timers = [];
globalThis.setTimeout = (action, ms) => { timers.push({ action, ms, id: Math.random() }); return timers[timers.length - 1].id; };
globalThis.clearTimeout = (id) => { timers = timers.filter((x) => x.id !== id); };
globalThis.fetch = (path, options) => {
  send({ fetch: path, method: options.method, body: options.body });
  const answer = receive();
  if (answer.hang) {
    return new Promise((_resolve, reject) => {
      if (options.signal) options.signal.addEventListener("abort", () => { const e = new Error("Aborted"); e.name = "AbortError"; reject(e); });
    });
  }
  return answer.offline ? Promise.reject(new Error("offline")) : Promise.resolve({ json: () => Promise.resolve(answer) });
};
// 让到时间的定时器各运行一次 / run every timer that waits up to this long, once
const tick = (ms) => { const due = timers.filter((x) => x.ms <= ms); timers = timers.filter((x) => x.ms > ms); due.forEach((x) => x.action()); };
const $ = (id) => { const node = document.getElementById(id); if (!node) throw new Error(`no element ${id}`); return node; };
const shown = (node) => !node || (!node.hidden && shown(node.parentElement));
const buttonIn = (id, label, n) => $(id).all().filter((x) => x.tagName === "BUTTON" && x.textContent === label)[n || 0];

first.scripts.forEach((path) => load(path));
drainMicrotasks();
send({ result: null });
for (;;) {
  const command = receive();
  try {
    const result = (0, eval)(command.run);
    drainMicrotasks();
    send({ result: result === undefined ? null : result });
  } catch (e) {
    send({ error: `${e} at line ${e.line}` });
  }
}
