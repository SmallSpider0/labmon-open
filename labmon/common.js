// @ts-check
/** @typedef {import("./types/api").HostEntry} HostEntry */
/** @typedef {import("./types/api").LaneSnap} LaneSnap */
/** @typedef {import("./types/api").AsyncCollectResp} AsyncCollectResp */
/** @typedef {import("./types/api").ProjectTotals} ProjectTotals */
/** @typedef {import("./types/api").AnnouncementItem} AnnouncementItem */
/** @typedef {import("./types/api").AnnouncementLevel} AnnouncementLevel */
/* 项目页（page.html）与看板（overview.html）共用：渲染时内联进页面（file:// 打开也能用）。 */
/** @type {Record<string, Record<string, Record<string, string>>> | null} */
const I18N = /*__PY:locales__*/null;
// 经 labmon serve（http）打开时原地取新快照；file:// 打开时整页重载
const LIVE = location.protocol.startsWith("http");
let OFFLINE = null, BUSY = false;
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const tip = s => `data-tip="${esc(s)}"`;
const pad = n => String(n).padStart(2, "0");
const GIB = 2 ** 30;
// 共享盘上的量（字节 → GiB 的数字，不带单位）：100 GiB 以上取整，否则一位小数；dGB 是增量，带正负号，不到 0.05 GiB 写 0（工作台的共享盘与项目页的本项目占用共用）
const GB = b => b == null ? "—" : Math.abs(b) >= 100 * GIB ? String(Math.round(b / GIB)) : (b / GIB).toFixed(1);
const dGB = b => !b || Math.abs(b) < GIB / 20 ? "0" : (b > 0 ? "+" : "−") + GB(Math.abs(b));
// 正在操作（定时刷新先不重画，免得冲掉输入、关掉选择器、取消选区）：正拖着排顺序（sortBind），焦点在输入框、文本框或下拉框上，或在 ids 这些元素里选着文字。
// 勾选框、单选、按钮类的 input 不算：点过以后焦点留在上面，整页会一直停在旧数据上（#66）；
// 选着字只挡 SEL_HOLD：复制完告警不取消选区，页面也照常换新（#66）
let SEL_T = 0;
const SEL_HOLD = 60000;
document.addEventListener("selectionchange", () => { SEL_T = Date.now(); });
// 能打字的控件（输入框、文本框、下拉框；勾选框、单选、按钮类的 input 不算）：el 在它里面就返回它，否则 null
const typingEl = el => { const a = el?.closest?.("input,textarea,select,[contenteditable]"); return a && !/^(checkbox|radio|button|submit|reset|image|file|range|color)$/.test(a.type) ? a : null; };
let AXIS_DRAG = null;
function editing(...ids) {
  const s = getSelection();
  return !!SORT?.on || !!AXIS_DRAG?.on || !!typingEl(document.activeElement)
    || !!s && !s.isCollapsed && Date.now() - SEL_T < SEL_HOLD && ids.some(id => document.getElementById(id)?.contains(s.anchorNode));
}
// 点了不能打字的地方（按钮、勾选框、文字）：先让焦点所在的能打字控件失焦，与 Chrome 按下鼠标时一样。
// Safari 点按钮、勾选框不挪焦点，焦点留在输入框里 editing 就一直为真，点完的 render(false) 只记 PENDING 就返回、整页停住（#129、#131）。
// 捕获阶段：在页面自己的点击处理与勾选框的 change 之前；输入的字都已由 input 事件记进草稿，失焦不丢东西。点 label 的控件能打字时不动（浏览器自己把焦点给它）
document.addEventListener("click", e => {
  const a = typingEl(document.activeElement), t = /** @type {Element} */ (e.target);
  if (a && !typingEl(t) && !typingEl(t?.closest?.("label")?.control)) a.blur();
}, true);

/* ---------- 局部更新（#601） ----------
   morphHtml(el, html)：把新拼的 HTML 合进 el 现有的子节点，只改变了的属性、文字与节点，没变的节点原样留着（焦点、选区、悬停、滚动位置、图片都不动）。
   做法照 morphdom / idiomorph：先解析进 <template>，再逐层比对。同一层的子节点按 key 对齐（id，或列表行上的 data-mk），没 key 的按位置、同标签才复用；
   对不上的整块换新的。表单控件照新 HTML 同步 value / checked / selected（与整块替换时一样，值相同不碰，不打断光标）。
   带 data-own 的元素内容归脚本管（时间线的图、按钮与图例由 drawTimeline 画进去）：属性与子节点都不动。
   DOM 桩（tests/pages/dom.js）没有 template.content（MORPH_OK 为假）：退回整块替换 */
let MORPH_OK = !!document.createElement("template").content;
const mKey = n => n.nodeType === 1 ? n.id || n.getAttribute("data-mk") || null : null;
const mSame = (a, b) => a.nodeType === b.nodeType && a.nodeName === b.nodeName && !mKey(a) && !mKey(b);
function morphHtml(el, html) {
  if (!MORPH_OK) { el.innerHTML = html; return; }
  const t = document.createElement("template");
  t.innerHTML = html;
  morphKids(el, t.content);
}
function morphKids(from, to) {
  let cur = from.firstChild, keyed = null, want = null;     // keyed：旧的这一层还没对上的带 key 节点；want：新的这一层有哪些 key
  for (let n = to.firstChild; n; ) {
    const next = n.nextSibling, k = mKey(n);
    let m = null;
    if (k && !keyed) {
      keyed = new Map(); want = new Set();
      for (let c = cur; c; c = c.nextSibling) { const ck = mKey(c); if (ck && !keyed.has(ck)) keyed.set(ck, c); }
      for (let c = n; c; c = c.nextSibling) { const ck = mKey(c); if (ck) want.add(ck); }
    }
    while (want && cur && mKey(cur) && !want.has(mKey(cur))) { const x = cur; cur = cur.nextSibling; from.removeChild(x); }     // 新的里没有了的行先删，后面的行不用挪
    if (k) {
      m = keyed.get(k);
      if (m && m.nodeName === n.nodeName) keyed.delete(k); else m = null;
    } else if (cur && mSame(cur, n)) m = cur;
    else if (cur && !mKey(cur) && cur.nextSibling && mSame(cur.nextSibling, n) && !(next && mSame(cur, next))) {     // 新的少了一个：删掉多的那个再对齐
      const x = cur; cur = cur.nextSibling; from.removeChild(x); m = cur;
    }
    if (m) {
      if (m === cur) cur = cur.nextSibling; else from.insertBefore(m, cur);
      morphNode(m, n);
    } else from.insertBefore(n, cur);
    n = next;
  }
  while (cur) { const x = cur; cur = cur.nextSibling; from.removeChild(x); }
}
function morphNode(a, b) {
  if (a.nodeType !== 1) { if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue; return; }
  if (a.hasAttribute("data-own") && b.hasAttribute("data-own")) return;
  const aa = a.attributes, ba = b.attributes;
  for (let i = aa.length - 1; i >= 0; i--) { const n = aa[i].name; if (!b.hasAttribute(n)) a.removeAttribute(n); }
  for (let i = 0; i < ba.length; i++) { const {name, value} = ba[i]; if (a.getAttribute(name) !== value) a.setAttribute(name, value); }
  const tag = a.nodeName;
  if (tag === "TEXTAREA") { if (a.value !== b.value) a.value = b.value; return; }
  const si = tag === "SELECT" ? Math.max(0, [...b.options].findIndex(o => o.hasAttribute("selected"))) : -1;     // 先记下：新加的 option 会被 morphKids 从 b 挪走
  morphKids(a, b);
  if (tag === "INPUT") {
    if (a.type === "checkbox" || a.type === "radio") { if (a.checked !== b.hasAttribute("checked")) a.checked = b.hasAttribute("checked"); }
    else if (a.type !== "file") { const v = b.getAttribute("value") ?? ""; if (a.value !== v) a.value = v; }
  } else if (tag === "OPTION") { if (a.selected !== b.hasAttribute("selected")) a.selected = b.hasAttribute("selected"); }
  else if (tag === "SELECT" && !a.multiple && a.selectedIndex !== si) a.selectedIndex = si;
}

/* ---------- 拖动排顺序（pointer 事件，鼠标与触屏同一套；页面单文件内联，不引外部库） ----------
   sortBind({handle, row, drop})：handle 把手的选择器（只从它起拖，免得和点名字改名冲突），row 行的选择器（同一个父元素下的这些行算一个列表），
   松手后调 drop(row, from, to)（取消了、没挪也调，to === from）；可选的 cover 是盖在滚动容器下边的元素（吸底的保存条）的选择器，自动滚的下边取它的上沿。按下后挪过 4 像素才算拖：被拖的行跟着指针走、抬起（sort-lift），
   其余行实时让位（transform 加过渡，sort-shift），要落下的位置画一个同高的虚线占位（sort-ph）；Esc、pointercancel、拖出列表 48 像素以外（sort-out）取消回原位。
   列表在能滚动的容器里时拖到容器上下边自动滚；拖着时滚了（自动滚、滚轮）当场重算落点。拖着的时候 editing() 为真：定时刷新先不重画，免得把拖着的行换掉（行被别的重画换掉了就取消）。
   样式（sort-*）写在用它的页面里 */
let SORT = null;
const SORTS = [];
const sortBind = o => SORTS.push(o);
const SORT_MIN = 4, SORT_OUT = 48, SORT_EDGE = 40;
document.addEventListener("pointerdown", e => {
  if (SORT || e.button > 0) return;
  for (const o of SORTS) {
    const h = /** @type {Element} */ (e.target)?.closest?.(o.handle), row = h?.closest?.(o.row), list = row?.parentElement;
    if (!row || !list) continue;
    e.preventDefault();                                  // 不选字、不挪焦点；触屏不滚动靠把手的 touch-action: none
    const rows = [...list.children].filter(x => x.matches?.(o.row)), lr = list.getBoundingClientRect(), r = rows.map(x => x.getBoundingClientRect());
    const tops = r.map(b => b.top - lr.top), hs = r.map(b => b.height);
    // 每行占的高度（到下一行顶上，含间距）；最后一行按上一个间距算
    const pitch = tops.map((t, i) => i + 1 < tops.length ? tops[i + 1] - t : hs[i] + (i ? Math.max(0, t - tops[i - 1] - hs[i - 1]) : 0));
    SORT = {o, h, row, list, rows, from: rows.indexOf(row), to: rows.indexOf(row), x0: e.clientX, y0: e.clientY, x: e.clientX, y: e.clientY, top0: lr.top, tops, hs, pitch, id: e.pointerId, on: false, out: false};
    try { h.setPointerCapture?.(e.pointerId); } catch (err) {}
    return;
  }
});
document.addEventListener("pointermove", e => {
  const S = SORT;
  if (!S || e.pointerId !== S.id) return;
  if (!S.row.isConnected) return sortEnd(false);
  S.x = e.clientX; S.y = e.clientY;
  if (!S.on) {
    if (Math.abs(S.y - S.y0) < SORT_MIN && Math.abs(S.x - S.x0) < SORT_MIN) return;
    sortStart(S);
  }
  e.preventDefault();
  sortMove(S);
});
document.addEventListener("pointerup", e => { if (SORT && e.pointerId === SORT.id) sortEnd(SORT.on && !SORT.out); });
document.addEventListener("pointercancel", e => { if (SORT && e.pointerId === SORT.id) sortEnd(false); });
// 指针不动、只滚了（滚轮、触控板、自动滚）：列表跟着挪了，被拖的行与落点当场重算（scroll 不冒泡，捕获阶段收得到各容器的）
document.addEventListener("scroll", () => { if (SORT?.on) sortMove(SORT); }, true);
document.addEventListener("keydown", e => {                // 捕获阶段、拦下：Esc 只取消拖动，不连带关抽屉
  if (SORT?.on && e.key === "Escape") { e.preventDefault(); e.stopImmediatePropagation?.(); sortEnd(false); }
}, true);
function sortStart(S) {
  S.on = true;
  typingEl(document.activeElement)?.blur();
  if (typeof hideTip === "function") hideTip();
  document.body.classList.add("sorting");
  S.list.classList.add("sort-list");
  S.row.classList.add("sort-lift");
  for (const x of S.rows) if (x !== S.row) x.classList.add("sort-shift");
  S.ph = document.createElement("div");
  S.ph.className = "sort-ph";
  S.ph.style.height = S.hs[S.from] + "px";
  S.ph.style.top = S.tops[S.from] + "px";
  S.list.append(S.ph);
  sortScroll(S);
}
// 指针挪了或列表滚了：被拖的行跟着指针（扣掉列表这期间滚过的），按它的中线数过了几行定落点，其余行让位，占位挪到落点
function sortMove(S) {
  const lr = S.list.getBoundingClientRect(), dy = S.y - S.y0 - (lr.top - S.top0), f = S.from;
  S.out = S.x < lr.left - SORT_OUT || S.x > lr.right + SORT_OUT || S.y < lr.top - SORT_OUT || S.y > lr.bottom + SORT_OUT;
  const mid = S.tops[f] + S.hs[f] / 2 + dy;
  S.to = S.out ? f : S.rows.filter((x, k) => k !== f && S.tops[k] + S.hs[k] / 2 < mid).length;
  const t = S.to;
  S.row.style.transform = `translateY(${dy}px)`;
  S.row.classList.toggle("sort-out", S.out);
  S.rows.forEach((x, k) => { if (k !== f) x.style.transform = f < k && k <= t ? `translateY(${-S.pitch[f]}px)` : t <= k && k < f ? `translateY(${S.pitch[f]}px)` : ""; });
  let top = S.tops[t];
  if (t > f) { top = S.tops[f]; for (let k = f + 1; k <= t; k++) top += S.pitch[k]; }
  S.ph.style.top = top + "px";
  S.ph.hidden = S.out;
}
// 拖到能滚动的容器（看得见的那段）上下边 SORT_EDGE 像素以内、列表在那一头还有没露出来的：越靠边滚得越快，每帧滚完重算落点
function sortScroll(S) {
  let sc = S.list.parentElement;
  try { while (sc && sc !== document.body && !(/(auto|scroll)/.test(getComputedStyle(sc).overflowY) && sc.scrollHeight > sc.clientHeight)) sc = sc.parentElement; } catch (e) { sc = null; }
  if (!sc || sc === document.body) sc = document.scrollingElement || document.documentElement;
  const step = () => {
    if (SORT !== S) return;
    const b = sc === document.scrollingElement ? {top: 0, bottom: innerHeight} : sc.getBoundingClientRect(), top = Math.max(0, b.top), c = S.o.cover && sc.querySelector?.(S.o.cover);
    const bot = Math.min(innerHeight, b.bottom, c?.offsetHeight ? c.getBoundingClientRect().top : Infinity);
    const lr = S.list.getBoundingClientRect();          // 列表这一头已经整个露出来了就不再滚，免得把列表滚走、指针落到列表外
    const v = S.y < top + SORT_EDGE && lr.top < top ? -(top + SORT_EDGE - S.y) : S.y > bot - SORT_EDGE && lr.bottom > bot ? S.y - (bot - SORT_EDGE) : 0;
    if (v && !S.out) sc.scrollTop += Math.max(-SORT_EDGE, Math.min(SORT_EDGE, v)) / 3;     // 滚了由 scroll 事件重算落点
    requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
// 收尾：清掉样式与占位；ok 时落在占位处，否则回原位
function sortEnd(ok) {
  const S = SORT;
  SORT = null;
  try { S.h.releasePointerCapture?.(S.id); } catch (e) {}
  if (!S.on) return;
  document.body.classList.remove("sorting");
  S.list.classList.remove("sort-list");
  for (const x of S.rows) { x.classList.remove("sort-lift", "sort-shift", "sort-out"); x.style.transform = ""; }
  S.ph?.remove();
  S.o.drop(S.row, S.from, ok ? S.to : S.from);
}

/* ---------- 连不上看板服务（#177）：服务重启的那几秒 fetch 抛 TypeError（Safari「Load failed」、Chrome「Failed to fetch」）。
   页面上的请求都经 api：连不上时换成 down 为真的错误，文字只由 netText 生成（两页同一处），不把浏览器的原始报错给人看。
   retry 为真的按 NET_WAIT 自动重试（每次等之前调 onWait）：只用于做两遍也没事的——读数据（GET）、立即采集、立即探测。
   json 为真时一并读响应体；已收到响应头的请求不重发，读响应体时断开也用 netText。
   其余写请求不重发：连接可能断在服务做完之后，重发就做了两遍；只说一句让人看页面、没变再点。
   定时取数（两页的 poll）不重试，交给 pollNet：顶栏标连不上、提早再取，取到了复位 ---------- */
const NET_WAIT = [1, 2, 3, 5, 8];          // 自动重试前等的秒数，合计约 19 秒，盖得住一次重启（平时几秒）
const NET_SAY = {down: "", poll: "，几秒后自动重试", write: "：这一下不知道做成没有，过几秒看页面，没变再点一次",
                 gave: `：自动重试了 ${NET_WAIT.length} 次还没连上，过一会再试`};
const netText = (how = "down") => "看板服务连不上，可能正在重启" + NET_SAY[how];
let UI_WRITES = 0;                         // 在途非 GET/HEAD 写请求计数（防自动刷新打断写提交，#559）
const apiDelay = ms => new Promise(resolve => setTimeout(resolve, ms));
/**
 * @typedef {{retry?: boolean, onWait?: (i: number) => void, signal?: AbortSignal, timeoutMs?: number,
 *   delay?: (ms: number) => Promise<unknown>}} ApiOptions
 * @typedef {{ok: boolean, status: number, body: unknown}} JsonResult
 */
/**
 * @overload
 * @param {string} url
 * @param {RequestInit} [opt]
 * @param {ApiOptions & {json?: false}} [how]
 * @returns {Promise<Response>}
 */
/**
 * @overload
 * @param {string} url
 * @param {RequestInit} opt
 * @param {ApiOptions & {json: true}} how
 * @returns {Promise<JsonResult>}
 */
/**
 * @param {string} url
 * @param {RequestInit} [opt]
 * @param {ApiOptions & {json?: boolean}} [how]
 */
async function api(url, opt = {}, {retry = false, onWait, json = false, signal, timeoutMs = 0, delay = apiDelay} = {}) {
  const isWrite = !!opt?.method && !/^(GET|HEAD)$/i.test(opt.method);
  if (isWrite) UI_WRITES++;
  const useTimeout = Number(timeoutMs) > 0 && typeof AbortController === "function";
  const ac = useTimeout ? new AbortController() : null;
  let timedOut = false;
  /** @type {ReturnType<typeof setTimeout> | null} */
  let timer = null;
  const onParentAbort = () => { ac?.abort(); };
  if (ac) {
    if (signal?.aborted) ac.abort();
    else signal?.addEventListener?.("abort", onParentAbort, {once: true});
    timer = setTimeout(() => { timedOut = true; ac.abort(); }, Number(timeoutMs));
  }
  const reqSignal = ac ? ac.signal : signal;
  let r;
  try {
    for (let i = 0; ; i++) {
      try {
        r = await fetch(url, reqSignal ? {...opt, signal: reqSignal} : opt);
        break;
      } catch (e) {
        if (timedOut && !signal?.aborted) throw Object.assign(new Error("请求超时"), {name: "TimeoutError", timeout: true});
        if (signal?.aborted || reqSignal?.aborted) throw e;
        if (e?.name !== "TypeError") throw e;                   // HTTP 错误码照常返回
        if (!retry || i >= NET_WAIT.length) throw Object.assign(new Error(netText(retry ? "gave" : opt.method === "POST" ? "write" : "down")), {down: true});
        onWait?.(i);
        await delay(NET_WAIT[i] * 1000);
      }
    }
    if (!json) return r;
    try { return {ok: r.ok, status: r.status, body: await r.json()}; }
    catch (e) {
      if (timedOut && !signal?.aborted) throw Object.assign(new Error("请求超时"), {name: "TimeoutError", timeout: true});
      if (e?.name === "TypeError") throw Object.assign(new Error(netText(opt.method === "POST" ? "write" : "down")), {down: true, responseLost: true});
      throw e;
    }
  } finally {
    if (timer != null) clearTimeout(timer);
    if (ac && signal) signal.removeEventListener?.("abort", onParentAbort);
    if (isWrite) {
      UI_WRITES = Math.max(0, UI_WRITES - 1);
      if (!UI_WRITES && typeof uiReloadSchedule === "function" && UI_PENDING) uiReloadSchedule();
    }
  }
}
// 定时取数的结果：取到了传 null（复位，返回 null）；出错返回顶栏的字，连不上时按 NET_WAIT 提早再调 again（不等下一个 15 秒）
let NETT = 0, NETN = 0;
function pollNet(e, again) {
  clearTimeout(NETT);
  if (!e) { NETN = 0; return null; }
  if (!e.down) return "看板服务出错（" + (e.message || e) + "）";
  if (!document.hidden) {
    NETT = setTimeout(() => { if (!document.hidden) again(); }, NET_WAIT[Math.min(NETN++, NET_WAIT.length - 1)] * 1000);
  }
  return netText("poll");
}
// 条件轮询（ETag / 304，#460）：请求带 If-None-Match 让浏览器透传 304，未变化时跳过 JSON.parse 与重绘；立即采集完成也走同一条条件请求
const ETAGS = {};
async function etagFetch(url, key = url, how) {
  const headers = ETAGS[key] ? {"If-None-Match": ETAGS[key]} : undefined;
  const r = await api(url, headers ? {cache: "no-cache", headers} : {cache: "no-cache"}, how);
  if (r.status === 304) return {notModified: true, ok: true, status: 304, r};
  if (!r.ok) throw new Error("HTTP " + r.status);
  const body = await r.json();
  const tag = r.headers?.get?.("etag");
  if (tag) ETAGS[key] = tag;
  else delete ETAGS[key];
  return {notModified: false, ok: true, status: r.status, body, r};
}
function etagClear(key) {
  if (key == null) { for (const k of Object.keys(ETAGS)) delete ETAGS[k]; }
  else delete ETAGS[key];
}
// 后台标签页或隐藏 iframe 暂停定时轮询，切回前台/可见时立即补拉并恢复（#460、#519，工作台与项目页共用）；平台操作进度另行轮询
function visPoll(fn, ms, isActive) {
  let tid = 0;
  const active = () => !document.hidden && (!isActive || isActive());
  const stop = () => { if (tid) { clearInterval(tid); tid = 0; } clearTimeout(NETT); };
  const start = () => { if (!tid && active()) tid = setInterval(() => { if (active()) fn(); }, ms); };
  start();
  document.addEventListener("visibilitychange", () => {
    if (!active()) stop();
    else { fn(); start(); }
  });
  return {stop, start};
}
// 顶栏上连不上、出错的那句（两页同一个样式）；tail 接在后面
const offBadge = (off, tail = "") => off ? `<span class="sm" style="color:var(--bad);font-weight:600">${esc(off)}${tail}</span>` : "";

/* ---------- 写请求：页面上的 POST 都经 postJSON，一律带 JSON 类型（看板服务只认 application/json 的 POST，防别的网站用表单跨站提交，#158）；
   不另写发 POST 的 fetch：漏了类型的那个按钮会被服务拒掉（415；tests/test_pages.py 查模板里只有这一处 POST）。body 缺省 {}；
   how 传给 api：只有做两遍也没事的（立即采集、立即探测）才带 {retry: true} ---------- */
const postJSON = (url, body = {}, how) => api(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}, how);
const sendJSON = (method, url, body = {}, how) => api(url, {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)}, how);

// 两页各自跟踪一轮。点击去重，配置写入后的显式 true/false 则重新选轮，避免漏掉后一次变更。
let COLLECT_CTL = null;
function stopAsyncCollect() { COLLECT_CTL?.abort(); }
window.addEventListener("pagehide", stopAsyncCollect);

// 轮询与断线重试串行共用一个等待。标签隐藏时保留在途请求，只按前台时间累计超时。
function collectDelay(ctl) {
  const {signal} = ctl;
  let timer, timeout, resume, since, remaining = 120000;
  function wake() {
    clearTimeout(timer);
    resume?.();
    resume = null;
  }
  function visibility() {
    if (signal.aborted) return;
    if (document.hidden) {
      clearTimeout(timer);
      clearTimeout(timeout);
      if (since != null) remaining -= Date.now() - since;
      since = null;
    } else if (since == null) {
      since = Date.now();
      timeout = setTimeout(() => {
        OFFLINE = "等待采集超时，页面会自动刷新";
        ctl.abort();
      }, remaining);
      wake();
    }
  }
  document.addEventListener("visibilitychange", visibility, {signal});
  signal.addEventListener("abort", () => { clearTimeout(timeout); wake(); }, {once: true});
  visibility();
  return async ms => {
    await new Promise(resolve => {
      resume = resolve;
      if (!document.hidden) timer = setTimeout(wake, ms);
    });
    if (signal.aborted) throw new Error("aborted");
  };
}

/**
 * @param {boolean | undefined} fresh
 * @param {() => void} repaint
 * @param {(signal: AbortSignal) => Promise<unknown>} refresh
 */
async function triggerAsyncCollect(fresh, repaint, refresh) {
  if (!LIVE || (BUSY && fresh === undefined)) return;
  stopAsyncCollect();
  const ctl = new AbortController(), {signal} = ctl;
  COLLECT_CTL = ctl;
  const delay = collectDelay(ctl);
  signal.addEventListener("abort", () => {
    if (COLLECT_CTL === ctl) {
      COLLECT_CTL = null; BUSY = false; repaint();
    }
  }, {once: true});
  BUSY = true; OFFLINE = null; repaint();
  const how = {signal, delay, retry: true, onWait: () => { OFFLINE = netText("poll"); repaint(); }};
  try {
    let res = await postJSON("collect?async=1" + (fresh ? "&fresh=1" : ""), {}, how);
    while (!signal.aborted) {
      const {status} = res;
      if (status === 401) throw new Error("登录已过期，请刷新重新登录");
      if (status === 403) throw new Error("无权采集，请检查账号和项目权限");
      /** @type {AsyncCollectResp | null} */
      const body = await res.json().catch(() => null);
      if (signal.aborted) return;
      if (status === 409 && body?.standby) throw new Error("已切换为备用，请到主看板采集");
      if (status === 404) throw new Error(body?.error || "项目已移除或不可见");
      if (!res.ok) throw new Error("HTTP " + status);
      if (body?.state === "error") throw new Error(body?.error || "采集出错，请稍后重试");
      if (body?.state === "done") return await refresh(signal);
      if (body?.state !== "collecting") throw new Error("无法确认采集状态，请刷新页面");
      if (OFFLINE) { OFFLINE = null; repaint(); }
      if (body?.target_run == null || !body?.generation) throw new Error("无法确认采集状态，请刷新页面");
      const query = new URLSearchParams({target_run: String(body.target_run), generation: body.generation});
      await delay(1500);
      res = await api("collect/status.json?" + query, {cache: "no-store"}, how);
    }
  } catch (e) {
    if (!signal.aborted) OFFLINE = "立即采集失败：" + (e.message || e);
  } finally {
    ctl.abort();
  }
}

/* ---------- 看板账号（#160）：ME 是看板服务发页面时填进来的“我是谁”（users.me，与 /api/me 同一份）；file:// 打开的、离线预览没填的是 null（只读）。
   canOps：平台操作（续租、关机、换人、开机、借卡、保活守护、探测、人员、共享盘归属：管理员、入口获准）；
   canWrite：项目的写操作（project 作用域，普通用户只改自己的，含本人项目优先与暂停）；canWeight：调度权重（管理员，#16、#535）。
   opsNote：管理员从公网入口来时，平台操作按钮的位置换成的那句；别的人那里什么都不出。
   会话过期、被吊销或退出了：取数据拿到 401 就回登录页（toLogin），带着当前地址与视图；嵌在工作台里的项目页带着工作台一起回 ---------- */
const canOps = () => LIVE && !!ME?.ops;
const canWrite = pid => LIVE && !!ME?.write && (!!ME.admin || !!ME.own?.includes(pid));
const canWeight = () => canWrite();
const isPoolId = id => id === "pool" || String(id || "").startsWith("pool:");
// 主机能力唯一读取入口（#690 U2）：优先直接读快照下发的 h.caps，缺省时回退到冻结默认对象
const DEFAULT_HOST_CAPS = Object.freeze({
  source: "hosts", link: "ssh", ops: Object.freeze([]), runner: "worker",
  home: Object.freeze(["shared", ""]), disk_scan: "shared", claim: false,
  lifetime: "owned", deadline: false, billing: "none", platform_ops: "none",
  tenancy: "public", keepalive: "none", pool: null,
});
/** @param {Pick<HostEntry, "caps"> | null} h */
function hostCaps(h) {
  const c = h && typeof h === "object" ? h.caps : null;
  if (c && typeof c === "object" && typeof c.source === "string" && typeof c.link === "string") return c;
  return DEFAULT_HOST_CAPS;
}
const isEphemeralHost = h => hostCaps(h).source === "ephemeral";
const isLocalDiskHost = h => hostCaps(h).home?.[0] === "local";
const isAgentHost = h => hostCaps(h).link === "agent";
const isMemberHost = h => hostCaps(h).source === "member";
// 主机能力功能元数据由 labmon/caps.py FEATURE_NEEDS 经 collect._read_pkg_js 单源注入（#690 U4）
/** @type {{k: string, label: string, desc: string}[]} */
const FEATURE_META = /*__PY:feature_meta__*/[];
const FEATURE_META_MAP = Object.fromEntries(FEATURE_META.map(x => [x.k, x]));
/** @param {Pick<HostEntry, "unsupported">} h @param {string} feature */
function hostSupports(h, feature) {
  const meta = FEATURE_META_MAP[feature] || {k: feature, label: feature, desc: ""};
  const un = h && typeof h === "object" && h.unsupported && typeof h.unsupported === "object" ? h.unsupported : null;
  if (un && Object.prototype.hasOwnProperty.call(un, feature)) {
    return {ok: false, why: String(un[feature] || `当前主机不支持「${meta.label}」`), label: meta.label, desc: meta.desc};
  }
  return {ok: true, why: "", label: meta.label, desc: meta.desc};
}
function hostFeatures(h) {
  const un = h && typeof h === "object" && h.unsupported && typeof h.unsupported === "object" ? h.unsupported : {};
  return FEATURE_META.map(m => {
    const no = Object.prototype.hasOwnProperty.call(un, m.k);
    return {key: m.k, label: m.label, desc: m.desc, ok: !no, why: no ? String(un[m.k] || `当前主机不支持「${m.label}」`) : ""};
  });
}
const DOMAIN_ID = "domain";   // 域共享清单入口（#671 B4）：不是一台主机，谁能交、能撤按项目（canWrite）判
// 共享清单（lane.shared 是认领来源：池 id 或 domain，#581、#671）在页面上的说法，顶栏、车道与任务条悬停、登记卡共用一份
const sharedWhat = src => src === DOMAIN_ID ? {name: "同盘共享清单", who: "同一共享盘上这个项目能用的几台", all: "各台合计"}
  : {name: "算力池共享清单", who: "池内各台", all: "全池"};
// 登记视图（D.regs，overview._regs）里主机 hid 上项目 pid 的那一项（唯一实现，#699）：主机与池入口每个 id 一项；域 domain 每块共享盘一项（两个项目各在一块盘上时有两项），
// 取有这个项目清单的那一项（一个项目的域只在一块盘上，pool.domain_home）。页面上按主机找登记项的都走它，不各自按 host 取第一项
const regOf = (hid, pid) => {
  const xs = (typeof D !== "undefined" && D?.regs) || [];
  return hid === DOMAIN_ID ? xs.find(x => x.host === hid && (x.queues || []).some(q => q.project === pid)) : xs.find(x => x.host === hid);
};
const canUsePool = id => ME?.pools ? ME.pools.includes(id) || (id === "pool" && ME.pools.length === 1) : !!ME?.pool_member;
const hostInMyPool = id => {
  if (!id || isPoolId(id) || id === DOMAIN_ID || typeof D === "undefined") return false;
  const h = (D?.hosts || []).find(x => x.id === id);
  if (!h?.pool_id) return false;
  const pid = String(h.pool_id);
  return canUsePool(`pool:${pid}`) || (pid === "pool" && canUsePool("pool"));
};
const canUseHost = id => LIVE && (!!ME?.admin || id === DOMAIN_ID || !!ME?.hosts?.includes(id)
  || (isPoolId(id) && canUsePool(id)) || hostInMyPool(id));   // 共有型算力池（#212、#501）：池成员能交、能撤，也能对池内物理机撤登记/撤销单机暂停
const OPS_NOTE = "请从内网入口操作，或为此管理员开启公网平台操作";
const opsNote = (cls = "sm mut") => LIVE && ME?.admin && !ME.ops ? `<span class="${cls} opsn">${OPS_NOTE}</span>` : "";
function toLogin() {
  /** @type {Window} */
  let w = window;
  try { if (window.top !== window && window.top.location.pathname) w = window.top; } catch (e) { /* 嵌在别处：只跳自己 */ }
  const p = w.location.pathname, m = /(?:^|\/)(p\/[^/]+\/)(?:index\.html)?$/.exec(p);       // 项目页在 p/<id>/ 下，登录页在看板根
  w.location.href = new URL((m ? "../../" : "") + "login?next=" + encodeURIComponent(m ? m[1] : ""), w.location.href).href + w.location.hash;
}
/* ---------- 本机存的设置（JSON；读写出错当没有）：mkStore(前缀, 存储) 给 get(k, d) / set(k, v) / del(k)。工作台 ST（labmon:），项目页 SS / LS（labmon:<标题>，分 session 与 local） ---------- */
const mkStore = (prefix, sto = localStorage) => ({
  get(k, d) { try { const v = sto.getItem(prefix + k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { sto.setItem(prefix + k, JSON.stringify(v)); } catch (e) {} },
  del(k) { try { sto.removeItem(prefix + k); } catch (e) {} },
});

/* ---------- 前端版本指纹与安全自动刷新（#559、#823，工作台、项目页、单机视图共用唯一实现）：
   - 服务端在已登录响应（含 304）统一附带 X-Labmon-UI-Version（12 位短哈希），HTML 壳通过 <meta name="labmon-ui-version"> 锁定首屏基准；
   - 轮询或任意同源 2xx/304 响应发现版本变更时：
     * 嵌在工作台同源 iframe 里的项目页优先交给 window.top.uiVerSeen(ver) 统一协调；
     * 页面空闲（无打开弹窗/抽屉/表单浮层、焦点不在 INPUT/TEXTAREA/SELECT/contentEditable、未拖动排序/时间线、无在途写操作）经带 _ui 缓存破坏参数的 location.replace 刷新；
     * 用户正在操作时不打断，记录待刷新状态并在页面顶部显示温和提示条（含「立即刷新」按钮），待弹窗关闭或失焦后自动刷新；
   - 经 mkStore("labmon:", sessionStorage) 记目标版本防反代/缓存异常引起死循环；升级成功后自动清除，并由 uiReloadCleanUrl() 静默移除地址栏中的 _ui 参数；
   - pageshow（event.persisted）bfcache 恢复时主动经 api() 发轻量 HEAD 探测核对版本，避免返回旧版。 ---------- */
const UI_VER_RE = /^[0-9a-f]{12}$/i;
const UI_STO = mkStore("labmon:", sessionStorage);
let UI_VER = (() => {
  try {
    const v = document.querySelector?.('meta[name="labmon-ui-version"]')?.getAttribute?.("content")?.trim() || "";
    return UI_VER_RE.test(v) ? v : null;
  } catch (e) { return null; }
})();
let UI_PENDING = null, UI_LOOP_STOP = false, UI_BAR = null, UI_BAR_MSG = null, UI_BAR_BTN = null, UI_BAR_TXT = "", UI_RELOADING = false, UI_CHK_T = 0, UI_POLL_T = 0;
const uiReloadStored = () => UI_STO.get("ui-reload", null);
const uiReloadStore = v => UI_STO.set("ui-reload", v || null);
if (UI_VER && uiReloadStored() === UI_VER) uiReloadStore(null);
function uiReloadCleanUrl() {
  try {
    if (!location.search || !/(?:^|[?&])_ui(?:=|&|$)/.test(location.search)) return;
    const u = new URL(location.href);
    if (!u.searchParams.has("_ui")) return;
    u.searchParams.delete("_ui");
    history.replaceState?.(history.state, "", u.pathname + u.search + u.hash);
  } catch (e) {}
}
if (LIVE) uiReloadCleanUrl();

function uiElVisible(el) {
  return !!el && !el.hidden && !el.closest?.('[hidden],[aria-hidden="true"]');
}
function uiFocusBusy() {
  const ae = /** @type {HTMLElement} */ (document.activeElement);
  if (!ae || ae === document.body || ae === document.documentElement) return false;
  if (ae.isContentEditable || ae.closest?.('[contenteditable]:not([contenteditable="false"])')) return true;
  return /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName || "");
}
function uiReloadBusy() {
  if (uiFocusBusy() || !!SORT?.on || !!BUSY || UI_WRITES > 0) return true;
  if (typeof THEME_POP !== "undefined" && !!THEME_POP) return true;
  if (typeof SWB !== "undefined") {
    for (const e of SWB.values()) if (e && (e.timer || e.post)) return true;
  }
  if (typeof TL !== "undefined" && !!TL?.d) return true;
  if (typeof POP !== "undefined" && !!POP) return true;
  if (typeof DKEY !== "undefined" && !!DKEY) return true;
  if (typeof MORE !== "undefined" && !!MORE) return true;
  if (typeof PROJ_POP !== "undefined" && !!PROJ_POP) return true;
  if (document.getElementById("drw")?.classList?.contains("on")) return true;
  try {
    for (const el of document.querySelectorAll?.('.pop, dialog[open], [role="dialog"], [aria-modal="true"], #more, #projpop') || []) {
      if (uiElVisible(el)) return true;
    }
  } catch (e) {}
  if (typeof frameWin === "function") {
    try { if (frameWin()?.uiReloadBusy?.()) return true; } catch (e) {}
  }
  return false;
}
function uiReloadBar() {
  if (!UI_PENDING) {
    if (UI_BAR) { UI_BAR.hidden = true; UI_BAR.style.display = "none"; }
    return;
  }
  const msg = UI_LOOP_STOP
    ? "页面已更新到新版本，请点击立即刷新以加载最新界面"
    : "页面已更新到新版本，关闭弹窗或结束编辑后将自动刷新";
  if (!UI_BAR) {
    UI_BAR = document.createElement("div");
    UI_BAR.id = "ui-reload-bar";
    UI_BAR.className = "ui-reload-bar";
    UI_BAR.setAttribute("role", "status");
    UI_BAR.setAttribute("aria-live", "polite");
    UI_BAR.innerHTML = `<span class="uir-msg">${msg}</span><button type="button" class="btn uir-btn" data-ui-reload="now">立即刷新</button>`;
    UI_BAR_MSG = UI_BAR.querySelector?.(".uir-msg") || null;
    UI_BAR_BTN = UI_BAR.querySelector?.("[data-ui-reload]") || null;
    UI_BAR_TXT = msg;
    UI_BAR.addEventListener("click", e => {
      const target = /** @type {Element} */ (e.target);
      if (!target?.closest?.("[data-ui-reload]")) return;
      e.preventDefault();
      e.stopPropagation();
      uiReloadDo(true);
    });
    document.body.appendChild(UI_BAR);
  } else if (UI_BAR_TXT !== msg) {
    UI_BAR_TXT = msg;
    if (UI_BAR_MSG) UI_BAR_MSG.textContent = msg;
    else UI_BAR.innerHTML = `<span class="uir-msg">${msg}</span><button type="button" class="btn uir-btn" data-ui-reload="now">立即刷新</button>`;
  }
  if (UI_BAR_BTN && !UI_RELOADING) {
    UI_BAR_BTN.disabled = false;
    UI_BAR_BTN.textContent = "立即刷新";
  }
  UI_BAR.hidden = false;
  UI_BAR.style.display = "flex";
}
function uiReloadGo(target, manual = false) {
  try {
    if (typeof location.replace === "function" && location.href && location.protocol.startsWith("http")) {
      const u = new URL(location.href);
      u.searchParams.set("_ui", manual ? `${target}-${Date.now().toString(36)}` : target);
      location.replace(u.href);
      return;
    }
  } catch (e) {}
  location.reload();
}
function uiReloadDo(manual = false) {
  const target = UI_PENDING;
  if (!target || UI_RELOADING) return false;
  if (!manual && uiReloadStored() === target) {
    UI_LOOP_STOP = true;
    uiReloadBar();
    return false;
  }
  UI_RELOADING = true;
  if (manual) {
    uiReloadStore(null);
    if (UI_BAR_BTN) {
      UI_BAR_BTN.disabled = true;
      UI_BAR_BTN.textContent = "正在刷新…";
    }
  } else uiReloadStore(target);
  if (UI_POLL_T) { clearInterval(UI_POLL_T); UI_POLL_T = 0; }
  if (UI_CHK_T) { clearTimeout(UI_CHK_T); UI_CHK_T = 0; }
  uiReloadGo(target, manual);
  return true;
}
function uiReloadTry() {
  if (!UI_PENDING || UI_LOOP_STOP) return false;
  if (uiReloadBusy()) { uiReloadBar(); return false; }
  return uiReloadDo(false);
}
function uiReloadWatch() {
  if (UI_POLL_T || !UI_PENDING || UI_LOOP_STOP) return;
  UI_POLL_T = setInterval(() => {
    if (!UI_PENDING || UI_LOOP_STOP) { clearInterval(UI_POLL_T); UI_POLL_T = 0; return; }
    uiReloadTry();
  }, 1000);
}
function uiReloadSchedule() {
  if (!UI_PENDING || UI_LOOP_STOP) return;
  clearTimeout(UI_CHK_T);
  UI_CHK_T = setTimeout(() => { UI_CHK_T = 0; uiReloadTry(); }, 80);
}
function uiVerSeen(ver) {
  if (!LIVE || !ME) return false;
  const v = String(ver || "").trim();
  if (!UI_VER_RE.test(v)) return false;
  if (!UI_VER) {
    UI_VER = v;
    if (uiReloadStored() === v) uiReloadStore(null);
    return false;
  }
  if (v === UI_VER) {
    if (UI_PENDING) {
      UI_PENDING = null;
      UI_LOOP_STOP = false;
      if (UI_POLL_T) { clearInterval(UI_POLL_T); UI_POLL_T = 0; }
      if (UI_CHK_T) { clearTimeout(UI_CHK_T); UI_CHK_T = 0; }
      uiReloadBar();
    }
    return false;
  }
  try {
    if (window.top !== window && typeof window.top?.uiVerSeen === "function") return window.top.uiVerSeen(v);
  } catch (e) {}
  UI_PENDING = v;
  if (uiReloadStored() === v) {
    UI_LOOP_STOP = true;
    uiReloadBar();
    return false;
  }
  UI_LOOP_STOP = false;
  if (!uiReloadBusy()) return uiReloadDo(false);
  uiReloadBar();
  uiReloadWatch();
  return false;
}
function checkUiVersion(r) {
  if (!r || (r.status !== 304 && (r.status < 200 || r.status >= 300))) return;
  const ver = r.headers?.get?.("X-Labmon-UI-Version") || r.headers?.get?.("x-labmon-ui-version");
  if (ver) uiVerSeen(ver);
}
function uiProbeVersion() {
  if (!LIVE || !ME) return;
  const p = location.pathname || "/", m = /(?:^|\/)(p\/[^/]+\/)(?:index\.html)?$/.exec(p);
  api((m ? "../../" : "") + "api/me", {method: "HEAD", cache: "no-store"}).catch(() => {});
}
if (LIVE && ME) {
  if (typeof fetch === "function") {
    const fetch0 = fetch;
    window.fetch = async (...a) => { const r = await fetch0(...a); if (r.status === 401) toLogin(); else checkUiVersion(r); return r; };
  }
  document.addEventListener("click", e => {
    if (/** @type {Element} */ (e.target)?.closest?.("[data-ui-reload]")) { e.preventDefault(); e.stopPropagation(); uiReloadDo(true); return; }
    if (UI_PENDING) uiReloadSchedule();
  });
  for (const ev of ["focusout", "keydown", "pointerup"]) document.addEventListener(ev, () => { if (UI_PENDING) uiReloadSchedule(); });
  window.addEventListener("hashchange", () => { if (UI_PENDING) uiReloadSchedule(); });
  window.addEventListener("pageshow", e => { if (e?.persisted) uiProbeVersion(); });
}

/* ---------- 悬停提示（两个页面同一套外壳）：#tip 元素、显示与收起、鼠标与触屏的绑定；页面只在 tipBind 里给自己的悬停（曲线十字线、嵌着的另一页） ---------- */
const TIP = document.getElementById("tip") || document.body.appendChild(Object.assign(document.createElement("div"), {id: "tip"}));
const TIPS = {el: null, t: 0, hover: null, hide: null, avoid: null, txt: null, w: 0, h: 0, raf: 0, ev: null, pin: false};     // el：正显示提示的元素（重画后它不在页面上了就收起）；t：flashTip 的定时器；avoid：避让矩形回调；txt/w/h：同文本宽高缓存防 60Hz 布局抖动（#519）；pin：触屏固定可滚动态（#733）
// 本页视口里真正看得见的竖向范围 [上, 下]（本页视口坐标）：窄屏项目页的 iframe 跟内容一样高（#660），它的视口就是整页内容，按外层窗口里露出来的那段算。
// 悬停提示往哪放、时间线拖着时画哪一段都按它
function viewBand() {
  const h = window.innerHeight || document.documentElement?.clientHeight || 0;
  try {
    const f = window.frameElement;
    if (f && parent !== window) { const r = f.getBoundingClientRect(); return [Math.max(0, -r.top), Math.max(0, Math.min(h, parent.innerHeight - r.top))]; }
  } catch (e) {}
  return [0, h];
}
function placeTip(e, text, {pin = false} = {}) {
  const isPin = !!pin, [vt, vh] = isPin ? visualViewBand() : viewBand();
  const bandH = vh > vt ? vh - vt - 16 : 0;
  TIP.style.maxHeight = bandH > 0 ? Math.min(Math.max(120, Math.round(bandH * 0.85)), 560) + "px" : "";
  const same = TIP.style.display === "block" && TIPS.txt === text && TIPS.pin === isPin && TIPS.w > 0 && TIPS.h > 0;
  if (!same) {
    TIP.textContent = text; TIP.style.display = "block";
    TIP.classList.toggle("pin", isPin);
    TIP.scrollTop = 0;
    TIPS.txt = text; TIPS.pin = isPin; TIPS.w = TIP.offsetWidth; TIPS.h = TIP.offsetHeight;
  }
  const w = TIPS.w, hgt = TIPS.h, vw = innerWidth, pad = 4, dx = 12, dy = 14;
  const cx = x => Math.max(pad, Math.min(Math.max(pad, vw - w - pad), x));
  const cy = y => Math.max(vt + pad, Math.min(Math.max(vt + pad, vh - hgt - pad), y));
  const av = isPin ? null : TIPS.avoid?.(e, TIPS.el);
  if (!av?.length) {
    TIP.style.left = cx(e.clientX + dx) + "px";
    TIP.style.top = cy(e.clientY + dy + hgt > vh - pad && e.clientY - hgt - 10 >= vt + pad ? e.clientY - hgt - 10 : e.clientY + dy) + "px";
    return;
  }
  const cands = [
    [e.clientX + dx, e.clientY + dy],
    [e.clientX + dx, e.clientY - hgt - dy],
    [e.clientX - w - dx, e.clientY - hgt - dy],
    [e.clientX - w - dx, e.clientY + dy],
  ];
  let best = null, bestS = Infinity;
  for (let i = 0; i < cands.length; i++) {
    const [rx, ry] = cands[i], x = cx(rx), y = cy(ry);
    const ov = Math.max(0, pad - rx) + Math.max(0, rx + w - (vw - pad)) + Math.max(0, vt + pad - ry) + Math.max(0, ry + hgt - (vh - pad));
    let hit = 0;
    for (const b of av) {
      const ox = Math.max(0, Math.min(x + w, b.x1) - Math.max(x, b.x0));
      const oy = Math.max(0, Math.min(y + hgt, b.y1) - Math.max(y, b.y0));
      if (ox && oy) hit += ox * oy * (b.w || 1);
    }
    const cur = e.clientX >= x - 2 && e.clientX <= x + w + 2 && e.clientY >= y - 2 && e.clientY <= y + hgt + 2 ? 1e6 : 0;
    const sc = hit + cur + (ov > 0 ? 500 + ov * 20 : 0) + i * 0.01;
    if (sc < bestS) { bestS = sc; best = [x, y]; }
  }
  TIP.style.left = best[0] + "px";
  TIP.style.top = best[1] + "px";
}
// showTip 显示（el 记下是谁的）；pinTip 固定可滚动（触屏点 [data-tip]，不自动关，#733）；flashTip 短闪 3 秒（不在内网等即时提示）；hideTip 收起，再做页面自己的收尾（o.hide）
function showTip(e, text, el = null, opt) { TIPS.el = el; placeTip(e, text, opt); }
function pinTip(e, text, el = null) { clearTimeout(TIPS.t); TIPS.t = 0; showTip(e, text, el, {pin: true}); }
function flashTip(e, text, el = null) { clearTimeout(TIPS.t); showTip(e, text, el); TIPS.t = setTimeout(hideTip, 3000); }
function hideTip() {
  clearTimeout(TIPS.t); TIPS.t = 0;
  if (TIPS.raf) { if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(TIPS.raf); TIPS.raf = 0; }
  TIPS.ev = null; TIPS.txt = null; TIPS.w = 0; TIPS.h = 0; TIPS.pin = false;
  TIP.classList.remove("pin"); TIP.style.maxHeight = ""; TIP.scrollTop = 0;
  if (TIP.style.display === "none") return;
  TIP.style.display = "none"; TIPS.el = null;
  TIPS.hide?.();
}
const tipCheck = () => { if (TIPS.el && !TIPS.el.isConnected) hideTip(); };     // 重画后调：悬停着的元素没了就收起
// 每页绑一次。o.hover(e)：页面自己的悬停，返回 [文字, 元素] 就显示它，返回空再按 [data-tip] 找；o.hide()：收起时的收尾；o.avoid(e, el)：可选避让矩形列表
// 收起的时机：移出窗口（relatedTarget 为空）或进了嵌入的 iframe、窗口失焦、切走标签页、滚动（快速移到另一块屏幕时浏览器偶尔不发 mouseout）、按 Esc；
// 触屏没有悬停：忽略兼容 mousemove；点非按钮/链接/KPI 卡片的 [data-tip] 固定显示可滚动不自动消失，点 #tip 外区域或再点原元素关闭（#733）
function tipBind(o = {}) {
  TIPS.hover = o.hover || null; TIPS.hide = o.hide || null; TIPS.avoid = o.avoid || null;
  const mq = typeof matchMedia === "function" ? matchMedia("(hover: none)") : null;
  let noHover = !!mq?.matches;
  mq?.addEventListener?.("change", e => { noHover = e.matches; });
  const flushMove = () => {
    TIPS.raf = 0;
    const e = TIPS.ev; TIPS.ev = null;
    if (!e || noHover || TIPS.pin) return;
    const r = TIPS.hover?.(e);
    if (r) return showTip(e, r[0], r[1]);
    const t = e.target.closest?.("[data-tip]");
    if (t && t.closest?.('[data-popmenu][aria-expanded="true"], [data-pop][aria-expanded="true"], button[aria-haspopup="menu"][aria-expanded="true"], button[aria-haspopup="dialog"][aria-expanded="true"]')) return hideTip();
    t ? showTip(e, t.dataset.tip, t) : hideTip();
  };
  document.addEventListener("mousemove", e => {
    if (noHover || TIPS.pin) return;
    TIPS.ev = e;
    if (!TIPS.raf) TIPS.raf = requestAnimationFrame(flushMove);
  });
  document.addEventListener("mouseout", e => { if (!TIPS.pin && (!e.relatedTarget || /** @type {Element} */ (e.relatedTarget).tagName === "IFRAME")) hideTip(); });
  document.documentElement.addEventListener("mouseleave", () => { if (!TIPS.pin) hideTip(); });
  window.addEventListener("blur", hideTip);
  document.addEventListener("visibilitychange", hideTip);
  document.addEventListener("scroll", e => { if (TIPS.pin && (e.target === TIP || TIP.contains?.(/** @type {Node} */ (e.target)))) return; hideTip(); }, true);
  document.addEventListener("keydown", e => { if (e.key === "Escape" && TIP.style.display === "block") hideTip(); });
  document.addEventListener("click", e => {
    if (TIPS.pin && (e.target === TIP || TIP.contains?.(/** @type {Node} */ (e.target)))) return;
    const target = /** @type {Element} */ (e.target);
    if (!(noHover || (typeof matchMedia === "function" && matchMedia("(hover: none)").matches))) {
      if (TIPS.pin || target.closest?.("[data-popmenu], [data-fop], [data-drw], [data-help], button, a")) hideTip();
      return;
    }
    if (target.closest?.("[data-kpi], button, a")) return hideTip();
    const hr = TIPS.hover?.(e);
    if (hr && hr[0]) return pinTip(e, hr[0], hr[1]);
    const t = /** @type {HTMLElement} */ (target.closest?.("[data-tip]"));
    if (!t) return hideTip();
    if (TIPS.pin && TIPS.el === t) return hideTip();
    pinTip(e, t.dataset.tip, t);
  });
}

/* ---------- 时刻与时长的文字（两个页面只有这一套）：时刻一律是 epoch 秒，空值给“—”；页面不解析时刻字符串 ---------- */
const tsMD = t => { if (!t) return "—"; const d = new Date(t * 1000); return `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };            // 月-日
const tsHM = t => { if (!t) return "—"; const d = new Date(t * 1000); return `${pad(d.getHours())}:${pad(d.getMinutes())}`; };             // 时:分
const ts = t => t ? `${tsMD(t)} ${tsHM(t)}` : "—";                                                                                        // 月-日 时:分
const tsNear = t => t ? (new Date(t * 1000).toDateString() === new Date().toDateString() ? tsHM(t) : ts(t)) : "—";                         // 今天的只写时:分
// 时长（秒）：1 分钟内写秒，90 分钟内写分钟，两天内写小时，再长写天
const dur = s => s == null || isNaN(s) ? "—" : s < 60 ? `${Math.max(0, Math.round(s))} 秒` : s < 5400 ? `${Math.round(s / 60)} 分钟` : s < 48 * 3600 ? `${(s / 3600).toFixed(1)} 小时` : `${(s / 86400).toFixed(1)} 天`;

/* ---------- 借用（borrow.py）：主机的 borrow 由 borrow.check 算好（holder、until、for、cutoff、why、returning、back、tight、overdue、swap、keep、other） ---------- */
// 给对方留的量（borrow.reserve_for：按对方近 7 天轻用时的用量推荐；借用中被挤到会调高）
// hold 为假：借来时对方空着，不预先留，对方回来用时才按它判断超出；away：对方说好不用到几点，那以前不留（与 borrow.keep_text 同一句话）
// short：借用抽屉里一行的短式（行名已写“给对方留”或“说好不用”）
// 严格有限数字解析（唯一实现，#889 PR3 / #920 / #908）：仅认 number 与非空白 string，拦截 null / "" / boolean / 数组对象穿透陷阱
const finiteNum = v => ((typeof v === "number" || (typeof v === "string" && v.trim() !== "")) && Number.isFinite(Number(v))) ? Number(v) : null;
// 安全时间戳格式化（唯一实现，#908）：过滤非正数与超 Date 范围越界值（如 1e15），绝不泄露 NaN-NaN
const safeTs = v => { const n = finiteNum(v); if (n == null || n <= 0) return ""; return Number.isFinite(new Date(n * 1000).getTime()) ? ts(n) : ""; };
const keepText = (k, short, ngpus = 1) => {
  const multi = Number.isInteger(ngpus) && ngpus > 1;
  const vPer = finiteNum(k.vram);
  const vTot = multi && vPer != null ? +((vPer * ngpus).toFixed(1)) : null;
  const body = k.away
    ? (short ? `${tsNear(k.away)} 前不用，不给对方留余量`
      : `对方说好 ${tsNear(k.away)} 前不用：不给对方留余量，对方此刻占着的照算、空着的都能用；对方有了新的 GPU 进程、或内核杀了 labmon 之外的进程，就当对方回来了，恢复按预留借卡`)
    : k.hold !== false
    ? (multi
      ? `${short ? "" : "给对方留"}每卡显存 ${k.vram} GiB（0 号卡与对方在用卡预留，至多 ${ngpus} 卡共 ${vTot ?? "?"} GiB）、整机内存 ${k.ram} GiB、CPU ${k.cpu} 核`
      : `${short ? "" : "给对方留"}显存 ${k.vram} GiB、内存 ${k.ram} GiB、CPU ${k.cpu} 核`)
    : (multi
      ? `借来时对方空着，不预先留；对方回来用时，有这人 GPU 进程的卡（每卡口径）、整机内存超过 ${k.ram} GiB、CPU 超过 ${k.cpu} 核就不放新任务`
      : `借来时对方空着，不预先留；对方回来用时，有这人 GPU 进程的卡、内存超过 ${k.ram} GiB、CPU 超过 ${k.cpu} 核就不放新任务`);
  return body + (k.bump > 1 ? `（被挤到后 ×${k.bump}）` : "");
};
// 借用现在怎样的一句话（看板的卡片、抽屉、主机页，项目页的顶栏与资源组都取它）。now：页面上的“现在”；ngpus：多卡时标清每卡预留与合计
function borrowText(b, now, ngpus = 1) {
  const who = b.holder || "原使用人", cut = b.cutoff ? `${tsNear(b.cutoff)} 前跑得完的任务才放行（${b.why}），` : "没约定时间，";
  const fg = (b.back?.length ? `；${who} 用得比预留多（${b.back.slice(0, 2).join("；")}），这部分不再放新任务` : "")
    + (b.tight ? `；快撞上限（${b.tight}），正在跑的照常跑完，要停和 ${who} 商量后点「现在停」` : "");
  if (b.swap) return (b.cutoff && now >= b.cutoff ? `到了约定时间：不再放新任务，跑完后在组内页「换人」换回给 ${who}` : `换给自己借来的，${cut}到时换回给 ${who}`) + fg;
  if (b.returning) return `要还给 ${who}：不再放新任务，${b.overdue ? "过了约定时间，" : ""}正在跑的跑完就还，还完开保活` + fg;
  return `借 ${who} 的，${cut}到点不停正在跑的，跑完自动还` + (b.for ? `；只给 ${b.for.join("、")} 用` : "") + (b.keep ? `；${keepText(b.keep, false, ngpus)}` : "") + fg;
}
// 共有算力池 SVG 紧凑角标（仅用于项目页时间线左栏 SVG 行名；HTML 主机徽章统一走 hostTags）
const POOL_BADGE_TEXT = "池", POOL_BADGE_W = 16;
const poolBadgeTip = h => !h?.pool_label ? "" : `所属共有算力池：${h.pool_label}`
  + (h.pool_exclusive != null ? `（${h.pool_exclusive ? "独占，请经池入口提交" : "开放，允许直投单台"}）` : "");
function poolBadgeSvg(h, svg) {
  if (!h?.pool_label || !svg) return "";
  const t = tip(poolBadgeTip(h));
  const w = POOL_BADGE_W, hh = 14, x = +svg.x.toFixed(1), y = +(svg.y - hh / 2).toFixed(1);
  return `<g class="pbadge-svg" ${t}><rect x="${x}" y="${y}" width="${w}" height="${hh}" rx="3.5" fill="var(--accent)" fill-opacity=".14" stroke="var(--accent)" stroke-opacity=".3" stroke-width=".75"/><text x="${+(x + w / 2).toFixed(1)}" y="${+(svg.y + 3.5).toFixed(1)}" text-anchor="middle" style="font-size:9.5px;font-weight:600;fill:var(--accent)">${POOL_BADGE_TEXT}</text></g>`;
}
// 主机展示标签唯一实现（#690 U3a / Q11）：只渲染服务端 h.tags（至多 4 个，固定顺序：归属 → 期限 → 盘 → 连通 → 系统）；
// 借用态叠加 borrowText 悬停与对方在用/超期标红（S1）；离线旧快照缺 h.tags 时按 hostCaps(h) 兜底
function _fallbackHostTags(h) {
  const c = hostCaps(h), out = [];
  if (c.pool || h?.pool_label) {
    const pl = String(h?.pool_label || c.pool || "").trim();
    out.push({k: "tenancy", text: `池·${pl}`, tip: poolBadgeTip(h) || `共有算力池「${pl}」成员`});
  } else if (c.tenancy === "borrowed" || h?.borrow) {
    const who = String(h?.borrow?.holder || "").trim();
    out.push({k: "tenancy", text: who ? `借自 ${who}` : "借来", tip: who ? `借用 ${who} 的组内服务器` : "借用的组内服务器"});
  } else if (c.source === "member" || c.tenancy === "personal") {
    out.push({k: "tenancy", text: "个人", tip: c.source === "member" ? "组员本人自动接入的服务器，仅运行本人项目" : "个人私有主机，仅机主本人可见与使用"});
  } else if (c.tenancy === "owner_shared") {
    out.push({k: "tenancy", text: "个人·共享", tip: "机主共享给指定成员的个人主机，机主任务优先"});
  } else if (c.tenancy === "ephemeral") {
    out.push({k: "tenancy", text: "临时实例", tip: "个人付费临时实例，不计入组内公平份额"});
  }
  if (c.lifetime === "ttl" || c.billing === "hourly") {
    out.push({k: "lifetime", text: "限时计费", tip: "按时计费且有运行时长上限（如 24 小时）"});
  } else if (c.platform_ops === "remind") {
    out.push({k: "lifetime", text: c.deadline ? "外租限时" : "外租", tip: "外平台租用主机，看板仅做租期提醒"});
  } else if (c.deadline) {
    out.push({k: "lifetime", text: "限时归还", tip: "有借用约定或到期截止"});
  }
  if (c.home?.[0] === "ephemeral") out.push({k: "disk", text: "临时盘", tip: "实例结束即清空本地盘"});
  else if (c.home?.[0] === "local") out.push({k: "disk", text: "本机盘", tip: "独立工作盘，仅留在本机"});
  if (c.link === "agent") out.push({k: "link", text: "客户端直连", tip: "经本机客户端主动连接看板，无需开放 SSH 端口"});
  else if (c.link === "push") out.push({k: "link", text: "主动上报", tip: "实例定期主动向看板上报状态"});
  return out.slice(0, 4);
}
function hostTagList(h, {max = 4, only = null, exclude = null} = {}) {
  if (!h || typeof h !== "object") return [];
  const raw = Array.isArray(h.tags) ? h.tags : _fallbackHostTags(h);
  let xs = raw.filter(t => t && typeof t.text === "string" && t.text);
  if (only) { const set = new Set(only); xs = xs.filter(t => set.has(t.k)); }
  if (exclude) { const set = new Set(exclude); xs = xs.filter(t => !set.has(t.k)); }
  return xs.slice(0, max);
}
// 借用标签文案、配色与悬停的唯一计算（#690 U3a / #723）：供 hostTags 常规态、平台卡详版（borrowDetail）与机主借出态（borrowSelf）共用
function _borrowTagSpec(b, now, {borrowDetail = false, borrowSelf = false, borrowPrefix = "借用中", ngpus = 1} = {}) {
  if (!b) return null;
  if (borrowSelf) {
    const by = b.by ? `借给 ${b.by}` : "已借出", til = b.until ? ` · 到 ${tsNear(b.until)}` : "";
    return {
      text: b.returning ? `${by} · 跑完就还` : by + til,
      cls: "b-warn",
      tip: `${by}（${ts(b.since)} 起）${b.until ? `，约定 ${tsNear(b.until)} 还` : ""}${b.returning ? "，跑完就还" : ""}`,
    };
  }
  const due = b.returning || (b.cutoff && now >= b.cutoff), bad = !!(b.back?.length || b.overdue);
  if (borrowDetail) {
    const bt = b.back?.length ? `${b.holder} 在用`
      : b.overdue ? "过了约定时间"
      : due ? (b.swap ? "到了约定时间" : "跑完就还")
      : b.cutoff ? `到 ${tsNear(b.cutoff)}` : "没约定时间";
    return {
      text: `${borrowPrefix} · ${bt}${b.for ? " · " + b.for.join("、") : ""}`,
      cls: bad ? "b-bad" : "b-warn",
      tip: borrowText(b, now, ngpus),
    };
  }
  return {cls: bad ? "b-bad" : "b-warn", tip: borrowText(b, now, ngpus)};
}
function hostTags(h, opts = {}) {
  const xs = hostTagList(h, opts);
  if (!xs.length) return "";
  const c = hostCaps(h), now = opts.now ?? (typeof D !== "undefined" && D?.generated != null ? D.generated : Date.now() / 1000);
  const compact = opts.compact ? " tag-sm" : "";
  return xs.map(t => {
    let cls = "b-mute", txt = t.text, tp = t.tip || "";
    if (t.k === "tenancy") {
      if (c.pool || h?.pool_label) {
        cls = "b-pool";
        if (h?.pool_label) tp = poolBadgeTip(h);
      } else if (c.tenancy === "borrowed" || h?.borrow) {
        const ng = (h?.status?.info?.gpus || h?.gpus || []).length || 1;
        const bs = _borrowTagSpec(h?.borrow, now, {...opts, ngpus: opts.ngpus ?? ng});
        cls = bs ? bs.cls : "b-warn";
        if (bs?.text) txt = bs.text;
        if (bs?.tip) tp = bs.tip;
      } else if (c.tenancy === "ephemeral") {
        cls = "b-acc";
      } else if (c.tenancy === "personal" || c.source === "member") {
        cls = "b-ok";
      } else if (c.tenancy === "owner_shared") {
        cls = "b-info";
      }
    } else if (t.k === "lifetime") {
      cls = (c.deadline || c.lifetime === "ttl" || c.billing === "hourly") ? "b-warn" : "b-mute";
    }
    return `<span class="badge ${cls}${compact}" data-tag-k="${esc(t.k || "")}"${tp ? " " + tip(tp) : ""}>${esc(txt)}</span>`;
  }).join(" ");
}
// 项目暂时没实验（快照的 no_work_since，collect 算）：两个页面同一个标记、同一句说明
const NO_WORK = "暂时没实验";
const noWorkTip = since => `${ts(since)} 起清单里没有待办，worker 上也没有本项目的任务：不占卡，往清单里加任务就接着跑。这时本项目不报主机的事（连不上、磁盘余量、空闲关机风险）`;
const noWorkBadge = since => since ? `<span class="badge b-mute" ${tip(noWorkTip(since))}>${NO_WORK}</span>` : "";
// 项目曾挂过 labmon wait 但此刻未挂（快照的 wait_gone_since，collect 算）：正常跑无异常时温和灰标，不标红、不计入告警数（#1146）
const WAIT_GONE_LABEL = "未挂会话";
const waitGoneTip = since => `当前未挂 labmon wait（上次监听 ${ts(since)}）；实验正常跑时不报警，若跑完或出异常会立即推送提醒`;
const waitGoneBadge = (since, suppress = false) => since && !suppress ? `<span class="badge b-mute" ${tip(waitGoneTip(since))}>${WAIT_GONE_LABEL}</span>` : "";
// GPU 利用率（#51）：页面上的利用率文字只从 utilText 出（项目页、工作台、组内页共用）。b 是一张卡的「吃满程度」，或 utilAvg 合起来的几张卡：
// worker 每 10 秒一个样本，只有保活时按 0 算（保活只是占着卡），{now 此刻, m10 近 10 分钟, h1 近 1 小时, cov 1 小时窗口实际覆盖的秒数（worker 刚起时不满）,
// d1 近 24 小时（看板从主机曲线汇的，overview.gpu_busy）, d1cov, ka 此刻只有保活时保活顶出来的原值, how 换掉悬停里的口径说明（组内探针的样本）}；大字取近 10 分钟（#665）。
// 没有 worker 的数据时 b 为空，raw 是探针此刻的值（不到 1 秒的瞬时值，含保活）。返回 {v 大字的数, big 大字, span 大字是多久的平均, ka 只有保活的那句（地方小时只写它）, sub 小字, tip 悬停}
const UTIL_HOW = "保活按 0 算：worker 每 10 秒采一次各卡的利用率，卡上只有保活时记 0（保活只是占着卡）。nvidia-smi 的利用率是有核函数在跑的时间占比";
const pctText = v => v == null ? "—" : Math.round(v) + "%";
// 几张卡合起来（bs 各卡的吃满程度，raws 各卡探针此刻的值）：没有 worker 数据的卡按探针此刻值逐卡补进平均，nprobe 记几张（#54 审查）；
// 近 10 分钟、1 小时有 worker 卡缺（样本不够）就不写那一档，24 小时同样；覆盖时长取有 worker 数据的卡里最短的
function utilAvg(bs, raws = []) {
  const cs = (bs || []).map((b, i) => b?.now != null ? b : raws[i] != null ? {now: raws[i], probe: true} : null).filter(Boolean);
  if (!cs.length) return null;
  const mean = v => v.reduce((a, x) => a + x, 0) / v.length, wk = cs.filter(c => !c.probe), nprobe = cs.length - wk.length;
  if (!wk.length) return {now: mean(cs.map(c => c.now)), probe: true};
  const m = k => wk.some(c => c[k] == null) ? null : mean(cs.map(c => c.probe ? c.now : c[k]));
  const nka = wk.filter(c => c.ka != null).length;
  return {now: mean(cs.map(c => c.now)), m10: m("m10"), h1: m("h1"), d1: nprobe || wk.some(c => c.d1 == null) ? null : mean(wk.map(c => c.d1)),
          cov: Math.min(...wk.map(c => c.cov || 0)), d1cov: Math.min(...wk.map(c => c.d1cov || 0)),
          ka: nka === cs.length ? mean(wk.map(c => c.ka)) : null, nka: nka < cs.length ? nka : 0, nprobe, how: wk[0].how};
}
function utilText(b, raw = null) {
  if (b?.probe) raw = b.now;
  if (b?.now == null || b.probe) return raw == null ? {v: null, big: "—", span: "", ka: "", sub: "", tip: "没有利用率数据"}
    : {v: raw, big: pctText(raw), span: "此刻", ka: "", sub: "", tip: `实时读数 ${pctText(raw)}：不到 1 秒的瞬时采集，含保活（worker 没在写状态，没有平均值）`};
  // 大字是近 10 分钟（#665：1 小时跟不上任务起停）；10 分钟样本不够时退回 1 小时，再没有写此刻。近 1 小时只进悬停，且 worker 起满 10 分钟才写（不满时与大字是同一段）
  const h1Span = b.cov >= 3300 ? "近 1 小时" : `近 ${dur(b.cov)}`;
  const v = b.m10 ?? b.h1 ?? b.now;
  const span = b.m10 != null ? (b.cov >= 570 ? "近 10 分钟" : `近 ${dur(b.cov)}`) : b.h1 != null ? h1Span : "此刻";
  const ka = b.ka != null ? `只有保活（顶到 ${pctText(b.ka)}）` : b.nka ? `${b.nka} 张卡只有保活` : "";
  const d1 = b.d1 != null ? `${b.d1cov >= 82800 ? "24 小时" : dur(b.d1cov)} ${pctText(b.d1)}` : "";
  return {v, big: pctText(v), span, ka, sub: [span !== "此刻" ? `此刻 ${pctText(b.now)}` : "", d1, ka].filter(Boolean).join(" · "),
          tip: [`${span === "此刻" ? "此刻" : span + "平均"} ${pctText(v)}`, span !== "此刻" ? `此刻 ${pctText(b.now)}` : "", b.m10 != null && b.h1 != null && b.cov >= 570 ? `${h1Span} ${pctText(b.h1)}` : "",
                d1 ? "近 " + d1 : "", ka, b.nprobe ? `其中 ${b.nprobe} 张卡没有 worker 数据，按实时读数计入（不到 1 秒的瞬时采集，含保活）` : "", b.how || UTIL_HOW].filter(Boolean).join("\n")};
}
// 项目自己的平均利用率（collect.gpu_mine）：近 24 小时本项目的任务平均把所用的卡用到多少，按窗口内卡秒加权
const utilMine = m => m ? {big: pctText(m.util), sub: `本项目近 24 小时 ${pctText(m.util)}`,
  tip: `本项目近 24 小时 ${m.n} 个任务、${(m.card_s / 3600).toFixed(1)} 卡·时，平均把所用的卡用到 ${pctText(m.util)}（各任务运行期间所用卡的平均利用率，按窗口内分摊卡秒加权；同卡有别的任务时是整卡合计）`} : null;
// 一台主机第 i 张卡的吃满程度（主机项的 busy：工作台 overview.gpu_busy 算好，项目快照照搬）
const gpuBusy = (h, i) => (h?.busy || []).find(b => b.i === i) || null;
// 告警给谁看（#142）：每条带 to（项目告警由 collect.alert 定，工作台主机告警由 alertsOf 定）：user 要用户处理、agent 只给实验会话、both 两边都要。
// forUser 给用户的文字（显眼列、算告警数；page 是 both 给用户的那份，没有就是 msg），与 collect.user_alerts 同一口径；forAgent 只给实验会话的
const forUser = al => al.filter(a => a.to !== "agent").map(a => a.page ?? a.msg);
const forAgent = al => al.filter(a => a.to === "agent").map(a => a.msg);
// 告警栏：给用户的进红框；只给实验会话的收进紧跟着的一行「给实验会话的提示」，默认折叠（open 由页面记在本机设置里，details.agal 开合时存）
/**
 * @param {any[]} al
 * @param {boolean} [open]
 * @param {{itemSuffix?: (a: any) => string}} [opts]
 */
function alertBox(al, open = false, opts = {}) {
  const list = Array.isArray(al) ? al : [];
  const u = list.filter(a => a.to !== "agent"), g = list.filter(a => a.to === "agent");
  const suf = typeof opts?.itemSuffix === "function" ? opts.itemSuffix : null;
  const tail = a => {
    const x = suf ? suf(a) : "";
    return x ? ` ${x}` : "";
  };
  return (u.length ? `<div class="alerts">${u.map(a => `<div>⚠ ${esc(a.page ?? a.msg)}${tail(a)}</div>`).join("")}</div>` : "")
    + (g.length ? `<details class="agal sm mut" style="margin:-4px 0 10px;overflow-wrap:anywhere" ${open ? "open" : ""}><summary style="cursor:pointer;padding:2px 0;width:max-content;max-width:100%" `
      + `${tip("实验会话经 labmon wait 收到、自己处理的事（重跑失败的任务、补依赖、挪清单等），不算告警数")}>给实验会话的提示 ${g.length} 条</summary>`
      + `${g.map(a => `<div style="padding:2px 0 2px 14px">· ${esc(a.msg)}${tail(a)}</div>`).join("")}</details>` : "");
}
// 主机的名字只有三种写法：短名 hostShort（表格的主机列、小图与时间线的行名、车道名、KPI 的注、项目页顶栏（top:true 去 h.label 末尾括号备注）；直接借来的叫「借 EVA」，其余用 id）；
// 全名 h.label（主机清单里写的，借来的是「节点（借 EVA）」：告警、标题、悬停里的整句话）；组内服务器 fName「使用人（id）」（overview.html）
// pool：项目快照里的算力池；临时实例（source==="ephemeral"）；top:true 供项目页顶栏缩短单机宽度（#473）
const hostShort = (h, {top = false} = {}) => h.pool || h.eph_spec ? h.label || "算力池"
  : h.borrow && !h.borrow.swap ? `借 ${h.borrow.holder}`
  : isEphemeralHost(h) ? (top ? ((h.label || h.id || "").replace(/\s*[（(][^）)]*[）)]\s*$/, "").trim() || h.id) : `临时 ${h.id}`)
  : top ? ((h.label || h.id || "").replace(/\s*[（(][^）)]*[）)]\s*$/, "").trim() || h.id) : h.id;
// 临时实例的规格（唯一入口，#677、#674）：抢卡随机分配、关掉的开不回来，分组与历史按规格不按实例名。
// 规格名只在后端 ephemeral.spec_of / rec_spec 生成（主机条目、刚结束记录与项目快照都带 spec），这里只读；没带 spec 的旧快照退回 accel
const ephemeralSpec = h => String(h?.spec || h?.accel || "未知规格");
// 临时实例已关闭（离线或已释放，#674）：项目页时间线上不再单占一行，历史任务按 ephemeralSpec 归组（工作台的 hosts 里已经只有在线的，#677）
const ephemeralClosed = h => !!(isEphemeralHost(h) && !(h.worker_up ?? h.ok));
// 临时主机阶段元数据与唯一判定（两页共用，#576、#786）：provisioning/staging/running/postprocess/grace
const EPHEMERAL_PHASES = {
  provisioning: {label: "抢卡中", badgeCls: "b-warn", tip: "临时主机正在抢卡/分配实例，暂停 noprogress 告警与 ETA 推演"},
  staging:      {label: "准备中", badgeCls: "b-warn", tip: "临时主机正在拉取数据/权重或安装依赖，暂停 noprogress 告警与 ETA 推演"},
  running:      {label: "运行中", badgeCls: "b-ok",   tip: "临时主机正式运行中，按进度推演 ETA 与判定停滞"},
  postprocess:  {label: "收尾中", badgeCls: "b-info", tip: "任务显式声明进入 CPU 收尾阶段（如核验/打包），20 分钟内豁免 gpu_idle 并暂停 noprogress 与 ETA 推演；超时后恢复 gpu_idle 告警"},
  grace:        {label: "保修中", badgeCls: "b-warn", tip: "临时主机处于失败热停保修期，暂停 noprogress 告警与 ETA 推演"},
};
function ephemeralPhase(obj) {
  const raw = obj?.phase;
  if (!raw || typeof raw !== "string") return null;
  const k = raw.trim().toLowerCase();
  const meta = EPHEMERAL_PHASES[k];
  return meta ? {key: k, ...meta} : null;
}
function ephemeralPhaseBadge(obj) {
  const ph = ephemeralPhase(obj);
  if (!ph || ph.key === "running") return "";
  return `<span class="badge ${ph.badgeCls}" ${tip(ph.tip)}>${esc(ph.label)}</span>`;
}
// 临时主机失败热停保修状态（两页共用，#570）：仅在线且带有效 grace_until 时生效，复用 dur() 与 ts()
function ephemeralGrace(h, now) {
  if (!isEphemeralHost(h)) return null;
  const up = !!(h?.worker_up ?? h?.ok);
  if (!up || h?.released) return null;
  if (h?.grace_until == null || !Number.isFinite(Number(h.grace_until))) return null;
  const until = Number(h.grace_until);
  const ref = now != null ? Number(now) : (typeof D !== "undefined" && D?.generated != null ? Number(D.generated) : Date.now() / 1000);
  const rem = Math.max(0, until - ref);
  const text = rem > 0 ? `失败保修中（剩余 ${dur(rem)}，可点停止实例提前止损）` : "失败保修即将到期（可点停止实例提前止损）";
  const short = rem > 0 ? `失败保修 剩 ${dur(rem)}` : "失败保修到期";
  return {until, rem, text, short};
}
// 临时主机同 host_id 多任务交棒待命状态（两页共用，#578）：仅在线、未释放、非保修态且带有效 handover_until 时生效
function ephemeralHandover(h, now) {
  if (!isEphemeralHost(h)) return null;
  const up = !!(h?.worker_up ?? h?.ok);
  if (!up || h?.released || ephemeralGrace(h, now)) return null;
  if (h?.handover_until == null || !Number.isFinite(Number(h.handover_until))) return null;
  const until = Number(h.handover_until);
  const ref = now != null ? Number(now) : (typeof D !== "undefined" && D?.generated != null ? Number(D.generated) : Date.now() / 1000);
  const rem = Math.max(0, until - ref);
  const text = rem > 0 ? `交棒待命中（剩余 ${dur(rem)}，等待下一条任务接入）` : "交棒等待即将超时";
  const short = rem > 0 ? `待交棒 ${dur(rem)}` : "交棒超时";
  return {until, rem, text, short};
}
// 在途平台操作状态唯一判定与渲染（两页共用，#562）：主机处于平台操作且暂时连不上时，用温和琥珀色徽标替代红色掉线报错
function hostOpLabel(h) {
  if (!h) return "";
  if (h.op_label) return String(h.op_label);
  if (h.health?.state === "renew") return String(h.health.why || "维护中");
  return "";
}
const hostOpTip = h => {
  const lbl = hostOpLabel(h);
  return lbl ? `${lbl}：平台操作期间暂时连不上是预期的，完成后自动恢复` : "";
};
function hostOpBadge(h) {
  const lbl = hostOpLabel(h);
  return lbl ? `<span class="badge b-warn" ${tip(hostOpTip(h))}>${esc(lbl)}</span>` : "";
}
// 主机维护状态唯一实现（#1369）：消费后端 hosts[].maintenance 与 /api/host/maint，全站主机卡、共享主机卡与详情抽屉共用
const HOST_MAINT_META = {
  scheduled:     {label: "已预约维护", cls: "b-info", tone: "info"},
  draining:      {label: "维护排空中", cls: "b-warn", tone: "warn"},
  watchdog_wait: {label: "等待看门狗", cls: "b-warn", tone: "warn"},
  executing:     {label: "维护中",     cls: "b-warn", tone: "warn"},
  rebooting:     {label: "重启中",     cls: "b-warn", tone: "warn"},
  verifying:     {label: "恢复核验中", cls: "b-info", tone: "info"},
  failed:        {label: "维护失败",   cls: "b-bad",  tone: "bad"},
  blocked:       {label: "维护已熔断", cls: "b-bad",  tone: "bad"},
  foreign:       {label: "维护待接管", cls: "b-bad",  tone: "bad"},
};
const HOST_MAINT_ACTIONS = {
  manual: "手动维护（仅排空）",
  install_and_reboot: "安装更新并按需重启",
  refresh_pause: "刷新暂停更新",
};
const HOST_MAINT_SOURCES = {
  manual: "手动发起",
  pause_expiry: "暂停更新临期",
  security_update: "安全更新",
};
const HOST_MAINT_ERRORS = {
  expired: "维护票据已过期",
  receipt_unknown: "未收到执行器回执",
  worker_offline: "worker 长时间离线",
  verification_timeout: "恢复核验超时",
  pause_unverified: "未能核实暂停更新生效",
  policy_managed: "受系统更新策略限制",
  interactive: "更新需要交互确认，已顺延",
  executor_failed: "本地执行器执行失败",
};
const HOST_MAINT_PHASES = {
  queued: "已入队",
  running: "执行中",
  reboot_required: "等待重启",
  rebooting: "正在重启",
  completed: "执行完成",
  failed: "执行失败",
  expired: "票据过期",
};
const HOST_MAINT_RESULTS = {
  success: "维护完成",
  cancel: "已取消",
  failed: "未成功",
};
const HOST_MAINT_OFFLINE_STATES = new Set(["executing", "rebooting", "verifying"]);
function hostMaintWindowText(m) {
  if (!m || m.window_start == null || m.window_end == null) return "";
  const s = Number(m.window_start), e = Number(m.window_end);
  if (!Number.isFinite(s) || !Number.isFinite(e)) return "";
  const ds = new Date(s * 1000), de = new Date(e * 1000);
  const sameDay = ds.getFullYear() === de.getFullYear() && ds.getMonth() === de.getMonth() && ds.getDate() === de.getDate();
  return `${tsNear(s)} – ${sameDay ? tsHM(e) : tsNear(e)}`;
}
function hostMaintErrText(code) {
  if (!code) return "";
  return HOST_MAINT_ERRORS[code] || String(code);
}
function hostMaintState(h, now, detail = null) {
  const m = detail || h?.maintenance;
  if (!m || typeof m !== "object") return null;
  const st = String(m.state || "idle");
  const rebootRisk = !!m.reboot_risk;
  const blocked = !!m.blocked || st === "blocked";
  if (st === "idle" && !rebootRisk) return null;
  const winTxt = hostMaintWindowText(m);
  const runN = Number.isFinite(Number(m.running)) ? Number(m.running) : 0;
  if (st === "idle") {
    const summary = "宿主待重启且更新可能自动重启，请尽早安排维护";
    return {
      state: "idle", active: false, blocked: false, rebootRisk: true,
      cls: "b-warn", tone: "warn", label: "待重启风险",
      windowText: "", summary, tip: summary, raw: m,
    };
  }
  const meta = HOST_MAINT_META[st] || {label: m.reason || st, cls: "b-warn", tone: "warn"};
  const active = !["idle", "failed", "blocked", "foreign"].includes(st);
  const bits = [];
  if (st === "scheduled") {
    if (winTxt) bits.push(`预计窗口 ${winTxt}`);
    bits.push("窗口前将逐步停止放行新任务");
  } else if (st === "draining") {
    bits.push(runN > 0 ? `在跑 ${runN} 个任务，等待自然结束` : "正在等待空闲与排空确认");
    if (winTxt) bits.push(`窗口 ${winTxt}`);
  } else if (st === "watchdog_wait") {
    bits.push("已开启看板维护，等待外部看门狗同步");
    if (m.watchdog_ready_at) bits.push(`预计 ${tsHM(m.watchdog_ready_at)} 后继续`);
  } else if (st === "executing") {
    bits.push(m.action === "manual" ? "已排空，可进行人工维护，完成后点完成并核验" : "正在执行更新维护");
    if (winTxt) bits.push(`窗口 ${winTxt}`);
  } else if (st === "rebooting") {
    bits.push("主机正在重启，期间暂时离线属正常");
  } else if (st === "verifying") {
    bits.push("主机已回连，正在核验启动与恢复条件");
  } else if (st === "blocked") {
    bits.push("连续失败已熔断，自动维护已停止");
    if (m.last_error) bits.push(`上次原因：${hostMaintErrText(m.last_error)}`);
  } else if (st === "failed") {
    bits.push(m.last_error ? `上次原因：${hostMaintErrText(m.last_error)}` : (m.reason || "维护未完全成功，请核查"));
  } else if (st === "foreign") {
    bits.push("看板实例不匹配或存在外部维护锁，请先由原主节点核对");
  } else if (m.reason) {
    bits.push(String(m.reason));
  }
  if (rebootRisk && st !== "rebooting" && st !== "verifying") bits.push("宿主存在待重启风险");
  const summary = bits.join(" · ");
  const tipLines = [
    `${meta.label}${m.reason && m.reason !== meta.label ? `（${m.reason}）` : ""}`,
    winTxt ? `维护窗口：${winTxt}` : "",
    st === "draining" ? `当前在跑：${runN} 个任务` : "",
    rebootRisk ? "待重启风险：宿主待重启且更新会自动安装或暂停临期" : "",
    m.last_error ? `上次错误：${hostMaintErrText(m.last_error)}` : "",
  ].filter(Boolean).join("\n");
  return {
    state: st, active, blocked, rebootRisk,
    cls: meta.cls, tone: meta.tone, label: meta.label,
    windowText: winTxt, summary, tip: tipLines, raw: m,
  };
}
function hostMaintBadge(h, now, opts = {}) {
  const ms = hostMaintState(h, now, opts.detail || null);
  if (!ms) return "";
  const compact = opts.compact ? " tag-sm" : "";
  const riskExtra = ms.state !== "idle" && ms.rebootRisk && !opts.noRiskExtra
    ? ` <span class="badge b-warn${compact}" ${tip("宿主存在待重启风险，可能自动重启")}>待重启风险</span>` : "";
  return `<span class="badge ${ms.cls}${compact}" data-maint-state="${esc(ms.state)}" ${tip(ms.tip)}>${esc(ms.label)}</span>${riskExtra}`;
}
function hostMaintBanner(h, now, opts = {}) {
  const ms = hostMaintState(h, now, opts.detail || null);
  if (!ms) return "";
  const ico = ms.tone === "bad" ? "⚠" : ms.tone === "warn" ? "●" : "ⓘ";
  const prefix = opts.prefix ? `${esc(opts.prefix)}：` : "";
  const extra = opts.extraHtml ? `<span class="maint-bar-act">${opts.extraHtml}</span>` : "";
  return `<div class="maint-bar maint-${ms.tone} sm" data-maint-banner="${esc(ms.state)}"><span class="maint-bar-ico" aria-hidden="true">${ico}</span><span class="maint-bar-txt"><b>${prefix}${esc(ms.label)}</b>${ms.summary ? ` · ${esc(ms.summary)}` : ""}</span>${extra}</div>`;
}
// 主机状态唯一实现（#690 U3a）：全站统一 5 个状态词（在跑 / 空闲 / 准备中 / 暂停接新 / 掉线），取代 workerBadge、ephemeralState 与 navModel 内联状态
const HOST_STATE_WORDS = Object.freeze(["在跑", "空闲", "准备中", "暂停接新", "掉线"]);
const PLATFORM_FAULT_LABEL = "平台故障待修";
const platformFaultText = h => h.platform_fault?.src === "auto"
  ? "平台上次仍在运行或排队 · SSH 不通 · 已启用的保卡巡检照常"
  : "管理员标记 · SSH 待恢复 · 已启用的保卡巡检照常";
function platformFaultNotes(hosts) {
  const rows = hosts.filter(h => h.platform_fault);
  return rows.length ? `<div class="sm mut platform-fault-notes">${rows.map(h =>
    `<div>${esc(h.label || h.id)}：${PLATFORM_FAULT_LABEL}（${platformFaultText(h)}）</div>`).join("")}</div>` : "";
}
function hostState(h, now) {
  const c = hostCaps(h), isEph = c.source === "ephemeral";
  const ref = now != null ? Number(now) : (typeof D !== "undefined" && D?.generated != null ? Number(D.generated) : Date.now() / 1000);
  const up = isEph ? !!(h?.worker_up ?? h?.ok) : (h?.worker_up != null ? !!h.worker_up : !!h?.ok);
  const opL = !isEph ? hostOpLabel(h) : "";
  const st = h?.status;
  const hasRunN = h != null && h.running_n != null;
  const runN = st ? ((st.running || []).length + (st.external || []).length)
    : hasRunN ? Number(h.running_n)
    : 0;
  if (h?.lan_off) {
    return {code: "down", label: "掉线", cls: "b-mute", dot: "var(--faint)", detail: "本机不在内网", tip: "本机不在内网，下面是离开前的数据"};
  }
  if (h?.returned) {
    return {code: "down", label: "掉线", cls: "b-mute", dot: "var(--faint)", detail: "已归还", tip: `已归还${h.returned ? `（${ts(h.returned)}）` : ""}，不再连接`};
  }
  if (isEph && !up) {
    if (h?.releasing) {
      const why = h.error || "释卡未确认，实例可能仍在计费，请核对 colab stop";
      return {code: "prep", label: "释卡待确认", cls: "b-warn", dot: "var(--warn)", detail: "释卡待确认", kind: "releasing", tip: why};
    }
    if (h?.released) {
      const why = h.release_reason || "已正常释放";
      return {code: "down", label: "掉线", cls: "b-mute", dot: "var(--faint)", detail: "已释放", kind: "released", tip: `临时实例已释放：${why}`};
    }
    const why = h?.health?.why || h?.error || "临时实例已离线";
    const bad = !!(h?.health?.why || (h?.error && h.error !== "临时主机已离线" && h.error !== "已离线"));
    return {code: "down", label: "掉线", cls: bad ? "b-bad" : "b-mute", dot: bad ? "var(--bad)" : "var(--faint)", detail: "已离线", kind: "down", tip: why};
  }
  if (!isEph && h?.error && opL) {
    return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: opL, tip: hostOpTip(h)};
  }
  const maintSt = !isEph ? hostMaintState(h, ref) : null;
  if (!isEph && h?.error && maintSt && HOST_MAINT_OFFLINE_STATES.has(maintSt.state)) {
    return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: maintSt.label, tip: maintSt.tip};
  }
  if (h?.platform_fault) {
    return {code: "down", label: PLATFORM_FAULT_LABEL, cls: "b-mute", dot: "var(--faint)", detail: PLATFORM_FAULT_LABEL, tip: platformFaultText(h)};
  }
  if (!isEph && h?.error) {
    return {code: "down", label: "掉线", cls: "b-bad", dot: "var(--bad)", detail: "连不上", tip: String(h.error)};
  }
  if (!isEph && h?.worker_slow) {
    const ageTxt = h.age != null ? `（${dur(h.age)}未更新）` : "";
    return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: `worker 慢${ageTxt}`, tip: `worker 慢${ageTxt}：worker 进程${st?.pid ? ` PID ${st.pid}` : ""}在，这一轮还没写完状态；看板不替换它`};
  }
  if (!isEph && ((h && "status" in h && !st) || h?.worker_none)) {
    return {code: "down", label: "掉线", cls: "b-mute", dot: "var(--bad)", detail: "无 worker", tip: "尚未部署或未拉起 worker"};
  }
  if (!isEph && !up) {
    const ageTxt = h?.age != null ? `（${dur(h.age)}未更新）` : "";
    return {code: "down", label: "掉线", cls: "b-bad", dot: "var(--bad)", detail: `worker 不在${ageTxt}`, tip: h?.error || `worker 不在${ageTxt}`};
  }
  if (opL) {
    return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: opL, tip: hostOpTip(h)};
  }
  if (isEph) {
    const gr = ephemeralGrace(h, ref);
    if (gr) return {code: "prep", label: "准备中", cls: "b-warn", dot: "var(--warn)", detail: gr.short, kind: "grace", grace: gr, tip: `${gr.text}\n保修截止：${ts(gr.until)}`};
    const ph = ephemeralPhase(h);
    if (ph && ph.key !== "running") {
      const ageLine = h?.age != null ? `\n${Math.round(h.age)} 秒前上报` : "";
      if (ph.key === "postprocess") {
        return {code: "run", label: "在跑", cls: ph.badgeCls, dot: "var(--ok)", detail: ph.label, kind: "phase", phase: ph.key, tip: `${ph.tip}${ageLine}`};
      }
      return {code: "prep", label: "准备中", cls: ph.badgeCls, dot: "var(--warn)", detail: ph.label, kind: "phase", phase: ph.key, tip: `${ph.tip}${ageLine}`};
    }
  }
  const drainWhys = [];
  if (h?.want_stop) drainWhys.push("已下发停止，30 秒内生效并释放");
  if (h?.borrow?.returning) drainWhys.push("借用归还中，不再放新任务");
  if ((st?.overrides || []).some(o => o.kind === "drain") || h?.draining) drainWhys.push("drain 中，不再放新任务");
  if (st?.gate?.on || h?.mem_gate) drainWhys.push("内存闸门已触发，暂停放行新任务");
  if (st?.disk_gate?.on || h?.work_disk?.disk_gate?.on || h?.disk_gate) drainWhys.push(st?.disk_gate?.why || h?.work_disk?.disk_gate?.why || "本地工作盘空间不足，已暂停放行新任务");
  if (drainWhys.length) {
    return {code: "draining", label: "暂停接新", cls: "b-warn", dot: "var(--warn)", detail: drainWhys[0], tip: drainWhys.join("\n")};
  }
  if (isEph) {
    const ho = ephemeralHandover(h, ref);
    if (ho && !runN) {
      return {code: "idle", label: "空闲", cls: "b-info", dot: "var(--ok)", detail: ho.short, kind: "handover", handover: ho, tip: `${ho.text}\n交棒截止：${ts(ho.until)}`};
    }
    const agePart = h?.age != null ? `，${Math.round(h.age)} 秒前上报` : "";
    if (runN > 0 || (h?.ok && !(h && "status" in h) && !hasRunN)) {
      return {code: "running", label: "在跑", cls: "b-ok", dot: "var(--ok)", detail: runN ? `运行 ${runN}` : "在线", kind: "online", tip: `临时实例在线${agePart}`};
    }
    return {code: "idle", label: "空闲", cls: "b-ok", dot: "var(--ok)", detail: "空闲", kind: "online", tip: `临时实例在线且当前空闲${agePart}`};
  }
  const pidPart = st?.pid ? `PID ${st.pid}，` : "";
  const agePart = h?.age != null ? `${Math.round(h.age)} 秒前更新` : "在线";
  if (runN > 0 || (h?.ok && !(h && "status" in h) && !hasRunN && (h.gpu_procs || []).length > 0)) {
    return {code: "running", label: "在跑", cls: "b-ok", dot: "var(--ok)", detail: runN ? `运行 ${runN}` : "在跑", tip: `${pidPart}${agePart}${runN ? `，运行 ${runN} 个任务` : ""}`};
  }
  return {code: "idle", label: "空闲", cls: "b-ok", dot: "var(--ok)", detail: "空闲", tip: `${pidPart}${agePart}，当前空闲`};
}
function hostStateBadge(h, now, {compact = false} = {}) {
  const st = hostState(h, now);
  return `<span class="badge ${st.cls}${compact ? " tag-sm" : ""}" data-hstate="${esc(st.code)}" ${tip(st.tip)}>${esc(st.label)}</span>`;
}
// 临时主机单实例 CU/hr 速率（唯一实现，#386）：总览、主机页、项目页与「我的 Colab」抽屉/账号页共用
const ephemeralRateText = h => h?.cu_rate != null ? `约 ${h.cu_rate} CU/hr` : "";
const ephemeralRateHtml = (h, cls = "mut") => {
  const t = ephemeralRateText(h);
  return t ? `<span${cls ? ` class="${cls}"` : ""}>${esc(t)}</span>` : "";
};
// 临时主机 24h 参考上限与已跑时长（唯一实现，#281、#366、#561）：
// 在线按 now 递增并给出参考释放时刻 started_at + 24h；已结束按停机/最后心跳时刻冻结为「共跑 Xh」
const EPHEMERAL_MAX_H = 24, EPHEMERAL_MAX_S = EPHEMERAL_MAX_H * 3600;
function ephemeralTtlEnd(h) {
  if (!isEphemeralHost(h)) return null;
  const up = !!(h?.worker_up ?? h?.ok);
  if (!up || h?.released) return null;
  if (h?.ttl_end != null && Number.isFinite(Number(h.ttl_end))) return Number(h.ttl_end);
  const s = h?.started_at || h?.status?.info?.started;
  return s && Number.isFinite(Number(s)) && Number(s) > 0 ? Number(s) + EPHEMERAL_MAX_S : null;
}
function ephemeralUptime(h, now) {
  const s = h?.started_at || h?.status?.info?.started;
  if (!s || !now) return {html: `<span class="mut">临时实例</span>`, tip: "主动上报临时实例（无固定租期）", end: null, rem: null};
  const up = !!(h?.worker_up ?? h?.ok);
  const endT = up ? now : (h?.health?.since || h?.down_at || h?.status?.t || now);
  const span = Math.max(0, endT - s);
  const hrs = span / 3600;
  const hTxt = hrs < 10 ? hrs.toFixed(1) : Math.round(hrs);
  if (!up) {
    const st = hostState(h, now);
    return {
      html: `<span class="mut">共跑 ${hTxt}h</span>`,
      tip: `实例 ${ts(s)} 启动，${st.detail || st.label}于 ${ts(endT)}（共运行 ${dur(span)}）`,
      end: null,
      rem: null,
    };
  }
  const end = ephemeralTtlEnd(h), rem = end != null ? end - now : null;
  const txt = `已跑 ${hTxt}h / ${EPHEMERAL_MAX_H}h`;
  const col = hrs >= 23 ? "color:var(--bad);font-weight:600" : hrs >= 20 ? "color:var(--warn);font-weight:600" : "";
  const ttlPart = end != null ? `，参考 ${EPHEMERAL_MAX_H}h 释放时刻 ${ts(end)}（${rem > 0 ? `剩余约 ${dur(rem)}` : `已达 ${EPHEMERAL_MAX_H}h 参考上限`}）` : "";
  return {
    html: `<span${col ? ` style="${col}"` : ""}>${txt}</span>`,
    tip: `实例 ${ts(s)} 启动，已运行 ${dur(span)}${ttlPart}（临时实例最长连续运行参考 ${EPHEMERAL_MAX_H}h，请确保重要产物及时同步云盘）`,
    end,
    rem,
  };
}
// 租期与到期剩余时间格式化唯一实现（#690 U3a / #723，原 core.js 上移至 common.js 供工作台、平台页、项目页与 expiryOf 共用）：
// leaseLeft 剩余秒数；leaseSoon 默认一天内到期或已过（支持自定义 soonS）；leaseRem 纯文字「剩 X」/「已过」；
// leaseText 主机的「租期剩 X」（没登记租期给空）；leaseHtml 带配色的唯一出口：数字加粗，leaseSoon 标红（可配 warnS 分黄红），pre 为前缀
const _leaseNow = now => now != null ? Number(now) : (typeof D !== "undefined" && D?.generated != null ? Number(D.generated) : Date.now() / 1000);
const leaseLeft = (end, now) => end - _leaseNow(now);
const leaseSoon = (end, now, soonS) => !!end && (soonS != null ? leaseLeft(end, now) < soonS : leaseLeft(end, now) < 86400);
const leaseRem = (end, now) => leaseLeft(end, now) > 0 ? `剩 ${dur(leaseLeft(end, now))}` : "已过";
const leaseText = (h, now) => !h?.lease_end ? "" : "租期" + leaseRem(h.lease_end, now);
/** @param {number} end @param {string} [pre] @param {{now?: number, soonS?: number, warnS?: number}} [options] */
const leaseHtml = (end, pre = "", {now, soonS, warnS = 0} = {}) => { const rem = leaseLeft(end, now); return rem > 0 ? `${esc(pre)}剩 <b style="${leaseSoon(end, now, soonS) ? (warnS && rem > warnS ? "color:var(--warn)" : "color:var(--bad)") : ""}">${esc(dur(rem))}</b>` : `<b style="color:var(--bad)">${esc(pre)}已过</b>`; };
// 统一到期原语（#690 U3a）：租期、外平台、借用约定与临时实例 24h 上限一处计算并复用唯一 leaseLeft/leaseSoon/leaseRem/leaseHtml，时间线只画一种到期线
function expiryOf(h, now) {
  if (!h || typeof h !== "object") return null;
  const c = hostCaps(h);
  const ref = _leaseNow(now);
  let t = null, kind = "", kindLabel = "", pre = "", act = "", soonS, warnS = 0, extraTip = "";
  if (c.lifetime === "ttl" || c.source === "ephemeral") {
    const ttl = ephemeralTtlEnd(h);
    if (ttl != null) {
      t = ttl; kind = "ttl"; kindLabel = `${EPHEMERAL_MAX_H}h 上限`; pre = `${EPHEMERAL_MAX_H}h `; act = "保存产物"; soonS = 4 * 3600; warnS = 3600;
      extraTip = `\n临时实例最长连续运行参考 ${EPHEMERAL_MAX_H}h，请提前确认重要产物已同步云盘，临近上限勿再开长任务`;
    }
  } else {
    const bCut = h.borrow && (h.borrow.cutoff || h.borrow.until) ? Number(h.borrow.cutoff || h.borrow.until) : null;
    const lEnd = h.lease_end != null && Number.isFinite(Number(h.lease_end)) ? Number(h.lease_end) : null;
    if (bCut != null && (lEnd == null || bCut <= lEnd)) {
      t = bCut; kind = "borrow"; kindLabel = h.borrow.swap ? "换回截止" : "归还截止"; pre = h.borrow.swap ? "换回" : "归还";
      act = h.borrow.swap ? "换回" : "归还";
      extraTip = "\n" + borrowText(h.borrow, ref, (h?.status?.info?.gpus || h?.gpus || []).length || 1);
    } else if (lEnd != null) {
      t = lEnd;
      const isExt = c.platform_ops === "remind";
      kind = isExt ? "external" : "lease";
      kindLabel = isExt ? "外租到期" : "租期到期";
      pre = isExt ? "外租" : "租期";
      act = isExt ? "外平台续租" : "续租";
      if (isExt) extraTip = "\n外平台租用主机，看板仅做租期提醒与截止准入，请前往外平台手动续租";
    }
  }
  if (t == null || !Number.isFinite(t)) return null;
  const rem = leaseLeft(t, ref), overdue = rem <= 0, soon = leaseSoon(t, ref, soonS);
  const remTxt = leaseRem(t, ref);
  const text = pre + remTxt;
  const html = leaseHtml(t, pre, {now: ref, soonS, warnS});
  const tipStr = `${hostShort(h)} ${kindLabel}：${ts(t)}（${remTxt}）${extraTip}`;
  return {t, kind, kindLabel, pre, rem, soon, soonS, warnS, overdue, act, text, html, tip: tipStr};
}
function expiryHtml(h, now, {pre = true} = {}) {
  const ex = expiryOf(h, now);
  if (!ex) return "";
  const inner = pre ? ex.html : leaseHtml(ex.t, "", {now: _leaseNow(now), soonS: ex.soonS, warnS: ex.warnS});
  return `<span class="nw" data-expiry-kind="${esc(ex.kind)}" ${tip(ex.tip)}>${inner}</span>`;
}
function expiryLine(h, y, hh, c, now) {
  const ex = expiryOf(h, now);
  if (!ex || ex.t < c.t0 || ex.t > c.t1) return "";
  if (ex.t >= c.vt0 && ex.t <= c.vt1) c.seen.add("expiry");
  const x = c.X(ex.t);
  return `<line class="tl-expiry" data-expiry-kind="${esc(ex.kind)}" x1="${x}" x2="${x}" y1="${y}" y2="${y + hh}" stroke="var(--bad)" stroke-dasharray="4 3" stroke-width="1.5"/>`
    + `<rect class="tl-expiry-hit" x="${x - 4}" y="${y}" width="8" height="${hh}" fill="transparent" ${tip(ex.tip)}/>`;
}
function expiryLegend() {
  return ["expiry", "到期截止", tlSw(`<line x1="6" x2="6" y1="0" y2="12" stroke="var(--bad)" stroke-dasharray="4 3" stroke-width="1.5"/>`, 12),
    "主机到期截止线（租期、外平台租期、借用归还截止与临时实例 24h 上限）"];
}
// 统一磁盘行原语（#690 U3a）：共享盘、本机盘、临时盘共用同一种进度条与一致文案
function diskLine(h, opts = {}) {
  if (!h || typeof h !== "object") return null;
  const c = hostCaps(h), hk = c.home?.[0] || "shared", compact = !!opts.compact;
  const fmtGb = v => v == null || isNaN(v) ? "—" : v >= 100 ? String(Math.round(v)) : (+v).toFixed(1);
  const mkBar = (usedPct, bad) => segBar([{w: Math.max(0, Math.min(100, usedPct || 0)), bg: bad ? "var(--bad)" : "var(--accent)"}], {cls: "bar xs"});
  if (hk === "ephemeral") {
    const stos = h.storage || h.mounts || [];
    if (!stos.length) {
      return {kind: "ephemeral", scope: "实例结束清空", warn: false, gate: false, text: "临时盘 · 实例结束清空",
        html: `<span class="dline" data-disk-kind="ephemeral"><span class="dl-v mut">待上报</span><span class="dl-sc mut">实例结束清空</span></span>`, tip: "临时盘（实例结束清空）"};
    }
    const loc = stos.find(x => x.kind !== "cloud") || stos[0];
    const cld = stos.find(x => x.kind === "cloud");
    const tot = Number(loc.total_gb) || 0, av = Number(loc.avail_gb) || 0;
    const pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
    const cldLow = !!(cld && Number(cld.avail_gb) < 1);
    const warn = cldLow || (loc.kind === "cloud" && av < 1);
    const scope = "实例结束清空";
    const valTxt = compact ? `剩 ${fmtGb(av)}G` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
    const cldTxt = cld && cld !== loc ? ` · ${esc(cld.label || "云盘")} 剩 ${fmtGb(cld.avail_gb)}G` : "";
    const tipStr = stos.map(x => `${x.label || x.path}（${x.kind === "cloud" ? "云盘，不随实例清空" : "实例临时盘，结束清空"}）：剩 ${fmtGb(x.avail_gb)} / ${fmtGb(x.total_gb)} GiB`).join("\n");
    return {kind: "ephemeral", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate: false,
      text: `${valTxt} · ${scope}`,
      html: `<span class="dline" data-disk-kind="ephemeral" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}${cldTxt}</span><span class="dl-sc mut">${scope}</span></span>`,
      tip: tipStr};
  }
  if (hk === "local") {
    const wd = opts.workDisk || h.work_disk || null;
    const scope = "仅这一台";
    if (!wd) {
      const m0 = (h.mounts || [])[0];
      if (m0) {
        const tot = Number(m0.total_gb) || 0, av = Number(m0.avail_gb) || 0, pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
        const warn = m0.min_gb != null && av < m0.min_gb;
        const valTxt = compact ? `剩 ${fmtGb(av)}G` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
        const tipStr = `${m0.path || ""}：本机盘（${scope}），剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
        return {kind: "local", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate: false, text: `${valTxt} · ${scope}`,
          html: `<span class="dline" data-disk-kind="local" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}</span><span class="dl-sc mut">${scope}</span></span>`, tip: tipStr};
      }
      const tipStr = "独立本机盘（仅这一台），不共享集群盘，等待首次扫描";
      return {kind: "local", scope, warn: false, gate: false, text: `待扫描 · ${scope}`,
        html: `<span class="dline" data-disk-kind="local" ${tip(tipStr)}><span class="dl-v mut">—</span><span class="dl-sc mut">${scope}</span></span>`, tip: tipStr};
    }
    const tot = (Number(wd.total) || 0) / (1024 ** 3), av = (Number(wd.free) || 0) / (1024 ** 3);
    const pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
    const gate = !!(wd.disk_gate?.on || h.status?.disk_gate?.on);
    const warn = gate || !!wd.low;
    const valTxt = (gate ? "闸门 · " : "") + (compact ? `剩 ${fmtGb(av)}G` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`);
    const tipStr = `${wd.root || h.data_root || "本机工作盘"}（${scope}，持久保存）：剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB${gate ? "\n磁盘闸门已触发，已暂停放行新任务" : ""}`;
    return {kind: "local", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate, text: `${valTxt} · ${scope}`,
      html: `<span class="dline" data-disk-kind="local" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}</span><span class="dl-sc mut">${scope}</span></span>`, tip: tipStr};
  }
  const dk = opts.shared?.dk || opts.shared || null;
  const allH = opts.hosts || (typeof D !== "undefined" ? D?.hosts : null) || [];
  const wh = c.home?.[1] || "";
  const peers = allH.filter(x => x && x.id !== h.id && hostCaps(x).home?.[0] === "shared" && (!wh || hostCaps(x).home?.[1] === wh));
  const scope = peers.length ? `与 ${peers.slice(0, 2).map(x => hostShort(x)).join("、")}${peers.length > 2 ? ` 等 ${peers.length} 台` : ""}互通` : "共享盘";
  if (dk && dk.total != null) {
    const tot = Number(dk.total) || 0, av = Number(dk.free) || 0, pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
    const warn = dk.warn_gb != null && av < dk.warn_gb;
    const eta = dk.eta_days != null && dk.eta_days < 7 ? ` · ${dk.eta_days}天满` : "";
    const valTxt = compact ? `剩 ${fmtGb(av)}G${eta}` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB${eta}`;
    const tipStr = `共享盘${dk.path ? `（${dk.path}）` : ""} · ${scope}：剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB${dk.eta_days != null ? `，约 ${dk.eta_days} 天满` : ""}`;
    return {kind: "shared", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate: false, text: `${valTxt} · ${scope}`,
      html: `<span class="dline" data-disk-kind="shared" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}</span><span class="dl-sc mut">${esc(scope)}</span></span>`, tip: tipStr};
  }
  const m0 = (h.mounts || [])[0];
  if (m0) {
    const tot = Number(m0.total_gb) || 0, av = Number(m0.avail_gb) || 0, pctUsed = tot > 0 ? 100 * Math.max(0, tot - av) / tot : 0;
    const warn = m0.min_gb != null && av < m0.min_gb;
    const valTxt = compact ? `剩 ${fmtGb(av)}G` : `剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
    const tipStr = `${m0.path || "共享盘"}（${scope}）：剩 ${fmtGb(av)} / ${fmtGb(tot)} GiB`;
    return {kind: "shared", scope, freeGb: av, totalGb: tot, pct: pctUsed, warn, gate: false, text: `${valTxt} · ${scope}`,
      html: `<span class="dline" data-disk-kind="shared" ${tip(tipStr)}>${mkBar(pctUsed, warn)}<span class="dl-v num" style="${warn ? "color:var(--bad);font-weight:600" : ""}">${esc(valTxt)}</span><span class="dl-sc mut">${esc(scope)}</span></span>`, tip: tipStr};
  }
  return null;
}
// 个人 Colab CU 到期提醒（#281、#700、#742）：lot 是服务端批次账（ephemeral.colab_lots）里最近到期的一批 {cu, exp_date, pre, sub?, grant_date?}；
// 没有 lot 时（还没开始记账）按手填的 expireAt 提醒整份余额
function colabExpireInfo(expireAt, nowSec, lot) {
  if (lot) expireAt = lot.exp_date;
  if (typeof expireAt === "number" && Number.isFinite(expireAt) && expireAt > 0) {
    const d = new Date(expireAt * 1000);
    expireAt = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }
  if (!expireAt || typeof expireAt !== "string") return null;
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(expireAt.trim());
  if (!m) return null;
  const target = new Date(+m[1], +m[2] - 1, +m[3], 23, 59, 59).getTime() / 1000;
  const days = Math.floor((target - (nowSec || Date.now() / 1000)) / 86400);
  const what = lot ? (lot.sub ? `最近一批 ${lot.cu} CU ` : `最近一批约 ${lot.cu} CU `) : "";
  const src = lot && lot.sub
    ? (lot.grant_date ? `按月度订阅推算的批次（${lot.grant_date} 发放 + 90 天到期，FIFO 逆序反推）` : "按月度订阅推算的批次（发放后 90 天到期，FIFO 逆序反推）")
    : (lot && !lot.pre ? "按余额上升推算的发放批次：发放后 90 天到期、先用最早的一批（以 Colab 页面为准，同步间隔长时日期是约数）"
      : (lot ? "开始记账前的余额，到期日是手填的" : "手动填写的到期/刷新日"));
  const tipText = `${src}：${expireAt}`;
  if (days < 0) return {text: `${what}已过期 ${-days} 天（${expireAt}）`, level: "bad", tip: tipText};
  if (days === 0) return {text: `${what}今日到期（${expireAt}）`, level: "bad", tip: tipText};
  if (days <= 3) return {text: `${what}${days} 天后到期（${expireAt}）`, level: "warn", tip: tipText};
  return {text: lot ? `${what}${expireAt} 到期（剩 ${days} 天）` : `到期 ${expireAt}（剩 ${days} 天）`, level: null, tip: tipText};
}
/**
 * 个人 Colab 同步快照过时提示（#520/#1283）：判定只在服务端 ephemeral.colab_sync_stale，
 * 这里只读快照里的 c.sync_stale 拼悬停文字；受管 Colab 池按角色与供给端状态分流，不向成员展示 labmon colab sync。
 * @param {any} c
 * @param {{managed?: boolean, isOwner?: boolean, providerOnline?: boolean}} [opts]
 */
function colabSyncStale(c, opts = {}) {
  const ss = c?.sync_stale;
  if (!ss || c.updated == null) return null;
  const upd = Number(c.updated);
  const hist = [
    c.rate != null ? `速率 ${c.rate} CU/hr` : "",
    c.active != null ? `活跃 ${c.active} 台` : "",
  ].filter(Boolean).join("，");
  const reason = ss.reason === "ended" ? "ended" : "age";
  const actionHint = opts.managed
    ? (opts.isOwner === false
      ? "等待池主供给端同步"
      : (opts.providerOnline ? "可点击「立即同步」或等待本机供给端自动刷新" : "恢复本机供给端后自动刷新"))
    : (reason === "ended"
      ? "运行 labmon colab sync 刷新（如浏览器另开独立运行时以实际为准）"
      : "运行 labmon colab sync 刷新真实余额与速率");
  const tipText = reason === "ended"
    ? `上次同步于 ${tsNear(upd)}${hist ? `（当时记录：${hist}）` : ""}，此后 Colab 实例已结束且当前无在线实例；${actionHint}`
    : `上次同步于 ${tsNear(upd)}（已过 ${dur(Number(ss.age_s) || 0)}${hist ? `，当时记录：${hist}` : ""}）；${actionHint}`;
  return {stale: true, reason, tip: tipText};
}
// 个人 Colab 当前应展示的到期信息（唯一实现，#700、#775）：优先服务端批次账 next_lot，其次受 pre_open 门控的手填 expire_at
function colabExpireFor(c, nowSec) {
  if (!c) return null;
  if (c.next_lot) return colabExpireInfo(null, nowSec, c.next_lot);
  if (c.effective_expire_at != null && c.effective_expire_at !== "") {
    if (c.pre_open === false && Array.isArray(c.lots) && !c.lots.length) return null;
    return colabExpireInfo(c.effective_expire_at, nowSec);
  }
  return c.pre_open !== false ? colabExpireInfo(c.expire_at, nowSec) : null;
}
// 个人 Colab 额度摘要项（唯一实现，#364、#520）：总览摘要条与「我的 Colab」抽屉/子页共用，避免重复拼接
function colabStatItems(c, nowSec) {
  if (!c) return [];
  const exp = colabExpireFor(c, nowSec);
  const st = colabSyncStale(c);
  const balHtml = c.balance != null
    ? (st ? `<span ${tip(`上次同步于 ${tsNear(c.updated)} 的余额`)}>剩余 <b>${c.balance} CU</b></span>` : `剩余 <b>${c.balance} CU</b>`)
    : "";
  return [
    balHtml,
    st ? `<span class="mut" ${tip(st.tip)}>数据已过时 · 运行 <code>labmon colab sync</code> 刷新</span>`
       : (c.rate != null ? `速率 <b>${c.rate} CU/hr</b>` : ""),
    st ? "" : (c.active != null ? `活跃 <b>${c.active}</b> 台` : ""),
    exp ? `<span${exp.level ? ` style="color:var(--${exp.level});font-weight:600"` : ""} ${tip(exp.tip)}>${esc(exp.text)}</span>` : "",
    c.updated ? `<span class="mut">更新于 ${tsNear(c.updated)}</span>` : "",
  ].filter(Boolean);
}

// Colab 自动三段 Drive 同步：排队阻塞原因、热卡同步阶段与任务级交付投影唯一实现（工作台 #/colab 与项目页共用）
const COLAB_DRIVE_BLOCK_META = {
  invalid_drive:               {label: "同步参数无效", tone: "bad",  text: "行尾 drive=/pull= 参数不合法，请检查后重新提交"},
  drive_auth_upgrade_required: {label: "需完整授权",   tone: "warn", text: "需要池主配好独立云盘同步授权后才能自动同步"},
  drive_binding_pending:       {label: "待目录共享",   tone: "warn", text: "等待个人 Drive 目录共享就绪后自动启动"},
  drive_not_ready:             {label: "等同步恢复",   tone: "warn", text: "等待池主供给端自动同步能力恢复"},
};

/** @param {string | null | undefined} reason */
function colabDriveBlockMeta(reason) {
  const k = String(reason || "").trim();
  if (!k) return null;
  if (Object.prototype.hasOwnProperty.call(COLAB_DRIVE_BLOCK_META, k)) {
    const m = COLAB_DRIVE_BLOCK_META[k];
    return {code: k, label: m.label, text: m.text, tone: /** @type {"warn" | "bad" | "mute"} */ (m.tone)};
  }
  return {code: k, label: "同步受阻", text: "请检查供给端完整 Drive 授权与本人目录绑定", tone: /** @type {"warn" | "bad" | "mute"} */ ("warn")};
}

const COLAB_DRIVE_STAGE_META = {
  preparing:    {label: "准备输入中", tone: "acc",  waiting: true,  tip: "供给端正在拉取输入源码与历史断点，准备完成后自动启动"},
  ready:        {label: "输入已就绪", tone: "ok",   waiting: true,  tip: "输入与断点已准备完成，等待下发启动（非最终产物交付）"},
  running:      {label: "运行中",     tone: "acc",  waiting: true,  tip: "自动同步已就绪，运行期将按变化自动增量回传断点"},
  pushing_ckpt: {label: "保存断点中", tone: "acc",  waiting: true,  tip: "正在自动增量回传本代断点"},
  finalizing:   {label: "收尾校验中", tone: "acc",  waiting: true,  tip: "计算已结束，正在补齐断点并校验产物清单"},
  pushing_out:  {label: "上传产物中", tone: "acc",  waiting: true,  tip: "正在回传产物与完整日志（正常收尾，请稍候）"},
  confirmed:    {label: "产物已交付", tone: "ok",   waiting: false, tip: "产物与完整日志已确认落盘 Drive"},
  rescuing:     {label: "结果抢救中", tone: "bad",  waiting: true,  tip: "回传失败或进度超时，已暂停复用并正在自动重试"},
  expired:      {label: "交付未确认", tone: "bad",  waiting: false, tip: "抢救窗口到期，产物与完整日志未确认"},
  not_started:  {label: "准备未启动", tone: "warn", waiting: false, tip: "输入准备未完成，任务未启动计算"},
};

/** @param {string | null | undefined} stage */
function colabDriveStageMeta(stage) {
  const k = String(stage || "").trim();
  if (!k || !Object.prototype.hasOwnProperty.call(COLAB_DRIVE_STAGE_META, k)) return null;
  const m = COLAB_DRIVE_STAGE_META[k];
  return {code: k, label: m.label, tone: /** @type {"ok" | "warn" | "bad" | "mute" | "acc"} */ (m.tone), tip: m.tip, waiting: m.waiting};
}

const COLAB_DRIVE_RESULT_ERR = {
  prepare_failed:              "输入准备失败或超时，请检查授权、目录绑定与项目包",
  invalid_input:               "项目输入包不合法或存在路径冲突，请检查后重传",
  result_unconfirmed:          "产物与完整日志尚未确认交付",
  drive_auth_expired:          "Drive 短期授权已过期，恢复供给端后可自动续签补传",
  drive_auth_upgrade_required: "池主供给端尚未配好独立云盘同步授权",
  missing_target:              "缺少已登记的交付目标",
  runtime_limit:               "持续失联已达运行止损上限",
  release_failed:              "远端释卡尚未确认",
  network:                     "网络连接异常，稍后自动重试",
  rate_limit:                  "触发 Google Drive 限流，稍后自动重试",
  scope_insufficient:          "当前 Drive 授权范围不足",
  token_expired:               "Google Drive 授权已过期（invalid_grant），池主运行 labmon colab drive-login 重登后自动续传",
  oauth_client_missing:        "尚未配置桌面 OAuth 客户端，管理员在 #/colab 顶部配置一次或池主导入 JSON 后即可恢复",
};

/**
 * 解析任务级 drive_result 投影（工作台历史与项目页共用唯一实现）。
 * 严禁自行拼接 Drive URL：仅消费后端按查看者权限裁剪后返回的 webViewLink 与 fetch_command。
 * @param {any} dr
 */
function colabDriveResultMeta(dr) {
  if (!dr || typeof dr !== "object") return null;
  const st = String(dr.state || "").trim();
  if (!st) return null;
  const errCode = dr.error_code ? String(dr.error_code).trim() : null;
  const errorText = errCode
    ? (Object.prototype.hasOwnProperty.call(COLAB_DRIVE_RESULT_ERR, errCode) ? COLAB_DRIVE_RESULT_ERR[errCode] : "同步异常，请稍后重试或检查供给端")
    : "";
  const confirmedAt = typeof dr.confirmed_at === "number" && Number.isFinite(dr.confirmed_at) && dr.confirmed_at > 0 ? dr.confirmed_at : null;
  const relativeDir = typeof dr.relative_dir === "string" && dr.relative_dir.trim() ? dr.relative_dir.trim() : null;
  const folderId = typeof dr.folder_id === "string" && dr.folder_id.trim() ? dr.folder_id.trim() : null;
  const rawLink = typeof dr.webViewLink === "string" ? dr.webViewLink.trim() : "";
  const webViewLink = st === "confirmed" && /^https:\/\/drive\.google\.com\//i.test(rawLink) ? rawLink : null;
  const rawCmd = typeof dr.fetch_command === "string" ? dr.fetch_command.trim() : "";
  const fetchCommand = st === "confirmed" && rawCmd ? rawCmd : null;
  const generation = typeof dr.generation === "string" && dr.generation.trim() ? dr.generation.trim() : null;
  const runId = typeof dr.run_id === "string" && dr.run_id.trim() ? dr.run_id.trim() : null;
  const map = {
    off:          {level: "mute", badge: "已关同步",   text: "本次关闭 Drive 自动同步，计算结束即完成等待", waiting: false},
    preparing:    {level: "acc",  badge: "准备输入中", text: "准备输入和断点，尚未启动计算", waiting: true},
    running:      {level: "acc",  badge: "自动同步",   text: "运行中，将自动保存断点与回传产物", waiting: true},
    pushing_ckpt: {level: "acc",  badge: "保存断点中", text: "正在自动增量回传断点", waiting: true},
    finalizing:   {level: "acc",  badge: "收尾中",     text: "计算已结束，正在校验并收尾产物与完整日志", waiting: true},
    pushing_out:  {level: "acc",  badge: "上传产物中", text: "正在上传产物与完整日志，暂时无需操作", waiting: true},
    rescuing:     {level: "bad",  badge: "交付抢救中", text: "回传失败或进度超时，供给端正在自动重试", waiting: true},
    expired:      {level: "bad",  badge: "交付未确认", text: "抢救窗口到期，产物与完整日志未确认", waiting: false},
    not_started:  {level: "warn", badge: "准备未启动", text: "准备未完成，任务未执行", waiting: false},
    confirmed:    {level: "ok",   badge: "产物已交付", text: "产物与完整日志已确认交付", waiting: false},
  };
  const base = Object.prototype.hasOwnProperty.call(map, st)
    ? map[st]
    : {level: "mute", badge: st, text: "同步状态更新中", waiting: false};
  return {
    state: st,
    level: /** @type {"ok" | "warn" | "bad" | "mute" | "acc"} */ (base.level),
    badge: base.badge,
    text: base.text,
    waiting: base.waiting,
    errorCode: errCode,
    errorText,
    confirmedAt,
    relativeDir,
    folderId,
    webViewLink,
    fetchCommand,
    generation,
    runId,
    hasActions: !!(fetchCommand || webViewLink),
  };
}

/**
 * 渲染任务级 Drive 交付状态与本人 AI 优先取回入口（优先复制 fetch_command，次级打开 Drive 网页直链）。
 * 非本人、已撤权、换号或普通旧记录后端不返回链接/命令，此处绝不渲染取回按钮。
 * @param {any} j
 * @param {{compact?: boolean, showCmdText?: boolean}} [opts]
 */
function colabDriveResultHtml(j, opts = {}) {
  const m = colabDriveResultMeta(j?.drive_result);
  if (!m) return "";
  const compact = opts.compact !== false;
  // 运行中普通稳态在紧凑任务表里不喧宾夺主；有实际同步动作或终态时显式展示
  if (compact && m.state === "running") return "";
  const tipLines = [m.text];
  if (m.confirmedAt) tipLines.push(`确认于 ${ts(m.confirmedAt)}`);
  if (m.relativeDir) tipLines.push(`目录：${m.relativeDir}`);
  if (m.errorText) tipLines.push(`原因：${m.errorText}`);
  else if (m.errorCode) tipLines.push(`状态码：${m.errorCode}`);
  const bCls = `b-${m.level}`;
  const badgeHtml = `<span class="badge ${bCls} tag-sm cdr-badge" data-cdr-state="${esc(m.state)}" ${tip(tipLines.join("\n"))}>${esc(m.badge)}</span>`;
  const noteParts = [];
  if (m.state === "confirmed" && m.confirmedAt) noteParts.push(tsNear(m.confirmedAt));
  if ((m.state === "rescuing" || m.state === "expired" || m.state === "not_started") && (m.errorText || m.errorCode)) {
    noteParts.push(m.errorText || m.errorCode);
  }
  const noteHtml = noteParts.length ? `<span class="sm mut cdr-note">${esc(noteParts.join(" · "))}</span>` : "";
  const keyAttr = esc(String(j?.job_id ?? j?.id ?? ""));
  const copyBtn = m.fetchCommand
    ? `<button type="button" class="btn mini-btn pri cdr-copy" data-copy="${esc(m.fetchCommand)}" data-cdr-fetch="${keyAttr}" ${tip(`优先复制给实验 AI 取回产物与完整日志：\n${m.fetchCommand}`)}>复制给 AI 取回</button>`
    : "";
  const webBtn = m.webViewLink
    ? `<a class="btn mini-btn cdr-link" href="${esc(m.webViewLink)}" target="_blank" rel="noopener noreferrer" data-cdr-web="${keyAttr}" ${tip("人工查看或应急下载本次任务 Drive 目录")}>打开 Drive</a>`
    : "";
  const actsHtml = (copyBtn || webBtn) ? `<span class="cdr-acts">${copyBtn}${webBtn}</span>` : "";
  const cmdPreview = opts.showCmdText && m.fetchCommand
    ? `<div class="cdr-cmd sm mono">${esc(m.fetchCommand)}</div>`
    : "";
  return `<div class="cdr-box${compact ? " is-compact" : ""}" data-cdr="${keyAttr}" data-cdr-state="${esc(m.state)}">${badgeHtml}${noteHtml}${actsHtml}${cmdPreview}</div>`;
}
// 车道名：车道的 label（采集时按主机编号的“车道 N”，接可选的用途），后面接清单名（清单文件名去掉扩展名，#47：登记多了好认），
// 页面上有几台真主机时前面加主机短名。lane {host: 主机 id, label, queue?: 清单路径}，hosts 是页面上的主机表；laneLabel 不带主机（时间线行挂在主机表头下面）。
// 算力池（#89）不是主机、不算进“几台”：池里的共享车道总写「算力池」在前，免得和真主机的“车道 1”混在一起
/** @param {Pick<LaneSnap, "queue">} lane */
const laneQ = lane => lane.queue ? lane.queue.replace(/^.*\//, "").replace(/(.)\.[^.]*$/, "$1") : "";
/** @param {Pick<LaneSnap, "label" | "queue">} lane */
const laneLabel = lane => lane.label + (lane.queue ? " · " + laneQ(lane) : "");
// laneLabel 截到 px 宽（时间线左栏，#108、#760）：「车道 N · 」原样留着，清单名省略中间，头上的 gpu_/cpu_ 与尾上区分清单的序号都看得到；
// 前缀占了一大半时（窄屏）只留「车道 N」与清单名的末段。可用宽度足够时始终完整保留 tail（如“（待认领 150）”），只截断清单名正文
const laneFit = (lane, px, tail = "") => {
  const q = laneQ(lane), pre = lane.label + (q ? " · " : ""), body = pre + q, full = body + tail;
  if (textW(full) <= px) return full;
  const tw = tail ? textW(tail) : 0, keepTail = !!tail && px - tw > charW("…") + 6;
  const n = (keepTail ? px - tw : px) - charW("…");  // fit 省略中间时头尾各占一半，省略号另算
  const rest = keepTail ? q : q + tail, base = keepTail ? body : full, suf = keepTail ? tail : "";
  if (!q || textW(lane.label) + 20 > n) return fit(base, n, true) + suf;     // 连「车道 N」加清单名末尾三个字都放不下
  if (textW(pre) <= n / 2) return fit(rest, n, pre) + suf;
  const end = [...rest];
  let w = textW(lane.label), i = end.length;
  while (i > 0 && w + charW(end[i - 1]) <= n) w += charW(end[--i]);
  return lane.label + "…" + end.slice(i).join("") + suf;
};
const laneName = (lane, hosts) => {
  const h = hosts.find(x => x.id === lane.host);
  return (lane.pool || h?.pool || hosts.filter(x => !x.pool).length > 1 ? hostShort(h || (lane.pool ? {pool: true} : {id: lane.host})) + " " : "") + laneLabel(lane);
};
// 按估计字宽截断（中文约 12px，其余约 6.6px），超出加省略号。mid 时头尾各留一半、省略中间（任务名能区分的种子、变体常在结尾）；
// mid 是字符串时它是原样留着的前缀（如“⏸ ”、项目名），后面的再省略中间
const charW = c => c.charCodeAt(0) > 0x2e80 ? 12 : 6.6;
const textW = s => [...String(s)].reduce((w, c) => w + charW(c), 0);     // 按同一估计算的整串宽度（px）
/** @param {string} s @param {number} px @param {boolean | string} [mid] */
function fit(s, px, mid = false) {
  const cw = charW;
  if (typeof mid === "string") return mid + fit(s, px - textW(mid), true);
  const a = [...String(s)];
  let w = 0, i = 0;
  while (i < a.length && (w += cw(a[i])) <= px) i++;
  if (i === a.length) return a.join("");
  if (!mid) return a.slice(0, i).join("") + "…";
  let h = 0, t = 0, b = a.length;
  for (i = 0; h + cw(a[i]) <= px / 2; i++) h += cw(a[i]);
  while (t + cw(a[b - 1]) <= px / 2) t += cw(a[--b]);
  return a.slice(0, i).join("") + "…" + a.slice(b).join("");
}

/* ---------- 时间线（项目页与工作台共用）：视图（预设窗口、拖动、缩放）、刻度、里程碑与现在线、任务条与占用条 ---------- */
// 预设窗口：相对现在的小时数（近景按现在前后的任务定宽，见 tlFit；全部包住所有任务），每次重画按页面上的“现在”重算。
// 拖动或缩放后视图仅在内存记成相对现在的偏移（TL.v = {a, b}：开始、结束减去现在，秒；不存本机，刷新/切页/后台久置回前台自动归位），宽度不变、随现在往右平移，现在线停在屏幕上原来的位置；
// 点预设恢复按预设定视图，点“回到现在”回到近景视图
const TL_WIN = {near: ["近景", null, null], day: ["24 小时", -6, 18], week: ["7 天", -6 * 24, 24], all: ["全部", null, null]};
const TL_MIN = 1800, TL_MAX = 60 * 86400, TL_AWAY_MS = 5 * 60 * 1000;
// 每页调一次 tlInit：get、set 读写本机存的预设（tl；刷新时清理旧 tlv 并把 all 复位回 near），now() 是页面上的“现在”，all() 给「全部」要包住的 [最早, 最晚]（经 tlSpan 算），
// near() 给近景定宽用的任务 [[开始, 结束, 在跑或推演里排队], …]（经 tlFit 算），draw() 重画
// key：窄屏上图例点开了没有；fw：近景上一次取的宽度档（滞回用，不存本机）；lk/lkt/last/cur：拖动与滚轮缩放平移时的布局锁（#143）；
// wh：滚轮平移缩放中，rz/rzt：窗口缩放中（tlResize）；raf：已排了下一帧；full：下一帧要重画（不只是挪）；seen：上次整张画时图上出现过的画法（只画看得见的行时图例照它）；
// pb：上次画的窗口 {t0, span, k}（k 是左右各多画了几个窗口宽）与 dx：之后只挪没画时绘图区平移了多少像素（#650）；vis/hidAt：后台久置 5 分钟回前台自动归位（#1118）
const TL = {cfg: null, v: null, g: null, d: null, sw: false, raf: 0, full: false, key: false, fw: 0, lk: null, lkt: 0, last: null, cur: null, wh: 0, rz: 0, rzt: 0,
  box: null, seen: null, pb: null, dx: 0, sc: 0, vis: 0, hidAt: 0, cv: null};
function tlInit(cfg) {
  TL.cfg = cfg;
  clearTimeout(TL.lkt); clearTimeout(TL.rzt); TL.lkt = TL.rzt = 0; TL.lk = null; TL.wh = TL.rz = 0; TL.last = null; TL.cur = null; TL.seen = null; TL.pb = null;
  TL.v = null;
  cfg.set("tlv", null);                                                  // 清理历史残留的拖拽偏移缓存，刷新/重开始终回到现在
  if (cfg.get("tl", "near") === "all") cfg.set("tl", "near");            // 「全部」不跨刷新锁住，自动复位回近景（day/week 保留）
  // 拖着、滚着时页面上下滚动（滚轮缩放后接着滚页面）：新滚进视口的行下一帧补画（tlShow 只画看得见的行）
  if (!TL.sc) { TL.sc = 1; document.addEventListener("scroll", () => { if (tlBusy()) tlReq(); }, {capture: true, passive: true}); }
  // 页面退到后台 ≥5 分钟再切回前台且处于手动拖拽态时自动回到现在；短切出去不打断
  if (!TL.vis) {
    TL.vis = 1;
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) { TL.hidAt = Date.now(); return; }
      const hidAt = TL.hidAt; TL.hidAt = 0;
      if (hidAt && Date.now() - hidAt >= TL_AWAY_MS && TL.v != null) tlFollow();
    });
  }
}
// 排下一帧（#650）：同一帧里多次拖动、滚轮只处理一次。full 为假（tlView 平移、缩放）时，拖着平移且上次多画的还够用就只挪不画（tlTick）。
// 页面在后台时 rAF 不触发，用定时器
function tlReq(full = true) {
  if (full) TL.full = true;
  if (TL.raf) return;
  TL.raf = !document.hidden && typeof requestAnimationFrame === "function" ? requestAnimationFrame(tlTick) : setTimeout(tlTick, 16);
}
// 拖着平移（窗口宽度不变）时：上次左右各多画了 k 个窗口宽（TL_OV），挪出去不到它的 TL_OV_USE 就只给绘图区改平移（不重拼、不重排），
// 新露出的一段是已画好的真实内容；用到这一步或缩放了（宽度变了）才重画（借地图瓦片与虚拟滚动的 overscan，#650）
const TL_OV = 1, TL_OV_USE = .7;
// 这一帧画的范围（#650）：拖着平移、窗口宽度与上次画的相同时左右各多画 TL_OV 个窗口宽（k），缩放、静止时 k 为 0。
// {t0, t1} 是看的窗口，[bt0, bt1] 是画的范围；页面按窗口挑要画的东西时（项目页「别的项目」那一行）按 bt0、bt1 挑，tlShow 照同一个画
function tlBuf(r = tlRange()) {
  const span = r.t1 - r.t0, k = (TL.d?.moved || TL.wh) && TL.pb && Math.abs(TL.pb.span - span) <= span * 1e-9 ? TL_OV : 0;
  return {t0: r.t0, t1: r.t1, k, bt0: r.t0 - k * span, bt1: r.t1 + k * span};
}
function tlTick() {
  TL.raf = 0;
  const full = TL.full, pb = TL.pb, box = TL.box;
  TL.full = false;
  if (!full && pb?.k && tlBusy() && box?._tle && box.isConnected && TL.g) {
    const {t0, t1} = tlRange(), span = t1 - t0, sh = t0 - pb.t0;
    if (Math.abs(span - pb.span) <= span * 1e-9 && Math.abs(sh) <= pb.k * span * TL_OV_USE) {
      tlPan(box, -TL.g.PW * sh / span);
      const rg = document.querySelector?.("#tlbar .tl-rng"); if (rg) { rg.textContent = `${ts(t0)} – ${ts(t1)}`; rg.parentElement._tlh = null; }
      return;
    }
  }
  TL.cfg?.draw();
}
function tlPan(box, dx) {
  if (dx === TL.dx) return;
  TL.dx = dx;
  for (const g of box._tlpan || []) dx ? g.setAttribute("transform", `translate(${dx.toFixed(2)},0)`) : g.removeAttribute("transform");
}
// 窗口宽度在变（两页的 resize）：每帧按新宽度画看得见的行，停了 150ms 再整张画一次（#650）
function tlResize() {
  if (innerWidth === TL.rw) return;          // 只有宽度变了才重画：手机工具栏收起、窄屏项目页 iframe 跟内容变高（#660）都只改高度
  TL.rw = innerWidth; TL.rz = 1; tlReq();
  clearTimeout(TL.rzt); TL.rzt = setTimeout(() => { TL.rz = 0; TL.rzt = 0; tlReq(); }, 150);
}
// 拖动/滚轮平移或缩放期间锁住行结构（#143）：行不消失、行高与左栏宽只升不缩，松手或停止滚动后再收紧。两页共用
function tlFrame() { TL.cur = {rows: new Map(), lw: 0, flags: Object.create(null)}; }
function tlLock() {
  clearTimeout(TL.lkt); TL.lkt = 0;
  if (TL.lk) return;
  const s = TL.last;
  TL.lk = s ? {rows: new Map(s.rows), lw: s.lw, flags: Object.assign(Object.create(null), s.flags)}
    : {rows: new Map(), lw: 0, flags: Object.create(null)};
}
function tlUnlock(delay = 0) {
  clearTimeout(TL.lkt); TL.lkt = 0;
  if (!TL.lk) return;
  if (delay > 0) { TL.lkt = setTimeout(() => tlUnlock(0), delay); return; }
  TL.lk = null; TL.wh = 0;
  tlReq();
}
function tlLockFlag(key, val) {
  const on = !!val || !!TL.lk?.flags[key];
  if (on && TL.cur) TL.cur.flags[key] = true;
  if (on && TL.lk) TL.lk.flags[key] = true;
  return on;
}
function tlLockRow(key, h) {
  const out = TL.lk ? Math.max(h, TL.lk.rows.get(key) || 0) : h;
  if (TL.cur) TL.cur.rows.set(key, out);
  if (TL.lk) TL.lk.rows.set(key, out);
  return out;
}
function tlLockLw(lw) {
  const v = Number.isFinite(lw) ? lw : 0;
  const out = TL.lk ? Math.max(v, TL.lk.lw || 0) : v;
  if (TL.cur) TL.cur.lw = out;
  if (TL.lk) TL.lk.lw = out;
  return out;
}
// 「全部」要包住的区间：各起点里最早的、各终点里最晚的；没有数据的一端为 null（tlRange 按现在算）
const tlSpan = (starts, ends) => [starts.length ? Math.min(...starts) : null, ends.length ? Math.max(...ends) : null];
// 近景（Issue #49）：现在线放在左起 1/3，往后包住在跑与排队的任务里最晚的结束、右边留 5%；最晚的离现在超过 90% 分位的 2 倍时算长尾，改取 90% 分位。
// 预计结束不晚于现在的（无估时的预计结束就是现在）说不准，不进分位：否则分位压到现在，往后真有的排队都会被当成长尾截掉。
// 宽度向上取到 TL_FIT.lad 的一档（1 到 24 小时）；放大立即放，缩小要等要的宽度不超过下一档的 85%（TL.fw 记上一档），刷新时不来回跳。
// 没有在跑、排队的（项目暂时没实验）：取最宽的一档，现在线照样在 1/3（−8/+16 小时），不为包住已跑完的任务缩放（Issue #85）
const TL_FIT = {lad: [1, 1.5, 2, 3, 4, 5, 6, 8, 10, 12, 16, 20, 24].map(h => h * 3600), now: 1 / 3, pad: .05, q: .9, tail: 2, shrink: .85};
function tlFit(now, xs) {
  const F = TL_FIT, lad = F.lad, live = xs.filter(x => x[2] && x[1] != null), up = live.map(x => x[1]).filter(t => t > now).sort((a, b) => a - b);
  let W = lad[lad.length - 1];
  if (!live.length) TL.fw = 0;
  else {
    let need = 0;     // 要的宽度
    if (up.length) {
      const q = up[Math.ceil(up.length * F.q) - 1], mx = up[up.length - 1];
      need = ((mx - now <= F.tail * (q - now) ? mx : q) - now) / (1 - F.now - F.pad);
    }
    const k = lad.findIndex(w => w >= need), p = lad.indexOf(TL.fw);
    if (k >= 0) W = lad[k];
    if (p > lad.indexOf(W) && need > F.shrink * lad[p - 1]) W = TL.fw;
    TL.fw = W;
  }
  return {t0: now - F.now * W, t1: now + (1 - F.now) * W};
}
function tlRange() {
  const now = TL.cfg.now();
  if (TL.v) return {t0: now + TL.v.a, t1: now + TL.v.b};
  const m = TL.cfg.get("tl", "near"), mode = TL_WIN[m] ? m : "near";
  if (mode === "near") return tlFit(now, TL.cfg.near());
  if (mode !== "all") { const [, b, a] = TL_WIN[mode]; return {t0: now + b * 3600, t1: now + a * 3600}; }
  const [s, e] = TL.cfg.all();
  const t0 = Math.max(now - TL_MAX + 86400, Math.min(now - 1800, s ?? now)), t1 = Math.max(now + 1800, e ?? now), p = (t1 - t0) * .02;
  return {t0: t0 - p, t1: t1 + p};
}
function tlView(r) {
  const now = TL.cfg.now();
  let span = Math.min(TL_MAX, Math.max(TL_MIN, r.t1 - r.t0)), t0 = r.t0 + (r.t1 - r.t0 - span) / 2;
  t0 = Math.min(now + 30 * 86400 - span, Math.max(now - TL_MAX, t0));     // 往前最多 60 天、往后 30 天
  TL.v = {a: t0 - now, b: t0 + span - now};
  tlReq(false);                                                         // 每帧最多处理一次，拖着、滚着时也是真实内容（#650，见 tlTick）
}
// 拖动、滚轮平移缩放、窗口缩放期间（#650）：每帧照新窗口画，只画视口里看得见的行（上下各多 TL_BAND 像素），其余行留着、停下（松手、滚轮停了 250ms，
// 见 tlUnlock；窗口停了 150ms，见 tlResize）后整张画一次。期间的定时刷新照常画（同样只画看得见的行）
const tlBusy = () => !!(TL.d?.moved || TL.wh || TL.rz);
// 屏幕横坐标 → 时刻（滚轮缩放锚点、双击放大、悬停读数共用）：拖着、滚着时窗口可能已变、这一帧还没画，按 tlRange 换算；否则按上次画的 TL.g
function tlAt(box, cx) { const g = TL.g, r = tlBusy() ? tlRange() : g, b = box.getBoundingClientRect(); return r.t0 + (cx - b.left - g.L) / g.PW * (r.t1 - r.t0); }
// 拖着、滚着时要画的纵向范围（图内坐标，图顶与 box 顶对齐）：看得见的那段（viewBand）上下各多 TL_BAND 像素；拿不到视口高度时整张画
const TL_BAND = 120;
function tlBand(box) {
  const [vt, vb] = viewBand(), top = box.getBoundingClientRect().top;
  return vb > vt && Number.isFinite(top) ? [vt - top - TL_BAND, vb - top + TL_BAND] : null;
}
function tlZoom(f, ta) {
  const r = tlRange();
  ta = ta ?? (r.t0 + r.t1) / 2;
  tlView({t0: ta - (ta - r.t0) * f, t1: ta + (r.t1 - ta) * f});
}
function tlResetView() { clearTimeout(TL.lkt); TL.lkt = 0; TL.lk = null; TL.wh = 0; TL.v = null; }
function tlFollow() { tlResetView(); TL.cfg?.draw(); }
// 时间线右上的按钮；点击由各页的 click 交给 tlClick（data-tl 换预设，data-tz 缩放或回到现在，data-tlkey 窄屏开关图例）
// 缩放 [−][＋] 已撤出主顶栏，移至 #tlkey 下方次级区（支持滚轮/双指/双击，不挤占主顶栏）
function tlBar() {
  const mode = TL.cfg.get("tl", "near"), r = tlRange();
  return (TL.v ? `<span class="sm mut nw hide-sm tl-rng">${ts(r.t0)} – ${ts(r.t1)}</span><button class="btn" data-tz="now">回到现在</button>` : "")
    + `<div class="seg">${Object.entries(TL_WIN).map(([k, v]) => `<button data-tl="${k}" class="${!TL.v && k === mode ? "on" : ""}">${v[0]}</button>`).join("")}</div>`;
}
function tlClick(t) {
  if (t.dataset.tlkey != null) { TL.key = !TL.key; TL.cfg.draw(); }
  else if (t.dataset.tl) { TL.cfg.set("tl", t.dataset.tl); tlFollow(); }
  else if (t.dataset.tz === "now") { TL.cfg.set("tl", "near"); tlFollow(); }
  else tlZoom(t.dataset.tz === "in" ? 0.5 : 2);
}
function tlTicks(t0, t1, n) {
  const st = [10, 15, 30, 60, 120, 180, 360, 720, 1440, 2880, 4320, 10080].find(m => (t1 - t0) / 60 / m <= n) || 20160;
  const d = new Date(t0 * 1000); d.setHours(0, 0, 0, 0);
  const out = [];
  for (let t = d.getTime() / 1000; t <= t1; ) {
    if (t >= t0) out.push(t);
    if (st < 1440) t += st * 60;
    else { const x = new Date(t * 1000); x.setDate(x.getDate() + st / 1440); t = x.getTime() / 1000; }
  }
  return {out, st};
}
// 拖着时盖一层透明的罩子显示抓手光标（#650）：以前给 #tlbox 加类、让里面每个元素都换光标，上万个节点时一开一关各要重算一遍样式（7 天视图约 25ms）
function tlCover(on) {
  if (!on) { TL.cv?.remove?.(); return; }
  if (!TL.cv) { TL.cv = document.createElement("div"); TL.cv.style.cssText = "position:fixed;inset:0;z-index:2147483647;cursor:grabbing;user-select:none;-webkit-user-select:none"; }
  document.body.appendChild(TL.cv);
}
// 拖动平移、⌘/Ctrl＋滚轮或双指捏合缩放、横向滚动平移、双击放大（Shift 缩小）；box 本身不随重画替换，只绑一次
function tlBind(box) {
  if (box._tl) return;
  box._tl = 1;
  const tAt = cx => tlAt(box, cx);
  box.addEventListener("pointerdown", e => {
    if (e.button || !TL.g || e.target.closest("[data-tlall],[data-tz]")) return;
    if (e.pointerType === "mouse") e.preventDefault();   // 阻止鼠标拖动产生下方文本选区；不拦触屏以保留 touch-action: pan-y 纵向滚动
    TL.d = {x: e.clientX, r: tlRange(), moved: false};
  });
  box.addEventListener("pointermove", e => {
    if (!TL.d) return;
    const dx = e.clientX - TL.d.x;
    if (!TL.d.moved) {
      if (Math.abs(dx) < 4) return;
      TL.d.moved = true; box.setPointerCapture(e.pointerId); tlCover(true); hideTip(); tlLock();
    }
    const k = (TL.d.r.t1 - TL.d.r.t0) / TL.g.PW;
    tlView({t0: TL.d.r.t0 - dx * k, t1: TL.d.r.t1 - dx * k});
  });
  const up = () => {
    const moved = !!TL.d?.moved;
    if (moved) { TL.sw = true; setTimeout(() => { TL.sw = false; }, 0); }
    TL.d = null; tlCover(false);
    if (moved) tlUnlock(0);
  };
  box.addEventListener("pointerup", up);
  box.addEventListener("pointercancel", up);
  box.addEventListener("click", e => { if (TL.sw) { e.stopPropagation(); e.preventDefault(); TL.sw = false; } }, true);
  box.addEventListener("wheel", e => {
    if (!TL.g) return;
    const r = tlRange(), span = r.t1 - r.t0;
    if (e.ctrlKey || e.metaKey) {
      e.preventDefault();
      tlLock(); TL.wh = 1;
      tlZoom(Math.exp(Math.max(-1, Math.min(1, e.deltaY * (e.deltaMode ? 0.05 : 0.01)))), tAt(e.clientX));
      tlUnlock(250);
    } else if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
      e.preventDefault();
      tlLock(); TL.wh = 1;
      const k = span / TL.g.PW * (e.deltaMode ? 16 : 1);
      tlView({t0: r.t0 + e.deltaX * k, t1: r.t1 + e.deltaX * k});
      tlUnlock(250);
    }
  }, {passive: false});
  box.addEventListener("dblclick", e => {
    if (!TL.g || e.target.closest("rect.j,[data-tlall],[data-tz]")) return;
    e.preventDefault();
    tlZoom(e.shiftKey ? 2 : 0.5, tAt(e.clientX));
  });
}
const TL_DEFS = `<defs><pattern id="hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
  <line x1="0" y1="0" x2="0" y2="6" stroke="var(--muted)" stroke-width="2.2" stroke-opacity=".55"/></pattern>
  <pattern id="hatch-run" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
  <rect width="6" height="6" fill="var(--muted)" fill-opacity=".22"/><line x1="0" y1="0" x2="0" y2="6" stroke="var(--muted)" stroke-width="2.4" stroke-opacity=".75"/></pattern>
  <pattern id="hatch-bad" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(135)">
  <line x1="0" y1="0" x2="0" y2="6" stroke="var(--bad)" stroke-width="2" stroke-opacity=".42"/></pattern>
  <pattern id="hatchw" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(135)"><rect width="6" height="6" fill="var(--warn)" fill-opacity=".10"/><line x1="0" y1="0" x2="0" y2="6" stroke="var(--warn)" stroke-width="1.8" stroke-opacity=".46"/></pattern></defs>`;
// 画一张时间线：rows [{h 行高, draw(y, h, c) → 绘图区里的 SVG, lab(y, h, c) → 左栏行名与右边距的 SVG（可省）, sep 一组的开头（上面画一条贯通的分隔线，第一行不画）}]，
// c 是坐标换算 {t0, t1, vt0, vt1, W, L, R, PW, narrow, X, cl, win, vwin, seen}；o.markers [{label, ts}] 里程碑（视图之外的在右上角提示），o.seen 收集图上出现了哪些画法（图例只列这些，按可视窗口 vt0/vt1 与 vwin 判定，避免过画缓冲污染），
// 可选的 measure(y, h, c, visible) 先按锁定后的行高计算几何，返回值交给本行 draw。o.under(c, band) 的结果压在各行下面。TL.g 记下布局给拖动、缩放换算。
// 多画（#650）：o.ov = k 时绘图区左右各多画 k 个窗口宽，给 draw、under 的 c 换成多画的范围（t0、t1、L、PW、cl、win 都按它，X 不变；vt0、vt1 仍是看的窗口），
// lab 拿看的窗口。绘图区的东西（刻度、行的 draw、under、里程碑与现在线）各包在裁到绘图区的 <g class="tl-pan"> 里，之后只挪不画时改它们的平移（tlPan）。
// 图分成几块，各包一层 <g data-tp>：裁剪框 cp、刻度线 ax 与刻度字 al、压在下面的 un、每行的 l<序号>（lab）与 r<序号>（draw）、里程碑与现在线 mk、视图外的提示 ms；
// 行的纵向位置、分隔线与组底色是骨架，只随结构签名（总高、左栏宽、各行的键、高与分组）变。o.out 给了就填 {sig, W, H, parts: [[块, 串或 null]], part}：
// o.band（[上, 下]，图内坐标）给了时只画与它相交的行，别的行为 null：带外留着页面上的。o.prev 等于这次的签名时（part 为真）只填各块、返回 null；
// 签名变了照样返回整张，只是带外的行先空着（tlShow 记成没画，之后进了带或松手再补）
function tlSvg(box, rows, o = {}) {
  const {t0, t1} = o.range || tlRange(), now = TL.cfg.now(), seen = o.seen || new Set();
  for (const r of rows) if (r.key) r.h = tlLockRow(r.key, r.h);
  const lw = tlLockLw(o.lw || 0);
  // 左栏缺省宽屏 116、窄屏 82；o.lw 是行名要多宽（项目页按车道名算，#108），在缺省与上限（宽屏 200、不超过整宽的 30%；窄屏 128、不超过 34%）之间取
  const W = Math.max(300, box.clientWidth), narrow = W < 600, L0 = narrow ? 82 : 116, R = narrow ? 8 : 84;
  const L = Math.round(Math.max(L0, Math.min(lw, narrow ? 128 : 200, W * (narrow ? .34 : .3)))), PW = W - L - R;
  TL.g = {L, PW, W, t0, t1};
  const X = t => L + PW * (t - t0) / (t1 - t0);
  const winVis = (a, b) => a != null && b != null && b > t0 && a < t1;
  const c = {t0, t1, vt0: t0, vt1: t1, W, L, R, PW, narrow, X, cl: t => Math.max(L, Math.min(W - R, X(t))), win: winVis, vwin: winVis, seen};
  const k = o.ov || 0, bt0 = t0 - k * (t1 - t0), bt1 = t1 + k * (t1 - t0), xl = X(bt0), xr = X(bt1);
  const cb = !k ? c : {...c, t0: bt0, t1: bt1, L: xl, PW: xr - xl, W: xr + R, cl: t => Math.max(xl, Math.min(xr, X(t))), win: (a, b) => a != null && b != null && b > bt0 && a < bt1};
  const rowGap = (r, i) => !i ? 0 : r.sep ? (o.sepGap ?? 4) : (r.gap ?? 2);
  const bodyH = rows.reduce((acc, r, i) => acc + rowGap(r, i) + r.h, 0);
  const dual = 14 + bodyH + 18 > 400;                     // 高时间线（H > 400）顶部也渲染一行时间刻度，与底部共用 tlTicks
  const top = dual ? 28 : 14, H = top + bodyH + 18, tk = tlTicks(bt0, bt1, Math.min(10, PW / 64) * (1 + 2 * k));
  // 各行的纵向位置与结构签名：不用画行就定得下
  const ys = [];
  let y = top, sig = `${H}|${L}|${o.grpBar ? 1 : 0}`;
  rows.forEach((r, i) => { const g = rowGap(r, i); y += g; ys.push(y); y += r.h; sig += `|${r.key ?? i}:${r.h}:${g}:${r.sep ? 1 : 0}:${r.grp ?? ""}:${r.grpCls ?? ""}`; });
  const bd = !!o.band, part = o.prev === sig, [b0, b1] = o.band || [];
  const tickLab = (x, y, lab, sty, pos) => `<text class="tl-tick tl-tick-${pos}" x="${x}" y="${y}" text-anchor="middle" style="${sty}">${lab}</text>`;
  let ax = "", al = "";
  for (const t of tk.out) {
    const d = new Date(t * 1000), mid = !d.getHours() && !d.getMinutes();
    const lab = mid || tk.st >= 1440 ? tsMD(t) : tsHM(t);
    const sty = mid && tk.st < 1440 ? "fill:var(--fg)" : "";
    ax += `<line x1="${X(t)}" x2="${X(t)}" y1="${top - 2}" y2="${H - 16}" stroke="var(--line)"/>`;
    al += (dual ? tickLab(X(t), top - 6, lab, sty, "top") : "") + tickLab(X(t), H - 3, lab, sty, "bot");
  }
  const vis = (r, i) => !bd || (ys[i] + r.h >= b0 && ys[i] <= b1);
  // 带外也要量端点，跨带的线与传递边判定都依赖整张图。行名和绘图区只拼带内的。
  const measures = rows.map((r, i) => r.measure?.(ys[i], r.h, cb, vis(r, i)));
  const rs = rows.map((r, i) => vis(r, i) ? r.draw(ys[i], r.h, cb, measures[i]) : null);
  const ls = rows.map((r, i) => vis(r, i) ? (r.lab ? r.lab(ys[i], r.h, c) : "") : null);
  const un = o.under ? o.under(cb, o.band) : "";
  const ms = o.markers || [], off = ms.filter(m => m.ts > t1);
  let mk = "", mo = "";
  if (ms.some(m => m.ts >= t0 && m.ts <= t1)) seen.add("marker");
  for (const m of ms) if (m.ts >= bt0 && m.ts <= bt1) mk += `<line x1="${X(m.ts)}" x2="${X(m.ts)}" y1="2" y2="${H - 16}" stroke="var(--fg)" stroke-dasharray="4 3" stroke-opacity=".6"/>
      <text x="${X(m.ts) + 3}" y="9" style="fill:var(--fg)">${esc(m.label)}</text>`;
  if (off.length) mo += `<text x="${W}" y="9" text-anchor="end" style="fill:var(--fg)" ${tip(off.map(m => `${m.label}  ${ts(m.ts)}`).join("\n"))}>${esc(off[0].label)} ${tsMD(off[0].ts)} ›</text>`;
  if (now >= bt0 && now <= bt1) mk += `<line x1="${X(now)}" x2="${X(now)}" y1="2" y2="${H - 16}" stroke="var(--bad)" stroke-width="1.5"/>`;
  if (now >= t0 && now <= t1) seen.add("now");
  else mo += `<text x="${now < t0 ? L : W - R}" y="${H - 3}" text-anchor="${now < t0 ? "start" : "end"}" class="more" data-tz="now" style="fill:var(--accent);cursor:pointer">${now < t0 ? "‹ 现在" : "现在 ›"}</text>`;
  if (TL.cur) { TL.last = TL.cur; TL.cur = null; }
  // 绘图区裁剪：tlclip 是绘图区；刻度字左右各放宽 24（贴边的字不切半）
  const cp = `<clipPath id="tlclip"><rect x="${L}" y="0" width="${PW}" height="${H}"/></clipPath><clipPath id="tlclipw"><rect x="${L - 24}" y="0" width="${PW + 48}" height="${H}"/></clipPath>`;
  const parts = [["cp", cp], ["ax", ax], ["al", al], ["un", un], ...rs.map((s, i) => ["r" + i, s]), ...ls.map((s, i) => ["l" + i, s]), ["mk", mk], ["ms", mo]];
  if (o.out) Object.assign(o.out, {sig, W, H, parts, part});
  if (part) return null;
  const P = (k, s) => `<g data-tp="${k}">${s}</g>`, pan = (s, cl = "tlclip") => `<g clip-path="url(#${cl})"><g class="tl-pan">${s}</g></g>`;
  // 骨架：分隔线与组底色横向铺满（100%），窗口变宽变窄不用重画；一组（同一台主机）或一段不分组的行（到下一条分隔线为止）：先各行行名，再一个裁到绘图区的平移层放各行的 draw
  let body = "", gi = 0;
  for (let i = 0; i < rows.length; ) {
    const grp = rows[i].grp, gy0 = ys[i], i0 = i;
    let labs = "", plots = "";
    for (; i < rows.length && (grp ? rows[i].grp === grp : !rows[i].grp && (i === i0 || !rows[i].sep)); i++) {
      const g = rowGap(rows[i], i);
      if (rows[i].sep && i) { const ln = `<line x1="0" x2="100%" y1="${ys[i] - g / 2}" y2="${ys[i] - g / 2}" stroke="var(--muted)" stroke-opacity=".4"/>`; if (grp && ys[i] > gy0) labs += ln; else body += ln; }
      labs += P("l" + i, ls[i] ?? ""); plots += P("r" + i, rs[i] ?? "");
    }
    if (grp) {
      const cls = rows[i - 1].grpCls ? " " + rows[i - 1].grpCls : "", gy1 = ys[i - 1] + rows[i - 1].h;
      const bg = `<rect class="tl-hbg" x="0" y="${gy0 - 2}" width="100%" height="${gy1 - gy0 + 4}" rx="4"/>`;
      const ind = o.grpBar ? `<rect class="tl-hind" x="1" y="${gy0 + 1}" width="3" height="${Math.max(8, gy1 - gy0 - 2)}" rx="1.5"/>` : "";
      body += `<g class="tl-hgrp${gi % 2 ? " alt" : ""}${cls}">${bg}${ind}${labs}${pan(plots)}</g>`;
      gi++;
    } else body += labs + pan(plots);
  }
  return `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}">${TL_DEFS}${P("cp", cp)}${pan(P("ax", ax))}${pan(P("al", al), "tlclipw")}${pan(P("un", un))}${body}${pan(P("mk", mk))}${P("ms", mo)}</svg>`;
}
// 画进页面：#tlbox 放图（下面接 o.more），#tlkey 放图例，#tlbar 放按钮。o.items(seen) 在画完后调，给图例条目 [[画法, 说明, 样例, 可选悬停详述]]，
// 只列图上出现了的（seen）；里程碑与现在线各页都有，接在最后。
// 只重写变了的块（#650）：结构签名与图下的 o.more 都没变、页面上各块找得到时，逐块比上次写的串，变了才写那一块（窗口变宽只改 svg 的宽与 viewBox）；
// 否则整张写（图与上次写的整串相同就不动，#602）。拖着、滚着时（tlBusy）只画看得见的行，图例照上次整张画的并上这次画的，不会一拖就少几项；
// 拖着平移（tlTick 判宽度没变）时左右各多画 TL_OV 个窗口宽，之后几帧只挪不画
function tlShow(box, rows, o = {}) {
  TL.box = box;
  const busy = tlBusy(), seen = new Set(busy && TL.seen || []), more = o.more || "", out = {}, B = tlBuf(), range = {t0: B.t0, t1: B.t1}, span = B.t1 - B.t0, ov = B.k;
  const ok = !!box._tle && box._tlm === more;
  const html = tlSvg(box, rows, {markers: o.markers, seen, under: o.under, lw: o.lw, sepGap: o.sepGap, grpBar: o.grpBar, range, ov,
    band: busy ? tlBand(box) : null, prev: ok ? box._tls : null, out});
  if (ok && box._tls === out.sig) {
    if (box._tlW !== out.W) { const sv = box._tle.get(""); sv.setAttribute("viewBox", `0 0 ${out.W} ${out.H}`); sv.setAttribute("width", out.W); box._tlW = out.W; }
    for (const [k, s] of out.parts) if (s != null && box._tlp.get(k) !== s) { box._tle.get(k).innerHTML = s; box._tlp.set(k, s); }
  } else if (box._tlh !== html + more) {          // 图没变（开关抽屉、点浮窗）就不动它（#602）；box 换了新的（换页、整块重画）照画
    // 行增减或图下注记变化时也保留 SVG 根，重建内部骨架后重新索引各块。
    const root = box._tle?.get("");
    if (root && root.parentNode === box && MORPH_OK && html) {
      const t = document.createElement("template");
      t.innerHTML = html + more;
      const next = t.content.firstElementChild;
      if (next && next.nodeName.toLowerCase() === "svg") {
        for (const attr of ["viewBox", "width", "height"]) root.setAttribute(attr, next.getAttribute(attr));
        root.replaceChildren(...next.childNodes);
        next.remove();
        while (root.nextSibling) root.nextSibling.remove();
        box.appendChild(t.content);
      } else box.innerHTML = html + more;
    } else box.innerHTML = html + more;
    const sv = box.querySelector?.("svg"), els = [...(box.querySelectorAll?.("[data-tp]") || [])];
    box._tls = out.sig; box._tlm = more; box._tlW = out.W; box._tlp = new Map(out.parts);
    box._tle = sv && els.length === out.parts.length ? new Map([["", sv], ...els.map(e => /** @type {[string, Element]} */ ([e.dataset.tp, e]))]) : null;
    box._tlpan = box._tle ? [...box.querySelectorAll(".tl-pan")] : null;
    box._tlh = box._tle ? null : html + more;     // 找得到各块时以后逐块比，不再留整串
    TL.dx = 0;
  }
  tlPan(box, 0);                                   // 新画的按这次的窗口，平移归零
  TL.pb = {t0: range.t0, span, k: ov};
  TL.seen = seen;                                  // 忙时 seen 从上次的并起，只增不减；静下来整张画时换成这次的
  const items = [...(o.items ? o.items(seen) : []),
    ["marker", "里程碑", tlSw(`<line x1="6" x2="6" y1="0" y2="12" stroke="var(--fg)" stroke-dasharray="4 3" stroke-opacity=".6"/>`, 12)],
    ["now", "现在", tlSw(`<line x1="6" x2="6" y1="0" y2="12" stroke="var(--bad)" stroke-width="1.5"/>`, 12)]];
  const key = document.getElementById("tlkey");
  if (key) {
    const zoomSeg = `<div class="seg tl-zoom" role="group" aria-label="缩放时间线"><button type="button" data-tz="out" ${tip("缩小（看更长）")}>−</button><button type="button" data-tz="in" ${tip("放大")}>＋</button></div>`;
    const h = `<div class="tlkey-row"><button class="btn tlkey-b" data-tlkey>${TL.key ? "收起图例" : "图例"}</button><div class="tlkey-l">${items.filter(([k]) => seen.has(k)).map(([, t, sw, h]) => `<span${h ? " " + tip(h) : ""}>${sw}${t}</span>`).join("")}
      <span class="mut ops">拖动平移 · ⌘/Ctrl＋滚轮或双指捏合缩放 · 双击放大，Shift＋双击缩小</span></div>${zoomSeg}</div>`;
    if (key._tlh !== h) key.innerHTML = key._tlh = h;     // 拖着时每帧都调：没变不写
    key.classList.toggle("open", TL.key);
  }
  const bar = document.getElementById("tlbar");
  if (bar) {
    const h = (o.pre || "") + tlBar();
    if (bar._tlh !== h) { morphHtml(bar, h); bar._tlh = h; }
  }
  return seen;
}
const tlSw = (svg, w = 22) => `<svg width="${w}" height="12" viewBox="0 0 ${w} 12">${svg}</svg>`;     // 图例里的小样例
// 项目顶栏主色圆点（总览嵌入顶栏与项目独立页顶栏共用，#1091）：统一安全颜色校验/转义、提示文字与无障碍属性
function projectColorDot(color) {
  const c = typeof color === "string" ? color.trim() : "";
  if (!c) return "";
  const safe = /^#[0-9a-f]{3}(?:[0-9a-f]{3})?$/i.test(c) || /^var\(--[a-z0-9-]+\)$/i.test(c) ? c : "";
  return safe ? `<span class="pcol-dot" style="background:${esc(safe)}" ${tip("项目主色（与总览一致）")} aria-hidden="true"></span>` : "";
}
// 任务条（图例的样例也用它，保证和图上一样）。st：done / running / queued / pool_plan / failed / stopped；hold 占位任务画斜纹；other 为 true 时画无归属中性灰斜纹，为成员名字符串时自动取成员稳定色实色绘制；frac 运行中填色到哪；a 附加属性（class、提示）；self 为 true 时对正常态任务条施加本人轻量结构强调（左端满饱和 3px 实色竖杠 + 更清晰轮廓，不降他人透明度，#1255）
function jobBar(st, hold, x, y, w, h, c, frac = 0, a = "", other = /** @type {boolean | string} */ (false), self = false) {
  if (hold) return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="url(#hatch)" stroke="${st === "running" ? "var(--fg)" : "var(--muted)"}"
    stroke-width="${st === "running" ? 1.3 : 1}" stroke-dasharray="${st === "queued" || st === "pool_plan" ? "3 2" : "none"}" ${a}/>`;
  if (other === true) {
    if (st === "running") return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="var(--muted)" fill-opacity=".10"/>
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="url(#hatch)"/>
      <rect x="${x}" y="${y}" width="${Math.min(w, Math.max(2, w * frac))}" height="${h}" rx="3" fill="url(#hatch-run)"/>
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="transparent" stroke="var(--fg)" stroke-opacity=".72" stroke-width="1.3" ${a}/>`;
    if (st === "queued" || st === "pool_plan") return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="var(--muted)" fill-opacity=".06"/>
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="url(#hatch)" fill-opacity=".78" stroke="var(--muted)" stroke-opacity=".75" stroke-width="1" stroke-dasharray="3 2" ${a}/>`;
    return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="var(--muted)" fill-opacity=".16"/>
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="url(#hatch)" stroke="var(--muted)" stroke-opacity=".55" stroke-width="1" ${a}/>`;
  }
  if (typeof other === "string" && other.trim() && (!c || c === "var(--muted)" || c === "var(--faint)")) {
    c = personColor(other);
  }
  if (st === "failed") {
    const bar = w >= 6 ? `<rect x="${x}" y="${y}" width="2.5" height="${h}" rx="1.5" fill="var(--bad)"/>` : "";
    return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="var(--bad)" fill-opacity=".14"/>
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="url(#hatch-bad)"/>${bar}
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="transparent" stroke="var(--bad)" stroke-width="1.4" ${a}/>`;
  }
  if (st === "stopped") {
    const bar = w >= 6 ? `<rect x="${x}" y="${y}" width="2.5" height="${h}" rx="1.5" fill="var(--warn)"/>` : "";
    return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="var(--warn)" fill-opacity=".08"/>
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="url(#hatchw)"/>${bar}
      <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="transparent" stroke="var(--warn)" stroke-width="1.3" stroke-dasharray="4 2" ${a}/>`;
  }
  const sw = self ? Math.min(3, Math.max(0, w)) : 0;
  const srx = sw > 0 ? Math.min(1.5, sw / 2) : 0;
  const selfBar = sw > 0 ? `<rect class="tl-self-bar" x="${x}" y="${y}" width="${sw}" height="${h}" rx="${srx}" fill="${c}" style="pointer-events:none"/>` : "";
  const selfGap = sw >= 2.5 && w >= 6 ? `<rect class="tl-self-gap" x="${x + sw}" y="${y + 1}" width="1" height="${Math.max(1, h - 2)}" fill="var(--card)" fill-opacity=".68" style="pointer-events:none"/>` : "";
  if (st === "running") return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="${c}" fill-opacity="${self ? ".34" : ".28"}"/>
    <rect x="${x}" y="${y}" width="${Math.min(w, Math.max(2, w * frac))}" height="${h}" rx="3" fill="${c}"/>${selfBar}${selfGap}
    <rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="transparent" stroke="var(--fg)" stroke-width="${self ? 1.5 : 1.3}" ${a}/>`;
  if (st === "pool_plan") return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="${c}" fill-opacity="${self ? ".22" : ".14"}" stroke="${c}" stroke-opacity="${self ? ".95" : ".8"}"${self ? ` stroke-width="1.2"` : ""} stroke-dasharray="3 2" ${a}/>${selfBar}`;
  if (st === "queued") return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="${c}" fill-opacity="${self ? 0.28 : 0.2}" stroke="${c}" stroke-opacity="${self ? ".9" : ".55"}"${self ? ` stroke-width="1.2"` : ""} ${a}/>${selfBar}`;
  return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="3" fill="${c}" fill-opacity="0.85"${self ? ` stroke="var(--fg)" stroke-opacity=".45" stroke-width="1.1"` : ""} ${a}/>${selfBar}${selfGap}`;
}
// 重叠的条分到几道（先开始的先占道；同起点按结束时间与名字稳定排序），各条写上道号 k；返回道数。按全部任务调用，道号不随视图平移跳动（#143）
function occEnd(x, now = TL?.cfg?.now?.() ?? D?.generated ?? 0) {
  if (typeof x?.t1 === "number" && Number.isFinite(x.t1)) return x.t1;
  const t0 = typeof x?.t0 === "number" && Number.isFinite(x.t0) ? x.t0 : now;
  return Math.max(t0, now);
}
function occTimeText(x, now = TL?.cfg?.now?.() ?? D?.generated ?? 0) {
  if (typeof x?.t1 === "number" && Number.isFinite(x.t1)) return `${ts(x.t0)} → ${ts(x.t1)}（${dur(x.t1 - x.t0)}）`;
  const end = occEnd(x, now), t0 = typeof x?.t0 === "number" && Number.isFinite(x.t0) ? x.t0 : end;
  return `${ts(t0)} → 至今（已跑 ${dur(Math.max(0, end - t0))}，暂无预计结束）`;
}
// 全站唯一成员稳定无碰撞配色（#455、#1110、#1235、#1251、#1266）：与 config.py:PALETTE 严格同源 24 色感知高对比序列
// （前 12 黄金主色两两 Lab ΔE >= 26.7、前 8 色 >= 30.8、前 11 色仅 1 个绿色；第 13–24 扩展区分色浅/深双主题清晰且远离中性灰与警示红，全 24 色两两 ΔE >= 23.3）；
// 优先消费后端下发的脱敏无碰撞 person_colors，离线/旧快照走与后端同源的活跃优先两阶段无碰撞兜底分配
const PRIMARY_PALETTE_SIZE = 12;
const MEMBER_PALETTE = [
  "#2563EB", "#E86A17", "#7C4DFF", "#139C6E", "#D83A84", "#C8920A",
  "#0694B3", "#8D5524", "#B832C9", "#3B5298", "#E07A9A", "#6B8E23",
  "#4C94EE", "#D08E7C", "#10827C", "#8E3A76", "#16B234", "#A694D0",
  "#88464C", "#A6A064", "#7040A6", "#106A22", "#E870E2", "#5E5E1C",
];
/** @type {Record<string, string>} 可删（2027-06-01 后可删）：旧色板到当前唯一 24 色板的 1:1 迁移映射，防离线旧快照新旧色混打近色 */
const _LEGACY_PALETTE_MAP = {
  "#7F77DD": "#7C4DFF", "#1D9E75": "#139C6E", "#D85A30": "#E86A17", "#378ADD": "#2563EB",
  "#D4537E": "#D83A84", "#BA7517": "#8D5524", "#639922": "#6B8E23", "#0F9D9A": "#0694B3",
  "#0E8A9B": "#0694B3", "#9B5DE5": "#B832C9", "#C89B14": "#C8920A", "#E05A6D": "#E07A9A",
  "#2E7DD1": "#2563EB", "#E06D2B": "#E86A17", "#7C5CE0": "#7C4DFF", "#169C72": "#139C6E",
  "#D44A86": "#D83A84", "#C78A16": "#C8920A", "#0C8FA8": "#0694B3", "#B84A39": "#8D5524",
  "#4F5BD5": "#3B5298", "#9A6324": "#8D5524", "#A948B8": "#B832C9",
};
const _PERSON_SKIP_NAMES = new Set(["公共", "*", "其他成员", "他人", "其他/已退池"]);
const _PERSON_FB_CACHE = {
  d: /** @type {any} */ (null),
  ev: /** @type {any} */ (null),
  occ: /** @type {any} */ (null),
  pc: /** @type {any} */ (null),
  diskColors: /** @type {any} */ (null),
  /** @type {Record<string, string>} */ map: {},
  /** @type {Set<string>} */ reserved: new Set(),
  /** @type {Map<string, string>} */ dyn: new Map(),
};
/** @param {unknown} val @returns {string | null} */
function _vividHexColor(val) {
  const s = typeof val === "string" ? val.trim() : "";
  if (!/^#[0-9a-fA-F]{6}$/.test(s)) return null;
  const up = s.toUpperCase();
  if (up === "#888780") return null;
  const r = parseInt(up.slice(1, 3), 16), g = parseInt(up.slice(3, 5), 16), b = parseInt(up.slice(5, 7), 16);
  return Math.max(r, g, b) - Math.min(r, g, b) >= 28 ? up : null;
}
/** @param {unknown} val @returns {string | null} */
function _migratePaletteHex(val) {
  const col = _vividHexColor(val);
  return col ? (_LEGACY_PALETTE_MAP[col] || col) : null;
}
/** @param {string} a @param {string} b */
function _cmpPersonName(a, b) {
  const al = a.toLowerCase(), bl = b.toLowerCase();
  return al < bl ? -1 : al > bl ? 1 : a < b ? -1 : a > b ? 1 : 0;
}
/**
 * 离线/旧快照无碰撞人员配色表（与后端 config.resolve_person_colors 同源算法，#1251、#1266）：
 * 1) priority 中的活跃成员排在休眠成员之前，优先保留/占满前 12 黄金高对比主色；
 * 2) 休眠成员保留不冲突稳定色或分配剩余色（24 人内严格 0 碰撞）；
 * 3) 超 24 色全满时按 (activeCounts, totalCounts) 优先复用休眠成员色，避免与同屏活跃成员撞色。
 * @param {Iterable<string>} names
 * @param {Record<string, string> | null} [existing]
 * @param {Iterable<string>} [reserved]
 * @param {Iterable<string>} [priority]
 * @returns {Record<string, string>}
 */
function buildPersonColorFallback(names, existing = null, reserved = [], priority = []) {
  /** @type {Set<string>} */
  const pool = new Set();
  for (const raw of names || []) {
    const s = typeof raw === "string" ? raw.trim() : String(raw || "").trim();
    if (s && !_PERSON_SKIP_NAMES.has(s)) pool.add(s);
  }
  /** @type {Set<string>} */
  const resSet = new Set();
  for (const raw of reserved || []) {
    const col = _migratePaletteHex(raw);
    if (col) resSet.add(col);
  }
  /** @type {Map<string, string>} */
  const exByCf = new Map();
  if (existing && typeof existing === "object") {
    for (const k of Object.keys(existing).sort(_cmpPersonName)) {
      const ks = k.trim();
      if (!ks || _PERSON_SKIP_NAMES.has(ks)) continue;
      const col = _migratePaletteHex(existing[k]);
      if (col && !exByCf.has(ks.toLowerCase())) exByCf.set(ks.toLowerCase(), col);
      pool.add(ks);
    }
  }
  /** @type {Set<string>} */
  const prioCf = new Set();
  for (const raw of priority || []) {
    const s = typeof raw === "string" ? raw.trim() : String(raw || "").trim();
    if (s && !_PERSON_SKIP_NAMES.has(s)) prioCf.add(s.toLowerCase());
  }
  const ordered = [...pool].sort(_cmpPersonName);
  /** @type {string[]} */
  const active = [];
  /** @type {string[]} */
  const dormant = [];
  /** @type {Set<string>} */
  const seenCf = new Set();
  for (const nm of ordered) {
    const cf = nm.toLowerCase();
    if (seenCf.has(cf)) continue;
    seenCf.add(cf);
    if (prioCf.has(cf)) active.push(cf);
    else dormant.push(cf);
  }
  const primary = MEMBER_PALETTE.slice(0, PRIMARY_PALETTE_SIZE);
  const extSet = new Set(MEMBER_PALETTE.slice(PRIMARY_PALETTE_SIZE));
  /** @type {Set<string>} */
  const dormantEx = new Set();
  for (const cf of dormant) {
    const ec = exByCf.get(cf);
    if (ec) dormantEx.add(ec);
  }
  /** @type {Map<string, string>} */
  const cfColor = new Map();
  /** @type {Set<string>} */
  const used = new Set();
  /** @type {Map<string, number>} */
  const counts = new Map();
  /** @type {Map<string, number>} */
  const activeCounts = new Map();
  for (const c of resSet) { counts.set(c, 1); activeCounts.set(c, 1); }
  const bump = (/** @type {string} */ col, /** @type {boolean} */ isActive) => {
    used.add(col);
    counts.set(col, (counts.get(col) || 0) + 1);
    if (isActive) activeCounts.set(col, (activeCounts.get(col) || 0) + 1);
  };
  const pickFrom = (/** @type {string[]} */ pal, /** @type {Set<string> | null} */ softAvoid) => {
    let picked = softAvoid ? pal.find(c => !used.has(c) && !resSet.has(c) && !softAvoid.has(c)) : undefined;
    if (!picked) picked = pal.find(c => !used.has(c) && !resSet.has(c));
    if (picked) return picked;
    let bestC = pal[0];
    let bestAct = activeCounts.get(bestC) || 0;
    let bestTot = counts.get(bestC) || 0;
    for (const c of pal) {
      const a = activeCounts.get(c) || 0;
      const t = counts.get(c) || 0;
      if (a < bestAct || (a === bestAct && t < bestTot)) {
        bestAct = a; bestTot = t; bestC = c;
      }
    }
    return bestC;
  };
  // 活跃成员阶段 1a：优先保留已在前 12 黄金主色（或非扩展色）中的未冲突稳定色
  for (const cf of active) {
    const ec = exByCf.get(cf);
    if (ec && !extSet.has(ec) && !used.has(ec) && !resSet.has(ec)) { cfColor.set(cf, ec); bump(ec, true); }
  }
  // 活跃成员阶段 2a：前 12 黄金主色仍有空位时优先分配（含位于扩展色者的升级）
  /** @type {string[]} */
  const remActive = [];
  for (const cf of active) {
    if (cfColor.has(cf)) continue;
    if (primary.some(c => !used.has(c) && !resSet.has(c))) {
      const picked = pickFrom(primary, dormantEx);
      cfColor.set(cf, picked);
      bump(picked, true);
    } else remActive.push(cf);
  }
  // 活跃成员阶段 1b & 2b：前 12 满后先保留扩展稳定色，再从 24 色分配
  for (const cf of remActive) {
    const ec = exByCf.get(cf);
    if (ec && !used.has(ec) && !resSet.has(ec)) { cfColor.set(cf, ec); bump(ec, true); }
  }
  for (const cf of remActive) {
    if (cfColor.has(cf)) continue;
    const picked = pickFrom(MEMBER_PALETTE, null);
    cfColor.set(cf, picked);
    bump(picked, true);
  }
  // 休眠成员阶段 1 & 2：先保留不冲突稳定色，再从 24 色分配（满色优先复用休眠色）
  for (const cf of dormant) {
    const ec = exByCf.get(cf);
    if (ec && !used.has(ec) && !resSet.has(ec)) { cfColor.set(cf, ec); bump(ec, false); }
  }
  for (const cf of dormant) {
    if (cfColor.has(cf)) continue;
    const picked = pickFrom(MEMBER_PALETTE, null);
    cfColor.set(cf, picked);
    bump(picked, false);
  }
  /** @type {Record<string, string>} */
  const out = {};
  for (const nm of ordered) out[nm] = cfColor.get(nm.toLowerCase()) || MEMBER_PALETTE[0];
  return out;
}
/** @param {Set<string>} target @param {unknown} val */
function _addSnapPerson(target, val) {
  if (typeof val === "string") {
    const s = val.trim();
    if (s && !_PERSON_SKIP_NAMES.has(s)) target.add(s);
  }
}
/** @param {Set<string>} target @param {any} occ */
function _collectOccPeopleJs(target, occ) {
  if (!occ || typeof occ !== "object") return;
  for (const rows of Object.values(occ)) {
    if (!Array.isArray(rows)) continue;
    for (const r of rows) _addSnapPerson(target, r?.person);
  }
}
/** @param {string} s @returns {string | null} */
function _parentPersonColor(s) {
  try {
    const pw = typeof window !== "undefined" && window.parent && window.parent !== window ? /** @type {any} */ (window.parent) : null;
    const c = pw?.D?.person_colors?.[s] || (typeof pw?.knownPersonColor === "function" ? pw.knownPersonColor(s) : null);
    return typeof c === "string" && c ? c : null;
  } catch (e) {
    return null;
  }
}
/** @returns {typeof _PERSON_FB_CACHE} */
function _ensurePersonFallbackCache() {
  const dRef = typeof D !== "undefined" ? D : null;
  const evRef = typeof EV !== "undefined" ? EV : null;
  const occRef = typeof OCC_FULL !== "undefined" ? OCC_FULL?.occ || null : null;
  const pcRef = dRef?.person_colors || null;
  const dkRef = dRef?.disk?.colors || null;
  if (_PERSON_FB_CACHE.d === dRef && _PERSON_FB_CACHE.ev === evRef && _PERSON_FB_CACHE.occ === occRef
      && _PERSON_FB_CACHE.pc === pcRef && _PERSON_FB_CACHE.diskColors === dkRef) {
    return _PERSON_FB_CACHE;
  }
  /** @type {Set<string>} */
  const names = new Set();
  /** @type {Set<string>} */
  const priority = new Set();
  /** @type {Record<string, string>} */
  const existing = {};
  /** @type {Set<string>} */
  const reserved = new Set();
  const addActive = (/** @type {unknown} */ val) => { _addSnapPerson(names, val); _addSnapPerson(priority, val); };
  const addExisting = (/** @type {any} */ src) => {
    if (!src || typeof src !== "object") return;
    for (const [k, v] of Object.entries(src)) {
      if (typeof v === "string" && !existing[k]) existing[k] = v;
    }
  };
  addExisting(pcRef);
  if (typeof OCC_FULL !== "undefined") addExisting(OCC_FULL?.person_colors);
  addExisting(evRef?.person_colors);
  addExisting(dkRef);
  if (dRef && typeof dRef === "object") {
    // 项目单页（有 schema/groups）在离线兜底时避开本页项目主色与计划项组色，防近色/撞色
    if (dRef.schema != null) {
      const pc = _migratePaletteHex(dRef.project_color);
      if (pc) reserved.add(pc);
      for (const g of Array.isArray(dRef.groups) ? dRef.groups : []) {
        const gc = _migratePaletteHex(g?.color);
        if (gc) reserved.add(gc);
      }
    }
    for (const h of Array.isArray(dRef.hosts) ? dRef.hosts : []) {
      _addSnapPerson(names, h?.holder);
      _addSnapPerson(names, h?.borrow?.by);
      const st = h?.status;
      if (st && typeof st === "object") {
        for (const k of ["running", "external", "waiting", "plan", "gpu_procs"]) {
          const val = st[k];
          const rows = Array.isArray(val) ? val : (k === "plan" && Array.isArray(val?.lanes) ? val.lanes : []);
          for (const row of rows) {
            addActive(row?.person);
            addActive(row?.pos?.behind_person);
          }
        }
      }
    }
    _collectOccPeopleJs(names, dRef.occ);
    _collectOccPeopleJs(priority, dRef.occ);
    if (dRef.proj_meta && typeof dRef.proj_meta === "object") {
      for (const m of Object.values(dRef.proj_meta)) addActive(/** @type {any} */ (m)?.person);
    }
    for (const p of Array.isArray(dRef.sched?.projects) ? dRef.sched.projects : []) {
      _addSnapPerson(names, p?.person);
      if (p?.gpu_active || (p?.cards || 0) > 0 || (p?.queued || 0) > 0 || (p?.waiting || 0) > 0 || (p?.use || 0) > 0) {
        addActive(p?.person);
      }
    }
    for (const p of Array.isArray(dRef.pool?.pools) ? dRef.pool.pools : []) {
      for (const r of Array.isArray(p?.user_stats) ? p.user_stats : []) {
        _addSnapPerson(names, r?.name); _addSnapPerson(names, r?.user);
        if (r?.active || (r?.running || 0) > 0 || (r?.queued || 0) > 0 || (r?.gpus || 0) > 0) {
          addActive(r?.name || r?.user);
        }
      }
      for (const m of Array.isArray(p?.members) ? p.members : []) _addSnapPerson(names, m);
      for (const w of Array.isArray(p?.queue?.items) ? p.queue.items : []) {
        addActive(w?.person);
        addActive(w?.pos?.behind_person);
      }
    }
    for (const cp of Array.isArray(dRef.colab_pools) ? dRef.colab_pools : []) {
      _addSnapPerson(names, cp?.owner);
      for (const m of Array.isArray(cp?.members) ? cp.members : []) _addSnapPerson(names, m);
      for (const ms of Array.isArray(cp?.member_stats) ? cp.member_stats : []) {
        _addSnapPerson(names, ms?.user);
        if (ms?.active || (ms?.running || 0) > 0 || (ms?.queued || 0) > 0) addActive(ms?.user);
      }
    }
    if (dRef.disk && typeof dRef.disk === "object") {
      _addSnapPerson(names, dRef.disk.person);
      for (const o of Array.isArray(dRef.disk.owners) ? dRef.disk.owners : []) {
        if (o?.person && !o?.public) _addSnapPerson(names, o?.name);
      }
      for (const bp of Array.isArray(dRef.disk.by_person) ? dRef.disk.by_person : []) _addSnapPerson(names, bp?.name);
    }
    for (const s of Array.isArray(dRef.fleet?.servers) ? dRef.fleet.servers : []) {
      _addSnapPerson(names, s?.holder);
      _addSnapPerson(names, s?.borrow?.by);
    }
  }
  _collectOccPeopleJs(names, occRef);
  _collectOccPeopleJs(priority, occRef);
  _collectOccPeopleJs(names, evRef?.occ);
  _collectOccPeopleJs(priority, evRef?.occ);
  _PERSON_FB_CACHE.d = dRef;
  _PERSON_FB_CACHE.ev = evRef;
  _PERSON_FB_CACHE.occ = occRef;
  _PERSON_FB_CACHE.pc = pcRef;
  _PERSON_FB_CACHE.diskColors = dkRef;
  _PERSON_FB_CACHE.reserved = reserved;
  _PERSON_FB_CACHE.map = buildPersonColorFallback(names, existing, reserved, priority);
  _PERSON_FB_CACHE.dyn = new Map();
  return _PERSON_FB_CACHE;
}
/**
 * 查询已登记人员的确定性配色（不含未登记陌生名的动态兜底，供头像、共享盘目录等未认领项需回退中性灰/默认色的场景复用，#1251）。
 * 无 person_colors 的离线旧快照统一让 D.disk.colors 经 buildPersonColorFallback 完成迁移与防碰撞消解后再返回，彻底避免旧色迁撞。
 * @param {unknown} name
 * @returns {string | null}
 */
function knownPersonColor(name) {
  const s = typeof name === "string" ? name.trim() : String(name || "").trim();
  if (!s) return null;
  if (typeof D !== "undefined" && D?.person_colors?.[s]) return D.person_colors[s];
  if (typeof OCC_FULL !== "undefined" && OCC_FULL?.person_colors?.[s]) return OCC_FULL.person_colors[s];
  if (typeof OCC_PLAN !== "undefined" && OCC_PLAN?.person_colors?.[s]) return OCC_PLAN.person_colors[s];
  if (typeof EV !== "undefined" && EV?.person_colors?.[s]) return EV.person_colors[s];
  const pCol = _parentPersonColor(s);
  if (pCol) return pCol;
  if (typeof D !== "undefined" && D?.disk?.colors?.[s]) {
    const cache = _ensurePersonFallbackCache();
    return cache.map[s] || _migratePaletteHex(D.disk.colors[s]) || D.disk.colors[s];
  }
  return null;
}
function personColor(name, idx = 0) {
  const s = typeof name === "string" ? name.trim() : String(name || "").trim();
  if (!s) return MEMBER_PALETTE[Math.max(0, Number(idx) || 0) % MEMBER_PALETTE.length];
  const known = knownPersonColor(s);
  if (known) return known;
  const cache = _ensurePersonFallbackCache();
  if (cache.map[s]) return cache.map[s];
  const low = s.toLowerCase();
  if (cache.dyn.has(low)) return /** @type {string} */ (cache.dyn.get(low));
  // 独立单点兜底：按确定性哈希首选槽线性探测未用色（避开本页保留色），24 人以内绝不撞同色
  let h = 0;
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
  /** @type {Map<string, number>} */
  const counts = new Map();
  for (const c of cache.reserved) counts.set(c, (counts.get(c) || 0) + 1);
  for (const c of Object.values(cache.map)) counts.set(c, (counts.get(c) || 0) + 1);
  for (const c of cache.dyn.values()) counts.set(c, (counts.get(c) || 0) + 1);
  const start = h % MEMBER_PALETTE.length;
  let picked = "";
  for (let step = 0; step < MEMBER_PALETTE.length; step++) {
    const cand = MEMBER_PALETTE[(start + step) % MEMBER_PALETTE.length];
    if (!counts.has(cand)) { picked = cand; break; }
  }
  if (!picked) {
    picked = MEMBER_PALETTE[start];
    let best = counts.get(picked) || 0;
    for (let step = 0; step < MEMBER_PALETTE.length; step++) {
      const cand = MEMBER_PALETTE[(start + step) % MEMBER_PALETTE.length];
      const n = counts.get(cand) || 0;
      if (n < best) { best = n; picked = cand; }
    }
  }
  cache.dyn.set(low, picked);
  return picked;
}
function poolMemColor(name, idx = 0) {
  return personColor(name, idx);
}
// 他人任务/占用/排队的成员显示名与成员色（#1187/#1235 唯一实现）：仅消费白名单 person 文本，调用方负责 HTML 转义；绝不作账号键、项目链接或展开依据
function otherPersonName(x) {
  return typeof x?.person === "string" && x.person.trim() ? x.person.trim() : "";
}
function otherPersonColor(x, fallback = "var(--faint)") {
  const p = otherPersonName(x);
  return p ? personColor(p) : fallback;
}
// 他人任务纯数值进度校验（#1235 唯一实现，jobsTable 与 hostWorkSec 共用）：仅接受有限非负 [done, total] 且 total > 0
function otherProgSteps(j) {
  const ps = j?.prog_steps;
  if (!Array.isArray(ps) || ps.length < 2) return null;
  const d = ps[0], t = ps[1];
  if (typeof d !== "number" || typeof t !== "number" || !Number.isFinite(d) || !Number.isFinite(t) || d < 0 || t <= 0) return null;
  return [d, t];
}
function otherJobLabel(x, kind = "occ") {
  const p = otherPersonName(x);
  if (kind === "run") return p ? `${p} · 运行中` : "他人占用";
  if (kind === "wait") return p ? `${p} · 排队` : "他人排队";
  if (kind === "host_excl") return p ? `${p} · 整机独占` : "他人整机独占";
  return p || "他人占用";
}
// 排队屏障阻挡摘要（#1187 唯一实现，waitingTable / rankTip / hostWorkSec 共用）：仅展示预计时间，不承诺准点放行
function behindDesc(pos, projNameFn = null) {
  if (!pos || typeof pos !== "object") return "";
  const hasBehind = Array.isArray(pos.behind) && pos.behind.length > 0;
  const person = otherPersonName({person: pos.behind_person});
  if (!hasBehind && !person) return "";
  const ownProj = hasBehind && pos.behind[0] ? String(pos.behind[0]) : "";
  const gpuN = Number.isInteger(pos.behind_gpu_n) && pos.behind_gpu_n > 0 ? pos.behind_gpu_n : null;
  const until = typeof pos.behind_until === "number" && Number.isFinite(pos.behind_until) ? pos.behind_until : null;
  let who = "";
  if (ownProj) {
    const pLbl = typeof projNameFn === "function" ? projNameFn(ownProj) : ownProj;
    const jNm = pos.behind[1] ? ` 的 ${pos.behind[1]}` : "";
    who = `${pLbl}${jNm}`;
  } else if (person) {
    who = gpuN ? `${person} 的 ${gpuN} 卡任务` : `${person} 的任务`;
  } else {
    who = gpuN ? `他人 ${gpuN} 卡任务` : (hasBehind && pos.behind[1] ? String(pos.behind[1]) : "他人任务");
  }
  return until != null ? `${who}（预计 ${tsHM(until)} 放行）` : who;
}
function tlPack(items) {
  const ends = [];
  const ord = [...items].sort((a, b) => (a.t0 - b.t0) || (occEnd(a) - occEnd(b)) || String(a.id ?? a.n ?? "").localeCompare(String(b.id ?? b.n ?? "")));
  for (const x of ord) {
    let k = ends.findIndex(e => e <= x.t0 + 1);
    if (k < 0) { k = ends.length; ends.push(0); }
    ends[k] = occEnd(x); x.k = k;
  }
  return Math.max(1, ends.length);
}
// 单行道数与行高布局（#178）：totalN 是全量分道数；cap 是该行上限（不超过整行高度 maxH 按 minStep 放得下的道数）。
// 1..hi 道用舒适步长（base + step*(n-1)，封顶 softH）；超 hi 道压细到 minStep（如 8px），总高封顶 maxH。totalN > cap 时 over=true，多出来的在最后一道经 tlOverflow 聚合，不叠在同一位置
const OCC_CARD_LAY = {base: 15, step: 10, hi: 3, softH: 32, maxH: 44, pad: 2, minStep: 7, cap: 6};
const OCC_OTHER_LAY = {base: 16, step: 10, hi: 4, softH: 44, maxH: 52, pad: 2, minStep: 8, cap: 6};
function tlRowLayout(totalN, o) {
  const pad = o.pad ?? 4, ms = o.minStep || 8, hi = o.hi || 4;
  const cap = Math.max(1, Math.min(o.cap || 6, Math.floor((o.maxH - pad) / ms)));
  const n = Math.max(1, Math.min(totalN || 1, cap)), over = cap >= 2 && totalN > cap;
  const soft = o.softH ?? (o.base + o.step * (hi - 1));
  const h = n <= hi ? Math.min(soft, o.base + o.step * (n - 1)) : Math.min(o.maxH, Math.max(soft, pad + ms * n));
  return {n, total: Math.max(1, totalN || 1), cap, over, h, pad};
}
// 溢出到最后一道（k >= cap - 1）的可见条按像素区间合并成互不相交的簇：单条照常画，多条合成「+N 个」聚合条（tlMoreBar），任何时候不重叠（#178）
function tlOverflow(items, c, gap = 1) {
  const xs = items.map(x => {
    const xa = c.cl(x.t0), xe = Math.max(xa + 1.5, c.cl(occEnd(x)) - gap);
    return {x, xa, xe};
  }).sort((a, b) => (a.xa - b.xa) || (a.xe - b.xe));
  const cs = [];
  for (const it of xs) {
    const m = cs[cs.length - 1];
    if (m && it.xa < m.xe + 1) { m.xe = Math.max(m.xe, it.xe); m.items.push(it.x); }
    else cs.push({xa: it.xa, xe: it.xe, items: [it.x]});
  }
  return cs;
}
function tlMoreBar(xa, y, w, h, lines) {
  const n = lines.length, show = lines.slice(0, 12);
  const tt = `另有 ${n} 个重叠任务：\n` + show.join("\n") + (n > show.length ? `\n… 另 ${n - show.length} 个` : "");
  const lab = w >= 36 ? `+${n} 个` : w >= 20 ? `+${n}` : "";
  let badge = "";
  if (lab) {
    const fs = h < 10 ? 8.5 : 9.5;
    const tw = Math.min(Math.max(0, w - 2), [...lab].reduce((a, ch) => a + (ch.charCodeAt(0) > 0x2e80 ? fs : fs * 0.6), 0) + 6);
    const ph = h >= fs + 4 ? fs + 3 : Math.max(h, fs + 1.5);
    badge = `<rect class="tl-more-bg" x="${xa + (w - tw) / 2}" y="${y + (h - ph) / 2}" width="${tw}" height="${ph}" rx="2" fill="var(--card)" fill-opacity=".92" style="pointer-events:none"/>`
      + `<text x="${xa + w / 2}" y="${y + h / 2 + 3}" text-anchor="middle" style="font-size:${fs}px;pointer-events:none;fill:var(--fg)">${esc(lab)}</text>`;
  }
  return `<rect class="tl-more" x="${xa}" y="${y}" width="${w}" height="${h}" rx="3" fill="var(--muted)" fill-opacity=".22" stroke="var(--muted)" stroke-width="1" stroke-dasharray="2 2" ${tip(tt)}/>` + badge;
}
// 占用（工作台 overview.occupancy 给的：st 为 done / failed / stop / run / plan）画成任务条：已跑的实色，在跑的描边并填到现在，worker 推演的排队淡色；
// 同一行里重叠的分道（先 tlPack + tlRowLayout）。o.color(项目)、o.text(条) 悬停、o.label(条) 条上的字（放不下省略中间）、o.pre(条) 可选的前缀（原样留着）
const OCC_BAR = {done: "done", failed: "failed", stop: "stopped", run: "running", plan: "queued"};
const OCC_ST = {done: "完成", failed: "失败", stop: "停下重排", run: "在跑（预计结束）", plan: "预计（推演）"};
// 临时主机准备阶段的在跑条（ph，#576）：结束只画到现在，悬停写阶段，不写“预计结束”；共享清单推演块（pool_plan）注明算力池预计落机
const occState = x => {
  const ph = x.st === "run" && x.ph ? ephemeralPhase({phase: x.ph}) : null;
  if (ph && ph.key !== "running") return `在跑 · ${ph.label}（暂不推演结束，画到现在）`;
  if (x.st === "run" && (x.other || "t1" in x) && !(typeof x.t1 === "number" && Number.isFinite(x.t1))) return "在跑（暂无预计结束）";
  if (x.st === "plan" && x.pool_plan) return "算力池预计落机";
  return OCC_ST[x.st];
};
// 名字列表去重截断（超过上限只保留前 max 项并标注总数，afterText 与等待原因共用）
function clipNames(names, max = 3, unit = "个前置") {
  const uniq = [...new Set(names.filter(Boolean))];
  return uniq.length <= max ? uniq.join("、") : `${uniq.slice(0, max).join("、")} 等 ${uniq.length} ${unit}`;
}
// 推演里排在谁后面（[[项目, 任务]]）；self 是本项目时只写任务名，匿名他人前置（p 为 null）直接写任务占位，多前置时按上限截断
const afterText = (af, self, max = 3) => clipNames(af.map(([p, n]) => !p ? (n || "他人任务") : p === self ? n : `${p} 的 ${n}`), max);
// 问题报告分类与处置回执状态（#379，唯一实现）：页面上所有报告分类徽标与处置回执文案都经这里生成。
// 处置状态的键、文字、色调与生命周期顺序只在 records.REPORT_TRIAGE 定义，出页面时由 collect._read_pkg_js 注入（#657）
const REPORT_KIND_META = {bug: ["故障", "bad"], friction: ["摩擦", "warn"], idea: ["建议", "ok"]};
const REPORT_TRIAGE_DEF = /*__PY:report_triage__*/null;
const REPORT_TRIAGE_META = Object.fromEntries((REPORT_TRIAGE_DEF?.statuses || []).map(([k, lab, tone]) => [k, [lab, tone]]));
const reportKindMeta = k => REPORT_KIND_META[k] || null;
const reportTriageMeta = st => REPORT_TRIAGE_META[st] || null;
const reportKindBadge = k => { const m = reportKindMeta(k); return m ? `<span class="badge b-${m[1]}">${esc(m[0])}</span>` : ""; };
// 推送类别与投递结果（#812，唯一实现）：类别元数据只在 push.ALL_CATS 定义，出页面时由 collect._py_consts 注入；
// 设置页开关、记录页「推送」分类与 #/me/push 最近 5 条推送共用同一份中文映射与色标口径
const PUSH_CATS_DEF = /*__PY:push_cats__*/null;
const PUSH_CAT_MAP = Object.fromEntries((PUSH_CATS_DEF || []).map(c => [c.id, c]));
// 等待状态唯一规范表（#859）：只在 worker.pure.WAIT_STATES 定义，出页面时由 collect._py_consts 注入；
// 总览页、算力池页与主机页排队表共用同一短标签、色调与安全短文案口径
const WAIT_STATES_DEF = /*__PY:wait_states__*/null;
const WAIT_STATE_MAP = Object.fromEntries((WAIT_STATES_DEF || []).map(([code, label, tone, why]) => [code, {code, label, tone, why}]));
const isWaitTask = w => !!(w && (w.name || w.other));
const isBlockedQueue = w => !!(w && !w.name && !w.other);
// 等待/排队状态短码与所需卡数统一由后端唯一实现 worker.pure.wait_state / waiting_gpu_n 写入快照（#859），
// 前端仅读取已规范化字段并查表渲染短标签/色调/安全短文案，绝不保留第二套平行分类或正则推断。
const waitStateCode = w => (w && typeof w === "object" && w.state && WAIT_STATE_MAP[w.state]) ? w.state : "other";
const NOFIT_REASON_META = {
  no_host: {code: "nofit", label: "无匹配规格", tone: "bad", why: "全池无匹配卡数主机"},
  drain: {code: "nofit", label: "匹配机维护", tone: "warn", why: "匹配规格的主机维护/排空中"},
  offline: {code: "nofit", label: "匹配机离线", tone: "warn", why: "匹配规格的主机当前离线"},
};
function waitStateMeta(w) {
  if (w && typeof w === "object" && w.nofit_reason && NOFIT_REASON_META[w.nofit_reason]) {
    return NOFIT_REASON_META[w.nofit_reason];
  }
  const code = waitStateCode(w);
  const base = WAIT_STATE_MAP[code] || WAIT_STATE_MAP.other || {code: "other", label: "资源等待", tone: "info", why: "等待可用资源"};
  if (code === "cpu" && w && w.cpu_wait) return {...base, tone: "warn"};
  return base;
}
const waitGpuN = w => (w && typeof w === "object" && typeof w.gpu_n === "number" && Number.isInteger(w.gpu_n) && w.gpu_n >= 0) ? w.gpu_n : null;
function waitCapsules(w, {anon = false} = {}) {
  const out = [];
  if (!anon && w.kind === "slot") out.push(`<span class="badge b-mute w-cap">单元</span>`);
  const gn = waitGpuN(w);
  if (w.excl === "host") out.push(`<span class="badge b-warn w-cap">独占整机</span>`);
  else {
    if (gn != null && gn > 0) out.push(`<span class="badge b-mute w-cap num">${gn}卡</span>`);
    else if (gn === 0) out.push(`<span class="badge b-mute w-cap">纯CPU</span>`);
    if (w.excl) out.push(`<span class="badge b-warn w-cap">独占</span>`);
  }
  return out.join("");
}
const pushCatLabel = id => PUSH_CAT_MAP[id]?.label || id || "未分类";
const pushCatsFor = (isAdmin, {includeExtra = false} = {}) =>
  (PUSH_CATS_DEF || []).filter(c => (isAdmin || !c.admin) && (includeExtra || c.configurable));
const pushCatBadge = id => `<span class="badge b-ncat" data-ncat="${esc(id || "")}">${esc(pushCatLabel(id))}</span>`;
const NOTIFY_CHAN_LABEL = {bark: "Bark", ntfy: "ntfy"};
const NOTIFY_RES_LABELS = {sent: "已发送", suppressed: "已拦截/静音", failed: "发送失败"};
const notifyCategoryOf = e => e?.category || (e?.kind === "session_notify" ? "session_action" : "");
const notifyResultOf = e => e?.result || (e?.sent ? "sent" : e?.suppressed ? "suppressed" : "failed");
function notifyResultMeta(e) {
  const r = notifyResultOf(e);
  if (r === "sent") return ["已发送", "ok"];
  if (r === "suppressed") {
    const code = e?.code || "";
    const lab = code === "muted" ? "静音跳过" : (code === "cooldown" || code === "quota_day") ? "限流拦截" : "已拦截";
    return [lab, "warn"];
  }
  return ["发送失败", "bad"];
}
function reportTriageHtml(tr, {showPending = false} = {}) {
  const m = tr && reportTriageMeta(tr.status);
  if (!m) return showPending ? `<span class="badge b-mute">${esc(REPORT_TRIAGE_DEF?.pending || "")}</span>` : "";
  const who = [tr.by ? esc(tr.by) : "", tr.t ? ts(tr.t) : ""].filter(Boolean).join(" · ");
  return `<span class="badge b-${m[1]}">${esc(m[0])}</span>`
    + (tr.issue != null ? `<span class="rr-ti">#${esc(tr.issue)}</span>` : "")
    + (tr.note ? `<span class="rr-tn">${esc(tr.note)}</span>` : "")
    + (who ? `<span class="sm mut nw">${who}</span>` : "");
}
// 占用条的图例条目（接进 tlShow 的 items）；pre 是说明前缀；selfCol 可选用于展示本人任务左端实色竖杠样例
const occItems = (c, pre = "", selfCol = null) => [
  ["occ_self", pre + "本人", tlSw(jobBar("queued", false, 0, 1, 22, 10, selfCol || c, 0, "", false, true)), pre + "本人任务（左端满饱和实色竖杠与清晰轮廓标出，他人保持原样清晰）"],
  ["occ_done", pre + "已跑", tlSw(jobBar("done", false, 0, 1, 22, 10, c))],
  ["occ_run", pre + "在跑", tlSw(jobBar("running", false, 0, 1, 22, 10, c, .45)), pre + "在跑（填色到现在，右端是预计结束）"],
  ["occ_plan", pre + "排队", tlSw(jobBar("queued", false, 0, 1, 22, 10, c)), pre + "排队（worker 按放行规则推演，同机各项目一起排）"],
  ["occ_pool_plan", pre + "池预计", tlSw(jobBar("pool_plan", false, 0, 1, 22, 10, c)), pre + "池预计（共享清单推演的预计排队时段，落机或卡位可能随认领变化）"],
  ["occ_failed", pre + "失败", tlSw(jobBar("failed", false, 0, 1, 22, 10, "var(--bad)"))],
  ["occ_stop", pre + "停下重排", tlSw(jobBar("stopped", false, 0, 1, 22, 10, "var(--warn)"))]];
function occBars(items, y, h, c, o) {
  const lay = o.layout || {n: Math.max(1, ...items.map(x => (x.k || 0) + 1)), over: false};
  const pad = lay.pad ?? 4, th = (h - pad) / lay.n, bh = Math.max(4, th - 1), now = TL.cfg.now();
  const hasSelf = typeof o.isSelf === "function", hasFocus = typeof o.focusKey === "function";
  const activeFocus = o.activeFocus || null;
  const drawOne = (x, k) => {
    const endT = occEnd(x, now);
    const xa = c.cl(x.t0), w = Math.max(1.5, c.cl(endT) - xa - 1), yy = y + pad / 2 + k * th;
    const isPoolPlan = x.st === "plan" && !!x.pool_plan;
    const isOther = !!(x.other || !x.p);
    const otherPerson = isOther ? otherPersonName(x) : "";
    const anonHatch = isOther && !otherPerson;
    const isSelf = !anonHatch && hasSelf && !!o.isSelf(x);
    const st = isPoolPlan ? "pool_plan" : (OCC_BAR[x.st] || "done");
    if (c.vwin(x.t0, endT)) {
      c.seen.add(isPoolPlan ? "occ_pool_plan" : "occ_" + x.st);
      if (isSelf) c.seen.add("occ_self");
    }
    const barCol = x.st === "failed" ? "var(--bad)" : x.st === "stop" ? "var(--warn)"
      : isOther ? (otherPerson ? personColor(otherPerson) : "var(--muted)") : o.color(x.p);
    let r = jobBar(st, false, xa, yy, w, bh, barCol,
      st === "running" ? (c.cl(now) - xa) / w : 0, tip(o.text(x)), anonHatch, isSelf);
    if (w > 56 && th >= 11.5) {
      const alertBar = !anonHatch && (st === "failed" || st === "stopped");
      const padL = alertBar ? 6 : isSelf ? 7 : 4;
      const stPre = !anonHatch ? (x.st === "failed" ? "✕ " : x.st === "stop" ? "⊘ " : "") : "";
      const rawPre = o.pre ? o.pre(x) : "";
      const pre = stPre || rawPre ? stPre + rawPre : true;
      r += `<text x="${xa + padL}" y="${yy + bh / 2 + 3.5}" style="font-size:10px;pointer-events:none;fill:${!anonHatch && st === "done" ? "#fff" : "var(--fg)"}">${esc(fit(o.label(x), w - padL - 4, pre))}</text>`;
    }
    if (!hasFocus) return r;
    const fk = String(o.focusKey(x) || "");
    const cls = `tl-occ${isSelf ? " tl-self" : ""}${activeFocus ? (fk === activeFocus ? " tl-hit" : " tl-dim") : ""}`;
    return `<g class="${cls}" data-tlk="${esc(fk)}">${r}</g>`;
  };
  let s = "";
  const over = [];
  for (const x of items) {
    if (!c.win(x.t0, occEnd(x, now))) continue;
    if (lay.over && x.k >= lay.n - 1) over.push(x);
    else s += drawOne(x, x.k || 0);
  }
  if (over.length) {
    const yy = y + pad / 2 + (lay.n - 1) * th;
    for (const m of tlOverflow(over, c, 1)) {
      if (m.items.length === 1) s += drawOne(m.items[0], lay.n - 1);
      else {
        const mb = tlMoreBar(m.xa, yy, Math.max(1.5, m.xe - m.xa), bh,
          m.items.map(x => `${o.pre ? o.pre(x) : x.p ? x.p + " " : ""}${o.label(x)}（${occState(x)} · ${tsHM(x.t0)}→${typeof x.t1 === "number" && Number.isFinite(x.t1) ? tsHM(x.t1) : "至今"}）`));
        if (hasFocus) {
          const fks = [...new Set(m.items.map(x => String(o.focusKey(x) || "")).filter(Boolean))];
          const cls = `tl-occ tl-occ-more${activeFocus ? (fks.includes(activeFocus) ? " tl-hit" : " tl-dim") : ""}`;
          s += `<g class="${cls}" data-tlks="${esc(JSON.stringify(fks))}">${mb}</g>`;
        } else s += mb;
      }
    }
  }
  return s;
}

// 全站唯一分段/单段进度条（#367）：过滤 w <= 0 与非有限值空段，总宽严格等于 Math.min(100, sumW)%；
// 内层 .bar-fill 定宽，子段按 flex: w 1 0 分配（段间用 inset 1px 阴影分隔、不增额外宽度），与外层 <b> 标线精确对齐；
// 所有段过滤后为空时不渲染 .bar-fill（消除 0% 细竖线）。
function segBar(segs, {cls = "bar big", style = "", tip: barTip = "", marks = ""} = {}) {
  const valid = (segs || []).filter(s => s && Number.isFinite(s.w) && s.w > 0);
  let fill = "";
  if (valid.length) {
    const sumW = Math.min(100, valid.reduce((a, s) => a + s.w, 0));
    const items = valid.map(s => {
      const st = [`flex:${s.w} 1 0`, `background-color:${s.bg}`];
      if (s.op != null && s.op !== 1) st.push(`opacity:${s.op}`);
      const c = s.cls ? ` class="${s.cls}"` : "";
      const t = s.tip ? " " + tip(s.tip) : "";
      const lbl = s.label && s.w >= 12 ? `<span>${esc(s.label)}</span>` : "";
      return `<i${c} style="${st.join(";")}"${t}>${lbl}</i>`;
    }).join("");
    fill = `<span class="bar-fill" style="width:${sumW}%">${items}</span>`;
  }
  const stAttr = style ? ` style="${style}"` : "";
  const tipAttr = barTip ? " " + tip(barTip) : "";
  return `<div class="${cls}"${stAttr}${tipAttr}>${fill}${marks}</div>`;
}

// 全站唯一 GPU 竖柱阵列（#404，总览主机卡与组内服务器卡共用）：
// cards 每项：{h, bg, tip, vram?, vramBg?}，h 为 0–100 的利用率填充高度，可选 vram 为 0–100 的底部每卡显存微条宽度。
// 按卡数自适应柱宽：1–2 卡宽柱（.one），3–4 卡中柱，≥ 5 卡窄柱（.many），保证 8 卡在 375px 与 300px 卡片内不溢出。
function gpuTiles(cards) {
  if (!cards?.length) return "";
  const sz = cards.length < 3 ? " one" : cards.length >= 5 ? " many" : "";
  const hasVram = cards.some(c => c.vram != null);
  return `<div class="gt${sz}${hasVram ? " has-v" : ""}">${cards.map(c => {
    const h = Math.max(0, Math.min(100, Math.round(c.h || 0)));
    const bar = `<span class="gt-u"><b style="height:${h}%;background:${c.bg || "var(--muted)"}"></b></span>`;
    const v = hasVram ? `<span class="gt-v">${c.vram > 0 ? `<b style="width:${Math.max(0, Math.min(100, Math.round(c.vram)))}%;background:${c.vramBg || "var(--ok)"}"></b>` : ""}</span>` : "";
    return `<i ${c.tip ? tip(c.tip) : ""}>${bar}${v}</i>`;
  }).join("")}</div>`;
}

/* ---------- 全站唯一 ? 问号微提示引擎（#456、#769，工作台与项目页共用） ---------- */
let HTIP = null;                 // 当前打开的问号微提示：{key, btn}
let HTIP_CFG = {tips: {}, moreHtml: null, closeIcon: () => "✕"};
function helpTipConfig(cfg) { HTIP_CFG = {...HTIP_CFG, ...cfg}; }
function helpTip(key) {
  const t = HTIP_CFG.tips?.[key];
  if (!t) return "";
  return `<button type="button" class="htip-btn" data-help="${esc(key)}" aria-label="${esc(t.title)} 说明" aria-expanded="false" aria-haspopup="dialog">?</button>`;
}
function helpTipClose() {
  const el = document.getElementById("htip");
  if (el) { el.hidden = true; el.innerHTML = ""; }
  if (HTIP?.btn) HTIP.btn.setAttribute("aria-expanded", "false");
  HTIP = null;
}
function helpTipPlace() {
  if (!HTIP) return;
  const el = document.getElementById("htip"), btn = HTIP.btn;
  if (!el || el.hidden || !btn || btn.isConnected === false) return helpTipClose();
  const vw = window.innerWidth || 1280;
  const [bTop, bBot] = visualViewBand();
  const vt = bBot > bTop ? bTop : 0, vb = bBot > bTop ? bBot : (window.innerHeight || 900);
  const pad = 10;
  const bandH = Math.max(120, Math.round(vb - vt - pad * 2));
  el.style.maxHeight = `${bandH}px`;
  const r = btn.getBoundingClientRect ? btn.getBoundingClientRect() : {left: 100, right: 120, top: vt + 80, bottom: vt + 100};
  const h = Math.min(el.offsetHeight || 180, bandH);
  const placeTop = () => {
    if (r.bottom + 8 + h <= vb - pad) return Math.max(vt + pad, r.bottom + 8);
    if (r.top - h - 8 >= vt + pad) return r.top - h - 8;
    return Math.max(vt + pad, Math.min(vb - h - pad, r.top - h - 8));
  };
  if (vw <= 600) {
    el.style.left = `${pad}px`;
    el.style.right = `${pad}px`;
    el.style.bottom = "";
    el.style.top = `${Math.round(placeTop())}px`;
    return;
  }
  el.style.right = "";
  el.style.bottom = "";
  const w = el.offsetWidth || 320;
  let left = r.left - 8;
  if (left + w > vw - pad) left = vw - w - pad;
  if (left < pad) left = pad;
  el.style.left = `${Math.round(left)}px`;
  el.style.top = `${Math.round(placeTop())}px`;
}
function helpTipToggle(btn) {
  const key = btn?.dataset?.help;
  const t = key ? HTIP_CFG.tips?.[key] : null;
  if (!t) return;
  if (HTIP && HTIP.btn === btn) return helpTipClose();
  helpTipClose();
  const el = document.getElementById("htip");
  if (!el) return;
  const pts = (t.pts || []).map(x => `<li>${esc(x)}</li>`).join("");
  const more = typeof HTIP_CFG.moreHtml === "function" ? (HTIP_CFG.moreHtml(key, t) || "") : "";
  const xIco = typeof HTIP_CFG.closeIcon === "function" ? HTIP_CFG.closeIcon() : "✕";
  el.innerHTML = `<div class="htip-hd"><b>${esc(t.title)}</b><button type="button" class="ib htip-x" data-help-close aria-label="关闭说明">${xIco}</button></div>`
    + `<p class="htip-def">${esc(t.def)}</p>`
    + (pts ? `<ul class="htip-pts">${pts}</ul>` : "")
    + more;
  el.hidden = false;
  btn.setAttribute("aria-expanded", "true");
  HTIP = {key, btn};
  helpTipPlace();
}
function helpTipBind() {
  document.addEventListener("click", e => {
    const target = /** @type {Element} */ (e.target);
    const hb = target?.closest?.("[data-help]");
    if (hb) { e.preventDefault(); e.stopPropagation(); return helpTipToggle(hb); }
    if (target?.closest?.("[data-help-close]")) { e.preventDefault(); return helpTipClose(); }
    if (HTIP && !target?.closest?.("#htip")) helpTipClose();
  });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && HTIP) { e.preventDefault(); helpTipClose(); } });
  window.addEventListener("resize", () => { if (HTIP) helpTipPlace(); });
  document.addEventListener("scroll", e => {
    const target = /** @type {Element} */ (e.target);
    if (HTIP && target?.id !== "htip" && !target?.closest?.("#htip")) helpTipClose();
  }, true);
}

/* ---------- 多卡主机与模型并行任务共用纯函数（#889，唯一实现，overview.html 与 page.html 共用） ---------- */
// 紧凑卡型简写（唯一实现，取代分散的 gpus[0].name 截断与 poolGpuShort）
function gpuShortName(name) {
  if (!name) return "";
  return String(name).trim()
    .replace(/^NVIDIA\s+/i, "")
    .replace(/^GeForce\s+/i, "")
    .replace(/^Tesla\s+/i, "")
    .replace(/^RTX\s+(A\d{4}\b)/i, "$1")
    .replace(/\s+\d+GB\b.*$/i, "")
    .replace(/-(SXM\d*|PCIE|PCIe)(-\d+GB)?$/i, "")
    .trim();
}
// 同构/异构卡型归并汇总（同构如 A100 ×4 / H100 ×8，异构如 2×A100 + 2×L40）；输入支持 GPU 对象数组或卡名字符串数组
function gpuModelSummary(gpus, {singleCount = false, fallback = ""} = {}) {
  const arr = Array.isArray(gpus) ? gpus : [];
  if (!arr.length) return fallback;
  const counts = new Map();
  let named = 0;
  for (const item of arr) {
    const raw = typeof item === "string" ? item : (item && typeof item === "object" ? item.name : "");
    const short = gpuShortName(raw);
    if (!short) continue;
    named++;
    counts.set(short, (counts.get(short) || 0) + 1);
  }
  if (!counts.size) return fallback || `${arr.length} 卡`;
  const rest = arr.length - named;
  if (counts.size === 1 && rest === 0) {
    const [[nm, n]] = [...counts.entries()];
    return (n > 1 || singleCount) ? `${nm} ×${n}` : nm;
  }
  const parts = [...counts.entries()].map(([nm, n]) => `${n}×${nm}`);
  if (rest > 0) parts.push(`${rest}×GPU`);
  return parts.join(" + ");
}
// 格式化单条留卡排空摘要（后端 label 不含绝对本地时钟，这里按用户本地时区拼预计 HH:MM）
function holdSummaryText(hd) {
  if (!hd || typeof hd !== "object") return "排空留卡中";
  const base = hd.label || "排空留卡中";
  return hd.until ? `${base}，预计 ${tsHM(hd.until)}` : base;
}
// 读取主机留卡排空摘要（优先消费 users.room_hold_summary 产出的脱敏 hold_summary；旧快照仅有 room.holds/gholds 时兜底规约）
function hostHoldSummary(h) {
  const room = h?.status?.room;
  if (!room || typeof room !== "object") return [];
  if (Array.isArray(room.hold_summary)) {
    return room.hold_summary.filter(x => x && typeof x === "object").map(x =>
      (x.excl === "host" || (Array.isArray(x.cards) && x.cards.includes("*"))) && !x.all_cards ? {...x, all_cards: true} : x
    );
  }
  const gs = h?.status?.info?.gpus || [];
  const u2i = Object.fromEntries(gs.map((g, pos) => [g?.uuid, g?.i ?? pos]).filter(([u]) => u != null));
  const allIdx = gs.map((g, pos) => g?.i ?? pos);
  const out = [];
  if (room.holds && typeof room.holds === "object") {
    for (const v of Object.values(room.holds)) {
      if (!v || typeof v !== "object") continue;
      const cards = Array.isArray(v.cards) ? v.cards.map(String).filter(Boolean) : [];
      const all = cards.includes("*") || v.excl === "host";
      if (!cards.length && !all) continue;
      const card_indices = all ? [...allIdx] : cards.map(c => u2i[c]).filter(i => i != null).sort((a, b) => a - b);
      out.push({
        kind: "excl", cards: all ? ["*"] : cards, card_indices, all_cards: all,
        until: finiteNum(v.until),
        gpu_n: all ? (allIdx.length || null) : (Number.isInteger(v.gpu_n) ? v.gpu_n : null),
        excl: all ? "host" : "gpu", pool: false, other: true,
        label: all ? "为独占整机任务排空留卡" : "为独占任务排空留卡",
      });
    }
  }
  if (room.gholds && typeof room.gholds === "object") {
    for (const gh of Object.values(room.gholds)) {
      if (!gh || typeof gh !== "object") continue;
      const jb = (gh.job && typeof gh.job === "object") ? gh.job : {};
      if (jb.hold === true) continue;
      const cards = Array.isArray(jb.gpus) ? jb.gpus.map(String).filter(Boolean) : [];
      for (const c of (Array.isArray(gh.cards) ? gh.cards : [])) {
        const u = (c && typeof c === "object") ? (c.uuid != null ? String(c.uuid) : "") : (typeof c === "string" ? c : "");
        if (u && !cards.includes(u)) cards.push(u);
      }
      const excl = (cards.includes("*") || jb.excl === "host" || gh.excl === "host")
        ? "host"
        : (jb.excl === "gpu" || gh.excl === "gpu" ? "gpu" : null);
      const all = cards.includes("*") || excl === "host";
      const card_indices = all ? [...allIdx] : cards.map(c => u2i[c]).filter(i => i != null).sort((a, b) => a - b);
      const nonStar = cards.filter(c => c !== "*");
      const rawGn = jb.ngpu != null ? jb.ngpu : jb.gpu_n;
      const gpu_n = (Number.isInteger(rawGn) && rawGn > 0) ? rawGn : (nonStar.length || (all ? (allIdx.length || null) : null));
      out.push({
        kind: "gang", cards: all ? ["*"] : cards, card_indices, all_cards: all,
        until: finiteNum(gh.until),
        gpu_n, excl, pool: false, other: true,
        label: all ? "为独占整机成组任务排空留卡" : (gpu_n ? `为 ${gpu_n} 卡成组任务排空留卡` : "为成组任务排空留卡"),
      });
    }
  }
  return out;
}
function _fmtGib1(mb) {
  const n = finiteNum(mb);
  return n != null ? (n / 1024).toFixed(1) : "—";
}
// 统一读取任务/用量记录占卡数（唯一实现，#889 PR3）：真实 usage_rec/done[] 的 gpu 为字符串卡型，卡数在 gpus.length / ngpu / g.length / gpu_n；仅整数时兼容旧 gpu
function jobGpuCount(r) {
  if (!r || typeof r !== "object") return null;
  if (Array.isArray(r.gpus)) return r.gpus.length;
  const ng = finiteNum(r.ngpu);
  if (ng != null && Number.isInteger(ng) && ng >= 0) return ng;
  if (Array.isArray(r.g)) return r.g.length;
  const gn = finiteNum(r.gpu_n);
  if (gn != null && Number.isInteger(gn) && gn >= 0) return gn;
  if (typeof r.gpu === "number" && Number.isInteger(r.gpu) && r.gpu >= 0) return r.gpu;
  return null;
}
// 统一多卡任务占用卡号文本（如 GPU 0,1,2,3 或 0,1；兼容 UUID 与整数卡号）
function gpuIndexList(j, hostGpus = null) {
  const raw = Array.isArray(j?.gpus) ? j.gpus : [];
  if (!raw.length) return [];
  const u2i = new Map();
  for (const g of hostGpus || []) {
    if (g && g.uuid != null && (g.i != null || g.index != null)) u2i.set(String(g.uuid), g.i ?? g.index);
  }
  const out = raw.map(x => {
    if (typeof x === "number" && Number.isInteger(x)) return x;
    const s = String(x);
    if (u2i.has(s)) return u2i.get(s);
    if (/^\d+$/.test(s)) return Number(s);
    return s;
  });
  return out.every(x => typeof x === "number") ? [...out].sort((a, b) => a - b) : out;
}
function gpuIndexText(j, hostGpus = null, {prefix = true} = {}) {
  const list = gpuIndexList(j, hostGpus);
  if (list.length) return (prefix ? "GPU " : "") + list.join(",");
  const gn = j?.gpu_n;
  if (typeof gn === "number" && Number.isInteger(gn)) return gn === 0 ? "纯CPU" : `${gn}卡`;
  return "—";
}
// 逐卡显存归属与未归因状态唯一解析（#1443，口径对齐 worker/measure.py unacct_note 与 docs/schema.md）
const UNACCT_VRAM_MIN_MB = 512;
function unacctPaused(h, g) {
  if (!g || typeof g !== "object") return false;
  if (g.unacct_paused) return true;
  const list = h?.status?.room?.unacct;
  if (!Array.isArray(list) || !list.length) return false;
  const uu = g.uuid != null ? String(g.uuid) : "";
  const idx = (g.i ?? g.index) != null ? String(g.i ?? g.index) : "";
  return list.some(x => {
    const s = String(x);
    return (uu && s === uu) || (idx && s === idx);
  });
}
function gpuUnacctInfo(h, g) {
  const empty = {kind: "", paused: false, mb: 0, barMb: 0, busy: false, active: false, isExternal: false, isUnknown: false, isUnavailable: false,
                 short: "", badge: "", badgeCls: "", segBg: "", segCls: "", segLabel: "", barBg: "", tip: "", line: ""};
  if (!g || typeof g !== "object") return empty;
  const rawKind = typeof g.unacct_kind === "string" ? g.unacct_kind : "";
  const paused = unacctPaused(h, g);
  const rawMb = finiteNum(g.unacct_mb);
  const mb = rawMb != null && rawMb > 0 ? rawMb : 0;
  const usedRaw = finiteNum(g.used ?? g.mem_used);
  const usedMb = usedRaw != null ? Math.max(0, usedRaw) : null;
  const busy = !!g.unacct_busy;
  const why = typeof g.unacct_why === "string" ? g.unacct_why : "";
  const gib = mb > 0 ? _fmtGib1(mb) : "";
  // 兼容旧快照缺省 unacct_kind：仅当无明确 kind 时，按原规则把 paused / busy / >=512MiB 归为 external
  const kind = rawKind === "unknown" || rawKind === "unavailable" || rawKind === "external"
    ? rawKind
    : ((paused || busy || mb >= UNACCT_VRAM_MIN_MB) ? "external" : "");
  // barMb 供显存条绘制：若存在物理已用读数则严格钳制到 usedMb，保留 mb 给提示文案说明历史差额（如 unavailable 维持暂停时物理显存已回落）
  const barMb = mb > 0
    ? (usedMb != null ? Math.min(mb, usedMb) : mb)
    : ((kind === "unknown" || kind === "unavailable") && usedMb != null ? usedMb : 0);
  if (kind === "unknown") {
    const base = why || "有运行任务，逐进程显存不可见";
    const line = `${base}${gib ? `（未归属约 ${gib} GiB）` : ""}`;
    const tip = `${base}${gib ? `（未归属差额约 ${gib} GiB）` : ""}\n含本机自管任务`;
    return {
      kind, paused: false, mb, barMb, busy: false, active: true,
      isExternal: false, isUnknown: true, isUnavailable: false,
      short: gib ? `未归属${gib}G` : "进程不可见",
      badge: "进程不可见", badgeCls: "b-mute",
      segBg: "var(--vram-unknown)", segCls: "hatch-soft", segLabel: "未归属",
      barBg: "", tip, line,
    };
  }
  if (kind === "unavailable") {
    const base = why || "GPU 进程查询失败";
    const line = base + (paused ? "，维持原暂停" : "");
    const tip = line + (gib ? `（上次差额约 ${gib} GiB）` : "");
    return {
      kind, paused, mb, barMb, busy: false, active: true,
      isExternal: false, isUnknown: false, isUnavailable: true,
      short: paused ? "暂停(查失败)" : "查询失败",
      badge: paused ? "查询失败 · 维持暂停" : "查询失败", badgeCls: "b-mute",
      segBg: "var(--vram-unavail)", segCls: "hatch-soft", segLabel: "查询失败",
      barBg: "", tip, line,
    };
  }
  if (kind === "external") {
    const gibNote = gib ? `（约 ${gib} GiB）` : "";
    const line = paused
      ? `外部占卡暂停放行${gibNote}${why ? `：${why}` : ""}`
      : (busy || mb >= UNACCT_VRAM_MIN_MB)
        ? `外部未归因显存${gib ? `约 ${gib} GiB` : ""}${busy ? "（已开启共享放行）" : ""}${why ? `：${why}` : ""}`
        : "";
    const tip = paused
      ? `外部（如宿主机）占卡暂停放行${gibNote}${why ? `\n${why}` : ""}\n默认整卡暂停放新任务且不杀已跑任务，释放后自动恢复`
      : `外部（如宿主机）未归因显存${gib ? `约 ${gib} GiB` : ""}（本环境不可见其进程）\n已从可放显存中扣减${busy ? "（已开启允许与外部共享 GPU）" : ""}`;
    return {
      kind, paused, mb, barMb, busy, active: !!(paused || busy || mb >= UNACCT_VRAM_MIN_MB),
      isExternal: true, isUnknown: false, isUnavailable: false,
      short: paused ? "外部占卡" : (mb >= UNACCT_VRAM_MIN_MB ? `外${gib}G` : ""),
      badge: paused ? "外部占卡暂停放行" : "", badgeCls: paused ? "b-warn" : "",
      segBg: "var(--warn)", segCls: "hatch", segLabel: "外部占卡",
      barBg: paused ? "var(--warn)" : "", tip, line,
    };
  }
  return empty;
}
function gpuProcName(p) {
  return p && p.pid != null ? `PID ${p.pid}` : "未核实归属进程";
}
// 全站唯一逐卡状态归类与聚合口径（#889）：总览 hostGpuBlock、算力池 poolRackCard、主机抽屉 hostNowSec、主机页 resCard 共用
// state 枚举："run" | "other_proj" | "hold" | "ext" | "ka" | "free"
function hostGpuCards(h, opts = {}) {
  const st = h?.status;
  const gs = st?.info?.gpus;
  if (!Array.isArray(gs)) return null;
  // 占位任务判定唯一实现在后端 worker.pure.is_hold（docs/concepts.md #50），前端只消费规范化布尔 hold
  const isHoldJob = j => !!(j && j.hold);
  const running = (st.running || []).filter(j => j && !isHoldJob(j));
  const external = (st.external || []).filter(j => j && !isHoldJob(j));
  const hostExclJob = running.find(j => j.excl === "host") || null;
  const gprocs = st.gpu_procs || [];
  const rawOwner = st.room?.owner;
  const ownerList = Array.isArray(rawOwner) ? rawOwner : (rawOwner && typeof rawOwner === "object" ? Object.keys(rawOwner) : []);
  const ownerSet = new Set(ownerList.map(String));
  const kaStuck = (st.keepalive && typeof st.keepalive.stuck === "object") ? st.keepalive.stuck : null;
  const kaStuckGpus = Array.isArray(kaStuck?.gpus) && kaStuck.gpus.length ? new Set(kaStuck.gpus.map(String)) : null;
  const holds = hostHoldSummary(h);
  const isOther = typeof opts.isOtherJob === "function" ? opts.isOtherJob : (j => !!j?.other);
  const isVis = typeof opts.visibleProject === "function" ? opts.visibleProject : (() => true);
  const projLbl = typeof opts.projLabel === "function" ? opts.projLabel : (pid => String(pid || ""));
  const projColor = typeof opts.projColor === "function" ? opts.projColor : (() => "var(--accent)");
  const getEta = typeof opts.etaOf === "function" ? opts.etaOf : (() => null);
  const showAdmin = !!opts.admin;
  const groupIds = new Map();
  let grpSeq = 0;
  const jobGrpId = j => {
    const raw = isOther(j)
      ? `other:${j.t0 ?? ""}:${(j.gpus || []).slice().sort().join(",")}`
      : `run:${j.project || ""}|${j.root || ""}|${j.queue || ""}|${j.name || ""}`;
    if (!groupIds.has(raw)) groupIds.set(raw, `g${++grpSeq}`);
    return groupIds.get(raw);
  };

  const cards = gs.map((g, pos) => {
    const idx = g.i ?? g.index ?? pos;
    const uu = g.uuid;
    const runs = running.filter(j => (j.gpus || []).includes(uu));
    const exts = external.filter(j => (j.gpus || []).includes(uu));
    const otherP = gprocs.filter(p => p.uuid === uu && p.owner !== "keepalive" && p.owner !== "job" && p.owner !== "other_job");
    const otherJobP = gprocs.filter(p => p.uuid === uu && p.owner === "other_job");
    const orphanJobP = runs.length ? [] : gprocs.filter(p => p.uuid === uu && p.owner === "job");
    const busyObj = gpuBusy(h, idx) || (uu ? st.gpu_busy?.[uu] : null) || null;
    const hasKa = !!(busyObj?.ka != null || g.ka || gprocs.some(p => p.uuid === uu && (p.owner === "keepalive" || p.ka)));
    const kaStuckCard = !!(hasKa && kaStuck && (!kaStuckGpus || kaStuckGpus.has(String(idx))));
    const uInfo = gpuUnacctInfo(h, g);
    const unacct = uInfo.paused;
    const ownerPaused = !!(ownerSet.size && ((uu && ownerSet.has(String(uu))) || ownerSet.has(String(idx))));
    const cardHolds = holds.filter(hd => hd.all_cards || hd.excl === "host" || (hd.cards || []).includes("*") || (uu && (hd.cards || []).includes(uu)) || (hd.card_indices || []).includes(idx));
    const primaryHold = cardHolds[0] || null;
    const u = g.backend === "mps" ? {big: "MPS", v: null, span: "", sub: "", tip: "Apple Silicon (MPS)"} : utilText(busyObj, g.util);
    const vPct = g.total > 0 && g.used != null ? Math.round(100 * g.used / g.total) : 0;
    const headLine = `GPU ${idx}${g.name ? " · " + g.name : ""}`;
    const statLine = g.backend === "mps"
      ? `统一内存 ${_fmtGib1(g.used)} / ${_fmtGib1(g.total)} GiB（${vPct}%）`
      : `显存 ${_fmtGib1(g.used)} / ${_fmtGib1(g.total)} GiB（${vPct}%）· 利用率 ${u.big}${u.span ? `（${u.span}）` : ""}`;
    const holdNote = primaryHold ? holdSummaryText(primaryHold) : "";

    let state = "free", label = "空闲", bg = "var(--ok)", pid = null, pids = [], person = "";
    let groupKey = null, groupSize = 1, job = null, hostExclLocked = false, detailLines = [];
    if (runs.length) {
      const vis = runs.filter(j => !isOther(j) && isVis(j.project));
      const etas = runs.map(j => getEta({...j, h})?.ts).filter(t => t != null);
      const maxEta = etas.length ? Math.max(...etas) : null;
      const primary = vis[0] || runs[0];
      job = primary;
      const gn = Math.max(1, (primary.gpus || []).length || primary.gpu_n || 1);
      if (gn > 1) { groupSize = gn; groupKey = jobGrpId(primary); }
      if (vis.length) {
        state = "run";
        pids = [...new Set(vis.map(j => j.project))];
        pid = primary.project;
        bg = projColor(pid);
        const hideN = runs.length - vis.length;
        const visNames = pids.map(p => projLbl(p));
        const baseLbl = visNames.length <= 2 ? visNames.join("、") : `${visNames[0]} 等${visNames.length}项`;
        label = hideN > 0 ? `${baseLbl} +他人` : baseLbl;
        detailLines = vis.map(j => {
          const e = getEta({...j, h});
          const gTag = (j.gpus || []).length > 1 ? ` [${j.gpus.length}卡]` : "";
          const xTag = j.excl === "host" ? " [整机独占]" : "";
          return `· ${projLbl(j.project)} / ${j.name}${gTag}${xTag}${e ? `（预计 ${tsNear(e.ts)} 完成）` : ""}`;
        });
        const hideRows = runs.filter(j => isOther(j) || !isVis(j.project));
        const hideNames = [...new Set(hideRows.map(otherPersonName).filter(Boolean))];
        if (hideN > 0) detailLines.push(hideNames.length ? `· 另有 ${hideNames.join("、")} 的 ${hideN} 个任务同卡运行` : `· 另有 ${hideN} 个他人任务同卡运行`);
      } else {
        state = "other_proj";
        const otherNames = [...new Set(runs.map(otherPersonName).filter(Boolean))];
        person = otherNames[0] || "";
        const whoLbl = otherNames.length ? (otherNames.length <= 2 ? otherNames.join("、") : `${otherNames[0]} 等${otherNames.length}人`) : "他人占用";
        label = whoLbl;
        bg = person ? personColor(person) : "var(--faint)";
        const xNote = runs.some(j => j.excl === "host") ? "（整机独占）" : (groupSize > 1 ? `（${groupSize} 卡任务）` : "");
        detailLines = [`${otherNames.length ? `${otherNames.join("、")} 占用` : "他人占用"}${xNote}`];
        if (maxEta) detailLines.push(`预计完成：${tsNear(maxEta)}`);
      }
      if (uInfo.isUnknown && uInfo.line) detailLines.push(uInfo.line);
      else if (uInfo.isUnavailable && uInfo.line) detailLines.push(uInfo.line);
      if (holdNote) detailLines.push(`排空计划：${holdNote}`);
    } else if (exts.length || otherJobP.length || orphanJobP.length || otherP.length || unacct || ownerPaused || kaStuckCard) {
      const ownExts = exts.filter(j => !isOther(j) && isVis(j.project));
      if ((exts.length && !ownExts.length) || (!ownExts.length && otherJobP.length && !orphanJobP.length && !otherP.length && !unacct && !ownerPaused && !kaStuckCard)) {
        state = "other_proj";
        const extNames = [...new Set([...exts, ...otherJobP].map(otherPersonName).filter(Boolean))];
        person = extNames[0] || "";
        label = extNames.length ? (extNames.length <= 2 ? extNames.join("、") : `${extNames[0]} 等${extNames.length}人`) : "他人占用";
        bg = person ? personColor(person) : "var(--faint)";
        detailLines = [extNames.length ? `${extNames.join("、")} 占用` : "他人占用"];
      } else {
        state = "ext";
        const pureUnavail = uInfo.isUnavailable && !ownExts.length && !otherP.length && !ownerPaused && !kaStuckCard && !orphanJobP.length;
        label = ownExts.length ? "旧队列"
          : (ownerPaused && !otherP.length && !unacct && !orphanJobP.length) ? "暂停放行"
          : (kaStuckCard && !otherP.length && !unacct && !ownerPaused && !orphanJobP.length) ? "保活卡住"
          : (orphanJobP.length && !otherP.length && !unacct && !ownerPaused) ? "任务占卡"
          : pureUnavail ? "查询失败"
          : "外部";
        bg = pureUnavail ? "var(--vram-unavail)" : "var(--muted)";
        const namedOther = otherP.filter(p => p.comm);
        detailLines = [
          ownExts.length ? `旧队列：${ownExts.map(j => j.name || "任务").join("、")}`
            : (ownerPaused && !otherP.length && !unacct && !orphanJobP.length) ? "对方刚退 / 暂停放行（借用冷静期暂不放新任务）"
            : (kaStuckCard && !otherP.length && !unacct && !ownerPaused && !orphanJobP.length) ? `保活停不下（暂占该卡，不计入可调度空卡）${kaStuck?.why ? `：${kaStuck.why}` : ""}`
            : (orphanJobP.length && !otherP.length && !unacct && !ownerPaused) ? "任务进程占卡中（暂不计入可调度空卡）"
            : pureUnavail ? uInfo.line
            : (showAdmin && namedOther.length) ? `外部进程：${namedOther.map(p => `${p.comm}(${Math.round((p.mb || 0) / 1024 * 10) / 10}G)`).join("、")}`
            : (unacct && uInfo.isExternal && uInfo.line) ? uInfo.line
            : (unacct && uInfo.isUnavailable) ? uInfo.line
            : ownerPaused ? "对方占卡暂停放行（暂不放新任务）"
            : "外部进程占用",
        ];
      }
      if (hostExclJob) detailLines.push("整机独占任务运行中，本卡暂停放行");
      if (holdNote) detailLines.push(`排空计划：${holdNote}`);
    } else if (hostExclJob) {
      const visHost = !isOther(hostExclJob) && isVis(hostExclJob.project);
      job = hostExclJob;
      hostExclLocked = true;
      const e = getEta({...hostExclJob, h});
      if (visHost) {
        state = "run";
        pid = hostExclJob.project;
        pids = pid ? [pid] : [];
        bg = projColor(pid);
        label = `${projLbl(pid)}（整机独占）`;
        detailLines = [
          `整机独占锁定：${projLbl(pid)} / ${hostExclJob.name}${e ? `（预计 ${tsNear(e.ts)} 完成）` : ""}`,
          "整机独占任务运行期间，本机所有其余 GPU 暂停放行" + (hasKa ? "（保活运行中）" : ""),
        ];
      } else {
        state = "other_proj";
        const whoEx = otherPersonName(hostExclJob);
        person = whoEx;
        label = otherJobLabel(hostExclJob, "host_excl");
        bg = person ? personColor(person) : "var(--faint)";
        detailLines = [
          `${whoEx ? `${whoEx} 的` : "他人"}整机独占任务运行中，本卡暂停放行` + (hasKa ? "（保活运行中）" : ""),
          ...(e ? [`预计完成：${tsNear(e.ts)}`] : []),
        ];
      }
      if (holdNote) detailLines.push(`排空计划：${holdNote}`);
    } else if (primaryHold) {
      state = "hold";
      label = "排空留卡";
      bg = "var(--warn)";
      detailLines = [holdNote + (hasKa ? "（保活运行中）" : "")];
    } else if (st.info.gpus_stale) {
      state = "ext";
      label = "采样失败";
      bg = "var(--muted)";
      detailLines = ["显存沿用上次采样，暂不计入可调度空卡"];
    } else if (hasKa) {
      state = "ka";
      label = "保活";
      bg = "var(--ok)";
      detailLines = [uInfo.isUnknown || uInfo.isUnavailable ? uInfo.line : "空闲可调度（保活运行中，放行任务时自动让出）"];
    } else {
      state = "free";
      label = "空闲";
      bg = "var(--ok)";
      detailLines = [uInfo.isUnknown || uInfo.isUnavailable ? uInfo.line : "空闲可调度"];
    }
    return {
      i: idx, uuid: uu, name: g.name || "", backend: g.backend || "", g,
      state, kind: state === "ka" ? "free" : state,
      label, bg, pid, pids, person, job, jobs: runs,
      groupKey, groupSize, hostExclLocked,
      hasKa, kaStuck: kaStuckCard, unacct, unacctKind: uInfo.kind, unacctInfo: uInfo, ownerPaused, hold: primaryHold, holds: cardHolds, holdText: holdNote,
      used: g.used || 0, total: g.total || 0, vPct,
      util: u.big, utilV: u.v, utilObj: u,
      tip: [headLine, ...detailLines, statLine].filter(Boolean).join("\n"),
    };
  });

  const summary = {total: cards.length, run: 0, other: 0, hold: 0, ext: 0, ka: 0, free: 0, busy: 0, avail: 0, ownerPaused: 0, hostExcl: !!hostExclJob, mixedKa: false, hasHold: false, holds};
  for (const c of cards) {
    if (c.ownerPaused) summary.ownerPaused++;
    if (c.state === "run") { summary.run++; summary.busy++; }
    else if (c.state === "other_proj") { summary.other++; summary.busy++; }
    else if (c.state === "ext") { summary.ext++; summary.busy++; }
    else if (c.state === "hold") { summary.hold++; }
    else if (c.state === "ka") { summary.ka++; summary.avail++; }
    else { summary.free++; summary.avail++; }
  }
  summary.mixedKa = summary.ka > 0 && (summary.busy > 0 || summary.hold > 0);
  summary.hasHold = summary.hold > 0 || holds.length > 0;
  return {cards, summary};
}
// 多卡逐卡显存分布格式化与明显不均衡判定（唯一实现，#889）：
// 兼容工作台 job（j.use.vram_by）与项目页 job（j.vram_by）两种输入，输出最重卡高亮与不均衡状态
function vramDistInfo(jobOrUse, hostGpus = null) {
  if (!jobOrUse || typeof jobOrUse !== "object") return null;
  const u = (jobOrUse.use && typeof jobOrUse.use === "object") ? jobOrUse.use : jobOrUse;
  const vb = (u.vram_by && typeof u.vram_by === "object") ? u.vram_by : null;
  const u2i = new Map();
  for (const g of hostGpus || []) {
    if (g && g.uuid != null && (g.i != null || g.index != null)) u2i.set(String(g.uuid), g.i ?? g.index);
  }
  const cards = [];
  if (vb) {
    for (const [k, rawV] of Object.entries(vb)) {
      const mb = finiteNum(rawV);
      if (mb == null || mb < 0) continue;
      const mapped = u2i.has(k) ? u2i.get(k) : (/^\d+$/.test(k) ? Number(k) : k);
      cards.push({idx: mapped, key: k, mb});
    }
    cards.sort((a, b) => (typeof a.idx === "number" && typeof b.idx === "number") ? a.idx - b.idx : String(a.idx).localeCompare(String(b.idx)));
  }
  const totalMb = finiteNum(u.vram) ?? (cards.length ? cards.reduce((a, c) => a + c.mb, 0) : null);
  const peakMb = finiteNum(u.vram_peak);
  const cardPeakMb = finiteNum(u.vram_card_peak);
  if (!cards.length && totalMb == null && peakMb == null && cardPeakMb == null) return null;
  let maxCard = null, minCard = null;
  for (const c of cards) {
    if (!maxCard || c.mb > maxCard.mb) maxCard = c;
    if (!minCard || c.mb < minCard.mb) minCard = c;
  }
  const diffMb = maxCard && minCard ? maxCard.mb - minCard.mb : 0;
  const ratio = maxCard && minCard ? maxCard.mb / Math.max(minCard.mb, 512) : 1;
  const unbalanced = !!(
    cards.length >= 2 && maxCard && maxCard.mb >= 1024 && diffMb >= 4096
    && (ratio >= 1.35 || diffMb / maxCard.mb >= 0.3)
  );
  const line = cards.length ? cards.map(c => `#${c.idx} ${_fmtGib1(c.mb)}G`).join(" · ") : "";
  const tipParts = [];
  if (cards.length) tipParts.push(`逐卡实时显存：${cards.map(c => `GPU ${c.idx} ${_fmtGib1(c.mb)} GiB${unbalanced && c === maxCard ? "（最重卡）" : ""}`).join("、")}`);
  if (totalMb != null) tipParts.push(`合计实时：${_fmtGib1(totalMb)} GiB`);
  if (cardPeakMb != null) tipParts.push(`单卡峰值：${_fmtGib1(cardPeakMb)} GiB`);
  if (peakMb != null) tipParts.push(`合计峰值：${_fmtGib1(peakMb)} GiB`);
  if (unbalanced) tipParts.push(`显存分布明显不均衡：最重卡 GPU ${maxCard.idx}（${_fmtGib1(maxCard.mb)} GiB）比最轻卡 GPU ${minCard.idx}（${_fmtGib1(minCard.mb)} GiB）高 ${_fmtGib1(diffMb)} GiB`);
  return {cards, maxCard, minCard, diffMb, unbalanced, totalMb, peakMb, cardPeakMb, line, tip: tipParts.join("\n")};
}
function vramDistHtml(jobOrUse, hostGpus = null, {compact = false} = {}) {
  const info = vramDistInfo(jobOrUse, hostGpus);
  if (!info) return "";
  const multi = info.cards.length > 1 || (jobGpuCount(jobOrUse) || 0) > 1;
  // 纯 CPU 与普通单卡任务不在多卡显存分布区产生冗余噪声
  if (!multi || (!info.cards.length && info.cardPeakMb == null)) return "";
  if (compact) {
    const parts = [];
    if (info.cards.length > 1) parts.push(`<span class="sm mut num">${esc(info.line)}</span>`);
    if (info.unbalanced) parts.push(`<span class="badge b-warn tag-sm" ${tip(info.tip)}>显存不均</span>`);
    if (info.cardPeakMb != null) parts.push(`<span class="sm mut num" ${tip(info.tip)}>单卡峰 ${_fmtGib1(info.cardPeakMb)}G</span>`);
    return parts.join(" ");
  }
  const pills = info.cards.map(c => {
    const hi = info.cards.length > 1 && info.maxCard && c === info.maxCard && (info.unbalanced || info.diffMb >= 1024);
    return `<span class="vram-pill num${hi ? " hi" : ""}">#${esc(c.idx)} ${_fmtGib1(c.mb)}G${hi ? "↑" : ""}</span>`;
  }).join("");
  const meta = [];
  if (info.unbalanced) meta.push(`<span class="badge b-warn tag-sm" ${tip(info.tip)}>显存不均衡</span>`);
  if (info.cardPeakMb != null) meta.push(`<span class="sm mut num">单卡峰 <b>${_fmtGib1(info.cardPeakMb)}</b> GiB</span>`);
  if (info.peakMb != null) meta.push(`<span class="sm mut num">总峰 ${_fmtGib1(info.peakMb)} GiB</span>`);
  else if (info.totalMb != null && info.cards.length > 1) meta.push(`<span class="sm mut num">合计 ${_fmtGib1(info.totalMb)} GiB</span>`);
  return `<span class="vram-dist" ${tip(info.tip)}>${pills}${meta.join("")}</span>`;
}

// 推演 ETA 瓶颈归因唯一文案映射（#920，与 worker/pure.py ETA_REASON_KEYS 同口径；仅消费结构化枚举与数字，不含人称代词）
const _ETA_CAP_TEXT = Object.assign(Object.create(null), {
  ram: "内存记账空间偏紧，限制并发数",
  cpu: "CPU 核数记账偏紧，限制并发数",
  vram: "单卡显存容量偏紧，限制并发数",
  card_cap: "GPU 利用率已吃满，暂不加行",
  tag: "受同 tag 并发上限约束",
});
const _ETA_CAP_SHORT = Object.assign(Object.create(null), {ram: "内存受限", cpu: "CPU 受限", vram: "显存受限", card_cap: "卡已吃满", tag: "tag 限额"});
function etaReasonText(r) {
  if (!r || typeof r !== "object") return "";
  const nRaw = finiteNum(r.n);
  const n = nRaw != null && nRaw > 0 ? Math.round(nRaw) : 0;
  if (r.k === "ext_busy") return n ? `外部进程/预留占用 ${n} 张卡，可用算力减少` : "存在外部占卡，可用算力减少";
  if (r.k === "unknown_run") return n ? `有 ${n} 个未知时长在跑任务，推演按统计寿命估时释放` : "有未知时长在跑任务，推演按统计寿命估时释放";
  if (r.k === "host_cut") {
    const atRaw = finiteNum(r.at);
    const at = atRaw != null && atRaw > 0 && Number.isFinite(new Date(atRaw * 1000).getTime()) ? `将于 ${ts(atRaw)} ` : "";
    return n ? `有 ${n} 台临期/借用主机${at}退场，后半程算力减少` : `临期/借用主机${at}退场，后半程算力减少`;
  }
  if (r.k === "fair_share") return "多人共享算力池，公平份额分流影响排期";
  if (r.k === "static_cap") return (typeof r.sub === "string" && _ETA_CAP_TEXT[r.sub]) || "主机资源容量限制并发";
  return "";
}
function etaReasonShort(r) {
  if (!r || typeof r !== "object") return "";
  if (r.k === "ext_busy") return "外部占卡";
  if (r.k === "unknown_run") return "未知时长在跑";
  if (r.k === "host_cut") return "临期主机退场";
  if (r.k === "fair_share") return "公平份额分流";
  if (r.k === "static_cap") return (typeof r.sub === "string" && _ETA_CAP_SHORT[r.sub]) || "资源封顶";
  return "";
}
// 推演完成时间区间唯一格式化（#920，与 worker/pure.py clean_eta_hi 同口径；无有效 etaHi 或同精度/已过期时退回单值）
function _etaValidTs(v) {
  const x = finiteNum(v);
  return x != null && x > 0 && Number.isFinite(new Date(x * 1000).getTime()) ? x : null;
}
function etaHiValid(etaTs, etaHi) {
  const a = _etaValidTs(etaTs), b = _etaValidTs(etaHi);
  return a != null && b != null && b > a && ts(a) !== ts(b) ? Math.round(b) : null;
}
function etaRangeParts(etaTs, etaHi) {
  const a = _etaValidTs(etaTs);
  if (a == null) return {base: "—", hi: ""};
  const b = etaHiValid(a, etaHi);
  if (b == null) return {base: ts(a), hi: ""};
  const da = new Date(a * 1000), db = new Date(b * 1000);
  const sameDay = da.getFullYear() === db.getFullYear() && da.getMonth() === db.getMonth() && da.getDate() === db.getDate();
  return {base: ts(a), hi: sameDay ? tsHM(b) : ts(b)};
}
function etaRangeText(etaTs, etaHi) {
  const p = etaRangeParts(etaTs, etaHi);
  return p.hi ? `${p.base} ~ ${p.hi}` : p.base;
}
function etaDurRangeText(etaTs, etaHi, now) {
  const a = _etaValidTs(etaTs), t = finiteNum(now);
  if (a == null || t == null) return "";
  const base = a > t ? `剩余约 ${dur(a - t)}` : "即将完成";
  const b = etaHiValid(a, etaHi);
  if (b == null || b <= t) return base;
  const dHi = dur(b - t);
  if (a > t && dur(a - t) === dHi) return base;
  return `${base} ~ ${dHi}`;
}

// 平台自动续登状态与退避自愈唯一判定与文案（#917、#934）：顶栏胶囊、首页提示条、syncLine、池余量弹窗与自动运维抽屉共用
const RELOGIN_REASONS = Object.assign(Object.create(null), {expiring: "临期续登", expired: "掉线续登", init: "启动登录", manual: "手动重连", op: "操作按需登录"});
const reloginReasonText = k => (typeof k === "string" && k) ? (RELOGIN_REASONS[k] || k) : "";
function reloginBackoffInfo(ss) {
  const s = ss && typeof ss === "object" ? ss : {};
  const b = s.backoff && typeof s.backoff === "object" ? s.backoff : null;
  if (!b) return null;
  const attN = finiteNum(b.attempts), maxN = finiteNum(b.max_attempts);
  const attempts = attN != null && attN > 0 ? Math.round(attN) : 0;
  if (!attempts) return null;
  const max = maxN != null && maxN > 0 ? Math.round(maxN) : 3;
  const nextN = finiteNum(b.next_retry_at);
  const nextTs = safeTs(nextN);
  const atTs = safeTs(b.at);
  const err = typeof b.last_error === "string" ? b.last_error.trim() : "";
  return {attempts, max, nextAt: nextN, nextTs, atTs, err};
}
function reloginState(ss, autoOn = undefined, now = undefined) {
  const s = ss && typeof ss === "object" ? ss : {};
  const enabled = autoOn !== undefined ? !!autoOn : s.auto_relogin !== false;
  const curT = finiteNum(now) ?? (typeof D !== "undefined" ? finiteNum(D?.generated) : null) ?? 0;
  if (s.tripped || s.relogin_state === "tripped") return "tripped";
  const coolN = finiteNum(s.cooldown_until);
  const coolTs = safeTs(coolN);
  const inCool = !!(coolTs && coolN > curT);
  if (inCool || (s.relogin_state === "cooldown" && coolN == null)) return "cooldown";
  if (s.manual_logout || s.relogin_state === "manual_logout") return "manual_logout";
  const bo = reloginBackoffInfo(s);
  if (enabled && (s.relogin_state === "backoff" || bo)) return "backoff";
  return enabled ? "ok" : "off";
}
function reloginBackoffText(ss, {short = false} = {}) {
  const bo = reloginBackoffInfo(ss);
  const cnt = bo ? `${bo.attempts}/${bo.max}` : "";
  if (short) return cnt ? `自动续登重试中（${cnt}）` : "自动续登重试中";
  const head = cnt ? `已尝试 ${cnt} 次，` : "";
  const nextPart = bo?.nextTs ? `下次自动重试 ${bo.nextTs}` : "即将自动重试";
  const errPart = bo?.err ? `：${bo.err}` : "";
  return `${head}${nextPart}${errPart}`;
}

// 项目累计用量（卡·时 / CPU 核·时）唯一归一化、格式化与悬停说明（#1128/#1131，项目页 KPI、总览项目卡与管理/已归档/调度表共用）
/** @param {unknown} v */
function fmtUsageHrs(v) {
  const n = finiteNum(v);
  if (n == null || n <= 0) return "0";
  if (n < 0.1) return "<0.1";
  return n >= 1000 ? String(Math.round(n)) : n.toFixed(1).replace(/\.0$/, "");
}
/** @param {unknown} sec */
function fmtUsageDay(sec) {
  const n = finiteNum(sec);
  if (n == null || n <= 0) return "";
  const d = new Date(n * 1000);
  return Number.isFinite(d.getTime()) ? `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` : "";
}
/** @param {ProjectTotals | null | undefined} tot */
function projTotalsSummary(tot) {
  if (!tot || typeof tot !== "object") {
    return {
      ok: false, has: false, gh: 0, ch: 0, jobs: 0, byGpu: [], gpuDay: "", cpuDay: "",
      hasCpu: false, hasGpu: false, mainVal: "—", mainUnit: "", mainKind: "none",
    };
  }
  const gh = finiteNum(tot.gpu_h) ?? 0;
  const ch = finiteNum(tot.cpu_h) ?? 0;
  const jobs = Math.max(0, Math.round(finiteNum(tot.jobs) ?? 0));
  const byGpu = Array.isArray(tot.by_gpu)
    ? tot.by_gpu
      .filter(x => x && typeof x === "object" && typeof x.gpu === "string" && (finiteNum(x.gpu_h) ?? 0) > 0)
      .map(x => ({gpu: x.gpu || "未知型号", gpu_h: finiteNum(x.gpu_h) ?? 0}))
    : [];
  const gpuDay = fmtUsageDay(tot.gpu_since);
  const cpuDay = fmtUsageDay(tot.cpu_since);
  const mainKind = gh > 0 ? "gpu" : ch > 0 ? "cpu" : "none";
  return {
    ok: true,
    has: gh > 0 || ch > 0 || jobs > 0,
    gh,
    ch,
    jobs,
    byGpu,
    gpuDay,
    cpuDay,
    hasCpu: ch > 0 || !!cpuDay,
    hasGpu: gh > 0 || byGpu.length > 0 || !!gpuDay,
    mainVal: mainKind === "gpu" ? fmtUsageHrs(gh) : mainKind === "cpu" ? fmtUsageHrs(ch) : "—",
    mainUnit: mainKind === "gpu" ? "卡·时" : mainKind === "cpu" ? "核·时" : "",
    mainKind,
  };
}
/**
 * 汇总多份项目累计用量（如调度表按人折叠行跨项目累加，唯一实现，#1134）。
 * 跳过 null/undefined/非对象及三项累计均为 0 的空桶（防空桶脏字段污染 since/by_gpu）；
 * 无任何有效对象返回 null，全为空桶返回干净零对象。
 * @param {Iterable<ProjectTotals | null | undefined> | null | undefined} list
 * @returns {ProjectTotals | null}
 */
function sumProjectTotals(list) {
  if (!list || typeof list[Symbol.iterator] !== "function") return null;
  let seen = false, gpuH = 0, cpuH = 0, jobs = 0;
  /** @type {number | null} */
  let gpuSince = null;
  /** @type {number | null} */
  let cpuSince = null;
  /** @type {Map<string, number>} */
  const byGpuMap = new Map();
  for (const tot of list) {
    if (!tot || typeof tot !== "object" || Array.isArray(tot)) continue;
    if (finiteNum(tot.gpu_h) == null && finiteNum(tot.cpu_h) == null && finiteNum(tot.jobs) == null) continue;
    seen = true;
    const u = projTotalsSummary(tot);
    const gh = Math.max(0, u.gh), ch = Math.max(0, u.ch), j = u.jobs;
    if (gh <= 0 && ch <= 0 && j <= 0) continue;
    gpuH += gh;
    cpuH += ch;
    jobs += j;
    if (gh > 0) {
      const gs = finiteNum(tot.gpu_since);
      if (gs != null && gs > 0 && (gpuSince == null || gs < gpuSince)) gpuSince = gs;
      for (const b of u.byGpu) {
        byGpuMap.set(b.gpu, (byGpuMap.get(b.gpu) || 0) + b.gpu_h);
      }
    }
    if (ch > 0 || j > 0) {
      const cs = finiteNum(tot.cpu_since);
      if (cs != null && cs > 0 && (cpuSince == null || cs < cpuSince)) cpuSince = cs;
    }
  }
  if (!seen) return null;
  const ghOut = +(gpuH.toFixed(3)), chOut = +(cpuH.toFixed(3));
  if (ghOut <= 0 && chOut <= 0 && jobs <= 0) {
    return {gpu_h: 0, cpu_h: 0, jobs: 0, by_gpu: [], gpu_since: null, cpu_since: null};
  }
  const byGpu = [...byGpuMap.entries()]
    .map(([gpu, val]) => ({gpu, gpu_h: +(val.toFixed(3))}))
    .filter(x => x.gpu_h > 0)
    .sort((a, b) => b.gpu_h - a.gpu_h || a.gpu.localeCompare(b.gpu));
  return {
    gpu_h: ghOut,
    cpu_h: chOut,
    jobs,
    by_gpu: byGpu,
    gpu_since: gpuSince,
    cpu_since: cpuSince,
  };
}
function usageAccountingText() {
  return "永久累计含在跑用量，明细过期后仍保留。拼卡按显存占比分摊，估值和实测都缺时等分，每卡合计最多一份。让卡、挂起、保活和代收不计卡时。";
}
/** @param {ProjectTotals | null | undefined} tot */
function projTotalsTip(tot) {
  const u = projTotalsSummary(tot);
  if (!u.ok) return "累计用量：暂无记录";
  const lines = [];
  if (u.has) {
    lines.push(u.gh > 0 && !u.hasCpu
      ? `累计用量：${fmtUsageHrs(u.gh)} 卡·时（共 ${u.jobs} 次任务，CPU 核·时待新任务累计）`
      : `累计用量：${fmtUsageHrs(u.gh)} 卡·时 · ${fmtUsageHrs(u.ch)} 核·时（共 ${u.jobs} 次任务）`);
  } else {
    lines.push("累计用量：暂无记录");
  }
  if (u.byGpu.length) {
    lines.push("按卡型拆分：" + u.byGpu.map(x => `${x.gpu} ${fmtUsageHrs(x.gpu_h)} 卡·时`).join(" · "));
  }
  if (u.gpuDay && u.cpuDay) {
    lines.push(u.gpuDay === u.cpuDay ? `统计起点：${u.gpuDay} 起（卡·时与 CPU 核·时同步累计）` : `统计起点：卡·时自 ${u.gpuDay} 起 · CPU 核·时自 ${u.cpuDay} 起`);
  } else if (u.gpuDay) {
    lines.push(`统计起点：卡·时自 ${u.gpuDay} 起（尚未采到实测 CPU 核·时，历史旧行不按峰值伪造）`);
  } else if (u.cpuDay) {
    lines.push(`统计起点：CPU 核·时自 ${u.cpuDay} 起`);
  }
  lines.push(usageAccountingText());
  return lines.join("\n");
}
/**
 * @param {ProjectTotals | null | undefined} tot
 * @param {{prefix?: string, sep?: string, cls?: string, empty?: string}} [opt]
 */
function projTotalsHtml(tot, {prefix = "", sep = " · ", cls = "proj-tot num", empty = ""} = {}) {
  const u = projTotalsSummary(tot);
  if (!u.ok) return empty ? `<span class="sm mut">${esc(empty)}</span>` : "";
  const tipAttr = tip(projTotalsTip(tot));
  if (!u.has) {
    return empty ? `<span class="sm mut" ${tipAttr}>${esc(empty)}</span>` : "";
  }
  const txt = u.gh > 0 && !u.hasCpu
    ? `${prefix}${fmtUsageHrs(u.gh)} 卡·时`
    : `${prefix}${fmtUsageHrs(u.gh)} 卡·时${sep}${fmtUsageHrs(u.ch)} 核·时`;
  return `<span class="${esc(cls)}" ${tipAttr}>${esc(txt)}</span>`;
}

/**
 * 轻量自绘单选筛选菜单唯一实现（工作台记录页与项目页共用，无原生 <select>、无绝对定位叠图标，#1162）。
 * @typedef {{
 *   value: string,
 *   label: string,
 *   display?: string,
 *   count?: number | string | null,
 *   dot?: string,
 *   search?: string,
 *   disabled?: boolean,
 * }} FilterMenuOption
 * @typedef {{
 *   key: string,
 *   id?: string,
 *   prefix?: string,
 *   allLabel?: string,
 *   value?: string,
 *   active?: boolean,
 *   options: FilterMenuOption[],
 *   open?: boolean,
 *   query?: string,
 *   searchThreshold?: number,
 *   searchPlaceholder?: string,
 *   ariaLabel?: string,
 *   icoHtml?: string,
 *   cls?: string,
 *   popCls?: string,
 *   wrapCls?: string,
 *   attrs?: string,
 *   tipText?: string,
 * }} FilterMenuOpts
 */
/** @param {string} key */
function filterMenuDomId(key) {
  return "fm-" + String(key || "").replace(/[^a-zA-Z0-9_-]/g, "_");
}
/**
 * 读取当前已展开筛选浮层内搜索框的实时输入值（用于局部重绘时保留用户输入与过滤结果，#1162）。
 * @param {string} key
 * @returns {string}
 */
function filterMenuQuery(key) {
  const panel = document.getElementById(filterMenuDomId(key) + "-panel");
  const inp = /** @type {HTMLInputElement | null} */ (panel?.querySelector?.(".fm-q"));
  return inp && typeof inp.value === "string" ? inp.value : "";
}
/** @param {FilterMenuOpts} opts */
function filterMenu(opts) {
  const o = opts || {key: "", options: []};
  const key = String(o.key || "");
  const btnId = o.id || filterMenuDomId(key);
  const panelId = btnId + "-panel";
  const curVal = o.value == null ? "" : String(o.value);
  const list = Array.isArray(o.options) ? o.options : [];
  const active = typeof o.active === "boolean" ? o.active : curVal !== "";
  const hit = list.find(x => String(x.value) === curVal);
  const curText = active ? (hit?.display || hit?.label || curVal) : (o.allLabel || "全部");
  const open = !!o.open;
  const threshold = o.searchThreshold == null ? 8 : o.searchThreshold;
  const showSearch = list.length > threshold;
  const query = o.query != null ? String(o.query) : (open && showSearch ? filterMenuQuery(key) : "");
  const qNorm = query.trim().toLowerCase();
  const ariaLabel = o.ariaLabel || (o.prefix ? `按${o.prefix}筛选` : "筛选");
  const fullTip = o.tipText || (o.prefix ? `${o.prefix}：${curText}` : curText);
  const tipAttr = !open && fullTip ? " " + tip(fullTip) : "";
  const btn = `<button type="button" id="${esc(btnId)}" class="btn fm-btn${active ? " on" : ""}${o.cls ? " " + o.cls : ""}" data-fmenu="${esc(key)}" aria-haspopup="listbox" aria-expanded="${open}" aria-controls="${esc(panelId)}" aria-label="${esc(ariaLabel)}"${tipAttr}${o.attrs ? " " + o.attrs : ""}>`
    + `${o.icoHtml || ""}${o.prefix ? `<span class="fm-pre">${esc(o.prefix)}：</span>` : ""}<span class="fm-val">${esc(curText)}</span><span class="pm-caret" aria-hidden="true">${open ? "▴" : "▾"}</span></button>`;
  let popHtml = "";
  if (open) {
    let visCount = 0;
    const itemsHtml = list.map(it => {
      const iv = it.value == null ? "" : String(it.value);
      const sel = iv === curVal;
      const searchStr = String(it.search != null ? it.search : `${it.label} ${iv}`).toLowerCase();
      const hidden = !!(showSearch && qNorm && !searchStr.includes(qNorm));
      if (!hidden) visCount++;
      const dotHtml = it.dot ? `<span class="dot fm-dot" style="background:${esc(it.dot)}"></span>` : "";
      const cntHtml = it.count != null && it.count !== "" ? `<span class="fm-cnt num">${esc(String(it.count))}</span>` : "";
      return `<button type="button" class="pm-item fm-opt${sel ? " on" : ""}" role="option" aria-selected="${sel}" data-fmopt="${esc(key)}" data-fmval="${esc(iv)}" data-fmsearch="${esc(searchStr)}"${hidden ? " hidden" : ""}${it.disabled ? " disabled" : ""}>`
        + `<span class="pm-ck" aria-hidden="true">${sel ? "✓" : ""}</span>${dotHtml}<span class="pm-txt"><span class="pm-lbl">${esc(it.label)}</span></span>${cntHtml}</button>`;
    }).join("");
    const searchHtml = showSearch
      ? `<div class="fm-qwrap"><input type="search" class="fm-q" data-fmq="${esc(key)}" value="${esc(query)}" placeholder="${esc(o.searchPlaceholder || `搜索${o.prefix || "选项"}…`)}" aria-label="${esc(`搜索${o.prefix || "选项"}`)}" autocomplete="off"></div>`
      : "";
    popHtml = `<div class="pop pop-menu fm-pop${o.popCls ? " " + o.popCls : ""}" id="${esc(panelId)}" data-fmpop="${esc(key)}" role="dialog" aria-label="${esc(ariaLabel)}">`
      + `${searchHtml}<div class="fm-list" role="listbox" aria-label="${esc(ariaLabel)}">${itemsHtml}<div class="fm-empty sm mut"${visCount ? " hidden" : ""}>没有匹配的选项</div></div></div>`;
  }
  return `<div class="popw pop-l fmw${o.wrapCls ? " " + o.wrapCls : ""}">${btn}${popHtml}</div>`;
}
/**
 * 单选筛选浮层内即时搜索过滤（就地显隐，不重绘、不丢焦点）。
 * @param {HTMLInputElement | null | undefined} inp
 * @returns {number}
 */
function filterMenuSearch(inp) {
  const panel = /** @type {HTMLElement | null} */ (inp?.closest?.("[data-fmpop]"));
  if (!panel) return 0;
  const q = String(inp.value || "").trim().toLowerCase();
  let vis = 0;
  for (const el of panel.querySelectorAll("[data-fmopt]")) {
    const h = /** @type {HTMLElement} */ (el);
    const s = (h.dataset?.fmsearch || h.textContent || "").toLowerCase();
    const ok = !q || s.includes(q);
    h.hidden = !ok;
    if (ok) vis++;
  }
  const emp = /** @type {HTMLElement | null} */ (panel.querySelector(".fm-empty"));
  if (emp) emp.hidden = vis > 0;
  filterMenuPlace(panel);
  return vis;
}
/**
 * 单选筛选浮层键盘导航（Esc 关闭、上下箭头与 Home/End 移焦、搜索框回车选首项）。
 * @param {KeyboardEvent} e
 * @param {(() => void) | null | undefined} onClose
 * @returns {boolean}
 */
function filterMenuKey(e, onClose) {
  const target = /** @type {HTMLElement | null} */ (e?.target);
  const panel = target?.closest?.("[data-fmpop]");
  if (!panel) return false;
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation?.();
    onClose?.();
    return true;
  }
  const opts = [...panel.querySelectorAll("[data-fmopt]")]
    .map(x => /** @type {HTMLButtonElement} */ (x))
    .filter(x => !x.hidden && !x.disabled);
  const qInp = /** @type {HTMLInputElement | null} */ (panel.querySelector(".fm-q"));
  if (e.key === "Enter" && target === qInp && !e.isComposing) {
    if (opts.length) {
      e.preventDefault();
      opts[0].click();
      return true;
    }
    return false;
  }
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(e.key) || !opts.length) return false;
  e.preventDefault();
  const idx = opts.indexOf(/** @type {HTMLButtonElement} */ (target));
  if (e.key === "Home") { opts[0].focus?.(); return true; }
  if (e.key === "End") { opts[opts.length - 1].focus?.(); return true; }
  if (e.key === "ArrowDown") {
    opts[idx < 0 ? 0 : (idx + 1) % opts.length].focus?.();
    return true;
  }
  if (e.key === "ArrowUp") {
    if (idx === 0 && qInp) qInp.focus?.();
    else opts[idx <= 0 ? opts.length - 1 : idx - 1].focus?.();
    return true;
  }
  return false;
}
/**
 * 读取某文档中可见固定/吸顶栏（如 #tabbar / #top）的矩形，隐藏或零尺寸时返回 null。
 * @param {Window} win
 * @param {string} id
 * @param {boolean} [needFixed]
 * @returns {DOMRect | null}
 */
function _visChromeRect(win, id, needFixed = false) {
  try {
    const el = win?.document?.getElementById?.(id);
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    if (typeof win.getComputedStyle === "function") {
      const cs = win.getComputedStyle(el);
      if (!cs || cs.display === "none" || cs.visibility === "hidden") return null;
      if (needFixed && cs.position !== "fixed" && cs.position !== "sticky") return null;
    }
    const r = el.getBoundingClientRect();
    return r && r.height > 0 && r.width > 0 ? r : null;
  } catch (e) { return null; }
}
/**
 * 计算当前真正未被父 iframe / 固定底栏顶栏裁切且未被软键盘遮挡的纵向可视区间 [top, bottom]（当前窗口视口坐标，#1162）。
 * @param {[number, number] | null} [band]
 * @returns {[number, number]}
 */
function visualViewBand(band = null) {
  const h = window.innerHeight || document.documentElement?.clientHeight || 0;
  let [bt, bb] = Array.isArray(band) && band.length >= 2 ? [Number(band[0]), Number(band[1])] : viewBand();
  if (!Number.isFinite(bt) || !Number.isFinite(bb) || bb <= bt) { bt = 0; bb = h; }
  let inIframe = false;
  try {
    const f = window.frameElement;
    if (f && parent && parent !== window) {
      inIframe = true;
      const r = f.getBoundingClientRect();
      const pvv = parent.visualViewport;
      if (pvv && pvv.height > 0) {
        const pt = Math.max(0, (pvv.offsetTop || 0) - r.top);
        const pb = Math.min(h || Infinity, (pvv.offsetTop || 0) + pvv.height - r.top);
        if (pb > pt) {
          const nt = Math.max(bt, pt), nb = Math.min(bb, pb);
          if (nb > nt) { bt = nt; bb = nb; }
        }
      }
      // 避开父页面可见吸顶顶栏（#top）与固定底栏（#tabbar）；软键盘盖过底栏时取更小的底边
      const pTopR = _visChromeRect(parent, "top", true);
      if (pTopR) {
        const topBot = pTopR.bottom - r.top;
        if (topBot > bt && topBot < bb) bt = topBot;
      }
      const pTabR = _visChromeRect(parent, "tabbar", true);
      if (pTabR) {
        const tabTop = pTabR.top - r.top;
        if (tabTop > bt && tabTop < bb) bb = tabTop;
      }
    }
  } catch (e) {}
  const vv = window.visualViewport;
  if (vv && vv.height > 0) {
    const vvt = Math.max(0, vv.offsetTop || 0);
    const vvb = vvt + vv.height;
    if (vvb > vvt) {
      const nt = Math.max(bt, vvt), nb = Math.min(bb, vvb);
      if (nb > nt) { bt = nt; bb = nb; }
      else if (!(bb > bt)) { bt = vvt; bb = vvb; }
    }
  }
  if (!inIframe) {
    const ownTabR = _visChromeRect(window, "tabbar", true);
    if (ownTabR && ownTabR.top > bt && ownTabR.top < bb) bb = ownTabR.top;
  }
  return bb > bt ? [bt, bb] : [0, Math.max(0, h)];
}
/**
 * 桌面端非 fixed 浮层纵向翻折与限高唯一实现（filterMenuPlace 与 fitPops 共用，绝不突破实际可用空间，#1162）。
 * @param {HTMLElement} panel
 * @param {{top: number, bottom: number} | null | undefined} anchor
 * @param {number} vt
 * @param {number} vb
 * @param {{limitHeight?: boolean}} [opt]
 */
function placePopVert(panel, anchor, vt, vb, {limitHeight = false} = {}) {
  if (!panel || !anchor || !(vb > vt)) return;
  const r = panel.getBoundingClientRect();
  const pad = 8, gap = 6;
  const bandAvail = Math.max(0, Math.floor(vb - vt - pad * 2));
  if (r.bottom <= vb - pad && r.top >= vt + pad) return;
  const below = Math.floor(vb - anchor.bottom - pad - gap);
  const above = Math.floor(anchor.top - vt - pad - gap);
  if (above > below && above > 0) {
    panel.style.top = "auto";
    panel.style.bottom = "calc(100% + 6px)";
    if (limitHeight) panel.style.maxHeight = `${Math.min(above, bandAvail)}px`;
  } else if (below > 0) {
    if (limitHeight && r.bottom > vb - pad) panel.style.maxHeight = `${Math.min(below, bandAvail)}px`;
  } else if (bandAvail > 0) {
    // 上下空间均不足（极矮视口或锚点被挤出）：回退到可视区内定位并严格按实际可用高限高
    panel.style.bottom = "auto";
    panel.style.top = `${Math.round(vt + pad - anchor.top)}px`;
    if (limitHeight) panel.style.maxHeight = `${bandAvail}px`;
  }
}
/**
 * 单选筛选浮层视口边界适配（复用 visualViewBand() 与 placePopVert()，同时兼容软键盘 visualViewport 缩小、短视口硬上限与窄屏高 iframe 父滚动，#1162）。
 * @param {HTMLElement | null | undefined} panel
 * @param {[number, number] | null} [band]
 */
function filterMenuPlace(panel, band = null) {
  if (!panel || typeof getComputedStyle !== "function" || typeof panel.getBoundingClientRect !== "function") return;
  panel.style.left = panel.style.right = panel.style.top = panel.style.bottom = panel.style.maxHeight = "";
  const [vt, vb] = visualViewBand(band);
  const vw = document.documentElement?.clientWidth || window.innerWidth || 0;
  const bandH = vb > vt ? vb - vt : 0;
  if (getComputedStyle(panel).position === "fixed") {
    if (bandH > 0) {
      const pad = bandH > 40 ? 10 : Math.max(0, Math.floor(bandH / 8));
      const avail = Math.max(0, Math.floor(bandH - pad * 2));
      const maxH = Math.min(avail, Math.max(360, Math.round(bandH * 0.72)));
      panel.style.maxHeight = `${maxH}px`;
      const measured = panel.offsetHeight || panel.getBoundingClientRect().height || maxH;
      const h = Math.min(measured, maxH);
      panel.style.bottom = "auto";
      panel.style.top = `${Math.max(Math.round(vt + pad), Math.round(vb - pad - h))}px`;
    }
    return;
  }
  const r = panel.getBoundingClientRect();
  if (vw && r.right > vw - 8) {
    panel.style.left = "auto";
    panel.style.right = "0";
    const r2 = panel.getBoundingClientRect();
    if (r2.left < 8) {
      panel.style.right = "auto";
      panel.style.left = `${Math.round(8 - r2.left)}px`;
    }
  }
  placePopVert(panel, panel.parentElement?.getBoundingClientRect?.(), vt, vb, {limitHeight: true});
}
/**
 * 统一绑定/解绑筛选浮层视口监听（window.visualViewport 与同源 parent 窗口/visualViewport，#1162）。
 * @param {{targets: Array<[EventTarget, string, EventListener]>} | null} cur
 * @param {boolean} on
 * @param {() => void} onUpdate
 * @returns {{targets: Array<[EventTarget, string, EventListener]>} | null}
 */
function filterMenuViewportBind(cur, on, onUpdate) {
  if (!on) {
    if (!cur) return null;
    for (const [tgt, ev, fn] of cur.targets) {
      try { tgt.removeEventListener?.(ev, fn); } catch (e) {}
    }
    return null;
  }
  if (cur) return cur;
  /** @type {Array<[EventTarget, string, EventListener]>} */
  const targets = [];
  const fn = () => { onUpdate?.(); };
  /** @param {EventTarget | null | undefined} tgt @param {string} ev */
  const add = (tgt, ev) => {
    if (!tgt?.addEventListener) return;
    try {
      tgt.addEventListener(ev, fn, {passive: true});
      targets.push([tgt, ev, fn]);
    } catch (e) {}
  };
  add(window.visualViewport, "resize");
  add(window.visualViewport, "scroll");
  try {
    if (parent && parent !== window) {
      add(parent, "scroll");
      add(parent, "resize");
      add(parent.visualViewport, "resize");
      add(parent.visualViewport, "scroll");
    }
  } catch (e) {}
  return {targets};
}
/**
 * 打开筛选浮层后的聚焦辅助（有搜索框先聚搜索框，否则聚焦当前选中项）。
 * @param {string} key
 */
function filterMenuFocusOpen(key) {
  const panel = document.getElementById(filterMenuDomId(key) + "-panel");
  if (!panel) return;
  const qInp = /** @type {HTMLElement | null} */ (panel.querySelector?.(".fm-q"));
  if (qInp) { qInp.focus?.(); return; }
  const cur = /** @type {HTMLElement | null} */ (panel.querySelector?.(".fm-opt.on:not([hidden])") || panel.querySelector?.(".fm-opt:not([hidden])"));
  cur?.focus?.();
}

/* ---------- 剪贴板复制（全站唯一实现，#1173） ---------- */
/**
 * 将纯文本复制到系统剪贴板，优先使用 Clipboard API，不支持时降级到临时 textarea。
 * @param {string} text
 * @returns {Promise<boolean>}
 */
async function copyText(text) {
  const s = String(text ?? "");
  try {
    if (navigator?.clipboard?.writeText) {
      await navigator.clipboard.writeText(s);
      return true;
    }
  } catch (e) {}
  try {
    if (typeof document === "undefined" || !document.body) return false;
    const ta = document.createElement("textarea");
    ta.value = s;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    ta.style.pointerEvents = "none";
    document.body.appendChild(ta);
    ta.select?.();
    const ok = typeof document.execCommand === "function" ? !!document.execCommand("copy") : false;
    ta.remove?.();
    return ok;
  } catch (e) {
    return false;
  }
}

/**
 * 渲染紧凑可点击复制的目标 ID 按钮（复用全局 [data-copy] 委托与 copyText，原生 button 支持键盘聚焦与激活）。
 * @param {string} id
 * @param {string} [cls]
 */
function copyIdCode(id, cls = "") {
  const s = String(id ?? "").trim();
  if (!s) return "";
  const extra = cls ? ` ${cls}` : "";
  return `<button type="button" class="copy-id${extra}" data-copy="${esc(s)}" aria-label="${esc(`复制 ID ${s}`)}" ${tip("点击复制 ID")}>${esc(s)}</button>`;
}

/* ---------- 全站统一任务实时日志（#1173 / #1303，Colab 池、算力池、主机与项目页共用唯一实现） ---------- */
// 统一 `>_` 圆角终端框线性图标（Lucide square-terminal 风格，双页共用零重复）
const LOG_TERM_SVG = '<svg class="ico lt-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="3"/><path d="m7 9.5 3.5 3L7 15.5"/><path d="M12.5 15.5h4.5"/></svg>';
/**
 * 返回统一的 `>_` 圆角终端框图标 SVG。
 * @param {string} [cls]
 */
function logTermIcon(cls = "") {
  if (!cls) return LOG_TERM_SVG;
  return LOG_TERM_SVG.replace('class="ico lt-ico"', `class="${esc(`ico lt-ico ${cls}`)}"`);
}
function logTailParams(q) {
  const n = logTailNorm(q);
  const p = new URLSearchParams();
  if (n.project) p.set("project", n.project);
  if (n.host) p.set("host", n.host);
  if (n.jobs) p.set("jobs", n.jobs);
  if (n.job) p.set("job", n.job);
  if (n.attempt_id) p.set("attempt_id", n.attempt_id);
  if (n.root) p.set("root", n.root);
  return p;
}
/**
 * 归一化任务日志查询参数。
 * @param {Record<string, any> | null | undefined} q
 */
function logTailNorm(q) {
  const o = q && typeof q === "object" ? q : {};
  return {
    project: String(o.project || "").trim(),
    host: String(o.host || "").trim(),
    jobs: String(o.jobs || o.queue || "").trim(),
    job: String(o.job || o.name || "").trim(),
    attempt_id: String(o.attempt_id || "").trim(),
    root: String(o.root || "").trim(),
    artifact_dir: String(o.artifact_dir || "").trim(),
  };
}
/**
 * 生成任务日志查询唯一键（含 root，缓存、防串台与离线合成日志共用）。
 * @param {Record<string, any>} q
 */
function logTailKey(q) {
  const n = logTailNorm(q);
  return [n.project, n.host, n.jobs, n.job, n.attempt_id, n.root].join("|");
}
/**
 * 拼装受控任务日志只读接口 URL（64 KiB / 1000 行纯文本，每次请求重鉴权）。
 * @param {Record<string, any>} q
 * @param {string} [apiPrefix]
 * @param {number} [lines]
 */
function logTailUrl(q, apiPrefix = "", lines = 1000) {
  const p = logTailParams(q);
  p.set("lines", String(Math.max(1, Math.min(1000, Number(lines) || 1000))));
  return `${apiPrefix}api/queue/log?${p.toString()}`;
}
/**
 * 统一解析任务对应的后端 /api/queue/log 宿主标识（唯一实现）：
 * - Colab 池任务返回 `colab:<owner>`；
 * - 共有算力池共享清单任务（命中 j.shared、主机 status.shared_lists/todo 或快照 D.regs 共享登记）返回逻辑池入口 `pool:<id>`（或 `domain`）；
 * - 其余直投单机任务（含开放型算力池直投）返回物理主机 id。
 * @param {any} j
 * @param {any} [h]
 * @param {any[]} [regs]
 * @returns {string}
 */
function logTailHostForJob(j, h = null, regs = null) {
  const hostObj = h || j?.h || null;
  // 与后端 worker/pure.py pool_host_id/source_host 严格对齐：默认池 "pool" 保持 "pool"，命名池 "a100" → "pool:a100"，域 "domain" 保持 "domain"
  const fmtEntry = v => {
    const s = String(v || "").trim();
    if (!s) return "";
    if (s === DOMAIN_ID || isPoolId(s) || s.startsWith("colab:")) return s;
    return `pool:${s}`;
  };
  // POSIX 路径大小写敏感：仅统一分隔符、压缩重复斜杠并去末尾斜杠，绝不做 .toLowerCase()
  const normP = s => String(s || "").trim().replace(/\\/g, "/").replace(/\/+/g, "/").replace(/\/+$/, "");
  const listKey = (r, q) => {
    const nr = normP(r), nq = normP(q);
    return (nr && nq) ? `${nr}/${nq}` : nq;
  };
  const sameList = (r1, q1, r2, q2) => {
    const nq1 = normP(q1), nq2 = normP(q2);
    if (!nq1 || !nq2) return false;
    const nr1 = normP(r1), nr2 = normP(r2);
    if (nr1 && nr2) return `${nr1}/${nq1}` === `${nr2}/${nq2}`;
    return nq1 === nq2;
  };
  if (j?.pool_id && String(j.pool_id).startsWith("colab:")) return String(j.pool_id);
  if (j?.host && String(j.host).startsWith("colab:")) return String(j.host);
  if (hostObj?.colab_pool && String(hostObj.colab_pool).startsWith("colab:")) return String(hostObj.colab_pool);
  if (hostObj && !hostSupports(hostObj, "job_log").ok) return "";
  if (j?.shared) {
    if (typeof j.shared === "string") return fmtEntry(j.shared);
    if (j.pool_id || hostObj?.pool_id) return fmtEntry(j.pool_id || hostObj.pool_id);
  }
  const jProj = String(j?.project || j?.link || "").trim();
  const jRoot = String(j?.root || "").trim();
  const jQueue = String(j?.queue || j?.jobs || "").trim();
  if (jProj && jQueue) {
    const st = hostObj?.status;
    for (const sl of (st?.shared_lists || [])) {
      if (!sl || !sl.pool || sl.project !== jProj) continue;
      if (sameList(sl.root, sl.jobs, jRoot, jQueue)) return fmtEntry(sl.pool);
    }
    for (const ln of (st?.todo || [])) {
      if (!ln || !ln.shared || ln.project !== jProj) continue;
      if (sameList(ln.root, ln.queue, jRoot, jQueue)) return fmtEntry(ln.shared);
    }
    const allRegs = Array.isArray(regs) ? regs : (typeof D !== "undefined" && Array.isArray(D?.regs) ? D.regs : []);
    const targetKey = listKey(jRoot, jQueue);
    let physMatch = "";
    for (const rx of allRegs) {
      const rh = String(rx?.host || "").trim();
      for (const rq of (rx?.queues || [])) {
        if (!rq || rq.project !== jProj) continue;
        if (!sameList(rq.root, rq.jobs, jRoot, jQueue) && listKey(rq.root, rq.jobs) !== targetKey) continue;
        if (rh === DOMAIN_ID || isPoolId(rh) || rq.shared) {
          return fmtEntry(rh === DOMAIN_ID || isPoolId(rh) ? rh : rq.shared);
        }
        if (hostObj?.id && rh === hostObj.id) physMatch = rh;
      }
    }
    if (physMatch) return physMatch;
  }
  const directId = String(hostObj?.id || j?.host || "").trim();
  if (directId) return directId;
  if (j?.pool_id) return fmtEntry(j.pool_id);
  return "";
}
/**
 * 生成打开全站统一任务日志抽屉/弹窗的终端图标按钮（唯一实现，#1303）：
 * - 默认紧凑图标模式（`withLabel: false`）：22×22 柔和幽灵图标按钮，用于密集行/表格/卡片槽位；
 * - 文字模式（`withLabel: true`）：`>_` 图标 +「日志」，用于宽松底栏与已有文字按钮同排齐平。
 * @param {Record<string, any>} q
 * @param {{withLabel?: boolean, iconOnly?: boolean, label?: string, cls?: string, title?: string, ariaLabel?: string}} [opts]
 */
function logTailBtn(q, opts = {}) {
  const n = logTailNorm(q);
  if (!n.project || !n.host || !n.jobs || !n.job) return "";
  const withLabel = opts.withLabel !== undefined ? !!opts.withLabel : (opts.iconOnly === false);
  const label = opts.label || "日志";
  const baseCls = withLabel ? "btn mini-btn logtail-btn lt-lbl" : "lt-ib logtail-btn";
  const extraCls = String(opts.cls || "").trim();
  const cls = extraCls ? `${baseCls} ${extraCls}` : baseCls;
  const tipTxt = opts.title || "查看实时日志";
  const ariaTxt = opts.ariaLabel || `查看任务 ${n.job} 实时日志`;
  const attrs = [
    `data-logtail="1"`,
    `data-lt-project="${esc(n.project)}"`,
    `data-lt-host="${esc(n.host)}"`,
    `data-lt-jobs="${esc(n.jobs)}"`,
    `data-lt-job="${esc(n.job)}"`,
    n.attempt_id ? `data-lt-attempt="${esc(n.attempt_id)}"` : "",
    n.root ? `data-lt-root="${esc(n.root)}"` : "",
    n.artifact_dir ? `data-lt-art="${esc(n.artifact_dir)}"` : "",
    `aria-label="${esc(ariaTxt)}"`,
    tip(tipTxt),
  ].filter(Boolean).join(" ");
  const inner = withLabel ? `${LOG_TERM_SVG}<span>${esc(label)}</span>` : LOG_TERM_SVG;
  return `<button type="button" class="${esc(cls)}" ${attrs}>${inner}</button>`;
}
/**
 * 从带有 data-lt-* 的按钮读取任务日志查询参数。
 * @param {HTMLElement | null | undefined} el
 */
function logTailFromEl(el) {
  if (!el?.dataset) return null;
  const d = el.dataset;
  return logTailNorm({
    project: d.ltProject,
    host: d.ltHost,
    jobs: d.ltJobs,
    job: d.ltJob,
    attempt_id: d.ltAttempt,
    root: d.ltRoot,
    artifact_dir: d.ltArt,
  });
}
/**
 * 归一化后端 /api/queue/log 或离线合成日志的返回体（兼容 online/source/offline_notice 真实契约）。
 * @param {Record<string, any>} j
 * @param {Record<string, any>} n
 */
function _normLogTailResp(j, n) {
  const text = typeof j.text === "string" ? j.text : (Array.isArray(j.lines) ? j.lines.join("\n") : (typeof j.log === "string" ? j.log : ""));
  const source = String(j.source || "");
  const isOnline = j.online !== undefined ? !!j.online : (j.live !== false && !j.offline && source !== "offline");
  const isOffline = !isOnline || !!j.offline || source === "offline";
  const note = String(j.offline_notice || j.note || "");
  return {
    ok: true,
    text,
    lines: typeof j.lines === "number" ? j.lines : (text ? text.split("\n").length : 0),
    truncated: !!j.truncated,
    online: isOnline,
    live: isOnline,
    offline: isOffline,
    source,
    note,
    offline_notice: note,
    artifact_dir: String(j.artifact_dir || n.artifact_dir || ""),
    updated_at: j.updated_at || j.log_mtime || Date.now() / 1000,
  };
}
const LOG_TAIL_TIMEOUT_MS = 25000;
const LOG_TAIL_TIMEOUT_MSG = "读取实时日志超时，请稍后点「刷新」重试";
/**
 * 取消任务日志状态对象上的在途请求。
 * @param {any} st
 */
function logTailAbort(st) {
  if (!st?._ac) return;
  const ac = st._ac;
  st._ac = null;
  try { ac.abort(); } catch (e) {}
}
/**
 * 发起一次任务实时日志拉取（离线优先读合成夹具 _queue_logs，在线走 GET /api/queue/log）。
 * 单次拉取默认 25 秒超时（给后端 20 秒总预算留 5 秒网络余量），支持外部 signal 主动取消并清理定时器。
 * @param {Record<string, any>} q
 * @param {{apiPrefix?: string, lines?: number, signal?: AbortSignal, timeoutMs?: number}} [opts]
 */
async function logTailFetch(q, opts = {}) {
  const n = logTailNorm(q);
  const k = logTailKey(n);
  const kNoRoot = [n.project, n.host, n.jobs, n.job, n.attempt_id].join("|");
  const kNoAtt = `${n.project}|${n.host}|${n.jobs}|${n.job}|`;
  const snapLogs = /** @type {any} */ (typeof D !== "undefined" ? D : null)?._queue_logs;
  const mock = snapLogs && (snapLogs[k] || snapLogs[kNoRoot] || snapLogs[kNoAtt]);
  if (mock) {
    return typeof mock === "string"
      ? _normLogTailResp({text: mock, online: false, source: "sqlite_cache"}, n)
      : _normLogTailResp(mock, n);
  }
  if (typeof LIVE !== "undefined" && !LIVE) {
    return {ok: false, offline: true, online: false, error: "离线预览模式下未包含该任务的实时日志"};
  }
  const url = logTailUrl(n, opts.apiPrefix || "", opts.lines || 1000);
  const timeoutMs = opts.timeoutMs === undefined ? LOG_TAIL_TIMEOUT_MS : Number(opts.timeoutMs) || 0;
  const parentSig = opts.signal || null;
  if (parentSig?.aborted) return {ok: false, aborted: true};
  const ac = typeof AbortController === "function" ? new AbortController() : null;
  let timedOut = false;
  let userAborted = false;
  /** @type {ReturnType<typeof setTimeout> | null} */
  let timer = null;
  /** @type {((err: any) => void) | null} */
  let abortReject = null;
  const abortPromise = new Promise((_, rej) => { abortReject = rej; });
  const finishAbort = (isTimeout) => {
    if (isTimeout) {
      if (userAborted) return;
      timedOut = true;
    } else {
      userAborted = true;
    }
    if (timer != null) { clearTimeout(timer); timer = null; }
    try { ac?.abort(); } catch (e) {}
    if (abortReject) {
      const rej = abortReject;
      abortReject = null;
      rej(isTimeout
        ? Object.assign(new Error(LOG_TAIL_TIMEOUT_MSG), {name: "TimeoutError", timeout: true})
        : Object.assign(new Error("aborted"), {name: "AbortError", aborted: true}));
    }
  };
  const onParentAbort = () => finishAbort(false);
  if (parentSig) parentSig.addEventListener?.("abort", onParentAbort, {once: true});
  if (timeoutMs > 0) timer = setTimeout(() => finishAbort(true), timeoutMs);
  const work = (async () => {
    const r = await api(url, {cache: "no-store"}, ac ? {signal: ac.signal} : {});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) {
      const errMsg = j.error || `读取失败（HTTP ${r.status}）`;
      return {ok: false, status: r.status, online: false, offline: r.status === 404 || r.status === 410, error: errMsg, artifact_dir: j.artifact_dir || n.artifact_dir || ""};
    }
    return _normLogTailResp(j, n);
  })();
  work.catch(() => {});
  try {
    return await Promise.race([work, abortPromise]);
  } catch (e) {
    if (userAborted || parentSig?.aborted || e?.aborted || e?.name === "AbortError") {
      return {ok: false, aborted: true};
    }
    if (timedOut || e?.timeout || e?.name === "TimeoutError") {
      return {ok: false, timeout: true, online: false, error: LOG_TAIL_TIMEOUT_MSG};
    }
    throw e;
  } finally {
    abortReject = null;
    if (timer != null) clearTimeout(timer);
    if (parentSig) parentSig.removeEventListener?.("abort", onParentAbort);
  }
}
// 工作台和项目页共用请求序号、AbortController 与抽屉身份。关闭、切任务或后发请求都立即取消旧请求并丢弃迟到响应。
async function logTailRefresh(st, current, paint, apiPrefix = "", opts = {}) {
  logTailAbort(st);
  const rid = ++st.reqId;
  const ac = typeof AbortController === "function" ? new AbortController() : null;
  st._ac = ac;
  st.loading = true;
  st.err = null;
  paint();
  let res;
  try {
    res = await logTailFetch(st.q, {
      apiPrefix,
      lines: opts.lines,
      signal: ac?.signal,
      timeoutMs: opts.timeoutMs,
    });
  } catch (e) {
    if (ac?.signal?.aborted || e?.aborted || e?.name === "AbortError") res = {ok: false, aborted: true};
    else if (e?.timeout || e?.name === "TimeoutError") res = {ok: false, timeout: true, online: false, error: LOG_TAIL_TIMEOUT_MSG};
    else res = {ok: false, error: e?.message || "读取任务日志失败"};
  } finally {
    if (st._ac === ac) st._ac = null;
  }
  if (res?.aborted || !current() || st.reqId !== rid) return;
  st.loading = false;
  st.fetchedAt = Date.now() / 1000;
  st.data = res.ok || res.offline ? res : null;
  if (!res.ok) st.err = res.error || "读取任务日志失败";
  paint();
}
/**
 * 以纯文本（textContent）填充任务日志 <pre> 容器并维护滚动位置（绝不经 innerHTML 注入日志原文）。
 * @param {string | null | undefined} text
 * @param {boolean} [autoScroll]
 * @param {ParentNode | null} [root]
 * @param {number | null} [savedScrollTop]
 */
function logTailFillPre(text, autoScroll = true, root = null, savedScrollTop = null) {
  const scope = root && typeof root.querySelector === "function" ? root : (typeof document !== "undefined" ? document : null);
  const pre = /** @type {HTMLElement | null} */ (
    (scope ? scope.querySelector("#logtail-pre") : null)
    || (typeof document !== "undefined" ? document.getElementById?.("logtail-pre") : null)
  );
  if (!pre) return;
  const prevTop = savedScrollTop != null && Number.isFinite(savedScrollTop) ? savedScrollTop : pre.scrollTop;
  pre.textContent = String(text || "");
  if (autoScroll) pre.scrollTop = pre.scrollHeight;
  else pre.scrollTop = prevTop;
}
/**
 * 渲染全站统一任务实时日志正文（<pre> 正文留空，挂载后统一经 logTailFillPre 以 textContent 写入）。
 * @param {{q: Record<string, any>, loading?: boolean, data?: Record<string, any> | null, err?: string | null, autoScroll?: boolean, fetchedAt?: number | null}} st
 */
function logTailRenderBody(st) {
  const n = logTailNorm(st?.q);
  const data = st?.data || null;
  const text = data && typeof data.text === "string" ? data.text : "";
  const art = String(data?.artifact_dir || n.artifact_dir || "").trim();
  const autoScroll = st?.autoScroll !== false;
  const isOfflineSnap = !!(data && (data.offline || data.online === false || data.live === false));
  const modeTag = data
    ? (isOfflineSnap ? '<span class="badge b-mute tag-sm">结束快照</span>' : '<span class="badge b-ok tag-sm">实时 · 最近 1000 行</span>')
    : "";
  const metaParts = [
    modeTag,
    n.project ? `项目 <b>${esc(n.project)}</b>` : "",
    n.host ? `算力 <code>${esc(n.host)}</code>` : "",
    n.jobs ? `清单 <code>${esc(n.jobs)}</code>` : "",
    n.attempt_id ? `本次执行 <code>${esc(n.attempt_id)}</code>` : "",
  ].filter(Boolean);
  const tools = `<div class="logtail-bar">
    <div class="logtail-meta sm mut">${metaParts.join(' <span class="mut">·</span> ')}</div>
    <div class="logtail-acts">
      <label class="sm mut logtail-ck"><input type="checkbox" data-lt-act="autoscroll"${autoScroll ? " checked" : ""}>自动滚底</label>
      ${text ? `<button type="button" class="btn mini-btn" data-lt-act="copy">复制</button>` : ""}
      <button type="button" class="btn mini-btn pri" data-lt-act="refresh"${st?.loading ? " disabled" : ""}>${st?.loading ? "刷新中…" : "刷新"}</button>
    </div>
  </div>`;
  let banner = "";
  if (st?.err) {
    banner = `<div class="rn-err logtail-note">${esc(st.err)}${art ? `<div class="sm mut" style="margin-top:4px">若实例已释放，可前往自存结果位置查看：<code>${esc(art)}</code></div>` : `<div class="sm mut" style="margin-top:4px">若实例已释放，请前往项目产物目录或 Google Drive 自存结果位置查看完整日志。</div>`}</div>`;
  } else if (isOfflineSnap) {
    const why = data.offline_notice || data.note || "实例已释放或当前离线，以下为最后保留的日志快照。";
    banner = `<div class="rn-state logtail-note">${esc(why)}${art ? ` 自存结果位置：<code>${esc(art)}</code>` : " 完整产物请查看项目目录或 Google Drive 自存结果位置。"}</div>`;
  } else if (data?.truncated) {
    banner = `<div class="sm mut logtail-note">已按上限截取最后 64 KiB / 1000 行纯文本；更早输出请查看任务日志文件或自存结果位置。</div>`;
  }
  let body = "";
  if (st?.loading && !text) {
    body = `<div class="empty logtail-empty">正在读取任务日志…</div>`;
  } else if (text) {
    body = `<pre class="tail logtail-pre" id="logtail-pre"></pre>`;
  } else if (!st?.err) {
    body = `<div class="empty logtail-empty">当前还没有日志输出。${art ? `产物目录：<code>${esc(art)}</code>` : ""}</div>`;
  }
  const foot = st?.fetchedAt
    ? `<div class="sm mut logtail-foot">最近刷新：${ts(st.fetchedAt)}${data?.lines ? ` · 共 ${data.lines} 行` : ""}</div>` : "";
  return `<div class="logtail-wrap">${tools}${banner}${body}${foot}</div>`;
}

/* ---------- 全站唯一「未配手机推送」场景化引导组件（#1213、#1479） ---------- */
const PUSH_REC_STO = mkStore("labmon_push_dismiss_");
/** @type {Map<string, number>} */
const PUSH_REC_MEM = new Map();

/**
 * 统一判定当前登录用户是否已配置手机推送（优先读 ME.push?.set，其次 ME.push_configured；未登录返回 null）。
 * @param {any} [me]
 * @returns {boolean | null}
 */
function isPushConfigured(me = null) {
  const m = me || (typeof ACC !== "undefined" && ACC?.me) || (typeof ME !== "undefined" ? ME : null);
  if (!m) return null;
  if (typeof m.push?.set === "boolean") return m.push.set;
  if (typeof m.push_configured === "boolean") return m.push_configured;
  return false;
}

/**
 * 读取某引导场景是否处于「暂不提示」有效期内（经唯一 mkStore 读 localStorage，兼容无痕/禁用 storage）。
 * 传入 ttlMs > 0 时仅认可未过期的毫秒时间戳（旧永久标记 1 不拦自动恢复）；不传则维持原有永久语义。
 * @param {string} scene
 * @param {number} [ttlMs]
 * @returns {boolean}
 */
function pushRecommendDismissed(scene, ttlMs = 0) {
  const s = String(scene || "").trim();
  if (!s) return false;
  const ttl = Number(ttlMs) > 0 ? Math.floor(Number(ttlMs)) : 0;
  const raw = PUSH_REC_MEM.has(s) ? PUSH_REC_MEM.get(s) : PUSH_REC_STO.get(s, null);
  if (raw == null || raw === false || raw === 0 || raw === "") return false;
  if (ttl > 0) {
    return typeof raw === "number" && Number.isFinite(raw) && raw > 1e11 && (Date.now() - raw) < ttl;
  }
  return !!raw;
}

/**
 * 按场景持久化「暂不提示」（经唯一 mkStore 写入 labmon_push_dismiss_<scene> 并同步内存兜底映射）。
 * 传入 ttlMs > 0 时记录当前毫秒时间戳以便到期自动恢复；不传则写入永久标记 1。
 * @param {string} scene
 * @param {number} [ttlMs]
 */
function dismissPushRecommend(scene, ttlMs = 0) {
  const s = String(scene || "").trim();
  if (!s) return;
  const val = Number(ttlMs) > 0 ? Date.now() : 1;
  PUSH_REC_MEM.set(s, val);
  PUSH_REC_STO.set(s, val);
}

/**
 * 全站唯一「未配手机推送」场景化引导轻提示条（#1213、#1479）：
 * - 已配置手机推送、未登录（或离线 file://）、或当前 scene 处于暂隐期内时静默返回空串；
 * - 未配置时渲染视觉克制的轻提示条，含场景说明、「去配手机推送 →」（默认直达 #/me/push）与收起按钮（可选 ttlMs 限时暂隐、target="_top" 跨 iframe 跳顶层）。
 * @param {{scene: string, reason: string, title?: string, href?: string, target?: string, ctaLabel?: string, dismissLabel?: string, ttlMs?: number, cls?: string, me?: any}} opts
 * @returns {string}
 */
function pushRecommendBanner(opts) {
  if (!LIVE || !opts || typeof opts !== "object") return "";
  const scene = String(opts.scene || "").trim();
  const reason = String(opts.reason || "").trim();
  if (!scene || !reason) return "";
  if (isPushConfigured(opts.me) !== false) return "";
  const ttlMs = Number(opts.ttlMs) > 0 ? Math.floor(Number(opts.ttlMs)) : 0;
  if (pushRecommendDismissed(scene, ttlMs)) return "";
  const title = opts.title === undefined ? "建议配置手机推送" : String(opts.title || "").trim();
  const rawHref = String(opts.href || "#/me/push").trim();
  const href = /^(?:#\/|\/(?!\/)|\.{1,2}\/|https?:\/\/)/i.test(rawHref) ? rawHref : "#/me/push";
  const targetAttr = opts.target === "_top" ? ' target="_top"' : "";
  const ctaLabel = String(opts.ctaLabel || "去配手机推送 →").trim() || "去配手机推送 →";
  const dismissLabel = String(opts.dismissLabel || "暂不提示").trim() || "暂不提示";
  const ttlAttr = ttlMs > 0 ? ` data-push-rec-ttl="${ttlMs}"` : "";
  const extraCls = opts.cls ? " " + esc(opts.cls) : "";
  return `<div class="push-rec-bar${extraCls}" role="status" data-push-rec="${esc(scene)}">`
    + `<div class="push-rec-body">${title ? `<span class="push-rec-title">${esc(title)}</span>` : ""}<span class="push-rec-reason">${esc(reason)}</span></div>`
    + `<div class="push-rec-acts">`
    + `<a class="btn pri mini-btn" href="${esc(href)}"${targetAttr} data-push-rec-go="${esc(scene)}">${esc(ctaLabel)}</a>`
    + `<button type="button" class="btn mini-btn" data-push-rec-dismiss="${esc(scene)}"${ttlAttr}>${esc(dismissLabel)}</button>`
    + `</div></div>`;
}

document.addEventListener("click", e => {
  const t = /** @type {Element | null} */ (e.target);
  const btn = /** @type {HTMLElement | null} */ (t?.closest?.("[data-push-rec-dismiss]"));
  if (!btn) return;
  const scene = String(btn.getAttribute?.("data-push-rec-dismiss") || btn.dataset?.pushRecDismiss || "").trim();
  if (!scene) return;
  const ttlRaw = Number(btn.getAttribute?.("data-push-rec-ttl") || btn.dataset?.pushRecTtl || 0);
  dismissPushRecommend(scene, Number.isFinite(ttlRaw) && ttlRaw > 0 ? ttlRaw : 0);
  btn.closest?.("[data-push-rec]")?.remove?.();
  if (typeof render === "function") render(false);
});

/* ---------- 全站唯一共用可拖动时间轴组件（#1241，range 双端点 + points 多节点，零外部依赖） ----------
   Pointer Events（鼠标/触屏统一 + setPointerCapture）与 WAI-ARIA 键盘无障碍（role="slider"）。
   拖拽期间 AXIS_DRAG.on 为真，editing() 阻断定时重绘防冲毁 DOM；只原地更新手柄/高亮条并调用 preview，松手后调 commit。 */

/**
 * 将秒数格式化为清晰中文（与后端 fleetgrab.fmt_interval_s 同口径：如 15 秒、30 秒、1 分钟、1 分 30 秒、5 分钟、60 分钟）。
 * @param {number} s
 * @returns {string}
 */
function axisFmtSec(s) {
  const n = Math.max(0, Math.round(Number(s) || 0));
  if (n < 60) return `${n} 秒`;
  const m = Math.floor(n / 60), r = n % 60;
  return r ? `${m} 分 ${r} 秒` : `${m} 分钟`;
}

/** 全站唯一抢卡巡检间隔配置常量与共用工具（Colab 池与 SCM 目标池共用，最低 15 秒、上限 60 分钟）。 */
const GRAB_INTERVAL_MIN_S = 15;
const GRAB_INTERVAL_MAX_S = 3600;
const GRAB_INTERVAL_STOPS = [15, 30, 60, 300, 900, 3600];
const GRAB_INTERVAL_TICKS = [
  {val: 15, label: "15秒"},
  {val: 30, label: "30秒"},
  {val: 60, label: "1分"},
  {val: 300, label: "5分"},
  {val: 900, label: "15分"},
  {val: 3600, label: "60分"},
];

/** @param {number} raw @returns {number} */
function grabIntervalSnapSec(raw) {
  const v = Math.max(GRAB_INTERVAL_MIN_S, Math.min(GRAB_INTERVAL_MAX_S, Number(raw) || GRAB_INTERVAL_MIN_S));
  if (v <= 60) return Math.max(GRAB_INTERVAL_MIN_S, Math.round(v / 5) * 5);
  if (v <= 300) return Math.round(v / 30) * 30;
  if (v <= 900) return Math.round(v / 60) * 60;
  return Math.round(v / 300) * 300;
}

/** @param {number} val @param {number} dir @param {boolean} big @returns {number} */
function grabIntervalStepSec(val, dir, big) {
  if (big) {
    if (dir > 0) return GRAB_INTERVAL_STOPS.find(x => x > val) ?? GRAB_INTERVAL_MAX_S;
    return [...GRAB_INTERVAL_STOPS].reverse().find(x => x < val) ?? GRAB_INTERVAL_MIN_S;
  }
  const step = (val < 60 || (val === 60 && dir < 0)) ? 5
    : (val < 300 || (val === 300 && dir < 0)) ? 30
    : (val < 900 || (val === 900 && dir < 0)) ? 60 : 300;
  return Math.max(GRAB_INTERVAL_MIN_S, Math.min(GRAB_INTERVAL_MAX_S, val + dir * step));
}

/**
 * 归一化后端/快照中的抢卡巡检间隔秒数（优先读 interval_s；兼容旧快照无 interval_s 时单向回退 min_s / min_min，2027-06-01 后可删）。
 * @param {any} settings
 * @param {number} [fallbackS]
 * @returns {number}
 */
function grabIntervalNormSec(settings, fallbackS = 30) {
  const s = settings && typeof settings === "object" ? settings : {};
  const rawInt = Number(s.interval_s);
  let sec = fallbackS;
  if (Number.isFinite(rawInt) && rawInt > 0) {
    sec = Math.round(rawInt);
  } else {
    const rawMinS = Number(s.min_s);
    const rawMinM = Number(s.min_min);
    if (Number.isFinite(rawMinS) && rawMinS > 0) sec = Math.round(rawMinS);
    else if (Number.isFinite(rawMinM) && rawMinM > 0) sec = Math.round(rawMinM * 60);
  }
  return Math.max(GRAB_INTERVAL_MIN_S, Math.min(GRAB_INTERVAL_MAX_S, sec));
}

/**
 * 严格解析用户输入的整数秒巡检间隔（15–3600），非法返回 NaN。
 * @param {any} raw
 * @returns {number}
 */
function grabIntervalParseSec(raw) {
  const str = String(raw ?? "").trim();
  if (!/^\d+$/.test(str)) return NaN;
  const n = Number(str);
  if (!Number.isInteger(n) || n < GRAB_INTERVAL_MIN_S || n > GRAB_INTERVAL_MAX_S) return NaN;
  return n;
}

/**
 * 分段非线性（或 2 点线性）刻度映射：数值 → [0, 100] 百分比位置（与 axisPctToScale 严格互逆）。
 * @param {number} val
 * @param {readonly number[]} stops
 * @returns {number}
 */
function axisScaleToPct(val, stops) {
  const n = Array.isArray(stops) ? stops.length : 0;
  if (n < 2) return 0;
  const v = Number(val);
  if (!Number.isFinite(v) || v <= stops[0]) return 0;
  if (v >= stops[n - 1]) return 100;
  for (let i = 0; i < n - 1; i++) {
    const a = stops[i], b = stops[i + 1];
    if (v <= b) {
      const seg = b > a ? (v - a) / (b - a) : 0;
      return ((i + seg) / (n - 1)) * 100;
    }
  }
  return 100;
}

/**
 * 分段非线性（或 2 点线性）刻度反映射：[0, 100] 百分比位置 → 数值（可选固定 step 或吸附函数）。
 * @param {number} pct
 * @param {readonly number[]} stops
 * @param {number | ((v: number) => number)} [snap]
 * @returns {number}
 */
function axisPctToScale(pct, stops, snap) {
  const n = Array.isArray(stops) ? stops.length : 0;
  if (n < 2) return 0;
  const p = Math.max(0, Math.min(100, Number(pct) || 0));
  const pos = (p / 100) * (n - 1);
  const idx = Math.min(n - 2, Math.floor(pos));
  const frac = pos - idx;
  const raw = stops[idx] + frac * (stops[idx + 1] - stops[idx]);
  const lo = stops[0], hi = stops[n - 1];
  let out = raw;
  if (typeof snap === "function") out = snap(raw);
  else if (typeof snap === "number" && snap > 0) out = Math.round((raw - lo) / snap) * snap + lo;
  return Math.max(lo, Math.min(hi, out));
}

/**
 * 键盘微调步进计算（支持自定义步进函数、固定数值步进或主刻度跳转）。
 * @param {number} val
 * @param {number} dir
 * @param {readonly number[]} stops
 * @param {number | ((v: number, d: number, big: boolean, key?: string) => number)} [step]
 * @param {boolean} [big]
 * @param {string} [key]
 * @returns {number}
 */
function axisStepVal(val, dir, stops, step, big = false, key = "") {
  const n = Array.isArray(stops) ? stops.length : 0;
  if (n < 2) return val;
  const lo = stops[0], hi = stops[n - 1];
  let next = val;
  if (typeof step === "function") {
    next = step(val, dir, big, key);
  } else if (big && n > 2) {
    if (dir > 0) next = stops.find(x => x > val) ?? hi;
    else next = [...stops].reverse().find(x => x < val) ?? lo;
  } else if (typeof step === "number" && step > 0) {
    next = val + dir * step * (big ? 7 : 1);
  } else if (dir > 0) {
    next = stops.find(x => x > val) ?? hi;
  } else {
    next = [...stops].reverse().find(x => x < val) ?? lo;
  }
  return Math.max(lo, Math.min(hi, next));
}

/**
 * 计算 points 模式各节点名称浮标的 2 级错层（lane: 0 贴轨 / 1 上错层 / -1 极密折叠）与边缘对齐标记，
 * 供渲染与拖拽实时重排共用唯一算法，杜绝窄屏与近距离节点叠字溢出。
 * @param {Array<{key: string, p: number}>} items
 * @param {number} [gap]
 * @returns {{lanes: Record<string, {lane: number, edge: string}>, hasHi: boolean}}
 */
function _axisPointLanes(items, gap = 22) {
  const sorted = [...items].sort((a, b) => a.p - b.p || String(a.key).localeCompare(String(b.key)));
  const last = [-99, -99];
  /** @type {Record<string, {lane: number, edge: string}>} */
  const lanes = Object.create(null);
  let hasHi = false;
  for (const it of sorted) {
    let lane = -1;
    if (it.p - last[0] >= gap) { lane = 0; last[0] = it.p; }
    else if (it.p - last[1] >= gap) { lane = 1; last[1] = it.p; hasHi = true; }
    const edge = it.p < 14 ? "l" : it.p > 86 ? "r" : "";
    lanes[String(it.key)] = {lane, edge};
  }
  return {lanes, hasHi};
}

/**
 * 渲染全站唯一共用可拖动时间轴 HTML（mode: "single" 单端点 | "points" 多节点）。
 * @param {Record<string, any>} opts
 * @returns {string}
 */
function renderAxisSlider(opts) {
  const kind = String(opts?.kind || "").trim();
  const id = String(opts?.id || kind || "ax").trim();
  const mode = opts?.mode === "points" ? "points" : "single";
  const stops = Array.isArray(opts?.stops) && opts.stops.length >= 2
    ? opts.stops.map(Number)
    : [Number(opts?.min ?? 0), Number(opts?.max ?? 100)];
  const min = stops[0], max = stops[stops.length - 1];
  const dis = !!opts?.disabled;
  const extraCls = opts?.cls ? " " + esc(opts.cls) : "";
  const ariaLabel = String(opts?.ariaLabel || "时间轴调节");
  const metaAttrs = opts?.meta && typeof opts.meta === "object"
    ? Object.entries(opts.meta).filter(([, v]) => v != null && v !== "").map(([k, v]) => ` data-${esc(k)}="${esc(v)}"`).join("")
    : "";
  const P = v => Number(axisScaleToPct(v, stops).toFixed(3));
  const hd = (opts?.headerLeft || opts?.headerRight)
    ? `<div class="ax-hd">${opts.headerLeft ? `<span class="ax-lbl">${esc(opts.headerLeft)}</span>` : ""}<span class="sp"></span>${opts.headerRight != null ? `<span class="ax-val num" data-ax-val>${esc(opts.headerRight)}</span>` : ""}</div>`
    : "";

  let inner = "";
  if (mode === "single") {
    const val = Math.max(min, Math.min(max, Number(opts?.val ?? min)));
    const valP = P(val);
    const valText = String(opts?.valText ?? val);
    const thumbLabel = String(opts?.thumbLabel || opts?.headerLeft || "当前值");
    const disAttr = dis ? " disabled" : "";
    const tab = dis ? -1 : 0;
    inner = `<div class="ax-wrap">`
      + `<div class="ax-track" data-ax-track>`
      + `<div class="ax-rail"></div>`
      + `<div class="ax-fill" data-ax-fill style="left:0%;width:${valP}%"></div>`
      + `<button type="button" class="ax-thumb" data-ax-thumb="val" role="slider" tabindex="${tab}" aria-label="${esc(thumbLabel)}" aria-valuemin="${min}" aria-valuemax="${max}" aria-valuenow="${val}" aria-valuetext="${esc(valText)}" style="left:${valP}%"${disAttr}></button>`
      + `</div></div>`;
  } else {
    const pts = Array.isArray(opts?.points) ? opts.points : [];
    const sorted = pts.map((pt, ord) => ({...pt, _p: P(pt.val), _ord: ord})).sort((a, b) => a._p - b._p || a._ord - b._ord);
    const {lanes, hasHi} = _axisPointLanes(sorted.map(pt => ({key: String(pt.key), p: pt._p})));
    const hasNow = typeof opts?.nowVal === "number" && Number.isFinite(opts.nowVal);
    const nowP = hasNow ? P(opts.nowVal) : 0;
    const nowEdge = nowP < 10 ? " is-edge-l" : nowP > 90 ? " is-edge-r" : "";
    const nowHtml = hasNow
      ? `<div class="ax-past" data-ax-past style="width:${nowP}%"></div><div class="ax-now${nowEdge}" data-ax-now style="left:${nowP}%"><span>现在</span></div>`
      : "";
    const disAttr = dis ? " disabled" : "";
    const tab = dis ? -1 : 0;
    const ptsHtml = sorted.map(pt => {
      const k = String(pt.key);
      const lay = lanes[k] || {lane: 0, edge: ""};
      const hiCls = lay.lane === 1 ? " ax-pt-hi" : "";
      const compact = lay.lane < 0 ? " is-compact" : "";
      const edgeCls = lay.edge ? ` is-edge-${lay.edge}` : "";
      const gone = pt.gone ? " is-gone" : "";
      const autoAttr = pt.autoLabel ? ' data-ax-auto-lbl="1"' : "";
      const tipAttr = pt.tip ? " " + tip(pt.tip) : "";
      return `<button type="button" class="ax-thumb ax-pt${gone}${hiCls}${compact}${edgeCls}" data-ax-thumb="${esc(k)}"${autoAttr} role="slider" tabindex="${tab}" aria-label="${esc(pt.ariaLabel || pt.label || pt.sub || k)}" aria-valuemin="${min}" aria-valuemax="${max}" aria-valuenow="${pt.val}" aria-valuetext="${esc(pt.valText || pt.sub || "")}" style="left:${pt._p}%"${tipAttr}${disAttr}>`
        + `<span class="ax-pt-lbl" data-ax-plbl>${esc(pt.label || pt.sub || "")}</span>`
        + `<i class="ax-pt-dot" aria-hidden="true"></i>`
        + `<em class="ax-pt-sub num" data-ax-psub>${esc(pt.sub || "")}</em>`
        + `</button>`;
    }).join("");
    const addCls = opts?.allowAdd && !dis ? " can-add" : "";
    inner = `<div class="ax-wrap ax-wrap-pts${hasHi ? " has-hi" : ""}" data-ax-wrap>`
      + `<div class="ax-track${addCls}" data-ax-track${opts?.allowAdd && !dis ? ` ${tip("点击时间轴空白处可在对应日期新增里程碑")}` : ""}>`
      + `<div class="ax-rail"></div>${nowHtml}${ptsHtml}`
      + `</div></div>`;
  }

  const ticks = Array.isArray(opts?.ticks) ? opts.ticks : [];
  const ticksHtml = ticks.length
    ? `<div class="ax-ticks">${ticks.map((tk, i) => {
        const tp = typeof tk.pct === "number" ? tk.pct : P(tk.val);
        const edge = i === 0 ? " is-first" : i === ticks.length - 1 ? " is-last" : "";
        return `<span class="ax-tick num${edge}" style="left:${Number(tp.toFixed(3))}%">${esc(tk.label)}</span>`;
      }).join("")}</div>`
    : "";

  return `<div class="ax-ctl ax-${mode}${dis ? " is-dis" : ""}${extraCls}" data-ax="${esc(kind)}" data-ax-id="${esc(id)}"${metaAttrs} role="group" aria-label="${esc(ariaLabel)}">${hd}${inner}${ticksHtml}</div>`;
}

/**
 * 渲染全站统一的抢卡固定巡检间隔单端点时间轴（Colab 池与 SCM 目标池共用，15 秒 – 60 分钟）。
 * @param {{kind: string, id: string, val: number, headerLeft?: string, thumbLabel?: string, ariaLabel?: string, disabled?: boolean, cls?: string, meta?: Record<string, any>}} opts
 * @returns {string}
 */
function renderGrabIntervalAxis(opts) {
  const sec = Math.max(GRAB_INTERVAL_MIN_S, Math.min(GRAB_INTERVAL_MAX_S, Math.round(Number(opts?.val) || 30)));
  const txt = axisFmtSec(sec);
  return renderAxisSlider({
    kind: opts.kind,
    id: opts.id,
    mode: "single",
    stops: GRAB_INTERVAL_STOPS,
    ticks: GRAB_INTERVAL_TICKS,
    val: sec,
    valText: txt,
    thumbLabel: opts.thumbLabel || "巡检间隔",
    headerLeft: opts.headerLeft || "巡检间隔",
    headerRight: txt,
    disabled: !!opts.disabled,
    cls: opts.cls || "grab-axis",
    ariaLabel: opts.ariaLabel || "自动抢卡固定巡检间隔调节",
    meta: opts.meta,
  });
}

/**
 * 在外部输入框变更时原地同步单端点时间轴手柄与读数（不重绘整块 DOM）。
 * @param {Element | null | undefined} root
 * @param {number} val
 * @param {readonly number[]} [stops]
 * @param {(v: number) => string} [formatVal]
 */
function syncAxisSingle(root, val, stops = GRAB_INTERVAL_STOPS, formatVal = axisFmtSec) {
  if (!root || !Number.isFinite(val)) return;
  _axisPaint(root, {mode: "single", stops, val, formatVal}, {val}, "val");
}

/** @type {Record<string, any>} */
const AXIS_HANDLERS = Object.create(null);
/**
 * 注册可拖动时间轴交互处理器（同 sortBind 委托范式：按 data-ax 类别名路由，重绘后自动持续生效）。
 * @param {string} kind
 * @param {{read: (root: Element) => any, preview?: (root: Element, ch: any) => void, commit?: (root: Element, ch: any) => void, addAt?: (root: Element, val: number, cfg: any) => void}} handler
 */
function bindAxisSlider(kind, handler) {
  if (kind && handler) AXIS_HANDLERS[kind] = handler;
}

/** @param {number} x @param {{left: number, width: number}} rect */
function _axisClientPct(x, rect) {
  if (!(rect?.width > 0)) return 0;
  return Math.max(0, Math.min(100, ((x - rect.left) / rect.width) * 100));
}

/** @param {any} cfg */
function _axisSnapState(cfg) {
  if (cfg.mode !== "points") return {val: Number(cfg.val)};
  const vals = Object.create(null);
  for (const pt of cfg.points || []) vals[String(pt.key)] = Number(pt.val);
  return {vals};
}

/** @param {Element} root @param {any} cfg @param {any} state @param {string} activeKey */
function _axisPaint(root, cfg, state, activeKey) {
  const stops = cfg.stops;
  const P = v => Number(axisScaleToPct(v, stops).toFixed(3));
  if (cfg.mode !== "points") {
    const val = state.val;
    const valP = P(val);
    const fill = /** @type {HTMLElement | null} */ (root.querySelector?.("[data-ax-fill]"));
    if (fill) { fill.style.left = "0%"; fill.style.width = `${valP}%`; }
    const th = /** @type {HTMLElement | null} */ (root.querySelector?.('[data-ax-thumb="val"]'));
    const txt = typeof cfg.formatVal === "function" ? cfg.formatVal(val) : String(val);
    if (th) {
      th.style.left = `${valP}%`;
      th.setAttribute("aria-valuenow", String(val));
      th.setAttribute("aria-valuetext", txt);
    }
    const valEl = /** @type {HTMLElement | null} */ (root.querySelector?.("[data-ax-val]"));
    if (valEl) valEl.textContent = txt;
  } else {
    const val = state.vals[activeKey];
    const th = /** @type {HTMLElement | null} */ (root.querySelector?.(`[data-ax-thumb="${CSS.escape ? CSS.escape(activeKey) : activeKey}"]`));
    if (th && Number.isFinite(val)) {
      th.style.left = `${P(val)}%`;
      th.setAttribute("aria-valuenow", String(val));
      const info = typeof cfg.formatPoint === "function" ? cfg.formatPoint(activeKey, val) : null;
      if (info?.valText) th.setAttribute("aria-valuetext", info.valText);
      if (typeof info?.gone === "boolean") th.classList.toggle("is-gone", info.gone);
      const subEl = /** @type {HTMLElement | null} */ (th.querySelector?.("[data-ax-psub]"));
      if (subEl && info?.sub != null) subEl.textContent = info.sub;
      const lblEl = /** @type {HTMLElement | null} */ (th.querySelector?.("[data-ax-plbl]"));
      if (lblEl && (info?.label != null || th.getAttribute("data-ax-auto-lbl") === "1")) {
        const nextLbl = info?.label != null ? info.label : info?.sub;
        if (nextLbl != null) lblEl.textContent = nextLbl;
      }
      // 实时重算所有节点错层与边缘对齐，拖动经过其他节点时保持零叠字
      const items = Object.entries(state.vals || {})
        .filter(([, v]) => Number.isFinite(Number(v)))
        .map(([k, v]) => ({key: k, p: P(Number(v))}));
      if (items.length) {
        const {lanes, hasHi} = _axisPointLanes(items);
        const wrap = /** @type {HTMLElement | null} */ (root.querySelector?.("[data-ax-wrap]"));
        wrap?.classList?.toggle("has-hi", hasHi);
        for (const it of items) {
          const el = /** @type {HTMLElement | null} */ (root.querySelector?.(`[data-ax-thumb="${CSS.escape ? CSS.escape(it.key) : it.key}"]`));
          const lay = lanes[it.key];
          if (!el || !lay) continue;
          el.classList.toggle("ax-pt-hi", lay.lane === 1);
          el.classList.toggle("is-compact", lay.lane < 0);
          el.classList.toggle("is-edge-l", lay.edge === "l");
          el.classList.toggle("is-edge-r", lay.edge === "r");
        }
      }
    }
  }
}

/** @param {any} Dg @param {number} val */
function _axisApplyVal(Dg, val) {
  const {cfg, cur} = Dg;
  const nv = Math.max(cfg.stops[0], Math.min(cfg.stops[cfg.stops.length - 1], val));
  if (cfg.mode !== "points") {
    if (nv === cur.val) return false;
    cur.val = nv;
    _axisPaint(Dg.root, cfg, cur, "val");
    Dg.handler.preview?.(Dg.root, {mode: "single", key: "val", val: nv, cfg});
    return true;
  }
  const prev = cur.vals[Dg.key];
  if (nv === prev) return false;
  cur.vals[Dg.key] = nv;
  _axisPaint(Dg.root, cfg, cur, Dg.key);
  Dg.handler.preview?.(Dg.root, {mode: "points", key: Dg.key, val: nv, cfg});
  return true;
}

/** @param {boolean} ok */
function _axisFinish(ok) {
  const Dg = AXIS_DRAG;
  if (!Dg) return;
  AXIS_DRAG = null;
  try { Dg.thumb?.releasePointerCapture?.(Dg.id); } catch (err) {}
  Dg.root.classList.remove("is-dragging");
  Dg.thumb?.classList.remove("is-dragging");
  document.body.classList.remove("axis-dragging");
  if (!ok) {
    _axisPaint(Dg.root, Dg.cfg, Dg.init, Dg.key);
    if (Dg.cfg.mode !== "points") Dg.handler.preview?.(Dg.root, {mode: "single", key: "val", val: Dg.init.val, cfg: Dg.cfg, cancelled: true});
    else Dg.handler.preview?.(Dg.root, {mode: "points", key: Dg.key, val: Dg.init.vals[Dg.key], cfg: Dg.cfg, cancelled: true});
    return;
  }
  if (Dg.cfg.mode !== "points") {
    if (Dg.cur.val !== Dg.init.val || Dg.jumped) {
      Dg.handler.commit?.(Dg.root, {mode: "single", key: "val", val: Dg.cur.val, cfg: Dg.cfg});
    }
  } else if (Dg.cur.vals[Dg.key] !== Dg.init.vals[Dg.key]) {
    Dg.handler.commit?.(Dg.root, {mode: "points", key: Dg.key, val: Dg.cur.vals[Dg.key], cfg: Dg.cfg});
  }
}

document.addEventListener("pointerdown", e => {
  if (SORT || AXIS_DRAG || e.button > 0) return;
  const tgt = /** @type {Element | null} */ (e.target);
  const root = tgt?.closest?.("[data-ax]");
  if (!root) return;
  const kind = root.getAttribute("data-ax") || "";
  const handler = AXIS_HANDLERS[kind];
  if (!handler) return;
  const cfg = handler.read?.(root);
  if (!cfg || cfg.disabled) return;
  const track = root.querySelector?.("[data-ax-track]");
  const rect = track?.getBoundingClientRect?.();
  if (!track || !(rect?.width > 0)) return;
  let thumb = /** @type {HTMLElement | null} */ (tgt?.closest?.("[data-ax-thumb]"));
  let key = thumb ? String(thumb.getAttribute("data-ax-thumb") || "") : "";
  let jumped = false;

  if (!thumb) {
    if (!tgt?.closest?.("[data-ax-track]")) return;
    const pct = _axisClientPct(e.clientX, rect);
    const val = axisPctToScale(pct, cfg.stops, cfg.snap);
    if (cfg.mode === "points") {
      if (cfg.allowAdd && typeof handler.addAt === "function") {
        e.preventDefault?.();
        typingEl(document.activeElement)?.blur?.();
        handler.addAt(root, val, cfg);
      }
      return;
    }
    key = "val";
    thumb = /** @type {HTMLElement | null} */ (root.querySelector?.('[data-ax-thumb="val"]'));
    if (!thumb) return;
    jumped = true;
  }

  e.preventDefault?.();
  typingEl(document.activeElement)?.blur?.();
  if (typeof hideTip === "function") hideTip();
  const init = _axisSnapState(cfg);
  const cur = _axisSnapState(cfg);
  AXIS_DRAG = {
    on: true, root, track, thumb, handler, cfg, key, id: e.pointerId, startX: e.clientX, rect, init, cur, jumped,
  };
  root.classList.add("is-dragging");
  thumb.classList.add("is-dragging");
  document.body.classList.add("axis-dragging");
  try { thumb.setPointerCapture?.(e.pointerId); } catch (err) {}
  if (jumped) {
    const pct = _axisClientPct(e.clientX, rect);
    _axisApplyVal(AXIS_DRAG, axisPctToScale(pct, cfg.stops, cfg.snap));
  }
});

document.addEventListener("pointermove", e => {
  const Dg = AXIS_DRAG;
  if (!Dg || e.pointerId !== Dg.id) return;
  if (!Dg.root.isConnected) return _axisFinish(false);
  e.preventDefault?.();
  const pct = _axisClientPct(e.clientX, Dg.rect);
  _axisApplyVal(Dg, axisPctToScale(pct, Dg.cfg.stops, Dg.cfg.snap));
});

document.addEventListener("pointerup", e => { if (AXIS_DRAG && e.pointerId === AXIS_DRAG.id) _axisFinish(true); });
document.addEventListener("pointercancel", e => { if (AXIS_DRAG && e.pointerId === AXIS_DRAG.id) _axisFinish(false); });

document.addEventListener("keydown", e => {
  if (AXIS_DRAG?.on && e.key === "Escape") {
    e.preventDefault?.();
    e.stopImmediatePropagation?.();
    _axisFinish(false);
    return;
  }
  const tgt = /** @type {Element | null} */ (e.target);
  const thumb = tgt?.closest?.("[data-ax-thumb]");
  const root = thumb?.closest?.("[data-ax]");
  if (!thumb || !root) return;
  const keyName = e.key;
  if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End"].includes(keyName)) return;
  const handler = AXIS_HANDLERS[root.getAttribute("data-ax") || ""];
  const cfg = handler?.read?.(root);
  if (!cfg || cfg.disabled) return;
  const hKey = String(thumb.getAttribute("data-ax-thumb") || "");
  const state = _axisSnapState(cfg);
  const loBound = cfg.stops[0];
  const hiBound = cfg.stops[cfg.stops.length - 1];
  const curVal = cfg.mode !== "points" ? state.val : state.vals[hKey];
  if (!Number.isFinite(curVal)) return;
  let nextVal = curVal;
  if (keyName === "Home") nextVal = loBound;
  else if (keyName === "End") nextVal = hiBound;
  else {
    const dir = (keyName === "ArrowRight" || keyName === "ArrowUp" || keyName === "PageUp") ? 1 : -1;
    const big = keyName === "PageUp" || keyName === "PageDown";
    nextVal = axisStepVal(curVal, dir, cfg.stops, cfg.step, big, hKey);
  }
  nextVal = Math.max(loBound, Math.min(hiBound, nextVal));
  e.preventDefault?.();
  if (nextVal === curVal) return;
  if (cfg.mode !== "points") {
    state.val = nextVal;
    _axisPaint(root, cfg, state, "val");
    handler.commit?.(root, {mode: "single", key: "val", val: state.val, cfg, viaKey: true});
  } else {
    state.vals[hKey] = nextVal;
    _axisPaint(root, cfg, state, hKey);
    handler.commit?.(root, {mode: "points", key: hKey, val: nextVal, cfg, viaKey: true});
  }
}, true);

/* ---------- 全站唯一中英双语运行时与语言切换控件（#1491，登录页、工作台、项目页共用） ---------- */
const LANG_STORAGE_KEY = "labmon_lang";
const LANG_STO = mkStore("", localStorage);
/** @type {readonly ("auto" | "zh-CN" | "en")[]} */
const LANG_PREFS = Object.freeze(["auto", "zh-CN", "en"]);
const LANG_PLACEHOLDER_RE = /\{([a-zA-Z_][a-zA-Z_0-9]*)\}/g;
const LANG_NS_RE = /^[a-z][a-z0-9_]*$/;
const LANG_GLOBE_SVG = '<svg class="ico lang-ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>';
/** @type {((pref: "auto" | "zh-CN" | "en", resolved: "zh-CN" | "en") => void) | null} */
let LANG_ON_CHANGE = null;
let LANG_INITED = false;

/**
 * @param {unknown} raw
 * @returns {"auto" | "zh-CN" | "en"}
 */
function langNormPref(raw) {
  return raw === "zh-CN" || raw === "en" || raw === "auto" ? raw : "auto";
}

/** @returns {"zh-CN" | "en" | null} */
function langSystemResolve() {
  const nav = typeof navigator !== "undefined" ? navigator : null;
  if (!nav) return null;
  const list = [];
  if (Array.isArray(nav.languages)) list.push(...nav.languages);
  if (typeof nav.language === "string" && nav.language) list.push(nav.language);
  for (const item of list) {
    if (typeof item !== "string") continue;
    const low = item.trim().toLowerCase();
    if (!low) continue;
    if (low === "en" || low.startsWith("en-")) return "en";
    if (low === "zh" || low.startsWith("zh-")) return "zh-CN";
  }
  return null;
}

/** @returns {"auto" | "zh-CN" | "en"} */
function langPref() {
  const me = typeof ME !== "undefined" ? ME : null;
  if (me && typeof me === "object" && (me.lang === "auto" || me.lang === "zh-CN" || me.lang === "en")) {
    return me.lang;
  }
  return langNormPref(LANG_STO.get(LANG_STORAGE_KEY, "auto"));
}

/**
 * @param {unknown} [pref]
 * @returns {"zh-CN" | "en"}
 */
function langResolved(pref) {
  const p = pref === undefined ? langPref() : langNormPref(pref);
  if (p === "zh-CN" || p === "en") return p;
  const sys = langSystemResolve();
  if (sys) return sys;
  const me = typeof ME !== "undefined" ? ME : null;
  if (me?.resolved_lang === "en" || me?.resolved_lang === "zh-CN") return me.resolved_lang;
  const d = typeof D !== "undefined" ? D : null;
  if (d?.resolved_lang === "en" || d?.resolved_lang === "zh-CN") return d.resolved_lang;
  return "zh-CN";
}

/**
 * @param {string} key
 * @param {Record<string, unknown>} [params]
 * @returns {string}
 */
function t(key, params) {
  if (typeof key !== "string") return String(key ?? "");
  const dot = key.indexOf(".");
  if (dot <= 0 || dot >= key.length - 1) return key;
  const ns = key.slice(0, dot);
  const name = key.slice(dot + 1);
  if (!LANG_NS_RE.test(ns) || !I18N) return key;
  const cur = langResolved();
  const order = cur === "en" ? ["en", "zh-CN"] : ["zh-CN", "en"];
  for (const code of order) {
    const val = I18N[code]?.[ns]?.[name];
    if (typeof val === "string" && val) {
      if (!params) return val;
      return val.replace(LANG_PLACEHOLDER_RE, (m, k) => (
        Object.prototype.hasOwnProperty.call(params, k) && params[k] !== undefined && params[k] !== null
          ? String(params[k]) : m
      ));
    }
  }
  return key;
}

/** @returns {"zh-CN" | "en"} */
function langSyncDom() {
  const code = langResolved();
  const root = document.documentElement;
  if (root) {
    root.lang = code;
    root.setAttribute?.("lang", code);
  }
  return code;
}

/**
 * @param {(pref: "auto" | "zh-CN" | "en", resolved: "zh-CN" | "en") => void} fn
 */
function langBind(fn) {
  LANG_ON_CHANGE = typeof fn === "function" ? fn : null;
}

/**
 * @param {"auto" | "zh-CN" | "en"} pref
 * @param {"zh-CN" | "en"} eff
 */
function langDescText(pref, eff) {
  const activeLbl = eff === "en" ? "EN" : (I18N?.["zh-CN"]?.common?.lang_zh || "ZH");
  const modeLbl = pref === "auto" ? t("common.lang_auto") : activeLbl;
  if (pref === "auto") return t("common.lang_effective", {mode: modeLbl, active: activeLbl});
  return t("common.lang_current", {mode: modeLbl});
}

/**
 * @param {{variant?: "side" | "more" | "login"}} [opts]
 * @returns {string}
 */
function langToggleHtml(opts) {
  const variant = opts?.variant === "more" ? "more" : (opts?.variant === "login" ? "login" : "side");
  const pref = langPref();
  const eff = langResolved(pref);
  const zhNative = I18N?.["zh-CN"]?.common?.lang_zh || "ZH";
  const badge = eff === "en" ? "EN" : (I18N?.["zh-CN"]?.common?.lang_badge || "ZH");
  const segItems = LANG_PREFS.map(id => {
    const on = pref === id;
    const text = id === "auto" ? t("common.lang_auto_short") : (id === "zh-CN" ? zhNative : "EN");
    const full = id === "auto" ? t("common.lang_auto") : (id === "zh-CN" ? zhNative : "English");
    const langAttr = id === "auto" ? "" : ` lang="${id}"`;
    return `<button type="button" class="${on ? "on" : ""}" data-lang-set="${id}"${langAttr} aria-pressed="${on}" aria-label="${esc(full)}" title="${esc(full)}">${esc(text)}</button>`;
  }).join("");
  const seg = `<div class="seg lang-seg" role="group" aria-label="${esc(t("common.language"))}">${segItems}</div>`;
  if (variant === "login") return `<div class="lang-login">${seg}</div>`;
  if (variant === "more") {
    return `<div class="mcard lang-mcard"><span class="lang-mcard-hd">${LANG_GLOBE_SVG}<span>${esc(t("common.language"))}</span></span>${seg}</div>`;
  }
  const tipTxt = langDescText(pref, eff);
  return `<div class="lang-row">${LANG_GLOBE_SVG}${seg}`
    + `<button type="button" class="ib lang-mini-btn" data-lang-cycle aria-label="${esc(tipTxt)}" title="${esc(tipTxt)}">${esc(badge)}</button></div>`;
}

/**
 * @param {unknown} pref
 * @returns {"zh-CN" | "en"}
 */
function setLangPref(pref) {
  const next = langNormPref(pref);
  LANG_STO.set(LANG_STORAGE_KEY, next);
  const eff = langResolved(next);
  if (typeof ME !== "undefined" && ME && typeof ME === "object") {
    ME.lang = next;
    ME.resolved_lang = eff;
  }
  langSyncDom();
  if (LIVE && typeof ME !== "undefined" && ME && ME.via === "session") {
    const p = location.pathname || "";
    const m = /(?:^|\/)(p\/[^/]+\/)(?:index\.html)?$/.exec(p);
    const url = (m ? "../../" : "") + "api/me/lang";
    postJSON(url, {lang: next}).then(async r => {
      if (!r?.ok) return;
      const body = await r.json().catch(() => null);
      if (langPref() === next && (body?.resolved_lang === "zh-CN" || body?.resolved_lang === "en") && ME) {
        ME.resolved_lang = body.resolved_lang;
      }
    }).catch(() => {});
  }
  if (typeof themeSyncUi === "function") themeSyncUi();
  LANG_ON_CHANGE?.(next, eff);
  return eff;
}

function langInit() {
  if (LANG_INITED) return;
  LANG_INITED = true;
  if (LIVE && typeof ME !== "undefined" && ME && (ME.lang === "auto" || ME.lang === "zh-CN" || ME.lang === "en")) {
    if (LANG_STO.get(LANG_STORAGE_KEY, null) !== ME.lang) LANG_STO.set(LANG_STORAGE_KEY, ME.lang);
  }
  langSyncDom();
  window.addEventListener("storage", e => {
    if (!e || (e.key !== null && e.key !== LANG_STORAGE_KEY)) return;
    const synced = langNormPref(LANG_STO.get(LANG_STORAGE_KEY, "auto"));
    const eff = langResolved(synced);
    if (typeof ME !== "undefined" && ME && typeof ME === "object") {
      ME.lang = synced;
      ME.resolved_lang = eff;
    }
    langSyncDom();
    if (typeof themeSyncUi === "function") themeSyncUi();
    LANG_ON_CHANGE?.(synced, eff);
  });
  document.addEventListener("click", e => {
    const target = /** @type {Element | null} */ (e.target);
    const setBtn = /** @type {HTMLElement | null} */ (target?.closest?.("[data-lang-set]"));
    if (setBtn) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation?.();
      setLangPref(setBtn.getAttribute("data-lang-set"));
      return;
    }
    const cycBtn = /** @type {HTMLElement | null} */ (target?.closest?.("[data-lang-cycle]"));
    if (cycBtn) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation?.();
      setLangPref(langResolved() === "en" ? "zh-CN" : "en");
    }
  });
}
langInit();

/* ---------- 全站唯一浅深主题控制器与切换浮层（#1293，工作台、项目页、登录页共用） ---------- */
const THEME_STORAGE_KEY = "labmon_theme";
const THEME_STO = mkStore("", localStorage);
const THEME_DEFAULT_START = 19;
const THEME_DEFAULT_END = 7;
const THEME_COLORS = Object.freeze({light: "#f4f5f7", dark: "#121519"});
/** @type {readonly {id: "system" | "schedule" | "light" | "dark", label: string, desc: string}[]} */
const THEME_MODES = Object.freeze([
  {id: "system", label: "跟随系统", desc: "随操作系统浅深切换"},
  {id: "schedule", label: "昼夜定时", desc: ""},
  {id: "light", label: "浅色", desc: "始终使用浅色界面"},
  {id: "dark", label: "深色", desc: "始终使用深色界面"},
]);
const THEME_MODE_SET = new Set(["system", "schedule", "light", "dark"]);
const THEME_ICONS = Object.freeze({
  system: '<path d="M3 5a1 1 0 0 1 1-1h16a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5zM7 20h10M9 16v4M15 16v4"/>',
  schedule: '<path d="M3 12a9 9 0 1 0 18 0a9 9 0 0 0-18 0M12 7v5l3 3"/>',
  light: '<path d="M12 12m-4 0a4 4 0 1 0 8 0a4 4 0 1 0-8 0M3 12h1M12 3v1M20 12h1M12 20v1M5.6 5.6l.7.7M18.4 5.6l-.7.7M17.7 17.7l.7.7M6.3 17.7l-.7.7"/>',
  dark: '<path d="M12 3c.132 0 .263 0 .393 0a7.5 7.5 0 0 0 7.92 12.446a9 9 0 1 1-8.313-12.454z"/>',
});
/** @type {{btn: HTMLElement, variant: string} | null} */
let THEME_POP = null;
/** @type {ReturnType<typeof setTimeout> | 0} */
let THEME_TICK = 0;
/** @type {{cfg: {mode: "system" | "schedule" | "light" | "dark", darkStart: number, darkEnd: number, explicit: boolean, defaultMode: "system" | "schedule"}, eff: "dark" | "light"} | null} */
let THEME_CUR = null;

/**
 * 按平台返回开箱默认主题模式：macOS / iOS / Android 默认跟随系统，Windows / Linux 及其他桌面默认昼夜定时。
 * @param {string} [ua]
 * @param {string} [platform]
 * @returns {"system" | "schedule"}
 */
function themeDefaultMode(ua, platform) {
  const nav = typeof navigator !== "undefined" ? navigator : null;
  const rawUa = ua !== undefined ? String(ua || "") : String(nav?.userAgent || "");
  const rawPl = platform !== undefined ? String(platform || "") : String(nav?.platform || /** @type {any} */ (nav)?.userAgentData?.platform || "");
  return /Mac|iPhone|iPad|iPod|Android/i.test(`${rawUa} ${rawPl}`) ? "system" : "schedule";
}

/**
 * 规范化小时整数（0–23）。
 * @param {unknown} v
 * @param {number} fallback
 * @returns {number}
 */
function themeNormHour(v, fallback) {
  const n = typeof v === "string" && v.trim() === "" ? NaN : Number(v);
  return Number.isInteger(n) && n >= 0 && n <= 23 ? n : fallback;
}

/**
 * 判断给定本地小时是否落在深色定时区间（支持跨午夜如 19→7 与非跨午夜如 1→6）。
 * @param {number} hour
 * @param {number} start
 * @param {number} end
 * @returns {boolean}
 */
function themeScheduleDark(hour, start, end) {
  const h = themeNormHour(hour, 0);
  const s = themeNormHour(start, THEME_DEFAULT_START);
  const e = themeNormHour(end, THEME_DEFAULT_END);
  if (s > e) return h >= s || h < e;
  if (s < e) return h >= s && h < e;
  return false;
}

/** @returns {boolean} */
function themeSystemDark() {
  try { return !!window.matchMedia?.("(prefers-color-scheme: dark)")?.matches; } catch (e) { return false; }
}

/**
 * 容错读取 localStorage["labmon_theme"]，返回完整主题配置与是否用户显式设置标记。
 * @param {string} [ua]
 * @param {string} [platform]
 * @returns {{mode: "system" | "schedule" | "light" | "dark", darkStart: number, darkEnd: number, explicit: boolean, defaultMode: "system" | "schedule"}}
 */
function themeRead(ua, platform) {
  const defaultMode = themeDefaultMode(ua, platform);
  const parsed = THEME_STO.get(THEME_STORAGE_KEY, null);
  if (typeof parsed === "string" && THEME_MODE_SET.has(parsed)) {
    return {
      mode: /** @type {"system" | "schedule" | "light" | "dark"} */ (parsed),
      darkStart: THEME_DEFAULT_START,
      darkEnd: THEME_DEFAULT_END,
      explicit: true,
      defaultMode,
    };
  }
  if (parsed && typeof parsed === "object" && !Array.isArray(parsed) && THEME_MODE_SET.has(parsed.mode)) {
    return {
      mode: /** @type {"system" | "schedule" | "light" | "dark"} */ (parsed.mode),
      darkStart: themeNormHour(parsed.darkStart, THEME_DEFAULT_START),
      darkEnd: themeNormHour(parsed.darkEnd, THEME_DEFAULT_END),
      explicit: true,
      defaultMode,
    };
  }
  return {mode: defaultMode, darkStart: THEME_DEFAULT_START, darkEnd: THEME_DEFAULT_END, explicit: false, defaultMode};
}

/**
 * 解析当前配置对应的最终深浅色（"dark" | "light"）。
 * @param {{mode: string, darkStart?: number, darkEnd?: number}} cfg
 * @param {{now?: Date | number, prefersDark?: boolean}} [opts]
 * @returns {"dark" | "light"}
 */
function themeResolve(cfg, opts) {
  const m = cfg?.mode;
  if (m === "dark") return "dark";
  if (m === "light") return "light";
  if (m === "system") {
    const dark = opts && typeof opts.prefersDark === "boolean" ? opts.prefersDark : themeSystemDark();
    return dark ? "dark" : "light";
  }
  const dt = opts?.now instanceof Date ? opts.now : (typeof opts?.now === "number" ? new Date(opts.now) : new Date());
  const s = themeNormHour(cfg?.darkStart, THEME_DEFAULT_START);
  const e = themeNormHour(cfg?.darkEnd, THEME_DEFAULT_END);
  return themeScheduleDark(dt.getHours(), s, e) ? "dark" : "light";
}

/** @param {number} h */
const themeFmtHour = h => `${pad(themeNormHour(h, 0))}:00`;

/** @param {string} mode */
function themeModeInfo(mode) {
  const base = THEME_MODES.find(x => x.id === mode) || THEME_MODES[0];
  const key = base.id === "system" ? "common.lang_auto"
    : base.id === "schedule" ? "common.theme_schedule"
    : base.id === "light" ? "common.theme_light"
    : "common.theme_dark";
  return {...base, label: t(key)};
}

/** @param {string} mode */
function themeIcon(mode) {
  const path = THEME_ICONS[/** @type {keyof typeof THEME_ICONS} */ (mode)] || THEME_ICONS.system;
  return `<svg class="ico theme-ico" viewBox="0 0 24 24" aria-hidden="true">${path}</svg>`;
}

/**
 * @param {string} mode
 * @param {"dark" | "light"} eff
 */
function themeDescText(mode, eff) {
  const modeLbl = themeModeInfo(mode).label;
  if (mode === eff) return t("common.theme_current", {mode: modeLbl});
  return t("common.theme_effective", {mode: modeLbl, active: themeModeInfo(eff).label});
}

function themeState() {
  if (!THEME_CUR) {
    const cfg = themeRead();
    THEME_CUR = {cfg, eff: themeResolve(cfg)};
  }
  return THEME_CUR;
}

/** @returns {"dark" | "light"} */
function themeEffective() { return themeState().eff; }

/** @param {"dark" | "light"} eff */
function themeApplyMeta(eff) {
  const colorVal = THEME_COLORS[eff] || THEME_COLORS.light;
  try {
    const metas = [...(document.querySelectorAll?.('meta[name="theme-color"]') || [])];
    if (metas.length) {
      for (const m of metas) m.setAttribute("content", colorVal);
      return;
    }
    if (document.head && typeof document.createElement === "function") {
      const m = document.createElement("meta");
      m.setAttribute("name", "theme-color");
      m.setAttribute("content", colorVal);
      document.head.appendChild(m);
    }
  } catch (e) {}
}

/** @param {HTMLIFrameElement} f */
function themeSyncFrame(f) {
  try { f.contentWindow?.themeSync?.(); } catch (e) {}
}

/**
 * 同步当前主题到根节点、theme-color、帮助内嵌 Shadow DOM、同源 iframe 与定时检查器。
 * @param {{now?: Date | number, prefersDark?: boolean, skipFrames?: boolean}} [opts]
 * @returns {"dark" | "light"}
 */
function themeApply(opts) {
  const cfg = themeRead();
  const eff = themeResolve(cfg, opts);
  THEME_CUR = {cfg, eff};
  const root = document.documentElement;
  if (root) {
    if (root.dataset) root.dataset.theme = eff;
    root.setAttribute?.("data-theme", eff);
    if (root.style) {
      root.style.colorScheme = eff;
      root.style.backgroundColor = THEME_COLORS[eff];
    }
  }
  themeApplyMeta(eff);
  if (typeof helpSyncDeepThemes === "function") {
    try { helpSyncDeepThemes(); } catch (e) {}
  }
  if (!opts?.skipFrames) {
    for (const f of document.querySelectorAll?.("#frames iframe") || []) {
      themeSyncFrame(/** @type {HTMLIFrameElement} */ (f));
    }
  }
  if (cfg.mode === "schedule" && !document.hidden) {
    if (!THEME_TICK) {
      THEME_TICK = setTimeout(() => {
        THEME_TICK = 0;
        if (!document.hidden) themeSync();
      }, 60000);
    }
  } else if (THEME_TICK) {
    clearTimeout(THEME_TICK);
    THEME_TICK = 0;
  }
  themeSyncUi();
  return eff;
}

/**
 * 持久化主题设置并立即生效。
 * @param {{mode?: "system" | "schedule" | "light" | "dark", darkStart?: number, darkEnd?: number}} patch
 * @returns {"dark" | "light"}
 */
function themeSave(patch) {
  const cur = themeRead();
  const nextMode = patch?.mode && THEME_MODE_SET.has(patch.mode) ? patch.mode : cur.mode;
  const next = {
    mode: nextMode,
    darkStart: themeNormHour(patch?.darkStart, cur.darkStart),
    darkEnd: themeNormHour(patch?.darkEnd, cur.darkEnd),
  };
  THEME_STO.set(THEME_STORAGE_KEY, next);
  return themeApply();
}

/** 重新读取本地设置并同步应用（供 storage / visibilitychange / 定时器 / 父页通知 iframe 调用）。 */
function themeSync() { return themeApply(); }

/**
 * 全站唯一主题切换按钮渲染（侧栏底部 variant="side"；窄屏「更多」底部 variant="more"；项目页顶栏 variant="bar"）。
 * @param {{variant?: "side" | "more" | "bar"}} [opts]
 * @returns {string}
 */
function themeToggleBtn(opts) {
  const variant = opts?.variant === "side" ? "side" : (opts?.variant === "more" ? "more" : "bar");
  const {cfg, eff} = themeState();
  const open = THEME_POP?.variant === variant;
  const label = esc(themeDescText(cfg.mode, eff));
  const cls = variant === "bar" ? "btn" : "ib";
  return `<button type="button" class="${cls} theme-btn${open ? " on" : ""}" data-theme-btn="${variant}" data-theme-cur="${eff}" aria-haspopup="dialog" aria-expanded="${open}" aria-label="${label}" title="${label}">${themeIcon(eff)}</button>`;
}

/** 构造「深色时段」小时选择区的 HTML 字符串。
 * @param {number} darkStart
 * @param {number} darkEnd
 */
function themeSchedHtml(darkStart, darkEnd) {
  const hourOpts = curH => Array.from({length: 24}, (_, h) =>
    `<option value="${h}"${h === curH ? " selected" : ""}>${themeFmtHour(h)}</option>`).join("");
  return `<div class="theme-sched" data-theme-sched><span class="theme-sched-lbl">深色时段</span>`
    + `<select class="theme-sel" data-theme-h="start" aria-label="深色开始时间">${hourOpts(darkStart)}</select>`
    + `<span class="theme-sched-to">至</span>`
    + `<select class="theme-sel" data-theme-h="end" aria-label="深色结束时间">${hourOpts(darkEnd)}</select></div>`;
}

/** 渲染主题浮层选单内容。 */
function themePopHtml() {
  const {cfg, eff} = themeState();
  const effLabel = eff === "dark" ? "当前深色" : "当前浅色";
  const optsHtml = THEME_MODES.map(m => {
    const on = cfg.mode === m.id;
    const isDef = !cfg.explicit && cfg.defaultMode === m.id;
    const sub = m.id === "schedule" ? `${themeFmtHour(cfg.darkStart)}–${themeFmtHour(cfg.darkEnd)} 深色` : m.desc;
    return `<button type="button" class="theme-opt${on ? " on" : ""}" role="radio" aria-checked="${on}" data-theme-mode="${m.id}">`
      + `<span class="theme-opt-ico">${themeIcon(m.id)}</span>`
      + `<span class="theme-opt-txt"><span class="theme-opt-hd"><b>${esc(m.label)}</b>${isDef ? '<span class="theme-def">默认</span>' : ""}</span><span class="theme-opt-sub" data-theme-sub>${esc(sub)}</span></span>`
      + `<span class="theme-opt-ck" data-theme-ck aria-hidden="true">${on ? "✓" : ""}</span>`
      + `</button>`;
  }).join("");
  const schedHtml = cfg.mode === "schedule" ? themeSchedHtml(cfg.darkStart, cfg.darkEnd) : "";
  return `<div class="theme-pop-hd"><b>外观主题</b><span class="theme-pop-st" data-theme-st>${esc(effLabel)}</span></div>`
    + `<div class="theme-opts" data-theme-opts role="radiogroup" aria-label="主题模式">${optsHtml}</div>`
    + schedHtml;
}

/**
 * 原地同步已打开的 #theme-pop 控件状态，避免 innerHTML 整块重建销毁已聚焦的 <select> 或按钮（#1293）。
 * @param {HTMLElement} el
 * @param {{mode: "system" | "schedule" | "light" | "dark", darkStart: number, darkEnd: number, explicit: boolean, defaultMode: "system" | "schedule"}} cfg
 * @param {"dark" | "light"} eff
 */
function themePopPatch(el, cfg, eff) {
  const optsWrap = el.querySelector?.("[data-theme-opts]");
  if (!optsWrap) {
    el.innerHTML = themePopHtml();
    return;
  }
  const stEl = el.querySelector?.("[data-theme-st]");
  const effLabel = eff === "dark" ? "当前深色" : "当前浅色";
  if (stEl && stEl.textContent !== effLabel) stEl.textContent = effLabel;
  for (const opt of el.querySelectorAll?.("[data-theme-mode]") || []) {
    const mode = opt.getAttribute("data-theme-mode") || "";
    const on = cfg.mode === mode;
    const isDef = !cfg.explicit && cfg.defaultMode === mode;
    opt.classList?.toggle("on", on);
    opt.setAttribute("aria-checked", String(on));
    const ck = opt.querySelector?.("[data-theme-ck]");
    const ckTxt = on ? "✓" : "";
    if (ck && ck.textContent !== ckTxt) ck.textContent = ckTxt;
    const defEl = opt.querySelector?.(".theme-def");
    if (isDef && !defEl) {
      const hd = opt.querySelector?.(".theme-opt-hd");
      if (hd && typeof document.createElement === "function") {
        const sp = document.createElement("span");
        sp.className = "theme-def";
        sp.textContent = "默认";
        hd.appendChild(sp);
      }
    } else if (!isDef && defEl) {
      defEl.remove?.();
    }
    if (mode === "schedule") {
      const subEl = opt.querySelector?.("[data-theme-sub]");
      const subTxt = `${themeFmtHour(cfg.darkStart)}–${themeFmtHour(cfg.darkEnd)} 深色`;
      if (subEl && subEl.textContent !== subTxt) subEl.textContent = subTxt;
    }
  }
  const schedEl = /** @type {HTMLElement | null} */ (el.querySelector?.("[data-theme-sched]") || null);
  if (cfg.mode === "schedule") {
    if (schedEl) {
      schedEl.hidden = false;
      const sSel = /** @type {HTMLSelectElement | null} */ (schedEl.querySelector?.('[data-theme-h="start"]') || null);
      const eSel = /** @type {HTMLSelectElement | null} */ (schedEl.querySelector?.('[data-theme-h="end"]') || null);
      const sVal = String(cfg.darkStart);
      const eVal = String(cfg.darkEnd);
      if (sSel && String(sSel.value) !== sVal) sSel.value = sVal;
      if (eSel && String(eSel.value) !== eVal) eSel.value = eVal;
    } else if (typeof document.createElement === "function") {
      const wrap = document.createElement("div");
      wrap.innerHTML = themeSchedHtml(cfg.darkStart, cfg.darkEnd);
      const node = wrap.firstElementChild;
      if (node) el.appendChild(node);
    }
  } else if (schedEl) {
    schedEl.remove?.();
  }
}

/** @returns {HTMLElement | null} */
function themePopEl() {
  let el = document.getElementById("theme-pop");
  if (!el && document.body && typeof document.createElement === "function") {
    el = document.createElement("div");
    el.id = "theme-pop";
    el.className = "theme-pop";
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-label", "外观主题设置");
    el.hidden = true;
    document.body.appendChild(el);
  }
  return el;
}

/** 同步页面上所有主题触发按钮（模式未变时不重写 innerHTML）。 */
function themeSyncBtns() {
  const {cfg, eff} = themeState();
  const label = themeDescText(cfg.mode, eff);
  try {
    for (const btn of document.querySelectorAll?.("[data-theme-btn]") || []) {
      const variant = btn.getAttribute("data-theme-btn") || "bar";
      const open = !!(THEME_POP && THEME_POP.variant === variant);
      btn.setAttribute("aria-expanded", String(open));
      btn.setAttribute("aria-label", label);
      btn.setAttribute("title", label);
      btn.classList?.toggle("on", open);
      if (btn.getAttribute("data-theme-cur") !== eff) {
        btn.setAttribute("data-theme-cur", eff);
        btn.innerHTML = themeIcon(eff);
      }
    }
  } catch (e) {}
}

/** 同步页面上所有主题触发按钮与已打开的主题浮层。 */
function themeSyncUi() {
  const {cfg, eff} = themeState();
  themeSyncBtns();
  if (THEME_POP) {
    const el = themePopEl();
    if (el && !el.hidden) {
      themePopPatch(el, cfg, eff);
      themePopPlace();
    }
  }
}

/** @param {boolean} [refocus] */
function themePopClose(refocus = false) {
  const prev = THEME_POP;
  THEME_POP = null;
  const el = document.getElementById("theme-pop");
  if (el) { el.hidden = true; el.innerHTML = ""; }
  try {
    for (const btn of document.querySelectorAll?.("[data-theme-btn]") || []) {
      btn.setAttribute("aria-expanded", "false");
      btn.classList?.remove("on");
    }
  } catch (e) {}
  if (refocus && prev?.btn) {
    const target = prev.btn.isConnected !== false ? prev.btn
      : /** @type {HTMLElement | null} */ (document.querySelector?.(`[data-theme-btn="${prev.variant}"]`) || null);
    target?.focus?.();
  }
}

function themePopPlace() {
  if (!THEME_POP) return;
  const el = document.getElementById("theme-pop");
  if (!el || el.hidden) return themePopClose(false);
  let btn = THEME_POP.btn;
  if (!btn || btn.isConnected === false) {
    const found = /** @type {HTMLElement | null} */ (document.querySelector?.(`[data-theme-btn="${THEME_POP.variant}"]`) || null);
    if (!found) return themePopClose(false);
    btn = THEME_POP.btn = found;
  }
  const vw = window.innerWidth || 1280;
  const [bTop, bBot] = visualViewBand();
  const vt = bBot > bTop ? bTop : 0, vb = bBot > bTop ? bBot : (window.innerHeight || 900);
  const pad = 10;
  const r = btn.getBoundingClientRect ? btn.getBoundingClientRect() : {left: 100, right: 160, top: 80, bottom: 112};
  const w = el.offsetWidth || 248;
  const h = el.offsetHeight || 220;
  el.style.right = "";
  el.style.bottom = "";
  if (vw <= 520) {
    const left = Math.max(pad, Math.min(vw - w - pad, r.right - w));
    let top = r.bottom + 8;
    if (top + h > vb - pad && r.top - h - 8 >= vt + pad) top = r.top - h - 8;
    top = Math.max(vt + pad, Math.min(vb - h - pad, top));
    el.style.left = `${Math.round(left)}px`;
    el.style.top = `${Math.round(top)}px`;
    return;
  }
  let left, top;
  if (THEME_POP.variant === "side") {
    left = r.right + 8;
    if (left + w > vw - pad) left = Math.max(pad, r.left - w - 8);
    top = r.bottom - h;
    if (top < vt + pad) top = vt + pad;
    if (top + h > vb - pad) top = Math.max(vt + pad, vb - h - pad);
  } else {
    left = r.right - w;
    if (left < pad) left = pad;
    if (left + w > vw - pad) left = Math.max(pad, vw - w - pad);
    top = r.bottom + 6;
    if (top + h > vb - pad && r.top - h - 6 >= vt + pad) top = r.top - h - 6;
    top = Math.max(vt + pad, Math.min(vb - h - pad, top));
  }
  el.style.left = `${Math.round(left)}px`;
  el.style.top = `${Math.round(top)}px`;
}

/** @param {HTMLElement} btn */
function themePopOpen(btn) {
  const el = themePopEl();
  if (!el || !btn) return;
  const variant = btn.getAttribute("data-theme-btn") || "bar";
  if (typeof hideTip === "function") hideTip();
  THEME_POP = {btn, variant};
  el.innerHTML = themePopHtml();
  el.hidden = false;
  themeSyncBtns();
  themePopPlace();
}

/** @param {HTMLElement} btn */
function themePopToggle(btn) {
  const variant = btn?.getAttribute?.("data-theme-btn") || "bar";
  if (THEME_POP && (THEME_POP.btn === btn || THEME_POP.variant === variant)) return themePopClose(false);
  themePopOpen(btn);
}

function themeInit() {
  themeApply({skipFrames: true});
  try {
    const mq = window.matchMedia?.("(prefers-color-scheme: dark)");
    const onMq = () => { if (themeRead().mode === "system") themeApply(); };
    if (mq?.addEventListener) mq.addEventListener("change", onMq);
    else if (/** @type {any} */ (mq)?.addListener) /** @type {any} */ (mq).addListener(onMq);
  } catch (e) {}
  window.addEventListener("storage", e => {
    if (!e || e.key === null || e.key === THEME_STORAGE_KEY) themeSync();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (THEME_TICK) { clearTimeout(THEME_TICK); THEME_TICK = 0; }
    } else {
      themeSync();
    }
  });
  document.addEventListener("click", e => {
    const target = /** @type {Element | null} */ (e.target);
    const btn = /** @type {HTMLElement | null} */ (target?.closest?.("[data-theme-btn]"));
    if (btn) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation?.();
      themePopToggle(btn);
      return;
    }
    const opt = /** @type {HTMLElement | null} */ (target?.closest?.("[data-theme-mode]"));
    if (opt) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation?.();
      const mode = opt.getAttribute("data-theme-mode");
      if (mode && THEME_MODE_SET.has(mode)) {
        themeSave({mode: /** @type {"system" | "schedule" | "light" | "dark"} */ (mode)});
        if (mode !== "schedule") themePopClose(false);
      }
      return;
    }
    if (THEME_POP && !target?.closest?.("#theme-pop")) themePopClose(false);
  });
  document.addEventListener("change", e => {
    const target = /** @type {HTMLSelectElement | null} */ (e.target);
    const which = target?.getAttribute?.("data-theme-h");
    if (!which) return;
    const h = themeNormHour(target.value, which === "start" ? THEME_DEFAULT_START : THEME_DEFAULT_END);
    themeSave(which === "start" ? {mode: "schedule", darkStart: h} : {mode: "schedule", darkEnd: h});
  });
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && THEME_POP) {
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation?.();
      themePopClose(true);
    }
  });
  window.addEventListener("resize", () => { if (THEME_POP) themePopPlace(); });
  window.themeSync = themeSync;
}
themeInit();

/* ---------- 全站公告唯一横幅引擎（#1291，工作台与独立项目页零重复共用）：
   - 级别：urgent（红，强制不可关）> warn（黄，手工默认可关，系统联动不可关）> info（蓝，可关），文字 + SVG 图标同时表达；
   - 默认仅展示最高优第 1 条，多于 1 条时附「还有 N 条 ▾」展开/收起；
   - 关闭记录按当前登录账号名隔离持久化于 localStorage（切换账号不串，关闭首条后下一条自动提位）；
   - 防 XSS 硬红线：标题与正文一律纯文本 esc()，链接经 safeAnnounceLink 白名单校验并隔离外链 opener。 ---------- */
const ANN_DISMISS_MAX = 200;
const annStore = () => mkStore("labmon:", localStorage);
let ANN_OPEN = false;
/** @type {(() => void) | null} */
let ANN_REPAINT = null;

/** @type {Readonly<Record<AnnouncementLevel, {key: AnnouncementLevel, label: string, cls: string, badgeCls: string, svg: string}>>} */
const ANNOUNCE_LEVEL_META = Object.freeze({
  urgent: Object.freeze({
    key: "urgent",
    label: "紧急",
    cls: "urgent",
    badgeCls: "b-bad",
    svg: '<svg class="ann-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 9v4m0 4h.01M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/></svg>',
  }),
  warn: Object.freeze({
    key: "warn",
    label: "注意",
    cls: "warn",
    badgeCls: "b-warn",
    svg: '<svg class="ann-ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 8v4.5m0 3.5h.01"/></svg>',
  }),
  info: Object.freeze({
    key: "info",
    label: "通知",
    cls: "info",
    badgeCls: "b-acc",
    svg: '<svg class="ann-ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 16v-4m0-4h.01"/></svg>',
  }),
});

/**
 * @param {unknown} level
 */
function announceLevelMeta(level) {
  if (level === "urgent") return ANNOUNCE_LEVEL_META.urgent;
  if (level === "warn") return ANNOUNCE_LEVEL_META.warn;
  return ANNOUNCE_LEVEL_META.info;
}

/**
 * 校验公告可选跳转链接（唯一实现，与后端 announcements._safe_link 1:1 对齐）：
 * 仅允许 `#/…`、单斜线开头的站内路径（拒绝 `//`）与无用户名口令的 HTTP(S) 地址。
 * @param {unknown} raw
 * @returns {{href: string, external: boolean} | null}
 */
function safeAnnounceLink(raw) {
  if (typeof raw !== "string") return null;
  const s = raw.trim();
  if (!s || s.length > 2048) return null;
  for (let i = 0; i < s.length; i++) {
    const code = s.charCodeAt(i);
    if (code <= 32 || code === 127 || s[i] === "\\" || /\s/.test(s[i])) return null;
  }
  if (s.startsWith("#/")) return {href: s, external: false};
  if (s.startsWith("/")) return s.startsWith("//") ? null : {href: s, external: false};
  try {
    const u = new URL(s);
    if ((u.protocol === "http:" || u.protocol === "https:") && !!u.hostname && !u.username && !u.password) {
      return {href: s, external: true};
    }
  } catch (e) {}
  return null;
}

/**
 * 将经过 safeAnnounceLink 校验的链接转换为当前页面的安全相对地址（兼容反向代理路径前缀，#165 / #1291）。
 * @param {{href: string, external: boolean}} lk
 * @param {boolean} [inProjectPage]
 * @returns {string}
 */
function resolveAnnounceHref(lk, inProjectPage = false) {
  if (lk.external) return lk.href;
  if (lk.href.startsWith("#/")) return inProjectPage ? "../../" + lk.href : lk.href;
  if (lk.href.startsWith("/")) {
    const rel = lk.href.slice(1);
    return inProjectPage ? "../../" + rel : (rel || "./");
  }
  return lk.href;
}

/**
 * 将公告 scope 格式化为可读范围文字（横幅与管理抽屉共用）。
 * @param {unknown} scope
 * @param {Record<string, any> | null} [snap]
 * @returns {string}
 */
function announceScopeLabel(scope, snap = null) {
  const s = typeof scope === "string" ? scope.trim() : "";
  if (!s || s === "all") return "全员";
  const d = snap || (typeof D !== "undefined" ? D : null);
  const withPrefix = (prefix, rawLbl) => {
    const lbl = typeof rawLbl === "string" ? rawLbl.trim() : "";
    return !lbl || lbl === prefix ? prefix : `${prefix} · ${lbl}`;
  };
  if (s.startsWith("pool:")) {
    const pid = s.slice(5);
    const pools = Array.isArray(d?.pool?.pools) ? d.pool.pools : [];
    const hitP = pools.find(p => p && (p.id === pid || p.host_id === s || (pid === "pool" && p.host_id === "pool")));
    if (hitP?.label) return withPrefix("算力池", hitP.label);
    const hosts = Array.isArray(d?.hosts) ? d.hosts : [];
    const matchHost = h => h && (h.id === s || (pid === "pool" && h.id === "pool") || h.pool_id === pid);
    const namedH = hosts.find(h => matchHost(h) && typeof h.pool_label === "string" && h.pool_label.trim() && h.pool_label.trim() !== "算力池");
    if (namedH) return withPrefix("算力池", namedH.pool_label);
    const hitH = hosts.find(matchHost);
    const rawLbl = hitH?.pool_label || (hitH?.pool ? hitH?.label : "") || (pid === "pool" ? "算力池" : pid);
    return withPrefix("算力池", rawLbl);
  }
  if (s.startsWith("host:")) {
    const hid = s.slice(5);
    const hosts = Array.isArray(d?.hosts) ? d.hosts : [];
    const hitH = hosts.find(h => h && h.id === hid);
    return withPrefix("主机", hitH?.label || hid);
  }
  return s;
}

/**
 * 判定公告是否允许当前用户关闭（urgent 与系统联动公告强制不可关闭）。
 * @param {unknown} item
 * @returns {boolean}
 */
function announceIsDismissible(item) {
  if (!item || typeof item !== "object") return false;
  const r = /** @type {Record<string, any>} */ (item);
  const src = typeof r.source === "string" && r.source ? r.source : "manual";
  return r.dismissible === true && r.level !== "urgent" && src === "manual";
}

/**
 * @param {string} [acct]
 * @returns {string}
 */
function announceDismissKey(acct) {
  const u = typeof acct === "string" && acct ? acct : (LIVE && ME?.name ? ME.name : "_anon");
  return "ann_dismiss:" + u;
}

/**
 * @param {string} [acct]
 * @returns {Set<string>}
 */
function announceDismissedSet(acct) {
  const raw = annStore().get(announceDismissKey(acct), []);
  if (!Array.isArray(raw)) return new Set();
  return new Set(raw.filter(x => typeof x === "string" && x.length > 0));
}

/**
 * @param {string} id
 * @param {string} [acct]
 */
function dismissAnnouncement(id, acct) {
  if (typeof id !== "string" || !id) return;
  const annSto = annStore(), key = announceDismissKey(acct);
  const raw = annSto.get(key, []);
  const prev = Array.isArray(raw) ? raw.filter(x => typeof x === "string" && x && x !== id) : [];
  prev.push(id);
  if (prev.length > ANN_DISMISS_MAX) prev.splice(0, prev.length - ANN_DISMISS_MAX);
  annSto.set(key, prev);
}

/**
 * 按服务端返回顺序过滤当前账号已关闭且可关闭的公告。
 * @param {unknown} rawList
 * @param {string} [acct]
 * @returns {AnnouncementItem[]}
 */
function visibleAnnouncements(rawList, acct) {
  if (!Array.isArray(rawList) || !rawList.length) return [];
  const dis = announceDismissedSet(acct);
  /** @type {AnnouncementItem[]} */
  const out = [];
  for (const r of rawList) {
    if (!r || typeof r !== "object" || typeof r.id !== "string" || !r.id) continue;
    if (announceIsDismissible(r) && dis.has(r.id)) continue;
    out.push(r);
  }
  return out;
}

/**
 * 渲染单条公告横幅行。
 * @param {AnnouncementItem} item
 * @param {number} idx
 * @param {number} total
 * @param {boolean} open
 * @param {{snap?: Record<string, any> | null, manageHref?: string, inProjectPage?: boolean}} opts
 * @returns {string}
 */
function announceRowHtml(item, idx, total, open, opts) {
  const lv = announceLevelMeta(item.level);
  const src = typeof item.source === "string" && item.source ? item.source : "manual";
  const sysTag = src === "maint" ? "系统维护" : src === "target_pause" ? "系统暂停" : "";
  const scopeRaw = typeof item.scope === "string" ? item.scope : "all";
  const scopeTxt = scopeRaw && scopeRaw !== "all" ? announceScopeLabel(scopeRaw, opts.snap || null) : "";
  const startFull = safeTs(item.starts_at);
  const endN = finiteNum(item.ends_at);
  const endFull = safeTs(endN);
  const endTxt = endFull && endN != null ? `至 ${tsNear(endN)}` : "";
  const endTip = endFull ? (startFull ? `${startFull} 至 ${endFull}` : `至 ${endFull}`) : "";
  const titleTxt = typeof item.title === "string" ? item.title.trim() : "";
  const bodyTxt = typeof item.body === "string" ? item.body.trim() : "";
  const lk = safeAnnounceLink(item.link);
  let linkHtml = "";
  if (lk) {
    const href = resolveAnnounceHref(lk, !!opts.inProjectPage);
    const extAttr = lk.external ? ' target="_blank" rel="noopener noreferrer"' : "";
    linkHtml = `<a class="ann-link" href="${esc(href)}"${extAttr}>详情${lk.external ? " ↗" : " →"}</a>`;
  }
  const rest = total - 1;
  const foldBtn = idx === 0 && rest > 0
    ? `<button type="button" class="ann-btn ann-more" data-ann-toggle aria-expanded="${open}">${open ? `收起 (${rest}) ▴` : `还有 ${rest} 条 ▾`}</button>`
    : "";
  const mgrBtn = idx === 0 && opts.manageHref
    ? `<button type="button" class="ann-btn ann-mgr" data-drw="${esc(opts.manageHref)}" ${tip("打开全站公告管理抽屉")}>公告管理</button>`
    : "";
  const closeBtn = announceIsDismissible(item)
    ? `<button type="button" class="ann-x" data-ann-dismiss="${esc(item.id)}" aria-label="关闭此条公告" ${tip("在本机当前账号下隐藏此条公告")}>✕</button>`
    : "";
  return `<div class="ann-bar ann-${lv.cls}" data-mk="ann:${esc(item.id)}" data-ann-id="${esc(item.id)}" data-ann-level="${lv.key}" data-ann-source="${esc(src)}" role="${lv.key === "urgent" ? "alert" : "region"}" aria-label="${esc(lv.label)}公告">`
    + `<span class="ann-lv">${lv.svg}<b>${esc(lv.label)}</b></span>`
    + (sysTag ? `<span class="ann-tag">${esc(sysTag)}</span>` : "")
    + (scopeTxt ? `<span class="ann-tag">${esc(scopeTxt)}</span>` : "")
    + `<span class="ann-main">${titleTxt ? `<b class="ann-title">${esc(titleTxt)}</b>` : ""}<span class="ann-body">${esc(bodyTxt)}</span>${linkHtml ? " " + linkHtml : ""}${endTxt ? ` <span class="ann-time"${endTip ? " " + tip(endTip) : ""}>${esc(endTxt)}</span>` : ""}</span>`
    + `<span class="ann-acts">${foldBtn}${mgrBtn}${closeBtn}</span>`
    + `</div>`;
}

/**
 * 渲染双页共享唯一顶栏公告横幅（首条 + 按需展开其余生效项）。
 * @param {unknown} rawList
 * @param {{snap?: Record<string, any> | null, manageHref?: string, inProjectPage?: boolean, acct?: string}} [opts]
 * @returns {string}
 */
function announceBannerHtml(rawList, opts = {}) {
  const items = visibleAnnouncements(rawList, opts.acct);
  if (!items.length) return "";
  const open = items.length > 1 && ANN_OPEN;
  const shown = open ? items : items.slice(0, 1);
  return `<div class="ann-wrap" id="ann-banner" data-ann-total="${items.length}" data-ann-open="${open ? "1" : "0"}">${shown.map((it, i) => announceRowHtml(it, i, items.length, open, opts)).join("")}</div>`;
}

/**
 * 绑定当前页面的公告横幅重绘回调（工作台顶栏与独立项目页共用唯一交互事件）。
 * @param {() => void} repaint
 */
function announceBind(repaint) {
  ANN_REPAINT = repaint;
}

document.addEventListener("click", e => {
  const target = /** @type {Element | null} */ (e.target);
  const tgl = target?.closest?.("[data-ann-toggle]");
  if (tgl) {
    e.preventDefault();
    ANN_OPEN = !ANN_OPEN;
    ANN_REPAINT?.();
    return;
  }
  const disBtn = /** @type {HTMLElement | null} */ (target?.closest?.("[data-ann-dismiss]"));
  if (disBtn) {
    e.preventDefault();
    const id = disBtn.getAttribute("data-ann-dismiss") || "";
    const curList = typeof D !== "undefined" && Array.isArray(D?.announcements) ? D.announcements : [];
    const hit = curList.find(x => x && x.id === id);
    if (hit && !announceIsDismissible(hit)) return;
    dismissAnnouncement(id);
    if (visibleAnnouncements(curList).length <= 1) ANN_OPEN = false;
    ANN_REPAINT?.();
  }
});
