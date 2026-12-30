// 页面测试用的最小 DOM 桩：让 overview.html 与 page.html 的 <script> 能在 node 的 vm 里跑起来、把渲染函数的输出拿出来检查。
// 只实现页面脚本在加载与渲染时真会碰到的接口；取到的元素按 id 记住，渲染后从 innerHTML 读结果。
"use strict";
const vm = require("vm");

function _escAttr(v) {
  return String(v).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
function _escText(v) {
  return String(v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}
function _serializeNode(n) {
  if (!n) return "";
  if (n.nodeType === 3) return _escText(n.nodeValue ?? "");
  if (n.nodeType === 8) return `<!--${String(n.nodeValue ?? "")}-->`;
  const tag = String(n.tagName || "div").toLowerCase();
  const attrs = Object.entries(n.attrs || {}).map(([k, v]) => v === "" ? ` ${k}` : ` ${k}="${_escAttr(v)}"`).join("");
  const inner = n.childNodes?.length ? n.childNodes.map(_serializeNode).join("") : (n._rawHtml || _escText(n._rawText || ""));
  return `<${tag}${attrs}>${inner}</${tag}>`;
}
function _collectText(n) {
  if (!n) return "";
  if (n.nodeType === 3) return String(n.nodeValue ?? "");
  if (n.nodeType === 8) return "";
  if (n.childNodes?.length) return n.childNodes.map(_collectText).join("");
  return n._rawText || "";
}
function _sibling(node) {
  const list = node.parentNode?.childNodes;
  if (!list) return null;
  const idx = list.indexOf(node);
  return idx >= 0 && idx + 1 < list.length ? list[idx + 1] : null;
}
function mkText(val = "") {
  const node = {
    nodeType: 3, parentNode: null, parentElement: null, _val: String(val),
    get nodeValue() { return node._val; }, set nodeValue(v) { node._val = String(v ?? ""); },
    get data() { return node._val; }, set data(v) { node._val = String(v ?? ""); },
    get textContent() { return node._val; }, set textContent(v) { node._val = String(v ?? ""); },
    get nextSibling() { return _sibling(node); },
    remove() { node.parentNode?.removeChild?.(node); },
  };
  return node;
}
function mkComment(val = "") {
  const node = {
    nodeType: 8, parentNode: null, parentElement: null, _val: String(val),
    get nodeValue() { return node._val; }, set nodeValue(v) { node._val = String(v ?? ""); },
    get data() { return node._val; }, set data(v) { node._val = String(v ?? ""); },
    get nextSibling() { return _sibling(node); },
    remove() { node.parentNode?.removeChild?.(node); },
  };
  return node;
}

function mkEl(tag = "div") {
  const childNodes = [];
  const children = [];
  const syncChildren = () => {
    children.length = 0;
    for (const c of childNodes) if (c && c.nodeType === 1) children.push(c);
  };
  const detach = x => {
    if (x && x.parentNode && typeof x.parentNode.removeChild === "function") x.parentNode.removeChild(x);
  };
  const el = {
    nodeType: 1, tagName: tag.toUpperCase(), id: "", _rawHtml: "", _rawText: "", value: "", href: "", src: "", title: "", hidden: false, type: "",
    scrollTop: 0, offsetHeight: 20, offsetWidth: 900, clientWidth: 900, clientHeight: 400, isConnected: true, selectionStart: 0, selectionEnd: 0,
    style: {display: "none", setProperty() {}, removeProperty() {}}, dataset: {}, childNodes, children, attrs: {},
    parentNode: null, parentElement: null,
    get firstChild() { return childNodes[0] || null; },
    get lastChild() { return childNodes[childNodes.length - 1] || null; },
    get nextSibling() { return _sibling(el); },
    get innerHTML() { return childNodes.length ? childNodes.map(_serializeNode).join("") : el._rawHtml; },
    set innerHTML(v) {
      for (const c of childNodes) { c.parentNode = null; c.parentElement = null; }
      childNodes.length = 0; children.length = 0;
      el._rawText = ""; el._rawHtml = String(v ?? "");
    },
    get textContent() { return childNodes.length ? _collectText(el) : el._rawText; },
    set textContent(v) {
      for (const c of childNodes) { c.parentNode = null; c.parentElement = null; }
      childNodes.length = 0; children.length = 0;
      el._rawHtml = ""; el._rawText = String(v ?? "");
    },
    get className() { return el.attrs.class || ""; },
    set className(v) {
      const s = String(v ?? "").trim();
      if (s) el.attrs.class = s; else delete el.attrs.class;
      el.classList._s = new Set(s ? s.split(/\s+/) : []);
    },
    classList: {_s: new Set(), add(...c) { c.forEach(x => this._s.add(x)); el.attrs.class = [...this._s].join(" "); },
                remove(...c) { c.forEach(x => this._s.delete(x)); if (this._s.size) el.attrs.class = [...this._s].join(" "); else delete el.attrs.class; },
                toggle(c, on) { (on ?? !this._s.has(c)) ? this._s.add(c) : this._s.delete(c); if (this._s.size) el.attrs.class = [...this._s].join(" "); else delete el.attrs.class; return this._s.has(c); },
                contains(c) { return this._s.has(c); }},
    insertBefore(x, anchor = null) {
      if (!x) return x;
      detach(x);
      el._rawHtml = ""; el._rawText = "";
      const idx = anchor ? childNodes.indexOf(anchor) : -1;
      if (idx >= 0) childNodes.splice(idx, 0, x);
      else childNodes.push(x);
      x.parentNode = el; x.parentElement = el;
      if (x.nodeType === 1) syncChildren();
      return x;
    },
    removeChild(x) {
      const idx = childNodes.indexOf(x);
      if (idx >= 0) childNodes.splice(idx, 1);
      if (x) { x.parentNode = null; x.parentElement = null; }
      if (x?.nodeType === 1) syncChildren();
      return x;
    },
    append(...xs) { xs.forEach(x => el.insertBefore(x, null)); },
    appendChild(x) { return el.insertBefore(x, null); },
    setAttribute(k, v) { el.attrs[k] = String(v); if (k === "id") el.id = String(v); },
    getAttribute(k) { return el.attrs[k] ?? null; },
    removeAttribute(k) { delete el.attrs[k]; if (k === "id") el.id = ""; },
    toggleAttribute(k, on) { on ? (el.attrs[k] = "") : delete el.attrs[k]; },
    querySelector() { return null; }, querySelectorAll() { return []; }, getBoundingClientRect() { return {left: 0, top: 0, width: 900, height: 400, right: 900, bottom: 400}; },
    contains(x) {
      let cur = x;
      while (cur) { if (cur === el) return true; cur = cur.parentNode; }
      return false;
    },
    closest() { return null; }, matches() { return false; },
    focus() {}, blur() {}, click() {}, scrollIntoView() {}, on: {}, addEventListener(type, fn) { (el.on[type] ||= []).push(fn); }, removeEventListener() {},
    remove() { el.parentNode?.removeChild?.(el); },
  };
  return el;
}

function mkDoc() {
  const byId = new Map();
  const trackEl = el => {
    const syncId = v => {
      const next = String(v ?? ""), old = el.attrs.id || "";
      if (old && byId.get(old) === el) byId.delete(old);
      if (next) { el.attrs.id = next; byId.set(next, el); }
      else delete el.attrs.id;
    };
    Object.defineProperty(el, "id", {
      configurable: true,
      get() { return el.attrs.id || ""; },
      set: syncId,
    });
    const origSet = el.setAttribute, origRm = el.removeAttribute;
    el.setAttribute = (k, v) => {
      if (k === "id") return syncId(v);
      origSet(k, v);
    };
    el.removeAttribute = k => {
      if (k === "id") return syncId("");
      origRm(k);
    };
    return el;
  };
  const doc = {
    trackedElements() { return byId.values(); },
    getElementById(id) { if (!byId.has(id)) { const e = trackEl(mkEl()); e.id = id; byId.set(id, e); } return byId.get(id); },
    querySelector(sel) { return typeof sel === "string" && /^#[A-Za-z0-9_-]+$/.test(sel) ? doc.getElementById(sel.slice(1)) : null; },
    querySelectorAll() { return []; },
    addEventListener(type, fn, opt) { (doc.on[type] ||= []).push({fn, cap: opt === true || !!opt?.capture}); }, removeEventListener() {},
    createElement: tag => trackEl(mkEl(tag)), createElementNS: (_ns, tag) => trackEl(mkEl(tag)), createTextNode: mkText, createComment: mkComment,
    documentElement: mkEl("html"), head: mkEl("head"), body: mkEl("body"), title: "", hidden: false, visibilityState: "visible", on: {},
  };
  doc.activeElement = doc.body;
  return doc;
}

function mkStorage() {
  const m = new Map();
  return {getItem: k => m.has(k) ? m.get(k) : null, setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k), clear: () => m.clear()};
}

// 固定的时钟：页面里的 Date.now() 与 new Date()（不带参数）都取 ms。check.js 开头用快照的 generated 调一次 freezeClock，
// node 主进程与各页面上下文同一个“现在”：页面上“今天”、tsNear、whenPick 都按它算，跑测试时跨过午夜（快照在 23:59 生成、node 过了 0 点才跑）也不变
function freezeClock(ms) {
  const Real = Date;
  globalThis.Date = class extends Real {
    constructor(...a) { if (a.length) super(...a); else super(ms); }
    static now() { return ms; }
  };
}

// 看板账号（#160）的缺省：管理员、从内网入口来（平台操作与写操作都能做），与 users.me 同形
const ADMIN_ME = {name: "boss", fleet_person: "ME", role: "admin", role_name: "管理员", scopes: ["admin", "backup", "deploy", "project", "read"], via: "session", entry: "lan", entry_name: "内网入口",
  admin: true, ops: true, write: true, account: true, sessions: [], tokens: [], token_scopes: ["read", "project", "deploy", "backup", "admin"],
  scope_info: {read: ["只读", "看页面与数据"], project: ["项目", "项目的写操作"], deploy: ["部署", "部署脚本"], backup: ["备份", "备份脚本"], reports: ["问题报告", "总控等待与分诊：读报告元数据、写入分诊回执、推进已修复"], admin: ["管理员", "全部；1 小时过期"]}};
// 按源码缓存预编译的 vm.Script（check.js 里同一份 overview.js / page.js 建几百次上下文只编译一次；
// D 与 ME 经一次性 __takeInit 在目标上下文内 JSON.parse 注入，跨上下文状态与原型链完全隔离且不改变报错行号）
const PAGE_CACHE = new Map();
function compilePage(script, filename, hasExplicitMe) {
  let entry = PAGE_CACHE.get(script);
  if (!entry) {
    const srcD = script.replace(/^let D = .*$/m, 'let D = JSON.parse(__takeInit("d"));');
    if (srcD === script) throw new Error("脚本里没有 `let D = …` 这一行");
    const hasMe = /^let ME = .*$/m.test(srcD);
    const unfilledMe = hasMe && (/^let ME = \/\*__ME__\*\/null;/m.test(srcD) || (srcD.includes("labmon-offline-data") && /^let ME = null;/m.test(srcD)));
    const srcDMe = hasMe ? srcD.replace(/^let ME = .*$/m, 'let ME = JSON.parse(__takeInit("me"));') : srcD;
    entry = {hasMe, unfilledMe, srcD, srcDMe, scripts: new Map()};
    PAGE_CACHE.set(script, entry);
  }
  const wantMe = entry.hasMe && (hasExplicitMe || entry.unfilledMe);
  const key = `${wantMe ? 1 : 0}:${filename}`;
  let compiled = entry.scripts.get(key);
  if (!compiled) {
    compiled = new vm.Script(wantMe ? entry.srcDMe : entry.srcD, {filename});
    entry.scripts.set(key, compiled);
  }
  return {compiled, wantMe};
}

function mkBaseCtx({hash = "#/", protocol = "http:", embed = false, fetch, path = "/", search = "", i18n} = {}) {
  const qs = search && !search.startsWith("?") ? "?" + search : (search || "");
  const ctx = vm.constants?.DONT_CONTEXTIFY ? vm.createContext(vm.constants.DONT_CONTEXTIFY) : vm.createContext({});
  Object.assign(ctx, {
    document: mkDoc(), console, Date, AbortController, URLSearchParams, URL, CSS: {escape: s => s}, structuredClone,
    Node: {ELEMENT_NODE: 1, TEXT_NODE: 3, COMMENT_NODE: 8},
    Element: function Element() {}, HTMLElement: function HTMLElement() {}, SVGElement: function SVGElement() {},
    location: {protocol, hash, pathname: protocol === "file:" ? "/x/index.html" : path, search: qs,
               href: (protocol === "file:" ? "file:///x/index.html" : "http://127.0.0.1:8765" + path) + qs + hash,
               reload() {}, replace(u) { this.href = u; }},
    history: {state: null, replaceState(state, _, href) {
      if (typeof href !== "string") return;
      if (href.startsWith("#")) { ctx.location.hash = href; return; }
      try {
        const u = new URL(href, ctx.location.href);
        ctx.location.pathname = u.pathname; ctx.location.search = u.search; ctx.location.hash = u.hash; ctx.location.href = u.href;
      } catch (e) {}
    }, pushState() {}, go() {}, back() {}},
    localStorage: mkStorage(), sessionStorage: mkStorage(),
    matchMedia: () => ({matches: false, addEventListener() {}}), getSelection: () => ({isCollapsed: true, anchorNode: null}),
    getComputedStyle: () => ({overflowY: "auto"}),          // 缺省按宽屏：#main 自己滚（pageScroller）
    winOn: {}, addEventListener(type, fn) { (ctx.winOn[type] ||= []).push(fn); }, removeEventListener() {}, navigator: {}, innerWidth: 1200, innerHeight: 800, scrollY: 0, scrollTo() {},
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, requestAnimationFrame: () => 0, cancelAnimationFrame() {},
    fetch: fetch || (() => new Promise(() => {})),
  });
  ctx.window = ctx.top = ctx.self = ctx.parent = ctx.globalThis = ctx;
  if (i18n && typeof i18n === "object") ctx.__LABMON_I18N__ = structuredClone(i18n);
  if (embed) ctx.top = ctx.parent = {frameChanged() {}};
  return ctx;
}

// 建一个上下文并把页面脚本跑起来：脚本开头 `let D = …;`（及需要替换的 `let ME = …;`）按传入快照注入
// protocol：缺省 http:（经看板服务打开，LIVE 为真）；file: 是直接打开渲染出的文件；embed：项目页嵌在工作台的 iframe 里（window.top 不是自己）
// me：页面上的 ME（看板服务发页面时填的「我是谁」）；不给时模板里还没填的按管理员（ADMIN_ME），看板服务已填好的（部署时的 smoke.js）照原样
// fetch：页面一装进来就拿到的 fetch（common.js 在它外面包一层：401 回登录页）；缺省永远不回
// path：经看板服务打开时的路径（缺省 /：工作台在看板根）；反代加了前缀的写 /pfx/、/pfx/p/proj-a/（#165）
function mkCtx(script, D, opts = {}) {
  const {filename = "page.js", me} = opts;
  const ctx = mkBaseCtx(opts);
  const {compiled, wantMe} = compilePage(script, filename, me !== undefined);
  const init = {d: JSON.stringify(D), me: wantMe ? JSON.stringify(me === undefined ? ADMIN_ME : me) : null};
  Object.defineProperty(ctx, "__takeInit", {
    configurable: true,
    value(k) {
      const raw = init[k];
      init[k] = null;
      if (init.d === null && init.me === null) delete ctx.__takeInit;
      return raw;
    },
  });
  try {
    compiled.runInContext(ctx);
  } finally {
    delete ctx.__takeInit;
  }
  return ctx;
}
const RUN_CACHE = new Map();
function run(ctx, code) {
  let s = RUN_CACHE.get(code);
  if (!s) {
    s = new vm.Script(code);
    if (RUN_CACHE.size < 2048) RUN_CACHE.set(code, s);
  }
  return s.runInContext(ctx);
}
// 在页面的 document 上分发一个事件（页面脚本登记的监听都记在 document.on）：先捕获阶段的、再冒泡的，target 在 document 里面时真浏览器就是这个顺序
// extra：事件上的别的字段（clientX、pointerId、key 之类）
function fire(ctx, type, target, extra = {}) {
  let stop = false;
  const ev = {type, target, preventDefault() {}, stopPropagation() { stop = true; }, stopImmediatePropagation() { stop = true; }, ...extra};
  for (const cap of [true, false]) for (const l of ctx.document.on[type] || []) if (l.cap === cap && !stop) l.fn(ev);
  return ev;
}

// 渲染结果的文字里漏出的 NaN / undefined / Infinity：返回前后一段上下文，没有返回 null（check.js 与部署时的 smoke.js 共用）
const leak = html => { const m = /\b(NaN|undefined|Infinity)\b/.exec(html); return m ? html.slice(Math.max(0, m.index - 80), m.index + 40) : null; };

// 走真实在线轻壳启动器（不正则替换 let D / let ME）：执行 inline 配置 + defer 预置脚本，再由 web_boot.js 并发拉取身份与快照后按序执行启动脚本。
async function mkBootCtx(syncParts, deferEntries, readAsset, opts = {}) {
  const ctx = mkBaseCtx(opts);
  ctx.__LABMON_MANUAL_BOOT__ = true;
  for (const part of syncParts) new vm.Script(part, {filename: opts.inlineFilename || "page-shell.js"}).runInContext(ctx);
  for (const item of deferEntries) new vm.Script(item.code, {filename: item.src}).runInContext(ctx);
  const mode = opts.mode || (ctx.__LABMON_BOOT_MODE__ === "project" ? "project" : "overview");
  const bootFn = mode === "project" ? ctx.loadProjectBootstrap : ctx.loadOverviewBootstrap;
  if (typeof bootFn !== "function") throw new Error(`在线${mode === "project" ? "项目页" : "总览"}壳未加载 web_boot.js`);
  const loadScript = src => {
    const code = readAsset(src);
    new vm.Script(code, {filename: src}).runInContext(ctx);
    return Promise.resolve(src);
  };
  const result = await bootFn({
    fetch: opts.fetch || ctx.fetch,
    loadScript,
    setTimeout: opts.setTimeout || ctx.setTimeout,
    clearTimeout: opts.clearTimeout || ctx.clearTimeout,
    retryDelayMs: opts.retryDelayMs ?? 0,
  });
  return {ctx, result};
}

module.exports = {mkEl, mkDoc, mkBaseCtx, mkCtx, mkBootCtx, run, fire, freezeClock, leak, ADMIN_ME};
