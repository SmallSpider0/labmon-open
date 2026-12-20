/* ---------- 记录 ---------- */
// 筛选（主视图、分类、时间窗、服务器、人、关键字）都在地址里，刷新、分享照样打开；改筛选只换地址、不记历史。
// 顶栏收敛为 5 个高频主视图（默认关键动态，排除高频 wait 噪音；问题报告升为一等视图；全部原始可查全量），细分分类收进下拉（带当前视图下条数），#939/#1186
const LOGN = 200, LOG_CATS_TTL_MS = 60000;
const LOG_VIEWS = [["key", "关键动态"], ["alerts", "异常与提醒"], ["ops", "运维与变更"], ["report", "问题报告"], ["all", "全部原始"]];
const LOG_DAYS = [["", "全部"], ["1", "24h"], ["7", "7天"], ["30", "30天"]];
const LOG_DAYS_LONG = {"1": "近 24 小时", "7": "近 7 天", "30": "近 30 天"};
const logEffView = f => f.view || (f.cat === "report" ? "report" : f.cat ? "all" : "key");
const logIsReport = f => logEffView(f) === "report" && (!f.cat || f.cat === "report");
const logPending = f => /^(?:1|true)$/i.test(String(f?.pending || "").trim());
const logRepSig = () => JSON.stringify(D?.reports_summary ?? null);
const logSince = (f, j) => (j && typeof j.since === "number" && j.since > 0)
  ? j.since
  : f.since ? (+f.since || 0)
  : f.days ? Math.max(0, Math.floor(Date.now() / 60000) * 60 - (+f.days || 0) * 86400)
  : 0;
let LOG = null, LGQ = null, LGT = null; // LOG：当前筛选取到的记录 {key, rows, cats, views, view, since, catsAt, more, busy, gen, err, stale}；LGQ：搜索框里的字；LGT：停手再筛的计时
const rowKey = e => e.nid
  ? `${e.t}|${e.kind}|${e.nid}`
  : `${e.t}|${e.kind}|${e.host || ""}|${e.to || ""}|${e.category || ""}|${e.result || ""}|${e.code || ""}|${e.msg}|${e.detail || ""}|${e.reason || e.error || ""}`;
const logHref = f => { const q = new URLSearchParams(Object.entries(f).filter(([, v]) => v)).toString(); return "#/log" + (q ? "?" + q : ""); };
async function logLoad(f, mode) {      // mode：空是换了筛选，"new" 是采集了新的一轮（新的接在前面；pending 视图全量替换以移除外部已处置条目），"old" 是加载更早
  const L = LOG, q = {...f, limit: LOGN}, replace = !mode || (mode === "new" && logPending(f));
  if (mode === "old") q.before = L.rows.at(-1).t + 1;          // 同一秒的可能跨页：含上这一秒、去重
  else if (mode !== "new" || !L.cats || (Date.now() - (L.catsAt || 0) >= LOG_CATS_TTL_MS)) q.cats = 1;  // 换筛选或每 60s 限频刷新计数，避免每 15s 全扫（#519）
  const qs = new URLSearchParams(q).toString();
  if (!mode) etagClear("log:" + qs);                           // 换筛选时 L.rows 仍是旧筛选的淡显数据，清旧 ETag 确保 A→B→A 不因 304 误留 B 的列表
  L.busy = true; L.gen = D.generated; L.repSig = logRepSig();
  let unchanged = false;
  try {
    const res = await etagFetch("records.json?" + qs, "log:" + qs, {retry: true});
    if (res.notModified) {
      const minT = logSince(f);
      if (minT && L.rows?.some(e => e.t < minT)) {
        L.rows = L.rows.filter(e => e.t >= minT);
        L.since = minT;
      } else {
        unchanged = true;
      }
      if (q.cats) L.catsAt = Date.now();
      L.err = null;
    } else {
      const j = res.body, minT = logSince(f, j), seen = new Set();
      const all = mode === "old" ? [...L.rows, ...j.rows] : replace ? j.rows : [...j.rows, ...L.rows];
      L.rows = all.filter(e => (!minT || e.t >= minT) && !seen.has(rowKey(e)) && seen.add(rowKey(e))).sort((a, b) => b.t - a.t);
      L.since = minT;
      if (mode !== "new" || replace) L.more = j.more;
      if (j.view) L.view = j.view;
      if (j.cats) { L.cats = j.cats; L.catsAt = Date.now(); }
      if (j.views) L.views = j.views;
      L.err = null;
    }
  } catch (e) { L.err = "记录读不了：" + (e.message || e); L.rows ||= []; }
  L.busy = L.stale = false;
  if (LOG !== L || unchanged) return;
  if (document.activeElement?.id === "lgq") { FFOCUS = "lgq"; render("keep"); }     // 正在搜索框里打字：照样重画，光标放回去
  else render(false);
}
function logSet(ch) {
  if (!("q" in ch) || ch.q !== (LGQ ?? "").trim()) LGQ = null;       // 打字触发的保留原样（含末尾空格），别处改的以地址为准
  if (document.activeElement?.id === "lgq") FFOCUS = "lgq";
  clearTimeout(LGT);
  const cur = route().f || {}, nxt = {...cur, ...ch};
  if ("pending" in ch && logIsReport(cur)) {
    nxt.view = "report";
    delete nxt.cat;
  }
  if ("view" in ch && nxt.view !== "report") delete nxt.pending;
  if (nxt.view === "report" && nxt.cat === "report") delete nxt.cat;
  if (nxt.cat && !("view" in ch) && !nxt.view) {
    const eff = logEffView(cur);                                     // 从默认关键动态选细分分类时显式保留当前有效主视图，避免隐式退回 all（#939）
    if (eff && eff !== "all") nxt.view = eff;
  }
  if (!nxt.cat && nxt.view === "key") delete nxt.view;               // 无 cat 时默认即 key，保持 #/log 地址简洁
  nav(logHref(nxt));
}
// 顶栏主视图选项卡：5 个高频视角（默认关键动态，问题报告一等视图，全部原始保留全量，#939/#1186），条数是同样筛选下各主视图可见条数
function logTabs(f) {
  const vs = LOG?.views, eff = logEffView(f), repOn = logIsReport(f);
  const tabF = v => {
    const nxt = {...f};
    if (v === "key") delete nxt.view;
    else nxt.view = v;
    delete nxt.cat; delete nxt.to; delete nxt.ncat; delete nxt.nres; delete nxt.pending;
    return nxt;
  };
  return `<nav class="ftabs lgtabs">${LOG_VIEWS.map(([v, n]) => {
    const on = v === "report" ? repOn : (!f.cat && eff === v);
    const ct = vs ? (vs[v] || 0) : null;
    return `<a class="ftab${on ? " on" : ""}" href="${esc(logHref(tabF(v)))}">${esc(n)}${ct != null ? `<span class="ct">${ct}</span>` : ""}</a>`;
  }).join("")}</nav>`;
}
const dayName = t => { const d = new Date(t * 1000), n = new Date(); return (d.toDateString() === n.toDateString() ? "今天 · " : "") + `${tsMD(t)} 周${"日一二三四五六"[d.getDay()]}`; };
const LOGKEEP = "问题报告、掉线与恢复、平台操作、登录退出、主机清单与人员的改动、租期、保活守护、共享盘告警、看板自身的采集出错保留一年；队列、worker 与推送审计记录保留 30 天。";
// 记录页的列表按天一块（.lgblk：这天的表头加 recList），#lglist 归脚本管（data-own），render 的局部更新不碰它（#604）。
// 每次 render 之后 logSync 按天对齐：签名没变的块原样留着，变了的块内部经 morphHtml 局部更新（行带 data-mk，只插新来的），新的天插入、没了的删掉。
// 来了新的一轮只动最前面那天，「加载更早」只动末尾；签名要包住影响这块输出的全部状态（行、展开、处置浮窗、服务器名与使用人、项目、哪几行正是开着的抽屉），漏一项就会显示旧的
function logDays(f) {
  const ctx = JSON.stringify([f.host || "", LIVE, !!ME?.admin, D.hosts.map(h => [h.id, h.label]), D.fleet ? [...D.fleet.servers, ...D.fleet.mine].map(x => [x.id, x.holder]) : 0,
    Object.keys(fops().people || {}), D.projects.map(p => [p.id, p.title]), D.proj_meta || 0, D.colors, D.event_kinds || 0]);
  const out = [], pop = POP?.k === "rtriage" ? JSON.stringify([POP.draft, POP.err, POP.busy]) : "";
  const here = location.hash.startsWith("#/log") ? null : location.hash;        // 开着抽屉：指向它的那几行不再是链接（recTarget），只标这几行
  let day = null, cur = null;
  for (const e of LOG.rows) {
    const d = new Date(e.t * 1000).toDateString();
    if (d !== day) { day = d; out.push(cur = {k: d, rows: [], sig: [ctx, dayName(e.t)]}); }
    const k = rowKey(e);
    cur.rows.push(e);
    cur.sig.push(k + (REXP.has(k) ? "\n+" : "") + (here && recDest(e) === here ? "\n=" : "") + (e.report_id ? "\n" + JSON.stringify(e.triage || 0) + (pop && POP.id === e.report_id ? pop : "") : ""));
  }
  for (const d of out) d.sig = d.sig.join("\n");
  return out;
}
const logInner = (d, f) => `<div class="lgday"><b>${dayName(d.rows[0].t)}</b><span class="sm mut">${d.rows.length} 条</span></div>` + recList(d.rows, {showHost: !f.host, day: true});
const logBlock = (d, f) => `<section class="lgblk" data-mk="d:${esc(d.k)}">${logInner(d, f)}</section>`;
function logSync(f) {
  const box = MORPH_OK && LOG?.rows && document.getElementById("lglist");
  if (!box) return;
  const days = logDays(f);
  if (!box.firstElementChild) {                        // 刚整块写过（换页、换筛选）：一次写进去
    box.innerHTML = days.map(d => logBlock(d, f)).join("");
    days.forEach((d, i) => { box.children[i]._sig = d.sig; });
    return;
  }
  const have = new Map([...box.children].map(el => [el.getAttribute("data-mk"), el]));
  let at = box.firstElementChild;
  for (const d of days) {
    const k = "d:" + d.k;
    let el = have.get(k);
    if (el) { have.delete(k); if (el._sig !== d.sig) { morphHtml(el, logInner(d, f)); el._sig = d.sig; } }
    else { const t = document.createElement("template"); t.innerHTML = logBlock(d, f); el = t.content.firstElementChild; el._sig = d.sig; }
    if (el === at) at = at.nextElementSibling;
    else box.insertBefore(el, at);
  }
  for (const el of have.values()) el.remove();
}
function logPage(f) {
  if (!LIVE) return `<div class="card"><div class="empty">记录要经看板服务（labmon serve）打开才看得到。</div></div>`;
  const key = new URLSearchParams(f).toString(), isNotify = f.cat === "notify", effView = logEffView(f), isReport = logIsReport(f);
  const hasPending = logPending(f), pendingOn = isReport && hasPending;
  const needRefresh = LOG && (LOG.gen !== D.generated || ((isReport || hasPending) && LOG.repSig !== undefined && LOG.repSig !== logRepSig()));
  if (LOG?.key !== key) { LOG = {key, rows: LOG?.rows || null, cats: LOG?.cats, views: LOG?.views, stale: !!LOG?.rows}; logLoad(f); }    // 换筛选时先淡显旧的，不闪「读取中」
  else if (needRefresh && !LOG.busy) logLoad(f, "new");
  const L = LOG, F = D.fleet;
  const chip = (k, ico, text) => `<button class="lgchip" data-lg="rm" data-k="${k}" aria-label="去掉筛选：${esc(text)}">${icon(ico)}${esc(text)}${icon("x")}</button>`;
  const sinceChip = f.since && chip("since", "clock", +f.since > 0 ? `${ts(+f.since)} 起` : `since=${f.since}`);
  const hosts = [...D.hosts.map(h => [h.id, h.label]), ...(F ? [...F.mine, ...F.servers].map(x => [x.id, x.holder ? `${x.holder} ${x.id}` : x.id]) : [])]
    .filter(([id], k, a) => a.findIndex(x => x[0] === id) === k).sort((a, b) => byName(a[0], b[0]));
  if (f.host && !hosts.some(x => x[0] === f.host)) hosts.push([f.host, f.host]);         // 已不在清单里的服务器
  const hostLabel = id => hosts.find(x => x[0] === id)?.[1] || id;
  const catList = (D.event_cats || []).filter(([k]) => !L.cats || (L.cats[k] || 0) > 0 || k === f.cat);
  const catLabel = k => (D.event_cats || []).find(x => x[0] === k)?.[1] || k;
  const catMenu = filterMenu({
    key: "lg:cat",
    prefix: "分类",
    allLabel: "全部",
    value: f.cat || "",
    options: [
      {value: "", label: "全部分类"},
      ...catList.map(([k, nm]) => ({value: k, label: nm, count: L.cats ? (L.cats[k] || 0) : null})),
    ],
    open: popIs("menu:fm:lg:cat", ""),
    ariaLabel: "按分类筛选",
    searchPlaceholder: "搜索分类…",
    attrs: 'data-lg-dim="cat"',
  });
  const curDays = f.days || "";
  const daysSeg = [...LOG_DAYS];
  if (curDays && !daysSeg.some(x => x[0] === curDays)) daysSeg.push([curDays, `${curDays}天`]);
  const daysSegHtml = `<div class="seg lgdays" role="group" aria-label="时间范围">${daysSeg.map(([v, nm]) =>
    `<button type="button" class="${curDays === v ? "on" : ""}" data-lg="days" data-v="${esc(v)}" aria-pressed="${curDays === v}">${esc(nm)}</button>`
  ).join("")}</div>`;
  const daysLabel = v => LOG_DAYS_LONG[v] || `近 ${v} 天`;
  let dimMenusHtml = "", on = [];
  if (isNotify) {
    const rawAccs = (D.accounts || (ACC?.users?.users || []).map(u => ({name: u.name, person: u.fleet_person})))
      .filter(a => a && a.name);
    // 按小写账号去重，当前筛选值与某账号仅大小写不同时沿用筛选值作选项值，避免出现重复项
    const accMap = new Map();
    for (const a of rawAccs) {
      const low = String(a.name).toLowerCase();
      if (!accMap.has(low)) accMap.set(low, [a.name, a.person && a.person !== a.name ? `${a.name}（${a.person}）` : a.name]);
    }
    const toLow = String(f.to || "").toLowerCase();
    if (f.to) accMap.set(toLow, [f.to, accMap.get(toLow)?.[1] || f.to]);
    const accs = [...accMap.values()].sort((a, b) => byName(a[0], b[0]));
    const ncats = pushCatsFor(!!ME?.admin, {includeExtra: true}).map(c => [c.id, c.label]);
    if (f.ncat && !ncats.some(x => x[0] === f.ncat)) ncats.push([f.ncat, pushCatLabel(f.ncat)]);
    const nresOpts = Object.entries(NOTIFY_RES_LABELS);
    const toMenu = ME?.admin && accs.length ? filterMenu({
      key: "lg:to",
      prefix: "成员",
      allLabel: "全部",
      value: f.to || "",
      options: [{value: "", label: "全部成员"}, ...accs.map(([id, nm]) => ({value: id, label: nm, search: `${id} ${nm}`}))],
      open: popIs("menu:fm:lg:to", ""),
      ariaLabel: "按目标成员筛选",
      searchPlaceholder: "搜索成员…",
      attrs: 'data-lg-dim="to"',
    }) : "";
    const ncatMenu = filterMenu({
      key: "lg:ncat",
      prefix: "推送类别",
      allLabel: "全部",
      value: f.ncat || "",
      options: [{value: "", label: "全部推送类别"}, ...ncats.map(([id, nm]) => ({value: id, label: nm}))],
      open: popIs("menu:fm:lg:ncat", ""),
      ariaLabel: "按推送类别筛选",
      searchPlaceholder: "搜索类别…",
      attrs: 'data-lg-dim="ncat"',
    });
    const nresMenu = filterMenu({
      key: "lg:nres",
      prefix: "状态",
      allLabel: "全部",
      value: f.nres || "",
      options: [{value: "", label: "全部状态"}, ...nresOpts.map(([id, nm]) => ({value: id, label: nm}))],
      open: popIs("menu:fm:lg:nres", ""),
      ariaLabel: "按推送状态筛选",
      attrs: 'data-lg-dim="nres"',
    });
    dimMenusHtml = catMenu + toMenu + ncatMenu + nresMenu;
    on = [
      f.cat && chip("cat", "list", catLabel(f.cat)),
      hasPending && chip("pending", "flag", "仅看待处理"),
      f.days && chip("days", "clock", daysLabel(f.days)),
      sinceChip,
      f.host && chip("host", "server", hostLabel(f.host)),
      f.who && chip("who", "users", f.who),
      f.to && chip("to", "users", accMap.get(toLow)?.[1] || f.to),
      f.ncat && chip("ncat", "bell", pushCatLabel(f.ncat)),
      f.nres && chip("nres", "sliders", NOTIFY_RES_LABELS[f.nres] || f.nres),
      f.q && chip("q", "search", `“${f.q}”`),
    ].filter(Boolean);
  } else {
    const people = Object.keys(fops().people || {}).sort(byName);
    if (f.who && !people.includes(f.who)) people.push(f.who);
    const hostMenu = filterMenu({
      key: "lg:host",
      prefix: "服务器",
      allLabel: "全部",
      value: f.host || "",
      options: [{value: "", label: "全部服务器"}, ...hosts.map(([id, nm]) => ({value: id, label: nm, search: `${id} ${nm}`}))],
      open: popIs("menu:fm:lg:host", ""),
      ariaLabel: "按服务器筛选",
      searchPlaceholder: "搜索服务器…",
      attrs: 'data-lg-dim="host"',
    });
    const whoMenu = people.length ? filterMenu({
      key: "lg:who",
      prefix: "成员",
      allLabel: "全部",
      value: f.who || "",
      options: [{value: "", label: "全部的人"}, ...people.map(x => ({value: x, label: x}))],
      open: popIs("menu:fm:lg:who", ""),
      ariaLabel: "按成员筛选",
      searchPlaceholder: "搜索成员…",
      attrs: 'data-lg-dim="who"',
    }) : "";
    const extraNotifyChips = [
      f.to && chip("to", "users", f.to),
      f.ncat && chip("ncat", "bell", pushCatLabel(f.ncat)),
      f.nres && chip("nres", "sliders", NOTIFY_RES_LABELS[f.nres] || f.nres),
    ];
    if (isReport) {
      const pendingSegHtml = `<div class="seg lgdays lgpend" role="group" aria-label="处置状态">${[
        ["", "全部"],
        ["1", "仅看待处理"],
      ].map(([v, nm]) => {
        const active = (v === "1") === pendingOn;
        return `<button type="button" class="${active ? "on" : ""}" data-lg="pending" data-v="${v}" aria-pressed="${active}">${nm}</button>`;
      }).join("")}</div>`;
      dimMenusHtml = pendingSegHtml + hostMenu + whoMenu;
      on = [
        pendingOn && chip("pending", "flag", "仅看待处理"),
        f.days && chip("days", "clock", daysLabel(f.days)),
        sinceChip,
        f.host && chip("host", "server", hostLabel(f.host)),
        f.who && chip("who", "users", f.who),
        ...extraNotifyChips,
        f.q && chip("q", "search", `“${f.q}”`),
      ].filter(Boolean);
    } else {
      dimMenusHtml = catMenu + hostMenu + whoMenu;
      on = [
        f.cat && chip("cat", "list", catLabel(f.cat)),
        hasPending && chip("pending", "flag", "仅看待处理"),
        f.days && chip("days", "clock", daysLabel(f.days)),
        sinceChip,
        f.host && chip("host", "server", hostLabel(f.host)),
        f.who && chip("who", "users", f.who),
        ...extraNotifyChips,
        f.q && chip("q", "search", `“${f.q}”`),
      ].filter(Boolean);
    }
  }
  const hasSub = !!(f.to || f.ncat || f.nres || hasPending);
  const n = hasSub ? (L.rows ? (L.more ? `${L.rows.length}+` : L.rows.length) : null)
    : isReport ? (L.views ? L.views.report || 0 : (L.cats ? L.cats.report || 0 : null))
    : f.cat ? (L.cats ? L.cats[f.cat] || 0 : null)
    : (L.views ? L.views[effView] || 0 : (L.cats ? Object.values(L.cats).reduce((a, b) => a + b, 0) : null));
  const hiddenWaits = !f.cat && L.views ? Math.max(0, (L.views.all || 0) - (L.views.key || 0)) : 0;
  let s = `<div class="lgbar-wrap"><div class="lgbar">
    <label class="lgq">${icon("search")}<input id="lgq" type="search" placeholder="${isNotify ? "搜索推送正文、类别或原因" : isReport ? "搜索报告编号、现象或证据" : "搜索记录里的文字"}" value="${esc(LGQ ?? f.q ?? "")}" aria-label="搜索记录" autocomplete="off"></label>
    ${daysSegHtml}${dimMenusHtml}
    <span class="sp"></span><span class="sm mut nw">${n != null && !L.stale ? `共 ${n} 条 ` : ""}${helpTip("log_keep")}</span></div></div>`;
  if (on.length) s += `<div class="lgon"><span class="sm mut">筛选</span>${on.join("")}<button class="lglink" data-lg="clear">全部清除</button></div>`;
  if (hiddenWaits > 0 && !L.stale && (effView === "key" || effView === "all")) {
    s += effView === "key"
      ? `<div class="lgnote"><span class="sm mut">默认关键动态已隐藏 ${hiddenWaits} 条高频队列等待</span><button class="lglink" data-lg="view" data-v="all">查看全部原始</button></div>`
      : `<div class="lgnote"><span class="sm mut">当前包含 ${hiddenWaits} 条高频队列等待</span><button class="lglink" data-lg="view" data-v="key">回到关键动态</button></div>`;
  }
  s += `<div class="card rlog${L.stale ? " stale" : ""}">`;
  if (!L.rows) return s + `<div class="empty">读取中…</div></div>`;
  const hasReportSub = !!(f.q || f.days || f.since || f.host || f.who || f.to || f.ncat || f.nres);
  if (!L.rows.length) {
    const emptyHint = pendingOn && !hasReportSub
      ? `暂无待处理问题报告。<button type="button" class="lglink" data-lg="pending" data-v="">查看全部报告</button>`
      : isReport && !pendingOn && !hasReportSub
        ? "还没有问题报告。"
        : hiddenWaits > 0 && effView === "key"
          ? `没有关键记录（另有 ${hiddenWaits} 条队列等待，可点上方「查看全部原始」查看）。`
          : (key ? "没有符合筛选的记录。" : "还没有记录。");
    s += `<div class="empty" style="padding:14px 0">${emptyHint}</div>`;
  }
  s += `<div id="lglist" data-own>${MORPH_OK ? "" : logDays(f).map(d => logBlock(d, f)).join("")}</div>`;   // 列表由 render 之后的 logSync 填；DOM 桩里没有真 DOM，直接内联
  if (L.more) s += `<div class="lgmore"><button class="btn" data-lg="more" ${L.busy ? "disabled" : ""}>${L.busy ? "读取中…" : "加载更早"}</button></div>`;
  if (L.err) s += `<div class="rn-err">${esc(L.err)}</div>`;
  return s + `</div>`;
}

/* ---------- 总览 ---------- */
// 各项目看板的告警（失败、队列进程不在、GPU 空转等）：总览的告警数与列表都算上，每条带项目名。
// 主机级的（磁盘余量、自定义检查）同机几个项目报的是同一句，只列一次、写上都有谁
const projAlerts = () => { const by = new Map(); for (const p of D.projects) for (const m of p.alert_msgs || []) by.set(m, [...(by.get(m) || []), p]);
  return [...by].map(([m, ps]) => ({ps, m})); };
// 页面上的项目名，后面带一个空格：配色点 + 标题（悬停 id）。几个项目时才写，always 总写（指令的对象）；plain 只要文字（悬停提示、受影响列表）
// 普通用户此刻能用的主机：单独分配给这人的（ME.hosts），加上快照里给这人看的主机（所属共有池或本人项目有车道的，users.access 的 hosts）
const myHosts = () => [...new Set([...(ME?.hosts || []), ...D.hosts.map(h => h.id)])];
// 普通用户是否属于至少一个有主机的共有型算力池（#212）：算作已有可用算力，不再弹无可用主机提示
const hasPoolCompute = () => !!(ME?.pools?.length || (D.pool?.pools || []).some(p => (p.total ?? p.hosts?.length ?? 0) > 0));
const visibleProject = id => !!id && (!LIVE || D.projects.some(p => p.id === id) || (!!ME?.admin && !!D.proj_meta?.[id]));
const projName = (id, {always = false, plain = false} = {}) => {
  const ownP = id ? (D.projects || []).find(p => p.id === id) || (D.archived || []).find(p => p.id === id) : null;
  const meta = !ownP && id ? D.proj_meta?.[id] : null;
  if (!id || (!always && !meta && (D.projects || []).length < 2 && (!LIVE || ME?.admin))) return "";
  const t = ownP ? (ownP.title || id)
    : meta ? (meta.person ? `${meta.person} · ${meta.title || id}` : (meta.title || id))
    : id;
  return plain ? t + " " : `<span class="nw"><span class="dot" style="background:${color(id)}"></span> <span ${tip(id)}>${esc(t)}</span></span> `;
};
let AL_EXP = false;                // 总览告警超 5 条时默认折叠，点击展开/收起
// 统一主机 GPU 核心展示唯一实现（#415、#690 U3a、#789、#833、#889）：卡片模式（默认）与总览紧凑行（compact=true）共用同一显存汇总、利用率、MPS 分支、多卡逐卡微状态条、混合保活/排空留卡态与逐卡悬停文案
function hostGpuBlock(h, gs, {compact = false, isEph = false, extraOut = null} = {}) {
  if (!gs.length) {
    if (compact) {
      const specTxt = isEph && (h.spec || h.accel) ? `<b>${esc(ephemeralSpec(h))}</b>` : "无 GPU（仅 CPU）";
      return `<div class="hrow-gpu hrow-nogpu"><span class="hrow-vram sm mut">${specTxt}</span><span class="hrow-bar-col"></span><span class="hrow-util sm mut">—</span></div>`;
    }
    return `<div class="hc-nogpu sm mut">无 GPU（仅 CPU）</div>`;
  }
  const allMps = gs.every(g => g.backend === "mps");
  const hc = hostGpuCards(h, {isOtherJob, visibleProject, projLabel: p => pname(p), projColor: p => color(p), etaOf, admin: !LIVE});
  const cards = hc?.cards || [], sum = hc?.summary || {total: gs.length, busy: 0, avail: 0, ka: 0, hold: 0, mixedKa: false, hasHold: false, holds: []};
  const uInfos = gs.map(g => gpuUnacctInfo(h, g));
  const cardTips = gs.map((g, pos) => {
    const c = cards[pos], uInfo = uInfos[pos];
    const isMps = g.backend === "mps", U = utilText(gpuBusy(h, g.i), g.util);
    const stTag = c && gs.length > 1
      ? (c.hostExclLocked ? `[${c.state === "other_proj" ? c.label : "整机独占"}]` : c.state === "run" ? `[在跑:${c.label}]` : c.state === "other_proj" ? `[${c.label}]` : c.state === "hold" ? `[排空留卡:${c.holdText}]` : c.state === "ext" ? `[${c.label}]` : c.state === "ka" ? "[保活]" : "[空闲]")
      : (c?.hostExclLocked ? `[${c.state === "other_proj" ? c.label : "整机独占"}]` : c?.state === "hold" ? `[排空留卡:${c.holdText}]` : c?.ownerPaused ? "[暂停放行]" : "");
    const utip = isMps ? `（${g.name || "Apple Silicon MPS"} 统一内存，默认单卡互斥）`
      : uInfo.line ? `；${uInfo.line}` : "";
    return `GPU ${g.i}${g.name ? " " + g.name : ""}${stTag ? " " + stTag : ""}：显存 ${mb2g(g.used)}/${mb2g(g.total)} GiB（${pct(g.used, g.total)}%），${isMps ? "MPS 逻辑卡" : U.tip}${utip}`;
  });
  const vUsed = gs.reduce((a, g) => a + (g.used || 0), 0), vTot = gs.reduce((a, g) => a + (g.total || 0), 0);
  const vPct = vTot ? 100 * vUsed / vTot : 0;
  const anyExtPaused = uInfos.some(u => u.isExternal && u.paused);
  const anyUnavailPaused = uInfos.some(u => u.isUnavailable && u.paused);
  const anyUnknown = uInfos.some(u => u.isUnknown);
  const anyUnavail = uInfos.some(u => u.isUnavailable);
  let sumExtMb = 0, sumExtBarMb = 0, sumUnknownMb = 0, sumUnavailMb = 0;
  gs.forEach((g, pos) => {
    const u = uInfos[pos];
    if (u.isExternal) { sumExtMb += u.mb; sumExtBarMb += u.barMb; }
    else if (u.isUnknown) sumUnknownMb += u.barMb;
    else if (u.isUnavailable) sumUnavailMb += u.barMb;
  });
  const hU = allMps ? null : utilText(utilAvg(gs.map(g => gpuBusy(h, g.i)), gs.map(g => g.util)));
  const modelSum = gpuModelSummary(gs);
  const stateHead = [];
  if (gs.length > 1 && !allMps) stateHead.push(`${modelSum ? modelSum + " · " : ""}${gs.length} 卡（空 ${sum.avail}${sum.busy ? `，忙 ${sum.busy}` : ""}${sum.ka ? `，保活 ${sum.ka}` : ""}${sum.hold ? `，排空留卡 ${sum.hold}` : ""}${sum.hostExcl ? "，整机独占" : ""}）`);
  if (sum.holds?.length) stateHead.push(...sum.holds.map(hd => `排空留卡：${holdSummaryText(hd)}`));
  const gpuTip = [...stateHead, allMps ? `MPS 统一内存（${gs.length} 卡）` : hU.tip, ...cardTips].join("\n");
  const vSegs = !vTot ? []
    : anyExtPaused ? [{w: vPct, bg: "var(--warn)"}]
    : (sumUnknownMb > 0 || sumUnavailMb > 0) ? (() => {
      const cap = Math.max(0, vTot);
      const uMb = Math.min(cap, sumUnknownMb);
      const naMb = Math.min(Math.max(0, cap - uMb), sumUnavailMb);
      const eMb = Math.min(Math.max(0, cap - uMb - naMb), sumExtBarMb);
      const kMb = Math.max(0, Math.min(cap, vUsed) - uMb - naMb - eMb);
      const segs = [];
      if (kMb > 0) segs.push({w: 100 * kMb / cap, bg: vPct >= 90 ? "var(--bad)" : "var(--ok)"});
      if (uMb > 0) segs.push({w: 100 * uMb / cap, bg: "var(--vram-unknown)", cls: "hatch-soft"});
      if (naMb > 0) segs.push({w: 100 * naMb / cap, bg: "var(--vram-unavail)", cls: "hatch-soft"});
      if (eMb > 0) segs.push({w: 100 * eMb / cap, bg: "var(--warn)", cls: "hatch"});
      return segs;
    })()
    : [{w: vPct, bg: vPct >= 90 ? "var(--bad)" : "var(--ok)"}];
  const vbar = segBar(vSegs, {cls: compact ? "bar xs hrow-bar" : "bar xs"});
  const gstrip = (!allMps && cards.length > 1)
    ? `<span class="hc-gstrip${compact ? " hrow-gstrip" : ""}" aria-hidden="true">${cards.map(c => `<i class="hc-gdot st-${c.state}"${c.state === "run" || (c.state === "other_proj" && c.person) ? ` style="--sc:${c.bg}"` : ""}></i>`).join("")}</span>`
    : "";
  const extTag = anyExtPaused ? `<span class="badge b-warn">外部占卡</span>`
    : anyUnavailPaused ? `<span class="badge b-mute">查询失败 · 维持暂停</span>`
    : sumExtMb >= UNACCT_VRAM_MIN_MB ? `<span class="hc-ext mut nw">外${mb2g(sumExtMb)}G</span>`
    : anyUnknown ? `<span class="badge b-mute">进程不可见</span>`
    : anyUnavail ? `<span class="badge b-mute">查询失败</span>`
    : "";
  const holdTag = sum.hold > 0 ? `<span class="badge b-warn tag-sm">留卡${sum.hold > 1 ? " " + sum.hold : ""}</span>` : "";
  const mixParts = [sum.busy ? `${sum.busy}忙` : "", `${sum.ka}保活`].filter(Boolean);
  const mixTag = sum.mixedKa ? `<span class="hc-mix sm mut nw">${mixParts.join(" ")}</span>` : "";
  const vrHtml = vTot ? `${mb2g(vUsed)}<small>/${mb2g(vTot)}G</small>` : "—";
  const multiCnt = !isEph && !allMps && gs.length > 1 ? `${gs.length}卡 · 空${sum.avail}` : `${gs.length}卡`;
  if (compact) {
    const cntTxt = isEph && (h.spec || h.accel) ? esc(ephemeralSpec(h)) : allMps ? `MPS ${gs.length}卡` : multiCnt;
    const utilHtml = allMps ? `<span class="mut">统一内存</span>` : `<span class="num">${hU.big}</span>`;
    if (extraOut) {
      if (extTag) extraOut.push(extTag);
      if (holdTag) extraOut.push(holdTag);
      if (mixTag) extraOut.push(mixTag);
    }
    const inlineTags = !extraOut ? [extTag, holdTag, mixTag].filter(Boolean).join("") : "";
    const inlineExt = inlineTags ? `<span class="hrow-ext">${inlineTags}</span>` : "";
    return `<div class="hrow-gpu" ${tip(gpuTip)}><span class="hrow-vram"><span class="hrow-cnt">${cntTxt}</span><span class="num hrow-vr">${vrHtml}</span></span><span class="hrow-bar-col">${gstrip}${vbar}</span><span class="hrow-util">${utilHtml}</span>${inlineExt}</div>`;
  }
  const left = allMps
    ? `<span class="hc-gl"><b>MPS</b><span class="mut">${gs.length}卡</span><span class="hc-vr num">${vrHtml}</span></span>`
    : `<span class="hc-gl"><span class="hc-cnt">${multiCnt}</span><span class="hc-vr num">${vrHtml}</span>${extTag}${holdTag}${mixTag}</span>`;
  const right = allMps
    ? `<span class="hc-gr mut">统一内存</span>`
    : `<span class="hc-gr num"><span class="mut">利用</span> <b>${hU.big}</b></span>`;
  return `<div class="hc-gpu" ${tip(gpuTip)}><div class="hc-gt">${left}${right}</div>${gstrip}${vbar}</div>`;
}
// 主机卡与总览紧凑行共用的状态备注、运行/等待汇总、租期尾签与离线提示（唯一生成，避免双份漂移）
function hostRowCommon(h, now, st, isEph, noteCls) {
  const runN = jobsOf(h).length, waitN = (h.status?.waiting || []).length;
  const ephHo = isEph ? ephemeralHandover(h, now) : null;
  const jobSum = runN || waitN
    ? `<span class="hc-jobs">${runN ? `<b class="hc-run">${runN}运</b>` : ""}${runN && waitN ? `<span class="mut">·</span>` : ""}${waitN ? `<span class="hc-wait">${waitN}等</span>` : ""}</span>`
    : ephHo ? `<span class="hc-jobs mut" ${tip(ephHo.text)}>待交棒</span>` : "";
  const exHtml = expiryHtml(h, now), rtHtml = isEph ? ephemeralRateHtml(h) : "", rnChip = !isEph ? renewChip(h) : "";
  const metaTail = [exHtml, rtHtml, rnChip].filter(Boolean).join(" ");
  const stNote = st.detail && st.detail !== st.label && (st.code === "prep" || st.code === "draining" || st.code === "down")
    ? `<span class="sm mut ${noteCls}">${esc(st.detail)}</span>` : "";
  const opL = hostOpLabel(h);
  const offInner = h.error && opL ? `<span class="mut" ${tip(hostOpTip(h))}>${esc(opL)}，完成后自动恢复</span>`
    : h.platform_fault ? `<span class="mut">${platformFaultText(h)}</span>`
    : h.error ? `<span style="color:var(--bad)">${esc(h.error)}</span>`
    : `<span class="mut">${h.lan_off ? "不在内网，暂停采集" : "等待首次采集"}</span>`;
  return {jobSum, metaTail, stNote, offInner};
}
// 唯一主机卡组件（#690 U3a、#775）：总览主机墙（mode="wall"）、统一主机页（mode="hosts"）、独立主机页（mode="custom"）、主机页顶部（mode="page"）与「我的 Colab」（mode="colab"）共用；
// 点击区（.hc-main）与独立操作区（.hc-acts）物理分离为兄弟节点，停止实例/关机/还卡/停止 worker 绝不放入 data-drw/data-go 点击区内
function hostCard(h, opts = {}) {
  const mode = opts.mode || "wall", where = opts.where || (mode === "page" ? "host" : mode === "colab" ? "colab" : mode === "hosts" ? "hosts" : mode === "custom" ? "custom" : "home");
  const isPage = mode === "page", isCustom = mode === "custom", isHosts = mode === "hosts", now = D.generated || Date.now() / 1000;
  const c = hostCaps(h), isEph = c.source === "ephemeral", isLoc = c.home?.[0] === "local";
  const info = h.status?.info, gs = info?.gpus || [], m = info?.mem;
  const st = hostState(h, now), tagsHtml = hostTags(h, {now});
  const maintBadge = !isEph ? hostMaintBadge(h, now, {compact: !isPage, noRiskExtra: !isPage}) : "";
  const maintBanner = !isEph ? hostMaintBanner(h, now) : "";
  const sx = (isEph || isLoc) ? null : (opts.shared !== undefined ? opts.shared : sharedParts());
  const dl = diskLine(h, {shared: sx, compact: !isPage});
  const cpuTot = info ? (info.cpu_quota || info.nproc || 0) : 0, cpuThr = thrTag(h);
  const cpuSpan = info ? `<span class="hc-rv num"><b>CPU</b> ${info.cpu_used != null ? g1(info.cpu_used) : "—"}/${cpuTot ? g1(cpuTot) : "—"}${cpuThr ? ` ${cpuThr}` : ""}</span>` : "";
  const memSpan = info ? `<span class="hc-rv num"><b>内存</b> ${m ? `<span style="${m.limit && m.used / m.limit >= 0.9 ? "color:var(--bad)" : ""}">${g1(m.used)}/${g1(m.limit)}G</span>` : "—"}</span>` : "";
  const diskSpan = dl ? `<span class="hc-rv hc-disk"><b>盘</b> ${dl.html}</span>` : "";
  const {jobSum, metaTail, stNote, offInner} = hostRowCommon(h, now, st, isEph, "hc-stnote");
  let customExtra = "";
  if (isCustom && isLoc) {
    const meta = opts.meta || null;
    const linkTxt = c.link === "agent" ? "主动连 Agent" : `SSH${meta?.ssh ? ` · ${meta.ssh}${meta.port && meta.port !== 22 ? ":" + meta.port : ""}` : ""}`;
    const ownerTxt = c.tenancy === "personal" || c.tenancy === "owner_shared"
      ? `机主 ${h.owner || "本人"}${c.tenancy === "owner_shared" ? "（已共享）" : ""}`
      : "公共固定机";
    customExtra = `<div class="hc-custom-meta sm mut"><span>${esc(linkTxt)}</span><span>·</span><span>${esc(ownerTxt)}</span></div>`;
  }
  let body = "";
  if (isPage) {
    const it = (ic, html, t = "") => `<span class="it" ${t ? tip(t) : ""}>${icon(ic)}<span>${html}</span></span>`;
    const notes = [];
    if (isEph) {
      if (h.spec || h.accel) notes.push(it("cloud", `规格 <b>${esc(ephemeralSpec(h))}</b>${h.instance_id ? ` <span class="mut">实例 ${esc(h.instance_id)}</span>` : ""}${h.project ? ` · ${visibleProject(h.project) ? `<a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : esc(h.project)}` : ""} <span class="mut">（个人付费算力，不计入组内份额）</span>`));
      const up = ephemeralUptime(h, now);
      notes.push(it("clock", `${up.html}${h.started_at || info?.started ? ` <span class="mut">${ts(h.started_at || info.started)} 起</span>` : ""}`, up.tip));
      if (st.kind === "grace") notes.push(it("hourglass", `<span style="color:var(--warn);font-weight:600">${esc(st.grace.text)}</span>`, st.tip));
      else if (st.kind === "handover") notes.push(it("hourglass", `<span style="color:var(--accent);font-weight:600">${esc(st.handover.text)}</span>`, st.tip));
      else if (st.kind === "phase") notes.push(it("hourglass", `<span style="color:var(--warn);font-weight:600">当前阶段：${esc(st.detail)}（暂停 noprogress 与 ETA 推演）</span>`, st.tip));
    } else {
      const wda = workDiskAlertState(h);
      if (wda?.kind === "gate") notes.push(it("db", `<b style="color:var(--bad)">磁盘闸门已触发</b> <span class="mut">${esc(wda.dg.why || "已暂停放新任务")}</span>`));
      if (h.pool_id) notes.push(it("zap", `共有算力池 <a href="#/pool/public/${encodeURIComponent(h.pool_id)}">${esc(h.pool_label || h.pool_id)}</a> <span class="mut">${h.pool_exclusive ? "独占 · 请经池入口提交" : "开放 · 允许直投单台"}</span>`,
        h.pool_exclusive ? "这台主机归属独占共有算力池，请经算力池统一提交任务" : "这台主机归属开放共有算力池，既可经算力池提交也可直投单台"));
      const sharing = isLoc && hostSharingSummary(h, standaloneMetaOf(h.id));
      if (sharing) notes.push(it("users", sharing));
      if (h.borrow) notes.push(it("users", `${esc(borrowText(h.borrow, now, (h.status?.info?.gpus || []).length || 1))}${!h.borrow.swap && LIVE && srvById(h.id) ? ` <a href="${DH.srv(h.id)}">借用详情</a>` : ""}`
        + (BMSG?.id === h.id ? `<span class="mut">（${esc(BMSG.msg)}）</span>` : ""),
        h.borrow.swap ? "如需修改借用约定，请联系管理员调整" : ""));
      const arBlk = !(LIVE && ME && !ME.admin) ? renewAlertMeta(h).note : "";
      if (arBlk) notes.push(it("clock", `<span style="color:var(--warn)">${esc(arBlk)}</span>`));
      if (info?.started) notes.push(it("clock", `${info.os === "darwin" ? "主机" : "容器"}已运行 ${dur(now - info.started)} <span class="mut">${ts(info.started)} 启动</span>`));
      const L = h.lw;
      if (L?.risk && !h.borrow) notes.push(it("db", `${heatNum(lwHeat(L), `本地盘 labmon 之外写了 ${g1(lwOut(L))} GiB`)}，续租会清空`, lwText(L) + "\n各目录在下方「记录 · 本地盘」"));
      const deps = h.status?.local?.jobs || [], bad = deps.filter(r => !r.heal), miss = missW(h);
      if (deps.length || miss.length) notes.push(it("db", (bad.length ? `<b style="color:var(--bad)">本地依赖 ${deps.length} 格，${bad.length} 格续租后会失败</b>` : `本地依赖 ${deps.length} 格，续租后都能自愈`)
        + (miss.length ? `，<b style="color:var(--bad)">${miss.length} 格缺文件</b>` : ""),
        deps.map(r => `${r.project} ${r.job}：${r.files.length} 个文件 ${G(r.bytes)}，${healText([r])}`).join("\n") + "\n（明细在下方「记录 · 本地依赖」）"));
    }
    if (dl) notes.push(it("db", dl.html, dl.tip));
    if (notes.length || maintBanner) body = `${maintBanner}${notes.length ? `<div class="hc-notes line">${notes.join("")}</div>` : ""}`;
  } else if (info) {
    const projLine = isEph && h.project
      ? `<div class="hc-proj sm mut">项目：${visibleProject(h.project) ? `<a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : esc(h.project)}${h.spec || h.accel ? ` · ${esc(ephemeralSpec(h))}` : ""}</div>` : "";
    body = `${maintBanner}${projLine}${hostGpuBlock(h, gs)}<div class="hc-res">${cpuSpan}${memSpan}${diskSpan}</div>${customExtra}`;
  } else {
    body = `${maintBanner}<div class="hc-off-msg sm">${offInner}</div>${customExtra}`;
  }
  // 独立操作区（严格在 .hc-main 点击区之外，防误触；#1109：卡片墙/全部/独立主机页去除平铺管理与停 worker 按钮，仅留离线拉起与临时实例止损）
  const safeActs = [], dangerActs = [];
  if (isPage) {
    if (isEph) {
      const sp = ephStopPop(h, where);
      if (sp) dangerActs.push(sp);
    } else {
      const srv = !isLoc ? srvForHost(h) : null;
      const lent = h.borrow && !h.borrow.swap && LIVE && srv;
      const scm = c.platform_ops === "scm" && h.platform;
      if (scm) {
        const rb = renewBtns(h);
        if (rb) safeActs.push(rb);
        const ws = workerStartBtn(h);
        if (ws) safeActs.push(ws);
        const exItems = skipExemptionItems(srv || h);
        const canSrv = !!(srv && (!(LIVE && ME && !ME.admin) || !h.pool_id));
        const pageMenu = popMenu("host-page-more", h.id, {label: "更多", cls: "mini-btn"}, [
          ...(exItems.length ? [{group: "豁免"}, ...exItems] : []),
          canSrv ? {label: "平台与运维", ico: "server", drw: DH.srv(srv.id)} : null,
        ]);
        if (pageMenu) safeActs.push(pageMenu);
      } else if (lent) {
        const bb = borrowBtns(lent);
        if (bb) dangerActs.push(bb);
        if (canOps() && lent.state !== "down") { const gr = goRenew(lent); if (gr) safeActs.push(gr); }
        const ws = workerStartBtn(h);
        if (ws) safeActs.push(ws);
      } else if (isLoc) {
        if (canEditExt(h)) {
          if (isOwnStandalone(h)) safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.extShare(h.id))}">${icon("users")}共享给…</button>`);
          safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(h.id))}">${icon("gear")}编辑配置</button>`);
        }
        const wkItems = standaloneWkMenuItems(h), swSub = standaloneWkSubPop(h);
        if (wkItems.length) {
          if (safeActs.length) {
            safeActs.push(popMenu("host-page-more", h.id, {label: "更多", cls: "mini-btn"}, wkItems, {subPops: [swSub]}));
          } else {
            const sw = standaloneWkBtn(h);
            if (sw) (h.worker_up ? dangerActs : safeActs).push(sw);
          }
        }
      } else {
        const ws = workerStartBtn(h);
        if (ws) safeActs.push(ws);
      }
    }
  } else if (mode === "colab") {
    const sp = ephStopPop(h, where);
    if (sp) dangerActs.push(sp);
  } else {
    // 总览墙、#/hosts、#/hosts/custom：卡片仅保留紧急止损（临时实例停止）与离线拉起 worker，常规管理统一进 hostDrawer
    if (isEph) {
      const sp = ephStopPop(h, where);
      if (sp) dangerActs.push(sp);
    } else if (!h.worker_up) {
      const ws = workerStartBtn(h);
      if (ws) safeActs.push(ws);
    }
  }
  const fb = [
    isEph && EPH_STOP_MSG?.host === h.id && EPH_STOP_MSG?.where === where ? `<div class="rn-state">${esc(EPH_STOP_MSG.m)}</div>` : "",
    isEph && EPH_STOP_ERR?.host === h.id && EPH_STOP_ERR?.where === where ? `<div class="rn-err">${esc(EPH_STOP_ERR.m)}</div>` : "",
    !isEph && WSTART_MSG?.host === h.id ? `<div class="rn-state">${esc(WSTART_MSG.m)}</div>` : "",
    !isEph && WSTART_ERR?.host === h.id ? `<div class="rn-err">${esc(WSTART_ERR.m)}</div>` : "",
    isLoc && SWK_MSG?.id === h.id ? `<div class="rn-state">${esc(SWK_MSG.m)}</div>` : "",
    isLoc && SWK_ERR?.id === h.id ? `<div class="rn-err">${esc(SWK_ERR.m)}</div>` : "",
    isPage && RERR[h.id] ? `<div class="rn-err">${esc(RERR[h.id])}</div>`
      : isPage && !isEph && (c.platform_ops === "scm" || h.borrow) ? fErr() : "",
  ].filter(Boolean).join("");
  const sharing = (isCustom || isHosts) && isLoc && hostSharingSummary(h, opts.meta);
  if (sharing) safeActs.push(`<span class="sm mut">${sharing}</span>`);
  const actsHtml = (safeActs.length || dangerActs.length)
    ? `<div class="hc-acts">${safeActs.join("")}${dangerActs.length ? `<span class="hc-danger">${dangerActs.join("")}</span>` : ""}</div>` : "";
  const sel = !isPage && opts.curDrw?.k === "host" && opts.curDrw.id === h.id ? " sel" : "";
  const offCls = !info || (!h.worker_up && !h.worker_slow) ? " off" : "";
  const clickTarget = DH.host(h.id);
  const mainAttr = isPage ? "" : ` tabindex="0" role="button" data-go="${esc(clickTarget)}" aria-label="${esc(h.label || h.id)} 的详情"`;
  const pinHtml = opts.pinnable ? pinBtn("host", h.id, h.label || h.id, !!opts.pinned) : "";
  return `<article class="hc${offCls}${isPage ? " hc-page" : ""}${sel}${opts.pinned ? " pinned" : ""}" data-hid="${esc(h.id)}" data-hcard="${esc(mode)}" data-mk="hc:${esc(h.id)}">`
    + `<div class="hc-main"${mainAttr}>`
    + `<div class="hc-hd"><div class="hc-t">${pinHtml}<span class="cdot" style="background:${hostDot(h)}"></span><b class="hc-name">${esc(h.label || h.id)}</b>${hostStateBadge(h, now)}${maintBadge ? ` ${maintBadge}` : ""}${stNote}${tagsHtml ? `<span class="hc-tags">${tagsHtml}</span>` : ""}</div>`
    + `<div class="hc-meta">${jobSum}${metaTail ? `<span class="hc-lease nw">${metaTail}</span>` : ""}</div></div>`
    + `${body}</div>${actsHtml}${fb ? `<div class="hc-fb">${fb}</div>` : ""}</article>`;
}
// 总览标准模块列表与按「端形态 × 角色」独立偏好存储（#789、#790、#1121）
const HOME_MOD_IDS = ["kpi", "projects", "tasks", "hosts", "svc", "rec"];
const HOME_MOD_META = {
  kpi: {id: "kpi", name: "顶部 KPI 指标", desc: "可用算力、运行/排队、租期或配额与告警概览"},
  projects: {id: "projects", name: "项目与调度", desc: "本人项目进度、预计完成、权重与优先/暂停"},
  tasks: {id: "tasks", name: "任务与时间线", desc: "占用时间线、运行中与等待中任务列表"},
  hosts: {id: "hosts", name: "主机概况", desc: "算力池与 Colab 池水位条及主机状态列表"},
  svc: {id: "svc", name: "看板服务", desc: "宿主机 Windows + WSL 体检与维护状态", adminOnly: true, avail: () => !!D.hostcheck, note: "隐藏后有异常提醒仍自动露出提醒条"},
  rec: {id: "rec", name: "记录", desc: "最近跑完、事件与临时指令折叠卡"},
};
const HOME_PREFS_VER = 2, HOME_PINS_VER = 1;
const HOME_MOBILE_HOST_LIMIT = 4;
const isNarrowView = () => (typeof window !== "undefined" && typeof window.innerWidth === "number" ? window.innerWidth : 1200) <= 860;
const homeViewportKind = () => (isNarrowView() ? "m" : "d");
const homeScopeKey = () => LIVE && ME ? `${ME.admin ? "admin" : "user"}:${ME.name}` : "static";
const homePrefsKey = (vp = homeViewportKind()) => `homePrefs:${homeScopeKey()}:${vp}`;
const homePinsKey = () => `homePins:${homeScopeKey()}`;
let HOME_HOSTS_ALL = false;            // 窄屏主机超过 4 台时是否临时展开全部
let HOME_DRAG_VP = null;               // 自定义抽屉起拖时记录的端形态（d/m），用于跨断点防护
// 模块角色许可与数据可用性严格解耦（#1121）：抽屉、总览渲染、隐藏服务提醒条共用唯一许可门控，防止身份切普通用户后旧快照 D.hostcheck 短暂露出 svc
const homeModAllowed = (id, adm = isAdminView()) => {
  const m = HOME_MOD_META[id];
  return !!m && (!m.adminOnly || !!adm);
};
const homeModHasData = id => {
  const m = HOME_MOD_META[id];
  return !!m && (!m.avail || !!m.avail());
};
const homeCustModIds = (order, adm = isAdminView()) => order.filter(id => homeModAllowed(id, adm));
function defaultHomePrefs(vp = homeViewportKind(), adm = isAdminView()) {
  const mobile = vp === "m";
  const order = adm
    ? ["kpi", "projects", "tasks", "hosts", "svc", "rec"]
    : ["kpi", "projects", "tasks", "hosts", "rec"];
  const hidden = mobile
    ? (adm ? ["svc", "rec"] : ["hosts", "rec"])
    : ["rec"];
  return {v: HOME_PREFS_VER, order, hidden, hostMode: "compact", tlOpen: !mobile, taskListOpen: true};
}
function normHomePrefs(raw, vp = homeViewportKind()) {
  const def = defaultHomePrefs(vp), allowed = new Set(def.order);
  if (!raw || typeof raw !== "object" || (raw.v != null && raw.v !== HOME_PREFS_VER)) return def;
  const rawOrd = Array.isArray(raw.order) ? raw.order.filter(id => allowed.has(id)) : [];
  const order = [...new Set([...rawOrd, ...def.order])];
  const hidden = Array.isArray(raw.hidden)
    ? [...new Set(raw.hidden.filter(id => allowed.has(id)))]
    : [...def.hidden];
  const hostMode = raw.hostMode === "card" || raw.hostMode === "compact" ? raw.hostMode : def.hostMode;
  const tlOpen = typeof raw.tlOpen === "boolean" ? raw.tlOpen : def.tlOpen;
  const taskListOpen = typeof raw.taskListOpen === "boolean" ? raw.taskListOpen : def.taskListOpen;
  if (!tlOpen && !taskListOpen && !hidden.includes("tasks")) hidden.push("tasks");
  return {v: HOME_PREFS_VER, order, hidden, hostMode, tlOpen, taskListOpen};
}
function sameHomePrefs(a, b) {
  if (!a || !b) return false;
  if (a.hostMode !== b.hostMode || a.tlOpen !== b.tlOpen || a.taskListOpen !== b.taskListOpen) return false;
  if (a.order.length !== b.order.length || a.order.some((x, i) => x !== b.order[i])) return false;
  const ha = new Set(a.hidden), hb = new Set(b.hidden);
  return ha.size === hb.size && [...ha].every(x => hb.has(x));
}
// 清理历史 #789 临时单键（homeHostMode / homeTlOpen），#1121 升级 v2 统一重置为新默认，不再迁入覆写，2026-12-21 后可删
function clearLegacyHomePrefs() {
  if (ST.get("homeHostMode", null) !== null) ST.del("homeHostMode");
  if (ST.get("homeTlOpen", null) !== null) ST.del("homeTlOpen");
}
function homePrefs(vp = homeViewportKind()) {
  clearLegacyHomePrefs();
  const k = homePrefsKey(vp), raw = ST.get(k, null);
  if (!raw || typeof raw !== "object" || raw.v !== HOME_PREFS_VER) {
    if (raw !== null) ST.del(k);
    return defaultHomePrefs(vp);
  }
  return normHomePrefs(raw, vp);
}
function saveHomePrefs(next, vp = homeViewportKind()) {
  clearLegacyHomePrefs();
  const norm = normHomePrefs(next && typeof next === "object" ? {...next, v: HOME_PREFS_VER} : null, vp);
  ST.set(homePrefsKey(vp), norm);
  return norm;
}
function resetHomePrefs(vp = homeViewportKind()) {
  clearLegacyHomePrefs();
  ST.del(homePrefsKey(vp));
  return defaultHomePrefs(vp);
}
function setHomeTaskSub(field, on, vp = homeViewportKind()) {
  const p = homePrefs(vp), nextVal = !!on;
  const next = {...p, [field]: nextVal};
  const hid = new Set(p.hidden);
  if (nextVal) hid.delete("tasks");
  else if (!next.tlOpen && !next.taskListOpen) hid.add("tasks");
  next.hidden = [...hid];
  return saveHomePrefs(next, vp);
}
const homeHostMode = (vp = homeViewportKind()) => homePrefs(vp).hostMode;
const homeTlOpen = (vp = homeViewportKind()) => homePrefs(vp).tlOpen;
const homeTaskListOpen = (vp = homeViewportKind()) => homePrefs(vp).taskListOpen;
const setHomeHostMode = (v, vp = homeViewportKind()) => saveHomePrefs({...homePrefs(vp), hostMode: v === "card" ? "card" : "compact"}, vp);
const setHomeTlOpen = (v, vp = homeViewportKind()) => setHomeTaskSub("tlOpen", v, vp);
const setHomeTaskListOpen = (v, vp = homeViewportKind()) => setHomeTaskSub("taskListOpen", v, vp);
const isDefaultHomePrefs = (prefs, vp = homeViewportKind()) => sameHomePrefs(prefs, defaultHomePrefs(vp));
// 关注置顶（星标，不区分桌面与手机端，按账号隔离；#790）
function normHomePins(raw) {
  const cleanArr = xs => [...new Set((Array.isArray(xs) ? xs : []).filter(x => typeof x === "string" && x))];
  return {v: HOME_PINS_VER, projects: cleanArr(raw?.projects), hosts: cleanArr(raw?.hosts)};
}
const homePins = () => normHomePins(ST.get(homePinsKey(), null));
function saveHomePins(next) {
  const norm = normHomePins(next);
  if (!norm.projects.length && !norm.hosts.length) ST.del(homePinsKey());
  else ST.set(homePinsKey(), norm);
  return norm;
}
function toggleHomePin(kind, id) {
  if (!id || (kind !== "project" && kind !== "host")) return;
  const pins = homePins(), field = kind === "project" ? "projects" : "hosts";
  const cur = pins[field], i = cur.indexOf(id);
  const next = i >= 0 ? cur.filter(x => x !== id) : [...cur, id];
  saveHomePins({...pins, [field]: next});
  render("keep");
}
function sortPinnedFirst(list, pinnedIds, keyFn = x => x.id) {
  if (!pinnedIds?.length || list.length < 2) return list;
  const set = new Set(pinnedIds), hi = [], lo = [];
  for (const x of list) (set.has(keyFn(x)) ? hi : lo).push(x);
  return hi.length ? [...hi, ...lo] : list;
}
function showPinSlot(kind) {
  const pins = homePins();
  if (kind === "project") {
    const ps = D.projects || [];
    return ps.length >= 3 || pins.projects.some(id => ps.some(p => p.id === id));
  }
  const hs = D.hosts || [];
  return hs.length > 4 || pins.hosts.some(id => hs.some(h => h.id === id));
}
function pinBtn(kind, id, label, pinned) {
  if (!pinned && !showPinSlot(kind)) return "";
  const what = kind === "project" ? "项目" : "主机";
  const tipTxt = pinned ? `已置顶${what}（点击取消置顶）` : `置顶${what}到列表最前${kind === "host" ? "（手机端折叠时优先露出）" : ""}`;
  return `<button type="button" class="pin-btn${pinned ? " on" : ""}" data-hpin="${kind}" data-pin-id="${esc(id)}" aria-pressed="${pinned}" aria-label="${pinned ? "取消置顶" : "置顶"}${what} ${esc(label)}" ${tip(tipTxt)}>${icon(pinned ? "starf" : "star")}</button>`;
}
// 窄屏超 4 台主机时的优先级排序（#789、#790）：已置顶主机始终优先露出，其余按 掉线/失联 > 其他异常告警 > 快到期 > 在跑/等待 > 空闲，同级保留原顺序
function hostPriorityScore(h, now) {
  const st = hostState(h, now);
  if (!h.worker_up || h.worker_slow || h.error || h.status_error || st.code === "down") return 4;
  const rawAl = alertsOf(h);
  // 区分到期类告警（kind === "lease"）与其他异常告警，避免同时临期+异常的主机被降级到仅临期档
  if (forUser(rawAl.filter(a => a.kind !== "lease")).length > 0) return 3;
  const ex = expiryOf(h, now);
  if (leaseSoon(h.lease_end) || h.renew?.state === "ready" || ex?.soon || forUser(rawAl).length > 0) return 2;
  if (jobsOf(h).length > 0 || (h.status?.waiting || []).length > 0) return 1;
  return 0;
}
function pickMobileHosts(hosts, now, limit = HOME_MOBILE_HOST_LIMIT, pinnedSet = null) {
  const pinN = pinnedSet?.size ? hosts.filter(h => pinnedSet.has(h.id)).length : 0;
  const take = Math.max(limit, pinN);
  if (hosts.length <= take) return pinN ? sortPinnedFirst(hosts, [...pinnedSet]) : hosts;
  return hosts.map((h, i) => ({h, i, pin: pinnedSet?.has(h.id) ? 1 : 0, sc: hostPriorityScore(h, now)}))
    .sort((a, b) => b.pin - a.pin || b.sc - a.sc || a.i - b.i)
    .slice(0, take)
    .map(x => x.h);
}
// 总览默认高密度紧凑主机条（#789、#790、#833）：复用唯一 hostGpuBlock({compact:true}) 与 hostRowCommon/hostState/hostTags/diskLine/thrTag，统一 Grid 固定列槽对齐并精简冗余胶囊
function hostCompactRow(h, opts = {}) {
  const now = D.generated || Date.now() / 1000;
  const c = hostCaps(h), isEph = c.source === "ephemeral";
  const info = h.status?.info, gs = info?.gpus || [];
  const st = hostState(h, now);
  const tagOpts = {now, max: 1, compact: true};
  if (opts.inPoolGroup && (c.pool || h.pool_label)) tagOpts.exclude = ["tenancy"];
  const tagsHtml = hostTags(h, tagOpts);
  const {jobSum, metaTail, stNote, offInner} = hostRowCommon(h, now, st, isEph, "hrow-stnote");
  const gpuExtra = [];
  const gpuHtml = info
    ? hostGpuBlock(h, gs, {compact: true, isEph, extraOut: gpuExtra})
    : `<div class="hrow-gpu hrow-off-gpu"><span class="hrow-vram sm mut">—</span><span class="hrow-bar-col"></span><span class="hrow-util sm mut">—</span></div>`;
  const thrHtml = !isEph ? thrTag(h) : "";
  const ephDl = isEph ? diskLine(h, {shared: null, compact: true}) : null;
  const ephDiskHtml = ephDl ? `<span class="sm hrow-disk" ${tip(ephDl.tip)}>${ephDl.html}</span>` : "";
  const subParts = info ? [...gpuExtra, thrHtml, ephDiskHtml, stNote].filter(Boolean) : [offInner, stNote].filter(Boolean);
  const subHtml = `<div class="hrow-sub${info ? "" : " hrow-off-sub sm"}">${subParts.join("")}</div>`;
  const sel = opts.curDrw?.k === "host" && opts.curDrw.id === h.id ? " sel" : "";
  const offCls = !info || (!h.worker_up && !h.worker_slow) ? " off" : "";
  const clickTarget = DH.host(h.id);
  const pinHtml = opts.pinnable !== false ? pinBtn("host", h.id, h.label || h.id, !!opts.pinned) : "";
  return `<div class="hrow${offCls}${sel}${opts.pinned ? " pinned" : ""}" data-hid="${esc(h.id)}" data-mk="hr:${esc(h.id)}"><div class="hrow-main" tabindex="0" role="button" data-go="${esc(clickTarget)}" aria-label="${esc(h.label || h.id)} 的详情">`
    + `<div class="hrow-l">${pinHtml}<span class="cdot" style="background:${hostDot(h)}"></span><b class="hrow-name">${esc(h.label || h.id)}</b>${hostStateBadge(h, now)}${tagsHtml ? `<span class="hrow-tags">${tagsHtml}</span>` : ""}</div>`
    + gpuHtml
    + subHtml
    + `<div class="hrow-r">${jobSum}${metaTail ? `<span class="hc-lease nw">${metaTail}</span>` : ""}${icon("chevr")}</div>`
    + `</div></div>`;
}
// 共有算力池与 Colab 池一行紧凑水位条（#789、#1173，并入总览「主机概况」，点击直达 #/pool 或 #/colab）
function homePoolStrip() {
  const ps = D.pool?.pools || [];
  const cps = typeof colabPoolsList === "function" ? colabPoolsList() : [];
  if (!ps.length && !cps.length) return "";
  const poolItems = ps.map(p => {
    const q = p.queue || {}, gpus = p.gpus || 0, free = p.free_gpus || 0;
    const usedPct = gpus > 0 ? Math.max(0, Math.min(100, 100 * (gpus - free) / gpus)) : 0;
    const modeTag = p.exclusive
      ? `<span class="badge b-mute tag-sm" ${tip("独占模式：禁止向池内单台主机直投，请经算力池统一提交")}>独占</span>`
      : `<span class="badge b-ok tag-sm" ${tip("开放模式：既可经算力池提交也可直投单台")}>开放</span>`;
    const bar = gpus > 0 ? segBar([{w: usedPct, bg: usedPct >= 90 ? "var(--bad)" : "var(--accent)"}], {cls: "bar xs hp-bar"}) : "";
    const specs = Array.isArray(p.gpu_specs) ? p.gpu_specs : [];
    const specTxt = specs.length > 1 || (specs.length === 1 && specs[0].gpus > 1)
      ? specs.map(x => `${x.total}×${x.gpus}卡`).join(" + ") : "";
    const maxFree = p.max_free_gpus != null ? p.max_free_gpus : null;
    const maxFreeHtml = maxFree != null && (specs.some(x => x.gpus > 1) || maxFree > 1) ? `<span class="sm mut nw">单机最大空 <b>${maxFree}</b> 卡</span>` : "";
    const tipTxt = `${p.label}（${p.host_id}）：在线 ${p.online}/${p.total} 台，空闲 ${free}/${gpus} 张 GPU${maxFree != null ? `（单机最大空 ${maxFree} 卡）` : ""}${specTxt ? `，规格 ${specTxt}` : ""}，运行 ${p.running} / 排队 ${p.queued}，共享清单 ${q.lists || 0} 条，积压 ${q.backlog || 0} 行`;
    return `<a class="hp-item" href="#/pool/public/${encodeURIComponent(p.id)}" ${tip(tipTxt)}><b>${esc(p.label)}</b>${modeTag}${poolLoadBadge(p, D.generated, {showName: true})}<span class="num">空 <b>${free}</b>/${gpus} 卡</span>${maxFreeHtml}${bar}<span class="sm mut nw">在线 ${p.online}/${p.total}${specTxt ? ` · ${esc(specTxt)}` : ""}</span></a>`;
  });
  const hostsById = new Map((D.hosts || []).map(h => [h.id, h]));
  const colabItems = cps.map(cp => {
    const shared = typeof colabIsShared === "function" ? colabIsShared(cp) : !!cp.shared;
    const liveN = colabPoolLiveEntries(cp, hostsById).length;
    const effCap = colabEffectiveCap(cp);
    const qN = cp.waiting_total ?? cp.job_counts?.queued ?? 0;
    const balTxt = cp.balance != null ? `剩 <b>${g1(cp.balance)} CU</b>` : "未同步 CU";
    const modeTag = shared
      ? `<span class="badge b-acc tag-sm">${cp.members?.length ? `Colab ${cp.members.length}人` : "Colab 共享"}</span>`
      : `<span class="badge b-mute tag-sm">Colab</span>`;
    const attTag = cp.grab_attention
      ? `<span class="badge ${cp.grab_attention.paused_only ? "b-warn" : "b-bad"} tag-sm">${cp.grab_attention.paused_only ? "已暂停" : "需关注"}</span>`
      : "";
    const slotPct = Math.max(0, Math.min(100, 100 * liveN / effCap));
    const bar = segBar([{w: slotPct, bg: cp.grab_attention ? (cp.grab_attention.paused_only ? "var(--warn)" : "var(--bad)") : "var(--accent)"}], {cls: "bar xs hp-bar"});
    return `<a class="hp-item hp-colab" href="#/colab/${cp.is_owner ? "mine" : "shared"}/${encodeURIComponent(cp.pool_id)}">${icon("cloud")}<b>${esc(cp.label)}</b>${modeTag}${attTag}<span class="num">${balTxt}</span>${bar}<span class="sm mut nw">活跃 ${liveN}/${effCap} 张${qN ? ` · 排队 <b>${qN}</b>` : ""}</span></a>`;
  });
  const moreLink = ps.length && cps.length
    ? `<span class="hp-more-grp nw"><a class="sm hp-more" href="#/pool">算力池 →</a><span class="mut"> · </span><a class="sm hp-more" href="#/colab">Colab池 →</a></span>`
    : cps.length
    ? `<a class="sm nw hp-more" href="#/colab">Colab池详情 →</a>`
    : `<a class="sm nw hp-more" href="#/pool">算力池详情 →</a>`;
  return `<div class="hpool-strip"><span class="hp-lbl sm mut nw">${ps.length ? "算力池" : "Colab池"}${ps.length ? helpTip("pool_mode") : helpTip("colab_cu")}</span><div class="hp-items">${[...poolItems, ...colabItems].join("")}</div>${moreLink}</div>`;
}
// 总览前置「项目与调度」融合卡（#789）：合并原总览 schedCard(true) 与底部项目表，单人单项目且默认权重时自动收起份额对比条
function projectsSchedCard() {
  const now = D.generated;
  const newProjBtn = canNewProject() ? `<button type="button" class="btn mini-btn" data-drw="#/project/new">+ 新项目</button>` : "";
  const S = D.sched, schedById = new Map((S?.projects || []).map(x => [x.id, x]));
  const matchedSched = D.projects.map(p => schedById.get(p.id)).filter(Boolean);
  const hasSched = matchedSched.length > 0;
  const hid = (S?.projects?.length || 0) > matchedSched.length;
  const meta = hasSched ? schedRuleMeta(matchedSched) : null;
  // 单遍统计每个项目在各主机上的在跑、等待与推演最晚结束，避免 O(P×H×J) 重复遍历
  const runBy = new Map(), waitBy = new Map(), endBy = new Map(), prepSet = new Set();
  for (const h of D.hosts) {
    for (const j of jobsOf(h)) if (!isOtherJob(j) && j.project) runBy.set(j.project, (runBy.get(j.project) || 0) + 1);
    for (const w of h.status?.waiting || []) if (w.name && !isOtherJob(w) && w.project) waitBy.set(w.project, (waitBy.get(w.project) || 0) + 1);
    for (const l of planLanes(h)) {
      if (!l.project) continue;
      if (l.prep) prepSet.add(l.project);
      const t1 = laneEnd(l);
      if (t1 > (endBy.get(l.project) || 0)) endBy.set(l.project, t1);
    }
  }
  const showShare = sp => hasMultiProjShare(sp);
  const pins = homePins(), pinnedProjSet = new Set(pins.projects);
  const orderedProjects = sortPinnedFirst(D.projects, pins.projects);
  const rowsHtml = !orderedProjects.length
    ? `<div class="empty">看板服务里没有项目。</div>`
    : `<div class="prows">` + orderedProjects.map(p => {
      const sp = schedById.get(p.id) || null, pinned = pinnedProjSet.has(p.id);
      const runN = runBy.get(p.id) || 0, waitN = waitBy.get(p.id) || 0;
      const endTs = endBy.get(p.id) || 0, prep = prepSet.has(p.id);
      const mk = (p.markers || []).filter(x => x.ts > now).sort((a, b) => a.ts - b.ts)[0];
      const href = `#/p/${encodeURIComponent(p.id)}`;
      const badges = [
        p.alerts ? `<span class="badge b-bad">${p.alerts} 条告警</span>` : "",
        waitGoneBadge(p.wait_gone_since, !!p.alerts || !!p.no_work_since),
        sp && Math.abs(swVal(sp) - 1) > 1e-6 ? `<span class="badge b-mute num" ${tip("该项目当前调度权重（默认 ×1）")}>×${wtxt(swVal(sp))}</span>` : "",
        sp?.focus ? `<span class="badge b-ok" ${tip(flagTip("focus", sp))}>优先${sp.focus.hosts ? "（部分主机）" : ""}</span>` : "",
        sp?.paused ? `<span class="badge b-mute" ${tip(flagTip("paused", sp))}>暂停中${sp.paused.hosts ? "（部分主机）" : ""}</span>` : "",
      ].filter(Boolean).join("");
      const actHtml = p.no_work_since ? noWorkBadge(p.no_work_since)
        : (runN || waitN)
        ? `<span class="prow-act num">${runN ? `<b class="hc-run">${runN} 跑</b>` : ""}${runN && waitN ? `<span class="mut"> · </span>` : ""}${waitN ? `<span class="hc-wait">${waitN} 等</span>` : ""}</span>`
        : sp && (sp.cards || sp.queued || sp.waiting)
        ? `<span class="prow-act sm mut">${[sp.cards ? `占 ${wtxt(sp.cards)} 卡` : "", sp.queued ? `排队 ${sp.queued}` : "", sp.waiting ? `${sp.waiting} 等` : ""].filter(Boolean).join(" · ")}</span>`
        : `<span class="prow-act sm mut">空闲</span>`;
      const etaTip = p.generated ? tip(`页面数据更新于 ${ts(p.generated)}`) : "";
      const etaHtml = p.no_work_since ? ""
        : prep ? `<span class="prow-eta sm mut" ${etaTip}>${PREP_END}</span>`
        : endTs ? `<span class="prow-eta sm num" ${etaTip}>预计 ${ts(endTs)}</span>`
        : `<span class="prow-eta sm mut" ${etaTip}>—</span>`;
      const mkHtml = mk
        ? `<span class="prow-mk sm" ${tip(`下一个里程碑：${mk.label} ${ts(mk.ts)}`)}>${esc(mk.label)} ${tsMD(mk.ts)} <span class="mut">（${dur(mk.ts - now)}后）</span></span>` : "";
      const wtHtml = sp?.wait_avg != null
        ? `<span class="prow-wt sm mut nw" ${sp.wait_n ? tip(`近 1 天开始的 ${sp.wait_n} 个任务，从排到队首（单元：申请）到放行平均等的时间`) : ""}>平均等 ${dur(sp.wait_avg * 60)}</span>` : "";
      const totHtml = projTotalsHtml(p.totals || sp?.totals, {prefix: "累计 ", sep: " · ", cls: "prow-tot sm mut nw num"});
      const needShare = showShare(sp);
      const ctlHtml = sp ? schedRowControls(sp) : "";
      const shareTip = tip("本人名下多项目间的全量用量占比与应得比例（跨人份额见上方「我的竞争期份额」）");
      const shareHtml = needShare ? `<div class="prow-share" ${shareTip}><span class="sm mut nw dsk">名下份额</span>${shareBar(sp)}</div>` : "";
      const badgesHtml = badges ? `<span class="prow-badges">${badges}</span>` : "";
      const dense = !!(needShare && !p.no_work_since && (endTs || prep));
      return `<div class="prow${pinned ? " pinned" : ""}${dense ? " prow-dense" : ""}" data-pid="${esc(p.id)}" data-mk="p:${esc(p.id)}" data-go="${esc(href)}" tabindex="0">`
        + `<div class="prow-top"><div class="prow-hd">${pinBtn("project", p.id, p.title || p.id, pinned)}<span class="dot" style="background:${color(p.id)}"></span><a class="prow-title" href="${esc(href)}">${esc(p.title || p.id)}</a></div>`
        + (ctlHtml ? `<div class="prow-side">${ctlHtml}</div>` : "")
        + `</div>`
        + `<div class="prow-bot"><div class="prow-meta">${badgesHtml}${actHtml}${etaHtml}${mkHtml}${wtHtml}${totHtml}</div>${shareHtml}</div>`
        + `</div>`;
    }).join("") + `</div>`;
  const hdSub = hasSched
    ? `<span class="sm mut prow-rule">${meta.rule}${hid ? ` <a class="nw" href="#/pool">全部项目 →</a>` : ""}</span>`
    : hid ? `<span class="sm mut"><a class="nw" href="#/pool">全部项目调度 →</a></span>` : "";
  const myCompHtml = hasSched ? myPersonShareStrip(matchedSched) : "";
  return `<div class="card"><div class="chd wrap"><b>${hasSched ? "项目与调度" : "项目"}</b>${hasSched ? helpTip("sched") : ""}${hdSub}<span class="sp"></span>${newProjBtn}</div>`
    + (SMSG ? `<div class="rn-state" style="margin-bottom:6px">${esc(SMSG)}</div>` : "")
    + myCompHtml
    + rowsHtml + `</div>`;
}
// 总览「主机概况（含算力池摘要）」卡（#789）：默认紧凑条，支持一键切换紧凑/卡片，窄屏超 4 台优先露异常/快到期/在跑
function homeHostsCard(opts = {}) {
  const now = D.generated || Date.now() / 1000;
  const selfView = LIVE && ME && !ME.admin, fleetN = (D.fleet?.servers || []).length;
  const myPoolList = D.pool?.pools || [], inAnyPool = !!(ME?.pools?.length || myPoolList.length);
  const poolActiveN = myPoolList.reduce((a, p) => a + (p.total ?? p.hosts?.length ?? 0), 0);
  const poolAllReturned = inAnyPool && myPoolList.length > 0 && poolActiveN === 0;
  const endedEphs = D.ephemeral_ended || [], rawHosts = D.hosts || [];
  const pins = homePins(), pinnedHostSet = new Set(pins.hosts);
  const mainHosts = sortPinnedFirst(rawHosts, pins.hosts);
  const upN = mainHosts.filter(h => h.worker_up).length;
  const mode = opts.hostMode === "card" || opts.hostMode === "compact" ? opts.hostMode : homeHostMode();
  const sharedDk = mode === "card" ? sharedParts() : null;
  const curDrw = route().drw;
  const narrow = isNarrowView();
  const renderList = (hs, {inPoolGroup = false} = {}) => mode === "card"
    ? `<div class="hwall">${hs.map(h => hostCard(h, {mode: "wall", where: "home", shared: sharedDk, curDrw, pinnable: true, pinned: pinnedHostSet.has(h.id)})).join("")}</div>`
    : `<div class="hrows">${hs.map(h => hostCompactRow(h, {curDrw, pinnable: true, pinned: pinnedHostSet.has(h.id), inPoolGroup})).join("")}</div>`;
  let bodyHtml = "";
  if (mainHosts.length) {
    const pinnedInMain = mainHosts.filter(h => pinnedHostSet.has(h.id)).length;
    const mobileTake = Math.max(HOME_MOBILE_HOST_LIMIT, pinnedInMain);
    if (narrow && mainHosts.length > mobileTake && !HOME_HOSTS_ALL) {
      const picked = pickMobileHosts(mainHosts, now, HOME_MOBILE_HOST_LIMIT, pinnedHostSet);
      const rest = mainHosts.length - picked.length;
      bodyHtml = renderList(picked)
        + (rest > 0 ? `<div class="hmore-bar"><button type="button" class="lnk sm" data-hact="hosts-more" aria-expanded="false">展开其余 ${rest} 台主机 ▾</button><span class="sm mut">·</span><a class="sm" href="#/hosts">全部主机 →</a></div>` : "");
    } else {
      const hGroups = groupHostsByPool(mainHosts), hasPoolGrp = hGroups.some(g => g.pool), tblFold = poolFold("home");
      bodyHtml = !hasPoolGrp
        ? renderList(mainHosts)
        : hGroups.map(pg => {
          const fk = pg.pool ? pg.id : "__other__", folded = !!tblFold[fk];
          const up = pg.hosts.filter(h => h.worker_up).length;
          const gpus = pg.hosts.reduce((a, h) => a + (h.status?.info?.gpus?.length || 0), 0);
          const runs = pg.hosts.reduce((a, h) => a + jobsOf(h).length, 0);
          return `<div class="hpool" data-mk="hp:${esc(fk)}"><div class="hpool-gh${folded ? " fold" : ""}" data-fscope="home" data-pfold="tbl:${esc(fk)}" role="button" tabindex="0" aria-expanded="${!folded}">`
            + `<span class="pgh-in">${icon("chev")}<b>${esc(pg.label)}</b>`
            + `<span class="sm mut">在线 ${up}/${pg.hosts.length} 台 · ${gpus} 卡${runs ? ` · 运行 ${runs}` : ""}</span>`
            + `${folded ? `<span class="sm mut">（已折叠）</span>` : ""}</span></div>`
            + (folded ? "" : renderList(pg.hosts, {inPoolGroup: !!pg.pool})) + `</div>`;
        }).join("");
      if (narrow && mainHosts.length > mobileTake) {
        bodyHtml += `<div class="hmore-bar"><button type="button" class="lnk sm" data-hact="hosts-more" aria-expanded="true">收起为精简 ${mobileTake} 台 ▴</button><span class="sm mut">·</span><a class="sm" href="#/hosts">全部主机 →</a></div>`;
      }
    }
  } else {
    bodyHtml = `<div class="empty">${endedEphs.length
      ? "当前没有在线主机（下方是刚结束的临时实例记录）。"
      : selfView
      ? (() => {
        if (poolAllReturned) return `所属算力池当前暂无在用主机（可在<a href="#/pool">算力池</a>查看状态）${ME.write ? `，或 <button type="button" class="btn mini-btn" data-drw="#/ext/new">接入主机</button>` : ""}。`;
        const ls = [fleetN ? `<a href="#/hosts/scm">前往平台服务器</a>接入名下组员机` : "", ME.write ? `<button type="button" class="btn mini-btn" data-drw="#/ext/new">接入主机</button>` : ""].filter(Boolean);
        return `当前没有可用主机${ls.length ? "：" + ls.join("，或 ") : "。"}`;
      })()
      : "主机清单里没有在用的主机。"}</div>`;
  }
  const ephRelN = endedEphs.filter(e => e?.releasing).length;
  const ephEndOpen = endedEphs.some(e => e?.releasing || ephEndedLost(e)) || !!(ST.get("cardOpen", {}).ephEnd || (POP?.k === "eph-clean" && String(POP?.id || "").endsWith(":home")));
  const endedFold = endedEphs.length ? `<div style="border-top:1px solid var(--line);padding:8px 14px"><details class="dfold" data-fold="ephEnd"${ephEndOpen ? " open" : ""}>
    <summary class="row wrap" style="gap:8px;align-items:center"><span class="sm mut">${ephRelN === endedEphs.length ? "释卡待确认的临时实例" : "刚结束的临时实例"}（${endedEphs.length} 个${ephRelN && ephRelN < endedEphs.length ? `，含 ${ephRelN} 个释卡待确认` : ""}）</span><span class="sm mut">${ephRelN ? "释卡待确认需先核实已停止" : "关掉的开不回来，不算主机"}</span></summary>
    <div style="margin-top:8px">${ephEndedSec(endedEphs, "home", false)}</div></details></div>` : "";
  const modeSeg = mainHosts.length
    ? `<div class="seg home-hseg" role="group" aria-label="主机展示密度"><button type="button" data-hact="host-mode" data-v="compact" class="${mode === "compact" ? "on" : ""}" aria-pressed="${mode === "compact"}">紧凑</button><button type="button" data-hact="host-mode" data-v="card" class="${mode === "card" ? "on" : ""}" aria-pressed="${mode === "card"}">卡片</button></div>` : "";
  const sumTxt = mainHosts.length ? `<span class="sm mut nw">在线 ${upN}/${mainHosts.length} 台</span>` : "";
  return `<div class="card"><div class="chd wrap"><b>主机概况</b>${helpTip("home_hosts")}${sumTxt}<span class="sp"></span>${modeSeg}<a class="sm nw" href="#/hosts">全部主机 →</a></div>`
    + homePoolStrip() + bodyHtml + endedFold + `</div>`;
}
// 首页是否需要展示普通用户「开始使用」4 步进度清单（唯一判定：home() 与 poll 定时刷新 /api/me 共用，#825、#1229）
function homeOnboardState() {
  const myPoolList = D.pool?.pools || [];
  const inAnyPool = !!(ME?.pools?.length || myPoolList.length);
  const poolActiveN = myPoolList.reduce((a, p) => a + (p.total ?? p.hosts?.length ?? 0), 0);
  const poolAllReturned = inAnyPool && myPoolList.length > 0 && poolActiveN === 0;
  const mc = D.my_colab || (typeof ACC !== "undefined" && ACC.me?.colab) || ME?.colab;
  const rawColabPools = Array.isArray(D.colab_pools) && D.colab_pools.length
    ? D.colab_pools
    : ((typeof colabHasData === "function" && colabHasData(mc) && typeof colabPoolsList === "function") ? colabPoolsList() : []);
  const colabPools = typeof colabPoolIsUsable === "function"
    ? rawColabPools.filter(colabPoolIsUsable)
    : rawColabPools;
  const colabPoolN = colabPools.length;
  const colabInvN = typeof colabInvitationCount === "function" ? colabInvitationCount() : 0;
  const hasColabCompute = colabPoolN > 0;
  const noHost = !myHosts().length && !hasPoolCompute() && !hasColabCompute;      // 确实没有可用主机、共有池或 Colab 池才提（#15、#212、#224、#1229）
  const show = !!(LIVE && ME && !ME.admin && (!D.projects.length || noHost || (!myHosts().length && poolAllReturned && !hasColabCompute)));
  return {show, noHost, poolAllReturned, colabPoolN, colabInvN, hasColabCompute};
}
const showHomeOnboard = () => homeOnboardState().show;
// 首页新用户实时 4 步上手进度清单（#825、#1229）：复用 /api/me（ME）与当前快照（D），不加额外后端请求
function homeOnboardCard({noHost, poolAllReturned, colabPoolN = 0, colabInvN = 0, hasColabCompute = false, fleetN, optOutN}) {
  const M = (typeof ACC !== "undefined" && ACC.me) || ME;
  const urls = guideBoardUrls(null, {me: M});
  const prefSsh = mySshHosts(M).preferred;
  const setupPrompt = aiOnboardPrompt(urls.primary, M?.entry, {hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl, sshHost: prefSsh});
  const projPrompt = aiOnboardPrompt(urls.primary, M?.entry, {kind: "project", hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
  const step1Ok = !noHost && !(!myHosts().length && poolAllReturned && !hasColabCompute);
  const tokN = Array.isArray(M?.tokens) ? M.tokens.length : 0;
  const step2Ok = tokN > 0;
  const pushCfg = M?.push || {};
  const step3Ok = isPushConfigured(M) === true;
  const projN = Math.max((D.projects || []).length, (M?.own || []).length);
  const step4Ok = projN > 0;
  const doneN = [step1Ok, step2Ok, step3Ok, step4Ok].filter(Boolean).length;

  // 步骤 1：算力已分配（含已分共有池、目录围栏与 Colab 池/邀请摘要）
  const poolInfos = Array.isArray(M?.pool_info) && M.pool_info.length
    ? M.pool_info
    : (D.pool?.pools || []).map(p => ({host_id: p.host_id || (p.id === "pool" ? "pool" : `pool:${p.id}`), label: p.label || p.id, user_root: null}));
  let s1Desc = "";
  let s1Acts = "";
  if (step1Ok) {
    const bits = [];
    const mh = myHosts();
    if (mh.length) bits.push(`可用主机 ${mh.length} 台`);
    if (poolInfos.length) {
      bits.push("已分配共有池：" + poolInfos.map(p => {
        const nm = p.label && p.label !== p.host_id ? `${esc(p.label)}（<code>${esc(p.host_id)}</code>）` : `<code>${esc(p.host_id)}</code>`;
        return p.user_root ? `${nm}，个人目录 <code>${esc(p.user_root)}</code>` : nm;
      }).join("；"));
    }
    if (colabPoolN > 0) bits.push(`可用 Colab 池 ${colabPoolN} 个`);
    if (colabInvN > 0) bits.push(`另有 ${colabInvN} 份待接受的 Colab 池邀请`);
    s1Desc = bits.join(" · ") || "已分配可用算力。";
    const actBtns = [];
    if (mh.length || poolInfos.length) actBtns.push(`<a class="btn mini-btn" href="#/hosts">查看算力</a>`);
    if (colabPoolN > 0 || colabInvN > 0) actBtns.push(`<a class="btn mini-btn" href="#/colab">前往 Colab 池</a>`);
    s1Acts = actBtns.join(" ") || `<a class="btn mini-btn" href="#/hosts">查看算力</a>`;
  } else {
    s1Desc = colabInvN > 0
      ? `你有 ${colabInvN} 份待接受的 Colab 池邀请：前往<a href="#/colab">Colab 池</a>确认 Google 邮箱即可直接使用算力；也可请管理员${esc(ONBOARD.hosts)}。`
      : !myHosts().length && poolAllReturned
      ? `你所属的共有算力池当前暂无在用主机（池内主机均已归还或暂未上线）：可在<a href="#/pool">算力池</a>查看状态，或联系管理员补充池内主机。`
      : optOutN
      ? `你名下有 ${optOutN} 台服务器当前处于仅监控状态：可在<a href="#/hosts/scm">平台服务器</a>一键重新接入本人调度，也可请管理员分配其他主机或加入共有算力池。`
      : fleetN
      ? `你名下有 ${fleetN} 台组内服务器（当前暂未接入调度，可在<a href="#/hosts/scm">平台服务器</a>查看）：开机并空闲后会自动接入本人调度，也可请管理员分配主机或加入共有算力池。`
      : `你的账号还没有能用的主机：请管理员${esc(ONBOARD.hosts)}。`;
    s1Acts = [
      colabInvN > 0 ? `<a class="btn pri mini-btn" href="#/colab">前往 Colab 池</a>` : "",
      poolAllReturned ? `<a class="btn mini-btn" href="#/pool">查看算力池</a>` : "",
      fleetN ? `<a class="btn mini-btn" href="#/hosts/scm">前往平台服务器</a>` : "",
      M?.write ? `<button type="button" class="btn mini-btn" data-drw="#/ext/new">接入主机</button>` : "",
    ].filter(Boolean).join(" ");
  }

  // 步骤 2：命令行已登录
  const s2Desc = step2Ok
    ? `已有 ${tokN} 个有效命令行令牌，可在终端直接运行 <code>labmon</code> 命令。`
    : `在「我的 → 账号与安装」复制给 AI 的上手指令（或手动安装），并在终端运行 <code>labmon login</code> 完成登录。`;
  const s2Acts = step2Ok
    ? `<a class="btn mini-btn" href="#/me/security">查看令牌</a>`
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(setupPrompt)}">复制给 AI 开始上手</button><a class="btn mini-btn" href="#/me">不用 AI，手动安装</a>`;

  // 步骤 3：手机推送已配置
  const sessOff = step3Ok && sessModeOf(pushCfg) === "off";
  const s3Desc = step3Ok
    ? (sessOff
      ? `已配通（${esc(pushCfg.target || "推送通道")}）；下方「实验会话主动推送」仍为关闭，建议顺手开启以便接收 AI 阻塞提醒。`
      : `已配通（${esc(pushCfg.target || "推送通道")}），实验异常与阻塞会及时推送到手机。`)
    : `可选推荐：配置 Bark（iOS）或 ntfy（安卓 / 多端），实验出错或需你确认时第一时间提醒。`;
  const s3Acts = `<a class="btn ${sessOff ? "pri " : ""}mini-btn" href="#/me/push">设置手机推送</a>`;

  // 步骤 4：首个项目已登记（步骤 2 未完成时置灰提示，避免同卡出现两个同名主按钮）
  const s4Locked = !step4Ok && !step2Ok;
  const s4Desc = step4Ok
    ? `已登记 ${projN} 个项目。${ONBOARD.projectReuse}`
    : s4Locked
    ? `完成步骤 2 后，复制给 AI 的登记项目指令按论文或课题登记首个项目。${ONBOARD.projectReuse}`
    : `复制给 AI 的登记项目指令，让 AI 按论文或课题登记首个项目。${ONBOARD.projectReuse}${prefSsh ? "AI 也会按需配置连服务器的 SSH。" : ""}`;
  const s4Acts = step4Ok
    ? `<a class="btn mini-btn" href="#/p/${encodeURIComponent((D.projects[0]?.id || M?.own?.[0] || ""))}">打开项目</a>`
    : s4Locked
    ? `<span class="sm mut ob-wait">完成步骤 2 后继续</span>`
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(projPrompt)}">复制给 AI 登记项目</button><button type="button" class="btn mini-btn" data-drw="#/project/new">新建项目指引</button>`;

  const steps = [
    {n: 1, ok: step1Ok, title: "算力已分配", desc: s1Desc, acts: s1Acts},
    {n: 2, ok: step2Ok, title: "命令行已登录", desc: s2Desc, acts: s2Acts},
    {n: 3, ok: step3Ok, title: "手机推送已配置", desc: s3Desc, acts: s3Acts},
    {n: 4, ok: step4Ok, locked: s4Locked, title: "首个项目已登记", desc: s4Desc, acts: s4Acts},
  ];
  const rowsHtml = steps.map(s => `<div class="ob-step${s.ok ? " done" : ""}${s.locked ? " locked" : ""}">
    <span class="ob-mark" aria-hidden="true">${s.ok ? "✓" : s.n}</span>
    <div class="ob-body">
      <div class="ob-title"><b>${esc(s.title)}</b><span class="badge ${s.ok ? "b-ok" : "b-mute"}">${s.ok ? "已完成" : "待完成"}</span></div>
      <div class="ob-desc sm">${s.desc}</div>
    </div>
    ${s.acts ? `<div class="ob-acts row wrap">${s.acts}</div>` : ""}
  </div>`).join("");
  const neverHtml = prefSsh ? `<p class="sm mut ob-never">${esc(ONBOARD.never)}</p>` : "";
  return dSec("开始使用", `<div class="ob-list">${rowsHtml}</div>${neverHtml}`,
    `<span class="badge ${doneN === 4 ? "b-ok" : "b-mute"}">进度 ${doneN} / 4</span>`);
}
// 总览告警统一汇总（导航角标、#home-alerts、KPI「告警」卡片与抽屉共用，普通用户不混入管理员全局运维告警）
function homeKpiAlertData(selfView) {
  const al = allAlerts();
  const fal = selfView ? (D.fleet?.scope === "self" ? fleetAlerts(false, false) : []) : fleetAlerts(false, false);
  const dal = diskNotifyAlerts();
  const pal = projAlerts();
  const poolErr = selfView ? "" : (D.pool?.error || "");
  const fLbl = selfView ? "我的服务器" : "平台服务器", fHref = "#/hosts/scm";
  const items = [
    ...(poolErr ? [{cat: "pool", html: `⚠ 共有算力池配置错误：${esc(poolErr)}`}] : []),
    ...al.map(a => ({cat: "host", html: `⚠ ${esc(a)}`})),
    ...fal.map(a => ({cat: "fleet", html: `⚠ <a href="${fHref}">${fLbl}</a>：${esc(a)}`})),
    ...dal.map(a => ({cat: "disk", html: `⚠ <a href="#/disk">共享盘</a>：${esc(a)}`})),
    ...pal.map(({ps, m}) => ({cat: "proj", html: `⚠ ${ps.map(p => `<a href="#/p/${encodeURIComponent(p.id)}">${esc(p.title || p.id)}</a>`).join("、")}：${esc(m)}`})),
  ];
  return {al, fal, dal, pal, poolErr, fLbl, fHref, items, na: items.length};
}

// 普通用户本人带租期自用机唯一判定：排除池机、借用机、临时机、他人共享独立机、他人组员机与已撤权仅残留历史车道的主机
function isSelfLeaseHost(h) {
  if (!h?.lease_end || h.pool_id || h.borrow || isEphemeralHost(h)) return false;
  if (isOtherPersonalStandalone(h) || isOtherMemberAuto(h) || h.manage?.hosted) return false;
  if (isOwnStandalone(h) || isMemberHost(h)) return true;
  if (D.fleet?.scope === "self") {
    const matched = [...(D.fleet.servers || []), ...(D.fleet.mine || [])].find(s => s.id === h.id || (h.platform?.fleet_id && s.id === h.platform.fleet_id));
    if (matched) return !isPromotedSrv(matched);
  }
  return !h.standalone && Array.isArray(ME?.hosts) && ME.hosts.includes(h.id);
}

// 单条带租期主机展示模型（管理员可消费 fops 运维状态，普通用户严禁读取全局 fops）
function homeKpiLeaseRow(h, selfView) {
  const soon = leaseSoon(h.lease_end);
  const r = h.renew && typeof h.renew === "object" ? h.renew : null;
  if (selfView) {
    const badge = r?.state === "held" ? {cls: "b-warn", label: "待恢复放行"}
      : r?.state === "ready" ? {cls: "b-ok", label: "可续租"}
      : r ? {cls: "b-mute", label: "已预备续租"}
      : h.platform_kind === "other" ? {cls: soon ? "b-warn" : "b-mute", label: "外租需续租"}
      : {cls: soon ? "b-warn" : "b-mute", label: "需续租"};
    return {h, soon, autoOn: false, badge, blk: ""};
  }
  const meta = renewAlertMeta(h);
  return {h, soon: meta.soon, autoOn: meta.autoQuiet, badge: meta.badge, blk: meta.note};
}

const POOL_SHARE_MIN_MB = 4096;   // 算力池可拼卡门槛（与后端 pool.SHAREABLE_MIN_MB 同口径：4 GiB）

// 所属算力池可用性汇总（唯一实现，#1238）：总览普通用户「可用算力」KPI 卡与明细抽屉共用，零漂移。
// 全部指标唯一权威消费后端 labmon/pool.py（_pool_next_free_ts / _pool_card_free_stats / _pool_drain_stats）经 _USER_POOL_KEYS 投影的字段：
// - nextFreeTs：各池有效 next_free_ts（> now）的最小值，显式 null 严格保留未知；
// - shareableCards / maxFreeVramMb：各池在跑可拼卡张数之和与最高单卡可分配余量（含后端可控保活回收显存，门槛 ≥ 4 GiB）；
// - poolDrainTs / poolDrainPrep：各池有效推演清队参考（含他人未认领共享清单推演）的最大值与 prep 标记，仅作明细抽屉辅助参考。
function poolComputeAvailability(poolViews, now) {
  const nextCands = [];
  let shareableCards = 0, maxFreeVramMb = null, poolDrainTs = null, poolDrainPrep = false;
  const byPool = new Map();
  for (const {p, u} of poolViews || []) {
    const pNextFreeTs = poolFutureTs(u.nextFreeTs, now);
    if (pNextFreeTs != null) nextCands.push(pNextFreeTs);
    const pShareCards = typeof p?.shareable_cards === "number" && Number.isFinite(p.shareable_cards) && p.shareable_cards > 0
      ? Math.floor(p.shareable_cards) : 0;
    const rawShareMb = typeof p?.shareable_max_free_mb === "number" && Number.isFinite(p.shareable_max_free_mb) && p.shareable_max_free_mb >= POOL_SHARE_MIN_MB
      ? Math.floor(p.shareable_max_free_mb) : null;
    const pMaxFreeMb = pShareCards > 0 ? rawShareMb : null;
    const effShareCards = pMaxFreeMb != null ? pShareCards : 0;
    if (effShareCards > 0) {
      shareableCards += effShareCards;
      if (maxFreeVramMb == null || pMaxFreeMb > maxFreeVramMb) maxFreeVramMb = pMaxFreeMb;
    }
    const pDrainTs = poolFutureTs(p.drain_ts, now);
    if (pDrainTs != null && (poolDrainTs == null || pDrainTs > poolDrainTs)) poolDrainTs = pDrainTs;
    if (p?.drain_prep) poolDrainPrep = true;
    byPool.set(p.id, {nextFreeTs: pNextFreeTs, shareableCards: effShareCards, maxFreeVramMb: pMaxFreeMb});
  }
  return {
    nextFreeTs: nextCands.length ? Math.min(...nextCands) : null,
    shareableCards,
    maxFreeVramMb,
    poolDrainTs,
    poolDrainPrep,
    byPool,
  };
}

// 总览 KPI 方案 A 双视角唯一数据构造（卡片与右侧明细抽屉共用，零漂移）
function homeKpiData() {
  const selfView = !!(LIVE && ME && !ME.admin);
  const now = D.generated || Math.floor(Date.now() / 1000);
  const allHosts = D.hosts || [], pools = D.pool?.pools || [];
  const hostsUp = allHosts.filter(h => h.worker_up).length;
  const hostRows = allHosts.map(h => {
    const info = h.status?.info, gs = info?.gpus || [];
    const allMps = gs.length > 0 && gs.every(g => g.backend === "mps");
    const hc = gs.length ? hostGpuCards(h, {isOtherJob, visibleProject, projLabel: p => pname(p), projColor: p => color(p), etaOf, admin: !selfView}) : null;
    const avail = h.worker_up ? (hc?.summary?.avail ?? 0) : 0;
    const vUsed = gs.reduce((a, g) => a + (g.used || 0), 0), vTot = gs.reduce((a, g) => a + (g.total || 0), 0);
    const u = gs.length && !allMps ? utilText(utilAvg(gs.map(g => gpuBusy(h, g.i)), gs.map(g => g.util))) : null;
    return {h, gs, allMps, hc, total: gs.length, avail, vUsed, vTot, vPct: pct(vUsed, vTot), u};
  });
  const gu = hostRows.flatMap(r => r.gs.map(g => ({...g, h: r.h})));
  const gUsed = gu.reduce((a, g) => a + (g.used || 0), 0), gTot = gu.reduce((a, g) => a + (g.total || 0), 0);
  const vramPct = pct(gUsed, gTot), totalGpus = gu.length;
  const freeGpus = hostRows.reduce((a, r) => a + r.avail, 0);
  const U = utilText(utilAvg(gu.map(g => gpuBusy(g.h, g.i)), gu.map(g => g.util)));
  const poolViews = pools.map(p => {
    const u = poolUserViewData(p);
    const showAct = !!(u.hasStat && u.deservedActive != null && u.deservedAll != null && u.activeW > 0
      && Math.abs(u.deservedActive - u.deservedAll) >= 0.1 && u.deservedActive < u.totalGpus);
    return {p, u, showAct};
  });
  const poolSchedFree = poolViews.reduce((s, x) => s + x.u.schedFreeGpus, 0);
  const poolTotalGpus = poolViews.reduce((s, x) => s + x.u.totalGpus, 0);
  const poolMaxFree = poolViews.reduce((m, x) => Math.max(m, x.u.maxFree), 0);
  const poolQueued = poolViews.reduce((s, x) => s + x.u.poolQueued, 0);
  const usePoolCompute = selfView && pools.length > 0 && (poolTotalGpus > 0 || totalGpus === 0);
  const poolAvail = usePoolCompute
    ? poolComputeAvailability(poolViews, now)
    : {nextFreeTs: null, shareableCards: 0, maxFreeVramMb: null, poolDrainTs: null, poolDrainPrep: false, byPool: new Map()};
  // 全口径可用算力渠道（共有池 / 共享主机 / Colab 池 / 其他主机）：卡片副标题与明细抽屉共用，零漂移
  const rowById = new Map(hostRows.map(r => [r.h.id, r]));
  const sharedList = typeof sharedHosts === "function" ? sharedHosts() : [];
  const sharedIds = new Set(sharedList.map(h => h.id));
  const sharedRows = sharedList.map(h => rowById.get(h.id)).filter(Boolean);
  const sharedFreeGpus = sharedRows.reduce((a, r) => a + r.avail, 0);
  const sharedTotalGpus = sharedRows.reduce((a, r) => a + r.total, 0);
  const sharedUp = sharedList.filter(h => h.worker_up).length;
  const colabModel = typeof colabPageModel === "function" ? colabPageModel() : null;
  const colabEntries = (colabModel?.realPools || []).map(p => {
    const live = typeof colabPoolLiveEntries === "function" ? colabPoolLiveEntries(p, colabModel.hostsById) : [];
    const cap = typeof colabEffectiveCap === "function" ? colabEffectiveCap(p) : Math.max(1, Number(p.max_sessions || 1));
    const queued = p.waiting_total ?? p.job_counts?.queued ?? (Array.isArray(p.waiting) ? p.waiting.length : 0);
    return {p, live, liveN: live.length, cap, queued};
  });
  const colabLiveIds = new Set(colabEntries.flatMap(e => e.live.map(x => x?.id || x?.host?.id).filter(Boolean)));
  const otherHosts = allHosts.filter(h => !h.pool_id && !sharedIds.has(h.id) && !colabLiveIds.has(h.id) && !(isEphemeralHost(h) && (h.colab_pool || h.personal_pool)));
  const otherRows = otherHosts.map(h => rowById.get(h.id)).filter(Boolean);
  const otherFreeGpus = otherRows.reduce((a, r) => a + r.avail, 0);
  const otherTotalGpus = otherRows.reduce((a, r) => a + r.total, 0);
  const otherUp = otherHosts.filter(h => h.worker_up).length;
  const computeChannels = {
    sharedList, sharedRows, sharedFreeGpus, sharedTotalGpus, sharedUp,
    colabEntries, otherHosts, otherRows, otherFreeGpus, otherTotalGpus, otherUp,
  };
  const allJobs = allHosts.flatMap(h => jobsOf(h).map(j => ({...j, h})));
  const waitMeta = homeWaitingData(allHosts), allw = waitMeta.items;
  const allWaits = allw.filter(isWaitTask), allBlocked = allw.filter(isBlockedQueue);
  const myProjIds = new Set((D.projects || []).map(p => p.id));
  const jobs = selfView ? allJobs.filter(j => !isOtherJob(j)) : allJobs;
  const waits = selfView ? allWaits.filter(w => !isOtherJob(w)) : allWaits;
  const blocked = selfView ? allBlocked.filter(w => !isOtherJob(w)) : allBlocked;
  const waitTotal = selfView ? waitMeta.myWaitTotal : waitMeta.waitTotal;
  const waitOmitted = selfView ? waitMeta.myOmitted : waitMeta.omitted;
  const waitTruncUnknown = selfView ? waitMeta.myTruncUnknown : false;
  const runBy = new Map(), waitBy = new Map(), endBy = new Map(), prepSet = new Set();
  const otherWorkKey = x => {
    const p = otherPersonName(x);
    return p ? `__person__:${p}` : "__other__";
  };
  for (const j of jobs) {
    const k = isOtherJob(j) ? otherWorkKey(j) : (j.project || "__unreg__");
    runBy.set(k, (runBy.get(k) || 0) + 1);
  }
  for (const w of waits) {
    const k = isOtherJob(w) ? otherWorkKey(w) : (w.project || "__unreg__");
    waitBy.set(k, (waitBy.get(k) || 0) + 1);
  }
  let fin = null, prepAll = false;
  for (const h of allHosts) {
    for (const l of planLanes(h)) {
      if (selfView && (l.other || !l.project || !myProjIds.has(l.project))) continue;
      if (l.prep) { prepAll = true; if (l.project) prepSet.add(l.project); }
      const t1 = laneEnd(l);
      if (l.project && t1 > (endBy.get(l.project) || 0)) endBy.set(l.project, t1);
      if (!fin || t1 > fin.t1) fin = {p: l.project, t1};
    }
  }
  const last = !prepAll && fin && fin.t1 > now ? fin : null;
  const mk = (D.projects || []).flatMap(p => (p.markers || []).map(m => ({...m, p}))).filter(m => m.ts > now).sort((a, b) => a.ts - b.ts)[0];
  const seenProj = new Set();
  const projWorkRows = [];
  for (const p of D.projects || []) {
    seenProj.add(p.id);
    const rn = runBy.get(p.id) || 0, wn = waitBy.get(p.id) || 0, et = endBy.get(p.id) || 0, pr = prepSet.has(p.id);
    const pmk = (p.markers || []).filter(m => m.ts > now).sort((a, b) => a.ts - b.ts)[0];
    if (rn || wn || et || pr || pmk) projWorkRows.push({p, rn, wn, et, pr, pmk});
  }
  const extraWorkRows = selfView ? [] : [...new Set([...runBy.keys(), ...waitBy.keys()])]
    .filter(k => !seenProj.has(k))
    .map(k => {
      const p = k.startsWith("__person__:") ? k.slice("__person__:".length) : "";
      return {
        k, rn: runBy.get(k) || 0, wn: waitBy.get(k) || 0,
        lbl: p || (k === "__other__" ? "他人占用" : k === "__unreg__" ? "未归属项目" : k),
        bg: p ? personColor(p) : k.startsWith("__") ? "var(--faint)" : color(k),
      };
    });
  const allLeaseHosts = allHosts.filter(h => h.lease_end).sort((a, b) => a.lease_end - b.lease_end);
  const leaseHosts = selfView ? allLeaseHosts.filter(isSelfLeaseHost) : allLeaseHosts;
  const leaseRows = leaseHosts.map(h => homeKpiLeaseRow(h, selfView));
  const leaseSummary = {
    hosts: leaseHosts, rows: leaseRows,
    soonN: leaseRows.filter(r => r.soon).length,
    autoN: leaseRows.filter(r => r.autoOn).length,
  };
  const statPools = poolViews.filter(x => x.u.hasStat);
  const quotaSummary = {
    hasAnyStat: statPools.length > 0,
    allHaveStat: poolViews.length > 0 && statPools.length === poolViews.length,
    missingStatCount: poolViews.length - statPools.length,
    deservedAllSum: statPools.reduce((s, x) => s + (x.u.deservedAll || 0), 0),
    myGpusSum: statPools.reduce((s, x) => s + (x.u.myGpus || 0), 0),
    poolTotalGpus,
    soonSelf: selfView ? (leaseRows.find(r => r.soon)?.h || null) : null,
  };
  const alerts = homeKpiAlertData(selfView);
  const canJumpTasks = !(homeOnboardState().show && !allHosts.length && !(D.projects || []).length && !pools.length);
  const base = {
    selfView, now, allHosts, hostsUp, hostRows, gu, gUsed, gTot, vramPct, totalGpus, freeGpus, U,
    pools, poolViews, poolSchedFree, poolTotalGpus, poolMaxFree, poolQueued, usePoolCompute, poolAvail, computeChannels,
    allJobs, waitMeta, allw, jobs, waits, blocked, waitTotal, waitOmitted, waitTruncUnknown,
    fin, prepAll, last, mk, projWorkRows, extraWorkRows, canJumpTasks,
    leaseHosts, myLeaseHosts: selfView ? leaseHosts : [], leaseSummary, quotaSummary, alerts,
  };
  return {...base, cards: homeKpiBuildCards(base)};
}

const homeKpiValidIds = (kd = homeKpiData()) => new Set(kd.cards.map(c => c.id));
const canOpenKpiDrawer = id => !!id && homeKpiValidIds().has(id);

function homeKpiBuildCards(kd) {
  const {selfView, now, allHosts, hostsUp, gUsed, gTot, vramPct, totalGpus, freeGpus, U,
    pools, poolSchedFree, poolTotalGpus, poolMaxFree, poolQueued, usePoolCompute, poolAvail, computeChannels,
    jobs, blocked, waitTotal, waitTruncUnknown, prepAll, last, mk, leaseHosts, quotaSummary, alerts} = kd;
  const ch = computeChannels || {sharedList: [], sharedFreeGpus: 0, sharedTotalGpus: 0, sharedUp: 0, colabEntries: [], otherHosts: [], otherFreeGpus: 0, otherTotalGpus: 0, otherUp: 0};
  const channelParts = [];
  if (pools.length > 0) channelParts.push(poolTotalGpus > 0 ? `共有池空 ${poolSchedFree}/${poolTotalGpus} 卡` : `共有池 ${pools.length} 个`);
  if (ch.sharedList.length > 0) channelParts.push(ch.sharedTotalGpus > 0 ? `共享主机空 ${ch.sharedFreeGpus}/${ch.sharedTotalGpus} 卡` : `共享主机 ${ch.sharedUp}/${ch.sharedList.length} 台`);
  if (ch.colabEntries.length > 0) {
    const cbTxt = ch.colabEntries.length === 1 && typeof ch.colabEntries[0].p.balance === "number"
      ? `Colab 剩 ${g1(ch.colabEntries[0].p.balance)} CU`
      : `Colab ${ch.colabEntries.length} 池`;
    channelParts.push(cbTxt);
  }
  if (ch.otherHosts.length > 0 && channelParts.length > 0) {
    channelParts.push(ch.otherTotalGpus > 0 ? `其他空 ${ch.otherFreeGpus} 卡` : `其他 ${ch.otherUp}/${ch.otherHosts.length} 台`);
  }
  const hasMultiChannels = channelParts.length > 1 || (channelParts.length === 1 && ch.colabEntries.length > 0 && !usePoolCompute);
  const channelLine = channelParts.join(" · ");
  const workSub = last
    ? `预计 ${tsNear(last.t1)} 跑完（剩 ${dur(last.t1 - now)}）`
    : prepAll ? PREP_END
    : (jobs.length || waitTotal) ? ([blocked.length ? `${blocked.length} 条队列受阻` : "", waitTruncUnknown ? "部分池排队已截断" : "暂无推演完成时刻"].filter(Boolean).join(" · "))
    : waitTruncUnknown ? "部分池排队已截断" : "当前无在跑或排队";
  const workTip = [
    `${selfView ? "我的" : ""}运行 ${jobs.length} / 排队 ${waitTotal}`,
    last ? `预计全部跑完：${ts(last.t1)}（${projName(last.p, {plain: true})}剩 ${dur(last.t1 - now)}）` : "",
    mk ? `下一里程碑：${projName(mk.p.id, {plain: true})}${mk.label} ${ts(mk.ts)}` : "",
    blocked.length ? `${blocked.length} 条队列受阻` : "",
    waitTruncUnknown ? "部分算力池排队超过显示上限，未载入明细的本人排队暂无法统计" : "",
    "点击查看明细",
  ].filter(Boolean).join("\n");
  const alertSummary = (al, fal, dal, pal, poolErr, fLbl) => [
    pal.length ? `项目 ${pal.length}` : "",
    al.length ? `主机 ${al.length}` : "",
    fal.length ? `${fLbl} ${fal.length}` : "",
    dal.length ? `共享盘 ${dal.length}` : "",
    poolErr ? "算力池配置" : "",
  ].filter(Boolean).join(" · ");
  const cards = [];
  if (!selfView) {
    const compVal = totalGpus > 0 ? `空 ${freeGpus}<small> / ${totalGpus} 卡</small>`
      : allHosts.length ? `${hostsUp}<small> / ${allHosts.length} 台在线</small>`
      : ch.colabEntries.length ? `Colab ${ch.colabEntries.length}<small> 池</small>` : `0<small> 台主机</small>`;
    const compSub = hasMultiChannels
      ? esc(channelLine)
      : totalGpus > 0
        ? `显存 ${vramPct ?? "—"}% · 算力 ${U.v != null ? U.big : "—"}`
        : (allHosts.length ? `无 GPU 主机 · 在线 ${hostsUp} 台` : "暂无在用主机");
    const compTip = [
      totalGpus > 0 ? `空闲 ${freeGpus} / ${totalGpus} 张 GPU · 显存 ${mb2g(gUsed)} / ${mb2g(gTot)} GiB` : `在线主机 ${hostsUp} / ${allHosts.length} 台`,
      channelLine ? `渠道概况：${channelLine}` : "",
      U.v != null ? U.tip : "",
      "点击查看全部可用算力明细",
    ].filter(Boolean).join("\n");
    cards.push({id: "compute", title: "可用算力", valHtml: compVal, subHtml: compSub, tip: compTip});
    cards.push({id: "work", title: "运行 / 排队", valHtml: `${jobs.length}<small> 跑</small> / ${waitTotal}<small> 等</small>`, subHtml: esc(workSub), tip: workTip});
    if (leaseHosts.length) {
      const lease = leaseHosts[0];
      cards.push({
        id: "lease", title: "最早到期租期", valHtml: leaseHtml(lease.lease_end),
        subHtml: `${esc(hostShort(lease))} · ${ts(lease.lease_end)} 到期`,
        tip: `${lease.label || lease.id}：${ts(lease.lease_end)} 到期（共 ${leaseHosts.length} 台带租期主机）\n点击查看全部租期排期`,
      });
    }
    cards.push({
      id: "alerts", title: "告警与健康", valHtml: `${alerts.na}<small> 条</small>`,
      valStyle: `color:${alerts.na ? "var(--bad)" : "var(--ok)"}`,
      subHtml: alerts.na ? esc(alertSummary(alerts.al, alerts.fal, alerts.dal, alerts.pal, alerts.poolErr, alerts.fLbl)) : `${hostsUp} / ${allHosts.length} 台 worker 在线`,
      tip: alerts.na ? `当前有 ${alerts.na} 条告警\n点击查看全部告警项` : `${hostsUp} / ${allHosts.length} 台 worker 在线\n点击查看主机健康速览`,
    });
    return cards;
  }
  const uCompVal = usePoolCompute
    ? `可立跑 ${poolSchedFree}<small> 卡</small>`
    : totalGpus > 0 ? `空 ${freeGpus}<small> / ${totalGpus} 卡</small>`
    : allHosts.length ? `${hostsUp}<small> / ${allHosts.length} 台在线</small>`
    : ch.colabEntries.length ? `Colab ${ch.colabEntries.length}<small> 池</small>` : `0<small> 台主机</small>`;
  const uCompWarn = usePoolCompute
    ? (poolSchedFree === 0 && ch.sharedFreeGpus === 0 && ch.colabEntries.length === 0)
    : (totalGpus > 0 && freeGpus === 0 && ch.colabEntries.length === 0);
  const {nextFreeTs, shareableCards, maxFreeVramMb} = poolAvail;
  const shareGib = shareableCards > 0 && maxFreeVramMb != null && maxFreeVramMb >= POOL_SHARE_MIN_MB ? Math.floor(maxFreeVramMb / 1024) : 0;
  const nextShort = nextFreeTs ? `最快约 ${dur(nextFreeTs - now)}后空卡` : "";
  const shareShort = shareGib > 0 ? `${shareableCards} 卡可拼（最高剩 ${shareGib}G）` : "";
  const uCompSub = hasMultiChannels
    ? esc(channelLine)
    : usePoolCompute
      ? (poolSchedFree > 0
        ? `单机连空 ${poolMaxFree} 卡 · 全池排队 ${poolQueued}`
        : nextShort && shareShort ? `${nextShort} · ${shareShort}`
        : nextShort ? `${nextShort} · 全池排队 ${poolQueued}`
        : shareShort ? `${shareShort} · 全池排队 ${poolQueued}`
        : `全池排队 ${poolQueued}`)
      : totalGpus > 0 ? `显存 ${vramPct ?? "—"}% · 算力 ${U.v != null ? U.big : "—"}`
      : (allHosts.length ? `无 GPU 主机 · 在线 ${hostsUp} 台` : "暂无可用算力");
  const shareTipLine = shareGib > 0
    ? `可拼卡余量：${shareableCards} 卡可拼，最高剩 ${floorGibText(maxFreeVramMb)} GiB`
    : "可拼卡余量：暂无可拼";
  const uCompTip = usePoolCompute
    ? (poolSchedFree > 0
      ? [
        `所属算力池可立跑 ${poolSchedFree} / ${poolTotalGpus} 卡，单机最大连空 ${poolMaxFree} 卡，全池排队 ${poolQueued}`,
        hasMultiChannels ? `渠道概况：${channelLine}` : "",
        shareGib > 0 ? shareTipLine : "",
        "点击查看明细",
      ].filter(Boolean).join("\n")
      : [
        `所属算力池可立跑 0 / ${poolTotalGpus} 卡，全池排队 ${poolQueued}`,
        `最快预计空卡：${nextFreeTs ? `${ts(nextFreeTs)}（约 ${dur(nextFreeTs - now)}后）` : "暂无推演"}`,
        hasMultiChannels ? `渠道概况：${channelLine}` : "",
        shareTipLine,
        "点击查看明细",
      ].filter(Boolean).join("\n"))
    : [
      totalGpus > 0 ? `空闲 ${freeGpus} / ${totalGpus} 张 GPU · 显存 ${mb2g(gUsed)} / ${mb2g(gTot)} GiB` : `在线主机 ${hostsUp} / ${allHosts.length} 台`,
      channelLine ? `渠道概况：${channelLine}` : "",
      U.v != null ? U.tip : "",
      "点击查看明细",
    ].filter(Boolean).join("\n");
  cards.push({id: "compute", title: "可用算力", valHtml: uCompVal, valStyle: uCompWarn ? "color:var(--warn)" : "", subHtml: uCompSub, tip: uCompTip});
  cards.push({id: "work", title: "我的运行 / 排队", valHtml: `${jobs.length}<small> 跑</small> / ${waitTotal}<small> 等</small>`, subHtml: esc(workSub), tip: workTip});
  if (pools.length > 0) {
    const {hasAnyStat, missingStatCount, deservedAllSum, myGpusSum, soonSelf} = quotaSummary;
    const partialNote = hasAnyStat && missingStatCount > 0 ? ` · 含 ${missingStatCount} 池待刷新` : "";
    cards.push({
      id: "quota", title: "我的配额",
      valHtml: hasAnyStat ? `保底约 ${gpuNum(deservedAllSum)}<small> 卡</small>` : "—",
      subHtml: `在用 ${hasAnyStat ? gpuNum(myGpusSum) : "—"} 卡 · 池闲可用满 ${poolTotalGpus} 卡${partialNote}${soonSelf ? ` · ${esc(hostShort(soonSelf))} 临期` : ""}`,
      tip: `${hasAnyStat ? `竞争保底约 ${gpuNum(deservedAllSum)} 卡，当前在用 ${gpuNum(myGpusSum)} 卡` : "份额数据待刷新"}${missingStatCount > 0 && hasAnyStat ? `（另有 ${missingStatCount} 个池份额待刷新）` : ""}，池闲可突发用满 ${poolTotalGpus} 卡${leaseHosts.length ? `\n另有 ${leaseHosts.length} 台本人带租期主机` : ""}\n点击查看配额明细`,
    });
  } else if (leaseHosts.length > 0) {
    const lease = leaseHosts[0];
    cards.push({
      id: "quota", title: "最早到期租期", valHtml: leaseHtml(lease.lease_end),
      subHtml: `${esc(hostShort(lease))} · ${ts(lease.lease_end)} 到期`,
      tip: `${lease.label || lease.id}：${ts(lease.lease_end)} 到期（共 ${leaseHosts.length} 台本人带租期主机）\n点击查看租期排期`,
    });
  }
  cards.push({
    id: "alerts", title: "我的告警", valHtml: `${alerts.na}<small> 条</small>`,
    valStyle: `color:${alerts.na ? "var(--bad)" : "var(--ok)"}`,
    subHtml: alerts.na ? esc(alertSummary(alerts.al, alerts.fal, alerts.dal, alerts.pal, "", alerts.fLbl)) : "可用主机与项目均正常",
    tip: alerts.na ? `当前有 ${alerts.na} 条与你相关的告警\n点击查看明细` : "可用主机与项目均正常\n点击查看主机状态速览",
  });
  return cards;
}

function homeKpiCards(kd, curDrw) {
  const cls = kd.cards.length <= 3 ? "k3" : "k4";
  const openId = curDrw?.k === "kpi" ? curDrw.id : "";
  return `<div class="kpis ${cls}">` + kd.cards.map(c => {
    const on = openId === c.id;
    return `<div class="kpi kpi-go${on ? " on" : ""}" tabindex="0" role="button" data-drw="${esc(DH.kpi(c.id))}" data-hkpi="${esc(c.id)}" aria-haspopup="dialog" aria-expanded="${on ? "true" : "false"}" ${tip(c.tip)}>`
      + `<div class="k"><span class="kt">${esc(c.title)}</span><span class="kh">明细</span></div>`
      + `<div class="v"${c.valStyle ? ` style="${c.valStyle}"` : ""}>${c.valHtml}</div>`
      + `<div class="s">${c.subHtml}</div></div>`;
  }).join("") + `</div>`;
}

// 总览 KPI 右侧明细抽屉（#/kpi/<id>，复用站内唯一 drawer 框架；s 字段统一自动 esc 防 XSS）
const kpiSumGrid = (items, cls = "") => `<div class="kpi-sum${cls ? ` ${cls}` : ""}">${items.map(x => `<div class="kpi-stat"${x.tip ? ` ${tip(x.tip)}` : ""}><div class="ks-k">${esc(x.k)}</div><div class="ks-v num"${x.style ? ` style="${x.style}"` : ""}>${x.v}</div>${x.s ? `<div class="ks-s sm mut">${esc(x.s)}</div>` : ""}</div>`).join("")}</div>`;

function kpiLeaseListHtml(rows) {
  if (!rows.length) return `<div class="empty">当前没有带固定租期的主机。</div>`;
  return `<div class="kdrw-list">` + rows.map(({h, badge, blk}) => `<div class="kdrw-row link" tabindex="0" role="button" data-drw="${esc(DH.host(h.id))}">`
    + `<div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || hostShort(h))}</b><span class="badge ${badge.cls} tag-sm">${esc(badge.label)}</span></span><span class="kdrw-val num">${leaseHtml(h.lease_end)}</span></div>`
    + `<div class="kdrw-sub sm mut"><span>${ts(h.lease_end)} 到期</span>${blk ? ` · <span style="color:var(--warn)">${esc(blk)}</span>` : ""}</div></div>`).join("") + `</div>`;
}

function kpiComputeDrawer(kd) {
  const {selfView, now, allHosts, hostsUp, gUsed, gTot, vramPct, totalGpus, freeGpus, U,
    pools, poolViews, poolSchedFree, poolTotalGpus, poolMaxFree, poolQueued, usePoolCompute, poolAvail, computeChannels} = kd;
  const ch = computeChannels || {sharedList: [], sharedRows: [], sharedFreeGpus: 0, sharedTotalGpus: 0, sharedUp: 0, colabEntries: [], otherHosts: [], otherRows: [], otherFreeGpus: 0, otherTotalGpus: 0, otherUp: 0};
  const {nextFreeTs, shareableCards, maxFreeVramMb, poolDrainTs, poolDrainPrep, byPool} = poolAvail;
  const shareGib = shareableCards > 0 && maxFreeVramMb != null && maxFreeVramMb >= POOL_SHARE_MIN_MB ? Math.floor(maxFreeVramMb / 1024) : 0;
  const subParts = [];
  if (pools.length) subParts.push(`共有池可立跑 ${poolSchedFree}/${poolTotalGpus} 卡`);
  if (ch.sharedList.length) subParts.push(ch.sharedTotalGpus ? `共享主机空 ${ch.sharedFreeGpus}/${ch.sharedTotalGpus} 卡` : `共享主机 ${ch.sharedUp}/${ch.sharedList.length} 台`);
  if (ch.colabEntries.length) subParts.push(`Colab ${ch.colabEntries.length} 池`);
  if (ch.otherHosts.length) subParts.push(ch.otherTotalGpus ? `其他空 ${ch.otherFreeGpus}/${ch.otherTotalGpus} 卡` : `其他 ${ch.otherUp}/${ch.otherHosts.length} 台`);
  const sub = subParts.length
    ? subParts.join(" · ")
    : `在线 ${hostsUp}/${allHosts.length} 台${totalGpus ? ` · 共 ${totalGpus} 张 GPU` : ""}`;
  const stats = usePoolCompute
    ? [
      {k: "可立跑空卡", v: `${poolSchedFree}<small> / ${poolTotalGpus}</small>`, style: poolSchedFree === 0 ? "color:var(--warn)" : "", s: poolSchedFree > 0 ? `单机连空 ${poolMaxFree} 卡` : "当前整卡全满"},
      {
        k: "最快预计空卡",
        v: poolSchedFree > 0 ? "此刻有空" : nextFreeTs ? tsNear(nextFreeTs) : "—",
        s: poolSchedFree > 0 ? `已有 ${poolSchedFree} 卡可立跑` : nextFreeTs ? `约 ${dur(nextFreeTs - now)}后腾卡` : "暂无推演",
        tip: poolSchedFree > 0
          ? `当前所属算力池已有 ${poolSchedFree} 张整卡可直接开跑`
          : nextFreeTs
            ? `全池在线可调度忙卡中，预计最早于 ${ts(nextFreeTs)}（约 ${dur(nextFreeTs - now)}后）腾出整卡`
            : "当前忙卡缺少有效结束推演，暂无法估算最快空卡时刻",
      },
      {
        k: "可拼卡余量",
        v: shareGib > 0 ? `${shareableCards}<small> 卡</small>` : "—",
        s: shareGib > 0 ? `最高剩 ${floorGibText(maxFreeVramMb)} GiB` : "暂无可拼",
        tip: shareGib > 0
          ? `当前有 ${shareableCards} 张非独占在跑卡剩余显存 ≥ 4 GiB，最高单卡剩约 ${floorGibText(maxFreeVramMb)} GiB（不含独占卡、整机独占与留卡排空）`
          : "当前无非独占、未锁卡且剩余显存 ≥ 4 GiB 的在跑卡",
      },
      {k: "全池排队", v: `${poolQueued}<small> 个</small>`, s: `${pools.length} 个算力池`},
      {
        k: "全池推演清队参考",
        v: poolDrainTs ? tsNear(poolDrainTs) : "—",
        s: poolDrainTs ? `剩 ${dur(poolDrainTs - now)}${poolDrainPrep ? " · 另有待推演" : ""}` : poolDrainPrep ? PREP_END : "暂无队列推演",
        tip: "仅反映所属算力池已推演队列的最晚结束时刻，用作拥挤度参考，不代表需等清空才能开跑",
      },
      {k: "可见在线主机", v: `${hostsUp}<small> / ${allHosts.length}</small>`, s: totalGpus ? `显存 ${vramPct ?? "—"}%` : "无 GPU 主机"},
    ]
    : [
      {k: "空闲 GPU", v: totalGpus ? `${freeGpus}<small> / ${totalGpus}</small>` : "—", s: totalGpus ? "在线可调度卡数" : "当前无 GPU 主机"},
      {k: "总显存", v: totalGpus ? `${vramPct ?? "—"}<small>%</small>` : "—", s: totalGpus ? `${mb2g(gUsed)} / ${mb2g(gTot)} GiB` : "—"},
      {k: "平均算力", v: U.v != null ? U.big : "—", s: U.v != null ? `${U.span || "利用率"}均值` : "暂无采样"},
      {k: "在线主机", v: `${hostsUp}<small> / ${allHosts.length}</small>`, s: ch.colabEntries.length ? `另有 Colab ${ch.colabEntries.length} 池` : "worker 在线台数"},
    ];
  let body = kpiSumGrid(stats, usePoolCompute ? "k3" : "");
  if (usePoolCompute) {
    body += `<div class="kdrw-note sm mut">全池推演清队参考仅反映已推演队列最晚结束，不代表需等清空才能开跑；可拼卡余量仅计非独占、未锁卡且余量 ≥ 4 GiB 的在跑卡。</div>`;
  }
  let hasAnyGroup = false;
  if (poolViews.length) {
    hasAnyGroup = true;
    const pHtml = `<div class="kdrw-list">` + poolViews.map(({p, u}) => {
      const modeTag = p.exclusive ? `<span class="badge b-mute tag-sm">独占</span>` : `<span class="badge b-ok tag-sm">开放</span>`;
      const busyTag = !u.totalGpus ? `<span class="badge b-mute tag-sm">离线</span>`
        : u.schedFreeGpus > 0 ? `<span class="badge b-ok tag-sm">有空卡</span>`
        : `<span class="badge b-warn tag-sm">满载</span>`;
      const right = selfView
        ? `可立跑 <b>${u.schedFreeGpus}</b>/${u.totalGpus} 卡`
        : `空 <b>${u.freeGpus}</b>/${u.totalGpus} 卡${u.schedFreeGpus < u.freeGpus ? `（可调度 ${u.schedFreeGpus}）` : ""}`;
      const pa = byPool.get(p.id);
      const pShareGib = pa?.shareableCards > 0 && pa?.maxFreeVramMb != null && pa.maxFreeVramMb >= POOL_SHARE_MIN_MB ? Math.floor(pa.maxFreeVramMb / 1024) : 0;
      const pLead = !u.totalGpus ? "当前无在线 GPU"
        : u.schedFreeGpus > 0 ? `单机连空 ${u.maxFree} 卡`
        : [
          pa?.nextFreeTs ? `最快约 ${dur(pa.nextFreeTs - now)}后空卡` : "",
          pShareGib > 0 ? `${pa.shareableCards} 卡可拼（最高剩 ${pShareGib}G）` : "",
        ].filter(Boolean).join(" · ") || "当前满载";
      const pSub = selfView
        ? [pLead, u.hasStat ? `我的在用 ${gpuNum(u.myGpus)} 卡` : "", `全池排队 ${u.poolQueued}`].filter(Boolean)
        : [`在线 ${p.online}/${p.total} 台`, `单机连空 ${u.maxFree} 卡`, `排队 ${u.poolQueued}`];
      const targetId = p.host_id || p.id;
      return `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><b>${esc(p.label || p.id)}</b>${busyTag}${modeTag}</span><span class="kdrw-val num">${right}</span></div>`
        + `<div class="kdrw-sub sm mut">${esc(pSub.join(" · "))}</div>`
        + `<div class="kdrw-acts">${copyIdCode(targetId)}<a class="btn mini-btn" href="#/pool">查看池 →</a></div></div>`;
    }).join("") + `</div>`;
    body += dSec("共有池", pHtml);
  }
  if (ch.sharedRows.length) {
    hasAnyGroup = true;
    const shHtml = `<div class="kdrw-list">` + ch.sharedRows.map(r => {
      const h = r.h;
      const qN = (h.status?.waiting || []).length;
      const busyTag = !h.worker_up ? `<span class="badge b-bad tag-sm">离线</span>`
        : !r.total ? `<span class="badge b-ok tag-sm">在线</span>`
        : r.avail > 0 ? `<span class="badge b-ok tag-sm">有空卡</span>`
        : `<span class="badge b-warn tag-sm">满载</span>`;
      const vbar = r.total ? segBar([{w: r.vPct || 0, bg: (r.vPct || 0) >= 90 ? "var(--bad)" : "var(--ok)"}], {cls: "bar xs kdrw-bar"}) : "";
      const right = r.total ? `空 <b>${r.avail}</b>/${r.total} 卡` : (h.worker_up ? "仅 CPU" : "离线");
      const meta = [
        r.total ? `显存 ${mb2g(r.vUsed)}/${mb2g(r.vTot)} GiB（${r.vPct ?? 0}%）` : (h.worker_up ? "在线（无 GPU）" : wkDownWord(h)),
        qN ? `排队 ${qN}` : "无排队",
      ].filter(Boolean).join(" · ");
      return `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || hostShort(h))}</b>${busyTag}</span><span class="kdrw-val num">${right}</span></div>`
        + (vbar ? `<div class="kdrw-meter">${vbar}</div>` : "")
        + `<div class="kdrw-sub sm mut">${esc(meta)}</div>`
        + `<div class="kdrw-acts">${copyIdCode(h.id)}<button type="button" class="btn mini-btn" data-drw="${esc(DH.host(h.id))}">主机详情 →</button></div></div>`;
    }).join("") + `</div>`;
    body += dSec("共享主机", shHtml);
  }
  if (ch.colabEntries.length) {
    hasAnyGroup = true;
    const cbHtml = `<div class="kdrw-list">` + ch.colabEntries.map(({p, liveN, cap, queued}) => {
      const online = !!p.provider_online || liveN > 0;
      const dotBg = online ? "var(--ok)" : "var(--warn)";
      const roleTag = p.is_owner ? `<span class="badge b-mute tag-sm">我的池</span>` : `<span class="badge b-acc tag-sm">共享池</span>`;
      const stTag = liveN > 0 ? `<span class="badge b-ok tag-sm">活跃 ${liveN}/${cap}</span>`
        : p.provider_online ? `<span class="badge b-ok tag-sm">待命</span>`
        : `<span class="badge b-warn tag-sm">供给离线</span>`;
      const right = typeof p.balance === "number" ? `剩 <b>${g1(p.balance)}</b> CU` : `<span class="mut">未同步 CU</span>`;
      const metaParts = [
        `活跃 ${liveN}/${cap} 张`,
        queued ? `排队 ${queued}` : "无排队",
        p.rate != null && p.rate > 0 && !p.sync_stale ? `${g1(p.rate)} CU/h` : "",
      ].filter(Boolean);
      const cbHref = p.is_owner ? "#/colab/mine" : "#/colab/shared";
      return `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${dotBg}"></span><b>${esc(p.label || p.pool_id)}</b>${stTag}${roleTag}</span><span class="kdrw-val num">${right}</span></div>`
        + `<div class="kdrw-sub sm mut">${esc(metaParts.join(" · "))}</div>`
        + `<div class="kdrw-acts">${copyIdCode(p.pool_id)}<a class="btn mini-btn" href="${cbHref}">前往 Colab池 →</a></div></div>`;
    }).join("") + `</div>`;
    body += dSec("Colab 池", cbHtml);
  }
  if (ch.otherRows.length) {
    hasAnyGroup = true;
    const otherHtml = `<div class="kdrw-list">` + ch.otherRows.map(r => {
      const h = r.h;
      const vbar = r.total ? segBar([{w: r.vPct || 0, bg: (r.vPct || 0) >= 90 ? "var(--bad)" : "var(--ok)"}], {cls: "bar xs kdrw-bar"}) : "";
      const right = r.total ? `空 <b>${r.avail}</b>/${r.total} 卡` : (h.worker_up ? "仅 CPU" : "离线");
      const meta = r.total
        ? `显存 ${mb2g(r.vUsed)}/${mb2g(r.vTot)} GiB（${r.vPct ?? 0}%）${r.allMps ? " · MPS 统一内存" : r.u?.v != null ? ` · 算力 ${r.u.big}` : ""}`
        : (h.worker_up ? "在线（无 GPU）" : wkDownWord(h));
      return `<div class="kdrw-row">`
        + `<div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || hostShort(h))}</b></span><span class="kdrw-val num">${right}</span></div>`
        + (vbar ? `<div class="kdrw-meter">${vbar}</div>` : "")
        + `<div class="kdrw-sub sm mut">${esc(meta)}</div>`
        + `<div class="kdrw-acts">${copyIdCode(h.id)}<button type="button" class="btn mini-btn" data-drw="${esc(DH.host(h.id))}">主机详情 →</button></div></div>`;
    }).join("") + `</div>`;
    body += dSec("其他可用主机", otherHtml);
  }
  if (!hasAnyGroup) {
    body += `<div class="empty">${selfView ? "当前没有可用的算力池或主机。" : "主机清单里没有在用的主机或算力池。"}</div>`;
  }
  const footBtns = [
    pools.length || ch.sharedList.length ? `<a class="btn mini-btn" href="#/pool">算力池 →</a>` : "",
    ch.colabEntries.length ? `<a class="btn mini-btn" href="#/colab">Colab池 →</a>` : "",
    `<a class="btn pri mini-btn" href="#/hosts">主机页 →</a>`,
  ].filter(Boolean).join("");
  return dHead(`<span class="hico">${icon("zap")}</span>`, "可用算力", sub, "", helpTip(usePoolCompute ? "pool_mode" : "home_hosts"))
    + `<div class="db">${body}</div>`
    + `<div class="dft kdrw-ft"><span class="sm mut">点击 ID 可复制，或进入对应页面查看</span><div class="kdrw-ft-acts">${footBtns}</div></div>`;
}

function kpiWorkDrawer(kd) {
  const {selfView, now, jobs, waits, blocked, waitTotal, waitOmitted, waitTruncUnknown,
    prepAll, last, mk, projWorkRows, extraWorkRows, canJumpTasks} = kd;
  const waitSub = [
    waitOmitted ? `明细显示前 ${waits.length} 条` : (waitTruncUnknown ? "部分池排队已截断" : ""),
    blocked.length ? `${blocked.length} 条受阻` : "",
  ].filter(Boolean).join(" · ");
  const stats = [
    {k: selfView ? "我的在跑" : "在跑任务", v: `${jobs.length}<small> 个</small>`},
    {k: selfView ? "我的排队" : "排队等待", v: `${waitTotal}<small> 个</small>`, s: waitSub},
    {k: "预计全部跑完", v: last ? ts(last.t1) : "—", s: last ? `剩 ${dur(last.t1 - now)}` : prepAll ? PREP_END : "暂无排队推演"},
  ];
  if (mk) stats.push({k: "下一里程碑", v: esc(mk.label), s: `${projName(mk.p.id, {plain: true})}${tsMD(mk.ts)}（${dur(mk.ts - now)}后）`});
  const projRows = projWorkRows.map(({p, rn, wn, et, pr, pmk}) => {
    const etaTxt = pr ? PREP_END : et > now ? `预计 ${ts(et)}（剩 ${dur(et - now)}）` : "";
    const mkTxt = pmk ? `里程碑：${pmk.label} ${tsMD(pmk.ts)}（${dur(pmk.ts - now)}后）` : "";
    return `<div class="kdrw-row"><div class="kdrw-top"><a class="kdrw-nm" href="#/p/${encodeURIComponent(p.id)}"><span class="dot" style="background:${color(p.id)}"></span><b>${esc(p.title || p.id)}</b></a>`
      + `<span class="kdrw-val num">${rn ? `<b class="hc-run">${rn} 跑</b>` : ""}${rn && wn ? " · " : ""}${wn ? `<span class="hc-wait">${wn} 等</span>` : ""}${!rn && !wn ? `<span class="mut">空闲</span>` : ""}</span></div>`
      + (etaTxt || mkTxt ? `<div class="kdrw-sub sm mut">${esc([etaTxt, mkTxt].filter(Boolean).join(" · "))}</div>` : "") + `</div>`;
  });
  for (const {k, rn, wn, lbl, bg} of extraWorkRows) {
    const dotBg = bg || (k.startsWith("__") ? "var(--faint)" : color(k));
    projRows.push(`<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><span class="dot" style="background:${dotBg}"></span><b>${esc(lbl)}</b></span>`
      + `<span class="kdrw-val num">${rn ? `<b>${rn} 跑</b>` : ""}${rn && wn ? " · " : ""}${wn ? `${wn} 等` : ""}</span></div></div>`);
  }
  const omitNote = waitOmitted > 0 && selfView
    ? `<div class="sm mut" style="padding:6px 4px 2px">另有 ${waitOmitted} 条本人池排队在队列靠后位置未载入明细，可在<a href="#/pool">算力池</a>查看。</div>` : "";
  const projListBody = projRows.length
    ? `<div class="kdrw-list">${projRows.join("")}</div>${omitNote}`
    : (omitNote || `<div class="empty">当前没有正在运行或排队的任务。</div>`);
  let body = kpiSumGrid(stats) + dSec(selfView ? "我的项目明细" : "各项目在跑与排队", projListBody);
  if (blocked.length) {
    const blkRows = blocked.map(b => `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><b>${esc(b.project || "队列")}</b> <span class="sm mut">${esc((b.queue || "").replace(/^jobs\//, ""))}</span></span>`
      + (b.h ? `<span class="sm mut nw">${esc(hostShort(b.h))}</span>` : "") + `</div><div class="kdrw-sub sm" style="color:var(--warn)">${esc(b.why || "队列受阻")}</div></div>`).join("");
    body += dSec("队列受阻", `<div class="kdrw-list">${blkRows}</div>`, `<span class="badge b-warn tag-sm">${blocked.length}</span>`);
  }
  const title = selfView ? "我的运行 / 排队" : "运行 / 排队";
  const foot = canJumpTasks
    ? `<div class="dft kdrw-ft"><span class="sm mut">点项目名可进项目页查看时间线</span><div class="kdrw-ft-acts"><button type="button" class="btn pri mini-btn" data-hjump="hmod-tasks">定位任务区 →</button></div></div>`
    : `<div class="dft kdrw-ft"><span class="sm mut">接入主机与项目后将在总览显示任务区</span></div>`;
  return dHead(`<span class="hico">${icon("list")}</span>`, title, `在跑 ${jobs.length} · 排队 ${waitTotal}`, "", helpTip("home_tl"))
    + `<div class="db">${body}</div>` + foot;
}

function kpiLeaseDrawer(kd) {
  const {hosts, rows, soonN, autoN} = kd.leaseSummary;
  const stats = [
    {k: "带租期主机", v: `${hosts.length}<small> 台</small>`},
    {k: "24h 内临期", v: `${soonN}<small> 台</small>`, style: soonN ? "color:var(--warn)" : ""},
    {k: "自动续租", v: `${autoN}<small> 台</small>`},
  ];
  const body = kpiSumGrid(stats) + dSec("全部到期排期（按剩余时间升序）", kpiLeaseListHtml(rows));
  const canScm = typeof hasScmTab === "function" ? hasScmTab() : !!D.fleet;
  const footBtn = canScm ? `<a class="btn pri mini-btn" href="#/hosts/scm">前往平台服务器 →</a>` : `<a class="btn pri mini-btn" href="#/hosts">前往主机页 →</a>`;
  return dHead(`<span class="hico">${icon("clock")}</span>`, "最早到期租期", hosts.length ? `共 ${hosts.length} 台带租期主机` : "当前无带租期主机", "", helpTip("scm_renew"))
    + `<div class="db">${body}</div>`
    + `<div class="dft kdrw-ft"><span class="sm mut">点任意主机行查看续租与详情</span><div class="kdrw-ft-acts">${footBtn}</div></div>`;
}

function kpiQuotaDrawer(kd) {
  const {pools, poolViews, leaseSummary, quotaSummary} = kd;
  const {hasAnyStat, missingStatCount, myGpusSum, deservedAllSum, poolTotalGpus} = quotaSummary;
  let body = "";
  if (pools.length) {
    body += kpiSumGrid([
      {k: "我的在用", v: hasAnyStat ? `${gpuNum(myGpusSum)}<small> 卡</small>` : "—", s: hasAnyStat && missingStatCount > 0 ? `另有 ${missingStatCount} 池待刷新` : ""},
      {k: "竞争保底合计", v: hasAnyStat ? `约 ${gpuNum(deservedAllSum)}<small> 卡</small>` : "—", s: !hasAnyStat ? "份额数据待刷新" : ""},
      {k: "池闲突发上限", v: `${poolTotalGpus}<small> 卡</small>`, s: "独用不记人层竞争账"},
    ]);
    const rows = poolViews.map(({p, u, showAct}) => {
      const wTag = u.hasStat && Math.abs(u.myWeight - 1) > 1e-6 ? `<span class="badge b-ok tag-sm num">×${wtxt(u.myWeight)}</span>` : "";
      const cTag = u.contended ? `<span class="badge b-warn tag-sm">竞争期</span>` : `<span class="badge b-mute tag-sm">空闲突发</span>`;
      const lines = u.hasStat
        ? `占卡 ${gpuNum(u.myGpus)} 卡 · 排队 ${u.myQueued} 个 · 竞争保底约 ${gpuNum(u.deservedAll)} 卡${showAct ? ` · 活跃保底约 ${gpuNum(u.deservedActive)} 卡` : ""} · 突发上限 ${u.totalGpus} 卡`
        : `份额数据待刷新 · 池总 ${u.totalGpus} 卡`;
      return `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><b>${esc(p.label || p.id)}</b>${wTag}${cTag}</span><span class="kdrw-val num">可立跑 <b>${u.schedFreeGpus}</b> 卡</span></div>`
        + `<div class="kdrw-sub sm mut">${esc(lines)}</div></div>`;
    }).join("");
    body += dSec("所属算力池配额明细", `<div class="kdrw-list">${rows}</div>`);
  }
  if (leaseSummary.rows.length) {
    body += dSec("本人带租期服务器排期", kpiLeaseListHtml(leaseSummary.rows));
  }
  if (!body) body = `<div class="card"><div class="empty">当前未加入共有算力池，也没有带固定租期的自用服务器。</div></div>`;
  const title = pools.length ? (leaseSummary.rows.length ? "我的配额与租期" : "我的配额") : "最早到期租期";
  const sub = pools.length ? `所属 ${pools.length} 个算力池${leaseSummary.rows.length ? ` · ${leaseSummary.rows.length} 台带租期自用机` : ""}` : `共 ${leaseSummary.rows.length} 台本人带租期主机`;
  const footBtns = [
    pools.length ? `<a class="btn pri mini-btn" href="#/pool">前往算力池 →</a>` : `<a class="btn pri mini-btn" href="#/hosts">前往主机页 →</a>`,
    leaseSummary.rows.length && D.fleet?.scope === "self" ? `<a class="btn mini-btn" href="#/hosts/scm">前往我的服务器 →</a>` : "",
  ].filter(Boolean).join("");
  return dHead(`<span class="hico">${icon("sliders")}</span>`, title, sub, "", helpTip(pools.length ? "pool_weight" : "ext_lease"))
    + `<div class="db">${body}</div>`
    + `<div class="dft kdrw-ft"><span class="sm mut">${pools.length ? "池闲时可突破保底用满空闲卡" : "点任意主机行查看续租与详情"}</span><div class="kdrw-ft-acts">${footBtns}</div></div>`;
}

function kpiAlertsDrawer(kd) {
  const {selfView, now, allHosts, hostsUp, alerts} = kd;
  const downN = allHosts.length - hostsUp;
  const stats = [
    {k: selfView ? "我的告警" : "当前告警", v: `${alerts.na}<small> 条</small>`, style: `color:${alerts.na ? "var(--bad)" : "var(--ok)"}`},
    {k: "worker 在线", v: `${hostsUp}<small> / ${allHosts.length}</small>`, style: downN ? "color:var(--warn)" : ""},
  ];
  let body = kpiSumGrid(stats);
  if (alerts.na) {
    const alRows = alerts.items.map(it => `<div class="kdrw-row kdrw-al">${it.html}</div>`).join("");
    body += dSec("全部告警", `<div class="kdrw-list">${alRows}</div>`, `<span class="badge b-bad tag-sm">${alerts.na}</span>`);
  }
  const hostRowsHtml = !allHosts.length
    ? `<div class="empty">${selfView ? "当前没有可用主机。" : "主机清单里没有在用的主机。"}</div>`
    : `<div class="kdrw-list">` + allHosts.map(h => {
      const allRunN = jobsOf(h).length;
      const rN = selfView ? jobsOf(h).filter(j => !isOtherJob(j)).length : allRunN;
      const rawW = (h.status?.waiting || []).filter(w => isWaitTask(w) && !(h.pool_id && w.shared));
      const wN = selfView ? rawW.filter(w => !isOtherJob(w)).length : rawW.length;
      const st = hostState(h, now);
      const rightTxt = rN || wN ? `${rN} 跑 / ${wN} 等`
        : !h.worker_up ? wkDownWord(h)
        : (selfView && (allRunN > 0 || st.code !== "idle")) ? "本人无任务"
        : "空闲";
      return `<div class="kdrw-row link" tabindex="0" role="button" data-drw="${esc(DH.host(h.id))}">`
        + `<div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || hostShort(h))}</b>${hostStateBadge(h, now)}</span>`
        + `<span class="sm mut num">${esc(rightTxt)}</span></div></div>`;
    }).join("") + `</div>`;
  body += dSec(alerts.na ? "主机状态速览" : "各主机 worker 在线状态", hostRowsHtml);
  const footBtns = [
    (!selfView && D.fleet) || alerts.fal.length ? `<a class="btn mini-btn" href="#/hosts/scm">前往${esc(alerts.fLbl)} →</a>` : "",
    `<a class="btn pri mini-btn" href="#/hosts">前往主机页 →</a>`,
  ].filter(Boolean).join("");
  return dHead(`<span class="hico">${icon("bell")}</span>`, selfView ? "我的告警" : "告警与健康", alerts.na ? `共 ${alerts.na} 条待关注` : "全部正常")
    + `<div class="db">${body}</div>`
    + `<div class="dft kdrw-ft"><span class="sm mut">点主机行查看详细告警与日志</span><div class="kdrw-ft-acts">${footBtns}</div></div>`;
}

function homeKpiDrawer(id) {
  const kd = homeKpiData();
  if (!kd.cards.some(c => c.id === id)) return "";
  if (id === "compute") return kpiComputeDrawer(kd);
  if (id === "work") return kpiWorkDrawer(kd);
  if (id === "lease") return kpiLeaseDrawer(kd);
  if (id === "quota") return kpiQuotaDrawer(kd);
  if (id === "alerts") return kpiAlertsDrawer(kd);
  return "";
}

function homeReportNotice(selfView) {
  if (!LIVE || selfView) return "";
  const {pending} = reportsSummary();
  if (!pending) return "";
  return `<div class="home-rpt-note" id="home-report-notice" role="status">${icon("flag")}<span class="hrn-txt">有 <b>${pending}</b> 份待处理问题报告</span><a class="hrn-go" href="#/log?view=report&pending=1">去查看 →</a></div>`;
}

// 普通用户未接个人独立主机时的轻量引导条（唯一实现，#1259）：复用 storage.js isOwnStandalone、account.js aiOnboardPrompt 与 .push-rec-bar 样式；
// 仅已登录且有写权限、名下 0 台个人独立主机的普通用户可见（管理员、只读账号、离线快照、已有任意个人本机、点击「暂不提醒」或总览新手首屏态均静默）
const PERSONAL_HINT_MEM = new Set();
const personalHostHintKey = () => `personalHostHintDismissed:${String(ME?.name || "").toLowerCase()}`;
const hasOwnPersonalHost = () => (D.hosts || []).some(isOwnStandalone);
function personalHostHintDismissed() {
  const k = personalHostHintKey();
  return PERSONAL_HINT_MEM.has(k) || !!ST.get(k, false);
}
function dismissPersonalHostHint() {
  const k = personalHostHintKey();
  PERSONAL_HINT_MEM.add(k);
  ST.set(k, 1);
}
function personalHostHintBanner(scene = "home", {checkOnboard = false} = {}) {
  if (!LIVE || !ME || ME.admin || !canAddHost()) return "";
  if (hasOwnPersonalHost() || personalHostHintDismissed()) return "";
  if (checkOnboard && showHomeOnboard()) return "";
  const M = (typeof ACC !== "undefined" && ACC.me) || ME;
  const urls = guideBoardUrls(null, {me: M});
  const prompt = aiOnboardPrompt(urls.primary, M?.entry, {
    kind: "host",
    scene: "personal",
    hasCa: urls.hasCa,
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
  });
  return `<div class="push-rec-bar personal-host-hint" role="status" data-personal-host-hint="${esc(scene)}">`
    + `<div class="push-rec-body">`
    + `<span class="push-rec-title">把个人电脑也接进 labmon</span>`
    + `<span class="push-rec-reason">Mac / 独显 PC / 台式机都可接：数据预处理、出图、轻评测与小模型实验可直接分流到本机，不用全挤在算力池排队。</span>`
    + ` <a class="lnk nw" href="#/ext/new" data-drw="#/ext/new">+ 接入主机</a>`
    + `</div>`
    + `<div class="push-rec-acts">`
    + `<button type="button" class="btn pri mini-btn" data-copy="${esc(prompt)}" data-personal-hint-copy="${esc(scene)}">复制给 AI 自动接入本机</button>`
    + `<button type="button" class="btn mini-btn" data-personal-hint-dismiss="${esc(scene)}">暂不提醒</button>`
    + `</div></div>`;
}

// 总览主页「新手上手清单」状态与渲染（#1479）：仅登录浏览器会话且未展示 4 步「开始使用」大卡时出现；
// 复用全站唯一 isPushConfigured / pushRecommendDismissed / dismissPushRecommend，未配推送仅允许 24 小时暂隐。
const HOME_CHECKLIST_TTL_MS = 24 * 3600 * 1000;
function homeChecklistState() {
  const hidden = {show: false, pushOk: false, tokOk: false, projOk: false, validTokN: 0, projN: 0, doneN: 0, scene: "", ttlMs: 0, dismissLabel: "", pushTarget: ""};
  if (!LIVE || !ME || !ME.account || homeOnboardState().show) return hidden;
  const M = (typeof ACC !== "undefined" && ACC.me) || ME;
  const pushOk = isPushConfigured(M) === true;
  const nowS = Date.now() / 1000;
  const validToks = (Array.isArray(M?.tokens) ? M.tokens : []).filter(tk => tk && (tk.until == null || Number(tk.until) > nowS));
  const tokOk = validToks.length > 0;
  const projN = M.admin ? (D.projects || []).length : Math.max((D.projects || []).length, Array.isArray(M.own) ? M.own.length : 0);
  const projOk = projN > 0;
  const doneN = [pushOk, tokOk, projOk].filter(Boolean).length;
  if (doneN === 3) return {...hidden, pushOk, tokOk, projOk, validTokN: validToks.length, projN, doneN};
  const scene = pushOk ? "home_onboard_done" : "home_onboard_push";
  const ttlMs = pushOk ? 0 : HOME_CHECKLIST_TTL_MS;
  const dismissLabel = pushOk ? "完成收起" : "今天先收起";
  return {
    show: !pushRecommendDismissed(scene, ttlMs),
    pushOk, tokOk, projOk,
    validTokN: validToks.length, projN, doneN,
    scene, ttlMs, dismissLabel,
    pushTarget: String(M?.push?.target || ""),
  };
}
function homeChecklistCard() {
  const st = homeChecklistState();
  if (!st.show) return "";
  const pctDone = Math.round((st.doneN / 3) * 100);
  const rows = [
    {
      ok: st.pushOk,
      pri: !st.pushOk,
      title: "配置手机推送",
      badge: !st.pushOk ? `<span class="badge b-bad ob-ck-req">推荐必配</span>` : "",
      desc: st.pushOk
        ? `已配置（${esc(st.pushTarget || "手机推送")}）`
        : "实验跑完、任务报错、租期/磁盘告急或会话断开时第一时间提醒",
      act: st.pushOk ? "" : `<a class="btn pri mini-btn nw" href="#/me/push">去配置推送 →</a>`,
    },
    {
      ok: st.tokOk,
      pri: false,
      title: "配置命令行凭证",
      badge: "",
      desc: st.tokOk
        ? `已有 ${st.validTokN} 个有效令牌`
        : "生成令牌或运行 labmon login，接入 CLI 与实验会话",
      act: st.tokOk ? "" : `<a class="btn mini-btn nw" href="#/me/tokens">去生成令牌 →</a>`,
    },
    {
      ok: st.projOk,
      pri: false,
      title: "接入首个实验项目",
      badge: "",
      desc: st.projOk
        ? `已接入 ${st.projN} 个项目`
        : (canNewProject() ? "登记首个课题项目，统一排队、看进度与收告警" : "由管理员登记首个项目后在此查看"),
      act: st.projOk ? "" : (canNewProject() ? `<button type="button" class="btn mini-btn nw" data-drw="#/project/new">新建项目 →</button>` : `<span class="sm mut nw">由管理员登记</span>`),
    },
  ];
  const rowsHtml = rows.map(r => `<div class="ob-ck-row${r.ok ? " done" : ""}${r.pri ? " is-pri" : ""}">`
    + `<span class="ob-ck-ico" aria-hidden="true">${r.ok ? "✓" : ""}</span>`
    + `<div class="ob-ck-body"><div class="ob-ck-title"><b>${esc(r.title)}</b>${r.badge}</div><div class="ob-ck-desc sm">${r.desc}</div></div>`
    + (r.act ? `<div class="ob-ck-act">${r.act}</div>` : "")
    + `</div>`).join("");
  const ttlAttr = st.ttlMs > 0 ? ` data-push-rec-ttl="${st.ttlMs}"` : "";
  return `<section class="card ob-ck${st.pushOk ? " all-push" : ""}" role="region" aria-label="新手上手清单" data-push-rec="${esc(st.scene)}" data-home-checklist>`
    + `<div class="ob-ck-hd">`
    + `<b class="ob-ck-t">新手上手清单</b>`
    + `<span class="ob-ck-cnt num sm">${st.doneN} / 3</span>`
    + `<div class="ob-ck-bar" role="progressbar" aria-valuenow="${st.doneN}" aria-valuemin="0" aria-valuemax="3" aria-label="已完成 ${st.doneN} / 3 项"><span class="ob-ck-fill" style="width:${pctDone}%"></span></div>`
    + `<button type="button" class="ob-ck-dismiss" data-push-rec-dismiss="${esc(st.scene)}"${ttlAttr}>${esc(st.dismissLabel)}</button>`
    + `</div>`
    + `<div class="ob-ck-list">${rowsHtml}</div>`
    + `</section>`;
}

function home(opts = {}) {
  const {show: showOb, noHost, poolAllReturned, colabPoolN, colabInvN, hasColabCompute} = homeOnboardState();
  const fleetSrvs = D.fleet?.servers || [], fleetN = fleetSrvs.length;
  const optOutN = fleetSrvs.filter(s => s.manage?.opt_out).length;
  const intro = showOb ? homeOnboardCard({noHost, poolAllReturned, colabPoolN, colabInvN, hasColabCompute, fleetN, optOutN}) : "";
  const kd = homeKpiData();
  const {allJobs, allw, waitMeta, alerts} = kd;
  let alertsHtml = "";
  if (alerts.na) {
    const items = alerts.items.map(x => x.html);
    const rows = items.map((html, i) => `<div class="al-it${i >= 5 ? " al-more" : i >= 3 ? " al-dsk" : ""}">${html}</div>`).join("");
    let toggle = "";
    if (items.length > 3) {
      const mobOnly = items.length <= 5 ? " mob-only" : "";
      const lbl = AL_EXP ? "收起告警 ▴"
        : items.length > 5 ? `<span class="dsk">展开其余 ${items.length - 5} 条告警 ▾</span><span class="mob">展开其余 ${items.length - 3} 条告警 ▾</span>`
        : `展开其余 ${items.length - 3} 条告警 ▾`;
      toggle = `<div class="al-tgl${mobOnly}"><button class="lnk sm" type="button" data-alexp aria-expanded="${AL_EXP}">${lbl}</button></div>`;
    }
    alertsHtml = `<div class="alerts${AL_EXP ? " al-open" : ""}" id="home-alerts">${rows}${toggle}</div>`;
  }
  const fleetOnly = (kd.selfView && D.fleet?.scope !== "self" ? [] : (D.fleet?.servers || [])).filter(x => !hostForSrv(x)?.platform_fault);
  const baseSafetyHtml = alertsHtml + platformFaultNotes([...D.hosts, ...fleetOnly]) + homeReportNotice(kd.selfView);
  if (intro && !D.hosts.length && !D.projects.length && !(D.pool?.pools?.length)) return baseSafetyHtml + intro;
  const prefs = homePrefs();
  const effHostMode = opts.hostMode === "card" || opts.hostMode === "compact" ? opts.hostMode : prefs.hostMode;
  const effTlOpen = opts.tlOpen != null ? !!opts.tlOpen : prefs.tlOpen;
  const effTaskListOpen = opts.taskListOpen != null ? !!opts.taskListOpen : prefs.taskListOpen;
  const srcOrder = Array.isArray(opts.order) && opts.order.length ? opts.order : prefs.order;
  const order = [...new Set([...srcOrder.filter(id => homeModAllowed(id)), ...prefs.order.filter(id => homeModAllowed(id))])];
  const hidden = new Set(Array.isArray(opts.hidden) ? opts.hidden.filter(id => homeModAllowed(id)) : prefs.hidden);
  const kpiHtml = homeKpiCards(kd, route().drw);
  const renderRec = () => {
    const d = [...D.hosts.flatMap(h => (h.done || []).map(r => ({...r, h}))),      // 刚结束临时实例上跑完的也算，主机列写规格（#677）
      ...(D.ephemeral_ended || []).flatMap(e => (e.done || []).map(r => ({...r, h: e, hostText: `${ephemeralSpec(e)}（${e.releasing ? "释卡待确认" : "已关闭"}）`})))]
      .sort((a, b) => b.t1 - a.t1).slice(0, 10);
    const ovr = D.hosts.flatMap(h => (h.status?.overrides || []).map(o => ({...o, h})))       // 项目级的（global）每台都有一份，只列一次
      .filter((o, i, a) => !o.global || a.findIndex(x => x.global && x.kind === o.kind && x.target === o.target) === i);
    return recCard("home", [
      {id: "done", name: "最近跑完", note: d.length ? `${ts(d[0].t1)} ${esc(d[0].name || "")}` : "无", body: () => doneTable(d, true)},
      {id: "events", name: "事件", note: recNote({}, 20), body: () => recSlice({}, 20)},
      {id: "ovr", name: "临时指令", note: ovr.length ? `${ovr.length} 条` : "无", body: () => ovrTable(ovr, true)}]);
  };
  const renderMod = {
    kpi: () => kpiHtml,
    projects: () => projectsSchedCard(),
    tasks: () => tasksCard(D.hosts, allJobs, allw, true, {tlOpen: effTlOpen, taskListOpen: effTaskListOpen, waitMeta}),
    hosts: () => homeHostsCard({hostMode: effHostMode}),
    svc: () => svcCard(),
    rec: () => renderRec(),
  };
  const activeOrder = order.filter(id => !hidden.has(id));
  const svcAlertHtml = homeModAllowed("svc") && hidden.has("svc") ? svcHiddenAlertBar() : "";
  const safetyHtml = baseSafetyHtml + svcAlertHtml;
  const personalHintHtml = !showOb ? personalHostHintBanner("home", {checkOnboard: true}) : "";
  const topSlotHtml = safetyHtml + personalHintHtml;
  const checklistHtml = !showOb ? homeChecklistCard() : "";
  const alertsAfterKpi = activeOrder[0] === "kpi";
  let s = intro + checklistHtml + (topSlotHtml && !alertsAfterKpi ? topSlotHtml : "");
  let shownMods = 0;
  for (const id of activeOrder) {
    const body = renderMod[id]();
    if (!body) continue;
    shownMods++;
    s += `<section class="home-mod" id="hmod-${id}" data-hmod="${id}">${body}</section>`;
    if (id === "kpi" && topSlotHtml && alertsAfterKpi) s += topSlotHtml;
  }
  if (!shownMods) {
    s += `<div class="card home-all-hidden"><div class="empty">当前端已隐藏全部总览模块。<div class="row wrap" style="justify-content:center;gap:8px;margin-top:8px"><button type="button" class="btn pri mini-btn" data-drw="${esc(DH.homeCustom())}">自定义总览</button><button type="button" class="btn mini-btn" data-hact="reset-prefs">恢复本端默认</button></div></div></div>`;
  }
  return s;
}

// 看板服务异常提醒唯一判定（#790）：svcCard 与 svc 被隐藏时自动露出的提醒条共用同一口径
function svcAlertState(V = D.hostcheck, now = D.generated) {
  if (!V || !V.t) return null;
  const warns = Object.values(V.warn || {}).filter(Boolean);
  const errs = Object.entries(V.err || {}).map(([k, e]) => ({k, e, msg: `读不了${k === "win" ? " Windows" : " WSL"}：${e}`}));
  const old = !!(V.tick && now - V.t > 5 * V.tick);
  const inMaint = !!(V.maint && V.maint > now);
  return {warns, errs, old, inMaint, hasAlert: warns.length > 0 || errs.length > 0 || old};
}
function svcHiddenAlertBar() {
  if (!homeModAllowed("svc")) return "";
  const V = D.hostcheck, st = svcAlertState(V, D.generated);
  if (!st || !st.hasAlert) return "";
  const parts = [
    ...st.warns.map(m => esc(m)),
    ...st.errs.map(x => esc(x.msg)),
    ...(st.old ? [`体检停在 ${tsNear(V.t)}`] : []),
  ];
  return `<div class="alerts svc-hidden-bar" id="home-svc-alert" role="alert"><div class="al-it svc-hb-row"><span class="svc-hb-msg">⚠ <b>看板服务提醒</b>：${parts.join("；")}</span><button type="button" class="btn mini-btn" data-hact="svc-show">显示看板服务</button></div></div>`;
}
// 总览页轻量自定义抽屉（#/home/custom，#790、#1121）：模块显隐、排序与内嵌子选项（tasks 时间线/列表开关、hosts 紧凑/卡片切换）、关注置顶管理与恢复本端默认
function homeCustomDrawer() {
  const vp = homeViewportKind();
  const prefs = homePrefs(vp), hid = new Set(prefs.hidden);
  const isDef = isDefaultHomePrefs(prefs, vp);
  const pins = homePins();
  const lockedRow = `<div class="hcust-lock">${icon("lock")}<div class="hcust-info"><b>告警与系统横幅</b><span class="sm mut">固定置顶 · 不可隐藏</span></div></div>`;
  const visMods = homeCustModIds(prefs.order);
  const n = visMods.length;
  const showHostModeSub = isAdminView() || (D.hosts || []).length > 0;
  const modRows = visMods.map((id, i) => {
    const m = HOME_MOD_META[id], on = !hid.has(id), hasData = homeModHasData(id);
    const note = !hasData ? `<span class="badge b-mute tag-sm">当前无数据</span>`
      : m.note ? `<span class="sm mut hcust-note">${esc(m.note)}</span>` : "";
    let subHtml = "";
    if (id === "tasks" && on) {
      subHtml = `<div class="hcust-sub" role="group" aria-label="任务与时间线显示项">`
        + `<label class="hcust-sub-sw"><span>占用时间线</span><span class="sw sw-sm"><input type="checkbox" data-hcm="tl" ${prefs.tlOpen ? "checked" : ""} aria-label="显示占用时间线"><i></i></span></label>`
        + `<label class="hcust-sub-sw"><span>任务列表</span><span class="sw sw-sm"><input type="checkbox" data-hcm="task-list" ${prefs.taskListOpen ? "checked" : ""} aria-label="显示任务列表"><i></i></span></label>`
        + `</div>`;
    } else if (id === "hosts" && on && showHostModeSub) {
      subHtml = `<div class="hcust-sub hcust-sub-seg"><span class="sm mut">展示模式</span>`
        + `<div class="seg" role="group" aria-label="主机概况展示模式"><button type="button" data-hcm="host-mode" data-v="compact" class="${prefs.hostMode === "compact" ? "on" : ""}" aria-pressed="${prefs.hostMode === "compact"}">紧凑</button><button type="button" data-hcm="host-mode" data-v="card" class="${prefs.hostMode === "card" ? "on" : ""}" aria-pressed="${prefs.hostMode === "card"}">卡片</button></div>`
        + `</div>`;
    }
    return `<div class="hcust-row${on ? "" : " off"}" data-hmod-row="${id}" data-hvp="${vp}" data-mk="hcm:${id}">`
      + `<div class="hcust-row-hd">`
      + `<span class="gp-hd hcust-hd" data-hsort ${tip("按住拖动调顺序")} aria-hidden="true">⋮⋮</span>`
      + `<div class="hcust-info"><div class="hcust-nm"><b>${esc(m.name)}</b>${note}</div><span class="sm mut">${esc(m.desc)}</span></div>`
      + `<span class="hcust-ud"><button type="button" class="ib" data-hcm="up" data-id="${id}" ${i === 0 ? "disabled" : ""} aria-label="上移 ${esc(m.name)}" ${tip("上移")}>↑</button>`
      + `<button type="button" class="ib" data-hcm="down" data-id="${id}" ${i === n - 1 ? "disabled" : ""} aria-label="下移 ${esc(m.name)}" ${tip("下移")}>↓</button></span>`
      + `<label class="sw" ${tip(on ? "隐藏此模块" : "显示此模块")}><input type="checkbox" data-hcm="vis" data-id="${id}" ${on ? "checked" : ""} aria-label="显示${esc(m.name)}"><i></i></label>`
      + `</div>${subHtml}</div>`;
  }).join("");
  const visProjById = new Map((D.projects || []).map(p => [p.id, p]));
  const visHostById = new Map((D.hosts || []).map(h => [h.id, h]));
  const pinChips = [
    ...pins.projects.filter(id => visProjById.has(id)).map(id => {
      const p = visProjById.get(id);
      return `<span class="hcust-chip" data-mk="pin:p:${esc(id)}">${icon("starf")}<span>项目：${esc(p.title || id)}</span><button type="button" class="hcust-x" data-hcm="unpin" data-kind="project" data-id="${esc(id)}" aria-label="取消置顶项目 ${esc(p.title || id)}">${icon("x")}</button></span>`;
    }),
    ...pins.hosts.filter(id => visHostById.has(id)).map(id => {
      const h = visHostById.get(id);
      return `<span class="hcust-chip" data-mk="pin:h:${esc(id)}">${icon("starf")}<span>主机：${esc(h.label || id)}</span><button type="button" class="hcust-x" data-hcm="unpin" data-kind="host" data-id="${esc(id)}" aria-label="取消置顶主机 ${esc(h.label || id)}">${icon("x")}</button></span>`;
    }),
  ];
  const pinsSection = pinChips.length ? dSec("关注置顶",
    `<div class="hcust-chips">${pinChips.join("")}</div>`,
    `<button type="button" class="lnk sm" data-hcm="clear-pins">清空置顶</button>`) : "";
  return dHead(`<span class="hico hcust-ico">${icon("sliders")}</span>`, "自定义总览", "")
    + `<div class="db hcust-body">`
    + dSec("模块显隐与顺序", `${lockedRow}<div class="hcust-list" data-hvp="${vp}">${modRows}</div>`, `${helpTip("home_custom")}<span class="sm mut">拖拽 ⋮⋮ 或点 ↑↓ 调序</span>`)
    + pinsSection
    + `</div>`
    + `<div class="dft hcust-ft"><span class="sm mut">PC 与手机端布局独立保存</span><div class="hcust-ft-acts">`
    + `<button type="button" class="btn mini-btn" data-hcm="reset" ${isDef ? "disabled" : ""}>恢复本端默认</button>`
    + `<button type="button" class="btn pri mini-btn" data-dclose>完成</button></div></div>`;
}
function homeCustomAct(act, d = {}) {
  const vp = homeViewportKind(), p = homePrefs(vp);
  if (act === "host-mode") {
    const v = d.v === "card" ? "card" : "compact";
    if (p.hostMode === v) return;
    saveHomePrefs({...p, hostMode: v}, vp);
    return render("keep");
  }
  if (act === "tl" || act === "task-list") {
    setHomeTaskSub(act === "tl" ? "tlOpen" : "taskListOpen", !!d.on, vp);
    return render("keep");
  }
  if (act === "vis" && homeModAllowed(d.id)) {
    const hid = new Set(p.hidden);
    if (d.on) hid.delete(d.id); else hid.add(d.id);
    const next = {...p, hidden: [...hid]};
    if (d.id === "tasks" && d.on && !next.tlOpen && !next.taskListOpen) {
      const def = defaultHomePrefs(vp);
      next.tlOpen = def.tlOpen;
      next.taskListOpen = def.taskListOpen || !def.tlOpen;
    }
    saveHomePrefs(next, vp);
    return render("keep");
  }
  if ((act === "up" || act === "down") && homeModAllowed(d.id)) {
    const vis = homeCustModIds(p.order), vi = vis.indexOf(d.id), vj = vi + (act === "up" ? -1 : 1);
    if (vi >= 0 && vj >= 0 && vj < vis.length) {
      const ord = [...p.order], i = ord.indexOf(vis[vi]), j = ord.indexOf(vis[vj]);
      [ord[i], ord[j]] = [ord[j], ord[i]];
      saveHomePrefs({...p, order: ord}, vp);
      return render("keep");
    }
    return;
  }
  if (act === "reset") {
    resetHomePrefs(vp);
    return render("keep");
  }
  if (act === "unpin" && d.kind && d.id) return toggleHomePin(d.kind, d.id);
  if (act === "clear-pins") {
    saveHomePins({projects: [], hosts: []});
    return render("keep");
  }
}
document.addEventListener("pointerdown", e => {
  if (e.target?.closest?.(".hcust-hd[data-hsort]")) HOME_DRAG_VP = homeViewportKind();
}, true);
sortBind({handle: ".hcust-hd[data-hsort]", row: ".hcust-row[data-hmod-row]", cover: ".dft", drop(row, from, to) {
  const startVp = HOME_DRAG_VP || row?.dataset?.hvp || row?.parentElement?.dataset?.hvp || null;
  HOME_DRAG_VP = null;
  const vp = homeViewportKind();
  if (startVp && startVp !== vp) return render("keep");
  if (from !== to) {
    const p = homePrefs(vp), vis = homeCustModIds(p.order);
    if (from >= 0 && from < vis.length && to >= 0 && to < vis.length) {
      const ord = [...p.order], movedId = vis[from], targetId = vis[to];
      const fromIdx = ord.indexOf(movedId);
      ord.splice(fromIdx, 1);
      const toIdx = ord.indexOf(targetId);
      ord.splice(from < to ? toIdx + 1 : toIdx, 0, movedId);
      saveHomePrefs({...p, order: ord}, vp);
    }
  }
  if (from !== to || PENDING) render("keep");
}});

// 看板服务小卡（#166）：看板服务跑在 WSL 里时，体检所在的 Windows 机与 WSL（快照的 hostcheck，hostcheck.view）；不是 WSL 时没有这张卡。
// 一格一项，提醒成立（V.warn 的 key）的那格染色，下面逐条列提醒原文（与推到手机的同一句）；门槛取 V.lim，不另写一份；计划维护中（V.maint，#165）格子上面一行说明
function svcCard() {
  if (!homeModAllowed("svc")) return "";
  const V = D.hostcheck;
  if (!V) return "";
  const now = D.generated, L = V.lim || {}, W = V.warn || {}, nw = Object.keys(W).length;
  const dot = c => `<span class="cdot" style="background:var(--${c})"></span>`;
  const tile = (k, v, sub, keys, tp, cls = "") => {
    const hit = keys.some(x => W[x]);
    return `<div class="svc-t${hit ? " hit" : ""}${cls ? " " + cls : ""}" ${tp ? tip(tp) : ""}><div class="k">${dot(hit ? "warn" : cls === "off" ? "faint" : "ok")}${k}</div>`
      + `<div class="v">${v}</div><div class="s">${sub || "&nbsp;"}</div></div>`;
  };
  const gib = mb => mb == null ? "—" : `${mb2g(mb)}<small>GiB</small>`;
  if (!V.t) return `<div class="card"><div class="chd"><b>看板服务</b><span class="sm mut">还没体检过（看板服务起来后几分钟内有）</span></div></div>`;
  const u = V.updates || {}, ul = u.list, sec = (ul || []).filter(x => x.sec).length, au = V.au, tn = V.tunnel || {}, wm = V.win_mem || {}, sm = V.wsl_mem || {};
  const src = u.src === "task" ? "计划任务" : "离线搜索";
  const pause = V.pause_until && V.pause_until > now ? V.pause_until : null;
  const tiles = [
    tile("开机", V.boot ? dur(now - V.boot) : "—", V.boot ? `${ts(V.boot)} 起` : "", ["uptime"], `开机超过 ${L.uptime_d} 天提醒装更新、重启一次`),
    tile("待重启", V.reboot_risk ? "高风险" : V.reboot ? "要重启" : V.boot ? "不用" : "—", V.reboot ? `等了 ${dur(now - V.reboot)}` : V.reboot_risk ? "可能自动重启" : "没有挂着的", ["reboot", "reboot_risk"], `装完更新等重启超过 ${dur(L.reboot_s)} 提醒；自动安装或暂停临期时立即提醒`),
    tile("待装更新", ul == null ? "—" : ul.length ? `${ul.length}<small>个</small>` : "无", u.err && ul == null ? "读不了" : ul && ul.length ? (sec ? `安全更新 ${sec} 个` : "没有安全更新") : u.at ? `${src} ${tsNear(u.at)}` : "",
      ["updates"], [`${src}${u.at ? ` ${ts(u.at)}` : ""}；安全更新挂了 ${dur(L.sec_s)}、其余挂了 ${dur(L.any_s)} 以上标出（只在这里显示，不推送）`, ...(ul || []).map(x => `${x.sec ? "[安全] " : ""}${x.title}${x.since ? `（已挂 ${dur(now - x.since)}）` : ""}`),
        u.err ? `这次没读出：${u.err}` : ""].filter(Boolean).join("\n")),
    tile("更新方式", au ? (au.manual ? "手动装" : "自动装") : "—", pause ? `暂停到 ${tsMD(pause)}` : au ? esc(au.text) : "", ["pause", "pause_expired"],
      [au ? `${au.text}${au.manual ? "" : "：会自动装更新并在夜里重启，建议改为通知后手动装"}` : "", pause ? `暂停更新到 ${ts(pause)}，${dur(L.pause_s)} 内到期提醒` : ""].filter(Boolean).join("\n"), au && !au.manual ? "cau subhit" : "subhit"),
    tile("Windows 内存", gib(wm.free), wm.total ? `可用 · 共 ${mb2g(wm.total)} GiB` : "", ["win_mem"], `可用低于 ${mb2g(L.win_free_mb)} GiB 持续 ${dur(L.low_s)} 提醒`),
    tile("WSL 内存", gib(sm.avail), sm.total ? `可用 · 上限 ${mb2g(sm.total)} GiB${V.oom?.n ? ` · OOM ${V.oom.n} 次` : ""}` : "", ["wsl_mem", "oom"],
      `可用低于上限的 ${Math.round(L.wsl_frac * 100)}% 持续 ${dur(L.low_s)} 提醒；近 ${dur(L.oom_s)} 有 OOM kill 也提醒` + (V.oom?.last ? `\n最近一次 OOM kill：${ts(V.oom.last)}` : "")),
    tile("服务进程", V.rss == null ? "—" : V.rss < 1024 ? `${Math.round(V.rss)}<small>MiB</small>` : gib(V.rss), "labmon serve 常驻内存", ["rss"], `超过 ${mb2g(L.rss_mb)} GiB 像在泄漏，提醒`),
    tile("隧道", {active: "在连", down: "断开", none: "没装", unknown: "—"}[tn.state] || "—",
      tn.state === "down" && tn.since ? `已断 ${dur(now - tn.since)}` : tn.state === "none" ? "公网入口还没装" : tn.state === "active" ? "到公网入口" : "",
      ["tunnel"], `${tn.unit || ""}：到公网入口的反向隧道，断了超过 ${dur(L.tunnel_s)} 提醒`, tn.state === "none" ? "off" : "")];
  const how = `每 ${dur(V.tick)}看一次所在的 Windows 机与 WSL，待装更新每 ${dur(V.upd_every)}查一次。格子染色表示提醒成立；`
    + `成立的推到手机（待装更新只在卡上显示、不推），只在白天 ${V.day[0]}–${V.day[1]} 点推、每件事一天一次。悬停各格看门槛。`;
  const st = svcAlertState(V, now), old = st.old, inMaint = st.inMaint;
  const errs = st.errs.map(x => `<div class="mut">${esc(x.msg)}</div>`);
  const expand = st.hasAlert || inMaint;
  const sumBits = [V.name ? esc(V.name) : "", "Windows + WSL", old ? `<span style="color:var(--warn)">体检停在 ${tsNear(V.t)}</span>` : `体检于 ${tsNear(V.t)}`].filter(Boolean).join(" · ");
  const statusBadge = nw ? `<span class="badge b-warn">${nw} 项要处理</span>` : inMaint ? `<span class="badge b-acc">维护中</span>` : `<span class="badge b-ok">正常</span>`;
  return `<div class="card"><details class="dfold svc-fold"${expand ? " open" : ""}><summary class="chd wrap svc-sum"><b>看板服务</b><span class="sm mut">${sumBits} <span class="ii" ${tip(how)}>ⓘ</span></span>`
    + `${V.role ? `<span class="badge b-mute">${V.role === "primary" ? "主" : "备用"}</span>` : ""}<span class="sp"></span>${statusBadge}</summary>`
    + `<div class="svc-body">`
    + (inMaint ? `<div class="svc-m sm">计划维护到 ${tsNear(V.maint)}：期间暂停体检提醒与外部探活告警（可在看板主机提前结束维护）</div>` : "")
    + `<div class="svc">${tiles.join("")}</div>`
    + (nw || errs.length ? `<div class="svc-w">${Object.values(W).map(m => `<div class="w">⚠ ${esc(m)}</div>`).join("")}${errs.join("")}</div>` : "")
    + `</div></details></div>`;
}
// worker 推演（status.plan）：各车道的任务何时开始结束。planEnd 是这台最晚的结束；stuckWhy 是等待中的任务排不上的原因（它那条车道的 stuck：队列按目录与清单认，单元按项目）
// 共享清单（l.shared，#581）的积压只记在池里那台推演机的推演里、由哪台认领还不定：全局与项目的“全部跑完”照算一次，按主机算（租期）时只算本机在跑的
// laneEnd 是一条车道最晚的结束（own：共享清单只算在跑的）：/overview.json 的车道带汇总 end、jobs 只留在跑的行（users._lite_plan_todo，#603）；离线导出是全量、按行算
const planLanes = h => h?.status?.plan?.lanes || [], jobsEnd = js => Math.max(0, ...js.map(j => j.t1 || 0));
const laneEnd = (l, own) => own && l.shared ? jobsEnd(l.jobs.filter(j => j.run)) : l.end ?? jobsEnd(l.jobs);
const planEnd = (h, own) => Math.max(0, ...planLanes(h).map(l => laneEnd(l, own)));
// 临时主机还在准备（车道 prep，#576）：它的 t1 只给占用条画，各处“全部跑完”按未知算；pid 给了只看这个项目的车道
const planPrep = (h, pid) => planLanes(h).some(l => l.prep && (!pid || l.project === pid));
const PREP_END = "临时主机准备中，暂不推演";
const stuckWhy = x => x?.h ? planLanes(x.h).find(l => l.kind === "slot" ? x.kind === "slot" && l.project === x.project : l.root === x.root && l.queue === x.queue)?.stuck : null;
// worker 状态里的一条队列（推演的车道、等待项、borrow.late：有 root、queue）对应快照里 projects[].lanes 的那一条（有 label，交给 laneName）；
// 对不上的（没接入看板的项目）用队列名
const laneOf = (h, l) => D.projects.flatMap(p => p.lanes || []).find(x => x.host === h.id && x.root === l.root && x.queue === l.queue) || {host: h.id, label: l.queue};
// 规范化共享清单路径键（队列统计、等待去重与受阻去重共用，唯一实现，与后端 worker.pure.list_path 同口径）
function normQueueListKey(root, q) {
  if (!root || !q) return "";
  const r = String(root).replace(/\\/g, "/");
  const j = String(q).replace(/\\/g, "/");
  const raw = (j.startsWith("/") || /^[A-Za-z]:\//.test(j)) ? j : `${r.replace(/\/+$/, "")}/${j}`;
  const isAbs = raw.startsWith("/");
  const parts = [];
  for (const seg of raw.split("/")) {
    if (!seg || seg === ".") continue;
    if (seg === ".." && parts.length && parts[parts.length - 1] !== "..") parts.pop();
    else parts.push(seg);
  }
  return (isAbs ? "/" : "") + parts.join("/");
}
// 任务卡标题栏队列数统计：单机 queues 加上池级去重共享清单（总览优先用后端 pool.queue.lists，避免多机重复计数及普通用户缺省归零；其余共享清单按规范路径去重）
function countTaskQueues(hs, showHost) {
  const qs = (hs || []).flatMap(h => h.status?.queues || []);
  let active = qs.filter(q => !q.empty).length;
  let empty = qs.length - active;
  const countedPools = new Set();
  if (showHost) {
    for (const p of D.pool?.pools || []) {
      if (typeof p?.queue?.lists === "number" && Number.isFinite(p.queue.lists)) {
        active += Math.max(0, p.queue.lists);
        countedPools.add(p.id);
      }
    }
  }
  const seenShared = new Map();
  for (const h of hs || []) {
    for (const sl of h.status?.shared_lists || []) {
      if (sl.pool && countedPools.has(sl.pool)) continue;
      const lk = normQueueListKey(sl.root, sl.jobs || sl.queue);
      const k = `${sl.pool || ""}|${sl.project || ""}|${lk || sl.jobs || sl.queue || ""}`;
      const isActive = !sl.empty && !sl.sleeping;
      if (!seenShared.has(k) || isActive) seenShared.set(k, isActive);
    }
  }
  for (const isActive of seenShared.values()) {
    if (isActive) active++;
    else empty++;
  }
  return {active, empty};
}
// 判断一条推演 stuck 是否为「领清单主机无容量 / 被临时指令挡住」的 fallback（与后端 overview.is_paused_stuck_reason 同口径，#1200）
const isPausedStuckReason = (reason, stuckDep) =>
  !stuckDep && typeof reason === "string" && (reason.includes("领这条共享清单的主机都没报能接多少") || reason.includes("都被临时指令挡住"));
const isHostOnlineForPause = h => !!(h && !(h.returned || h.error || h.status_error || h.lan_off || h.stale || h.worker_up === false));
// 与后端 worker.pure.consumes / overview._host_consumes_pool 同口径（#1200）：
// status 含 shared_pools / shared_pool 时严格按 consumes 判定，视图裁剪后按池归属与非 drain shared_lists.pool 回退
function hostConsumesPool(h, shared, project) {
  if (!h || !shared) return false;
  const st = h.status;
  if (st && (Array.isArray(st.shared_pools) || typeof st.shared_pool === "string")) {
    const pools = Array.isArray(st.shared_pools) ? st.shared_pools : null;
    if (!pools || !pools.includes(shared)) return st.shared_pool === shared;
    const sc = st.shared_scope;
    if (!project || sc == null || typeof sc !== "object") return true;
    if (!Object.prototype.hasOwnProperty.call(sc, shared)) return false;
    const allow = sc[shared];
    return allow == null || (Array.isArray(allow) && allow.includes(project));
  }
  return h.pool_id === shared
    || st?.share?.pool === shared
    || (st?.shared_lists || []).some(sl => sl && !sl.drain && sl.pool === shared)
    || planLanes(h).some(ln => ln && ln.shared === shared);
}
function isLaneIndefinitelyPaused(project, hostId, shared, root, queue, allHosts) {
  if (!project) return false;
  const sp = (D.sched?.projects || []).find(p => p && p.id === project);
  const pf = sp?.paused;
  if (pf && pf.until == null && pf.hosts == null) return true;
  const schedKnown = !!sp;
  const pausedHosts = new Set();
  const timedHosts = new Set();
  const onceHosts = new Set();
  const offlineHosts = new Set();
  for (const h of allHosts || []) {
    if (!h) continue;
    if (!isHostOnlineForPause(h)) {
      if (h.id) offlineHosts.add(h.id);
      continue;
    }
    for (const o of h.status?.overrides || []) {
      if (!o || o.kind !== "pause" || o.target !== project) continue;
      if (o.once) {
        if (h.id) onceHosts.add(h.id);
        continue;
      }
      if (o.global && schedKnown) continue;
      if (o.until == null) {
        if (o.global) return true;
        if (h.id) pausedHosts.add(h.id);
      } else if (h.id) {
        timedHosts.add(h.id);
      }
    }
  }
  if (pf && pf.until == null && Array.isArray(pf.hosts)) {
    const byMap = pf.by && typeof pf.by === "object" && !Array.isArray(pf.by) ? pf.by : null;
    for (const hid of pf.hosts) {
      if (!hid || timedHosts.has(hid) || onceHosts.has(hid) || offlineHosts.has(hid)) continue;
      if (byMap && !Object.prototype.hasOwnProperty.call(byMap, hid)) continue;
      pausedHosts.add(hid);
    }
  }
  if (!pausedHosts.size) return false;
  if (!shared) return !!(hostId && pausedHosts.has(hostId));
  const online = (allHosts || []).filter(h => h && h.id && isHostOnlineForPause(h));
  const lk = normQueueListKey(root, queue);
  const targets = new Set();
  for (const h of online) {
    if (!hostConsumesPool(h, shared, project)) continue;
    for (const sl of h.status?.shared_lists || []) {
      if (!sl || sl.drain) continue;
      if (sl.pool && sl.pool !== shared) continue;
      if (lk) {
        const slk = normQueueListKey(sl.root, sl.jobs || sl.queue);
        if (slk && slk === lk) {
          targets.add(h.id);
          break;
        }
      } else if (sl.pool === shared && sl.project === project) {
        targets.add(h.id);
        break;
      }
    }
  }
  if (!targets.size) {
    for (const h of online) {
      if (hostConsumesPool(h, shared, project)) targets.add(h.id);
    }
  }
  if (!targets.size && hostId) targets.add(hostId);
  return targets.size > 0 && [...targets].every(hid => pausedHosts.has(hid));
}
// 汇总当前可见范围内推演排不上的车道与池等待受阻原因（按共享清单/车道去重；匿名项不泄露他人原始原因；剔除主动无期限 pause 导致的假受阻）
function collectTimelineStuck(hs, pools = []) {
  const seen = new Set(), items = [];
  const allHosts = D.hosts || hs || [];
  const add = (key, label, reason) => {
    if (!reason || seen.has(key)) return;
    seen.add(key);
    items.push({label, reason, tipLine: `${label}：${reason}`});
  };
  for (const h of hs || []) {
    for (const l of planLanes(h)) {
      if (l.other || !l.project) continue;
      const reason = l.stuck ? String(l.stuck)
        : (typeof l.stuck_dep === "string" && l.stuck_dep) ? l.stuck_dep
        : l.stuck_dep ? "前置依赖未就绪" : "";
      if (!reason) continue;
      if (isPausedStuckReason(reason, l.stuck_dep) && isLaneIndefinitelyPaused(l.project, h.id, l.shared || "", l.root, l.queue, allHosts)) continue;
      const lk = normQueueListKey(l.root, l.queue);
      const key = l.shared
        ? `sh|${l.shared}|${l.project}|${lk}|${reason}`
        : `h|${h.id}|${l.project}|${lk || l.kind || ""}|${reason}`;
      const label = `${projName(l.project, {always: true, plain: true})}${laneName(laneOf(h, l), hs)}`;
      add(key, label, reason);
    }
  }
  for (const p of pools || []) {
    for (const x of p?.queue?.items || []) {
      if (x.other || !x.project || x.start || !x.stuck) continue;
      const reason = String(x.stuck);
      if (isPausedStuckReason(reason, null) && isLaneIndefinitelyPaused(x.project, "", p.id || "", x.root, x.queue, allHosts)) continue;
      const lk = normQueueListKey(x.root, x.queue);
      const key = `sh|${p.id}|${x.project}|${lk}|${reason}`;
      const label = `${projName(x.project, {always: true, plain: true})}（${p.label || p.id}）`;
      add(key, label, reason);
    }
  }
  return items;
}
function tlStuckBarHtml(items) {
  if (!items.length) return "";
  const shown = items.slice(0, 2).map(x => `${esc(x.label)}（${esc(x.reason)}）`).join("；");
  const tail = items.length > 2 ? ` 等 ${items.length} 条` : "";
  return `<span class="tl-stuck-ico" aria-hidden="true">⚠</span><span class="tl-stuck-txt">部分未来排队暂未排上：${shown}${tail}</span>`;
}
// 总览时间线可见主机与「隐藏空闲卡」唯一判定（tasksCard「显示 ▾」与 drawTimeline 共用，按池筛选后保持完全一致）
function tlVisibleState(hs, showHost) {
  const list = hs || [];
  const pGroups = showHost ? groupHostsByPool(list) : [];
  const showPoolFilter = !!(showHost && pGroups.some(g => g.pool) && pGroups.length > 1);
  const grpKey = g => g.pool ? g.id : "__other__";
  const pool = showPoolFilter && TL_POOL && pGroups.some(g => grpKey(g) === TL_POOL) ? TL_POOL : "";
  const visHs = !showPoolFilter || !pool ? list : (pGroups.find(g => grpKey(g) === pool)?.hosts || list);
  const hostRows = visHs.map(h => {
    const oc = occRows(occOf(h.id)), gs = h.status?.info?.gpus || [];
    return {h, oc, gs, cpu: oc.cpu, n: gs.length + (oc.cpu.length ? 1 : 0)};     // 纯 CPU 任务（#207）：有才动态追加 CPU 行，无则不画
  });
  const totalRows = hostRows.reduce((a, r) => a + r.n, 0);
  const canHideIdle = totalRows > 12;
  const hideIdle = canHideIdle && ST.get("tlIdle", true);
  return {pGroups, showPoolFilter, grpKey, pool, visHs, hostRows, totalRows, canHideIdle, hideIdle};
}
// 任务卡（总览与主机页共用）：占用时间线 + 运行中 + 等待中（没有在等的就只在标题里写 0）；
// 总览顶栏收敛为：运行/等待精简计数 + 时间窗分段 .seg + 轻量「显示 ▾」（用 popMenu 收纳时间线/列表/隐藏空闲卡）
function tasksCard(hs, jobs, allw, showHost, opts = {}) {
  const tlOpen = !showHost ? true : (opts.tlOpen != null ? !!opts.tlOpen : homeTlOpen());
  const listOpen = !showHost ? true : (opts.taskListOpen != null ? !!opts.taskListOpen : homeTaskListOpen());
  if (showHost && !tlOpen && !listOpen) {
    TLH = null;
    return "";
  }
  // 队列只数有待办的（含算力池去重共享清单）；清单跑空了的（项目暂时没实验）不算，免得别人以为有人在抢卡
  const {active: qn, empty: qe} = countTaskQueues(hs, showHost);
  const waits = allw.filter(isWaitTask);
  const waitMeta = opts.waitMeta || null;
  const waitTotal = waitMeta ? waitMeta.waitTotal : waits.length;
  const waitOmitted = waitMeta ? (waitMeta.omitted || 0) : 0;
  // 全部跑完：推演里最晚的结束；排到租期之后的主机标红，推演里排不上的车道单独写
  const end = Math.max(0, ...hs.map(h => planEnd(h))), late = hs.filter(h => h.lease_end && planEnd(h, true) > h.lease_end), prep = hs.some(h => planPrep(h));
  const visPoolsAll = showHost ? (D.pool?.pools || []) : [];
  const stuckItems = collectTimelineStuck(hs, visPoolsAll);
  const queueTip = `队列 ${qn} 条${qe ? `（另有 ${qe} 条登记着但清单里没有待办，空着不占卡）` : ""}`;
  const endTip = prep ? `全部跑完：${PREP_END}${late.length ? `（${late.map(hostShort).join("、")} 排到租期之后）` : ""}`
    : end > D.generated ? `预计 ${ts(end)} 全部跑完${late.length ? `（${late.map(hostShort).join("、")} 排到租期之后，续租前跑不完）` : ""}` : "";
  const sumTip = [queueTip, endTip].filter(Boolean).join("\n");
  const head = [
    `<span ${sumTip ? tip(sumTip) : ""}>运行 ${jobs.length} · 等待 ${waitTotal}${waitOmitted ? `（仅显示前 ${waits.length}）` : ""}</span>`,
    !showHost ? `<span ${qe ? tip(`另有 ${qe} 条登记着但清单里没有待办（空着，不占卡）`) : ""}>队列 ${qn} 条${qe ? `（另 ${qe} 条空着）` : ""}</span>` : "",
    !showHost && prep ? `<span style="${late.length ? "color:var(--bad)" : ""}">全部跑完：${PREP_END}${late.length ? `（${esc(late.map(hostShort).join("、"))} 排到租期之后）` : ""}</span>`
      : !showHost && end > D.generated ? `<span style="${late.length ? "color:var(--bad)" : ""}" ${late.length ? tip(`${late.map(hostShort).join("、")} 的排队按推演排到租期之后：续租前跑不完`) : ""}>预计 ${ts(end)} 全部跑完${late.length ? "（晚于租期）" : ""}</span>`
      : showHost && late.length ? `<span style="color:var(--bad)" ${tip(`${late.map(hostShort).join("、")} 的排队按推演排到租期之后：续租前跑不完`)}>晚于租期</span>` : "",
    stuckItems.length ? `<span style="color:var(--warn)" ${tip(stuckItems.map(x => x.tipLine).join("\n"))}>${stuckItems.length} 条排不上</span>` : "",
  ].filter(Boolean).join(" · ");
  const hasPoolTl = showHost && visPoolsAll.some(p => p?.host_id && occOf(p.host_id).length > 0);
  const hasTl = hasPoolTl || hs.some(h => h.status?.info?.gpus?.length || occOf(h.id).some(isCpuOcc) || (LIVE && !!h.occ_cpu_omitted));
  TLH = hasTl && tlOpen ? {hs, showHost} : null;
  const tlVis = TLH ? tlVisibleState(hs, showHost) : null;
  const canHideIdle = !!tlVis?.canHideIdle;
  const hideIdle = !!tlVis?.hideIdle;
  const dispMenu = showHost ? popMenu("home-tasks-disp", "", {label: "显示", cls: "mini-btn"}, [
    hasTl ? {label: tlOpen ? "收起时间线" : "展开时间线", checked: tlOpen, attrs: 'data-hact="tl-toggle"'} : null,
    {label: listOpen ? "收起列表" : "展开列表", checked: listOpen, attrs: 'data-hact="tasklist-toggle"'},
    canHideIdle ? {sep: true} : null,
    canHideIdle ? {label: "隐藏空闲卡", checked: hideIdle, attrs: "data-tlidle", tip: "总卡行超过 12 行时隐藏当前时间窗无任务的空闲卡"} : null,
  ]) : "";
  const tlHtml = TLH ? `<div class="tl-ctl" id="tlctl" data-own></div><div class="tl-stuck sm" id="tlstuck" data-own></div><div class="sm" id="tllegend" data-own></div><div id="tlbox" data-own></div><div id="tlkey" class="tlkey${TL.key ? " open" : ""}" data-own></div>` : "";
  const listHtml = listOpen
    ? `${jobsTable(jobs, showHost, hs.length > 1)}${(allw.length || waitTotal > 0) ? `<div class="sub">等待</div>${waitingTable(allw, showHost, {fold: hs.length > 1, waitMeta})}` : ""}`
    : (!TLH ? `<div class="empty">当前没有可展示的占用时间线。</div>` : "");
  return `<div class="card"><div class="chd wrap"><b>任务</b>${helpTip("home_tl")}<span class="sm mut">${head}</span>
      ${TLH ? `<span id="tlbar" data-own></span>` : `<span class="sp"></span>`}${dispMenu}</div>
    ${tlHtml}${listHtml}</div>`;
}
// 总览任务卡的行数上限（#605）：等待表每台主机先列排位最前的 TK_WAIT 条，在跑表超过 TK_RUN 行时先列前 TK_RUN 行（按主机顺序）；
// 要人看的行一直列（tkPinW、tkPinJ）。其余折成一行「还有 M 条」，点「展开」才拼（展开记在 cardOpen 的 tk:…，同收起）；只多藏一行时不折。
// 主机页的任务卡只一台，不折：它就是完整明细
const TK_WAIT = 3, TK_RUN = 30;
const tkPinW = x => !!(x.miss || (x.dep && x.dep !== "wait") || x.cpu_wait);          // 缺本地文件补不了、依赖失败、因 CPU 被挡（与 alertsOf 同一组字段）
const tkPinJ = j => !isOtherJob(j) && (OPEN.has(jobKey(j)) || !!(j.excl && j.use?.with_gpu?.length) || etaOf(j)?.rem < 0);   // 展开着的、独占被打扰、超时
function tkFold(rows, n, pin, k) {
  if (rows.length <= n + 1) return {rows, hid: 0, open: false};
  const show = rows.filter((x, i) => i < n || pin(x)), hid = rows.length - show.length, open = !!ST.get("cardOpen", {})["tk:" + k];
  return hid < 2 ? {rows, hid: 0, open: false} : {rows: open ? rows : show, hid, open};
}
// 折叠行：没展开时「还有 M 条…」+「展开」，展开着时「收起」；窄屏按 m-empty 整行显示
const tkMore = (k, f, cols, what, link = "") => !f.hid ? "" : `<tr class="m-empty tkmore" data-mk="tm:${esc(k)}"><td colspan="${cols}" class="sm mut">${f.open ? "" : `${what}还有 ${f.hid} 条 · `}<button class="lnk" type="button" data-tkopen="${esc(k)}" aria-expanded="${f.open}">${f.open ? "收起" : "展开"}</button>${link}</td></tr>`;

// 任务卡里的占用时间线（common.js 的时间线引擎）：每台主机每张卡一行，有纯 CPU 任务的主机在卡行下方加一行 CPU，按项目配色。已跑的是工作台存的用量记录，往后是 worker 推演（overview.occupancy）。
// TLH 是 tasksCard 定的这次画哪些主机；render 之后调；TL_POOL 记总览时间线按算力池筛选的当前组（"" 全部、"__other__" 未入池、或 pool_id）
// HTTP 轻量化视图（D.occ_days = 2，#528）默认秒画近 48h 历史 + 未来 12h 全量推演（#1253）；
// 切到 7 天/全部或左拖超出 42h 时按需 etagFetch 拉取 api/overview/occ.json?days=7；
// 右拖/缩放或切到 24 小时/7 天/全部超出 D.occ_plan_until 时按严格互斥视窗增量流式拉取未来推演并合并重绘（零条数上限）
const isCpuOcc = x => !x.g || !x.g.length;
const OCC_PLAN_STEPS_H = [36, 84, 168];
let TLH = null, TL_POOL = "";
let OCC_FULL = {occ: null, days: 0, gen: null, inflight: 0, req: 0, reqGen: null, prom: null, err: null, errGen: null, planComplete: false, person_colors: null};
let OCC_PLAN = {
  chunks: [], untilH: 0, until: 0, more: false, end: null, gen: null, dataGen: null,
  inflightH: 0, req: 0, reqGen: null, prom: null, err: null, errGen: null,
  merged: null, mergedBase: null, mergedKey: "", person_colors: null,
};
function occNeedDays() {
  const base = D.occ_days;
  if (base == null || base >= 7) return base || 7;
  if (TL.v) {
    const back = Math.max(0, -TL.v.a / 86400);
    return back > Math.max(0.5, base - 0.25) ? 7 : base;
  }
  const mode = TL.cfg ? TL.cfg.get("tl", "near") : ST.get("ovtl", "near");
  return mode === "week" || mode === "all" ? 7 : base;
}
function occBasePlanHours() {
  if (!D.occ_plan_more) return Infinity;
  const pu = finiteNum(D.occ_plan_until), gen = finiteNum(D.generated);
  if (pu == null || gen == null) return Infinity;
  return Math.max(1, Math.round((pu - gen) / 3600));
}
function occCoveredPlanH() {
  const baseH = occBasePlanHours();
  if (!Number.isFinite(baseH)) return Infinity;
  if (OCC_FULL.occ && OCC_FULL.planComplete && OCC_FULL.gen === D.generated) return Infinity;
  if (OCC_PLAN.gen === D.generated && OCC_PLAN.untilH > baseH) {
    return OCC_PLAN.more ? OCC_PLAN.untilH : Infinity;
  }
  return baseH;
}
// 纯标量计算当前视图所需的未来推演小时数（严禁调用 tlRange()/tlOccItems()/occSource()，杜绝数据源选择重入递归，#1253）
function occNeedPlanH(range = null) {
  const baseH = occBasePlanHours();
  if (!Number.isFinite(baseH)) return baseH;
  const now = finiteNum(D.generated);
  if (now == null) return baseH;
  const mode = TL.cfg ? TL.cfg.get("tl", "near") : ST.get("ovtl", "near");
  if (!TL.v && mode === "all") return Infinity;
  let t0 = now, t1 = now;
  if (range && typeof range.t0 === "number" && typeof range.t1 === "number") {
    t0 = range.t0;
    t1 = range.t1;
  } else if (TL.v) {
    t0 = now + TL.v.a;
    t1 = now + TL.v.b;
  } else if (mode === "day" || mode === "week") {
    const win = TL_WIN[mode];
    t0 = now + win[1] * 3600;
    t1 = now + win[2] * 3600;
  } else if (typeof TL.fw === "number" && TL.fw > 0) {
    t0 = now - TL_FIT.now * TL.fw;
    t1 = now + (1 - TL_FIT.now) * TL.fw;
  } else {
    return baseH;
  }
  const margin = Math.max(3600, (t1 - t0) * 0.25);
  const aheadH = Math.ceil((t1 + margin - now) / 3600);
  if (aheadH <= baseH) return baseH;
  const planEnd = finiteNum(OCC_PLAN.end) ?? finiteNum(D.occ_plan_end);
  const step = OCC_PLAN_STEPS_H.find(h => h >= aheadH);
  if (!step || (planEnd != null && now + step * 3600 >= planEnd)) return Infinity;
  return step;
}
function occMergePlan(baseOcc) {
  if (!OCC_PLAN.chunks.length) return baseOcc;
  const mKey = `${OCC_PLAN.gen}|${OCC_PLAN.chunks.length}|${OCC_PLAN.until}`;
  if (OCC_PLAN.merged && OCC_PLAN.mergedBase === baseOcc && OCC_PLAN.mergedKey === mKey) return OCC_PLAN.merged;
  let minFrom = Infinity, maxUntil = -Infinity;
  for (const ch of OCC_PLAN.chunks) {
    if (ch.from < minFrom) minFrom = ch.from;
    if (ch.until > maxUntil) maxUntil = ch.until;
  }
  const keys = new Set(Object.keys(baseOcc || {}));
  for (const ch of OCC_PLAN.chunks) for (const k of Object.keys(ch.occ || {})) keys.add(k);
  const out = {};
  for (const hid of keys) {
    const baseList = baseOcc[hid] || [];
    const kept = [];
    for (const x of baseList) {
      if (x && x.pinned && x.st === "plan" && typeof x.t0 === "number" && x.t0 >= minFrom && x.t0 < maxUntil) continue;
      kept.push(x);
    }
    for (const ch of OCC_PLAN.chunks) {
      const add = ch.occ?.[hid];
      if (add?.length) for (const x of add) kept.push(x);
    }
    out[hid] = kept;
  }
  OCC_PLAN.merged = out;
  OCC_PLAN.mergedBase = baseOcc;
  OCC_PLAN.mergedKey = mKey;
  return out;
}
function occSource() {
  const base = D.occ_days;
  let src = D.occ || {};
  if (base != null && base < 7 && OCC_FULL.occ && OCC_FULL.days > base && (OCC_FULL.gen === D.generated || occNeedDays() > base)) {
    src = OCC_FULL.occ;
    if (OCC_FULL.planComplete && OCC_FULL.gen === D.generated) return src;
  }
  if (OCC_PLAN.chunks.length && (OCC_PLAN.gen === D.generated || occNeedPlanH() > occBasePlanHours())) {
    return occMergePlan(src);
  }
  return src;
}
const occOf = hid => occSource()[hid] || [];
function loadOverviewOcc(days = 7, {force = false} = {}) {
  const reqDays = Math.max(1, Math.min(7, Math.ceil(days || 7)));
  const gen = D.generated;
  if (!LIVE) return Promise.resolve(false);
  if (!force && OCC_FULL.prom && OCC_FULL.inflight >= reqDays && OCC_FULL.reqGen === gen) return OCC_FULL.prom;
  const key = "occ:" + reqDays;
  if (!OCC_FULL.occ || OCC_FULL.days !== reqDays) etagClear(key);
  const seq = ++OCC_FULL.req;
  const hadHint = !OCC_FULL.occ || !!OCC_FULL.err;
  OCC_FULL.inflight = reqDays;
  OCC_FULL.reqGen = gen;
  const p = (async () => {
    try {
      const res = await etagFetch(`api/overview/occ.json?days=${reqDays}`, key, {retry: true});
      if (seq !== OCC_FULL.req) return false;
      if (res.notModified) {
        OCC_FULL.gen = gen;
        OCC_FULL.err = null;
        OCC_FULL.errGen = null;
        return hadHint;
      }
      OCC_FULL.occ = res.body?.occ || {};
      OCC_FULL.person_colors = res.body?.person_colors || null;
      OCC_FULL.days = res.body?.days || reqDays;
      OCC_FULL.planComplete = res.body?.plan_more === false;
      OCC_FULL.gen = gen;
      OCC_FULL.err = null;
      OCC_FULL.errGen = null;
      OCC_PLAN.merged = null;
      return true;
    } catch (e) {
      if (seq === OCC_FULL.req) {
        OCC_FULL.err = e.message || String(e);
        OCC_FULL.errGen = gen;
      }
      return false;
    } finally {
      if (seq === OCC_FULL.req) { OCC_FULL.inflight = 0; OCC_FULL.prom = null; }
    }
  })();
  OCC_FULL.prom = p;
  return p;
}
function loadOverviewOccPlan(targetH = Infinity, {force = false} = {}) {
  const baseH = occBasePlanHours();
  if (!LIVE || !Number.isFinite(baseH)) return Promise.resolve(false);
  const reqH = Number.isFinite(targetH) ? Math.max(baseH + 1, Math.ceil(targetH)) : Infinity;
  const gen = D.generated;
  if (!force && OCC_PLAN.prom && OCC_PLAN.inflightH >= reqH && OCC_PLAN.reqGen === gen) return OCC_PLAN.prom;
  const sameGen = OCC_PLAN.gen === gen && OCC_PLAN.chunks.length > 0 && OCC_PLAN.untilH > baseH;
  const fromH = sameGen ? OCC_PLAN.untilH : baseH;
  if (sameGen && fromH >= reqH) return Promise.resolve(false);
  const mkQs = (fh, uh) => Number.isFinite(uh)
    ? `plan_only=1&plan_from_h=${fh}&plan_until_h=${uh}`
    : `plan_only=1&plan_from_h=${fh}`;
  const qs = mkQs(fromH, reqH);
  const key = `occ-plan:${fromH}:${Number.isFinite(reqH) ? reqH : "all"}`;
  if (!sameGen) etagClear(key);
  const seq = ++OCC_PLAN.req;
  const hadHint = !OCC_PLAN.chunks.length || !!OCC_PLAN.err;
  OCC_PLAN.inflightH = reqH;
  OCC_PLAN.reqGen = gen;
  const p = (async () => {
    try {
      const res = await etagFetch(`api/overview/occ.json?${qs}`, key, {retry: true});
      if (seq !== OCC_PLAN.req) return false;
      if (res.notModified) {
        OCC_PLAN.gen = gen;
        OCC_PLAN.err = null;
        OCC_PLAN.errGen = null;
        return hadHint;
      }
      let body = res.body || {};
      let effFromH = fromH;
      let appendMode = sameGen;
      const respGen = body.generated ?? null;
      // 跨代次防护：增量续拉若服务端快照已推进，绝不将新代次后段拼到旧代次前段，直接从 baseH 重拉单一完整代次
      if (appendMode && respGen != null && OCC_PLAN.dataGen != null && respGen !== OCC_PLAN.dataGen) {
        const fullKey = `occ-plan:${baseH}:${Number.isFinite(reqH) ? reqH : "all"}`;
        etagClear(fullKey);
        const r2 = await etagFetch(`api/overview/occ.json?${mkQs(baseH, reqH)}`, fullKey, {retry: true});
        if (seq !== OCC_PLAN.req) return false;
        body = r2.body || {};
        effFromH = baseH;
        appendMode = false;
      }
      const effGen = body.generated ?? respGen ?? gen;
      const chunkFrom = finiteNum(body.plan_from) ?? ((finiteNum(effGen) ?? finiteNum(D.generated) ?? 0) + effFromH * 3600);
      const chunkUntil = finiteNum(body.plan_until) ?? Infinity;
      const chunk = {from: chunkFrom, until: chunkUntil, occ: body.occ || {}};
      OCC_PLAN.chunks = appendMode ? [...OCC_PLAN.chunks, chunk] : [chunk];
      OCC_PLAN.person_colors = appendMode
        ? {...(OCC_PLAN.person_colors || {}), ...(body.person_colors || {})}
        : (body.person_colors || null);
      OCC_PLAN.more = !!body.plan_more;
      OCC_PLAN.untilH = OCC_PLAN.more && Number.isFinite(reqH) ? reqH : Infinity;
      OCC_PLAN.until = OCC_PLAN.more ? chunkUntil : Infinity;
      const pe = finiteNum(body.plan_end);
      if (pe != null) OCC_PLAN.end = pe;
      OCC_PLAN.gen = gen;
      OCC_PLAN.dataGen = effGen;
      OCC_PLAN.err = null;
      OCC_PLAN.errGen = null;
      OCC_PLAN.merged = null;
      return true;
    } catch (e) {
      if (seq === OCC_PLAN.req) {
        OCC_PLAN.err = e.message || String(e);
        OCC_PLAN.errGen = gen;
      }
      return false;
    } finally {
      if (seq === OCC_PLAN.req) { OCC_PLAN.inflightH = 0; OCC_PLAN.prom = null; }
    }
  })();
  OCC_PLAN.prom = p;
  return p;
}
function ensureOverviewOcc(range = null) {
  if (!LIVE || !TLH) return;     // 拖着往前或往后看超出首屏覆盖窗时立刻按需拉取（#650/#1253），不等松手
  const gen = D.generated;
  const base = D.occ_days;
  if (base != null && base < 7) {
    const need = occNeedDays();
    if (need > base
        && !(OCC_FULL.occ && OCC_FULL.days >= need && OCC_FULL.gen === gen)
        && !(OCC_FULL.err && OCC_FULL.errGen === gen)
        && !(OCC_FULL.prom && OCC_FULL.inflight >= need && OCC_FULL.reqGen === gen)) {
      loadOverviewOcc(need).then(changed => {
        if ((changed || OCC_FULL.err) && TLH) drawTimeline();     // 拖着时也马上画上（#650）
      });
    }
  }
  const baseH = occBasePlanHours();
  if (Number.isFinite(baseH)) {
    const needH = occNeedPlanH(range);
    if (needH > occCoveredPlanH()
        && !(OCC_PLAN.err && OCC_PLAN.errGen === gen)
        && !(OCC_PLAN.prom && OCC_PLAN.inflightH >= needH && OCC_PLAN.reqGen === gen)) {
      loadOverviewOccPlan(needH).then(changed => {
        if ((changed || OCC_PLAN.err) && TLH) drawTimeline();
      });
    }
  }
}
function tlVisiblePools(poolFilter = "") {
  if (poolFilter === "__other__") return [];
  return (D.pool?.pools || []).filter(p => p?.host_id && (!poolFilter || p.id === poolFilter) && occOf(p.host_id).length > 0);
}
function tlOccItems(tlh) {
  if (!tlh) return [];
  const hOcc = (tlh.hs || []).flatMap(h => occOf(h.id));
  if (!tlh.showHost) return hOcc;
  return [...hOcc, ...tlVisiblePools(TL_POOL).flatMap(p => occOf(p.host_id))];
}
tlInit({get: (k, d) => ST.get("ov" + k, d), set: (k, v) => ST.set("ov" + k, v), now: () => D.generated, draw: () => drawTimeline(),
  all: () => { const hs = TLH?.hs || [], xs = tlOccItems(TLH), pe = finiteNum(OCC_PLAN.end) ?? finiteNum(D.occ_plan_end);     // 「全部」也包住主机到期截止线、池待领与未拉取最远推演终点（#1253）
    return tlSpan(xs.map(x => x.t0), [...xs.map(x => occEnd(x, D.generated)), ...hs.map(h => expiryOf(h, D.generated)?.t).filter(Boolean), ...(pe != null ? [pe] : [])]); },
  near: () => tlOccItems(TLH).map(x => [x.t0, occEnd(x, D.generated), x.st === "run" || x.st === "plan"])});
function tlPoolWaitRowObj(p, sep, grp, inWin) {
  const {xs, lay} = occPoolRows(occOf(p.host_id));
  inWin(xs);
  return {key: `pool:${p.id}`, h: lay.h, gap: 0, sep, grp: grp ? `pool:${p.id}` : "", grpCls: "pool-wait",
    draw: (y, hh, c) => poolWaitRow(p, xs, lay, y, hh, c),
    lab: (y, hh, c) => poolWaitLab(p, xs, y, hh, c)};
}
const TL_FOCUS = {locked: null, hover: null, skipHover: null};
const tlActiveFocusKey = () => TL_FOCUS.hover || TL_FOCUS.locked || null;
// 本人项目与占用条唯一判定（总览时间线结构强调与图例本人置顶共用，#1255）：
// 仅在登录态（LIVE && ME）下生效，离线静态只读快照不误标本人；
// 普通用户优先消费后端下发的 ME.own，管理员依托 _view_admin 已投影的 D.projects / D.archived 并核对 owner。
function isSelfProject(pid) {
  if (!pid || !LIVE || !ME) return false;
  const meLow = String(ME.name || "").toLowerCase();
  if (!ME.admin) {
    if (Array.isArray(ME.own)) return ME.own.includes(pid);
    const p = (D.projects || []).find(x => x.id === pid) || (D.archived || []).find(x => x.id === pid);
    return !!p && (!p.owner || String(p.owner).toLowerCase() === meLow);
  }
  const p = (D.projects || []).find(x => x.id === pid) || (D.archived || []).find(x => x.id === pid);
  if (p) return !p.owner || String(p.owner).toLowerCase() === meLow;
  return Array.isArray(ME.own) && ME.own.includes(pid);
}
const isSelfOcc = x => !!(x && !x.other && x.p && isSelfProject(x.p));
function tlLegendKey(x) {
  if (x.other || !x.p) {
    const p = otherPersonName(x);
    return p ? `__person__:${p}` : "__other__";
  }
  return x.p;
}
function tlLegendOrder(keys) {
  const ownIdx = new Map((D.projects || []).map((p, i) => [p.id, i]));
  const origIdx = new Map(keys.map((k, i) => [k, i]));
  const rank = k => (k === "__other__" ? 2 : isSelfProject(k) ? 0 : 1);
  return [...keys].sort((a, b) => {
    const ra = rank(a), rb = rank(b);
    if (ra !== rb) return ra - rb;
    if (ra === 0) {
      const ia = ownIdx.has(a) ? ownIdx.get(a) : 1e9;
      const ib = ownIdx.has(b) ? ownIdx.get(b) : 1e9;
      if (ia !== ib) return ia - ib;
    }
    return (origIdx.get(a) ?? 0) - (origIdx.get(b) ?? 0);
  });
}
function tlLegendLabel(k) {
  if (k === "__other__") return "他人占用";
  if (k.startsWith("__person__:")) return k.slice("__person__:".length);
  return projName(k, {always: true, plain: true}).trim();
}
function tlLegendTip(k, locked) {
  const tail = locked ? "（已锁定聚焦，再次点击、点空白或按 Esc 取消）" : "（悬停高亮，点击锁定聚焦）";
  if (k === "__other__") return `他人占用${tail}`;
  if (k.startsWith("__person__:")) return `${k.slice("__person__:".length)}${tail}`;
  return `${k} · ${isSelfProject(k) ? "本人项目" : "项目"}${tail}`;
}
function tlLegendHtml(ordered) {
  const active = tlActiveFocusKey();
  return ordered.map(k => {
    const self = k !== "__other__" && !k.startsWith("__person__:") && isSelfProject(k);
    const locked = TL_FOCUS.locked === k, on = active === k, dim = !!active && !on;
    const cls = `tl-leg-btn${self ? " self" : ""}${locked ? " locked" : ""}${on ? " on" : ""}${dim ? " dim" : ""}`;
    let inner = "";
    if (k === "__other__") {
      inner = `<span class="tl-oth-leg">${tlSw(jobBar("done", false, 0, 1, 22, 10, "var(--muted)", 0, "", true))}</span><span>他人占用</span>`;
    } else if (k.startsWith("__person__:")) {
      const nm = k.slice("__person__:".length);
      inner = `<span class="dot" style="background:${personColor(nm)}"></span><span>${esc(nm)}</span>`;
    } else {
      inner = `<span class="dot" style="background:${color(k)}"></span><span>${esc(tlLegendLabel(k))}</span>${self ? `<span class="tl-me-tag">我</span>` : ""}`;
    }
    return `<button type="button" class="${cls}" data-tlf="${esc(k)}" aria-pressed="${locked ? "true" : "false"}" ${tip(tlLegendTip(k, locked))}>${inner}</button>`;
  }).join("");
}
function tlApplyFocus({fromDraw = false} = {}) {
  const active = tlActiveFocusKey();
  const box = document.getElementById("tlbox");
  if (box) {
    box.classList.toggle("tl-focusing", !!active);
    if (active) box.setAttribute("data-tl-focus", active);
    else box.removeAttribute("data-tl-focus");
    for (const el of box.querySelectorAll?.(".tl-occ") || []) {
      const fk = el.getAttribute("data-tlk");
      let hit = false;
      if (active) {
        if (fk != null) hit = fk === active;
        else {
          const raw = el.getAttribute("data-tlks");
          if (raw) {
            try { hit = JSON.parse(raw).includes(active); } catch (e) { hit = false; }
          }
        }
      }
      el.classList.toggle("tl-dim", !!active && !hit);
      el.classList.toggle("tl-hit", !!active && hit);
    }
  }
  const lg = document.getElementById("tllegend");
  if (lg) {
    for (const btn of lg.querySelectorAll?.("[data-tlf]") || []) {
      const k = btn.dataset.tlf || "";
      const locked = TL_FOCUS.locked === k, on = active === k;
      btn.classList.toggle("locked", locked);
      btn.classList.toggle("on", on);
      btn.classList.toggle("dim", !!active && !on);
      btn.setAttribute("aria-pressed", locked ? "true" : "false");
      btn.setAttribute("data-tip", tlLegendTip(k, locked));
    }
  }
  if (!fromDraw && !MORPH_OK && TLH) drawTimeline();
}
function tlHoverFocus(key) {
  const nxt = key || null;
  if (TL_FOCUS.hover === nxt) return;
  TL_FOCUS.hover = nxt;
  tlApplyFocus();
}
function tlToggleFocus(key) {
  if (!key) return;
  if (TL_FOCUS.locked === key) {
    TL_FOCUS.locked = null;
    TL_FOCUS.hover = null;
    TL_FOCUS.skipHover = key;
  } else {
    TL_FOCUS.locked = key;
    TL_FOCUS.skipHover = null;
  }
  tlApplyFocus();
}
function tlClearFocus() {
  if (!TL_FOCUS.locked && !TL_FOCUS.hover) return false;
  TL_FOCUS.locked = null;
  TL_FOCUS.hover = null;
  TL_FOCUS.skipHover = null;
  tlApplyFocus();
  return true;
}
function tlBindLegend(lg) {
  if (!lg || lg._tlfBind) return;
  lg._tlfBind = 1;
  lg.addEventListener("pointerover", e => {
    if (e.pointerType === "touch") return;
    const btn = e.target?.closest?.("[data-tlf]");
    if (!btn) return;
    const k = btn.dataset.tlf || "";
    if (!k || TL_FOCUS.skipHover === k) return;
    TL_FOCUS.skipHover = null;
    if (TL_FOCUS.hover !== k) tlHoverFocus(k);
  });
  lg.addEventListener("pointerout", e => {
    if (e.pointerType === "touch") return;
    const btn = e.target?.closest?.("[data-tlf]");
    if (!btn) return;
    const nextBtn = e.relatedTarget?.closest?.("[data-tlf]");
    if (nextBtn === btn) return;
    if (TL_FOCUS.skipHover === (btn.dataset.tlf || "")) TL_FOCUS.skipHover = null;
    if (!nextBtn && TL_FOCUS.hover != null) tlHoverFocus(null);
  });
  lg.addEventListener("pointerleave", e => {
    if (e.pointerType === "touch") return;
    TL_FOCUS.skipHover = null;
    if (TL_FOCUS.hover != null) tlHoverFocus(null);
  });
}
function drawTimeline() {
  const box = document.getElementById("tlbox"); if (!box?.clientWidth || !TLH) return;
  tlBind(box); tlFrame();
  const {pGroups, showPoolFilter, grpKey, pool, visHs, hostRows, canHideIdle, hideIdle} = tlVisibleState(TLH.hs, TLH.showHost);
  TL_POOL = pool;
  const visPools = TLH.showHost ? tlVisiblePools(showPoolFilter ? TL_POOL : "") : [];
  const poolById = new Map(visPools.map(p => [p.id, p]));
  const placedPools = new Set();
  const lastIdxByPool = new Map();
  visHs.forEach((h, idx) => { if (h.pool_id) lastIdxByPool.set(h.pool_id, idx); });
  const range = tlRange(), {t0, t1} = range, rows = [], used = new Set();
  ensureOverviewOcc(range);
  const inWin = xs => { let on = false; for (const x of xs) if (occEnd(x, D.generated) > t0 && x.t0 < t1) { on = true; used.add(tlLegendKey(x)); } return on; };
  let idleCount = 0, hiddenIdle = 0;
  const grp = TLH.showHost;
  const sep = visHs.length > 1 || visPools.length > 0;     // 多台主机或含池待领行时每组第一行上面画淡分隔线
  hostRows.forEach(({h, oc, gs, cpu}, idx) => {
    let first = true;
    const hGrp = grp ? h.id : "", hCls = h.online === false ? "off" : "";
    for (const g of gs) {
      const {xs, lay} = oc.card(g.i), active = inWin(xs);     // 多卡任务每张卡各画一条，各自分道
      const key = `card:${h.id}:${g.i}`;
      if (canHideIdle && !active && !TL.lk?.rows.has(key)) {
        idleCount++;
        if (hideIdle) { hiddenIdle++; continue; }
      }
      const isFirst = first;
      rows.push({key, h: lay.h, gap: 0, sep: sep && isFirst, grp: hGrp, grpCls: hCls, draw: (y, hh, c) => cardRow(h, g, xs, lay, y, hh, c), lab: (y, hh, c) => cardLab(h, g, y, hh, c, isFirst)});
      first = false;
    }
    if (cpu.length) {
      inWin(cpu);
      const lay = oc.cpuLay, isFirst = first;
      rows.push({key: `cpu:${h.id}`, h: lay.h, gap: 0, sep: sep && isFirst, grp: hGrp, grpCls: hCls, draw: (y, hh, c) => cardRow(h, null, cpu, lay, y, hh, c), lab: (y, hh, c) => cardLab(h, null, y, hh, c, isFirst)});
    }
    if (h.pool_id && lastIdxByPool.get(h.pool_id) === idx && poolById.has(h.pool_id)) {
      const p = poolById.get(h.pool_id);
      rows.push(tlPoolWaitRowObj(p, sep, grp, inWin));
      placedPools.add(p.id);
    }
  });
  for (const p of visPools) {
    if (!placedPools.has(p.id)) rows.push(tlPoolWaitRowObj(p, sep && rows.length > 0, grp, inWin));
  }
  if (!tlBusy()) {
    if (TL_FOCUS.locked && !used.has(TL_FOCUS.locked)) TL_FOCUS.locked = null;
    if (TL_FOCUS.hover && !used.has(TL_FOCUS.hover)) TL_FOCUS.hover = null;
  }
  const ctl = document.getElementById("tlctl");
  if (ctl) {
    const pflt = showPoolFilter
      ? `<div class="seg" role="group" aria-label="按算力池筛选时间线"><button type="button" data-tlpool="" class="${!TL_POOL ? "on" : ""}">全部</button>`
        + pGroups.map(g => `<button type="button" data-tlpool="${esc(grpKey(g))}" class="${TL_POOL === grpKey(g) ? "on" : ""}">${esc(g.label)}</button>`).join("") + `</div>` : "";
    const idleBtn = !TLH.showHost && canHideIdle && idleCount > 0
      ? (hideIdle ? `<button type="button" class="lnk sm" data-tlidle aria-pressed="true">已隐藏 ${hiddenIdle} 张空闲卡，点此展开</button>`
        : `<button type="button" class="lnk sm" data-tlidle aria-pressed="false">隐藏空闲卡（${idleCount} 张）</button>`)
      : TLH.showHost && canHideIdle && hideIdle && hiddenIdle > 0
      ? `<span class="sm mut">已隐藏 ${hiddenIdle} 张空闲卡（可在「显示 ▾」展开）</span>` : "";
    const occHint = OCC_FULL.inflight > 0 && !OCC_FULL.occ ? `<span class="sm mut">加载 7 天历史中…</span>`
      : OCC_PLAN.inflightH > 0 ? `<span class="sm mut">加载更多未来排队中…</span>`
      : OCC_FULL.err && !OCC_FULL.occ && occNeedDays() > (D.occ_days || 7) ? `<span class="sm mut">7 天历史取不到</span>`
      : OCC_PLAN.err && occNeedPlanH() > occCoveredPlanH() ? `<span class="sm mut">未来排队取不到</span>` : "";
    const h = pflt + idleBtn + occHint;
    if (ctl._tlh !== h) ctl.innerHTML = ctl._tlh = h;     // 拖着时每帧都画：没变不写
  }
  const stuckEl = document.getElementById("tlstuck");
  if (stuckEl) {
    const stuckPools = TLH.showHost
      ? (D.pool?.pools || []).filter(p => !showPoolFilter || !TL_POOL || (TL_POOL !== "__other__" && p.id === TL_POOL))
      : [];
    const stuckItems = collectTimelineStuck(visHs, stuckPools);
    const sh = tlStuckBarHtml(stuckItems);
    const stTip = stuckItems.map(x => x.tipLine).join("\n");
    if (stuckEl._tlh !== sh || stuckEl._tlt !== stTip) {
      stuckEl.innerHTML = stuckEl._tlh = sh;
      stuckEl._tlt = stTip;
      if (stTip) stuckEl.setAttribute("data-tip", stTip);
      else stuckEl.removeAttribute("data-tip");
    }
  }
  const marks = [...new Map(D.projects.flatMap(p => p.markers || []).map(m => [m.label + m.ts, m])).values()];
  const hasOmittedCpu = visHs.some(h => h.occ_cpu_omitted) && !OCC_FULL.occ && LIVE;
  const more = !rows.length && hiddenIdle
    ? `<div class="empty">当前时间段共 ${hiddenIdle} 张空闲卡已隐藏，<button type="button" class="lnk" data-tlidle>点此展开</button></div>`
    : !rows.length && hasOmittedCpu
    ? `<div class="empty">${OCC_FULL.inflight > 0 ? "正在加载近 7 天历史…" : OCC_FULL.err ? "7 天历史取不到" : "近 48 小时无任务记录，切换「7 天」或「全部」可查看更早历史。"}</div>` : "";
  const orderedUsed = tlLegendOrder([...used]);
  const firstKey = orderedUsed.find(p => p !== "__other__");
  const firstCol = !firstKey ? "var(--faint)"
    : firstKey.startsWith("__person__:") ? personColor(firstKey.slice("__person__:".length)) : color(firstKey);
  const firstSelfKey = orderedUsed.find(p => p !== "__other__" && !p.startsWith("__person__:") && isSelfProject(p));
  const selfCol = firstSelfKey ? color(firstSelfKey) : firstCol;
  tlShow(box, rows, {markers: marks, sepGap: grp ? 6 : 5, grpBar: grp, lw: grp ? (box.clientWidth < 600 ? 90 : 124) : 0, more,
    items: () => [...occItems(firstCol, "", selfCol), expiryLegend()]});
  const lg = document.getElementById("tllegend");
  if (lg) {
    tlBindLegend(lg);
    if (MORPH_OK) {
      const sig = orderedUsed.map(k => `${k}:${k === "__other__" ? "" : k.startsWith("__person__:") ? personColor(k.slice("__person__:".length)) : `${color(k)}:${tlLegendLabel(k)}:${isSelfProject(k) ? 1 : 0}`}`).join("|");
      if (lg._tlsig !== sig) { lg.innerHTML = tlLegendHtml(orderedUsed); lg._tlsig = sig; }
    } else {
      const lgh = tlLegendHtml(orderedUsed);
      if (lg._tlh !== lgh) lg.innerHTML = lg._tlh = lgh;
    }
  }
  tlApplyFocus({fromDraw: true});
}
// 一台主机的占用按卡拆好、各自分道（#650）：只随数据（occOf 给的数组）变，拖动、缩放每帧不再重拆重排。分道按全部任务排，不随视图变（#143）
const OCC_ROWS = new WeakMap();
const OCC_POOL_ROWS = new WeakMap();
function occRows(oc) {
  let r = OCC_ROWS.get(oc);
  if (r) return r;
  const cards = new Map(), cpu = oc.filter(isCpuOcc).map(x => ({...x}));
  r = {cpu, cpuLay: tlRowLayout(tlPack(cpu), OCC_CARD_LAY),
    card: i => { if (!cards.has(i)) { const xs = oc.filter(x => x.g?.includes(i)).map(x => ({...x})); cards.set(i, {xs, lay: tlRowLayout(tlPack(xs), OCC_CARD_LAY)}); } return cards.get(i); }};
  OCC_ROWS.set(oc, r);
  return r;
}
// 算力池待领泳道：g=[] 表示未定位具体卡号/落机，绝不走物理机 CPU 行判定；多条重叠时段按 OCC_OTHER_LAY 错行分道
function occPoolRows(oc) {
  let r = OCC_POOL_ROWS.get(oc);
  if (r) return r;
  const xs = oc.map(x => ({...x}));
  r = {xs, lay: tlRowLayout(tlPack(xs), OCC_OTHER_LAY)};
  OCC_POOL_ROWS.set(oc, r);
  return r;
}
function poolWaitLab(p, xs, y, hh, c) {
  const name = p.label || p.id || "算力池";
  const suf = "· 池待领", fullLab = `${name} ${suf}`, tx = 9;
  const rowTip = `${name} 池待领：${xs.length} 个共享清单预计时段（尚未定具体落机或卡位，实际随认领变化）`;
  const fitName = fit(name, Math.max(24, c.L - tx - 6 - textW(" " + suf)));
  return `<text class="tl-lbl tl-plbl" x="${tx}" y="${y + hh / 2 + 3.5}" aria-label="${esc(fullLab)}" ${tip(rowTip)}><tspan class="tl-hn">${esc(fitName)}</tspan><tspan class="tl-hs"> ${esc(suf)}</tspan></text>`;
}
function poolWaitGpuDesc(x) {
  if (typeof x.gpu_n === "number" && Number.isInteger(x.gpu_n) && x.gpu_n >= 0) {
    return x.gpu_n > 0 ? `${x.gpu_n} 卡` : "纯 CPU";
  }
  return "卡位待定";
}
function poolWaitRow(p, xs, lay, y, hh, c) {
  let s = `<rect x="${c.L}" y="${y + hh / 2 - .5}" width="${c.PW}" height="1" fill="var(--line)"/>`;
  s += occBars(xs, y, hh, c, {layout: lay, color: proj => proj ? color(proj) : "var(--faint)",
    isSelf: isSelfOcc, focusKey: tlLegendKey, activeFocus: tlActiveFocusKey(),
    label: x => x.other || !x.p ? otherJobLabel(x) : (x.n || ""),
    text: x => (x.other || !x.p ? otherJobLabel(x) : `${projName(x.p, {always: true, plain: true})}${x.lane ? x.lane + " · " : ""}${x.n || ""}`)
      + `\n算力池待领（预计） · ${occTimeText(x, D.generated)}· ${poolWaitGpuDesc(x)}`});
  return s;
}
// 一张卡（g 为空是纯 CPU）一行的左栏行名（时间线的 lab，#650：拖着平移时不跟着绘图区挪）
function cardLab(h, g, y, hh, c, isFirst = true) {
  const info = h.status?.info, q = info?.cpu_quota || info?.nproc;
  const rowTip = g ? `${h.label} GPU ${g.i}：现在 ${mb2g(g.used)} / ${mb2g(g.total)} GiB`
    : `${h.label} 纯 CPU 任务${info?.cpu_used != null && q ? `：现在 CPU ${g1(info.cpu_used)} / ${g1(q)} 核` : ""}`;
  const suf = g ? "卡 " + g.i : "CPU";
  if (!TLH.showHost) return `<text x="0" y="${y + hh / 2 + 3.5}" style="font-size:10.5px" ${tip(rowTip)}>${esc(fit(suf, c.L - 6))}</text>`;
  const hn = hostShort(h), fullLab = `${hn} ${suf}`, tx = 9;
  const fitHn = fit(hn, Math.max(24, c.L - tx - 6 - textW(" " + suf)));
  return `<text class="tl-lbl" x="${tx}" y="${y + hh / 2 + 3.5}" aria-label="${esc(fullLab)}" ${tip(rowTip)}><tspan class="tl-hn${isFirst ? "" : " tl-hn-sub"}">${esc(fitHn)}</tspan><tspan class="tl-hs"> ${esc(suf)}</tspan></text>`;
}
// 一张卡一行的绘图区：中线、占用条、租期到期线、临时主机参考释放线（时间线的 draw；c 可能是左右多画的范围，#650）
function cardRow(h, g, xs, lay, y, hh, c) {
  let s = `<rect x="${c.L}" y="${y + hh / 2 - .5}" width="${c.PW}" height="1" fill="var(--line)"/>`;
  s += occBars(xs, y, hh, c, {layout: lay, color: p => p ? color(p) : "var(--faint)",
    isSelf: isSelfOcc, focusKey: tlLegendKey, activeFocus: tlActiveFocusKey(),
    label: x => x.other || !x.p ? otherJobLabel(x) : (x.n || ""),
    text: x => (x.other || !x.p ? otherJobLabel(x) : `${projName(x.p, {always: true, plain: true})}${x.lane ? x.lane + " · " : ""}${x.n || ""}`)
      + `\n${occState(x)} · ${occTimeText(x, D.generated)}· ${x.g?.length ? "卡 " + x.g.join(",") : "纯 CPU"}`
      + (x.after ? `\n等 ${afterText(x.after)} 跑完才轮到` : "")});
  s += expiryLine(h, y, hh, c, D.generated);
  return s;
}

// 记录卡：最近跑完、事件、临时指令等平时不看的，合成一张，默认收成一行；点哪项展开哪项，再点收起
function recCard(key, tabs) {
  const open = !!ST.get("cardOpen", {})["rec:" + key], cur = tabs.find(t => t.id === ST.get("recTab", {})[key]) || tabs[0];
  return `<details class="card fold" data-fold="rec:${key}" ${open ? "open" : ""}><summary class="chd" style="flex-wrap:wrap">${icon("chev")}<b>记录</b>
    ${tabs.map(t => `<span class="rtab ${open && t === cur ? "on" : ""}" data-rtab="${t.id}" data-rkey="${key}" role="button">${t.name}<span class="mut">${t.note}</span></span>`).join("")}</summary>${open ? cur.body() : ""}</details>`;
}

/* ---------- 表格（总览与主机页共用） ---------- */
const OPEN = new Set(ST.get("open", []));           // 展开了详情的任务
const jobKey = j => [j.h?.id, j.root, j.queue, j.name].join("|");

function etaOf(j) {
  // 先用项目看板按日志算的进度；没有就用 worker 推演里这条在跑的（plan 的 run 条）；再按 worker 给这条清单行的预计时长（状态 queues[].dur，
  // 同类历史、实际/估时比值，#140）；都没有才按清单估时；他人任务仅消费后端解析好的精确 t1，省略 t1 时返回 null（绝不拿 est_min 兜底，#1187）
  const p = j.prog || {}, t0 = j.t0, at = (ts, src) => ({ts, rem: ts - D.generated, src});
  if (isOtherJob(j)) {
    return typeof j.t1 === "number" && Number.isFinite(j.t1) ? at(j.t1, "预计结束") : null;
  }
  const ph = ephemeralPhase(j);
  if (ph && ph.key !== "running") return null;    // 临时主机准备阶段（#576）不推演结束，也不拿 worker 推演或估时补一个
  if (p.eta_ts) return at(p.eta_ts, p.eta_source || "项目看板");
  const r = planLanes(j.h || {}).flatMap(l => l.jobs).find(x => x.run && x.name === j.name);
  if (r?.t1) return at(r.t1, "worker 推演");
  const d = ((j.h?.status?.queues || []).find(q => q.root === j.root && q.jobs === j.queue)?.dur || {})[j.name];
  if (d?.min && t0) return at(t0 + d.min * 60, d.src || "worker 预计时长");
  if (j.est_min && t0) return at(t0 + j.est_min * 60, "清单估时");
  return null;
}

// 工作台统一构造任务日志终端图标按钮（运行中表行内/展开底栏、主机抽屉与算力池槽位共用唯一实现，#1303）
function jobLogTailBtn(j, opts = {}) {
  if (!j || isOtherJob(j)) return "";
  const project = String(j.project || j.link || "").trim();
  const job = String(j.name || j.job || "").trim();
  const jobs = String(j.queue || j.jobs || "").trim();
  if (!project || !job || !jobs) return "";
  const host = logTailHostForJob(j, opts.hostObj || j.h, D?.regs);
  if (!host) return "";
  if (typeof logTailVisible === "function" && !logTailVisible({project, host})) return "";
  return logTailBtn({
    project,
    host,
    jobs,
    job,
    attempt_id: j.attempt_id || "",
    root: j.root || "",
    artifact_dir: j.artifact_dir || "",
  }, opts);
}

function jobsTable(rows, showHost, fold = false) {
  if (!rows.length) return `<div class="empty">没有任务在跑。</div>`;
  const n = showHost ? 10 : 9, f = fold ? tkFold(rows, TK_RUN, tkPinJ, "run") : {rows, hid: 0};
  rows = f.rows;
  return `<div class="scroll"><table class="jobtbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>项目</th><th>任务</th>${showHost ? "<th>主机</th>" : ""}<th>进度</th><th>预计结束</th><th class="r">已运行</th><th>GPU</th>
    <th class="r">显存 GiB</th><th class="r">内存 GiB</th><th class="r">核</th></tr>` + rows.map(j => {
    const h = j.h, hGpus = h?.status?.info?.gpus || [];
    const u = j.use || {}, t0 = j.t0, wg = u.with_gpu || [], anon = isOtherJob(j);
    const key = anon ? "" : jobKey(j), open = !anon && OPEN.has(key);
    const gpuMulti = (jobGpuCount(j) || 0) > 1;
    const gpuTxt = gpuIndexText(j, hGpus, {prefix: gpuMulti});
    const vd = gpuMulti ? vramDistInfo(j, hGpus) : null;
    const vramTipAttr = vd && (vd.cards.length > 1 || vd.cardPeakMb != null) ? tip(vd.tip) : "";
    const vramUnbal = vd?.unbalanced ? ` <span class="badge b-warn tag-sm">不均</span>` : "";
    const ex = j.excl ? (wg.length ? `<span class="badge b-bad" ${tip("独占任务运行期间同卡出现过：" + wg.join("、"))}>独占被打扰</span>`
                                   : `<span class="badge b-ok">独占${j.excl === "host" ? "整机" : "卡"}</span>`) : "";
    const old = anon ? ""
      : j.kind === "ephemeral" ? ""
      : j.src !== "worker" ? `<span class="badge b-mute" ${tip("旧 gpu_queue.sh 在跑：只统计用量，不归 worker 管")}>旧队列</span>`
      : j.kind === "slot" ? `<span class="badge b-mute" ${tip("项目自己的监督进程申请的单元（labmon_worker.py slot）")}>单元</span>` : "";
    const pr = anon ? otherProgSteps(j) : j.prog?.progress;
    const pct = anon && typeof j.prog_pct === "number" && Number.isFinite(j.prog_pct)
      ? Math.max(0, Math.min(100, Math.round(j.prog_pct))) : null;
    const e = etaOf(j), barBg = anon ? otherPersonColor(j) : color(j.project);
    const prog = pr ? `<div class="prog">${segBar([{w: pr[1] ? Math.min(100, Math.max(0, 100 * pr[0] / pr[1])) : 0, bg: barBg}], {cls: "bar"})}<span class="sm num nw bar-val w-prog" ${tip(`${pr[0]}/${pr[1]}`)}>${pr[0]}/${pr[1]}</span></div>`
      : pct != null ? `<div class="prog" ${tip(`进度 ${pct}%`)}>${segBar([{w: pct, bg: barBg}], {cls: "bar"})}<span class="sm num nw bar-val w-prog">${pct}%</span></div>`
      : e && t0 ? `<div class="prog" ${tip("没有进度行，按估时画")}>${segBar([{w: e.ts > t0 ? Math.min(100, 100 * (D.generated - t0) / (e.ts - t0)) : 0, bg: barBg, cls: "hatch"}], {cls: "bar"})}<span class="sm mut nw bar-val w-prog">估</span></div>` : `<span class="mut">—</span>`;
    const eta = e ? `<span class="nw" ${tip("依据：" + e.src)}>${e.rem < 0 ? `<span style="color:var(--warn)">超时 ${dur(-e.rem)}</span>` : `剩 ${dur(e.rem)} · ${tsHM(e.ts)}`}</span>` : `<span class="mut">—</span>`;
    const nameHtml = anon ? `<span class="nw${otherPersonName(j) ? "" : " mut"}">${esc(otherJobLabel(j, "run"))}</span>` : `<span class="nw">${esc(j.name)}</span>`;
    const rowLtBtn = anon ? "" : jobLogTailBtn(j, {cls: "j-lt"});
    const nameCell = rowLtBtn
      ? `<div class="j-nm-row"><span class="j-nm-main">${nameHtml}${old ? ` ${old}` : ""}${ex ? ` ${ex}` : ""}</span>${rowLtBtn}</div>`
      : `${nameHtml} ${old}${ex}`;
    const trAttr = anon ? ` class="job job-anon"` : ` class="link job ${open ? "open" : ""}" tabindex="0" aria-expanded="${open}" data-job="${esc(key)}" data-mk="j:${esc(key)}"`;     // data-mk：局部更新按它对齐行（morphHtml）；他人行加 job job-anon 复用窄屏卡片网格且不可点击展开
    let tr = `<tr${trAttr}><td>${projCell(j)}</td><td>${nameCell}</td>
      ${showHost ? `<td class="nw"><a href="${esc(DH.host(h.id))}" data-drw="${esc(DH.host(h.id))}">${esc(hostShort(h))}</a></td>` : ""}
      <td>${prog}</td><td class="sm">${eta}</td><td class="r">${t0 ? dur(D.generated - t0) : "—"}</td><td class="sm nw">${esc(gpuTxt)}</td>
      <td class="r" ${vramTipAttr}>${u.vram != null ? esc(mb2gs(u.vram)) : "—"} <span class="mut">/ ${u.vram_peak != null ? esc(mb2gs(u.vram_peak)) : "—"}</span>${vramUnbal}</td>
      <td class="r">${u.ram != null ? esc(g1s(u.ram)) : "—"} <span class="mut">/ ${u.ram_peak != null ? esc(g1s(u.ram_peak)) : "—"}</span></td><td class="r">${u.cores != null ? esc(g1s(u.cores)) : "—"}</td></tr>`;
    if (open) tr += `<tr class="detail" data-mk="jd:${esc(key)}"><td colspan="${n}">${jobDetail(j)}</td></tr>`;
    return tr;
  }).join("") + tkMore("run", f, n, "在跑的") + `</table></div>`;
}

// 推模式单任务临时实例的用量口径与 GPU 活动（任务明细里两行）：所用卡近 10 分钟、1 小时的平均取主机的 gpu_busy（客户端 10 秒一采的滑窗），
// 运行期平均 < 1% 时直说这一路基本没用 GPU，免得把全 0 读成采集坏了
function ephemeralUseRows(j) {
  const u = j.use || {}, rows = [];
  rows.push(["用量口径", "这一路独自在这台实例上跑：CPU、内存是整台容器的（含 Notebook 与上报进程），显存是所用卡的整卡值"]);
  if (!(j.gpus || []).length) return rows;
  const gb = j.h?.status?.gpu_busy || {}, bs = (j.gpus || []).map(x => gb[x]).filter(Boolean);
  const avg = k => { const v = bs.map(b => b[k]).filter(x => x != null); return v.length ? v.reduce((a, x) => a + x, 0) / v.length : null; };
  const m10 = avg("m10"), h1 = avg("h1"), pk = u.vram_peak, pkTxt = pk != null ? `，峰值显存 ${mb2gs(pk)} GiB` : "";
  const idle = u.util_mean != null && u.util_mean < 1 ? `这一路基本没用 GPU：运行期平均 ${g1s(u.util_mean)}%${pkTxt}。` : "";
  const recent = m10 == null && h1 == null ? ""
    : `所用卡近 10 分钟平均 ${m10 == null ? "—" : g1s(m10) + "%"}、近 1 小时 ${h1 == null ? "—" : g1s(h1) + "%"}`
      + (m10 > 0 ? "（近 10 分钟内用过 GPU，间歇用卡的任务大多时候显示 0）" : h1 > 0 ? "（近 10 分钟没用，近 1 小时内用过）" : h1 === 0 ? "（近 1 小时都没用过 GPU）" : "");
  if (idle || recent) rows.push(["GPU 活动", esc(idle + recent)]);
  return rows;
}

// 任务的 CPU 与读写（运行中的 use、跑完的用量行同一套字段）：峰值是 1 分钟窗口的；读写是 read/write 的量，共享盘与命中页缓存的都算
const ioText = x => [x.cores_peak != null ? `CPU 峰值 ${g1(x.cores_peak)} 核` : null,
  x.rd_b != null ? `读 ${G(x.rd_b)}${x.rd_peak != null ? `（峰值 ${g1(x.rd_peak)} MiB/s）` : ""}、写 ${G(x.wr_b)}${x.wr_peak != null ? `（峰值 ${g1(x.wr_peak)} MiB/s）` : ""}` : null]
  .filter(Boolean).join("；");
// 清单的 cpus=、io= 提示（运行中、等待中的任务带着）
const hintText = x => [x.cpus != null ? `cpus=${x.cpus}` : null, x.io ? `io=${x.io}` : null].filter(Boolean).join(" ");
const HINT_NOTE = "cpus= 进 CPU 记账，io= 只记录";
// 任务的资源估计一句（等待项与运行中任务的 est；旧 worker 没有 cpus）：内存（ram_src）与显存（src）来源相同时只写一次
const estText = e => `${e.ram_src === e.src ? `内存 ${g1(e.ram)} GiB、每卡显存 ${g1(e.vram)} GiB（${e.src}）` : `内存 ${g1(e.ram)} GiB（${e.ram_src || ""}）、每卡显存 ${g1(e.vram)} GiB（${e.src}）`}${e.cpus != null ? `、CPU ${e.cpus} 核（${e.cpu_src}）` : ""}`;

function jobDetail(j) {
  const u = j.use || {}, p = j.prog || {}, wg = u.with_gpu || [], wh = u.with_host || [], e = etaOf(j);
  const kv = [
    ["命令", j.cmd ? `<code>${esc(j.cmd)}</code>` : `<span class="mut">（没有记录）</span>`],
    j.kind === "ephemeral" ? ["来源", `${esc(j.project)} 的临时主机上报`] : j.kind === "slot" ? ["来源", `${esc(j.project)} 的单元申请`] : ["队列", `<code>${esc(j.root)}/${esc(j.queue)}</code>${j.src === "worker" ? "" : `<span class="mut">（旧 gpu_queue.sh）</span>`}`],
    ...(j.artifact_dir ? [["产物目录", `<code>${esc(j.artifact_dir)}</code>`]] : []),
    ["日志", `${j.log ? `<code>${j.root ? esc(j.root) + "/" : ""}${esc(j.log)}</code>` : "—"}`],
    j.kind === "ephemeral" ? ["开始", ts(j.t0)] : ["进程", `PID ${esc(j.pid)}，${u.nproc ?? "?"} 个进程，开始于 ${ts(j.t0)}`],
    ...(ephemeralPhase(j) && ephemeralPhase(j).key !== "running" ? [["阶段", ephemeralPhaseBadge(j) + ` <span class="sm mut">（暂停 noprogress 与 ETA 推演）</span>`]] : []),
    // 有进度行、还算不出速度（进度刚开始、刚换段、这段不打进度）写“暂无速度”，没有进度行才写“没有进度行”（#17 维护者定）
    ["速度", p.rate_per_min ? `${g1(p.rate_per_min)} 步/分（预计结束依据：${esc(p.eta_source || "—")}）`
      : e ? `${p.progress ? `暂无速度（进度 ${esc(p.progress[0])}/${esc(p.progress[1])}）` : "没有进度行"}，预计结束依据：${esc(e.src)}` : "—"],
    ["同卡", wg.length ? esc(wg.join("、")) : "无"], ["同机", wh.length ? esc(wh.join("、")) : "无"],
    ...(j.kind === "ephemeral" ? ephemeralUseRows(j) : []),
  ];
  if (j.est) kv.push(["记账", `内存 ${g1(j.acct?.ram)} GiB${j.ram_shrunk && typeof j.ram_shrunk.peak === "number" && Number.isFinite(j.ram_shrunk.peak) && typeof j.ram_shrunk.from === "number" && Number.isFinite(j.ram_shrunk.from) ? `（已按实测峰值 ${g1(j.ram_shrunk.peak)} GiB 收缩，原提示 ${g1(j.ram_shrunk.from)} GiB）` : ""}、显存 ${mb2g(j.acct?.vram)} GiB${j.acct?.cpu != null ? `、CPU ${g1(j.acct.cpu)} 核` : ""}${j.vrel ? `，显存已让出（GPU 段 ${tsNear(j.vrel)} 结束）` : ""}（内存、显存 = max(估计值, 实测)；手写 ram= 稳定运行满 30 分钟且物理水位充裕时按实测峰值保守收缩；用卡的进程都退出满 3 分钟、同类近几次 GPU 段结束后都没再回卡时，显存按实测让出；CPU 开跑满 3 分钟后按近 3 分钟窗口核数回收；估计 ${esc(estText(j.est))}）`]);
  const hGpus = j.h?.status?.info?.gpus || [];
  const isMultiGpu = (jobGpuCount(j) || 0) > 1;
  const vdHtml = isMultiGpu ? vramDistHtml(j, hGpus) : "";
  if (isMultiGpu) {
    const gTxt = gpuIndexText(j, hGpus);
    kv.push(["多卡与显存", `<span class="nw">${esc(gTxt)}</span>${vdHtml ? ` ${vdHtml}` : ""}`]);
  }
  if (j.tag || j.stop) kv.push(["tag / 停法", `${esc(j.tag || "—")} / ${esc(j.stop || "—")}`]);
  if (u.rd != null || u.cores_peak != null) kv.push(["CPU 与读写", [`此刻 ${esc(g1s(u.cores))} 核、读 ${g1(u.rd)} / 写 ${g1(u.wr)} MiB/s`, ioText(u)].filter(Boolean).join("；")]);
  if (hintText(j)) kv.push(["资源提示", `${esc(hintText(j))} <span class="mut">（${HINT_NOTE}）</span>`]);
  const ltBtn = jobLogTailBtn(j, {withLabel: true});
  return `<div class="kv">${kv.map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("")}</div>`
    + (j.tail?.length ? `<pre class="tail">${esc(j.tail.join("\n"))}</pre>` : `<div class="empty">没有日志末尾。</div>`)
    + `<div class="row wrap sm" style="margin-top:6px;gap:8px">${ltBtn}${visibleProject(j.link) ? `<a href="#/p/${encodeURIComponent(j.link)}">在项目页看 →</a>` : ""}</div>`;
}

// 共有算力池等待表按需分页加载状态（总览页与算力池页共用，#1253）：
// 每池首屏沿用 /overview.json 的前 120 条，用户点击「加载更多」后经 /api/pool/<id>/queue.json 增量追加到底；
// 快照刷新时保留已载入条数并静默续拉同步，不突然塌缩回首屏。
const POOL_Q_PAGE = 120;
const POOL_Q_MORE = Object.create(null);

function poolQueueView(p) {
  const baseItems = Array.isArray(p?.queue?.items) ? p.queue.items : [];
  const rawTotal = Number(p?.queue?.items_total);
  const baseTotal = Number.isFinite(rawTotal) && rawTotal > baseItems.length ? rawTotal : baseItems.length;
  const baseTrunc = baseTotal > baseItems.length || !!p?.queue?.items_truncated;
  const pid = p?.id;
  const st = pid ? POOL_Q_MORE[pid] : null;
  if (!st) {
    return {items: baseItems, total: baseTotal, hasMore: baseTrunc, loading: false, err: null, needSync: false};
  }
  const gen = D.generated;
  const stNewer = !!(st.fullFromZero && st.dataGen != null && gen != null && st.dataGen > gen);
  if (!baseTrunc && !st.loading && !stNewer) {
    delete POOL_Q_MORE[pid];
    return {items: baseItems, total: baseTotal, hasMore: false, loading: false, err: null, needSync: false};
  }
  if (st.fullFromZero) {
    // 跨代次重建后的整段列表已从 offset=0 覆盖首屏，直接整体替换旧 D 首屏，严禁拼接旧代次前 120 条
    const items = st.items;
    const total = Math.max(st.total || 0, items.length);
    const hasMore = items.length < total && (st.hasMore !== false);
    const upToDate = st.dataGen === gen || st.snapGen === gen || (st.dataGen != null && gen != null && st.dataGen >= gen);
    const needSync = !upToDate && LIVE && st.wantCount > baseItems.length && !st.loading && st.syncErrGen !== gen;
    return {items, total, hasMore, loading: !!st.loading, err: st.err || null, needSync};
  }
  if (st.snapGen === gen) {
    const items = st.items.length ? [...baseItems, ...st.items] : baseItems;
    const total = Math.max(st.total || baseTotal, items.length);
    const hasMore = items.length < total && (st.hasMore !== false);
    return {items, total, hasMore, loading: !!st.loading, err: st.err || null, needSync: false};
  }
  // 快照已刷新但用户之前加载过更多页：先展示上次合并结果防塌缩，再由调用方触发静默同步
  const items = st.items.length ? [...baseItems, ...st.items] : baseItems;
  const total = Math.max(baseTotal, items.length);
  const hasMore = items.length < total;
  const needSync = LIVE && st.wantCount > baseItems.length && !st.loading && st.syncErrGen !== gen;
  return {items, total, hasMore, loading: !!st.loading, err: st.err || null, needSync};
}

function _mergePoolQueueMeta(body) {
  if (!body || typeof body !== "object") return;
  if (body.colors && typeof body.colors === "object") {
    D.colors = D.colors || {};
    for (const [k, v] of Object.entries(body.colors)) if (!(k in D.colors)) D.colors[k] = v;
  }
  if (body.proj_meta && typeof body.proj_meta === "object") {
    D.proj_meta = D.proj_meta || {};
    for (const [k, v] of Object.entries(body.proj_meta)) if (!(k in D.proj_meta)) D.proj_meta[k] = v;
  }
}

// 从 offset=0 严格按同一快照代次拉齐 [0, targetCount) 完整列表（批次间发生代次变化最多重建 1 次，绝不跨代次拼接，#1253）
async function _fetchPoolQueueFromZero(pid, targetCount, seq, st, fallbackTotal, maxRebuild = 1) {
  for (let attempt = 0; attempt <= maxRebuild; attempt++) {
    const collected = [];
    let curOff = 0;
    let total = fallbackTotal;
    let hasMore = false;
    let batchGen = null;
    let genDrift = false;
    while (collected.length < targetCount) {
      const lim = Math.min(500, targetCount - collected.length);
      const key = `pq:${pid}:0:${curOff}:${lim}`;
      etagClear(key);
      const res = await etagFetch(`api/pool/${encodeURIComponent(pid)}/queue.json?offset=${curOff}&limit=${lim}`, key, {retry: true});
      if (seq !== st.req) return null;
      const body = res.body || {};
      _mergePoolQueueMeta(body);
      const rg = body.generated ?? null;
      if (batchGen == null) batchGen = rg;
      else if (rg != null && rg !== batchGen) { genDrift = true; break; }
      const got = Array.isArray(body.items) ? body.items : [];
      for (const row of got) collected.push(row);
      const tot = Number(body.total);
      if (Number.isFinite(tot) && tot >= 0) total = tot;
      hasMore = !!body.has_more;
      if (!got.length || !hasMore) break;
      curOff += got.length;
    }
    if (!genDrift) {
      return {items: collected, total, hasMore, dataGen: batchGen, fullFromZero: true};
    }
  }
  throw new Error("排队快照更新中，请稍后重试");
}

function loadPoolQueueMore(pid, {foldKey = "", sync = false} = {}) {
  if (!LIVE || !pid) return Promise.resolve(false);
  const p = (D.pool?.pools || []).find(x => x && x.id === pid);
  if (!p) return Promise.resolve(false);
  const baseItems = Array.isArray(p.queue?.items) ? p.queue.items : [];
  const baseLen = baseItems.length;
  const gen = D.generated;
  let st = POOL_Q_MORE[pid];
  if (!st) {
    st = POOL_Q_MORE[pid] = {
      items: [], fullFromZero: false, dataGen: gen, snapGen: gen,
      total: Number(p.queue?.items_total) || baseLen, hasMore: true,
      wantCount: baseLen, loading: false, err: null, req: 0, prom: null, syncErrGen: null,
    };
  }
  if (foldKey && !sync) {
    const f = ST.get("cardOpen", {});
    f["tk:" + foldKey] = true;
    ST.set("cardOpen", f);
  }
  if (st.loading && st.prom && (sync || st.snapGen === gen)) return st.prom;
  const seq = ++st.req;
  st.loading = true;
  st.err = null;
  if (!sync) render(false);
  const prom = (async () => {
    try {
      const curShown = st.items.length ? (st.fullFromZero ? st.items.length : baseLen + st.items.length) : baseLen;
      const curDataGen = st.items.length ? (st.dataGen ?? gen) : gen;
      const targetCount = sync
        ? Math.max(baseLen + POOL_Q_PAGE, st.wantCount || baseLen + POOL_Q_PAGE)
        : Math.max(st.wantCount || baseLen, curShown + POOL_Q_PAGE);
      if (!sync) st.wantCount = targetCount;
      const canAppend = !sync && (st.fullFromZero || st.snapGen === gen);
      if (canAppend) {
        const offset = curShown;
        const limit = POOL_Q_PAGE;
        const key = `pq:${pid}:${offset}:${limit}`;
        const res = await etagFetch(`api/pool/${encodeURIComponent(pid)}/queue.json?offset=${offset}&limit=${limit}`, key, {retry: true});
        if (seq !== st.req) return false;
        if (res.notModified) {
          st.snapGen = gen;
          st.syncErrGen = null;
          return true;
        }
        const body = res.body || {};
        const respGen = body.generated ?? null;
        if (respGen != null && curDataGen != null && respGen !== curDataGen) {
          // 服务端快照已更新：绝不将新快照 offset 拼到旧列表末尾，改为从 offset=0 整段拉齐最新代次
          const rebuilt = await _fetchPoolQueueFromZero(pid, targetCount, seq, st, Number(body.total) || baseLen);
          if (!rebuilt || seq !== st.req) return false;
          st.items = rebuilt.items;
          st.fullFromZero = true;
          st.dataGen = rebuilt.dataGen ?? respGen;
          st.snapGen = gen;
          st.total = rebuilt.total;
          st.hasMore = rebuilt.hasMore;
          st.syncErrGen = null;
          return true;
        }
        _mergePoolQueueMeta(body);
        const got = Array.isArray(body.items) ? body.items : [];
        if (got.length) st.items = [...st.items, ...got];
        const tot = Number(body.total);
        if (Number.isFinite(tot) && tot >= 0) st.total = tot;
        st.hasMore = !!body.has_more;
        st.dataGen = respGen ?? curDataGen;
        st.snapGen = gen;
        st.syncErrGen = null;
        return true;
      }
      // 跨快照静默刷新：从 offset=0 拉齐同代次 [0, targetCount)，保证与最新快照完全一致且不塌缩
      const rebuilt = await _fetchPoolQueueFromZero(pid, targetCount, seq, st, Number(p.queue?.items_total) || baseLen);
      if (!rebuilt || seq !== st.req) return false;
      st.items = rebuilt.items;
      st.fullFromZero = true;
      st.dataGen = rebuilt.dataGen ?? gen;
      st.snapGen = gen;
      st.total = rebuilt.total;
      st.hasMore = rebuilt.hasMore;
      st.syncErrGen = null;
      return true;
    } catch (e) {
      if (seq === st.req) {
        st.err = e.message || String(e);
        if (sync) st.syncErrGen = gen;
      }
      return false;
    } finally {
      if (seq === st.req) {
        st.loading = false;
        st.prom = null;
        render(false);
      }
    }
  })();
  st.prom = prom;
  return prom;
}

function syncPoolQueueMore(pid) {
  if (!LIVE || !pid) return;
  Promise.resolve().then(() => loadPoolQueueMore(pid, {sync: true}));
}

// 总览页排队汇总与池级去重（唯一实现，#859/#1253）：共有池成员机优先消费后端去重且融合积压的 pool.queue.items（含按需流式分页续页），
// 其余非池主机保留单机 waiting；旧快照无 pool.queue.items 时按 (project, root, queue, name) 对池共享项兜底去重。
function homeWaitingData(hs) {
  const hostMap = new Map((hs || []).map(h => [h.id, h]));
  const pools = D.pool?.pools || [];
  const poolHostIds = new Set();
  const managedHostIds = new Set();
  const poolHasItems = new Set();
  const managedSharedLists = new Set();
  const truncatedPools = [], myTruncatedPools = [];
  let omitted = 0, myOmitted = 0, myTruncUnknown = false;
  const normListKey = normQueueListKey;
  const out = [];
  for (const p of pools) {
    const pHids = (p.hosts || []).map(x => x.id).filter(Boolean);
    for (const hid of pHids) poolHostIds.add(hid);
    if (Array.isArray(p.queue?.items)) {
      poolHasItems.add(p.id);
      for (const hid of pHids) managedHostIds.add(hid);
      for (const rg of D.regs || []) {
        if (rg.host !== p.host_id) continue;
        for (const q of rg.queues || []) {
          const lk = normListKey(q.root, q.jobs || q.queue);
          if (lk) managedSharedLists.add(lk);
        }
      }
      const pqv = poolQueueView(p);
      if (pqv.needSync) syncPoolQueueMore(p.id);
      let shownTasks = 0, myShownTasks = 0;
      for (const item of pqv.items) {
        if (isWaitTask(item)) {
          shownTasks++;
          if (!isOtherJob(item)) myShownTasks++;
        }
        if (item.shared) {
          const lk = normListKey(item.root, item.queue);
          if (lk) managedSharedLists.add(lk);
        }
        const h = item.host ? hostMap.get(item.host) || {id: item.host, label: item.host} : null;
        out.push({...item, h, pool_id: p.id, pool_label: p.label});
      }
      const total = pqv.total > shownTasks ? pqv.total : shownTasks;
      const isTrunc = total > shownTasks || pqv.hasMore;
      if (isTrunc) {
        omitted += Math.max(0, total - shownTasks);
        truncatedPools.push({
          id: p.id, label: p.label || p.id, shown: shownTasks, total,
          canLoadMore: true, loading: pqv.loading, err: pqv.err,
        });
      }
      const myQ = finiteNum(p.my_stat?.queued);
      if (myQ != null && myQ >= 0) {
        const myTot = Math.max(myShownTasks, Math.floor(myQ));
        if (myTot > myShownTasks) {
          myOmitted += myTot - myShownTasks;
          myTruncatedPools.push({id: p.id, label: p.label || p.id, shown: myShownTasks, total: myTot});
        }
      } else if (isTrunc) {
        myTruncUnknown = true;
      }
    }
  }
  const seenBlocked = new Set();
  const seenFallback = new Set();
  for (const h of hs || []) {
    const ws = h.status?.waiting || [];
    const inPool = poolHostIds.has(h.id);
    const managedByPool = managedHostIds.has(h.id);
    for (const w of ws) {
      const shPid = typeof w.shared === "string" ? w.shared : "";
      const lk = (!isOtherJob(w) && w.root && w.queue) ? normListKey(w.root, w.queue) : "";
      const managedShared = (shPid && poolHasItems.has(shPid)) || (lk && managedSharedLists.has(lk));
      if (isBlockedQueue(w)) {
        const bk = (inPool || shPid || managedShared)
          ? [shPid || h.pool_id || "", w.project || "", lk || `${w.root || ""}|${w.queue || ""}`, w.why || ""].join("|")
          : null;
        if (bk && seenBlocked.has(bk)) continue;
        if (bk) seenBlocked.add(bk);
        out.push({...w, h});
      } else if (isWaitTask(w)) {
        const foreignShared = !!(shPid && !poolHasItems.has(shPid));
        if (managedShared || (managedByPool && !foreignShared)) continue;
        if ((inPool || shPid) && !isOtherJob(w) && w.root && w.queue && w.name) {
          const fk = [shPid || h.pool_id || "", w.project || "", lk, w.name].join("|");
          if (seenFallback.has(fk)) continue;
          seenFallback.add(fk);
        }
        out.push({...w, h});
      }
    }
  }
  const shownWait = out.filter(isWaitTask).length;
  const myShownWait = out.filter(x => isWaitTask(x) && !isOtherJob(x)).length;
  return {
    items: out, waitTotal: shownWait + omitted, omitted, truncatedPools,
    myShownWait, myWaitTotal: myShownWait + myOmitted, myOmitted, myTruncatedPools, myTruncUnknown,
  };
}
const homeWaitingList = hs => homeWaitingData(hs).items;

function waitHostById(hid) {
  if (!hid) return null;
  const h = (D.hosts || []).find(x => x.id === hid);
  if (h) return h;
  for (const p of D.pool?.pools || []) {
    const ph = (p.hosts || []).find(x => x.id === hid);
    if (ph) return ph;
  }
  return {id: hid, label: hid};
}

function waitWhereCell(x) {
  if (x.shared) {
    if (x.est_host) return `<td class="nw sm"><span class="mut">预计</span> ${esc(hostShort(waitHostById(x.est_host)))}</td>`;
    return `<td class="nw sm mut">池内自动</td>`;
  }
  const h = x.h || waitHostById(x.host);
  return `<td class="nw">${h ? esc(hostShort(h)) : `<span class="mut">—</span>`}</td>`;
}

function waitTaskCell(x, opts = {}) {
  const anon = isOtherJob(x);
  const caps = waitCapsules(x, {anon});
  if (anon) {
    const hasP = !!otherPersonName(x);
    return `<td><div class="w-task"><span class="dot" style="background:${otherPersonColor(x)}"></span><span${hasP ? "" : ` class="mut"`}>${esc(otherJobLabel(x, "wait"))}</span>${caps}</div></td>`;
  }
  const tp = x.est ? tip(`估计：${estText(x.est)}${hintText(x) ? `\n提示：${hintText(x)}（${HINT_NOTE}）` : ""}`) : "";
  const pLbl = x.project ? pname(x.project) : "";
  const pLink = x.project && visibleProject(x.link || x.project) ? (x.link || x.project) : null;
  const pHtml = pLbl
    ? (pLink ? `<a class="w-proj sm" href="#/p/${encodeURIComponent(pLink)}">${esc(pLbl)}</a>` : `<span class="w-proj sm mut">${esc(pLbl)}</span>`)
    : "";
  const canCpAct = !!(x.colab_actions && x.project && x.queue && x.name && typeof canControlPoolJob === "function" && canControlPoolJob(x));
  let cpBtns = "";
  if (canCpAct) {
    const locked = !!x.locked;
    const lockTip = locked ? tip(x.lock_reason || "任务正在启动预留中，暂不可调整或取消") : "";
    const firstBefore = opts.firstByQueue?.get(`${x.project}|${x.queue}`) || "";
    const alreadyTop = !firstBefore || firstBefore === x.name;
    const topDis = locked || alreadyTop;
    const topTip = locked ? lockTip : (alreadyTop ? tip("已在同清单可调队列最前") : "");
    const cancel = colabConfirmBtn(colabJobKey("q-rm", x.pool_id, x.project, x.queue, x.name, String(x.job_id)),
      `data-cp-act="q-rm" data-cpid="${esc(x.pool_id)}" data-proj="${esc(x.project)}" data-jobs="${esc(x.queue)}" data-job="${esc(x.name)}" data-jid="${esc(x.job_id)}"${locked ? " disabled" : ""}${lockTip ? ` ${lockTip}` : ""}`, "取消", `取消排队任务 ${x.project} / ${x.name}，将从清单中移除。`);
    cpBtns = `<span class="w-acts"><button type="button" class="btn mini-btn" data-cp-act="q-top" data-cpid="${esc(x.pool_id)}" data-proj="${esc(x.project)}" data-jobs="${esc(x.queue)}" data-job="${esc(x.name)}" data-before="${esc(firstBefore)}"${topDis ? " disabled" : ""}${topTip ? ` ${topTip}` : ""}>置顶</button>${cancel}</span>`;
  }
  return `<td ${tp}><div class="w-task"><div class="w-task-main"><span class="dot" style="background:${color(x.project)}"></span>${pHtml}<span class="w-nm">${esc(x.name)}</span>${caps}${cpBtns}</div></div></td>`;
}

function waitingTable(w, showHost, foldOrOpts = false) {
  // 新版统一简洁 6 列排队表（总览页与算力池页共用，主机页 showHost=false 为 5 列，#859）：
  // 排位 | 任务（含卡数/独占胶囊，他人为匿名「他人排队」）| 落机（showHost）| 状态（分级短标签，tooltip 放原始 why）| 已等 | 预计开跑
  // 同时兼容队列级受阻行（!name && !other），单独列在「队列受阻」。
  const opts = typeof foldOrOpts === "object" && foldOrOpts !== null ? foldOrOpts : {fold: !!foldOrOpts};
  const fold = !!opts.fold, flat = !!opts.flat, usePoolRank = !!opts.poolRank;
  const limit = opts.limit ?? TK_WAIT, keyPrefix = opts.keyPrefix || "w";
  const hi = x => {
    if (x.shared) return -1;
    const id = x.h?.id || x.host;
    const i = D.hosts.findIndex(h => h.id === id);
    return i < 0 ? 1e6 : i;
  };
  const rawJobs = (w || []).filter(isWaitTask);
  const jobs = flat ? rawJobs : [...rawJobs].sort((a, b) => {
    const ga = a.pool_id ? `p:${a.pool_id}` : `h:${hi(a)}`;
    const gb = b.pool_id ? `p:${b.pool_id}` : `h:${hi(b)}`;
    if (ga !== gb) {
      if (a.pool_id && !b.pool_id) return -1;
      if (!a.pool_id && b.pool_id) return 1;
      if (a.pool_id && b.pool_id) return a.pool_id < b.pool_id ? -1 : 1;
      return hi(a) - hi(b);
    }
    if (usePoolRank || a.pool_id != null || b.pool_id != null) {
      if (a.pool_rank == null && b.pool_rank == null) return 0;
      const ra = a.pool_rank ?? 1e9, rb = b.pool_rank ?? 1e9;
      return ra - rb || (a.start ?? 1e18) - (b.start ?? 1e18);
    }
    const ra = a.pos?.n ?? 1e9, rb = b.pos?.n ?? 1e9;
    return ra - rb || (a.start ?? 1e18) - (b.start ?? 1e18);
  });
  const qs = (w || []).filter(isBlockedQueue);
  if (!(w || []).length) return `<div class="empty">没有在等的任务。</div>`;
  const groups = [];
  const truncList = opts.waitMeta?.truncatedPools || [];
  const truncByPool = new Map(truncList.map(tr => [tr.id, tr]));
  if (flat) {
    if (jobs.length) groups.push({key: keyPrefix, label: "", h: null, poolId: jobs[0]?.pool_id || null, rows: jobs});
  } else {
    for (const x of jobs) {
      const gk = x.pool_id ? `p:${x.pool_id}` : (x.h?.id || x.host || "");
      const g = groups.at(-1);
      if (g && g.gk === gk) g.rows.push(x);
      else groups.push({gk, key: `${keyPrefix}:${gk}`, label: x.pool_id ? (x.pool_label || x.pool_id) : (x.h ? hostShort(x.h) : ""), h: x.pool_id ? null : x.h, poolId: x.pool_id || null, rows: [x]});
    }
  }
  const firstByQueue = new Map();
  for (const x of jobs) {
    if (!x.locked && x.project && x.queue && x.name && x.status !== "launching") {
      const qk = `${x.project}|${x.queue}`;
      if (!firstByQueue.has(qk)) firstByQueue.set(qk, x.name);
    }
  }
  const cols = showHost ? 6 : 5;
  const row = (x, idx) => {
    const anon = isOtherJob(x);
    const isColab = !!x.colab_wait;
    const sm = isColab && typeof colabWaitStateMeta === "function" ? colabWaitStateMeta(x) : waitStateMeta(x);
    const isPoolRow = usePoolRank || x.pool_id != null;
    const rankNum = isPoolRow ? (x.pool_rank ?? null) : (x.pos?.n ?? null);
    const rankHtml = isColab && typeof colabWaitingRankHtml === "function"
      ? colabWaitingRankHtml(x)
      : rankNum != null
        ? `#${rankNum}${x.pos?.barrier ? ` <span class="badge b-warn">屏障</span>` : ""}`
        : `<span class="mut">—</span>`;
    const rTip = rankTip(x, jobs);
    const stuck = !anon && !isColab && !x.start ? (x.stuck || stuckWhy(x)) : null;
    const staleNote = x.stale ? "主机 worker 状态已过期（显示最后已知等待状态）" : "";
    const bd = !anon && x.pos ? behindDesc(x.pos, pname) : "";
    const dbm = !anon && isColab && typeof colabDriveBlockMeta === "function" ? colabDriveBlockMeta(x.drive_block_reason) : null;
    const bdLine = bd ? `让位：${bd}` : (dbm ? dbm.text : "");
    const bdTip = bd ? `让位：${bd}${x.pos?.behind_until != null ? "（预计放行时间仅供参考，不保证准点）" : ""}` : (dbm ? `同步阻塞：${dbm.text}` : "");
    const stWhy = anon
      ? [sm.why, staleNote].filter(Boolean).join("\n")
      : [bdTip, (x.why && (!bdLine || !x.why.includes("让位："))) ? x.why : (!bdTip ? sm.why : ""), stuck ? `推演：${stuck}` : "", staleNote].filter(Boolean).join("\n");
    const stCell = `<td${bdLine ? "" : ' class="nw"'} ${stWhy ? tip(stWhy) : ""}><span class="nw"><span class="badge b-${sm.tone}">${esc(sm.label)}</span>${x.stale ? ` <span class="badge b-mute">状态过期</span>` : ""}</span>${bdLine ? `<div class="sm mut w-behind">${esc(bdLine)}</div>` : ""}</td>`;
    const etaTip = x.start ? "" : anon ? tip("暂未排出预计开跑时刻") : tip(x.pos || x.dep || x.backlog ? `推演里排不上${stuck ? "：" + stuck : ""}` : "被临时指令挡住的不推演");
    const etaCell = isColab && typeof colabWaitingEtaCell === "function"
      ? colabWaitingEtaCell(x, D.generated || Date.now() / 1000)
      : `<td class="sm nw num" ${etaTip}>${x.start ? (x.start <= D.generated + 60 ? "马上" : ts(x.start)) : `<span class="mut">—</span>`}</td>`;
    const waited = typeof x.wait_s === "number" && Number.isFinite(x.wait_s)
      ? dur(x.wait_s)
      : (x.since ? dur(D.generated - x.since) : `<span class="mut">—</span>`);
    const mk = isColab && x.job_id != null
      ? `${anon ? "wa" : "w"}:colab:${x.pool_id || ""}:${x.job_id}`
      : anon
        ? `wa:${idx}:${x.pool_id || x.h?.id || x.host || ""}:${rankNum ?? ""}`
        : `w:${[x.pool_id || x.h?.id || x.host, x.root, x.queue, x.name].map(v => v ?? "").join("|")}`;
    return `<tr data-mk="${esc(mk)}">`
      + `<td class="sm nw num" ${rTip ? tip(rTip) : ""}>${rankHtml}</td>`
      + waitTaskCell(x, {firstByQueue})
      + (showHost ? waitWhereCell(x) : "")
      + stCell
      + `<td class="r sm nw num">${waited}</td>`
      + etaCell
      + `</tr>`;
  };
  const grp = g => {
    const f = fold ? tkFold(g.rows, limit, tkPinW, g.key) : {rows: g.rows, hid: 0, open: false};
    const what = g.label ? `${esc(g.label)} ` : "";
    const lnk = g.h ? ` · <a href="${esc(DH.host(g.h.id))}" data-drw="${esc(DH.host(g.h.id))}">看主机详情</a>` : "";
    const tr = g.poolId ? truncByPool.get(g.poolId) : null;
    const moreN = tr ? Math.max(0, tr.total - tr.shown) : 0;
    let truncRow = "";
    if (tr && moreN > 0) {
      if (LIVE && tr.canLoadMore) {
        const nextN = Math.min(POOL_Q_PAGE, moreN);
        const poolLink = flat ? "" : ` · <a href="#/pool">查看算力池</a>`;
        const body = tr.loading
          ? `正在加载 ${esc(tr.label)} 更多排队（已载入 ${tr.shown} / 共 ${tr.total} 条）…`
          : tr.err
            ? `加载更多失败（${esc(tr.err)}） · <button class="lnk" type="button" data-pqmore="${esc(tr.id)}" data-pqkey="${esc(g.key)}">重试</button>${poolLink}`
            : `<button class="lnk" type="button" data-pqmore="${esc(tr.id)}" data-pqkey="${esc(g.key)}">加载更多（已显示 ${tr.shown} / 共 ${tr.total} 条，再加载 ${nextN} 条）</button>${poolLink}`;
        truncRow = `<tr class="m-empty tkmore" data-mk="ttr:${esc(tr.id)}"><td colspan="${cols}" class="sm mut">${body}</td></tr>`;
      } else {
        truncRow = `<tr class="m-empty tkmore" data-mk="ttr:${esc(tr.id)}"><td colspan="${cols}" class="sm mut">${esc(tr.label)} 共 ${tr.total} 条排队，当前列表仅显示前 ${tr.shown} 条明细（另有 ${moreN} 条未载入）${flat ? "" : ` · <a href="#/pool">查看算力池</a>`}</td></tr>`;
      }
    }
    return f.rows.map((x, i) => row(x, i)).join("") + tkMore(g.key, f, cols, what, lnk) + truncRow;
  };
  let s = jobs.length ? `<div class="scroll"><table class="waittbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th ${tip("排位顺序（悬停查看公平份额排位解释）")}>排位</th><th>任务</th>${showHost ? "<th>落机</th>" : ""}<th>状态</th><th class="r">已等</th><th ${tip("worker 推演（按同一套放行规则）预计开跑时刻")}>预计开跑</th></tr>`
    + groups.map(grp).join("") + `</table></div>`
    : `<div class="empty">没有任务在等资源。</div>`;
  if (qs.length) s += `<div class="sub">队列受阻</div><div class="scroll"><table class="waittbl wqtbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>项目</th><th>队列</th>${showHost ? "<th>主机</th>" : ""}<th>原因</th></tr>` + qs.map(x => `<tr><td>${projCell(x)}</td>
    <td class="sm">${esc((x.queue || "").replace(/^jobs\//, ""))}</td>${showHost ? `<td class="nw">${x.h ? esc(hostShort(x.h)) : `<span class="mut">—</span>`}</td>` : ""}<td class="sm mut">${esc(x.why)}</td></tr>`).join("") + `</table></div>`;
  return s;
}

function doneTable(d, showHost) {
  if (!d.length) return `<div class="empty">还没有记录（worker 升级后跑完的任务才有）。</div>`;
  return `<div class="scroll"><table class="donetbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>结束</th><th>项目</th><th>任务</th>${showHost ? "<th>主机</th>" : ""}<th class="r">用时</th><th>结果</th>
    <th class="r">显存峰值</th><th class="r">内存峰值</th><th class="r">平均核</th><th>同卡 / 同机</th></tr>` + d.map(r => {
    const wg = r.with_gpu || [], wh = r.with_host || [];
    const alone = !wg.length && !wh.length ? `<span class="badge b-ok">独自运行</span>`
      : `<span class="sm" ${tip("同卡：" + (wg.join("、") || "无") + "\n同机：" + (wh.join("、") || "无"))}>${wg.length ? "同卡 " + wg.length : "卡上独自"} · 同机 ${wh.length}</span>`;
    const rGpuN = jobGpuCount(r) || 0;
    const multiCardPk = finiteNum(r.vram_card_peak) != null && rGpuN > 1;
    const vramCell = multiCardPk
      ? `<td class="r" ${tip(`单卡峰值 ${mb2gs(r.vram_card_peak)} GiB · 全任务合计峰值 ${mb2gs(r.vram_peak)} GiB（${rGpuN} 卡）`)}>${esc(mb2gs(r.vram_card_peak))}<span class="mut"> 单卡</span></td>`
      : `<td class="r">${esc(mb2gs(r.vram_peak))}</td>`;
    const drHtml = typeof colabDriveResultHtml === "function" && r.drive_result ? colabDriveResultHtml(r, {compact: true}) : "";
    return `<tr><td class="sm nw">${ts(r.t1)}</td><td>${projCell(r)}</td><td>${esc(r.name)}${rGpuN > 1 ? ` <span class="badge b-mute tag-sm num">${rGpuN}卡</span>` : ""}${r.excl ? ` <span class="badge b-mute">独占</span>` : ""}</td>
      ${showHost ? `<td class="nw">${esc(r.hostText || hostShort(r.h))}</td>` : ""}<td class="r">${r.min} 分钟</td>
      <td>${r.kind === "slot" ? `<span class="badge b-mute">单元结束</span>` : (r.st === "unknown" || r.rc === "unknown") ? `<span class="badge b-warn">结果待确认</span>` : r.rc === "0" ? `<span class="badge b-ok">完成</span>` : `<span class="badge b-bad">失败 ${esc(r.rc ?? "")}</span>`}${drHtml}</td>
      ${vramCell}<td class="r">${esc(g1s(r.ram_peak))}</td><td class="r" ${ioText(r) ? tip(ioText(r)) : ""}>${esc(g1s(r.cores_mean))}</td><td>${alone}</td></tr>`;
  }).join("") + `</table></div>`;
}

/* ---------- 主机页 ---------- */
const seg = (w, bg, t = "", label = "", cls = "") => ({w, bg, tip: t, label, cls});

function splitOtherCardVram(otherJobProcs, cardOtherJobs, gpuUuid) {
  const byPerson = new Map();
  let anonMb = 0, unattrMb = 0;
  for (const p of otherJobProcs) {
    const mb = Math.max(0, Number(p.mb || 0));
    const who = otherPersonName(p);
    if (who) byPerson.set(who, (byPerson.get(who) || 0) + mb);
    else unattrMb += mb;
  }
  if (!(unattrMb > 0)) return {byPerson, anonMb};
  if (!cardOtherJobs.length) return {byPerson, anonMb: anonMb + unattrMb};

  const hasAttributedProc = byPerson.size > 0;
  const namedEst = new Map(), namedCnt = new Map();
  let anonEst = 0, anonCnt = 0;
  for (const j of cardOtherJobs) {
    const vb = finiteNum(j.use?.vram_by?.[gpuUuid]);
    const ng = Math.max(1, (j.gpus || []).length);
    const raw = Number(j.use?.vram || 0) / ng;
    const est = vb != null && vb > 0 ? vb : (Number.isFinite(raw) && raw > 0 ? raw : 0);
    const who = otherPersonName(j);
    if (who) {
      namedEst.set(who, (namedEst.get(who) || 0) + est);
      namedCnt.set(who, (namedCnt.get(who) || 0) + 1);
    } else {
      anonEst += est;
      anonCnt += 1;
    }
  }
  if (!hasAttributedProc) {
    // 兼容老快照（gpu_procs 均未带 person）：按本卡他人任务显存估计（缺省按任务数均分）分摊
    const estSum = [...namedEst.values()].reduce((a, v) => a + v, 0) + anonEst;
    const useEst = estSum > 0;
    const denom = useEst ? estSum : cardOtherJobs.length;
    for (const [who, cnt] of namedCnt.entries()) {
      const wt = useEst ? (namedEst.get(who) || 0) : cnt;
      if (wt > 0) byPerson.set(who, (byPerson.get(who) || 0) + unattrMb * wt / denom);
    }
    const aWt = useEst ? anonEst : anonCnt;
    if (aWt > 0) anonMb += unattrMb * aWt / denom;
    return {byPerson, anonMb};
  }
  // 新快照已存在具名 gpu_procs：仅按各具名成员尚未被具名进程覆盖的正缺口分摊，绝不将匿名显存重复加到已归属成员头上
  const namedGap = new Map();
  let namedGapSum = 0;
  for (const [who, est] of namedEst.entries()) {
    const gap = Math.max(0, est - (byPerson.get(who) || 0));
    if (gap > 0) {
      namedGap.set(who, gap);
      namedGapSum += gap;
    }
  }
  if (namedGapSum > 0) {
    const totGap = namedGapSum + anonEst;
    const scale = totGap > 0 ? Math.min(1, unattrMb / totGap) : 0;
    let usedForNamed = 0;
    for (const [who, gap] of namedGap.entries()) {
      const add = gap * scale;
      if (add > 0) {
        byPerson.set(who, (byPerson.get(who) || 0) + add);
        usedForNamed += add;
      }
    }
    anonMb += Math.max(0, unattrMb - usedForNamed);
  } else {
    anonMb += unattrMb;
  }
  return {byPerson, anonMb};
}

function gpuSegs(h, g) {
  // 实测条只画实际占用（各任务实测＋labmon 之外的进程＋未归属/外部显存差额）；记账预留用竖标（acct-mark）标在记账位置
  const procs = h.status.gpu_procs || [], jobs = jobsOf(h), mine = procs.filter(p => p.uuid === g.uuid);
  const uInfo = gpuUnacctInfo(h, g);
  const segs = [], resvLines = [];
  let resvSum = 0, accounted = mine.reduce((a, p) => a + (p.mb || 0), 0);
  if (isEphemeralHost(h) && !mine.length) {
    // 推模式临时主机不采进程级 gpu_procs：按运行中使用该卡的任务显存画彩色段，避免整段画灰误报「没有对应进程的显存」（#365）
    const ephJobs = jobs.filter(j => (j.gpus || []).includes(g.uuid));
    if (ephJobs.length && g.used > 0 && g.total > 0) {
      const j = ephJobs[0], u = j.use || {}, anon = isOtherJob(j);
      const pk = u.vram_peak ? `（峰值 ${mb2g(u.vram_peak)} GiB）` : "";
      accounted += g.used;
      const oLbl = anon ? otherJobLabel(j) : "";
      segs.push(seg(100 * g.used / g.total, anon ? otherPersonColor(j) : color(j.project),
        anon ? `${oLbl} · ${mb2g(g.used)} GiB${pk}` : `${j.project} · ${j.name}\n${mb2g(g.used)} GiB${pk}（临时主机整卡显存）`,
        anon ? oLbl : j.name));
    }
  } else {
    // 计算单个多卡/单卡任务在本卡尚未占满的预留显存（#889）：不再把总记账 acct.vram 盲目除以卡数，
    // 优先用每卡估时 est.vram（已为每卡 GiB）或按 vram_by 扣除已实测差额，防止显存不均衡多卡任务误画假预留
    const cardResvMb = (j, cardActualMb) => {
      if (j.vrel) return 0;
      const ng = Math.max(1, (j.gpus || []).length);
      const estV = finiteNum(j.est?.vram);
      if (estV != null && estV > 0) {
        return Math.max(0, estV * 1024 - cardActualMb);
      }
      const acctTot = finiteNum(j.acct?.vram) ?? 0;
      if (!(acctTot > 0)) return 0;
      const vb = j.use?.vram_by;
      if (ng > 1 && vb && typeof vb === "object") {
        const vbVals = Object.values(vb).map(finiteNum).filter(v => v != null);
        const vbSum = vbVals.reduce((a, v) => a + v, 0);
        const totRem = Math.max(0, acctTot - vbSum);
        if (totRem <= 0) return 0;
        const thisMb = finiteNum(vb[g.uuid]) ?? cardActualMb;
        return Math.min(totRem, Math.max(0, acctTot / ng - thisMb));
      }
      return Math.max(0, acctTot / ng - cardActualMb);
    };
    const otherJobProcs = mine.filter(p => p.owner === "other_job");
    const cardOtherJobs = jobs.filter(x => isOtherJob(x) && (x.gpus || []).includes(g.uuid));
    const {byPerson: otherMbByPerson, anonMb: initAnonMb} = splitOtherCardVram(otherJobProcs, cardOtherJobs, g.uuid);
    let otherAnonMb = initAnonMb;
    const cardOtherNamedCnt = new Map();
    let cardOtherAnonCnt = 0;
    for (const j of cardOtherJobs) {
      const who = otherPersonName(j);
      if (who) cardOtherNamedCnt.set(who, (cardOtherNamedCnt.get(who) || 0) + 1);
      else cardOtherAnonCnt += 1;
    }
    const otherResvByPerson = new Map();
    let otherResvAnon = 0;
    for (const j of jobs) {
      if (isOtherJob(j)) {
        if ((j.gpus || []).includes(g.uuid)) {
          const vb = j.use?.vram_by;
          const vbOther = vb ? finiteNum(vb[g.uuid]) : null;
          const who = otherPersonName(j);
          if (!otherJobProcs.length && vbOther != null && vbOther > 0) {
            accounted += vbOther;
            if (who) otherMbByPerson.set(who, (otherMbByPerson.get(who) || 0) + vbOther);
            else otherAnonMb += vbOther;
          }
          const omb = vbOther != null ? vbOther
            : who ? ((otherMbByPerson.get(who) || 0) / Math.max(1, cardOtherNamedCnt.get(who) || 1))
            : (otherAnonMb / Math.max(1, cardOtherAnonCnt));
          const rMb = cardResvMb(j, omb);
          if (who) otherResvByPerson.set(who, (otherResvByPerson.get(who) || 0) + rMb);
          else otherResvAnon += rMb;
        }
        continue;
      }
      const ps = mine.filter(p => p.owner === "job" && p.job === j.name && (!p.project || p.project === j.project));
      const procMb = ps.reduce((a, p) => a + p.mb, 0);
      const vbMb = finiteNum(j.use?.vram_by?.[g.uuid]) ?? 0;
      const mb = procMb > 0 ? procMb : vbMb;
      if (!ps.length && !(j.gpus || []).includes(g.uuid)) continue;
      if (mb > 0) {
        if (!procMb) accounted += mb;
        const srcDesc = ps.length ? `PID ${ps.map(p => p.pid).join(",")}，宿主机 ${ps.map(p => p.hpid).join(",")}` : "逐卡显存采样";
        segs.push(seg(100 * mb / g.total, color(j.project), `${j.project} · ${j.name}\n${mb2g(mb)} GiB（${srcDesc}）`, j.name));
      }
      const resv = (uInfo.isUnknown && !(mb > 0)) ? 0 : cardResvMb(j, mb);
      if (resv > 256) {
        resvSum += resv;
        resvLines.push(`${j.name}：记账还没占上的 ${mb2g(resv)} GiB（按每卡估计值预留：${j.est?.src || ""}）`);
      }
    }
    for (const [who, mb] of otherMbByPerson.entries()) {
      if (mb > 0) segs.push(seg(100 * mb / g.total, personColor(who), `${who} · ${mb2g(mb)} GiB`, who));
    }
    if (otherAnonMb > 0) segs.push(seg(100 * otherAnonMb / g.total, "var(--faint)", `他人占用 · ${mb2g(otherAnonMb)} GiB`, "他人占用"));
    for (const [who, rMb] of otherResvByPerson.entries()) {
      if (rMb > 256) {
        resvSum += rMb;
        resvLines.push(`${who}：记账还没占上的 ${mb2g(rMb)} GiB`);
      }
    }
    if (otherResvAnon > 256) {
      resvSum += otherResvAnon;
      resvLines.push(`他人占用：记账还没占上的 ${mb2g(otherResvAnon)} GiB`);
    }
    for (const p of mine.filter(p => p.owner !== "job" && p.owner !== "other_job")) {
      const lab = p.owner === "keepalive" ? "GPU 保活"
        : p.comm || p.hpid != null ? `labmon 之外的进程 ${p.comm || ""}（宿主机 PID ${p.hpid}）` : "labmon 之外的进程";
      segs.push(seg(100 * p.mb / g.total, p.owner === "keepalive" ? "var(--faint)" : "var(--muted)", `${lab}\n${mb2g(p.mb)} GiB`, p.owner === "keepalive" ? "保活" : p.comm || "", "hatch"));
    }
  }
  const rest = (g.used || 0) - accounted;
  if (uInfo.active && g.total > 0) {
    const show = uInfo.mb > 0 ? Math.min(uInfo.barMb, Math.max(0, rest)) : Math.max(0, rest);
    if (show > 0) {
      segs.push(seg(100 * show / g.total, uInfo.segBg, uInfo.tip, uInfo.segLabel, uInfo.segCls));
    }
  } else if (rest > 256 && g.total > 0) {
    const restTip = g.backend === "mps"
      ? `系统与其他进程统一内存占用约 ${mb2g(rest)} GiB（按统一内存保守估算）`
      : `没有对应进程的显存 ${mb2g(rest)} GiB（驱动与上下文开销等）`;
    segs.push(seg(100 * rest / g.total, "var(--line)", restTip));
  }
  const sumW = Math.min(100, segs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
  const acctMb = g.used + resvSum, acctPct = g.total ? Math.min(100, 100 * acctMb / g.total) : 0;
  const mark = resvSum > 0 && acctPct > sumW
    ? `<b class="acct-mark" style="left:${acctPct}%" ${tip(`记账位置 ${mb2g(acctMb)} / ${mb2g(g.total)} GiB（含预留 ${mb2g(resvSum)} GiB）\n${resvLines.join("\n")}`)}></b>` : "";
  const hasAnonOther = segs.some(x => x.label === "他人占用");
  return {segs, mark, hasAnonOther};
}

// 一台主机内存的拆分（唯一实现，主机页 memSegs 与算力池 poolMemState 共用，#662）：
// 收不回 = anon（老 worker 没有时退回 used）；任务实测合计封顶到收不回；系统与其他 = 收不回 − 任务；页缓存 = 用量 − 收不回；空闲 = 上限 − 用量
function memParts(m, jobRam = 0) {
  const lim = Math.max(0, Number(m?.limit) || 0), used = Math.max(0, Number(m?.used) || 0);
  const anon = Math.max(0, Math.min(used, Number(m?.anon ?? used) || 0)), jr = Math.max(0, Number(jobRam) || 0);
  const jobCap = Math.min(anon, jr);
  return {lim, used, anon, jobCap, scale: jr > 0 ? jobCap / jr : 0, sys: anon - jobCap, cache: used - anon, free: Math.max(0, lim - used)};
}
function memSegs(h) {
  const m = h.status.info.mem, jobs = jobsOf(h).filter(j => j.use && (j.use.ram || j.acct));
  const segs = [], resvLines = [];
  const otherByPerson = new Map(), otherAnon = {ram: 0, resv: 0};
  let resvSum = 0;
  for (const j of jobs) {
    const r = j.use.ram || 0, anon = isOtherJob(j);
    const resv = j.acct ? Math.max(0, j.acct.ram - r) : 0;
    if (anon) {
      const who = otherPersonName(j);
      if (who) {
        const cur = otherByPerson.get(who) || {ram: 0, resv: 0};
        cur.ram += r; cur.resv += resv;
        otherByPerson.set(who, cur);
      } else {
        otherAnon.ram += r; otherAnon.resv += resv;
      }
      continue;
    }
    if (r > 0) segs.push(seg(100 * r / m.limit, color(j.project),
      j.kind === "ephemeral" ? `${j.project} · ${j.name}\n${g1(r)} GiB（峰值 ${j.use.ram_peak != null ? g1(j.use.ram_peak) : "—"}，整台容器工作集）`
        : `${j.project} · ${j.name}\n${g1(r)} GiB（峰值 ${g1(j.use.ram_peak)}，${j.use.nproc} 个进程，按 PSS 计）`,
      j.name));
    if (resv > 0.2) {
      resvSum += resv;
      resvLines.push(`${j.name}：记账还没占上的 ${g1(resv)} GiB（按估计值预留：${j.est?.ram_src || ""}）`);
    }
  }
  for (const [who, info] of otherByPerson.entries()) {
    if (info.ram > 0) segs.push(seg(100 * info.ram / m.limit, personColor(who), `${who} · ${g1(info.ram)} GiB`, who));
    if (info.resv > 0.2) {
      resvSum += info.resv;
      resvLines.push(`${who}：记账还没占上的 ${g1(info.resv)} GiB`);
    }
  }
  if (otherAnon.ram > 0) segs.push(seg(100 * otherAnon.ram / m.limit, "var(--faint)", `他人占用 · ${g1(otherAnon.ram)} GiB`, "他人占用"));
  if (otherAnon.resv > 0.2) {
    resvSum += otherAnon.resv;
    resvLines.push(`他人占用：记账还没占上的 ${g1(otherAnon.resv)} GiB`);
  }
  const mp = memParts(m, jobs.reduce((a, j) => a + (j.use.ram || 0), 0)), anon = mp.anon;
  if (mp.sys > 0.2) segs.push(seg(100 * mp.sys / m.limit, "var(--muted)", `其他进程与内核占用 ${g1(mp.sys)} GiB`, "", "hatch"));
  if (mp.cache > 0.2) segs.push(seg(100 * mp.cache / m.limit, "var(--line)", `页缓存 ${g1(mp.cache)} GiB\n读写文件留下的，内核要内存时先回收；放行与内存闸门不算它`));
  // 记账标线按放行口径（anon + sum(resv)）定位，不叠加页缓存
  const sumW = Math.min(100, segs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
  const acctRam = anon + resvSum, acctPct = m.limit ? Math.min(100, 100 * acctRam / m.limit) : 0;
  const mark = resvSum > 0 && acctPct > sumW
    ? `<b class="acct-mark" style="left:${acctPct}%" ${tip(`记账位置（按放行口径，不含页缓存）${g1(acctRam)} / ${g1(m.limit)} GiB（含预留 ${g1(resvSum)} GiB）\n${resvLines.join("\n")}`)}></b>` : "";
  const hasAnonOther = segs.some(x => x.label === "他人占用");
  return {segs, mark, hasAnonOther};
}

// 小曲线：每种资源一条；鼠标移上去，同组（同一台主机）的小曲线一起显示十字线，提示里给那一刻的全部数值
const SPKG = {};
let RANGE = ST.get("range", 24);                  // 小曲线看近 6 / 24 小时
function spark(grp, t0, t1, pts, {lo = 0, hi = 100, ref = null, gap = 600} = {}) {
  const W = 200, H = 22, X = t => (W * (t - t0) / Math.max(1, t1 - t0)).toFixed(1);
  const Y = v => (H - 1.5 - (H - 3) * (Math.max(lo, Math.min(hi, v)) - lo) / Math.max(1e-9, hi - lo)).toFixed(1);
  let d = "", prev = null;
  for (const [t, v] of pts) {                     // 值缺失、或相邻两点隔太久（本机睡眠、看板停了）就断开
    if (v == null) { prev = null; continue; }
    d += `${prev != null && t - prev <= gap ? "L" : "M"}${X(t)},${Y(v)}`;
    prev = t;
  }
  const ns = `vector-effect="non-scaling-stroke"`;
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" data-grp="${esc(grp)}" aria-hidden="true">
    <line x1="0" x2="${W}" y1="${H - 0.5}" y2="${H - 0.5}" stroke="var(--line)" ${ns}/>
    ${ref != null ? `<line x1="0" x2="${W}" y1="${Y(ref)}" y2="${Y(ref)}" stroke="var(--bad)" stroke-dasharray="3 3" opacity=".55" ${ns}/>` : ""}
    <path d="${d}" fill="none" stroke="var(--accent)" stroke-width="1.5" stroke-linejoin="round" ${ns}/>
    <line class="xh" x1="0" x2="0" y1="0" y2="${H}" stroke="var(--muted)" ${ns} visibility="hidden"/></svg>`;
}
const nearest = (rows, t, k = r => r.t) => rows.reduce((b, r) => !b || Math.abs(k(r) - t) < Math.abs(k(b) - t) ? r : b, null);

// 单机 24h 资源曲线按需缓存（#528）：HTTP 轻量化视图下 h.series 省略（series_omitted: true），进入 #/host/<id> 时经 etagFetch 懒加载并随 D.generated 刷新
let HSER = {};
function ensureHostSeries(id) {
  if (!LIVE || !id) return;
  const c = HSER[id], gen = D.generated;
  if (c && (c.busy || c.gen === gen || (c.err && c.errGen === gen))) return;
  setTimeout(() => loadHostSeries(id));
}
async function loadHostSeries(id) {
  const gen = D.generated, cur = HSER[id];
  if (!LIVE || !id || (cur && (cur.busy || cur.gen === gen || (cur.err && cur.errGen === gen)))) return;
  const key = "hser:" + id;
  if (!cur?.rows) etagClear(key);
  const prevRows = cur?.rows || null, hadErr = !!cur?.err;
  HSER[id] = {rows: prevRows, gen: cur?.gen ?? null, busy: true, err: null, errGen: null};
  let changed = false;
  try {
    const res = await etagFetch(`api/host/${encodeURIComponent(id)}/series.json`, key, {retry: true});
    if (res.notModified) {
      HSER[id] = {rows: prevRows || [], gen, busy: false, err: null, errGen: null};
      changed = prevRows == null || hadErr;
    } else {
      const rows = Array.isArray(res.body?.series) ? res.body.series : [];
      HSER[id] = {rows, gen, busy: false, err: null, errGen: null};
      changed = true;
    }
  } catch (e) {
    HSER[id] = {rows: prevRows, gen: cur?.gen ?? null, busy: false, err: e.message || String(e), errGen: gen};
    changed = prevRows == null;
  }
  const cr = route();
  if (changed && ((cr.kind === "host" && cr.id === id) || (cr.drw?.k === "host" && cr.drw.id === id))) render(false);
}

function resCard(h) {
  const st = h.status, info = st.info, now = D.generated, t0 = now - RANGE * 3600;
  const lazySer = !Array.isArray(h.series) && !!h.series_omitted && LIVE;
  if (lazySer) ensureHostSeries(h.id);
  const hser = HSER[h.id], serRows = Array.isArray(h.series) ? h.series : (hser?.rows || []);
  const serLoading = lazySer && hser?.rows == null && !hser?.err, serErr = lazySer && hser?.rows == null && !!hser?.err;
  const rows = serRows.filter(r => r.t >= t0), grp = "h:" + h.id, gs = info.gpus || [];
  SPKG[grp] = {t0, t1: now, at: t => { const r = nearest(rows, t); return r ? `${ts(r.t)}\n内存 ${g1(r.mem)} / ${g1(r.lim)} GiB${r.anon != null ? `（收不回的 ${g1(r.anon)}）` : ""}`
    + (r.gpu || []).map((g, k) => `\nGPU ${gs[k]?.i ?? k} 显存 ${mb2g(g[0])} / ${mb2g(g[1])} GiB · 近 10 分钟利用率 ${pctText(g[3])}`).join("")
    + (r.cpu != null ? `\nCPU ${g1(r.cpu)} 核${r.thr ? `，限流 ${g1(r.thr)}%` : ""}` : "")
    + (r.nfs != null ? `\n共享盘 ${g1(r.nfs)} ms/次` : "") + (r.busy != null ? `\n本地盘忙 ${Math.round(r.busy)}%` : "") : ""; }};
  const sp = (f, opt) => rows.length > 1 ? spark(grp, t0, now, rows.map(r => [r.t, f(r)]), opt)
    : serLoading ? `<span class="sm mut">曲线加载中…</span>` : serErr ? `<span class="sm mut">曲线取不到</span>` : `<span>数据还不够</span>`;
  const row = (l, bar, v, spk, lt = "") => `<span class="l" ${lt ? tip(lt) : ""}>${l}</span>${bar}<span class="v">${v}</span><div class="spk">${spk}</div>`;
  const big = (segs, marks = "") => segBar(segs, {cls: "bar big", marks});
  const hCards = hostGpuCards(h, {isOtherJob, visibleProject, projLabel: p => pname(p), projColor: p => color(p), etaOf, admin: !LIVE});
  let s = "", hasGpuAnonOther = false, hasUnknownVram = false, hasUnavailVram = false, hasExtVram = false;
  gs.forEach((g, k) => {
    const isMps = g.backend === "mps", room = st.room?.gpus?.[g.uuid], nm = gs.length > 1 ? `GPU ${g.i} ` : "GPU ";
    const uInfo = gpuUnacctInfo(h, g), up = uInfo.paused, umb = uInfo.mb;
    if (uInfo.isUnknown) hasUnknownVram = true;
    else if (uInfo.isUnavailable) hasUnavailVram = true;
    else if (uInfo.isExternal && uInfo.active) hasExtVram = true;
    const cardSt = hCards?.cards?.[k];
    const holdBadge = cardSt?.holdText ? ` <span class="badge b-warn" ${tip(cardSt.holdText)}>排空留卡</span>` : "";
    const ownerBadge = !up && cardSt?.ownerPaused ? ` <span class="badge b-warn" ${tip("借用主机对方刚退或超出预留，冷静期内暂停放行新任务，回落后自动恢复")}>对方暂停放行</span>` : "";
    const hostExclBadge = !up && cardSt?.hostExclLocked ? ` <span class="badge b-warn" ${tip("当前主机有整机独占任务运行中，本卡暂停放行新任务")}>整机独占锁定</span>` : "";
    const kaBadge = gs.length > 1 && cardSt?.state === "ka" ? ` <span class="badge b-mute" ${tip("空闲可调度（保活运行中，放行任务时自动让出）")}>保活</span>` : "";
    const neutralBadge = (uInfo.isUnknown || uInfo.isUnavailable)
      ? ` <span class="badge ${uInfo.badgeCls}" ${tip(uInfo.tip)}>${esc(uInfo.badge)}</span>`
      : "";
    const uNote = isMps
      ? ` <span class="badge b-mute" ${tip("Apple Silicon MPS 逻辑卡：按统一内存保守估算容量，默认单卡互斥")}>MPS</span>`
        + (room != null ? `<span class="mut" ${tip("按统一内存与记账还能放")}>可放 ${mb2g(room)}</span>` : "")
      : (uInfo.isExternal && up)
      ? ` <span class="badge b-warn" ${tip(uInfo.tip)}>外部占卡暂停放行</span>`
      : (uInfo.isUnavailable && up)
      ? neutralBadge
      : (room != null ? `<span class="mut" ${tip("按记账还能放（空闲 − 运行中任务还没占上的预留）")}>可放 ${mb2g(room)}</span>` : "")
        + (uInfo.isExternal && umb >= UNACCT_VRAM_MIN_MB ? `<span class="mut" ${tip(uInfo.tip)}>外部占 ${mb2g(umb)} GiB</span>` : "")
        + neutralBadge + ownerBadge + hostExclBadge + holdBadge + kaBadge;
    const gsBar = gpuSegs(h, g);
    if (gsBar.hasAnonOther) hasGpuAnonOther = true;
    s += row(nm + (isMps ? "显存（MPS）" : "显存"), big(gsBar.segs, gsBar.mark), `${mb2g(g.used)} / ${mb2g(g.total)} GiB${uNote}`,
      sp(r => r.gpu?.[k] ? 100 * r.gpu[k][0] / r.gpu[k][1] : null), `GPU ${g.i}：${g.name || ""}${isMps ? "\nApple Silicon 统一内存保守估算，默认单卡互斥" : ""}`);
    const U = utilText(gpuBusy(h, g.i), g.util);      // 吃满程度（只有保活时按 0，#51）：条、数与小曲线都是近 10 分钟平均（小曲线是 series 卡的第 4 项，#665）
    if (isMps) {
      s += row(nm + "利用率", big([]), `—<span class="mut">MPS 不采集实时利用率</span>`, `<span class="sm mut">—</span>`,
        `${g.name || "Apple Silicon (MPS)"}\n不依赖 Metal 实时利用率采集，不误报 GPU 空转`);
    } else {
      s += row(nm + "利用率", big([{w: U.v ?? 0, bg: "var(--accent)", op: 0.6}]), `${U.big}${U.sub ? `<span class="mut">${esc(U.sub)}</span>` : ""}`,
        sp(r => r.gpu?.[k]?.[3]), `${U.span}平均\n${U.tip}\n小曲线是近 10 分钟平均`);
    }
  });
  const m = info.mem;
  if (m) {
    const extra = [m.peak ? `启动以来峰值 ${g1(m.peak)} GiB` : null, m.failcnt ? `撞上限 ${m.failcnt} 次` : null, m.oom_kill ? `OOM 杀进程 ${m.oom_kill} 次` : null].filter(Boolean);
    const mLbl = m.src === "cgroup" ? "内存（容器）" : m.src === "vm_stat" ? "内存（macOS）" : "内存";
    const msBar = memSegs(h);
    const gateMark = `<b style="left:90%" ${tip("90%：内存闸门，收不回的内存超过就停止放行新任务")}></b>`;
    s += row(mLbl, big(msBar.segs, msBar.mark + gateMark),
      `${g1(m.used)} / ${g1(m.limit)} GiB${m.anon != null ? `<span class="mut" ${tip("收不回的内存 = 用量 − 页缓存：匿名页、共享内存（/dev/shm、tmpfs）与内核占用；放行与内存闸门看它")}>收不回 ${g1(m.anon)}</span>` : ""}${st.room?.ram != null ? `<span class="mut" ${tip("可放 = 上限 − labmon 之外收不回的内存 − 任务记账")}>可放 ${g1(st.room.ram)}</span>` : ""}${extra.filter(e => !e.startsWith("启动")).length ? ` <span style="color:var(--bad)">${esc(extra.filter(e => !e.startsWith("启动")).join("，"))}</span>` : ""}`,
      sp(r => r.lim ? 100 * (r.anon ?? r.mem) / r.lim : null, {ref: 90}), [m.src === "vm_stat" ? "macOS 统一内存（vm_stat + sysctl hw.memsize）" : "工作集 = 用量 − 不活跃页缓存（与 cgroup 判定 OOM 的口径一致）", "曲线是收不回的内存（旧记录没有时是工作集），红线 90% 是内存闸门", ...extra].join("\n"));
  }
  const pr = info.press || {}, PSI = {cpu: "CPU", io: "读写", memory: "内存"};
  const psiT = k => pr.psi?.[k] != null ? `\nPSI：近 60 秒有任务在等${PSI[k]}的时间占 ${g1(pr.psi[k])}%` : "";
  const q = info.cpu_quota || info.nproc;
  if (info.cpu_used != null && q) {
    const js = jobsOf(h), acct = js.reduce((a, j) => a + (j.acct?.cpu || 0), 0), rc = st.room?.cpu;
    const ov = Object.fromEntries((st.throttle?.over || []).map(o => [o.project + "|" + o.name, o]));   // 限流中超核的任务（#39）
    const csegs = [], cpuResvLines = [];
    const otherCpuByPerson = new Map(), otherCpuAnon = {cores: 0, resv: 0};
    let cpuResvSum = 0;
    for (const j of js) {
      const c = j.use?.cores || 0, anon = isOtherJob(j);
      const resv = Math.max(0, (j.acct?.cpu || 0) - c);
      if (anon) {
        const who = otherPersonName(j);
        if (who) {
          const cur = otherCpuByPerson.get(who) || {cores: 0, resv: 0};
          cur.cores += c; cur.resv += resv;
          otherCpuByPerson.set(who, cur);
        } else {
          otherCpuAnon.cores += c; otherCpuAnon.resv += resv;
        }
        continue;
      }
      if (c > 0) csegs.push(seg(100 * c / q, color(j.project),
        `${j.project} · ${j.name}：${g1s(c)} 核${ov[j.project + "|" + j.name] ? `\n超核：给 ${ov[j.project + "|" + j.name].give} 核，1 分钟窗口实测 ${g1(ov[j.project + "|" + j.name].cores)} 核` : ""}`,
        j.name));
      if (resv > 0.05) {
        cpuResvSum += resv;
        cpuResvLines.push(`${j.name}：记账还没占上的 ${g1(resv)} 核（开跑 3 分钟内按估计值预留：${j.est?.cpu_src || ""}；满 3 分钟后按近 3 分钟窗口核数）`);
      }
    }
    for (const [who, infoC] of otherCpuByPerson.entries()) {
      if (infoC.cores > 0) csegs.push(seg(100 * infoC.cores / q, personColor(who), `${who} · ${g1(infoC.cores)} 核`, who));
      if (infoC.resv > 0.05) {
        cpuResvSum += infoC.resv;
        cpuResvLines.push(`${who}：记账还没占上的 ${g1(infoC.resv)} 核`);
      }
    }
    if (otherCpuAnon.cores > 0) csegs.push(seg(100 * otherCpuAnon.cores / q, "var(--faint)", `他人占用 · ${g1(otherCpuAnon.cores)} 核`, "他人占用"));
    if (otherCpuAnon.resv > 0.05) {
      cpuResvSum += otherCpuAnon.resv;
      cpuResvLines.push(`他人占用：记账还没占上的 ${g1(otherCpuAnon.resv)} 核`);
    }
    const otherCpu = info.cpu_used - js.reduce((a, j) => a + (j.use?.cores || 0), 0);
    if (otherCpu > 0.05) csegs.push(seg(100 * otherCpu / q, "var(--muted)", `其他进程 ${g1(otherCpu)} 核`, "", "hatch"));
    const cpuSumW = Math.min(100, csegs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
    const acctCpu = info.cpu_used + cpuResvSum, acctCpuPct = q ? Math.min(100, 100 * acctCpu / q) : 0;
    const cpuMark = cpuResvSum > 0 && acctCpuPct > cpuSumW
      ? `<b class="acct-mark" style="left:${acctCpuPct}%" ${tip(`记账位置 ${g1(acctCpu)} / ${g1(q)} 核（含预留 ${g1(cpuResvSum)} 核）\n${cpuResvLines.join("\n")}`)}></b>` : "";
    const cpuHeadTip = info.os === "darwin"
      ? `macOS 本机共 ${info.nproc ?? "—"} 核；当前配额 ${info.cpu_quota ? g1(info.cpu_quota) + " 核" : "未设"}${info.cpu_quota_src === "macos_default" ? "（默认留 2 核给桌面，可在主机配置中调整 cpu_quota）" : ""}`
      : `容器里 nproc 显示 ${info.nproc ?? "—"} 个逻辑核，那是宿主机的；配额${info.cpu_quota ? " " + g1(info.cpu_quota) + " 核" : "读不到，不记 CPU 账"}`;
    s += row("CPU", big(csegs, cpuMark),
      `${esc(g1s(info.cpu_used))} / ${g1(q)} 核${st.room?.cpu_cap != null ? `<span class="mut" ${tip("记账 = 各任务记的核数合计：开跑后 3 分钟内取 max(估计核数（封顶到上限）, 实测核数)，满 3 分钟后估计那份换成近 3 分钟窗口核数的最大值（不超过开跑时给的核数、不低于 1）再与实测取大；上限是配额向下取整（Linux CFS 容器另留约 8%、至少 1 核安全余量）")}>记账 ${g1(acct)} / ${st.room.cpu_cap}</span>` : ""}${rc != null ? `<span class="mut" ${tip("可放 = 记账上限 − labmon 之外的（含旧 gpu_queue.sh 的任务）− 任务记账")}>可放 ${g1(Math.max(0, rc))}</span>` : ""}${thrTag(h, "mut")}`,
      sp(r => r.cpu != null ? 100 * r.cpu / q : null),
      `${cpuHeadTip}\n放行按 CPU 记账：任务要的核数取清单的 cpus=，否则同类近 5 次峰值 ×1.1，都没有按 1 核；放不下的等着，原因写「CPU 不够」\n任务里的 $LABMON_CPUS 是开跑时给它记的核数（估计封顶到上限），不随之后的回收变；没设的 OMP/MKL/OPENBLAS 线程数缺省同它${psiT("cpu")}`);
  }
  const hc = hostCaps(h), isEph = hc.source === "ephemeral", isLoc = hc.home?.[0] === "local";
  const x = (isEph || isLoc) ? null : sharedParts();
  if (isEph) {
    for (const d of h.storage || []) {
      const used = Math.max(0, (d.total_gb || 0) - (d.avail_gb || 0));
      const pctUsed = d.total_gb > 0 ? Math.min(100, 100 * used / d.total_gb) : 0;
      const low = d.kind === "cloud" && d.avail_gb < 1;
      const kindTag = d.kind === "cloud" ? "云盘" : "临时盘";
      s += row(`${esc(d.label)} <span class="mut sm">[${kindTag}]</span>`,
        big([{w: pctUsed, bg: `var(${low ? "--bad" : "--accent"})`, op: 0.65}]),
        `<span style="${low ? "color:var(--bad);font-weight:600" : ""}">剩 ${g1(d.avail_gb)} / ${g1(d.total_gb)} GiB</span>`,
        `<span class="sm mut">${d.kind === "cloud" ? "不随实例清空" : "实例结束清空"}</span>`,
        `${d.path}\n${d.kind === "cloud" ? "云盘存储（不计入实验室共享盘；剩余低于 1 GiB 标红告警）" : "实例本地高速盘（结束即清空）"}`);
    }
  } else if (isLoc && h.work_disk) {
    const wd = h.work_disk, recN = (wd.reclaimable || []).length, gOn = !!(wd.disk_gate?.on || h.status?.disk_gate?.on);
    const badge = gOn ? ` <span class="badge b-bad">已暂停放新任务</span>` : recN ? ` <span class="badge b-warn">${recN} 处可回收</span>` : "";
    s += row("本机工作盘", workDiskBar(wd, false),
      `<span style="${wd.low || gOn ? "color:var(--bad)" : ""}">剩 ${Math.round((wd.free || 0) / GIB)} / ${Math.round((wd.total || 0) / GIB)} GiB</span><span class="mut">工作区 ${wd.work_b != null ? GB(wd.work_b) + " GiB" : "待扫描"}${wd.quota_gb ? ` / 配额 ${wd.quota_gb}` : ""}</span>${badge}`,
      `<span class="sm mut">仅这一台</span>`,
      `${wd.root}：独立主机本机盘（仅这一台，持久保存）；低于 ${wd.warn_gb} GiB 预警，低于 ${wd.stop_gb} GiB 暂停放新任务\n目录明细与可回收列表见下方「记录 · 本地工作盘」`);
  } else if (x) {
    const dkLazy = !!D.disk?.detail_omitted && LIVE;
    if (dkLazy) ensureDiskDetail();
    const dkFull = diskDetailData();
    const pts = (dkFull?.hist || []).filter(r => r[0] >= now - 7 * 86400).map(r => [r[0], x.dk.total - r[1] / GIB]), dg = "d:" + h.id;
    SPKG[dg] = {t0: now - 7 * 86400, t1: now, at: t => { const r = nearest(pts, t, r => r[0]); return r ? `${ts(r[0])}：剩 ${g1(r[1])} GiB` : ""; }};
    const lo = Math.min(x.dk.warn_gb || 0, ...pts.map(r => r[1])) * 0.9, hi = Math.max(1, ...pts.map(r => r[1])) * 1.05;
    const eta = x.dk.eta_days;
    const dkSpk = pts.length > 1 ? spark(dg, now - 7 * 86400, now, pts, {lo, hi, ref: x.dk.warn_gb, gap: 3 * 3600}) + "7 天"
      : dkLazy && !DISK_DET.d ? (DISK_DET.err ? `<span class="sm mut">7 天曲线取不到</span>` : `<span class="sm mut">7 天曲线加载中…</span>`) : "7 天曲线攒数据中";
    s += row(`<a href="#/disk">共享盘</a>`, sharedBar(x, false), `<span style="${x.dk.free < x.dk.warn_gb ? "color:var(--bad)" : ""}">剩 ${Math.round(x.dk.free)} / ${Math.round(x.dk.total)} GiB</span>${eta != null ? `<span class="mut" style="${eta < 3 ? "color:var(--bad)" : ""}">约 ${eta} 天满</span>` : ""}`,
      dkSpk,
      `${x.dk.path}：组里各服务器挂的同一块盘，总量与剩余由 df 直接读出\n${diskProg(dkFull || D.disk)}\n红线：剩余低于 ${x.dk.warn_gb} GiB 告警\n点「共享盘」看${LIVE && ME && !ME.admin ? (D.disk?.by_person?.length ? "本人目录与各人总额" : "本人用量") : "各人用了多少"}`);
  }
  const nf = h.standalone ? null : pr.nfs;
  if (nf) {                                       // 共享盘读写延迟：条的一半是近 14 天基线（竖线），超过基线变红
    const hi = 2 * nf.base, w = nf.ms == null ? 0 : Math.min(100, 100 * nf.ms / hi);
    s += row("共享盘读写", big([{w, bg: `var(${nf.slow ? "--bad" : "--accent"})`, op: 0.6}], `<b style="left:50%" ${tip(`近 14 天基线 ${g1(nf.base)} ms`)}></b>`),
      `${nf.ms == null ? `<span class="mut">此刻没有读写</span>` : `${g1(nf.ms)} ms/次`}<span class="mut">基线 ${g1(nf.base)}</span>`,
      sp(r => r.nfs, {lo: 0, hi: Math.max(hi, ...rows.map(r => r.nfs || 0)), ref: nf.base}),
      `${nf.path}（NFS，客户端 ${nf.addr || "—"}）：READ、WRITE 每次的平均执行时间（含排队），近 1 分钟 ${g1(nf.ops)} 次/秒、${g1(nf.mib)} MiB/s\n`
      + `同一物理机的几个容器共用这份计数，组里别人读写重时也会变慢\n`
      + `近 14 天基线：每秒不少于 ${nf.min_ops} 次读写的 5 分钟样本的 95 分位，不低于 ${nf.floor} ms；${nf.n < nf.need ? `样本 ${nf.n} / ${nf.need} 个，还不够，先取 ${nf.floor} ms` : `${nf.n} 个样本`}\n`
      + `超过基线且每秒不少于 ${nf.min_ops} 次算慢（条变红）：准入不看，共享盘扫描与拷本地依赖先让路，同一件最多推迟 30 分钟${nf.slow ? "\n此刻：慢" : ""}${psiT("io")}`);
  }
  const sg = st.storage || {}, L = hostLw(h);
  if (L) {
    const ht = heatTag(lwHeat(L));
    s += row("本地盘", lwBar(L, sg.local), lwVal(L) + (ht ? " " + ht : ""), h.borrow ? "对方续租时清空" : "续租会清空",
      `${LW_TIP}\n$LABMON_CACHE（项目跨格缓存）与 $LABMON_SCRATCH（单格临时，成功后删）在 /tmp/labmon，也在根盘上\n按写的总量画的构成与各目录在下方「记录 · 本地盘」`);
  }
  const dk = pr.disk;
  if (dk) s += row("本地盘读写", big([{w: dk.busy ?? 0, bg: "var(--accent)", op: 0.6}]),
    dk.busy == null ? "—" : `忙 ${Math.round(dk.busy)}%${dk.await != null ? `<span class="mut">${g1(dk.await)} ms/次</span>` : ""}`, sp(r => r.busy),
    `${dk.dev}：容器 /tmp 背后的盘，近 1 分钟有读写在做的时间比例与每次平均用时\n容器里看到的是宿主机的计数，同一物理机的几个容器共用这块盘\n只记录，准入不看${psiT("io")}`);
  const ps = [...new Set([...jobsOf(h).map(j => j.project).filter(Boolean), ...Object.keys(x?.byP || {}), ...Object.keys(sg.local || {})])];
  const any = k => (st.gpu_procs || []).some(p => p.owner === k);
  const otherJobsH = jobsOf(h).filter(isOtherJob);
  const otherGpsH = (st.gpu_procs || []).filter(p => p.owner === "other_job");
  const otherPeople = [...new Set([...otherJobsH, ...otherGpsH].map(otherPersonName).filter(Boolean))];
  const hasAnonOther = hasGpuAnonOther || otherJobsH.some(j => !otherPersonName(j));
  const hasScratch = Object.values(sg.local || {}).some(v => v?.scratch);
  const lg = `<div class="legend">${ps.map(p => `<span><span class="dot" style="background:${color(p)}"></span>${esc(p)}</span>`).join("")}
    ${otherPeople.map(who => `<span><span class="dot" style="background:${personColor(who)}"></span>${esc(who)}</span>`).join("")}
    ${hasAnonOther ? `<span><span class="dot" style="background:var(--faint)"></span>他人占用</span>` : ""}
    <span><span class="mark-dot"></span>竖标：记账位置（含预留）</span>
    ${hasScratch ? `<span><span class="dot" style="background:var(--muted);opacity:.4"></span>淡色：单格临时</span>` : ""}
    ${any("keepalive") ? `<span><span class="dot" style="background:var(--faint)"></span>GPU 保活</span>` : ""}
    ${hasUnknownVram ? `<span><span class="dot hatch-soft" style="background:var(--vram-unknown)"></span>未归属（进程不可见）</span>` : ""}
    ${hasUnavailVram ? `<span><span class="dot hatch-soft" style="background:var(--vram-unavail)"></span>查询失败</span>` : ""}
    ${hasExtVram ? `<span><span class="dot hatch" style="background:var(--warn)"></span>外部占卡</span>` : ""}
    ${x?.common.length ? `<span><span class="dot" style="background:var(--faint)"></span>公共目录</span>` : ""}
    ${x?.rest.length ? `<span><span class="dot" style="background:var(--muted)"></span>我们的其他目录</span>` : ""}
    <span><span class="dot hatch" style="background:var(--muted)"></span>斜纹：labmon 之外、其他人</span>
    ${L?.risk ? `<span><span class="dot hatch" style="background:var(--heat)"></span>本地盘 labmon 之外写得多：续租前要挪的</span>` : ""}<span>条上悬停看明细</span></div>`;
  return `<div class="card"><div class="chd"><b>资源</b><span class="sm mut">右列是近 ${RANGE} 小时，移上去看那一刻的数值</span>
    <span class="seg">${[6, 24].map(r => `<button data-range="${r}" class="${r === RANGE ? "on" : ""}">${r} 小时</button>`).join("")}</span></div>
    <div class="rs">${s}</div>${lg}</div>`;
}
