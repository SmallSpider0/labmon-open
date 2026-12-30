/* ---------- 记录 ---------- */
// 筛选（主视图、分类、时间窗、服务器、人、关键字）都在地址里，刷新、分享照样打开；改筛选只换地址、不记历史。
// 顶栏收敛为 5 个高频主视图（默认关键动态，排除高频 wait 噪音；问题报告升为一等视图；全部原始可查全量），细分分类收进下拉（带当前视图下条数），#939/#1186
const LOGN = 200, LOG_CATS_TTL_MS = 60000;
const LOG_VIEWS = [["key", "member.home_log_view_key"], ["alerts", "member.home_log_view_alerts"], ["ops", "member.home_log_view_ops"], ["report", "member.home_log_view_report"], ["all", "member.home_log_view_all"]];
const LOG_DAYS = [["", "member.home_log_days_all"], ["1", "24h"], ["7", "member.home_log_days_7d"], ["30", "member.home_log_days_30d"]];
const LOG_DAYS_LONG = {"1": "member.home_log_days_long_1", "7": "member.home_log_days_long_7", "30": "member.home_log_days_long_30"};
const logEffView = f => f.view || (f.cat === "report" ? "report" : f.cat ? "all" : "key");
const logIsReport = f => logEffView(f) === "report" && (!f.cat || f.cat === "report");
const logPending = f => /^(?:1|true)$/i.test(String(f?.pending || "").trim());
const logRepSig = () => JSON.stringify(D?.reports_summary ?? null);
const logSince = (f, j) => (j && typeof j.since === "number" && j.since > 0)
  ? j.since
  : f.since ? (+f.since || 0)
  : f.days ? Math.max(0, Math.floor(Date.now() / 60000) * 60 - (+f.days || 0) * 86400)
  : 0;
let LOG = null, LGQ = null, LGT = null; // LOG：当前筛选取到的记录 {key, rows, cats, views, view, since, catsAt, more, busy, catsBusy, reqSeq, catsSeq, gen, repSig, err, stale}；LGQ：搜索框里的字；LGT：停手再筛的计时
const rowKey = e => e.nid
  ? `${e.t}|${e.kind}|${e.nid}`
  : `${e.t}|${e.kind}|${e.host || ""}|${e.to || ""}|${e.category || ""}|${e.result || ""}|${e.code || ""}|${e.msg}|${e.detail || ""}|${e.reason || e.error || ""}`;
const logHref = f => { const q = new URLSearchParams(Object.entries(f).filter(([, v]) => v)).toString(); return "#/log" + (q ? "?" + q : ""); };
async function logLoadCats(f, L, force) {   // 独立异步刷新角标计数（#1577）：递增序号防竞态覆盖，失败或取消绝不阻塞/覆盖已渲染的列表
  const q = {};
  for (const k of ["view", "cat", "host", "project", "scope", "who", "q", "days", "since"]) {
    if (f[k]) q[k] = f[k];
  }
  q.cats_only = 1;
  const qs = new URLSearchParams(q).toString();
  if (force) etagClear("logc:" + qs);
  const seq = (L.catsSeq = (L.catsSeq || 0) + 1);
  L.catsBusy = true;
  let changed = false;
  try {
    const res = await etagFetch("records.json?" + qs, "logc:" + qs, {retry: true});
    if (LOG !== L || seq !== L.catsSeq) return;
    if (res.notModified) {
      L.catsAt = Date.now();
    } else {
      const j = res.body || {};
      if (j.cats) L.cats = j.cats;
      if (j.views) L.views = j.views;
      L.catsAt = Date.now();
      changed = true;
    }
  } catch {
    // 角标刷新失败不阻塞或覆盖已渲染的列表
  } finally {
    if (LOG === L && seq === L.catsSeq) L.catsBusy = false;
  }
  if (!changed || LOG !== L || seq !== L.catsSeq) return;
  if (document.activeElement?.id === "lgq") { FFOCUS = "lgq"; render("keep"); }
  else render(false);
}
async function logLoad(f, mode) {      // mode：空是换了筛选，"new" 是采集了新的一轮（新的接在前面；pending 视图全量替换以移除外部已处置条目），"old" 是加载更早
  const L = LOG, q = {...f, limit: LOGN}, replace = !mode || (mode === "new" && logPending(f));
  if (mode === "old") q.before = L.rows.at(-1).t + 1;          // 同一秒的可能跨页：含上这一秒、去重
  const hasCats = !!(L.cats || L.views);
  const wantCats = !mode || (mode === "new" && !L.catsBusy && (!hasCats || (Date.now() - (L.catsAt || 0) >= LOG_CATS_TTL_MS)));  // 换筛选或每 60s 限频异步刷新计数（#519、#1577）
  const qs = new URLSearchParams(q).toString();
  if (!mode) etagClear("log:" + qs);                           // 换筛选时 L.rows 仍是旧筛选的淡显数据，清旧 ETag 确保 A→B→A 不因 304 误留 B 的列表
  const seq = (L.reqSeq = (L.reqSeq || 0) + 1);
  L.busy = true; L.gen = D.generated; L.repSig = logRepSig();
  const listReq = etagFetch("records.json?" + qs, "log:" + qs, {retry: true});
  if (wantCats) void logLoadCats(f, L, !mode || !hasCats);     // 与列表并发但不阻塞列表：首开/筛选先秒出列表，角标随后单独补齐
  let unchanged = false;
  try {
    const res = await listReq;
    if (LOG !== L || seq !== L.reqSeq) return;
    if (res.notModified) {
      const minT = logSince(f);
      if (minT && L.rows?.some(e => e.t < minT)) {
        L.rows = L.rows.filter(e => e.t >= minT);
        L.since = minT;
      } else {
        unchanged = true;
      }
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
  } catch (e) {
    if (LOG !== L || seq !== L.reqSeq) return;
    L.err = t("member.home_log_load_err", {msg: e.message || e});
    L.rows ||= [];
  } finally {
    if (LOG === L && seq === L.reqSeq) L.busy = L.stale = false;
  }
  if (LOG !== L || seq !== L.reqSeq || unchanged) return;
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
    return `<a class="ftab${on ? " on" : ""}" href="${esc(logHref(tabF(v)))}">${esc(t(n))}${ct != null ? `<span class="ct">${ct}</span>` : ""}</a>`;
  }).join("")}</nav>`;
}
const dayName = tsVal => { const d = new Date(tsVal * 1000), n = new Date(); return (d.toDateString() === n.toDateString() ? t("member.home_today_prefix") : "") + t("member.home_weekday_fmt", {md: tsMD(tsVal), w: t(`member.home_weekday_${d.getDay()}`)}); };
const logKeepText = () => t("member.home_log_keep");
// 记录页的列表按天一块（.lgblk：这天的表头加 recList），#lglist 归脚本管（data-own），render 的局部更新不碰它（#604）。
// 每次 render 之后 logSync 按天对齐：签名没变的块原样留着，变了的块内部经 morphHtml 局部更新（行带 data-mk，只插新来的），新的天插入、没了的删掉。
// 来了新的一轮只动最前面那天，「加载更早」只动末尾；签名要包住影响这块输出的全部状态（行、展开、处置浮窗、服务器名与使用人、项目、哪几行正是开着的抽屉），漏一项就会显示旧的
function logDays(f) {
  const ctx = JSON.stringify([f.host || "", f.project || "", f.scope || "", LIVE, !!ME?.admin, D.hosts.map(h => [h.id, h.label]), D.fleet ? [...D.fleet.servers, ...D.fleet.mine].map(x => [x.id, x.holder]) : 0,
    Object.keys(fops().people || {}), ownProjects().map(p => [p.id, p.title]), D.proj_meta || 0, D.colors, D.event_kinds || 0]);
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
const logInner = (d, f) => `<div class="lgday"><b>${dayName(d.rows[0].t)}</b><span class="sm mut">${esc(t("member.home_log_day_cnt", {n: d.rows.length}))}</span></div>` + recList(d.rows, {showHost: !f.host, day: true});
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
  if (!LIVE) return `<div class="card"><div class="empty">${esc(t("member.home_log_need_serve"))}</div></div>`;
  const key = new URLSearchParams(f).toString(), isNotify = f.cat === "notify", effView = logEffView(f), isReport = logIsReport(f);
  const hasPending = logPending(f), pendingOn = isReport && hasPending;
  const needRefresh = LOG && (LOG.gen !== D.generated || ((isReport || hasPending) && LOG.repSig !== undefined && LOG.repSig !== logRepSig()));
  if (LOG?.key !== key) { LOG = {key, rows: LOG?.rows || null, stale: !!LOG?.rows}; logLoad(f); }    // 换筛选时先淡显旧列表，不沿用旧计数以免错显
  else if (needRefresh && !LOG.busy) logLoad(f, "new");
  const L = LOG, F = D.fleet;
  const chip = (k, ico, text) => `<button class="lgchip" data-lg="rm" data-k="${k}" aria-label="${esc(t("member.home_log_rm_filter", {text}))}">${icon(ico)}${esc(text)}${icon("x")}</button>`;
  const sinceChip = f.since && chip("since", "clock", +f.since > 0 ? t("member.home_log_since_from", {ts: ts(+f.since)}) : `since=${f.since}`);
  const hostMap = new Map();
  for (const h of D.hosts) if (h && !hostMap.has(h.id)) hostMap.set(h.id, h.label);
  if (F) {
    for (const x of [...(F.mine || []), ...(F.servers || [])]) {
      if (x && !hostMap.has(x.id)) hostMap.set(x.id, x.holder ? `${x.holder} ${x.id}` : x.id);
    }
  }
  const hosts = [...hostMap.entries()].sort((a, b) => byName(a[0], b[0]));
  if (f.host && !hostMap.has(f.host)) hosts.push([f.host, f.host]);                      // 已不在清单里的服务器
  const hostLabel = id => hostMap.get(id) || id;
  const catList = (D.event_cats || []).filter(([k]) => !L.cats || (L.cats[k] || 0) > 0 || k === f.cat);
  const catLabel = k => eventCatLabel(k);
  const catMenu = filterMenu({
    key: "lg:cat",
    prefix: t("member.home_log_cat_prefix"),
    allLabel: t("member.home_log_days_all"),
    value: f.cat || "",
    options: [
      {value: "", label: t("member.home_log_cat_all")},
      ...catList.map(([k, nm]) => ({value: k, label: eventCatLabel(k, nm), count: L.cats ? (L.cats[k] || 0) : null})),
    ],
    open: popIs("menu:fm:lg:cat", ""),
    ariaLabel: t("member.home_log_cat_aria"),
    searchPlaceholder: t("member.home_log_cat_search"),
    attrs: 'data-lg-dim="cat"',
  });
  const curDays = f.days || "";
  const daysSeg = LOG_DAYS.map(([v, nm]) => [v, nm.startsWith("member.") ? t(nm) : nm]);
  if (curDays && !daysSeg.some(x => x[0] === curDays)) daysSeg.push([curDays, t("member.home_log_days_n", {n: curDays})]);
  const daysSegHtml = `<div class="seg lgdays" role="group" aria-label="${esc(t("member.home_log_range_aria"))}">${daysSeg.map(([v, nm]) =>
    `<button type="button" class="${curDays === v ? "on" : ""}" data-lg="days" data-v="${esc(v)}" aria-pressed="${curDays === v}">${esc(nm)}</button>`
  ).join("")}</div>`;
  const scopeSegHtml = canUseFullScope()
    ? `<div class="seg lgscope vscope-seg" role="radiogroup" aria-label="${esc(t("member.home_log_scope_aria"))}">${[
      ["", "common.vscope_log_default"],
      ["all", "common.vscope_log_all"],
    ].map(([v, key]) => {
      const active = (v === "all") === (f.scope === "all");
      return `<button type="button" role="radio" aria-checked="${active}" class="${active ? "on" : ""}" data-lg="scope" data-v="${v}">${esc(t(key))}</button>`;
    }).join("")}</div>`
    : "";
  const projMap = new Map();
  for (const p of D.projects || []) if (p?.id && !projMap.has(p.id)) projMap.set(p.id, p.title || p.id);
  if (canUseFullScope()) {
    for (const [id, m] of Object.entries(D.proj_meta || {})) if (id && !projMap.has(id)) projMap.set(id, m?.title || id);
    for (const op of OTHER_PROJS.items) if (op?.id && !projMap.has(op.id)) projMap.set(op.id, op.title || op.id);
  }
  if (f.project && !projMap.has(f.project)) projMap.set(f.project, f.project);
  const projLabel = id => projMap.get(id) || id;
  const projMenu = projMap.size > 1 || f.project ? filterMenu({
    key: "lg:project",
    prefix: t("member.home_log_proj_prefix"),
    allLabel: t("member.home_log_days_all"),
    value: f.project || "",
    options: [{value: "", label: t("member.home_log_proj_all")}, ...[...projMap.entries()].sort((a, b) => byName(a[0], b[0])).map(([id, nm]) => ({value: id, label: nm, search: `${id} ${nm}`}))],
    open: popIs("menu:fm:lg:project", ""),
    ariaLabel: t("member.home_log_proj_aria"),
    searchPlaceholder: t("member.home_log_proj_search"),
    attrs: 'data-lg-dim="project"',
  }) : "";
  const daysLabel = v => LOG_DAYS_LONG[v] ? t(LOG_DAYS_LONG[v]) : t("member.home_log_days_long_n", {n: v});
  let dimMenusHtml = "", on = [];
  if (isNotify) {
    const rawAccs = (D.accounts || (ACC?.users?.users || []).map(u => ({name: u.name, person: u.fleet_person})))
      .filter(a => a && a.name);
    // 按小写账号去重，当前筛选值与某账号仅大小写不同时沿用筛选值作选项值，避免出现重复项
    const accMap = new Map();
    for (const a of rawAccs) {
      const low = String(a.name).toLowerCase();
      if (!accMap.has(low)) accMap.set(low, [a.name, a.person && a.person !== a.name ? t("member.home_log_acc_person", {name: a.name, person: a.person}) : a.name]);
    }
    const toLow = String(f.to || "").toLowerCase();
    if (f.to) accMap.set(toLow, [f.to, accMap.get(toLow)?.[1] || f.to]);
    const accs = [...accMap.values()].sort((a, b) => byName(a[0], b[0]));
    const ncats = pushCatsFor(!!ME?.admin, {includeExtra: true}).map(c => [c.id, c.label]);
    if (f.ncat && !ncats.some(x => x[0] === f.ncat)) ncats.push([f.ncat, pushCatLabel(f.ncat)]);
    const nresOpts = notifyResEntries();
    const toMenu = ME?.admin && accs.length ? filterMenu({
      key: "lg:to",
      prefix: t("member.home_log_member_prefix"),
      allLabel: t("member.home_log_days_all"),
      value: f.to || "",
      options: [{value: "", label: t("member.home_log_member_all")}, ...accs.map(([id, nm]) => ({value: id, label: nm, search: `${id} ${nm}`}))],
      open: popIs("menu:fm:lg:to", ""),
      ariaLabel: t("member.home_log_to_aria"),
      searchPlaceholder: t("member.home_log_member_search"),
      attrs: 'data-lg-dim="to"',
    }) : "";
    const ncatMenu = filterMenu({
      key: "lg:ncat",
      prefix: t("member.home_log_ncat_prefix"),
      allLabel: t("member.home_log_days_all"),
      value: f.ncat || "",
      options: [{value: "", label: t("member.home_log_ncat_all")}, ...ncats.map(([id, nm]) => ({value: id, label: nm}))],
      open: popIs("menu:fm:lg:ncat", ""),
      ariaLabel: t("member.home_log_ncat_aria"),
      searchPlaceholder: t("member.home_log_ncat_search"),
      attrs: 'data-lg-dim="ncat"',
    });
    const curNres = f.nres || "";
    const nresSeg = [["", t("member.home_log_days_all")], ...nresOpts.map(([id, nm]) => [id, id === "failed" ? t("member.home_log_nres_failed") : nm])];
    if (curNres && !nresSeg.some(x => x[0] === curNres)) nresSeg.push([curNres, notifyResLabel(curNres)]);
    const nresSegHtml = `<div class="seg lgdays lgnres" role="group" aria-label="${esc(t("member.home_log_status_aria"))}">${nresSeg.map(([v, nm]) =>
      `<button type="button" class="${curNres === v ? "on" : ""}" data-lg="nres" data-v="${esc(v)}" aria-pressed="${curNres === v}">${esc(nm)}</button>`
    ).join("")}</div>`;
    dimMenusHtml = catMenu + toMenu + ncatMenu + nresSegHtml;
    on = [
      f.cat && chip("cat", "list", catLabel(f.cat)),
      hasPending && chip("pending", "flag", t("member.home_log_pending_only")),
      f.days && chip("days", "clock", daysLabel(f.days)),
      sinceChip,
      f.host && chip("host", "server", hostLabel(f.host)),
      f.project && chip("project", "list", projLabel(f.project)),
      f.scope === "all" && chip("scope", "users", t("common.vscope_log_all")),
      f.who && chip("who", "users", f.who),
      f.to && chip("to", "users", accMap.get(toLow)?.[1] || f.to),
      f.ncat && chip("ncat", "bell", pushCatLabel(f.ncat)),
      f.nres && chip("nres", "sliders", notifyResLabel(f.nres)),
      f.q && chip("q", "search", t("member.home_log_quoted_q", {q: f.q})),
    ].filter(Boolean);
  } else {
    const people = Object.keys(fops().people || {}).sort(byName);
    if (f.who && !people.includes(f.who)) people.push(f.who);
    const hostMenu = filterMenu({
      key: "lg:host",
      prefix: t("member.home_log_host_prefix"),
      allLabel: t("member.home_log_days_all"),
      value: f.host || "",
      options: [{value: "", label: t("member.home_log_host_all")}, ...hosts.map(([id, nm]) => ({value: id, label: nm, search: `${id} ${nm}`}))],
      open: popIs("menu:fm:lg:host", ""),
      ariaLabel: t("member.home_log_host_aria"),
      searchPlaceholder: t("member.home_log_host_search"),
      attrs: 'data-lg-dim="host"',
    });
    const whoMenu = people.length ? filterMenu({
      key: "lg:who",
      prefix: t("member.home_log_member_prefix"),
      allLabel: t("member.home_log_days_all"),
      value: f.who || "",
      options: [{value: "", label: t("member.home_log_who_all")}, ...people.map(x => ({value: x, label: x}))],
      open: popIs("menu:fm:lg:who", ""),
      ariaLabel: t("member.home_log_who_aria"),
      searchPlaceholder: t("member.home_log_member_search"),
      attrs: 'data-lg-dim="who"',
    }) : "";
    const extraNotifyChips = [
      f.to && chip("to", "users", f.to),
      f.ncat && chip("ncat", "bell", pushCatLabel(f.ncat)),
      f.nres && chip("nres", "sliders", notifyResLabel(f.nres)),
    ];
    if (isReport) {
      const pendingSegHtml = `<div class="seg lgdays lgpend" role="group" aria-label="${esc(t("member.home_log_triage_aria"))}">${[
        ["", t("member.home_log_days_all")],
        ["1", t("member.home_log_pending_only")],
      ].map(([v, nm]) => {
        const active = (v === "1") === pendingOn;
        return `<button type="button" class="${active ? "on" : ""}" data-lg="pending" data-v="${v}" aria-pressed="${active}">${esc(nm)}</button>`;
      }).join("")}</div>`;
      dimMenusHtml = pendingSegHtml + hostMenu + projMenu + whoMenu;
      on = [
        pendingOn && chip("pending", "flag", t("member.home_log_pending_only")),
        f.days && chip("days", "clock", daysLabel(f.days)),
        sinceChip,
        f.host && chip("host", "server", hostLabel(f.host)),
        f.project && chip("project", "list", projLabel(f.project)),
        f.scope === "all" && chip("scope", "users", t("common.vscope_log_all")),
        f.who && chip("who", "users", f.who),
        ...extraNotifyChips,
        f.q && chip("q", "search", t("member.home_log_quoted_q", {q: f.q})),
      ].filter(Boolean);
    } else {
      dimMenusHtml = catMenu + hostMenu + projMenu + whoMenu;
      on = [
        f.cat && chip("cat", "list", catLabel(f.cat)),
        hasPending && chip("pending", "flag", t("member.home_log_pending_only")),
        f.days && chip("days", "clock", daysLabel(f.days)),
        sinceChip,
        f.host && chip("host", "server", hostLabel(f.host)),
        f.project && chip("project", "list", projLabel(f.project)),
        f.scope === "all" && chip("scope", "users", t("common.vscope_log_all")),
        f.who && chip("who", "users", f.who),
        ...extraNotifyChips,
        f.q && chip("q", "search", t("member.home_log_quoted_q", {q: f.q})),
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
    <label class="lgq">${icon("search")}<input id="lgq" type="search" placeholder="${esc(isNotify ? t("member.home_log_search_notify") : isReport ? t("member.home_log_search_report") : t("member.home_log_search_default"))}" value="${esc(LGQ ?? f.q ?? "")}" aria-label="${esc(t("member.home_log_search_aria"))}" autocomplete="off"></label>
    ${daysSegHtml}${scopeSegHtml}${dimMenusHtml}
    <span class="sp"></span><span class="sm mut nw">${n != null && !L.stale ? esc(t("member.home_log_total_cnt", {n})) : ""}${helpTip("log_keep")}</span></div></div>`;
  if (on.length) s += `<div class="lgon"><span class="sm mut">${esc(t("member.home_log_filter_lbl"))}</span>${on.join("")}<button class="lglink" data-lg="clear">${esc(t("member.home_log_clear_all"))}</button></div>`;
  if (hiddenWaits > 0 && !L.stale && (effView === "key" || effView === "all")) {
    s += effView === "key"
      ? `<div class="lgnote"><span class="sm mut">${esc(t("member.home_log_hidden_waits", {n: hiddenWaits}))}</span><button class="lglink" data-lg="view" data-v="all">${esc(t("member.home_log_view_all_raw"))}</button></div>`
      : `<div class="lgnote"><span class="sm mut">${esc(t("member.home_log_showing_waits", {n: hiddenWaits}))}</span><button class="lglink" data-lg="view" data-v="key">${esc(t("member.home_log_back_key"))}</button></div>`;
  }
  s += `<div class="card rlog${L.stale ? " stale" : ""}">`;
  if (!L.rows) return s + `<div class="empty">${esc(t("member.home_log_loading"))}</div></div>`;
  const hasReportSub = !!(f.q || f.days || f.since || f.host || f.who || f.to || f.ncat || f.nres);
  if (!L.rows.length) {
    const emptyHint = pendingOn && !hasReportSub
      ? `${esc(t("member.home_log_empty_pending"))}<button type="button" class="lglink" data-lg="pending" data-v="">${esc(t("member.home_log_view_all_reports"))}</button>`
      : isReport && !pendingOn && !hasReportSub
        ? esc(t("member.home_log_empty_reports"))
        : hiddenWaits > 0 && effView === "key"
          ? esc(t("member.home_log_empty_key_waits", {n: hiddenWaits}))
          : esc(key ? t("member.home_log_empty_filtered") : t("member.home_log_empty"));
    s += `<div class="empty" style="padding:14px 0">${emptyHint}</div>`;
  }
  s += `<div id="lglist" data-own>${MORPH_OK ? "" : logDays(f).map(d => logBlock(d, f)).join("")}</div>`;   // 列表由 render 之后的 logSync 填；DOM 桩里没有真 DOM，直接内联
  if (L.more) s += `<div class="lgmore"><button class="btn" data-lg="more" ${L.busy ? "disabled" : ""}>${esc(L.busy ? t("member.home_log_loading") : t("member.home_log_load_more"))}</button></div>`;
  if (L.err) s += `<div class="rn-err">${esc(L.err)}</div>`;
  return s + `</div>`;
}

/* ---------- 总览 ---------- */
// 各项目看板的告警（失败、队列进程不在、GPU 空转等）：总览的告警数与列表都算上，每条带项目名。
// 主机级的（磁盘余量、自定义检查）同机几个项目报的是同一句，只列一次、写上都有谁
const projAlerts = () => {
  const by = new Map();
  const ackRows = [];
  for (const p of ownProjects()) {
    const msgs = p.alert_msgs || [];
    const items = Array.isArray(p.alert_items) ? p.alert_items : [];
    for (let i = 0; i < msgs.length; i++) {
      const m = msgs[i], it = items[i];
      if (it && it.msg === m && canAckNoWorkAlert(it)) {
        ackRows.push({ps: [p], m, ack: {pid: p.id, key: it.key, wait_escalated: true}});
      } else {
        by.set(m, [...(by.get(m) || []), p]);
      }
    }
  }
  return [...ackRows, ...[...by].map(([m, ps]) => ({ps, m}))];
};
// 页面上的项目名，后面带一个空格：配色点 + 标题（悬停 id）。几个项目时才写，always 总写（指令的对象）；plain 只要文字（悬停提示、受影响列表）
// 普通用户此刻能用的主机：单独分配给这人的（ME.hosts），加上快照里给这人看的主机（所属共有池或本人项目有车道的，users.access 的 hosts）
const myHosts = () => [...new Set([...(ME?.hosts || []), ...D.hosts.map(h => h.id)])];
// 普通用户是否属于至少一个有主机的共有型算力池（#212）：算作已有可用算力，不再弹无可用主机提示
const hasPoolCompute = () => !!(ME?.pools?.length || (D.pool?.pools || []).some(p => (p.total ?? p.hosts?.length ?? 0) > 0));
const visibleProject = id => !!id && (!LIVE || D.projects.some(p => p.id === id) || (!!ME?.admin && !!(D.proj_meta?.[id] || (typeof otherProjOf === "function" && otherProjOf(id)))));
const projName = (id, {always = false, plain = false} = {}) => {
  const ownP = id ? (D.projects || []).find(p => p.id === id) || (D.archived || []).find(p => p.id === id) : null;
  const meta = !ownP && id ? D.proj_meta?.[id] : null;
  if (!id || (!always && !meta && (D.projects || []).length < 2 && (!LIVE || ME?.admin))) return "";
  const t = ownP ? (ownP.title || id)
    : meta ? (meta.person ? `${meta.person} · ${meta.title || id}` : (meta.title || id))
    : id;
  return plain ? t + " " : `<span class="nw"><span class="dot" style="background:${color(id)}"></span> <span ${tip(id)}>${esc(t)}</span></span> `;
};
let AL_EXP = false, ACK_NW_ERR = "";  // 总览告警超 5 条时默认折叠，点击展开/收起；ACK_NW_ERR 记录最近一次确认收起失败提示
// 统一主机 GPU 核心展示唯一实现（#415、#690 U3a、#789、#833、#889）：卡片模式（默认）与总览紧凑行（compact=true）共用同一显存汇总、利用率、MPS 分支、多卡逐卡微状态条、混合保活/排空留卡态与逐卡悬停文案
function hostGpuBlock(h, gs, {compact = false, isEph = false, extraOut = null} = {}) {
  const diag = hostGpuDiag(h);
  if (!gs.length) {
    if (diag.hasIssue) {
      const lbl = diag.errorText || t("common.gpu_no_cards_stale_tip");
      const bkBadge = diag.backend === "rocm" ? `<span class="badge b-mute tag-sm">${esc(t("common.gpu_rocm_badge"))}</span>` : "";
      const stCls = diag.badgeCls || "b-mute";
      const stBadge = `<span class="badge ${stCls} tag-sm">${esc(diag.badge)}</span>`;
      if (compact) {
        if (extraOut) {
          if (bkBadge) extraOut.push(bkBadge);
          if (diag.error !== "cli_missing" || diag.backend) {
            extraOut.push(`<span class="badge ${stCls} tag-sm" ${tip(diag.tip || lbl)}>${esc(diag.errorText || diag.badge)}</span>`);
          }
        }
        return `<div class="hrow-gpu hrow-nogpu" ${tip(diag.tip || lbl)}><span class="hrow-vram sm">${bkBadge}${bkBadge ? " " : ""}${stBadge}</span><span class="hrow-bar-col"></span><span class="hrow-util sm mut">—</span></div>`;
      }
      return `<div class="hc-nogpu sm" ${tip(diag.tip || lbl)}>${bkBadge}${bkBadge ? " " : ""}${stBadge} <span class="mut">${esc(lbl)}</span></div>`;
    }
    if (compact) {
      const specTxt = isEph && (h.spec || h.accel) ? `<b>${esc(ephemeralSpec(h))}</b>` : esc(t("member.home_no_gpu_cpu_only"));
      return `<div class="hrow-gpu hrow-nogpu"><span class="hrow-vram sm mut">${specTxt}</span><span class="hrow-bar-col"></span><span class="hrow-util sm mut">—</span></div>`;
    }
    return `<div class="hc-nogpu sm mut">${esc(t("member.home_no_gpu_cpu_only"))}</div>`;
  }
  const allMps = gs.every(g => g.backend === "mps");
  const isRocm = diag.backend === "rocm";
  const rocmBadge = isRocm ? `<span class="badge b-mute tag-sm">${esc(t("common.gpu_rocm_badge"))}</span>` : "";
  const hc = hostGpuCards(h, {isOtherJob, visibleProject, projLabel: p => pname(p), projColor: p => color(p), etaOf, admin: !LIVE});
  const cards = hc?.cards || [], sum = hc?.summary || {total: gs.length, busy: 0, avail: 0, ka: 0, hold: 0, mixedKa: false, hasHold: false, holds: []};
  const uInfos = gs.map(g => gpuUnacctInfo(h, g));
  const cardTips = gs.map((g, pos) => {
    const c = cards[pos], uInfo = uInfos[pos];
    const isMps = g.backend === "mps", U = utilText(gpuBusy(h, g.i), g.util);
    const stTag = c && gs.length > 1
      ? (c.hostExclLocked ? `[${c.state === "other_proj" ? c.label : t("member.home_tag_host_excl")}]` : c.state === "run" ? `[${t("member.home_tag_running", {label: c.label})}]` : c.state === "other_proj" ? `[${c.label}]` : c.state === "hold" ? `[${t("member.home_tag_hold", {text: c.holdText})}]` : c.state === "ext" ? `[${c.label}]` : c.state === "ka" ? `[${t("member.home_tag_keepalive")}]` : `[${t("member.home_tag_idle")}]`)
      : (c?.hostExclLocked ? `[${c.state === "other_proj" ? c.label : t("member.home_tag_host_excl")}]` : c?.state === "hold" ? `[${t("member.home_tag_hold", {text: c.holdText})}]` : c?.ownerPaused ? `[${t("member.home_tag_pause_admit")}]` : "");
    const utip = isMps ? t("member.home_mps_unified_tip", {name: g.name || "Apple Silicon MPS"})
      : uInfo.line ? `；${uInfo.line}` : "";
    const gNm = g.name ? " " + g.name + (g.backend === "rocm" ? " · ROCm" : "") : (g.backend === "rocm" ? " ROCm" : "");
    return t("member.home_gpu_tip_line", {i: g.i, name: gNm, tag: stTag ? " " + stTag : "", used: finiteNum(g.used) != null ? mb2g(g.used) : "—", total: finiteNum(g.total) > 0 ? mb2g(g.total) : "—", pct: finiteNum(g.used) != null && finiteNum(g.total) > 0 ? pct(g.used, g.total) : "—", util: isMps ? t("member.home_mps_logical") : U.tip, extra: utip});
  });
  const hasUsed = gs.some(g => finiteNum(g.used) != null);
  const hasTot = gs.some(g => finiteNum(g.total) > 0);
  const vUsed = gs.reduce((a, g) => a + (finiteNum(g.used) || 0), 0), vTot = gs.reduce((a, g) => a + (finiteNum(g.total) || 0), 0);
  const vPct = vTot && hasUsed ? 100 * vUsed / vTot : 0;
  const anyExtPaused = uInfos.some(u => u.isExternal && u.paused);
  const anyUnavailPaused = uInfos.some(u => u.isUnavailable && u.paused);
  const unsplitBadges = gpuUnsplitBadges(uInfos, t("member.home_proc_hidden"));
  const anyUnavail = uInfos.some(u => u.isUnavailable);
  let sumExtMb = 0, sumExtBarMb = 0, sumUnknownMb = 0, sumUnavailMb = 0;
  gs.forEach((g, pos) => {
    const u = uInfos[pos];
    if (u.isExternal) { sumExtMb += u.mb; sumExtBarMb += u.barMb; }
    else if (u.isUnsplit) sumUnknownMb += u.barMb;
    else if (u.isUnavailable) sumUnavailMb += u.barMb;
  });
  const hU = allMps ? null : utilText(utilAvg(gs.map(g => gpuBusy(h, g.i)), gs.map(g => g.util)));
  const modelSum = gpuModelSummary(gs);
  const stateHead = [];
  if (gs.length > 1 && !allMps) stateHead.push(t("member.home_gpu_head_sum", {
    model: modelSum ? modelSum + " · " : "", n: gs.length, avail: sum.avail,
    busy: sum.busy ? t("member.home_gpu_head_busy", {n: sum.busy}) : "",
    ka: sum.ka ? t("member.home_gpu_head_ka", {n: sum.ka}) : "",
    hold: sum.hold ? t("member.home_gpu_head_hold", {n: sum.hold}) : "",
    excl: sum.hostExcl ? t("member.home_gpu_head_excl") : "",
  }));
  if (sum.holds?.length) stateHead.push(...sum.holds.map(hd => t("member.home_gpu_head_hold_line", {text: holdSummaryText(hd)})));
  const gpuTip = [...stateHead, ...(diag.hasIssue ? [diag.tip] : []), allMps ? t("member.home_mps_unified_n", {n: gs.length}) : hU.tip, ...cardTips].filter(Boolean).join("\n");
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
  const diagTag = diag.stale ? `<span class="badge b-warn tag-sm">${esc(t("common.gpu_stale_badge"))}</span>`
    : (diag.hasIssue && !anyExtPaused && !anyUnavailPaused) ? `<span class="badge b-warn tag-sm">${esc(diag.badge)}</span>` : "";
  const extTag = anyExtPaused ? `<span class="badge b-warn">${esc(t("member.home_ext_gpu"))}</span>`
    : anyUnavailPaused ? `<span class="badge b-mute">${esc(t("member.home_query_fail_paused"))}</span>`
    : sumExtMb >= UNACCT_VRAM_MIN_MB ? `<span class="hc-ext mut nw">${esc(t("member.home_ext_short", {gb: mb2g(sumExtMb)}))}</span>`
    : unsplitBadges || (anyUnavail ? `<span class="badge b-mute">${esc(t("member.home_query_fail"))}</span>`
    : "");
  const holdTag = sum.hold > 0 ? `<span class="badge b-warn tag-sm">${esc(t("member.home_hold_badge", {n: sum.hold > 1 ? " " + sum.hold : ""}))}</span>` : "";
  const mixParts = [sum.busy ? t("member.home_mix_busy", {n: sum.busy}) : "", t("member.home_mix_ka", {n: sum.ka})].filter(Boolean);
  const mixTag = sum.mixedKa ? `<span class="hc-mix sm mut nw">${esc(mixParts.join(" "))}</span>` : "";
  const vrHtml = hasTot && hasUsed ? `${mb2g(vUsed)}<small>/${mb2g(vTot)}G</small>` : hasTot ? `—<small>/${mb2g(vTot)}G</small>` : "—";
  const multiCnt = !isEph && !allMps && gs.length > 1 ? t("member.home_cnt_cards_avail", {n: gs.length, avail: sum.avail}) : t("member.home_cnt_cards", {n: gs.length});
  if (compact) {
    const cntTxt = isEph && (h.spec || h.accel) ? esc(ephemeralSpec(h)) : allMps ? esc(t("member.home_mps_n_cards", {n: gs.length})) : esc(multiCnt);
    const utilHtml = allMps ? `<span class="mut">${esc(t("member.home_unified_mem"))}</span>` : `<span class="num">${hU.big}</span>`;
    if (extraOut) {
      if (rocmBadge) extraOut.push(rocmBadge);
      if (diagTag) extraOut.push(diagTag);
      if (extTag && !(diagTag && anyUnavail)) extraOut.push(extTag);
      if (holdTag) extraOut.push(holdTag);
      if (mixTag) extraOut.push(mixTag);
    }
    const inlineTags = !extraOut ? [rocmBadge, diagTag, extTag, holdTag, mixTag].filter(Boolean).join("") : "";
    const inlineExt = inlineTags ? `<span class="hrow-ext">${inlineTags}</span>` : "";
    return `<div class="hrow-gpu" ${tip(gpuTip)}><span class="hrow-vram"><span class="hrow-cnt">${cntTxt}</span><span class="num hrow-vr">${vrHtml}</span></span><span class="hrow-bar-col">${gstrip}${vbar}</span><span class="hrow-util">${utilHtml}</span>${inlineExt}</div>`;
  }
  const left = allMps
    ? `<span class="hc-gl"><b>MPS</b><span class="mut">${esc(t("member.home_cnt_cards", {n: gs.length}))}</span><span class="hc-vr num">${vrHtml}</span></span>`
    : `<span class="hc-gl"><span class="hc-cnt">${esc(multiCnt)}</span>${rocmBadge}<span class="hc-vr num">${vrHtml}</span>${diagTag}${extTag}${holdTag}${mixTag}</span>`;
  const right = allMps
    ? `<span class="hc-gr mut">${esc(t("member.home_unified_mem"))}</span>`
    : `<span class="hc-gr num"><span class="mut">${esc(t("member.home_util_lbl"))}</span> <b>${hU.big}</b></span>`;
  const diagLine = diag.hasIssue && (diag.errorText || diag.stale)
    ? `<div class="hc-gpu-diag sm mut">${esc([diag.stale ? t("common.gpu_stale_tip") : "", diag.errorText].filter(Boolean).join(" · "))}</div>` : "";
  return `<div class="hc-gpu" ${tip(gpuTip)}><div class="hc-gt">${left}${right}</div>${gstrip}${vbar}${diagLine}</div>`;
}
// 主机卡与总览紧凑行共用的状态备注、运行/等待汇总、租期尾签与离线提示（唯一生成，避免双份漂移）
function hostRowCommon(h, now, st, isEph, noteCls) {
  const runN = jobsOf(h).length, waitN = (h.status?.waiting || []).length;
  const ephHo = isEph ? ephemeralHandover(h, now) : null;
  const jobSum = runN || waitN
    ? `<span class="hc-jobs">${runN ? `<b class="hc-run">${esc(t("member.home_run_short", {n: runN}))}</b>` : ""}${runN && waitN ? `<span class="mut">·</span>` : ""}${waitN ? `<span class="hc-wait">${esc(t("member.home_wait_short", {n: waitN}))}</span>` : ""}</span>`
    : ephHo ? `<span class="hc-jobs mut" ${tip(ephHo.text)}>${esc(t("member.home_wait_handover"))}</span>` : "";
  const exHtml = expiryHtml(h, now), rtHtml = isEph ? ephemeralRateHtml(h) : "", rnChip = !isEph ? renewChip(h) : "";
  const metaTail = [exHtml, rtHtml, rnChip].filter(Boolean).join(" ");
  const stNote = st.detail && st.detail !== st.label && (st.code === "prep" || st.code === "draining" || st.code === "down")
    ? `<span class="sm mut ${noteCls}">${esc(st.detail)}</span>` : "";
  const opL = hostOpLabel(h);
  const offInner = h.error && opL ? `<span class="mut" ${tip(hostOpTip(h))}>${esc(t("member.home_op_auto_recover", {op: opL}))}</span>`
    : h.platform_fault ? `<span class="mut">${platformFaultText(h)}</span>`
    : h.error ? `<span style="color:${h.quiet_offline ? "var(--muted)" : "var(--bad)"}">${esc(h.error)}</span>${h.quiet_offline ? `<span class="mut"> · ${esc(t("common.hst_quiet_offline_tip"))}</span>` : ""}`
    : `<span class="mut">${esc(h.lan_off ? t("member.home_lan_off_paused") : t("member.home_wait_first_poll"))}</span>`;
  return {jobSum, metaTail, stNote, offInner};
}
// 唯一主机卡组件（#690 U3a、#775）：总览主机墙（mode="wall"）、统一主机页（mode="hosts"）、独立主机页（mode="custom"）、主机页顶部（mode="page"）与「我的 Colab」（mode="colab"）共用；
// 点击区（.hc-main）与独立操作区（.hc-acts）物理分离为兄弟节点，停止实例/关机/还卡/停止 worker 绝不放入 data-drw/data-go 点击区内
function hostCard(h, opts = {}) {
  const mode = opts.mode || "wall", where = opts.where || (mode === "page" ? "host" : mode === "colab" ? "colab" : mode === "hosts" ? "hosts" : mode === "custom" ? "custom" : "home");
  const isPage = mode === "page", isCustom = mode === "custom", isHosts = mode === "hosts", now = D.generated || Date.now() / 1000;
  const c = hostCaps(h), isEph = c.source === "ephemeral", isLoc = c.home?.[0] === "local";
  const info = h.status?.info, gs = info?.gpus || [], m = info?.mem;
  const roPersonal = isOtherPersonalHost(h), roHost = isReadonlyHost(h);
  const pTag = roPersonal ? personalOwnerTagHtml(h) : "";
  const st = hostState(h, now), tagsHtml = hostTags(h, {now, skipPersonalTag: !!pTag});
  const maintBadge = !isEph ? hostMaintBadge(h, now, {compact: !isPage, noRiskExtra: !isPage}) : "";
  const maintBanner = !isEph ? hostMaintBanner(h, now) : "";
  const sx = (isEph || isLoc) ? null : (opts.shared !== undefined ? opts.shared : (typeof sharedParts === "function" ? sharedParts() : null));
  const dl = diskLine(h, {shared: sx, compact: !isPage});
  const cpuDisp = info ? hostCpuDisplay(info) : null, cpuThr = thrTag(h);
  const cpuQuotaHtml = cpuDisp?.quotaNote ? ` <span class="mut"${cpuDisp.tip ? " " + tip(cpuDisp.tip) : ""}>${esc(cpuDisp.quotaNote)}</span>` : "";
  const cpuSpan = cpuDisp ? `<span class="hc-rv num"><b>CPU</b> ${cpuDisp.used != null ? g1(cpuDisp.used) : "—"}/${cpuDisp.totalText}${cpuQuotaHtml}${cpuThr ? ` ${cpuThr}` : ""}</span>` : "";
  const memSpan = info ? `<span class="hc-rv num"><b>${esc(t("member.home_lbl_mem"))}</b> ${m ? `<span style="${m.limit && m.used / m.limit >= 0.9 ? "color:var(--bad)" : ""}">${g1(m.used)}/${g1(m.limit)}G</span>` : "—"}</span>` : "";
  const diskSpan = dl ? `<span class="hc-rv hc-disk"><b>${esc(t("member.home_lbl_disk_short"))}</b> ${dl.html}</span>` : "";
  const {jobSum, metaTail, stNote, offInner} = hostRowCommon(h, now, st, isEph, "hc-stnote");
  let customExtra = "";
  if (isCustom && isLoc) {
    const meta = opts.meta || null;
    const linkTxt = c.link === "agent" ? t("member.home_link_agent") : `SSH${meta?.ssh ? ` · ${meta.ssh}${meta.port && meta.port !== 22 ? ":" + meta.port : ""}` : ""}`;
    const ownerTxt = c.tenancy === "personal" || c.tenancy === "owner_shared"
      ? t("member.home_owner_lbl", {name: h.owner || t("member.home_owner_self"), shared: c.tenancy === "owner_shared" ? t("member.home_shared_paren") : ""})
      : t("member.home_shared_host");
    customExtra = `<div class="hc-custom-meta sm mut"><span>${esc(linkTxt)}</span><span>·</span><span>${esc(ownerTxt)}</span>${h.quiet_offline ? `<span>·</span><span ${tip(t("common.hst_quiet_offline_on_tip"))}>${esc(t("common.hst_quiet_offline_badge"))}</span>` : ""}</div>`;
  }
  let body = "";
  if (isPage) {
    const it = (ic, html, tp = "") => `<span class="it" ${tp ? tip(tp) : ""}>${icon(ic)}<span>${html}</span></span>`;
    const notes = [];
    if (isEph) {
      if (h.spec || h.accel) notes.push(it("cloud", t("member.home_eph_spec_line", {
        spec: `<b>${esc(ephemeralSpec(h))}</b>`,
        inst: h.instance_id ? ` <span class="mut">${esc(t("member.home_eph_inst_id", {id: h.instance_id}))}</span>` : "",
        proj: h.project ? ` · ${visibleProject(h.project) ? `<a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : esc(h.project)}` : "",
        note: `<span class="mut">${esc(t("member.home_eph_personal_note"))}</span>`,
      })));
      const up = ephemeralUptime(h, now);
      notes.push(it("clock", `${up.html}${h.started_at || info?.started ? ` <span class="mut">${esc(t("member.home_since_ts", {ts: ts(h.started_at || info.started)}))}</span>` : ""}`, up.tip));
      if (st.kind === "grace") notes.push(it("hourglass", `<span style="color:var(--warn);font-weight:600">${esc(st.grace.text)}</span>`, st.tip));
      else if (st.kind === "handover") notes.push(it("hourglass", `<span style="color:var(--accent);font-weight:600">${esc(st.handover.text)}</span>`, st.tip));
      else if (st.kind === "phase") notes.push(it("hourglass", `<span style="color:var(--warn);font-weight:600">${esc(t("member.home_eph_phase_note", {detail: st.detail}))}</span>`, st.tip));
    } else {
      const wda = workDiskAlertState(h);
      if (wda?.kind === "gate") notes.push(it("db", `<b style="color:var(--bad)">${esc(t("member.home_disk_gate_hit"))}</b> <span class="mut">${esc(diskGateWhy(wda.dg, t("member.home_disk_gate_default")))}</span>`));
      if (h.pool_id) notes.push(it("zap", t("member.home_pool_link_line", {
        link: `<a href="#/pool/public/${encodeURIComponent(h.pool_id)}">${esc(h.pool_label || h.pool_id)}</a>`,
        mode: `<span class="mut">${esc(h.pool_exclusive ? t("member.home_pool_mode_excl_desc") : t("member.home_pool_mode_open_desc"))}</span>`,
      }), t(h.pool_exclusive ? "member.home_pool_mode_excl_tip" : "member.home_pool_mode_open_tip")));
      const sharing = isLoc && hostSharingSummary(h, standaloneMetaOf(h.id));
      if (sharing) notes.push(it("users", sharing));
      if (h.borrow) notes.push(it("users", `${esc(borrowText(h.borrow, now, (h.status?.info?.gpus || []).length || 1))}${!h.borrow.swap && LIVE && srvById(h.id) ? ` <a href="${DH.srv(h.id)}">${esc(t("member.home_borrow_detail"))}</a>` : ""}`
        + (typeof BMSG !== "undefined" && BMSG?.id === h.id ? `<span class="mut">${esc(t("member.home_paren_msg", {msg: BMSG.msg}))}</span>` : ""),
        h.borrow.swap ? t("member.home_borrow_swap_tip") : ""));
      const arBlk = !(LIVE && ME && !ME.admin) ? renewNoteHtml(renewAlertMeta(h)) : "";
      if (arBlk) notes.push(it("clock", arBlk));
      if (info?.started) notes.push(it("clock", `${esc(t("member.home_uptime_line", {kind: info.os === "darwin" ? t("member.home_kind_host") : t("member.home_kind_container"), dur: dur(now - info.started)}))}<span class="mut">${esc(t("member.home_started_at", {ts: ts(info.started)}))}</span>`));
      const L = h.lw;
      if (L?.risk && !h.borrow) notes.push(it("db", t("member.home_lw_renew_wipe", {heat: heatNum(lwHeat(L), t("member.home_lw_outside_write", {gb: g1(lwOut(L))}))}), lwText(L) + "\n" + t("member.home_lw_tip_tail")));
      const deps = h.status?.local?.jobs || [], bad = deps.filter(r => !r.heal), miss = missW(h);
      if (deps.length || miss.length) notes.push(it("db", (bad.length ? `<b style="color:var(--bad)">${esc(t("member.home_deps_bad", {total: deps.length, bad: bad.length}))}</b>` : esc(t("member.home_deps_ok", {total: deps.length})))
        + (miss.length ? `<b style="color:var(--bad)">${esc(t("member.home_deps_miss", {miss: miss.length}))}</b>` : ""),
        deps.map(r => t("member.home_deps_tip_item", {project: r.project, job: r.job, n: r.files.length, bytes: G(r.bytes), heal: healText([r])})).join("\n") + "\n" + t("member.home_deps_tip_tail")));
    }
    if (dl) notes.push(it("db", dl.html, dl.tip));
    if (notes.length || maintBanner) body = `${maintBanner}${notes.length ? `<div class="hc-notes line">${notes.join("")}</div>` : ""}`;
  } else if (info) {
    const projLine = isEph && h.project
      ? `<div class="hc-proj sm mut">${esc(t("member.home_proj_prefix"))}${visibleProject(h.project) ? `<a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : esc(h.project)}${h.spec || h.accel ? ` · ${esc(ephemeralSpec(h))}` : ""}</div>` : "";
    body = `${maintBanner}${projLine}${hostGpuBlock(h, gs)}<div class="hc-res">${cpuSpan}${memSpan}${diskSpan}</div>${customExtra}`;
  } else {
    body = `${maintBanner}<div class="hc-off-msg sm">${offInner}</div>${customExtra}`;
  }
  // 独立操作区（严格在 .hc-main 点击区之外，防误触；#1109：卡片墙/全部/独立主机页去除平铺管理与停 worker 按钮，仅留离线拉起与临时实例止损）
  const safeActs = [], dangerActs = [];
  if (roHost) {
    // 他人个人主机或只读排障主机：绝不渲染任何写操作按钮
  } else if (isPage) {
    if (isEph) {
      const sp = typeof ephStopPop === "function" ? ephStopPop(h, where) : null;
      if (sp) dangerActs.push(sp);
    } else {
      const srv = !isLoc ? srvForHost(h) : null;
      const lent = h.borrow && !h.borrow.swap && LIVE && srv;
      const scm = c.platform_ops === "scm" && h.platform;
      if (scm) {
        const rb = renewBtns(h);
        if (rb) safeActs.push(rb);
        const ws = typeof workerStartBtn === "function" ? workerStartBtn(h) : null;
        if (ws) safeActs.push(ws);
        const exItems = skipExemptionItems(srv || h);
        const canSrv = !!(srv && (!(LIVE && ME && !ME.admin) || !h.pool_id));
        const pageMenu = popMenu("host-page-more", h.id, {label: t("member.home_more"), cls: "mini-btn"}, [
          ...(exItems.length ? [{group: t("member.home_exempt_group")}, ...exItems] : []),
          canSrv ? {label: t("member.home_platform_ops"), ico: "server", drw: DH.srv(srv.id)} : null,
        ]);
        if (pageMenu) safeActs.push(pageMenu);
      } else if (lent) {
        const bb = borrowBtns(lent);
        if (bb) dangerActs.push(bb);
        if (canOps() && lent.state !== "down") { const gr = goRenew(lent); if (gr) safeActs.push(gr); }
        const ws = typeof workerStartBtn === "function" ? workerStartBtn(h) : null;
        if (ws) safeActs.push(ws);
      } else if (isLoc) {
        if (canEditExt(h)) {
          if (isOwnStandalone(h)) safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.extShare(h.id))}">${icon("users")}${esc(t("member.home_share_with"))}</button>`);
          safeActs.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(h.id))}">${icon("gear")}${esc(t("member.home_edit_config"))}</button>`);
        }
        const wkItems = standaloneWkMenuItems(h), swSub = standaloneWkSubPop(h);
        if (wkItems.length) {
          if (safeActs.length) {
            safeActs.push(popMenu("host-page-more", h.id, {label: t("member.home_more"), cls: "mini-btn"}, wkItems, {subPops: [swSub]}));
          } else {
            const sw = standaloneWkBtn(h);
            if (sw) (h.worker_up ? dangerActs : safeActs).push(sw);
          }
        }
      } else {
        const ws = typeof workerStartBtn === "function" ? workerStartBtn(h) : null;
        if (ws) safeActs.push(ws);
      }
    }
  } else if (mode === "colab") {
    const sp = typeof ephStopPop === "function" ? ephStopPop(h, where) : null;
    if (sp) dangerActs.push(sp);
  } else {
    // 总览墙、#/hosts、#/hosts/custom：卡片仅保留紧急止损（临时实例停止）与离线拉起 worker，常规管理统一进 hostDrawer
    if (isEph) {
      const sp = typeof ephStopPop === "function" ? ephStopPop(h, where) : null;
      if (sp) dangerActs.push(sp);
    } else if (!h.worker_up) {
      const ws = typeof workerStartBtn === "function" ? workerStartBtn(h) : null;
      if (ws) safeActs.push(ws);
    }
  }
  const fb = [
    isEph && typeof EPH_STOP_MSG !== "undefined" && EPH_STOP_MSG?.host === h.id && EPH_STOP_MSG?.where === where ? `<div class="rn-state">${esc(EPH_STOP_MSG.m)}</div>` : "",
    isEph && typeof EPH_STOP_ERR !== "undefined" && EPH_STOP_ERR?.host === h.id && EPH_STOP_ERR?.where === where ? `<div class="rn-err">${esc(EPH_STOP_ERR.m)}</div>` : "",
    !isEph && typeof WSTART_MSG !== "undefined" && WSTART_MSG?.host === h.id ? `<div class="rn-state">${esc(WSTART_MSG.m)}</div>` : "",
    !isEph && typeof WSTART_ERR !== "undefined" && WSTART_ERR?.host === h.id ? `<div class="rn-err">${esc(WSTART_ERR.m)}</div>` : "",
    isLoc && typeof SWK_MSG !== "undefined" && SWK_MSG?.id === h.id ? `<div class="rn-state">${esc(SWK_MSG.m)}</div>` : "",
    isLoc && typeof SWK_ERR !== "undefined" && SWK_ERR?.id === h.id ? `<div class="rn-err">${esc(SWK_ERR.m)}</div>` : "",
    isPage && RERR[h.id] ? `<div class="rn-err">${esc(RERR[h.id])}</div>`
      : isPage && !isEph && (c.platform_ops === "scm" || h.borrow) ? fErr() : "",
  ].filter(Boolean).join("");
  const sharing = (isCustom || isHosts) && isLoc && hostSharingSummary(h, opts.meta);
  if (sharing) safeActs.push(`<span class="sm mut">${sharing}</span>`);
  const actsHtml = (safeActs.length || dangerActs.length)
    ? `<div class="hc-acts">${safeActs.join("")}${dangerActs.length ? `<span class="hc-danger">${dangerActs.join("")}</span>` : ""}</div>` : "";
  const sel = !isPage && opts.curDrw?.k === "host" && opts.curDrw.id === h.id ? " sel" : "";
  const offCls = !info || (!h.worker_up && !h.worker_slow) ? " off" : "";
  const roTag = pTag
    ? ` ${pTag}`
    : (isAdminRoHost(h) && canUseFullScope() ? ` <span class="badge b-mute tag-sm">${esc(t("common.hst_other_ro_tag"))}</span>` : "");
  const clickTarget = DH.host(h.id);
  const mainAttr = isPage ? "" : ` tabindex="0" role="button" data-go="${esc(clickTarget)}" aria-label="${esc(t("member.home_host_detail_aria", {name: h.label || h.id}))}"`;
  const pinHtml = opts.pinnable ? pinBtn("host", h.id, h.label || h.id, !!opts.pinned) : "";
  return `<article class="hc${offCls}${isPage ? " hc-page" : ""}${sel}${opts.pinned ? " pinned" : ""}" data-hid="${esc(h.id)}" data-hcard="${esc(mode)}" data-mk="hc:${esc(h.id)}">`
    + `<div class="hc-main"${mainAttr}>`
    + `<div class="hc-hd"><div class="hc-t">${pinHtml}<span class="cdot" style="background:${hostDot(h)}"></span><b class="hc-name">${esc(h.label || h.id)}</b>${hostStateBadge(h, now)}${roTag}${maintBadge ? ` ${maintBadge}` : ""}${stNote}${tagsHtml ? `<span class="hc-tags">${tagsHtml}</span>` : ""}</div>`
    + `<div class="hc-meta">${jobSum}${metaTail ? `<span class="hc-lease nw">${metaTail}</span>` : ""}</div></div>`
    + `${body}</div>${actsHtml}${fb ? `<div class="hc-fb">${fb}</div>` : ""}</article>`;
}
// 总览标准模块列表与按「端形态 × 角色」独立偏好存储（#789、#790、#1121）
const HOME_MOD_IDS = ["kpi", "projects", "tasks", "hosts", "svc", "rec"];
const HOME_MOD_META = {
  kpi: {id: "kpi", nameKey: "member.home_mod_kpi_name", descKey: "member.home_mod_kpi_desc"},
  projects: {id: "projects", nameKey: "member.home_mod_projects_name", descKey: "member.home_mod_projects_desc"},
  tasks: {id: "tasks", nameKey: "member.home_mod_tasks_name", descKey: "member.home_mod_tasks_desc"},
  hosts: {id: "hosts", nameKey: "member.home_mod_hosts_name", descKey: "member.home_mod_hosts_desc"},
  svc: {id: "svc", nameKey: "member.home_mod_svc_name", descKey: "member.home_mod_svc_desc", adminOnly: true, avail: () => !!D.hostcheck, noteKey: "member.home_mod_svc_note"},
  rec: {id: "rec", nameKey: "member.home_mod_rec_name", descKey: "member.home_mod_rec_desc"},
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
  const what = t(kind === "project" ? "member.home_noun_project" : "member.home_noun_host");
  const tipTxt = pinned ? t("member.home_pin_tip_on", {what}) : t("member.home_pin_tip_off", {what, mobile: kind === "host" ? t("member.home_pin_tip_mobile") : ""});
  return `<button type="button" class="pin-btn${pinned ? " on" : ""}" data-hpin="${kind}" data-pin-id="${esc(id)}" aria-pressed="${pinned}" aria-label="${esc(t(pinned ? "member.home_pin_aria_off" : "member.home_pin_aria_on", {what, label}))}" ${tip(tipTxt)}>${icon(pinned ? "starf" : "star")}</button>`;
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
  const roPersonal = isOtherPersonalHost(h);
  const roTag = roPersonal ? personalOwnerTagHtml(h) : "";
  const tagOpts = {now, max: 1, compact: true, skipPersonalTag: !!roTag};
  if (opts.inPoolGroup && (c.pool || h.pool_label)) tagOpts.exclude = ["tenancy"];
  const tagsHtml = hostTags(h, tagOpts);
  const {jobSum, metaTail, stNote, offInner} = hostRowCommon(h, now, st, isEph, "hrow-stnote");
  const gpuExtra = [];
  const gpuHtml = info
    ? hostGpuBlock(h, gs, {compact: true, isEph, extraOut: gpuExtra})
    : `<div class="hrow-gpu hrow-off-gpu"><span class="hrow-vram sm mut">—</span><span class="hrow-bar-col"></span><span class="hrow-util sm mut">—</span></div>`;
  const cpuDisp = info ? hostCpuDisplay(info) : null;
  const cpuCompactHtml = cpuDisp && !gs.length && (cpuDisp.used != null || cpuDisp.total > 0)
    ? `<span class="num"${cpuDisp.tip ? " " + tip(cpuDisp.tip) : ""}><b>CPU</b> ${cpuDisp.used != null ? g1(cpuDisp.used) : "—"}/${cpuDisp.totalText}${cpuDisp.quotaNote ? ` <span class="mut">${esc(cpuDisp.quotaNote)}</span>` : ""}</span>`
    : "";
  const thrHtml = !isEph ? thrTag(h) : "";
  const ephDl = isEph ? diskLine(h, {shared: null, compact: true}) : null;
  const ephDiskHtml = ephDl ? `<span class="sm hrow-disk" ${tip(ephDl.tip)}>${ephDl.html}</span>` : "";
  const subParts = info ? [cpuCompactHtml, ...gpuExtra, thrHtml, ephDiskHtml, stNote].filter(Boolean) : [offInner, stNote].filter(Boolean);
  const subHtml = `<div class="hrow-sub${info ? "" : " hrow-off-sub sm"}">${subParts.join("")}</div>`;
  const sel = opts.curDrw?.k === "host" && opts.curDrw.id === h.id ? " sel" : "";
  const offCls = !info || (!h.worker_up && !h.worker_slow) ? " off" : "";
  const clickTarget = DH.host(h.id);
  const pinHtml = opts.pinnable !== false ? pinBtn("host", h.id, h.label || h.id, !!opts.pinned) : "";
  return `<div class="hrow${offCls}${sel}${opts.pinned ? " pinned" : ""}" data-hid="${esc(h.id)}" data-mk="hr:${esc(h.id)}"><div class="hrow-main" tabindex="0" role="button" data-go="${esc(clickTarget)}" aria-label="${esc(t("member.home_host_detail_aria", {name: h.label || h.id}))}">`
    + `<div class="hrow-l">${pinHtml}<span class="cdot" style="background:${hostDot(h)}"></span><b class="hrow-name">${esc(h.label || h.id)}</b>${hostStateBadge(h, now)}${roTag}${tagsHtml ? `<span class="hrow-tags">${tagsHtml}</span>` : ""}</div>`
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
      ? `<span class="badge b-mute tag-sm" ${tip(t("member.home_pool_excl_tip"))}>${esc(t("member.home_pool_excl"))}</span>`
      : `<span class="badge b-ok tag-sm" ${tip(t("member.home_pool_open_tip"))}>${esc(t("member.home_pool_open"))}</span>`;
    const bar = gpus > 0 ? segBar([{w: usedPct, bg: usedPct >= 90 ? "var(--bad)" : "var(--accent)"}], {cls: "bar xs hp-bar"}) : "";
    const specs = Array.isArray(p.gpu_specs) ? p.gpu_specs : [];
    const specTxt = specs.length > 1 || (specs.length === 1 && specs[0].gpus > 1)
      ? specs.map(x => t("member.home_pool_spec_item", {total: x.total, gpus: x.gpus})).join(" + ") : "";
    const maxFree = p.max_free_gpus != null ? p.max_free_gpus : null;
    const maxFreeHtml = maxFree != null && (specs.some(x => x.gpus > 1) || maxFree > 1) ? `<span class="sm mut nw">${t("member.home_pool_max_free", {n: `<b>${maxFree}</b>`})}</span>` : "";
    const jointEl = poolJointEligible(p);
    const tipTxt = t("member.home_pool_strip_tip", {
      label: p.label, id: p.host_id, online: p.online, total: p.total, free, gpus,
      maxFree: maxFree != null ? t("member.home_pool_tip_max_free", {n: maxFree}) : "",
      spec: specTxt ? t("member.home_pool_tip_spec", {spec: specTxt}) : "",
      run: p.running, q: p.queued, lists: q.lists || 0, backlog: q.backlog || 0,
    }) + (jointEl > 0 ? t("admin.pool_q_joint_tip_sfx", {n: jointEl}) : "");
    return `<a class="hp-item" href="#/pool/public/${encodeURIComponent(p.id)}" ${tip(tipTxt)}><b>${esc(p.label)}</b>${modeTag}${poolLoadBadge(p, D.generated, {showName: true})}<span class="num">${t("member.home_pool_free_cards", {free: `<b>${free}</b>`, gpus})}</span>${maxFreeHtml}${bar}<span class="sm mut nw">${esc(t("member.home_online_ratio", {online: p.online, total: p.total}))}${specTxt ? ` · ${esc(specTxt)}` : ""}</span></a>`;
  });
  const hostsById = new Map((D.hosts || []).map(h => [h.id, h]));
  const colabItems = cps.map(cp => {
    const shared = typeof colabIsShared === "function" ? colabIsShared(cp) : !!cp.shared;
    const liveN = colabPoolLiveEntries(cp, hostsById).length;
    const effCap = colabEffectiveCap(cp);
    const qN = cp.waiting_total ?? cp.job_counts?.queued ?? 0;
    const balHtml = cp.balance != null ? t("member.home_cu_left", {cu: `<b>${g1(cp.balance)} CU</b>`}) : esc(t("member.home_cu_unsynced"));
    const modeTag = shared
      ? `<span class="badge b-acc tag-sm">${esc(cp.members?.length ? t("member.home_colab_members", {n: cp.members.length}) : t("member.home_colab_shared_badge"))}</span>`
      : `<span class="badge b-mute tag-sm">Colab</span>`;
    const attTag = cp.grab_attention
      ? `<span class="badge ${cp.grab_attention.paused_only ? "b-warn" : "b-bad"} tag-sm">${esc(cp.grab_attention.paused_only ? t("member.home_colab_paused") : t("member.home_colab_attention"))}</span>`
      : "";
    const slotPct = Math.max(0, Math.min(100, 100 * liveN / effCap));
    const bar = segBar([{w: slotPct, bg: cp.grab_attention ? (cp.grab_attention.paused_only ? "var(--warn)" : "var(--bad)") : "var(--accent)"}], {cls: "bar xs hp-bar"});
    return `<a class="hp-item hp-colab" href="#/colab/${cp.is_owner ? "mine" : "shared"}/${encodeURIComponent(cp.pool_id)}">${icon("cloud")}<b>${esc(cp.label)}</b>${modeTag}${attTag}<span class="num">${balHtml}</span>${bar}<span class="sm mut nw">${esc(t("member.home_colab_active_ratio", {live: liveN, cap: effCap}))}${qN ? t("member.home_colab_queued_cnt", {n: `<b>${qN}</b>`}) : ""}</span></a>`;
  });
  const moreLink = ps.length && cps.length
    ? `<span class="hp-more-grp nw"><a class="sm hp-more" href="#/pool">${esc(t("member.home_pool_more"))}</a><span class="mut"> · </span><a class="sm hp-more" href="#/colab">${esc(t("member.home_colab_more"))}</a></span>`
    : cps.length
    ? `<a class="sm nw hp-more" href="#/colab">${esc(t("member.home_colab_detail_more"))}</a>`
    : `<a class="sm nw hp-more" href="#/pool">${esc(t("member.home_pool_detail_more"))}</a>`;
  return `<div class="hpool-strip"><span class="hp-lbl sm mut nw">${esc(ps.length ? t("member.home_pool_lbl") : t("member.home_colab_lbl"))}${ps.length ? "" : helpTip("colab_cu")}</span><div class="hp-items">${[...poolItems, ...colabItems].join("")}</div>${moreLink}</div>`;
}
// 总览前置「项目与调度」融合卡（#789）：合并原总览 schedCard(true) 与底部项目表，单人单项目且默认权重时自动收起份额对比条
function projectsSchedCard() {
  const now = D.generated;
  const newProjBtn = canNewProject() ? `<button type="button" class="btn mini-btn" data-drw="#/project/new">${esc(t("member.home_new_proj_btn"))}</button>` : "";
  const S = D.sched, schedById = new Map((S?.projects || []).map(x => [x.id, x]));
  const myPs = ownProjects();
  const matchedSched = myPs.map(p => schedById.get(p.id)).filter(Boolean);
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
  const orderedProjects = sortPinnedFirst(myPs, pins.projects);
  const rowsHtml = !orderedProjects.length
    ? `<div class="empty">${esc(t("member.home_no_projects"))}</div>`
    : `<div class="prows">` + orderedProjects.map(p => {
      const sp = schedById.get(p.id) || null, pinned = pinnedProjSet.has(p.id);
      const runN = runBy.get(p.id) || 0, waitN = waitBy.get(p.id) || 0;
      const endTs = endBy.get(p.id) || 0, prep = prepSet.has(p.id);
      const mk = (p.markers || []).filter(x => x.ts > now).sort((a, b) => a.ts - b.ts)[0];
      const href = `#/p/${encodeURIComponent(p.id)}`;
      const badges = [
        p.alerts ? `<span class="badge b-bad">${esc(t("member.home_proj_alerts_cnt", {n: p.alerts}))}</span>` : "",
        waitGoneBadge(p.wait_gone_since, !!p.alerts || !!p.no_work_since),
        sp && Math.abs(swVal(sp) - 1) > 1e-6 ? `<span class="badge b-mute num" ${tip(t("member.home_proj_weight_tip"))}>×${wtxt(swVal(sp))}</span>` : "",
        sp?.focus ? `<span class="badge b-ok" ${tip(flagTip("focus", sp))}>${esc(t("member.home_proj_focus", {scope: sp.focus.hosts ? t("member.home_scope_partial_hosts") : ""}))}</span>` : "",
        sp?.paused ? `<span class="badge b-mute" ${tip(flagTip("paused", sp))}>${esc(t("member.home_proj_paused", {scope: sp.paused.hosts ? t("member.home_scope_partial_hosts") : ""}))}</span>` : "",
      ].filter(Boolean).join("");
      const actHtml = p.no_work_since ? noWorkBadge(p.no_work_since)
        : (runN || waitN)
        ? `<span class="prow-act num">${runN ? `<b class="hc-run">${esc(t("member.home_run_sp", {n: runN}))}</b>` : ""}${runN && waitN ? `<span class="mut"> · </span>` : ""}${waitN ? `<span class="hc-wait">${esc(t("member.home_wait_sp", {n: waitN}))}</span>` : ""}</span>`
        : sp && (sp.cards || sp.queued || sp.waiting)
        ? `<span class="prow-act sm mut">${esc([sp.cards ? t("member.home_sp_cards_used", {n: wtxt(sp.cards)}) : "", sp.queued ? t("member.home_sp_queued", {n: sp.queued}) : "", sp.waiting ? t("member.home_wait_sp", {n: sp.waiting}) : ""].filter(Boolean).join(" · "))}</span>`
        : `<span class="prow-act sm mut">${esc(t("member.home_tag_idle"))}</span>`;
      const etaTip = p.generated ? tip(t("member.home_eta_updated_tip", {ts: ts(p.generated)})) : "";
      const etaHtml = p.no_work_since ? ""
        : prep ? `<span class="prow-eta sm mut" ${etaTip}>${esc(prepEnd())}</span>`
        : endTs ? `<span class="prow-eta sm num" ${etaTip}>${esc(t("member.home_eta_short", {ts: ts(endTs)}))}</span>`
        : `<span class="prow-eta sm mut" ${etaTip}>—</span>`;
      const mkHtml = mk
        ? `<span class="prow-mk sm" ${tip(t("member.home_mk_tip", {label: mk.label, ts: ts(mk.ts)}))}>${esc(mk.label)} ${tsMD(mk.ts)} <span class="mut">${esc(t("member.home_mk_after", {dur: dur(mk.ts - now)}))}</span></span>` : "";
      const wtHtml = sp?.wait_avg != null
        ? `<span class="prow-wt sm mut nw" ${sp.wait_n ? tip(t("member.home_wait_avg_tip", {n: sp.wait_n})) : ""}>${esc(t("member.home_wait_avg", {dur: dur(sp.wait_avg * 60)}))}</span>` : "";
      const totHtml = projTotalsHtml(p.totals || sp?.totals, {prefix: t("member.home_tot_prefix"), sep: " · ", cls: "prow-tot sm mut nw num"});
      const needShare = showShare(sp);
      const ctlHtml = sp ? schedRowControls(sp) : "";
      const shareTip = tip(t("member.home_my_share_tip"));
      const shareHtml = needShare ? `<div class="prow-share" ${shareTip}><span class="sm mut nw dsk">${esc(t("member.home_my_share_lbl"))}</span>${shareBar(sp)}</div>` : "";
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
    ? `<span class="sm mut prow-rule">${meta.rule}${hid ? ` <a class="nw" href="#/pool">${esc(t("member.home_all_projects_more"))}</a>` : ""}</span>`
    : hid ? `<span class="sm mut"><a class="nw" href="#/pool">${esc(t("member.home_all_proj_sched_more"))}</a></span>` : "";
  const myCompHtml = hasSched ? myPersonShareStrip(matchedSched) : "";
  return `<div class="card"><div class="chd wrap"><b>${esc(hasSched ? t("member.home_projects_sched_title") : t("member.home_projects_title"))}</b>${hasSched ? helpTip("sched") : ""}${hdSub}<span class="sp"></span>${newProjBtn}</div>`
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
  const sharedDk = mode === "card" && typeof sharedParts === "function" ? sharedParts() : null;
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
        + (rest > 0 ? `<div class="hmore-bar"><button type="button" class="lnk sm" data-hact="hosts-more" aria-expanded="false">${esc(t("member.home_hosts_expand_rest", {n: rest}))}</button><span class="sm mut">·</span><a class="sm" href="#/hosts">${esc(t("member.home_all_hosts_more"))}</a></div>` : "");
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
            + `<span class="sm mut">${esc(t("member.home_pool_grp_meta", {up, total: pg.hosts.length, gpus, runs: runs ? t("member.home_pool_grp_runs", {n: runs}) : ""}))}</span>`
            + `${folded ? `<span class="sm mut">${esc(t("member.home_folded_paren"))}</span>` : ""}</span></div>`
            + (folded ? "" : renderList(pg.hosts, {inPoolGroup: !!pg.pool})) + `</div>`;
        }).join("");
      if (narrow && mainHosts.length > mobileTake) {
        bodyHtml += `<div class="hmore-bar"><button type="button" class="lnk sm" data-hact="hosts-more" aria-expanded="true">${esc(t("member.home_hosts_collapse", {n: mobileTake}))}</button><span class="sm mut">·</span><a class="sm" href="#/hosts">${esc(t("member.home_all_hosts_more"))}</a></div>`;
      }
    }
  } else {
    bodyHtml = `<div class="empty">${endedEphs.length
      ? esc(t("member.home_hosts_none_online"))
      : selfView
      ? (() => {
        if (poolAllReturned) return t("member.home_hosts_pool_empty", {
          link: `<a href="#/pool">${esc(t("member.home_pool_lbl"))}</a>`,
          add: ME.write ? t("member.home_hosts_or_add", {btn: `<button type="button" class="btn mini-btn" data-drw="#/ext/new">${esc(t("member.home_add_host_btn"))}</button>`}) : "",
        });
        const ls = [fleetN ? t("member.home_hosts_go_scm_desc", {link: `<a href="#/hosts/scm">${esc(t("member.home_hosts_go_scm"))}</a>`}) : "", ME.write ? `<button type="button" class="btn mini-btn" data-drw="#/ext/new">${esc(t("member.home_add_host_btn"))}</button>` : ""].filter(Boolean);
        return t("member.home_hosts_none_avail", {tail: ls.length ? t("member.home_hosts_none_avail_list", {items: ls.join(t("member.home_hosts_or_sep"))}) : t("member.home_period")});
      })()
      : esc(t("member.home_hosts_none_cfg"))}</div>`;
  }
  const ephRelN = endedEphs.filter(e => e?.releasing).length;
  const ephEndOpen = endedEphs.some(e => e?.releasing || ephEndedLost(e)) || !!(ST.get("cardOpen", {}).ephEnd || (POP?.k === "eph-clean" && String(POP?.id || "").endsWith(":home")));
  const endedFold = endedEphs.length ? `<div style="border-top:1px solid var(--line);padding:8px 14px"><details class="dfold" data-fold="ephEnd"${ephEndOpen ? " open" : ""}>
    <summary class="row wrap" style="gap:8px;align-items:center"><span class="sm mut">${esc(t("member.home_eph_ended_cnt", {title: t(ephRelN === endedEphs.length ? "member.home_eph_rel_only" : "member.home_eph_ended_title"), n: endedEphs.length, rel: ephRelN && ephRelN < endedEphs.length ? t("member.home_eph_ended_rel_part", {n: ephRelN}) : ""}))}</span><span class="sm mut">${esc(t(ephRelN ? "member.home_eph_rel_hint" : "member.home_eph_ended_hint"))}</span></summary>
    <div style="margin-top:8px">${ephEndedSec(endedEphs, "home", false)}</div></details></div>` : "";
  const modeSeg = mainHosts.length
    ? `<div class="seg home-hseg" role="group" aria-label="${esc(t("member.home_hosts_density_aria"))}"><button type="button" data-hact="host-mode" data-v="compact" class="${mode === "compact" ? "on" : ""}" aria-pressed="${mode === "compact"}">${esc(t("member.home_mode_compact"))}</button><button type="button" data-hact="host-mode" data-v="card" class="${mode === "card" ? "on" : ""}" aria-pressed="${mode === "card"}">${esc(t("member.home_mode_card"))}</button></div>` : "";
  const scopeSeg = viewScopeSegHtml("common.vscope_hosts_all");
  const sumTxt = mainHosts.length ? `<span class="sm mut nw">${esc(t("member.home_hosts_online_cnt", {up: upN, total: mainHosts.length}))}</span>` : "";
  return `<div class="card"><div class="chd wrap"><b>${esc(t("member.home_hosts_title"))}</b>${helpTip("home_hosts")}${sumTxt}<span class="sp"></span>${scopeSeg}${modeSeg}<a class="sm nw" href="#/hosts">${esc(t("member.home_all_hosts_more"))}</a></div>`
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
    if (mh.length) bits.push(esc(t("member.home_ob_avail_hosts", {n: mh.length})));
    if (poolInfos.length) {
      bits.push(t("member.home_ob_assigned_pools", {list: poolInfos.map(p => {
        const nm = p.label && p.label !== p.host_id ? `${esc(p.label)}（<code>${esc(p.host_id)}</code>）` : `<code>${esc(p.host_id)}</code>`;
        return p.user_root ? t("member.home_ob_pool_user_root", {name: nm, root: `<code>${esc(p.user_root)}</code>`}) : nm;
      }).join("；")}));
    }
    if (colabPoolN > 0) bits.push(esc(t("member.home_ob_avail_colab", {n: colabPoolN})));
    if (colabInvN > 0) bits.push(esc(t("member.home_ob_colab_inv_more", {n: colabInvN})));
    s1Desc = bits.join(" · ") || esc(t("member.home_ob_compute_assigned"));
    const actBtns = [];
    if (mh.length || poolInfos.length) actBtns.push(`<a class="btn mini-btn" href="#/hosts">${esc(t("member.home_ob_view_compute"))}</a>`);
    if (colabPoolN > 0 || colabInvN > 0) actBtns.push(`<a class="btn mini-btn" href="#/colab">${esc(t("member.home_ob_go_colab"))}</a>`);
    if (!actBtns.length) actBtns.push(`<a class="btn mini-btn" href="#/hosts">${esc(t("member.home_ob_view_compute"))}</a>`);
    if (!M?.admin && canAddHost() && !hasOwnPersonalHost()) actBtns.push(`<button type="button" class="btn mini-btn" data-drw="#/ext/new">${esc(t("member.home_add_host_btn"))}</button>`);
    s1Acts = actBtns.join(" ");
  } else {
    s1Desc = colabInvN > 0
      ? t("member.home_ob_s1_inv", {n: colabInvN, link: `<a href="#/colab">${esc(t("member.home_kpi_sec_colab"))}</a>`, hosts: esc(ONBOARD.hosts)})
      : !myHosts().length && poolAllReturned
      ? t("member.home_ob_s1_pool_empty", {link: `<a href="#/pool">${esc(t("member.home_pool_lbl"))}</a>`})
      : optOutN
      ? t("member.home_ob_s1_opt_out", {n: optOutN, link: `<a href="#/hosts/scm">${esc(t("member.home_ob_scm_link"))}</a>`})
      : fleetN
      ? t("member.home_ob_s1_fleet", {n: fleetN, link: `<a href="#/hosts/scm">${esc(t("member.home_ob_scm_link"))}</a>`})
      : t("member.home_ob_s1_none", {hosts: esc(ONBOARD.hosts)});
    s1Acts = [
      colabInvN > 0 ? `<a class="btn pri mini-btn" href="#/colab">${esc(t("member.home_ob_go_colab"))}</a>` : "",
      poolAllReturned ? `<a class="btn mini-btn" href="#/pool">${esc(t("member.home_ob_view_pool"))}</a>` : "",
      fleetN ? `<a class="btn mini-btn" href="#/hosts/scm">${esc(t("member.home_hosts_go_scm"))}</a>` : "",
      M?.write ? `<button type="button" class="btn mini-btn" data-drw="#/ext/new">${esc(t("member.home_add_host_btn"))}</button>` : "",
    ].filter(Boolean).join(" ");
  }

  // 步骤 2：命令行已登录
  const s2Desc = step2Ok
    ? t("member.home_ob_s2_ok", {n: tokN, cmd: "<code>labmon</code>"})
    : t("member.home_ob_s2_todo", {cmd: "<code>labmon login</code>"});
  const s2Acts = step2Ok
    ? `<a class="btn mini-btn" href="#/me/security">${esc(t("member.home_ob_view_tokens"))}</a>`
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(setupPrompt)}">${esc(t("member.home_ob_copy_ai_setup"))}</button><a class="btn mini-btn" href="#/me">${esc(t("member.home_ob_manual_install"))}</a>`;

  // 步骤 3：手机推送已配置
  const s3Target = pushCfg.target || t("member.home_ob_push_channel");
  const s3Desc = esc(step3Ok ? t("member.home_ob_s3_ok", {target: s3Target}) : t("member.home_ob_s3_todo"));
  const s3Acts = `<a class="btn mini-btn" href="#/me/push">${esc(t("member.home_ob_setup_push"))}</a>`;

  // 步骤 4：首个项目已登记（步骤 2 未完成时置灰提示，避免同卡出现两个同名主按钮）
  const s4Locked = !step4Ok && !step2Ok;
  const s4Desc = esc(step4Ok
    ? t("member.home_ob_s4_ok", {n: projN, reuse: ONBOARD.projectReuse})
    : s4Locked
    ? t("member.home_ob_s4_locked", {reuse: ONBOARD.projectReuse})
    : t("member.home_ob_s4_todo", {reuse: ONBOARD.projectReuse, ssh: prefSsh ? t("member.home_ob_s4_ssh") : ""}));
  const s4Acts = step4Ok
    ? `<a class="btn mini-btn" href="#/p/${encodeURIComponent((D.projects[0]?.id || M?.own?.[0] || ""))}">${esc(t("member.home_ob_open_proj"))}</a>`
    : s4Locked
    ? `<span class="sm mut ob-wait">${esc(t("member.home_ob_wait_s2"))}</span>`
    : `<button type="button" class="btn pri mini-btn" data-copy="${esc(projPrompt)}">${esc(t("member.home_ob_copy_ai_proj"))}</button><button type="button" class="btn mini-btn" data-drw="#/project/new">${esc(t("member.home_ob_new_proj_guide"))}</button>`;

  const steps = [
    {n: 1, ok: step1Ok, title: t("member.home_ob_step1_title"), desc: s1Desc, acts: s1Acts},
    {n: 2, ok: step2Ok, title: t("member.home_ob_step2_title"), desc: s2Desc, acts: s2Acts},
    {n: 3, ok: step3Ok, title: t("member.home_ob_step3_title"), desc: s3Desc, acts: s3Acts},
    {n: 4, ok: step4Ok, locked: s4Locked, title: t("member.home_ob_step4_title"), desc: s4Desc, acts: s4Acts},
  ];
  const rowsHtml = steps.map(s => `<div class="ob-step${s.ok ? " done" : ""}${s.locked ? " locked" : ""}">
    <span class="ob-mark" aria-hidden="true">${s.ok ? "✓" : s.n}</span>
    <div class="ob-body">
      <div class="ob-title"><b>${esc(s.title)}</b><span class="badge ${s.ok ? "b-ok" : "b-mute"}">${esc(s.ok ? t("member.home_ob_done") : t("member.home_ob_pending"))}</span></div>
      <div class="ob-desc sm">${s.desc}</div>
    </div>
    ${s.acts ? `<div class="ob-acts row wrap">${s.acts}</div>` : ""}
  </div>`).join("");
  const neverHtml = prefSsh ? `<p class="sm mut ob-never">${esc(ONBOARD.never)}</p>` : "";
  return dSec(t("member.home_ob_title"), `<div class="ob-list">${rowsHtml}</div>${neverHtml}`,
    `<span class="badge ${doneN === 4 ? "b-ok" : "b-mute"}">${esc(t("member.home_ob_progress", {done: doneN}))}</span>`);
}
// 总览告警统一汇总（导航角标、#home-alerts、KPI「告警」卡片与抽屉共用，普通用户不混入管理员全局运维告警）
function homeKpiAlertData(selfView) {
  const al = allAlerts();
  const fal = selfView ? (D.fleet?.scope === "self" ? fleetAlerts(false, false) : []) : fleetAlerts(false, false);
  const dal = diskNotifyAlerts();
  const pal = projAlerts();
  const poolErr = selfView ? "" : (D.pool?.error || "");
  const fLbl = selfView ? t("member.home_my_servers") : t("member.home_scm_servers"), fHref = "#/hosts/scm";
  const items = [
    ...(poolErr ? [{cat: "pool", html: esc(t("member.home_alert_pool_err", {err: poolErr}))}] : []),
    ...al.map(a => ({cat: "host", html: `⚠ ${esc(a)}`})),
    ...fal.map(a => ({cat: "fleet", html: `⚠ <a href="${fHref}">${esc(fLbl)}</a>：${esc(a)}`})),
    ...dal.map(a => ({cat: "disk", html: `⚠ <a href="#/disk">${esc(t("member.home_shared_drive"))}</a>：${esc(a)}`})),
    ...pal.map(({ps, m, ack}) => {
      const act = ack ? ackNoWorkBtnHtml(ack.pid, ack) : "";
      const body = `⚠ ${ps.map(p => `<a href="#/p/${encodeURIComponent(p.id)}">${esc(p.title || p.id)}</a>`).join("、")}：${esc(m)}`;
      return {cat: "proj", html: act ? `<span class="al-msg">${body}</span>${act}` : body, hasAct: !!act};
    }),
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
    const badge = r?.state === "held" ? {cls: "b-warn", label: t("member.home_lease_held")}
      : r?.state === "ready" ? {cls: "b-ok", label: t("member.home_lease_ready")}
      : r ? {cls: "b-mute", label: t("member.home_lease_prepared")}
      : h.platform_kind === "other" ? {cls: soon ? "b-warn" : "b-mute", label: t("member.home_lease_ext_need")}
      : {cls: soon ? "b-warn" : "b-mute", label: t("member.home_lease_need")};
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
  const poolQueued = poolUniqueQueued(pools);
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
  const myProjIds = new Set(ownProjects().map(p => p.id));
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
  const mk = ownProjects().flatMap(p => (p.markers || []).map(m => ({...m, p}))).filter(m => m.ts > now).sort((a, b) => a.ts - b.ts)[0];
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
        lbl: p || (k === "__other__" ? t("member.home_other_usage") : k === "__unreg__" ? t("member.home_unreg_proj") : k),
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
const canOpenKpiDrawer = (id, kd) => !!id && homeKpiValidIds(kd).has(id);

// 单轮 render 惰性复用 homeKpiData()：仅按快照/身份/ACC.me/语言引用匹配，严禁跨刷新残留脏缓存
function createHomeKpiMemo() {
  let snap = null;
  return () => {
    const d = D, me = ME, live = LIVE;
    const accMe = typeof ACC !== "undefined" ? ACC.me : null;
    const lang = typeof langResolved === "function" ? langResolved() : "";
    if (snap && snap.d === d && snap.me === me && snap.live === live && snap.accMe === accMe && snap.lang === lang) {
      return snap.data;
    }
    const data = homeKpiData();
    snap = {d, me, live, accMe, lang, data};
    return data;
  };
}

function homeKpiBuildCards(kd) {
  const {selfView, now, allHosts, hostsUp, gUsed, gTot, vramPct, totalGpus, freeGpus, U,
    pools, poolSchedFree, poolTotalGpus, poolMaxFree, poolQueued, usePoolCompute, poolAvail, computeChannels,
    jobs, blocked, waitTotal, waitTruncUnknown, prepAll, last, mk, leaseHosts, quotaSummary, alerts} = kd;
  const ch = computeChannels || {sharedList: [], sharedFreeGpus: 0, sharedTotalGpus: 0, sharedUp: 0, colabEntries: [], otherHosts: [], otherFreeGpus: 0, otherTotalGpus: 0, otherUp: 0};
  const channelParts = [];
  if (pools.length > 0) channelParts.push(poolTotalGpus > 0 ? t("member.home_ch_pool_free", {free: poolSchedFree, total: poolTotalGpus}) : t("member.home_ch_pool_cnt", {n: pools.length}));
  if (ch.sharedList.length > 0) channelParts.push(ch.sharedTotalGpus > 0 ? t("member.home_ch_shared_free", {free: ch.sharedFreeGpus, total: ch.sharedTotalGpus}) : t("member.home_ch_shared_up", {up: ch.sharedUp, total: ch.sharedList.length}));
  if (ch.colabEntries.length > 0) {
    const cbTxt = ch.colabEntries.length === 1 && typeof ch.colabEntries[0].p.balance === "number"
      ? t("member.home_ch_colab_cu", {cu: g1(ch.colabEntries[0].p.balance)})
      : t("member.home_ch_colab_cnt", {n: ch.colabEntries.length});
    channelParts.push(cbTxt);
  }
  if (ch.otherHosts.length > 0 && channelParts.length > 0) {
    channelParts.push(ch.otherTotalGpus > 0 ? t("member.home_ch_other_free", {free: ch.otherFreeGpus}) : t("member.home_ch_other_up", {up: ch.otherUp, total: ch.otherHosts.length}));
  }
  const hasMultiChannels = channelParts.length > 1 || (channelParts.length === 1 && ch.colabEntries.length > 0 && !usePoolCompute);
  const channelLine = channelParts.join(" · ");
  const workSub = last
    ? t("member.home_work_sub_eta", {ts: tsNear(last.t1), dur: dur(last.t1 - now)})
    : prepAll ? prepEnd()
    : (jobs.length || waitTotal) ? ([blocked.length ? t("member.home_work_blocked_cnt", {n: blocked.length}) : "", waitTruncUnknown ? t("member.home_work_pool_trunc") : t("member.home_work_no_eta")].filter(Boolean).join(" · "))
    : waitTruncUnknown ? t("member.home_work_pool_trunc") : t("member.home_work_idle");
  const workTip = [
    t("member.home_work_tip_counts", {who: selfView ? t("member.home_mine_prefix") : "", run: jobs.length, q: waitTotal}),
    last ? t("member.home_work_tip_all_eta", {ts: ts(last.t1), proj: projName(last.p, {plain: true}), dur: dur(last.t1 - now)}) : "",
    mk ? t("member.home_work_tip_mk", {proj: projName(mk.p.id, {plain: true}), label: mk.label, ts: ts(mk.ts)}) : "",
    blocked.length ? t("member.home_work_blocked_cnt", {n: blocked.length}) : "",
    waitTruncUnknown ? t("member.home_work_tip_trunc") : "",
    t("member.home_click_details"),
  ].filter(Boolean).join("\n");
  const alertSummary = (al, fal, dal, pal, poolErr, fLbl) => [
    pal.length ? t("member.home_al_sum_proj", {n: pal.length}) : "",
    al.length ? t("member.home_al_sum_host", {n: al.length}) : "",
    fal.length ? `${fLbl} ${fal.length}` : "",
    dal.length ? t("member.home_al_sum_disk", {n: dal.length}) : "",
    poolErr ? t("member.home_al_sum_pool_cfg") : "",
  ].filter(Boolean).join(" · ");
  const cards = [];
  if (!selfView) {
    const compVal = totalGpus > 0 ? `${esc(t("member.home_kpi_free_val", {free: freeGpus}))}<small>${esc(t("member.home_kpi_of_cards_sm", {total: totalGpus}))}</small>`
      : allHosts.length ? `${hostsUp}<small>${esc(t("member.home_kpi_online_hosts_sm", {total: allHosts.length}))}</small>`
      : ch.colabEntries.length ? `Colab ${ch.colabEntries.length}<small>${esc(t("member.home_kpi_colab_pools_sm"))}</small>` : `0<small>${esc(t("member.home_kpi_zero_hosts_sm"))}</small>`;
    const compSub = hasMultiChannels
      ? esc(channelLine)
      : totalGpus > 0
        ? esc(t("member.home_kpi_vram_util", {vram: vramPct ?? "—", util: U.v != null ? U.big : "—"}))
        : esc(allHosts.length ? t("member.home_kpi_no_gpu_online", {up: hostsUp}) : t("member.home_kpi_no_active_hosts"));
    const compTip = [
      totalGpus > 0 ? t("member.home_kpi_comp_tip_gpu", {free: freeGpus, total: totalGpus, used: mb2g(gUsed), tot: mb2g(gTot)}) : t("member.home_kpi_comp_tip_hosts", {up: hostsUp, total: allHosts.length}),
      channelLine ? t("member.home_kpi_channels_line", {line: channelLine}) : "",
      U.v != null ? U.tip : "",
      t("member.home_kpi_comp_tip_more"),
    ].filter(Boolean).join("\n");
    cards.push({id: "compute", title: t("member.home_kpi_compute_title"), valHtml: compVal, subHtml: compSub, tip: compTip});
    cards.push({id: "work", title: t("member.home_kpi_work_title"), valHtml: `${jobs.length}<small>${esc(t("member.home_run_unit_sm"))}</small> / ${waitTotal}<small>${esc(t("member.home_wait_unit_sm"))}</small>`, subHtml: esc(workSub), tip: workTip});
    if (leaseHosts.length) {
      const lease = leaseHosts[0];
      cards.push({
        id: "lease", title: t("member.home_kpi_lease_title"), valHtml: leaseHtml(lease.lease_end),
        subHtml: esc(t("member.home_kpi_lease_sub", {host: hostShort(lease), ts: ts(lease.lease_end)})),
        tip: t("member.home_kpi_lease_tip", {name: lease.label || lease.id, ts: ts(lease.lease_end), n: leaseHosts.length}),
      });
    }
    cards.push({
      id: "alerts", title: t("member.home_kpi_alerts_title"), valHtml: `${alerts.na}<small>${esc(t("member.home_cnt_item_sm"))}</small>`,
      valStyle: `color:${alerts.na ? "var(--bad)" : "var(--ok)"}`,
      subHtml: esc(alerts.na ? alertSummary(alerts.al, alerts.fal, alerts.dal, alerts.pal, alerts.poolErr, alerts.fLbl) : t("member.home_worker_online_sub", {up: hostsUp, total: allHosts.length})),
      tip: alerts.na ? t("member.home_kpi_alerts_tip_on", {n: alerts.na}) : t("member.home_kpi_alerts_tip_ok", {up: hostsUp, total: allHosts.length}),
    });
    return cards;
  }
  const uCompVal = usePoolCompute
    ? `${esc(t("member.home_kpi_ready_val", {n: poolSchedFree}))}<small>${esc(t("member.home_kpi_cards_sm"))}</small>`
    : totalGpus > 0 ? `${esc(t("member.home_kpi_free_val", {free: freeGpus}))}<small>${esc(t("member.home_kpi_of_cards_sm", {total: totalGpus}))}</small>`
    : allHosts.length ? `${hostsUp}<small>${esc(t("member.home_kpi_online_hosts_sm", {total: allHosts.length}))}</small>`
    : ch.colabEntries.length ? `Colab ${ch.colabEntries.length}<small>${esc(t("member.home_kpi_colab_pools_sm"))}</small>` : `0<small>${esc(t("member.home_kpi_zero_hosts_sm"))}</small>`;
  const uCompWarn = usePoolCompute
    ? (poolSchedFree === 0 && ch.sharedFreeGpus === 0 && ch.colabEntries.length === 0)
    : (totalGpus > 0 && freeGpus === 0 && ch.colabEntries.length === 0);
  const {nextFreeTs, shareableCards, maxFreeVramMb} = poolAvail;
  const shareGib = shareableCards > 0 && maxFreeVramMb != null && maxFreeVramMb >= POOL_SHARE_MIN_MB ? Math.floor(maxFreeVramMb / 1024) : 0;
  const nextShort = nextFreeTs ? t("member.home_kpi_next_free_short", {dur: dur(nextFreeTs - now)}) : "";
  const shareShort = shareGib > 0 ? t("member.home_kpi_share_short", {n: shareableCards, gb: shareGib}) : "";
  const uCompSub = hasMultiChannels
    ? esc(channelLine)
    : esc(usePoolCompute
      ? (poolSchedFree > 0
        ? t("member.home_kpi_max_contig", {n: poolMaxFree, q: poolQueued})
        : nextShort && shareShort ? `${nextShort} · ${shareShort}`
        : nextShort ? `${nextShort} · ${t("member.home_kpi_pool_q_only", {q: poolQueued})}`
        : shareShort ? `${shareShort} · ${t("member.home_kpi_pool_q_only", {q: poolQueued})}`
        : t("member.home_kpi_pool_q_only", {q: poolQueued}))
      : totalGpus > 0 ? t("member.home_kpi_vram_util", {vram: vramPct ?? "—", util: U.v != null ? U.big : "—"})
      : (allHosts.length ? t("member.home_kpi_no_gpu_online", {up: hostsUp}) : t("member.home_kpi_no_avail_compute")));
  const shareTipLine = shareGib > 0
    ? t("member.home_kpi_share_tip", {n: shareableCards, gb: floorGibText(maxFreeVramMb)})
    : t("member.home_kpi_share_tip_none");
  const uCompTip = usePoolCompute
    ? (poolSchedFree > 0
      ? [
        t("member.home_kpi_ucomp_tip_free", {free: poolSchedFree, total: poolTotalGpus, maxFree: poolMaxFree, q: poolQueued}),
        hasMultiChannels ? t("member.home_kpi_channels_line", {line: channelLine}) : "",
        shareGib > 0 ? shareTipLine : "",
        t("member.home_click_details"),
      ].filter(Boolean).join("\n")
      : [
        t("member.home_kpi_ucomp_tip_full", {total: poolTotalGpus, q: poolQueued}),
        t("member.home_kpi_ucomp_tip_next", {val: nextFreeTs ? t("member.home_kpi_next_ts_dur", {ts: ts(nextFreeTs), dur: dur(nextFreeTs - now)}) : t("member.home_kpi_no_plan")}),
        hasMultiChannels ? t("member.home_kpi_channels_line", {line: channelLine}) : "",
        shareTipLine,
        t("member.home_click_details"),
      ].filter(Boolean).join("\n"))
    : [
      totalGpus > 0 ? t("member.home_kpi_comp_tip_gpu", {free: freeGpus, total: totalGpus, used: mb2g(gUsed), tot: mb2g(gTot)}) : t("member.home_kpi_comp_tip_hosts", {up: hostsUp, total: allHosts.length}),
      channelLine ? t("member.home_kpi_channels_line", {line: channelLine}) : "",
      U.v != null ? U.tip : "",
      t("member.home_click_details"),
    ].filter(Boolean).join("\n");
  cards.push({id: "compute", title: t("member.home_kpi_compute_title"), valHtml: uCompVal, valStyle: uCompWarn ? "color:var(--warn)" : "", subHtml: uCompSub, tip: uCompTip});
  cards.push({id: "work", title: t("member.home_kpi_my_work_title"), valHtml: `${jobs.length}<small>${esc(t("member.home_run_unit_sm"))}</small> / ${waitTotal}<small>${esc(t("member.home_wait_unit_sm"))}</small>`, subHtml: esc(workSub), tip: workTip});
  if (pools.length > 0) {
    const {hasAnyStat, missingStatCount, deservedAllSum, myGpusSum, soonSelf} = quotaSummary;
    const partialNote = hasAnyStat && missingStatCount > 0 ? t("member.home_kpi_partial_refresh", {n: missingStatCount}) : "";
    cards.push({
      id: "quota", title: t("member.home_kpi_quota_title"),
      valHtml: hasAnyStat ? `${esc(t("member.home_kpi_guaranteed_val", {n: gpuNum(deservedAllSum)}))}<small>${esc(t("member.home_kpi_guaranteed_sm"))}</small>` : "—",
      subHtml: esc(t("member.home_kpi_quota_sub", {used: hasAnyStat ? gpuNum(myGpusSum) : "—", total: poolTotalGpus, partial: partialNote, soon: soonSelf ? t("member.home_kpi_host_soon", {host: hostShort(soonSelf)}) : ""})),
      tip: (hasAnyStat ? t("member.home_kpi_quota_tip_has", {floor: gpuNum(deservedAllSum), used: gpuNum(myGpusSum)}) : t("member.home_kpi_quota_tip_wait"))
        + (missingStatCount > 0 && hasAnyStat ? t("member.home_kpi_quota_tip_miss", {n: missingStatCount}) : "")
        + t("member.home_kpi_quota_tip_tail", {total: poolTotalGpus, lease: leaseHosts.length ? t("member.home_kpi_quota_tip_lease", {n: leaseHosts.length}) : ""}),
    });
  } else if (leaseHosts.length > 0) {
    const lease = leaseHosts[0];
    cards.push({
      id: "quota", title: t("member.home_kpi_lease_title"), valHtml: leaseHtml(lease.lease_end),
      subHtml: esc(t("member.home_kpi_lease_sub", {host: hostShort(lease), ts: ts(lease.lease_end)})),
      tip: t("member.home_kpi_lease_self_tip", {name: lease.label || lease.id, ts: ts(lease.lease_end), n: leaseHosts.length}),
    });
  }
  cards.push({
    id: "alerts", title: t("member.home_kpi_my_alerts_title"), valHtml: `${alerts.na}<small>${esc(t("member.home_cnt_item_sm"))}</small>`,
    valStyle: `color:${alerts.na ? "var(--bad)" : "var(--ok)"}`,
    subHtml: esc(alerts.na ? alertSummary(alerts.al, alerts.fal, alerts.dal, alerts.pal, "", alerts.fLbl) : t("member.home_kpi_my_alerts_ok")),
    tip: alerts.na ? t("member.home_kpi_my_alerts_tip_on", {n: alerts.na}) : t("member.home_kpi_my_alerts_tip_ok"),
  });
  return cards;
}

function homeKpiCards(kd, curDrw) {
  const cls = kd.cards.length <= 3 ? "k3" : "k4";
  const openId = curDrw?.k === "kpi" ? curDrw.id : "";
  return `<div class="kpis ${cls}">` + kd.cards.map(c => {
    const on = openId === c.id;
    return `<div class="kpi kpi-go${on ? " on" : ""}" tabindex="0" role="button" data-drw="${esc(DH.kpi(c.id))}" data-hkpi="${esc(c.id)}" aria-haspopup="dialog" aria-expanded="${on ? "true" : "false"}" ${tip(c.tip)}>`
      + `<div class="k"><span class="kt">${esc(c.title)}</span><span class="kh">${esc(t("member.home_kpi_details_lbl"))}</span></div>`
      + `<div class="v"${c.valStyle ? ` style="${c.valStyle}"` : ""}>${c.valHtml}</div>`
      + `<div class="s">${c.subHtml}</div></div>`;
  }).join("") + `</div>`;
}

// 总览 KPI 右侧明细抽屉（#/kpi/<id>，复用站内唯一 drawer 框架；s 字段统一自动 esc 防 XSS）
const kpiSumGrid = (items, cls = "") => `<div class="kpi-sum${cls ? ` ${cls}` : ""}">${items.map(x => `<div class="kpi-stat"${x.tip ? ` ${tip(x.tip)}` : ""}><div class="ks-k">${esc(x.k)}</div><div class="ks-v num"${x.style ? ` style="${x.style}"` : ""}>${x.v}</div>${x.s ? `<div class="ks-s sm mut">${esc(x.s)}</div>` : ""}</div>`).join("")}</div>`;

function kpiLeaseListHtml(rows) {
  if (!rows.length) return `<div class="empty">${esc(t("member.home_kpi_no_leased_hosts"))}</div>`;
  return `<div class="kdrw-list">` + rows.map(({h, badge, blk, autoOn}) => `<div class="kdrw-row link" tabindex="0" role="button" data-drw="${esc(DH.host(h.id))}">`
    + `<div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || hostShort(h))}</b><span class="badge ${badge.cls} tag-sm">${esc(badge.label)}</span></span><span class="kdrw-val num">${leaseHtml(h.lease_end)}</span></div>`
    + `<div class="kdrw-sub sm mut"><span>${esc(t("member.home_kpi_expires_at", {ts: ts(h.lease_end)}))}</span>${blk ? ` · ${renewNoteHtml({note: blk, autoQuiet: autoOn})}` : ""}</div></div>`).join("") + `</div>`;
}

function kpiComputeDrawer(kd) {
  const {selfView, now, allHosts, hostsUp, gUsed, gTot, vramPct, totalGpus, freeGpus, U,
    pools, poolViews, poolSchedFree, poolTotalGpus, poolMaxFree, poolQueued, usePoolCompute, poolAvail, computeChannels} = kd;
  const ch = computeChannels || {sharedList: [], sharedRows: [], sharedFreeGpus: 0, sharedTotalGpus: 0, sharedUp: 0, colabEntries: [], otherHosts: [], otherRows: [], otherFreeGpus: 0, otherTotalGpus: 0, otherUp: 0};
  const {nextFreeTs, shareableCards, maxFreeVramMb, poolDrainTs, poolDrainPrep, byPool} = poolAvail;
  const shareGib = shareableCards > 0 && maxFreeVramMb != null && maxFreeVramMb >= POOL_SHARE_MIN_MB ? Math.floor(maxFreeVramMb / 1024) : 0;
  const subParts = [];
  if (pools.length) subParts.push(t("member.home_kpi_comp_sub_pool", {free: poolSchedFree, total: poolTotalGpus}));
  if (ch.sharedList.length) subParts.push(ch.sharedTotalGpus ? t("member.home_ch_shared_free", {free: ch.sharedFreeGpus, total: ch.sharedTotalGpus}) : t("member.home_ch_shared_up", {up: ch.sharedUp, total: ch.sharedList.length}));
  if (ch.colabEntries.length) subParts.push(t("member.home_ch_colab_cnt", {n: ch.colabEntries.length}));
  if (ch.otherHosts.length) subParts.push(ch.otherTotalGpus ? t("member.home_ch_other_free", {free: `${ch.otherFreeGpus}/${ch.otherTotalGpus}`}) : t("member.home_ch_other_up", {up: ch.otherUp, total: ch.otherHosts.length}));
  const sub = subParts.length
    ? subParts.join(" · ")
    : t("member.home_kpi_comp_sub_hosts", {up: hostsUp, total: allHosts.length, gpu: totalGpus ? t("member.home_kpi_comp_sub_gpu", {n: totalGpus}) : ""});
  const stats = usePoolCompute
    ? [
      {k: t("member.home_kpi_stat_ready"), v: `${poolSchedFree}<small> / ${poolTotalGpus}</small>`, style: poolSchedFree === 0 ? "color:var(--warn)" : "", s: poolSchedFree > 0 ? t("member.home_kpi_stat_max_contig", {n: poolMaxFree}) : t("member.home_kpi_stat_all_full")},
      {
        k: t("member.home_kpi_stat_next_free"),
        v: poolSchedFree > 0 ? esc(t("member.home_kpi_stat_now_free")) : nextFreeTs ? tsNear(nextFreeTs) : "—",
        s: poolSchedFree > 0 ? t("member.home_kpi_stat_ready_sub", {n: poolSchedFree}) : nextFreeTs ? t("member.home_kpi_stat_next_sub", {dur: dur(nextFreeTs - now)}) : t("member.home_kpi_no_plan"),
        tip: poolSchedFree > 0
          ? t("member.home_kpi_stat_ready_tip", {n: poolSchedFree})
          : nextFreeTs
            ? t("member.home_kpi_stat_next_tip", {ts: ts(nextFreeTs), dur: dur(nextFreeTs - now)})
            : t("member.home_kpi_stat_next_no_tip"),
      },
      {
        k: t("member.home_kpi_stat_share"),
        v: shareGib > 0 ? `${shareableCards}<small>${esc(t("member.home_kpi_stat_share_unit"))}</small>` : "—",
        s: shareGib > 0 ? t("member.home_kpi_stat_share_sub", {gb: floorGibText(maxFreeVramMb)}) : t("member.home_kpi_stat_share_none"),
        tip: shareGib > 0
          ? t("member.home_kpi_stat_share_tip", {n: shareableCards, gb: floorGibText(maxFreeVramMb)})
          : t("member.home_kpi_stat_share_no_tip"),
      },
      {k: t("member.home_kpi_stat_pool_q"), v: `${poolQueued}<small>${esc(t("member.home_kpi_stat_cnt_unit"))}</small>`, s: t("member.home_kpi_stat_n_pools", {n: pools.length})},
      {
        k: t("member.home_kpi_stat_drain"),
        v: poolDrainTs ? tsNear(poolDrainTs) : "—",
        s: poolDrainTs ? t("member.home_kpi_stat_drain_sub", {dur: dur(poolDrainTs - now), more: poolDrainPrep ? t("member.home_kpi_stat_drain_more") : ""}) : poolDrainPrep ? prepEnd() : t("member.home_kpi_stat_no_q_plan"),
        tip: t("member.home_kpi_stat_drain_tip"),
      },
      {k: t("member.home_kpi_stat_vis_online"), v: `${hostsUp}<small> / ${allHosts.length}</small>`, s: totalGpus ? t("member.home_kpi_stat_vram_pct", {pct: vramPct ?? "—"}) : t("member.home_kpi_stat_no_gpu")},
    ]
    : [
      {k: t("member.home_kpi_stat_free_gpu"), v: totalGpus ? `${freeGpus}<small> / ${totalGpus}</small>` : "—", s: totalGpus ? t("member.home_kpi_stat_sched_online") : t("member.home_kpi_stat_no_gpu_cur")},
      {k: t("member.home_kpi_stat_tot_vram"), v: totalGpus ? `${vramPct ?? "—"}<small>%</small>` : "—", s: totalGpus ? `${mb2g(gUsed)} / ${mb2g(gTot)} GiB` : "—"},
      {k: t("member.home_kpi_stat_avg_util"), v: U.v != null ? U.big : "—", s: U.v != null ? t("member.home_kpi_stat_util_mean", {span: U.span || t("member.home_kpi_stat_util_lbl")}) : t("member.home_kpi_stat_no_sample")},
      {k: t("member.home_kpi_stat_online_hosts"), v: `${hostsUp}<small> / ${allHosts.length}</small>`, s: ch.colabEntries.length ? t("member.home_kpi_stat_extra_colab", {n: ch.colabEntries.length}) : t("member.home_kpi_stat_worker_cnt")},
    ];
  let body = kpiSumGrid(stats, usePoolCompute ? "k3" : "");
  if (usePoolCompute) {
    body += `<div class="kdrw-note sm mut">${esc(t("member.home_kpi_pool_note"))}</div>`;
  }
  let hasAnyGroup = false;
  if (poolViews.length) {
    hasAnyGroup = true;
    const pHtml = `<div class="kdrw-list">` + poolViews.map(({p, u}) => {
      const modeTag = p.exclusive ? `<span class="badge b-mute tag-sm">${esc(t("member.home_pool_excl"))}</span>` : `<span class="badge b-ok tag-sm">${esc(t("member.home_pool_open"))}</span>`;
      const busyTag = !u.totalGpus ? `<span class="badge b-mute tag-sm">${esc(t("member.home_kpi_badge_offline"))}</span>`
        : u.schedFreeGpus > 0 ? `<span class="badge b-ok tag-sm">${esc(t("member.home_kpi_badge_free"))}</span>`
        : `<span class="badge b-warn tag-sm">${esc(t("member.home_kpi_badge_full"))}</span>`;
      const right = selfView
        ? t("member.home_kpi_pool_ready_val", {n: `<b>${u.schedFreeGpus}</b>`, total: u.totalGpus})
        : t("member.home_kpi_pool_free_val", {free: `<b>${u.freeGpus}</b>`, total: u.totalGpus, sched: u.schedFreeGpus < u.freeGpus ? esc(t("member.home_kpi_pool_sched_paren", {n: u.schedFreeGpus})) : ""});
      const pa = byPool.get(p.id);
      const pShareGib = pa?.shareableCards > 0 && pa?.maxFreeVramMb != null && pa.maxFreeVramMb >= POOL_SHARE_MIN_MB ? Math.floor(pa.maxFreeVramMb / 1024) : 0;
      const pLead = !u.totalGpus ? t("member.home_kpi_no_online_gpu")
        : u.schedFreeGpus > 0 ? t("member.home_kpi_stat_max_contig", {n: u.maxFree})
        : [
          pa?.nextFreeTs ? t("member.home_kpi_next_free_short", {dur: dur(pa.nextFreeTs - now)}) : "",
          pShareGib > 0 ? t("member.home_kpi_share_short", {n: pa.shareableCards, gb: pShareGib}) : "",
        ].filter(Boolean).join(" · ") || t("member.home_kpi_full_now");
      const pJoint = poolJointEligible(p);
      const pJointTxt = pJoint > 0 ? t("admin.pool_q_joint_cnt", {n: pJoint}) : "";
      const pSub = selfView
        ? [pLead, u.hasStat ? t("member.home_kpi_my_used_cards", {n: gpuNum(u.myGpus)}) : "", t("member.home_kpi_pool_q_only", {q: u.poolQueued}), pJointTxt].filter(Boolean)
        : [t("member.home_kpi_pool_row_online", {online: p.online, total: p.total}), t("member.home_kpi_stat_max_contig", {n: u.maxFree}), t("member.home_kpi_pool_row_q", {q: u.poolQueued}), pJointTxt].filter(Boolean);
      const targetId = p.host_id || p.id;
      return `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><b>${esc(p.label || p.id)}</b>${busyTag}${modeTag}</span><span class="kdrw-val num">${right}</span></div>`
        + `<div class="kdrw-sub sm mut">${esc(pSub.join(" · "))}</div>`
        + `<div class="kdrw-acts">${copyIdCode(targetId)}<a class="btn mini-btn" href="#/pool">${esc(t("member.home_kpi_view_pool_btn"))}</a></div></div>`;
    }).join("") + `</div>`;
    body += dSec(t("member.home_kpi_sec_pools"), pHtml);
  }
  if (ch.sharedRows.length) {
    hasAnyGroup = true;
    const shHtml = `<div class="kdrw-list">` + ch.sharedRows.map(r => {
      const h = r.h;
      const qN = (h.status?.waiting || []).length;
      const busyTag = !h.worker_up ? `<span class="badge b-bad tag-sm">${esc(t("member.home_kpi_badge_offline"))}</span>`
        : !r.total ? `<span class="badge b-ok tag-sm">${esc(t("member.home_kpi_badge_online"))}</span>`
        : r.avail > 0 ? `<span class="badge b-ok tag-sm">${esc(t("member.home_kpi_badge_free"))}</span>`
        : `<span class="badge b-warn tag-sm">${esc(t("member.home_kpi_badge_full"))}</span>`;
      const vbar = r.total ? segBar([{w: r.vPct || 0, bg: (r.vPct || 0) >= 90 ? "var(--bad)" : "var(--ok)"}], {cls: "bar xs kdrw-bar"}) : "";
      const right = r.total ? t("member.home_kpi_pool_free_val", {free: `<b>${r.avail}</b>`, total: r.total, sched: ""}) : esc(h.worker_up ? t("member.home_kpi_cpu_only") : t("member.home_kpi_badge_offline"));
      const meta = [
        r.total ? t("member.home_kpi_vram_detail", {used: mb2g(r.vUsed), tot: mb2g(r.vTot), pct: r.vPct ?? 0}) : (h.worker_up ? t("member.home_kpi_online_no_gpu") : wkDownWord(h)),
        qN ? t("member.home_kpi_pool_row_q", {q: qN}) : t("member.home_kpi_no_queue"),
      ].filter(Boolean).join(" · ");
      return `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || hostShort(h))}</b>${busyTag}</span><span class="kdrw-val num">${right}</span></div>`
        + (vbar ? `<div class="kdrw-meter">${vbar}</div>` : "")
        + `<div class="kdrw-sub sm mut">${esc(meta)}</div>`
        + `<div class="kdrw-acts">${copyIdCode(h.id)}<button type="button" class="btn mini-btn" data-drw="${esc(DH.host(h.id))}">${esc(t("member.home_kpi_host_detail_btn"))}</button></div></div>`;
    }).join("") + `</div>`;
    body += dSec(t("member.home_kpi_sec_shared"), shHtml);
  }
  if (ch.colabEntries.length) {
    hasAnyGroup = true;
    const cbHtml = `<div class="kdrw-list">` + ch.colabEntries.map(({p, liveN, cap, queued}) => {
      const online = !!p.provider_online || liveN > 0;
      const dotBg = online ? "var(--ok)" : "var(--warn)";
      const roleTag = p.is_owner ? `<span class="badge b-mute tag-sm">${esc(t("member.home_kpi_colab_mine"))}</span>` : `<span class="badge b-acc tag-sm">${esc(t("member.home_kpi_colab_shared"))}</span>`;
      const stTag = liveN > 0 ? `<span class="badge b-ok tag-sm">${esc(t("member.home_kpi_colab_active_badge", {live: liveN, cap}))}</span>`
        : p.provider_online ? `<span class="badge b-ok tag-sm">${esc(t("member.home_kpi_colab_standby"))}</span>`
        : `<span class="badge b-warn tag-sm">${esc(t("member.home_kpi_colab_prov_off"))}</span>`;
      const right = typeof p.balance === "number" ? t("member.home_kpi_colab_cu_left", {cu: `<b>${g1(p.balance)}</b>`}) : `<span class="mut">${esc(t("member.home_cu_unsynced"))}</span>`;
      const metaParts = [
        t("member.home_colab_active_ratio", {live: liveN, cap}),
        queued ? t("member.home_kpi_pool_row_q", {q: queued}) : t("member.home_kpi_no_queue"),
        p.rate != null && p.rate > 0 && !p.sync_stale ? `${g1(p.rate)} CU/h` : "",
      ].filter(Boolean);
      const cbHref = p.is_owner ? "#/colab/mine" : "#/colab/shared";
      return `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${dotBg}"></span><b>${esc(p.label || p.pool_id)}</b>${stTag}${roleTag}</span><span class="kdrw-val num">${right}</span></div>`
        + `<div class="kdrw-sub sm mut">${esc(metaParts.join(" · "))}</div>`
        + `<div class="kdrw-acts">${copyIdCode(p.pool_id)}<a class="btn mini-btn" href="${cbHref}">${esc(t("member.home_kpi_colab_go_btn"))}</a></div></div>`;
    }).join("") + `</div>`;
    body += dSec(t("member.home_kpi_sec_colab"), cbHtml);
  }
  if (ch.otherRows.length) {
    hasAnyGroup = true;
    const otherHtml = `<div class="kdrw-list">` + ch.otherRows.map(r => {
      const h = r.h;
      const vbar = r.total ? segBar([{w: r.vPct || 0, bg: (r.vPct || 0) >= 90 ? "var(--bad)" : "var(--ok)"}], {cls: "bar xs kdrw-bar"}) : "";
      const right = r.total ? t("member.home_kpi_pool_free_val", {free: `<b>${r.avail}</b>`, total: r.total, sched: ""}) : esc(h.worker_up ? t("member.home_kpi_cpu_only") : t("member.home_kpi_badge_offline"));
      const meta = r.total
        ? t("member.home_kpi_other_meta", {used: mb2g(r.vUsed), tot: mb2g(r.vTot), pct: r.vPct ?? 0, tail: r.allMps ? t("member.home_kpi_other_mps") : r.u?.v != null ? t("member.home_kpi_other_util", {util: r.u.big}) : ""})
        : (h.worker_up ? t("member.home_kpi_online_no_gpu") : wkDownWord(h));
      return `<div class="kdrw-row">`
        + `<div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || hostShort(h))}</b></span><span class="kdrw-val num">${right}</span></div>`
        + (vbar ? `<div class="kdrw-meter">${vbar}</div>` : "")
        + `<div class="kdrw-sub sm mut">${esc(meta)}</div>`
        + `<div class="kdrw-acts">${copyIdCode(h.id)}<button type="button" class="btn mini-btn" data-drw="${esc(DH.host(h.id))}">${esc(t("member.home_kpi_host_detail_btn"))}</button></div></div>`;
    }).join("") + `</div>`;
    body += dSec(t("member.home_kpi_sec_other"), otherHtml);
  }
  if (!hasAnyGroup) {
    body += `<div class="empty">${esc(selfView ? t("member.home_kpi_comp_empty_self") : t("member.home_kpi_comp_empty_adm"))}</div>`;
  }
  const footBtns = [
    pools.length || ch.sharedList.length ? `<a class="btn mini-btn" href="#/pool">${esc(t("member.home_pool_more"))}</a>` : "",
    ch.colabEntries.length ? `<a class="btn mini-btn" href="#/colab">${esc(t("member.home_colab_more"))}</a>` : "",
    `<a class="btn pri mini-btn" href="#/hosts">${esc(t("member.home_kpi_hosts_page_btn"))}</a>`,
  ].filter(Boolean).join("");
  return dHead(`<span class="hico">${icon("zap")}</span>`, t("member.home_kpi_compute_title"), sub, "", helpTip("home_hosts"))
    + `<div class="db">${body}</div>`
    + `<div class="dft kdrw-ft"><span class="sm mut">${esc(t("member.home_kpi_copy_id_hint"))}</span><div class="kdrw-ft-acts">${footBtns}</div></div>`;
}

function kpiWorkDrawer(kd) {
  const {selfView, now, jobs, waits, blocked, waitTotal, waitOmitted, waitTruncUnknown,
    prepAll, last, mk, projWorkRows, extraWorkRows, canJumpTasks} = kd;
  const waitSub = [
    waitOmitted ? t("member.home_kpi_work_omitted", {n: waits.length}) : (waitTruncUnknown ? t("member.home_work_pool_trunc") : ""),
    blocked.length ? t("member.home_kpi_work_blocked_sub", {n: blocked.length}) : "",
  ].filter(Boolean).join(" · ");
  const stats = [
    {k: selfView ? t("member.home_kpi_stat_my_run") : t("member.home_kpi_stat_all_run"), v: `${jobs.length}<small>${esc(t("member.home_kpi_stat_cnt_unit"))}</small>`},
    {k: selfView ? t("member.home_kpi_stat_my_q") : t("member.home_kpi_stat_all_q"), v: `${waitTotal}<small>${esc(t("member.home_kpi_stat_cnt_unit"))}</small>`, s: waitSub},
    {k: t("member.home_kpi_stat_all_eta"), v: last ? ts(last.t1) : "—", s: last ? t("member.home_kpi_stat_rem", {dur: dur(last.t1 - now)}) : prepAll ? prepEnd() : t("member.home_kpi_stat_no_eta")},
  ];
  if (mk) stats.push({k: t("member.home_kpi_stat_next_mk"), v: esc(mk.label), s: t("member.home_kpi_mk_sub", {proj: projName(mk.p.id, {plain: true}), md: tsMD(mk.ts), dur: dur(mk.ts - now)})});
  const projRows = projWorkRows.map(({p, rn, wn, et, pr, pmk}) => {
    const etaTxt = pr ? prepEnd() : et > now ? t("member.home_kpi_row_eta", {ts: ts(et), dur: dur(et - now)}) : "";
    const mkTxt = pmk ? t("member.home_kpi_row_mk", {label: pmk.label, md: tsMD(pmk.ts), dur: dur(pmk.ts - now)}) : "";
    return `<div class="kdrw-row"><div class="kdrw-top"><a class="kdrw-nm" href="#/p/${encodeURIComponent(p.id)}"><span class="dot" style="background:${color(p.id)}"></span><b>${esc(p.title || p.id)}</b></a>`
      + `<span class="kdrw-val num">${rn ? `<b class="hc-run">${esc(t("member.home_run_sp", {n: rn}))}</b>` : ""}${rn && wn ? " · " : ""}${wn ? `<span class="hc-wait">${esc(t("member.home_wait_sp", {n: wn}))}</span>` : ""}${!rn && !wn ? `<span class="mut">${esc(t("member.home_tag_idle"))}</span>` : ""}</span></div>`
      + (etaTxt || mkTxt ? `<div class="kdrw-sub sm mut">${esc([etaTxt, mkTxt].filter(Boolean).join(" · "))}</div>` : "") + `</div>`;
  });
  for (const {k, rn, wn, lbl, bg} of extraWorkRows) {
    const dotBg = bg || (k.startsWith("__") ? "var(--faint)" : color(k));
    projRows.push(`<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><span class="dot" style="background:${dotBg}"></span><b>${esc(lbl)}</b></span>`
      + `<span class="kdrw-val num">${rn ? `<b>${esc(t("member.home_run_sp", {n: rn}))}</b>` : ""}${rn && wn ? " · " : ""}${wn ? esc(t("member.home_wait_sp", {n: wn})) : ""}</span></div></div>`);
  }
  const omitNote = waitOmitted > 0 && selfView
    ? `<div class="sm mut" style="padding:6px 4px 2px">${t("member.home_kpi_work_omit_note", {n: waitOmitted, link: `<a href="#/pool">${esc(t("member.home_pool_lbl"))}</a>`})}</div>` : "";
  const projListBody = projRows.length
    ? `<div class="kdrw-list">${projRows.join("")}</div>${omitNote}`
    : (omitNote || `<div class="empty">${esc(t("member.home_kpi_work_empty"))}</div>`);
  let body = kpiSumGrid(stats) + dSec(selfView ? t("member.home_kpi_sec_my_projs") : t("member.home_kpi_sec_all_projs"), projListBody);
  if (blocked.length) {
    const blkRows = blocked.map(b => `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><b>${esc(b.project || t("member.home_kpi_queue_fallback"))}</b> <span class="sm mut">${esc((b.queue || "").replace(/^jobs\//, ""))}</span></span>`
      + (b.h ? `<span class="sm mut nw">${esc(hostShort(b.h))}</span>` : "") + `</div><div class="kdrw-sub sm" style="color:var(--warn)">${esc(b.why || t("member.home_kpi_blocked_fallback"))}</div></div>`).join("");
    body += dSec(t("member.home_kpi_sec_blocked"), `<div class="kdrw-list">${blkRows}</div>`, `<span class="badge b-warn tag-sm">${blocked.length}</span>`);
  }
  const title = selfView ? t("member.home_kpi_my_work_title") : t("member.home_kpi_work_title");
  const foot = canJumpTasks
    ? `<div class="dft kdrw-ft"><span class="sm mut">${esc(t("member.home_kpi_work_ft_hint"))}</span><div class="kdrw-ft-acts"><button type="button" class="btn pri mini-btn" data-hjump="hmod-tasks">${esc(t("member.home_kpi_jump_tasks"))}</button></div></div>`
    : `<div class="dft kdrw-ft"><span class="sm mut">${esc(t("member.home_kpi_work_ft_empty"))}</span></div>`;
  return dHead(`<span class="hico">${icon("list")}</span>`, title, t("member.home_kpi_work_sub", {run: jobs.length, q: waitTotal}), "", helpTip("sched"))
    + `<div class="db">${body}</div>` + foot;
}

function kpiLeaseDrawer(kd) {
  const {hosts, rows, soonN, autoN} = kd.leaseSummary;
  const stats = [
    {k: t("member.home_kpi_stat_leased"), v: `${hosts.length}<small>${esc(t("member.home_kpi_stat_hosts_unit"))}</small>`},
    {k: t("member.home_kpi_stat_soon_24h"), v: `${soonN}<small>${esc(t("member.home_kpi_stat_hosts_unit"))}</small>`, style: soonN ? "color:var(--warn)" : ""},
    {k: t("member.home_kpi_stat_auto_renew"), v: `${autoN}<small>${esc(t("member.home_kpi_stat_hosts_unit"))}</small>`},
  ];
  const body = kpiSumGrid(stats) + dSec(t("member.home_kpi_sec_leases"), kpiLeaseListHtml(rows));
  const canScm = typeof hasScmTab === "function" ? hasScmTab() : !!D.fleet;
  const footBtn = canScm ? `<a class="btn pri mini-btn" href="#/hosts/scm">${esc(t("member.home_kpi_go_scm_btn"))}</a>` : `<a class="btn pri mini-btn" href="#/hosts">${esc(t("member.home_kpi_go_hosts_btn"))}</a>`;
  return dHead(`<span class="hico">${icon("clock")}</span>`, t("member.home_kpi_lease_title"), hosts.length ? t("member.home_kpi_lease_sub_cnt", {n: hosts.length}) : t("member.home_kpi_lease_sub_none"), "", helpTip("scm_renew"))
    + `<div class="db">${body}</div>`
    + `<div class="dft kdrw-ft"><span class="sm mut">${esc(t("member.home_kpi_lease_ft_hint"))}</span><div class="kdrw-ft-acts">${footBtn}</div></div>`;
}

function kpiQuotaDrawer(kd) {
  const {pools, poolViews, leaseSummary, quotaSummary} = kd;
  const {hasAnyStat, missingStatCount, myGpusSum, deservedAllSum, poolTotalGpus} = quotaSummary;
  let body = "";
  if (pools.length) {
    body += kpiSumGrid([
      {k: t("member.home_kpi_stat_my_used"), v: hasAnyStat ? `${gpuNum(myGpusSum)}<small>${esc(t("member.home_kpi_stat_share_unit"))}</small>` : "—", s: hasAnyStat && missingStatCount > 0 ? t("member.home_kpi_stat_more_refresh", {n: missingStatCount}) : ""},
      {k: t("member.home_kpi_stat_floor_sum"), v: hasAnyStat ? `${esc(t("member.home_kpi_stat_approx", {n: gpuNum(deservedAllSum)}))}<small>${esc(t("member.home_kpi_stat_share_unit"))}</small>` : "—", s: !hasAnyStat ? t("member.home_kpi_quota_tip_wait") : ""},
      {k: t("member.home_kpi_stat_burst_cap"), v: `${poolTotalGpus}<small>${esc(t("member.home_kpi_stat_share_unit"))}</small>`, s: t("member.home_kpi_stat_burst_note")},
    ]);
    const rows = poolViews.map(({p, u, showAct}) => {
      const wTag = u.hasStat && Math.abs(u.myWeight - 1) > 1e-6 ? `<span class="badge b-ok tag-sm num">×${wtxt(u.myWeight)}</span>` : "";
      const cTag = u.contended ? `<span class="badge b-warn tag-sm">${esc(t("member.home_kpi_tag_contended"))}</span>` : `<span class="badge b-mute tag-sm">${esc(t("member.home_kpi_tag_burst"))}</span>`;
      const lines = u.hasStat
        ? t("member.home_kpi_quota_row_stat", {used: gpuNum(u.myGpus), q: u.myQueued, floor: gpuNum(u.deservedAll), act: showAct ? t("member.home_kpi_quota_row_act", {n: gpuNum(u.deservedActive)}) : "", total: u.totalGpus})
        : t("member.home_kpi_quota_row_wait", {total: u.totalGpus});
      return `<div class="kdrw-row"><div class="kdrw-top"><span class="kdrw-nm"><b>${esc(p.label || p.id)}</b>${wTag}${cTag}</span><span class="kdrw-val num">${t("member.home_kpi_quota_row_ready", {n: `<b>${u.schedFreeGpus}</b>`})}</span></div>`
        + `<div class="kdrw-sub sm mut">${esc(lines)}</div></div>`;
    }).join("");
    body += dSec(t("member.home_kpi_sec_pool_quota"), `<div class="kdrw-list">${rows}</div>`);
  }
  if (leaseSummary.rows.length) {
    body += dSec(t("member.home_kpi_sec_self_leases"), kpiLeaseListHtml(leaseSummary.rows));
  }
  if (!body) body = `<div class="card"><div class="empty">${esc(t("member.home_kpi_quota_empty"))}</div></div>`;
  const title = pools.length ? (leaseSummary.rows.length ? t("member.home_kpi_quota_lease_title") : t("member.home_kpi_quota_title")) : t("member.home_kpi_lease_title");
  const sub = pools.length ? t("member.home_kpi_quota_sub_pools", {pools: pools.length, leases: leaseSummary.rows.length ? t("member.home_kpi_quota_sub_leases", {n: leaseSummary.rows.length}) : ""}) : t("member.home_kpi_quota_sub_self_only", {n: leaseSummary.rows.length});
  const footBtns = [
    pools.length ? `<a class="btn pri mini-btn" href="#/pool">${esc(t("member.home_kpi_go_pool_btn"))}</a>` : `<a class="btn pri mini-btn" href="#/hosts">${esc(t("member.home_kpi_go_hosts_btn"))}</a>`,
    leaseSummary.rows.length && D.fleet?.scope === "self" ? `<a class="btn mini-btn" href="#/hosts/scm">${esc(t("member.home_kpi_go_my_srvs_btn"))}</a>` : "",
  ].filter(Boolean).join("");
  return dHead(`<span class="hico">${icon("sliders")}</span>`, title, sub, "", helpTip(pools.length ? "pool_weight" : "ext_lease"))
    + `<div class="db">${body}</div>`
    + `<div class="dft kdrw-ft"><span class="sm mut">${esc(pools.length ? t("member.home_kpi_quota_ft_pool") : t("member.home_kpi_lease_ft_hint"))}</span><div class="kdrw-ft-acts">${footBtns}</div></div>`;
}

function kpiAlertsDrawer(kd) {
  const {selfView, now, allHosts, hostsUp, alerts} = kd;
  const downN = allHosts.length - hostsUp;
  const stats = [
    {k: selfView ? t("member.home_kpi_my_alerts_title") : t("member.home_kpi_stat_cur_alerts"), v: `${alerts.na}<small>${esc(t("member.home_cnt_item_sm"))}</small>`, style: `color:${alerts.na ? "var(--bad)" : "var(--ok)"}`},
    {k: t("member.home_kpi_stat_worker_up"), v: `${hostsUp}<small> / ${allHosts.length}</small>`, style: downN ? "color:var(--warn)" : ""},
  ];
  let body = kpiSumGrid(stats);
  if (alerts.na) {
    const alRows = alerts.items.map(it => `<div class="kdrw-row kdrw-al${it.hasAct ? " al-has-act" : ""}">${it.html}</div>`).join("");
    const errRow = ACK_NW_ERR ? `<div class="rn-err al-ack-err" role="alert">${esc(ACK_NW_ERR)}</div>` : "";
    body += dSec(t("member.home_kpi_sec_all_alerts"), `<div class="kdrw-list">${alRows}</div>${errRow}`, `<span class="badge b-bad tag-sm">${alerts.na}</span>`);
  } else if (ACK_NW_ERR) {
    body += `<div class="rn-err al-ack-err" role="alert">${esc(ACK_NW_ERR)}</div>`;
  }
  const hostRowsHtml = !allHosts.length
    ? `<div class="empty">${esc(selfView ? t("member.home_kpi_alerts_empty_self") : t("member.home_kpi_alerts_empty_adm"))}</div>`
    : `<div class="kdrw-list">` + allHosts.map(h => {
      const allRunN = jobsOf(h).length;
      const rN = selfView ? jobsOf(h).filter(j => !isOtherJob(j)).length : allRunN;
      const rawW = (h.status?.waiting || []).filter(w => isWaitTask(w) && !(h.pool_id && w.shared));
      const wN = selfView ? rawW.filter(w => !isOtherJob(w)).length : rawW.length;
      const st = hostState(h, now);
      const rightTxt = rN || wN ? t("member.home_kpi_run_wait_slash", {r: rN, w: wN})
        : !h.worker_up ? wkDownWord(h)
        : (selfView && (allRunN > 0 || st.code !== "idle")) ? t("member.home_kpi_self_no_tasks")
        : t("member.home_tag_idle");
      return `<div class="kdrw-row link" tabindex="0" role="button" data-drw="${esc(DH.host(h.id))}">`
        + `<div class="kdrw-top"><span class="kdrw-nm"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || hostShort(h))}</b>${hostStateBadge(h, now)}</span>`
        + `<span class="sm mut num">${esc(rightTxt)}</span></div></div>`;
    }).join("") + `</div>`;
  body += dSec(alerts.na ? t("member.home_kpi_sec_host_snap") : t("member.home_kpi_sec_worker_state"), hostRowsHtml);
  const footBtns = [
    (!selfView && D.fleet) || alerts.fal.length ? `<a class="btn mini-btn" href="#/hosts/scm">${esc(t("member.home_kpi_go_lbl_btn", {label: alerts.fLbl}))}</a>` : "",
    `<a class="btn pri mini-btn" href="#/hosts">${esc(t("member.home_kpi_go_hosts_btn"))}</a>`,
  ].filter(Boolean).join("");
  return dHead(`<span class="hico">${icon("bell")}</span>`, selfView ? t("member.home_kpi_my_alerts_title") : t("member.home_kpi_alerts_title"), alerts.na ? t("member.home_kpi_alerts_sub_cnt", {n: alerts.na}) : t("member.home_kpi_alerts_sub_ok"))
    + `<div class="db">${body}</div>`
    + `<div class="dft kdrw-ft"><span class="sm mut">${esc(t("member.home_kpi_alerts_ft_hint"))}</span><div class="kdrw-ft-acts">${footBtns}</div></div>`;
}

function homeKpiDrawer(id, kd = homeKpiData()) {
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
  return `<div class="home-rpt-note" id="home-report-notice" role="status">${icon("flag")}<span class="hrn-txt">${t("member.home_rpt_pending", {n: `<b>${pending}</b>`})}</span><a class="hrn-go" href="#/log?view=report&pending=1">${esc(t("member.home_rpt_go"))}</a></div>`;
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
function personalHostPrompt(M = (typeof ACC !== "undefined" && ACC.me) || ME) {
  const urls = guideBoardUrls(null, {me: M});
  return aiOnboardPrompt(urls.primary, M?.entry, {
    kind: "host",
    scene: "personal",
    hasCa: urls.hasCa,
    lanUrl: urls.lanUrl,
    publicUrl: urls.pubUrl,
  });
}
function personalHostHintBanner(scene = "home", {checkOnboard = false} = {}) {
  if (!LIVE || !ME || ME.admin || !canAddHost()) return "";
  if (hasOwnPersonalHost() || personalHostHintDismissed()) return "";
  if (checkOnboard && showHomeOnboard()) return "";
  const M = (typeof ACC !== "undefined" && ACC.me) || ME;
  const prompt = personalHostPrompt(M);
  return `<div class="push-rec-bar personal-host-hint" role="status" data-personal-host-hint="${esc(scene)}">`
    + `<div class="push-rec-body">`
    + `<span class="push-rec-title">${esc(t("member.home_phint_title"))}</span>`
    + `<span class="push-rec-reason">${esc(t("member.home_phint_reason"))}</span>`
    + ` <a class="lnk nw" href="#/ext/new" data-drw="#/ext/new">${esc(t("member.home_phint_add"))}</a>`
    + `</div>`
    + `<div class="push-rec-acts">`
    + `<button type="button" class="btn pri mini-btn" data-copy="${esc(prompt)}" data-personal-hint-copy="${esc(scene)}">${esc(t("member.home_phint_copy_ai"))}</button>`
    + `<button type="button" class="btn mini-btn" data-personal-hint-dismiss="${esc(scene)}">${esc(t("member.home_phint_dismiss"))}</button>`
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
  const validToks = activeCliTokens(M);
  const tokOk = validToks.length > 0;
  const projN = M.admin ? (D.projects || []).length : Math.max((D.projects || []).length, Array.isArray(M.own) ? M.own.length : 0);
  const projOk = projN > 0;
  const doneN = [pushOk, tokOk, projOk].filter(Boolean).length;
  if (doneN === 3) return {...hidden, pushOk, tokOk, projOk, validTokN: validToks.length, projN, doneN};
  const scene = pushOk ? "home_onboard_done" : "home_onboard_push";
  const ttlMs = pushOk ? 0 : HOME_CHECKLIST_TTL_MS;
  const dismissLabel = pushOk ? t("member.home_ck_dismiss_done") : t("member.home_ck_dismiss_today");
  return {
    show: !pushRecommendDismissed(scene, ttlMs),
    pushOk, tokOk, projOk,
    validTokN: validToks.length, projN, doneN,
    scene, ttlMs, dismissLabel,
    pushTarget: pushTargetText(M?.push),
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
      title: t("member.home_ck_push_title"),
      badge: !st.pushOk ? `<span class="badge b-bad ob-ck-req">${esc(t("member.home_ck_req_badge"))}</span>` : "",
      desc: esc(st.pushOk
        ? t("member.home_ck_push_ok", {target: st.pushTarget || t("member.home_ck_push_fallback")})
        : t("member.home_ck_push_desc")),
      act: st.pushOk ? "" : `<a class="btn pri mini-btn nw" href="#/me/push">${esc(t("member.home_ck_push_go"))}</a>`,
    },
    {
      ok: st.tokOk,
      pri: false,
      title: t("member.home_ck_tok_title"),
      badge: "",
      desc: esc(st.tokOk
        ? t("member.home_ck_tok_ok", {n: st.validTokN})
        : t("member.home_ck_tok_desc")),
      act: st.tokOk ? "" : `<a class="btn mini-btn nw" href="#/me/tokens">${esc(t("member.home_ck_tok_go"))}</a>`,
    },
    {
      ok: st.projOk,
      pri: false,
      title: t("member.home_ck_proj_title"),
      badge: "",
      desc: esc(st.projOk
        ? t("member.home_ck_proj_ok", {n: st.projN})
        : (canNewProject() ? t("member.home_ck_proj_desc_can") : t("member.home_ck_proj_desc_ro"))),
      act: st.projOk ? "" : (canNewProject() ? `<button type="button" class="btn mini-btn nw" data-drw="#/project/new">${esc(t("member.home_ck_proj_go"))}</button>` : `<span class="sm mut nw">${esc(t("member.home_ck_proj_ro"))}</span>`),
    },
  ];
  const M = (typeof ACC !== "undefined" && ACC.me) || ME;
  if (M && !M.admin && canAddHost()) {
    const hostOk = hasOwnPersonalHost();
    rows.push({
      ok: hostOk,
      pri: false,
      opt: true,
      title: t("member.home_ck_host_title"),
      badge: `<span class="badge b-mute ob-ck-opt">${esc(t("member.home_ck_opt_badge"))}</span>`,
      desc: esc(hostOk ? t("member.home_ck_host_ok") : t("member.home_phint_reason")),
      act: hostOk ? "" : `<button type="button" class="btn mini-btn nw" data-copy="${esc(personalHostPrompt(M))}" data-personal-hint-copy="checklist">${esc(t("member.home_phint_copy_ai"))}</button>`
        + `<button type="button" class="btn mini-btn nw" data-drw="#/ext/new">${esc(t("member.home_phint_add"))}</button>`,
    });
  }
  const rowsHtml = rows.map(r => `<div class="ob-ck-row${r.ok ? " done" : ""}${r.pri ? " is-pri" : ""}${r.opt ? " is-opt" : ""}">`
    + `<span class="ob-ck-ico" aria-hidden="true">${r.ok ? "✓" : ""}</span>`
    + `<div class="ob-ck-body"><div class="ob-ck-title"><b>${esc(r.title)}</b>${r.badge}</div><div class="ob-ck-desc sm">${r.desc}</div></div>`
    + (r.act ? `<div class="ob-ck-act">${r.act}</div>` : "")
    + `</div>`).join("");
  const ttlAttr = st.ttlMs > 0 ? ` data-push-rec-ttl="${st.ttlMs}"` : "";
  return `<section class="card ob-ck${st.pushOk ? " all-push" : ""}" role="region" aria-label="${esc(t("member.home_ck_title"))}" data-push-rec="${esc(st.scene)}" data-home-checklist>`
    + `<div class="ob-ck-hd">`
    + `<b class="ob-ck-t">${esc(t("member.home_ck_title"))}</b>`
    + `<span class="ob-ck-cnt num sm">${st.doneN} / 3</span>`
    + `<div class="ob-ck-bar" role="progressbar" aria-valuenow="${st.doneN}" aria-valuemin="0" aria-valuemax="3" aria-label="${esc(t("member.home_ck_progress_aria", {done: st.doneN}))}"><span class="ob-ck-fill" style="width:${pctDone}%"></span></div>`
    + `<button type="button" class="ob-ck-dismiss" data-push-rec-dismiss="${esc(st.scene)}"${ttlAttr}>${esc(st.dismissLabel)}</button>`
    + `</div>`
    + `<div class="ob-ck-list">${rowsHtml}</div>`
    + `</section>`;
}

function home(opts = {}, getKpi = null) {
  const {show: showOb, noHost, poolAllReturned, colabPoolN, colabInvN, hasColabCompute} = homeOnboardState();
  const fleetSrvs = D.fleet?.servers || [], fleetN = fleetSrvs.length;
  const optOutN = fleetSrvs.filter(s => s.manage?.opt_out).length;
  const intro = showOb ? homeOnboardCard({noHost, poolAllReturned, colabPoolN, colabInvN, hasColabCompute, fleetN, optOutN}) : "";
  const kd = getKpi ? getKpi() : homeKpiData();
  const {allJobs, allw, waitMeta, alerts} = kd;
  let alertsHtml = "";
  if (alerts.na) {
    const rows = alerts.items.map((x, i) => `<div class="al-it${x.hasAct ? " al-has-act" : ""}${i >= 5 ? " al-more" : i >= 3 ? " al-dsk" : ""}">${x.html}</div>`).join("");
    let toggle = "";
    if (alerts.items.length > 3) {
      const mobOnly = alerts.items.length <= 5 ? " mob-only" : "";
      const lbl = AL_EXP ? esc(t("member.home_al_collapse"))
        : alerts.items.length > 5 ? `<span class="dsk">${esc(t("member.home_al_expand", {n: alerts.items.length - 5}))}</span><span class="mob">${esc(t("member.home_al_expand", {n: alerts.items.length - 3}))}</span>`
        : esc(t("member.home_al_expand", {n: alerts.items.length - 3}));
      toggle = `<div class="al-tgl${mobOnly}"><button class="lnk sm" type="button" data-alexp aria-expanded="${AL_EXP}">${lbl}</button></div>`;
    }
    alertsHtml = `<div class="alerts${AL_EXP ? " al-open" : ""}" id="home-alerts">${rows}${toggle}</div>`;
  }
  const fleetOnly = (kd.selfView && D.fleet?.scope !== "self" ? [] : (D.fleet?.servers || [])).filter(x => !hostForSrv(x)?.platform_fault);
  const ackErrHtml = ACK_NW_ERR ? `<div class="rn-err al-ack-err" role="alert">${esc(ACK_NW_ERR)}</div>` : "";
  const baseSafetyHtml = alertsHtml + ackErrHtml + platformFaultNotes([...D.hosts, ...fleetOnly]) + homeReportNotice(kd.selfView);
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
      ...(D.ephemeral_ended || []).flatMap(e => (e.done || []).map(r => ({...r, h: e, hostText: t("member.home_rec_eph_host", {spec: ephemeralSpec(e), state: t(e.releasing ? "member.home_eph_releasing" : "member.home_eph_closed")})})))]
      .sort((a, b) => b.t1 - a.t1).slice(0, 10);
    const ovr = D.hosts.flatMap(h => (h.status?.overrides || []).map(o => ({...o, h})))       // 项目级的（global）每台都有一份，只列一次
      .filter((o, i, a) => !o.global || a.findIndex(x => x.global && x.kind === o.kind && x.target === o.target) === i);
    return recCard("home", [
      {id: "done", name: t("member.home_rec_done_tab"), note: d.length ? `${ts(d[0].t1)} ${esc(d[0].name || "")}` : esc(t("member.home_rec_none")), body: () => doneTable(d, true)},
      {id: "events", name: t("member.home_rec_events_tab"), note: typeof recNote === "function" ? recNote({}, 20) : "", body: () => typeof recSlice === "function" ? recSlice({}, 20) : `<div class="empty">${esc(t("common.loading"))}</div>`},
      {id: "ovr", name: t("member.home_rec_ovr_tab"), note: ovr.length ? esc(t("member.home_rec_ovr_cnt", {n: ovr.length})) : esc(t("member.home_rec_none")), body: () => typeof ovrTable === "function" ? ovrTable(ovr, true) : `<div class="empty">${esc(t("common.loading"))}</div>`}]);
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
  const checklistHtml = !showOb ? homeChecklistCard() : "";
  const personalHintHtml = !showOb && !checklistHtml ? personalHostHintBanner("home", {checkOnboard: true}) : "";
  const topSlotHtml = safetyHtml + personalHintHtml;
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
    s += `<div class="card home-all-hidden"><div class="empty">${esc(t("member.home_all_hidden"))}<div class="row wrap" style="justify-content:center;gap:8px;margin-top:8px"><button type="button" class="btn pri mini-btn" data-drw="${esc(DH.homeCustom())}">${esc(t("member.home_custom_btn"))}</button><button type="button" class="btn mini-btn" data-hact="reset-prefs">${esc(t("member.home_reset_prefs"))}</button></div></div></div>`;
  }
  return s;
}

// 看板服务异常提醒唯一判定（#790）：svcCard 与 svc 被隐藏时自动露出的提醒条共用同一口径
function svcAlertState(V = D.hostcheck, now = D.generated) {
  if (!V || !V.t) return null;
  const warns = Object.values(V.warn || {}).filter(Boolean);
  const errs = Object.entries(V.err || {}).map(([k, e]) => ({k, e, msg: t("member.home_svc_read_err", {what: k === "win" ? " Windows" : " WSL", err: e})}));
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
    ...(st.old ? [esc(t("member.home_svc_stale", {ts: tsNear(V.t)}))] : []),
  ];
  return `<div class="alerts svc-hidden-bar" id="home-svc-alert" role="alert"><div class="al-it svc-hb-row"><span class="svc-hb-msg">${t("member.home_svc_alert_bar", {title: `<b>${esc(t("member.home_svc_alert_title"))}</b>`, parts: parts.join("；")})}</span><button type="button" class="btn mini-btn" data-hact="svc-show">${esc(t("member.home_svc_show_btn"))}</button></div></div>`;
}
// 总览页轻量自定义抽屉（#/home/custom，#790、#1121）：模块显隐、排序与内嵌子选项（tasks 时间线/列表开关、hosts 紧凑/卡片切换）、关注置顶管理与恢复本端默认
function homeCustomDrawer() {
  const vp = homeViewportKind();
  const prefs = homePrefs(vp), hid = new Set(prefs.hidden);
  const isDef = isDefaultHomePrefs(prefs, vp);
  const pins = homePins();
  const lockedRow = `<div class="hcust-lock">${icon("lock")}<div class="hcust-info"><b>${esc(t("member.home_cust_locked_title"))}</b><span class="sm mut">${esc(t("member.home_cust_locked_desc"))}</span></div></div>`;
  const visMods = homeCustModIds(prefs.order);
  const n = visMods.length;
  const showHostModeSub = isAdminView() || (D.hosts || []).length > 0;
  const modRows = visMods.map((id, i) => {
    const m = HOME_MOD_META[id], mName = t(m.nameKey), on = !hid.has(id), hasData = homeModHasData(id);
    const note = !hasData ? `<span class="badge b-mute tag-sm">${esc(t("member.home_cust_no_data"))}</span>`
      : m.noteKey ? `<span class="sm mut hcust-note">${esc(t(m.noteKey))}</span>` : "";
    let subHtml = "";
    if (id === "tasks" && on) {
      subHtml = `<div class="hcust-sub" role="group" aria-label="${esc(t("member.home_cust_tasks_aria"))}">`
        + `<label class="hcust-sub-sw"><span>${esc(t("member.home_cust_tl_lbl"))}</span><span class="sw sw-sm"><input type="checkbox" data-hcm="tl" ${prefs.tlOpen ? "checked" : ""} aria-label="${esc(t("member.home_cust_tl_aria"))}"><i></i></span></label>`
        + `<label class="hcust-sub-sw"><span>${esc(t("member.home_cust_list_lbl"))}</span><span class="sw sw-sm"><input type="checkbox" data-hcm="task-list" ${prefs.taskListOpen ? "checked" : ""} aria-label="${esc(t("member.home_cust_list_aria"))}"><i></i></span></label>`
        + `</div>`;
    } else if (id === "hosts" && on && showHostModeSub) {
      subHtml = `<div class="hcust-sub hcust-sub-seg"><span class="sm mut">${esc(t("member.home_cust_host_mode_lbl"))}</span>`
        + `<div class="seg" role="group" aria-label="${esc(t("member.home_cust_host_mode_aria"))}"><button type="button" data-hcm="host-mode" data-v="compact" class="${prefs.hostMode === "compact" ? "on" : ""}" aria-pressed="${prefs.hostMode === "compact"}">${esc(t("member.home_mode_compact"))}</button><button type="button" data-hcm="host-mode" data-v="card" class="${prefs.hostMode === "card" ? "on" : ""}" aria-pressed="${prefs.hostMode === "card"}">${esc(t("member.home_mode_card"))}</button></div>`
        + `</div>`;
    }
    return `<div class="hcust-row${on ? "" : " off"}" data-hmod-row="${id}" data-hvp="${vp}" data-mk="hcm:${id}">`
      + `<div class="hcust-row-hd">`
      + `<span class="gp-hd hcust-hd" data-hsort ${tip(t("member.home_cust_drag_tip"))} aria-hidden="true">⋮⋮</span>`
      + `<div class="hcust-info"><div class="hcust-nm"><b>${esc(mName)}</b>${note}</div><span class="sm mut">${esc(t(m.descKey))}</span></div>`
      + `<span class="hcust-ud"><button type="button" class="ib" data-hcm="up" data-id="${id}" ${i === 0 ? "disabled" : ""} aria-label="${esc(t("member.home_cust_up_aria", {name: mName}))}" ${tip(t("member.home_cust_up_tip"))}>↑</button>`
      + `<button type="button" class="ib" data-hcm="down" data-id="${id}" ${i === n - 1 ? "disabled" : ""} aria-label="${esc(t("member.home_cust_down_aria", {name: mName}))}" ${tip(t("member.home_cust_down_tip"))}>↓</button></span>`
      + `<label class="sw" ${tip(t(on ? "member.home_cust_hide_tip" : "member.home_cust_show_tip"))}><input type="checkbox" data-hcm="vis" data-id="${id}" ${on ? "checked" : ""} aria-label="${esc(t("member.home_cust_vis_aria", {name: mName}))}"><i></i></label>`
      + `</div>${subHtml}</div>`;
  }).join("");
  const visProjById = new Map((D.projects || []).map(p => [p.id, p]));
  const visHostById = new Map((D.hosts || []).map(h => [h.id, h]));
  const pinChips = [
    ...pins.projects.filter(id => visProjById.has(id)).map(id => {
      const p = visProjById.get(id);
      return `<span class="hcust-chip" data-mk="pin:p:${esc(id)}">${icon("starf")}<span>${esc(t("member.home_cust_pin_proj", {name: p.title || id}))}</span><button type="button" class="hcust-x" data-hcm="unpin" data-kind="project" data-id="${esc(id)}" aria-label="${esc(t("member.home_cust_unpin_proj", {name: p.title || id}))}">${icon("x")}</button></span>`;
    }),
    ...pins.hosts.filter(id => visHostById.has(id)).map(id => {
      const h = visHostById.get(id);
      return `<span class="hcust-chip" data-mk="pin:h:${esc(id)}">${icon("starf")}<span>${esc(t("member.home_cust_pin_host", {name: h.label || id}))}</span><button type="button" class="hcust-x" data-hcm="unpin" data-kind="host" data-id="${esc(id)}" aria-label="${esc(t("member.home_cust_unpin_host", {name: h.label || id}))}">${icon("x")}</button></span>`;
    }),
  ];
  const pinsSection = pinChips.length ? dSec(t("member.home_cust_sec_pins"),
    `<div class="hcust-chips">${pinChips.join("")}</div>`,
    `<button type="button" class="lnk sm" data-hcm="clear-pins">${esc(t("member.home_cust_clear_pins"))}</button>`) : "";
  return dHead(`<span class="hico hcust-ico">${icon("sliders")}</span>`, t("member.home_custom_btn"), "")
    + `<div class="db hcust-body">`
    + dSec(t("member.home_cust_sec_mods"), `${lockedRow}<div class="hcust-list" data-hvp="${vp}">${modRows}</div>`, `${helpTip("home_custom")}<span class="sm mut">${esc(t("member.home_cust_drag_hint"))}</span>`)
    + pinsSection
    + `</div>`
    + `<div class="dft hcust-ft"><span class="sm mut">${esc(t("member.home_cust_saved_hint"))}</span><div class="hcust-ft-acts">`
    + `<button type="button" class="btn mini-btn" data-hcm="reset" ${isDef ? "disabled" : ""}>${esc(t("member.home_reset_prefs"))}</button>`
    + `<button type="button" class="btn pri mini-btn" data-dclose>${esc(t("member.home_cust_done"))}</button></div></div>`;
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
  if (!V.t) return `<div class="card"><div class="chd"><b>${esc(t("member.home_svc_title"))}</b><span class="sm mut">${esc(t("member.home_svc_not_checked"))}</span></div></div>`;
  const u = V.updates || {}, ul = u.list, sec = (ul || []).filter(x => x.sec).length, au = V.au, tn = V.tunnel || {}, wm = V.win_mem || {}, sm = V.wsl_mem || {};
  const src = t(u.src === "task" ? "member.home_svc_src_task" : "member.home_svc_src_offline");
  const pause = V.pause_until && V.pause_until > now ? V.pause_until : null;
  const tnMap = {active: t("member.home_svc_tn_active"), down: t("member.home_svc_tn_down"), none: t("member.home_svc_tn_none"), unknown: "—"};
  const tiles = [
    tile(esc(t("member.home_svc_tile_uptime")), V.boot ? dur(now - V.boot) : "—", V.boot ? esc(t("member.home_since_ts", {ts: ts(V.boot)})) : "", ["uptime"], t("member.home_svc_uptime_tip", {d: L.uptime_d})),
    tile(esc(t("member.home_svc_tile_reboot")), esc(V.reboot_risk ? t("member.home_svc_reboot_risk") : V.reboot ? t("member.home_svc_reboot_yes") : V.boot ? t("member.home_svc_reboot_no") : "—"), esc(V.reboot ? t("member.home_svc_reboot_waited", {dur: dur(now - V.reboot)}) : V.reboot_risk ? t("member.home_svc_reboot_auto") : t("member.home_svc_reboot_none")), ["reboot", "reboot_risk"], t("member.home_svc_reboot_tip", {dur: dur(L.reboot_s)})),
    tile(esc(t("member.home_svc_tile_updates")), ul == null ? "—" : ul.length ? t("member.home_svc_updates_cnt", {n: ul.length, open: "<small>", close: "</small>"}) : esc(t("member.home_rec_none")), esc(u.err && ul == null ? t("member.home_svc_no_read") : ul && ul.length ? (sec ? t("member.home_svc_sec_updates", {n: sec}) : t("member.home_svc_no_sec_updates")) : u.at ? `${src} ${tsNear(u.at)}` : ""),
      ["updates"], [t("member.home_svc_updates_tip_head", {src, at: u.at ? ` ${ts(u.at)}` : "", sec: dur(L.sec_s), any: dur(L.any_s)}), ...(ul || []).map(x => `${x.sec ? t("member.home_svc_sec_prefix") : ""}${x.title}${x.since ? t("member.home_svc_hung_paren", {dur: dur(now - x.since)}) : ""}`),
        u.err ? t("member.home_svc_upd_err_line", {err: u.err}) : ""].filter(Boolean).join("\n")),
    tile(esc(t("member.home_svc_tile_au")), esc(au ? (au.manual ? t("member.home_svc_au_manual") : t("member.home_svc_au_auto")) : "—"), pause ? esc(t("member.home_svc_pause_until", {md: tsMD(pause)})) : au ? esc(au.text) : "", ["pause", "pause_expired"],
      [au ? (au.manual ? au.text : t("member.home_svc_au_auto_tip", {text: au.text})) : "", pause ? t("member.home_svc_pause_tip", {ts: ts(pause), dur: dur(L.pause_s)}) : ""].filter(Boolean).join("\n"), au && !au.manual ? "cau subhit" : "subhit"),
    tile(esc(t("member.home_svc_tile_win_mem")), gib(wm.free), wm.total ? esc(t("member.home_svc_win_mem_sub", {tot: mb2g(wm.total)})) : "", ["win_mem"], t("member.home_svc_win_mem_tip", {mb: mb2g(L.win_free_mb), dur: dur(L.low_s)})),
    tile(esc(t("member.home_svc_tile_wsl_mem")), gib(sm.avail), sm.total ? esc(t("member.home_svc_wsl_mem_sub", {tot: mb2g(sm.total), oom: V.oom?.n ? t("member.home_svc_oom_cnt", {n: V.oom.n}) : ""})) : "", ["wsl_mem", "oom"],
      t("member.home_svc_wsl_mem_tip", {pct: Math.round(L.wsl_frac * 100), dur: dur(L.low_s), oomDur: dur(L.oom_s)}) + (V.oom?.last ? t("member.home_svc_oom_last", {ts: ts(V.oom.last)}) : "")),
    tile(esc(t("member.home_svc_tile_rss")), V.rss == null ? "—" : V.rss < 1024 ? `${Math.round(V.rss)}<small>MiB</small>` : gib(V.rss), esc(t("member.home_svc_rss_sub")), ["rss"], t("member.home_svc_rss_tip", {mb: mb2g(L.rss_mb)})),
    tile(esc(t("member.home_svc_tile_tunnel")), esc(tnMap[tn.state] || "—"),
      esc(tn.state === "down" && tn.since ? t("member.home_svc_tn_down_sub", {dur: dur(now - tn.since)}) : tn.state === "none" ? t("member.home_svc_tn_none_sub") : tn.state === "active" ? t("member.home_svc_tn_active_sub") : ""),
      ["tunnel"], t("member.home_svc_tn_tip", {unit: tn.unit || "", dur: dur(L.tunnel_s)}), tn.state === "none" ? "off" : "")];
  const how = t("member.home_svc_how", {tick: dur(V.tick), upd: dur(V.upd_every), d0: V.day[0], d1: V.day[1]});
  const st = svcAlertState(V, now), old = st.old, inMaint = st.inMaint;
  const errs = st.errs.map(x => `<div class="mut">${esc(x.msg)}</div>`);
  const expand = st.hasAlert || inMaint;
  const sumBits = [V.name ? esc(V.name) : "", "Windows + WSL", old ? `<span style="color:var(--warn)">${esc(t("member.home_svc_stale", {ts: tsNear(V.t)}))}</span>` : esc(t("member.home_svc_checked_at", {ts: tsNear(V.t)}))].filter(Boolean).join(" · ");
  const statusBadge = nw ? `<span class="badge b-warn">${esc(t("member.home_svc_warn_cnt", {n: nw}))}</span>` : inMaint ? `<span class="badge b-acc">${esc(t("member.home_svc_maint_badge"))}</span>` : `<span class="badge b-ok">${esc(t("member.home_svc_ok_badge"))}</span>`;
  return `<div class="card"><details class="dfold svc-fold"${expand ? " open" : ""}><summary class="chd wrap svc-sum"><b>${esc(t("member.home_svc_title"))}</b><span class="sm mut">${sumBits} <span class="ii" ${tip(how)}>ⓘ</span></span>`
    + `${V.role ? `<span class="badge b-mute">${esc(t(V.role === "primary" ? "member.home_svc_role_primary" : "member.home_svc_role_standby"))}</span>` : ""}<span class="sp"></span>${statusBadge}</summary>`
    + `<div class="svc-body">`
    + (inMaint ? `<div class="svc-m sm">${esc(t("member.home_svc_maint_bar", {ts: tsNear(V.maint)}))}</div>` : "")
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
const prepEnd = () => t("member.home_prep_end");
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
// 登录态总览页（selfOnly=true）复用 isSelfProject 仅汇总本人及无主项目；单机页与离线快照保持原范围
function collectTimelineStuck(hs, pools = [], opts = {}) {
  const selfOnly = !!opts.selfOnly;
  const seen = new Set(), items = [];
  const allHosts = D.hosts || hs || [];
  const add = (key, label, reason, horizon) => {
    if (!reason || seen.has(key)) return;
    seen.add(key);
    items.push({label, reason, horizon: !!horizon, tipLine: `${label}：${reason}`});
  };
  for (const h of hs || []) {
    for (const l of planLanes(h)) {
      if (l.other || !l.project) continue;
      if (selfOnly && !isSelfProject(l.project)) continue;
      const reason = l.stuck ? String(l.stuck)
        : (typeof l.stuck_dep === "string" && l.stuck_dep) ? l.stuck_dep
        : l.stuck_dep ? t("member.home_stuck_dep_fallback") : "";
      if (!reason) continue;
      if (isPausedStuckReason(reason, l.stuck_dep) && isLaneIndefinitelyPaused(l.project, h.id, l.shared || "", l.root, l.queue, allHosts)) continue;
      const lk = normQueueListKey(l.root, l.queue);
      const key = l.shared
        ? `sh|${l.shared}|${l.project}|${lk}|${reason}`
        : `h|${h.id}|${l.project}|${lk || l.kind || ""}|${reason}`;
      const label = `${projName(l.project, {always: true, plain: true})}${laneName(laneOf(h, l), hs)}`;
      add(key, label, reason, isHorizonStuckReason(reason, l.stuck_dep));
    }
  }
  for (const p of pools || []) {
    for (const x of p?.queue?.items || []) {
      if (x.other || !x.project || x.start || !x.stuck) continue;
      if (selfOnly && !isSelfProject(x.project)) continue;
      const reason = String(x.stuck);
      if (isPausedStuckReason(reason, null) && isLaneIndefinitelyPaused(x.project, "", p.id || "", x.root, x.queue, allHosts)) continue;
      const lk = normQueueListKey(x.root, x.queue);
      const key = `sh|${p.id}|${x.project}|${lk}|${reason}`;
      const label = `${projName(x.project, {always: true, plain: true})}（${p.label || p.id}）`;
      add(key, label, reason, isHorizonStuckReason(reason, null));
    }
  }
  return items;
}
const splitTimelineStuck = items => ({
  warn: items.filter(x => !x.horizon),
  horizon: items.filter(x => x.horizon),
});
function tlStuckBarHtml(items, opts = {}) {
  if (!items.length) return "";
  const shown = items.slice(0, 2).map(x => `${esc(x.label)}（${esc(x.reason)}）`).join("；");
  const tail = items.length > 2 ? t("member.home_tl_stuck_more", {n: items.length}) : "";
  if (opts.horizon) {
    return `<span class="tl-stuck-txt">${t("member.home_tl_horizon_bar", {items: shown, tail: esc(tail)})}</span>`;
  }
  return `<span class="tl-stuck-ico" aria-hidden="true">⚠</span><span class="tl-stuck-txt">${t("member.home_tl_stuck_bar", {items: shown, tail: esc(tail)})}</span>`;
}
// 总览时间线可见主机与「隐藏空闲卡」唯一判定（tasksCard「显示 ▾」与 drawTimeline 共用，按池筛选后保持完全一致）
function tlVisibleState(hs, showHost) {
  const list = hs || [];
  const pGroups = showHost ? groupHostsByPool(list) : [];
  const showPoolFilter = !!(showHost && pGroups.some(g => g.pool) && pGroups.length > 1);
  const grpKey = g => g.pool ? g.id : "__other__";
  const pool = showPoolFilter && TL_POOL && pGroups.some(g => grpKey(g) === TL_POOL) ? TL_POOL : "";
  const visHs = !showPoolFilter || !pool
    ? (showHost && pGroups.some(g => g.pool) ? pGroups.flatMap(g => g.hosts) : list)
    : (pGroups.find(g => grpKey(g) === pool)?.hosts || list);
  const hostRows = visHs.map(h => {
    const oc = occRows(occOf(h.id), h.id), gs = h.status?.info?.gpus || [];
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
  const {warn: stuckWarn, horizon: stuckHorizon} = splitTimelineStuck(collectTimelineStuck(hs, visPoolsAll, {selfOnly: !!(showHost && LIVE && ME)}));
  const queueTip = t("member.home_tk_queue_tip", {qn, empty: qe ? t("member.home_tk_queue_empty_tip", {qe}) : ""});
  const lateHosts = late.map(hostShort).join("、");
  const endTip = prep ? t("member.home_tk_end_prep", {prep: prepEnd(), late: late.length ? t("member.home_tk_late_paren", {hosts: lateHosts}) : ""})
    : end > D.generated ? t("member.home_tk_end_eta", {ts: ts(end), late: late.length ? t("member.home_tk_late_renew_paren", {hosts: lateHosts}) : ""}) : "";
  const sumTip = [queueTip, endTip].filter(Boolean).join("\n");
  const head = [
    `<span ${sumTip ? tip(sumTip) : ""}>${esc(t("member.home_tk_run_wait_sum", {run: jobs.length, wait: waitTotal, omit: waitOmitted ? t("member.home_tk_omit_first", {n: waits.length}) : ""}))}</span>`,
    !showHost ? `<span ${qe ? tip(t("member.home_tk_empty_extra_tip", {qe})) : ""}>${esc(t("member.home_tk_queue_cnt", {qn, empty: qe ? t("member.home_tk_empty_short", {qe}) : ""}))}</span>` : "",
    !showHost && prep ? `<span style="${late.length ? "color:var(--bad)" : ""}">${esc(t("member.home_tk_end_prep", {prep: prepEnd(), late: late.length ? t("member.home_tk_late_paren", {hosts: lateHosts}) : ""}))}</span>`
      : !showHost && end > D.generated ? `<span style="${late.length ? "color:var(--bad)" : ""}" ${late.length ? tip(t("member.home_tk_late_tip", {hosts: lateHosts})) : ""}>${esc(t("member.home_tk_end_eta", {ts: ts(end), late: late.length ? t("member.home_tk_late_short") : ""}))}</span>`
      : showHost && late.length ? `<span style="color:var(--bad)" ${tip(t("member.home_tk_late_tip", {hosts: lateHosts}))}>${esc(t("member.home_tk_late_badge"))}</span>` : "",
    stuckWarn.length ? `<span style="color:var(--warn)" ${tip(stuckWarn.map(x => x.tipLine).join("\n"))}>${esc(t("member.home_tk_stuck_cnt", {n: stuckWarn.length}))}</span>` : "",
    stuckHorizon.length ? `<span class="mut" ${tip(stuckHorizon.map(x => x.tipLine).join("\n"))}>${esc(t("member.home_tk_horizon_cnt", {n: stuckHorizon.length}))}</span>` : "",
  ].filter(Boolean).join(" · ");
  const hasPoolTl = showHost && visPoolsAll.some(p => p?.host_id && occOf(p.host_id).length > 0);
  const hasTl = hasPoolTl || hs.some(h => h.status?.info?.gpus?.length || occOf(h.id).some(isCpuOcc) || (LIVE && !!h.occ_cpu_omitted));
  TLH = hasTl && tlOpen ? {hs, showHost} : null;
  const tlVis = TLH ? tlVisibleState(hs, showHost) : null;
  const canHideIdle = !!tlVis?.canHideIdle;
  const hideIdle = !!tlVis?.hideIdle;
  const dispMenu = showHost ? popMenu("home-tasks-disp", "", {label: t("member.home_tk_disp_btn"), cls: "mini-btn"}, [
    hasTl ? {label: t(tlOpen ? "member.home_tk_tl_collapse" : "member.home_tk_tl_expand"), checked: tlOpen, attrs: 'data-hact="tl-toggle"'} : null,
    {label: t(listOpen ? "member.home_tk_list_collapse" : "member.home_tk_list_expand"), checked: listOpen, attrs: 'data-hact="tasklist-toggle"'},
    canHideIdle ? {sep: true} : null,
    canHideIdle ? {label: t("member.home_tk_hide_idle"), checked: hideIdle, attrs: "data-tlidle", tip: t("member.home_tk_hide_idle_tip")} : null,
  ]) : "";
  const tlHtml = TLH ? `<div class="tl-ctl" id="tlctl" data-own></div><div class="tl-stuck sm" id="tlstuck" data-own></div><div class="tl-stuck is-horizon sm" id="tlhorizon" data-own></div><div class="tl-meta sm" id="tlmeta" data-own></div><div class="sm" id="tllegend" data-own></div><div id="tlbox" data-own></div><div id="tlkey" class="tlkey${TL.key ? " open" : ""}" data-own></div>` : "";
  const listHtml = listOpen
    ? `${jobsTable(jobs, showHost, hs.length > 1)}${(allw.length || waitTotal > 0) ? `<div class="sub">${esc(t("member.home_tk_waiting_sub"))}</div>${waitingTable(allw, showHost, {fold: hs.length > 1, waitMeta})}` : ""}`
    : (!TLH ? `<div class="empty">${esc(t("member.home_tk_no_tl"))}</div>` : "");
  return `<div class="card"><div class="chd wrap"><b>${esc(t("member.home_tk_card_title"))}</b>${helpTip("home_tl")}<span class="sm mut">${head}</span>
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
const tkMore = (k, f, cols, what, link = "") => !f.hid ? "" : `<tr class="m-empty tkmore" data-mk="tm:${esc(k)}"><td colspan="${cols}" class="sm mut">${f.open ? "" : t("member.home_tk_more_prefix", {what, n: f.hid})}<button class="lnk" type="button" data-tkopen="${esc(k)}" aria-expanded="${f.open}">${esc(t(f.open ? "member.home_tk_collapse" : "member.home_tk_expand"))}</button>${link}</td></tr>`;

// 任务卡里的占用时间线（common.js 的时间线引擎）：每台主机每张卡一行，有纯 CPU 任务的主机在卡行下方加一行 CPU，按项目配色。已跑的是工作台存的用量记录，往后是 worker 推演（overview.occupancy）。
// TLH 是 tasksCard 定的这次画哪些主机；render 之后调；TL_POOL 记总览时间线按算力池筛选的当前组（"" 全部、"__other__" 未入池、或 pool_id）
// HTTP 轻量化视图（D.occ_days = 2，#528）默认秒画近 48h 历史 + 未来 12h 全量推演（#1253）；
// 切到 7 天/30 天/全部或左拖超出已加载范围时按需 etagFetch 拉取 api/overview/occ.json?days=7|30（#1744）；
// 右拖/缩放或切到 24 小时/7 天/30 天/全部超出 D.occ_plan_until 时按严格互斥视窗增量流式拉取未来推演并合并重绘（零条数上限）
const isCpuOcc = x => !x.g || !x.g.length;
const OCC_PLAN_STEPS_H = [36, 84, 168, 336, 720];
const OCC_PLAN_OLD_S = 900;     // 常规每 2 分钟重推一次；超 15 分钟仅提示计划年龄，绝不推断为推演超时
const TL_FAR_HORIZON_S = 12 * 3600; // 与后端首屏轻量视图一致：> now + 12h 的未来预测默认聚合展示（#1625）
const TL_FAR_GAP_S = 3600;      // 远景连续忙段切分阈值（超过 1h 空窗分开聚合，保留真实空闲段）
let TLH = null, TL_POOL = "", TL_FAR = "agg";
function createTimelineStore() {
  return {
    revision: 0,
    visibilityVersion: 0,
    history: {byHost: {}, byKey: new Map(), days: 0, gen: null, dataGen: null, lastAt: 0},
    running: {byHost: {}, gen: null, lastAt: 0},
    forecast: {
      chunks: [], untilH: 0, until: 0, more: false, end: null,
      gen: null, dataGen: null, planVersion: null, basePlanVer: null, planComplete: false,
      lastAt: 0, lastView: null, person_colors: null,
    },
    fullOcc: null,
    fullMeta: null,
    fullColors: null,
    planMeta: null,
    metaOwner: "",
    coverage: {baseDays: 0, fullDays: 0, basePlanH: Infinity, untilH: 0, until: 0, more: false, end: null, planComplete: false},
    inFlight: {fullDays: 0, fullReq: 0, fullReqGen: null, fullProm: null, planH: 0, planReq: 0, planReqGen: null, planProm: null},
    error: {full: null, fullGen: null, fullDays: 0, plan: null, planGen: null},
    person_colors: null,
    rowCache: new Map(),
    poolRowCache: new Map(),
    hostIndexCache: new Map(),
    tlCache: createTlCache(),
    entryRev: 0,
    _view: null,
  };
}
let TIMELINE_STORE = createTimelineStore();
const _TL_OBJ_IDS = new WeakMap();
let _TL_OBJ_SEQ = 1;
const tlObjId = o => {
  if (!o || typeof o !== "object") return 0;
  let id = _TL_OBJ_IDS.get(o);
  if (!id) { id = _TL_OBJ_SEQ++; _TL_OBJ_IDS.set(o, id); }
  return id;
};
function tlFarEnvKey(now) {
  const meKey = LIVE && ME ? `${ME.admin ? 1 : 0}:${ME.name || ""}:${tlObjId(ME.own)}` : "";
  const pcLen = D?.person_colors ? Object.keys(D.person_colors).length : 0;
  return `${now}|${TIMELINE_STORE.visibilityVersion}|${langResolved()}|${meKey}|${tlObjId(D?.projects)}:${D?.projects?.length || 0}|${tlObjId(D?.person_colors)}:${pcLen}|${TL_FAR_HORIZON_S}|${TL_FAR_GAP_S}`;
}
const occIsRun = x => !!(x && x.st === "run");
const occIsPlan = x => !!(x && x.st === "plan");
const occIsHist = x => !!(x && typeof x === "object" && !occIsRun(x) && !occIsPlan(x));
const occStableKey = (x, hid = "") => {
  const uid = x?.uid ?? x?.task_uid;
  if (uid != null && uid !== "") return `uid:${hid}\0${uid}`;
  return `${hid}\0${x?.other ? "__other__" : (x?.p || "")}\0${x?.lane || ""}\0${x?.n || ""}\0${x?.t0 ?? ""}\0${x?.t1 ?? ""}`;
};
const occArrEq = (a, b) => {
  if (a === b) return true;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    const ai = a[i], bi = b[i];
    if (ai === bi) continue;
    if (Array.isArray(ai) && Array.isArray(bi)) {
      if (ai.length !== bi.length) return false;
      for (let j = 0; j < ai.length; j++) if (ai[j] !== bi[j]) return false;
    } else return false;
  }
  return true;
};
const occItemEq = (a, b) => a === b || !!(a && b
  && a.st === b.st && a.t0 === b.t0 && a.t1 === b.t1
  && a.p === b.p && a.n === b.n && a.lane === b.lane
  && a.other === b.other && a.person === b.person
  && a.pool_plan === b.pool_plan && a.est_kind === b.est_kind && a.stale_at === b.stale_at
  && a.ph === b.ph && a.gpu_n === b.gpu_n && a.host === b.host
  && a.root === b.root && a.queue === b.queue
  && (a.uid ?? a.task_uid) === (b.uid ?? b.task_uid)
  && occArrEq(a.g, b.g) && occArrEq(a.after, b.after) && occArrEq(a.wait, b.wait));
const occHostListSame = (a, b) => {
  if (a === b) return true;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
  return true;
};
const occStickyTrackKey = task => {
  const raw = task?.item ?? task;
  const uid = raw?.uid ?? raw?.task_uid;
  if (uid != null && uid !== "") return `uid:${task?.host || ""}\0${uid}`;
  return `${task?.host || ""}\0${task?.project || (raw?.other ? "__other__" : "")}\0${task?.lane || ""}\0${task?.name || raw?.n || ""}\0${raw?.person || ""}`;
};
const occExplicitPlanVersion = (meta, body = null) => {
  const v = body?.plan_version ?? meta?.plan_version;
  return v != null && v !== "" ? String(v) : null;
};
const occPlanVersion = (meta, fallbackGen = D?.generated ?? null, body = null) => {
  const exp = occExplicitPlanVersion(meta, body);
  if (exp != null) return exp;
  if (meta && typeof meta === "object" && meta.plan_t != null) return String(meta.plan_t);
  return fallbackGen != null ? String(fallbackGen) : null;
};
const currentOccOwner = () => (LIVE && ME ? `${ME.admin ? "a" : "u"}:${ME.name || ""}${isFullView() ? ":all" : ""}` : "");
function tlStoreSyncOwner() {
  const who = currentOccOwner();
  if (TIMELINE_STORE.metaOwner === who) return who;
  const nextVis = TIMELINE_STORE.visibilityVersion + 1;
  const nextRev = TIMELINE_STORE.revision + 1;
  const nextFullReq = TIMELINE_STORE.inFlight.fullReq + 1;
  const nextPlanReq = TIMELINE_STORE.inFlight.planReq + 1;
  TIMELINE_STORE = createTimelineStore();
  TIMELINE_STORE.metaOwner = who;
  TIMELINE_STORE.visibilityVersion = nextVis;
  TIMELINE_STORE.revision = nextRev;
  TIMELINE_STORE.inFlight.fullReq = nextFullReq;
  TIMELINE_STORE.inFlight.planReq = nextPlanReq;
  return who;
}
function tlStoreResetPlan({keepLastView = false, bumpReq = true} = {}) {
  const st = TIMELINE_STORE;
  if (bumpReq) st.inFlight.planReq++;
  const prevLv = keepLastView ? st.forecast.lastView : null;
  st.forecast = {
    chunks: [], untilH: 0, until: 0, more: false, end: null,
    gen: null, dataGen: null, planVersion: null, basePlanVer: null, planComplete: false,
    lastAt: st.forecast.lastAt, lastView: prevLv, person_colors: null,
  };
  st.planMeta = null;
  st.coverage.untilH = 0;
  st.coverage.until = 0;
  st.coverage.more = false;
  st.coverage.end = null;
  st.coverage.planComplete = false;
  st.inFlight.planH = 0;
  st.inFlight.planReqGen = null;
  st.inFlight.planProm = null;
  st.error.plan = null;
  st.error.planGen = null;
  st._view = null;
  st.person_colors = st.fullColors || null;
  st.revision++;
}
function tlStoreSyncColors() {
  const fc = TIMELINE_STORE.fullColors, pc = TIMELINE_STORE.forecast.person_colors;
  TIMELINE_STORE.person_colors = fc && pc ? {...fc, ...pc} : (pc || fc || null);
}
function tlStoreIngestHistory(rawOcc, {gen, days = 0, lastAt = 0, authoritative = false} = {}) {
  const st = TIMELINE_STORE, prevByHost = st.history.byHost, prevByKey = st.history.byKey;
  const nextByHost = {}, nextByKey = new Map();
  let changed = false;
  for (const hid of Object.keys(rawOcc || {})) {
    const list = [];
    for (const x of rawOcc[hid] || []) {
      if (!occIsHist(x)) continue;
      const k = occStableKey(x, hid), prev = prevByKey.get(k);
      const item = prev && occItemEq(prev, x) ? prev : x;
      if (item !== prev) changed = true;
      nextByKey.set(k, item);
      list.push(item);
    }
    const oldArr = prevByHost[hid];
    if (occHostListSame(oldArr, list)) nextByHost[hid] = oldArr;
    else { nextByHost[hid] = list; changed = true; }
  }
  if (Object.keys(prevByHost).length !== Object.keys(nextByHost).length) changed = true;
  if (authoritative) {
    st.history = {
      byHost: nextByHost,
      byKey: nextByKey,
      days: Math.max(days, 0),
      gen: gen ?? st.history.gen,
      dataGen: gen ?? st.history.dataGen,
      lastAt: lastAt || st.history.lastAt,
    };
  } else {
    st.history.byHost = nextByHost;
    st.history.byKey = nextByKey;
  }
  if (changed) st.revision++;
  return changed;
}
function tlStoreIngestRunning(rawOcc, {gen, lastAt = 0} = {}) {
  const st = TIMELINE_STORE, prevByHost = st.running.byHost, nextByHost = {};
  let changed = false;
  for (const hid of Object.keys(rawOcc || {})) {
    const oldArr = prevByHost[hid] || [];
    const oldMap = new Map();
    for (const o of oldArr) {
      const ok = occStableKey(o, hid);
      if (!oldMap.has(ok)) oldMap.set(ok, o);
    }
    const list = [];
    for (const x of rawOcc[hid] || []) {
      if (!occIsRun(x)) continue;
      const k = occStableKey(x, hid), prev = oldMap.get(k);
      const item = prev && occItemEq(prev, x) ? prev : x;
      if (item !== prev) changed = true;
      list.push(item);
    }
    if (occHostListSame(oldArr, list)) nextByHost[hid] = oldArr;
    else { nextByHost[hid] = list; changed = true; }
  }
  if (Object.keys(prevByHost).length !== Object.keys(nextByHost).length) changed = true;
  st.running = {byHost: nextByHost, gen: gen ?? st.running.gen, lastAt: lastAt || st.running.lastAt};
  if (changed) st.revision++;
  return changed;
}
// 当前时间线可见物理机与池筛选上下文（无递归纯读取，不调 occOf/tlVisibleState/groupHostsByPool）
function occVisibleContext() {
  const raw = TLH && Array.isArray(TLH.hs) ? TLH.hs : (Array.isArray(D?.hosts) ? D.hosts : null);
  const pFilter = TLH?.showHost && TL_POOL ? TL_POOL : "";
  const allIds = raw ? new Set() : null, filtered = raw && pFilter ? new Set() : null;
  const poolByHost = new Map();
  if (raw) {
    for (const h of raw) {
      if (!h?.id || isPoolId(h.id)) continue;
      allIds.add(h.id);
      if (h.pool_id) poolByHost.set(h.id, h.pool_id);
      if (filtered && (pFilter === "__other__" ? !h.pool_id : h.pool_id === pFilter)) filtered.add(h.id);
    }
  }
  const validFilter = !!(pFilter && (!filtered || filtered.size > 0));
  return {
    hostIds: filtered && filtered.size > 0 ? filtered : allIds,
    poolByHost,
    poolFilter: TLH && !TLH.showHost ? "__other__" : (validFilter ? pFilter : ""),
  };
}
function occVisiblePoolInfo(rawOcc, poolFilter, excludeIds = null, hostFilter = null, poolByHost = null) {
  if (poolFilter === "__other__") return {hasPool: false, hasPlan: false};
  const visiblePools = new Set();
  if (hostFilter && poolByHost) for (const hid of hostFilter) {
    const pid = poolByHost.get(hid);
    if (pid) visiblePools.add(pid);
  }
  const poolHostIds = new Set();
  let hasPool = false;
  for (const p of D?.pool?.pools || []) {
    if (!p?.host_id) continue;
    if (poolFilter && p.id !== poolFilter) continue;
    if (excludeIds && (excludeIds.has(p.host_id) || excludeIds.has(`pool:${p.id}`))) continue;
    if (hostFilter && !poolFilter && !visiblePools.has(p.id)) continue;
    hasPool = true;
    poolHostIds.add(p.host_id);
  }
  let hasPlan = false;
  if (rawOcc && typeof rawOcc === "object") {
    for (const hid of Object.keys(rawOcc)) {
      if (!isPoolId(hid)) continue;
      if (excludeIds && excludeIds.has(hid)) continue;
      if (poolFilter && !poolHostIds.has(hid) && hid !== `pool:${poolFilter}`) continue;
      const rows = rawOcc[hid];
      if (Array.isArray(rows) && rows.some(occIsPlan)) { hasPlan = true; break; }
    }
  }
  return {hasPool, hasPlan};
}
// 汇总当前可见主机与可见池在 occ_meta 中的投影状态（排除 plan_version，兼容缺 plan_state/plan_t 旧快照）
function occProjectionState(meta = D?.occ_meta, fallbackOcc = D?.occ, planMore = (fallbackOcc === D?.occ && !!D?.occ_plan_more)) {
  const src = meta && typeof meta === "object" ? meta : null;
  if (!src) {
    return {
      state: "unknown", reason: null, invalidReason: null,
      invalidHosts: new Set(), stripHosts: new Set(),
      hasInvalid: false, allInvalid: false, hasHealthy: false, allEmpty: false, count: 0, stated: 0,
    };
  }
  const {hostIds: hostFilter, poolByHost, poolFilter} = occVisibleContext();
  const rawOcc = fallbackOcc && typeof fallbackOcc === "object" ? fallbackOcc : null;
  const invalidHosts = new Set(), stripHosts = new Set();
  let count = 0, stated = 0, emptyCount = 0, healthyCount = 0, legacyCount = 0, invalidReason = null, hasUnmetaPlan = false;
  const check = hid => {
    if (!hid || hid === "plan_version" || isPoolId(hid)) return;
    const entry = src[hid];
    if (!entry || typeof entry !== "object") {
      const rows = rawOcc?.[hid];
      if (Array.isArray(rows) && rows.some(occIsPlan)) hasUnmetaPlan = true;
      return;
    }
    count++;
    const ps = entry.plan_state;
    if (ps == null || ps === "") { legacyCount++; return; }
    stated++;
    if (ps === "invalid") {
      invalidHosts.add(hid);
      stripHosts.add(hid);
      const pid = poolByHost.get(hid);
      if (pid) {
        stripHosts.add(`pool:${pid}`);
        for (const p of D?.pool?.pools || []) if (p?.id === pid && p.host_id) stripHosts.add(p.host_id);
      }
      if (!invalidReason || (invalidReason === "job_policy" && entry.reason === "conflict")) {
        invalidReason = entry.reason || "conflict";
      }
    } else if (ps === "empty") {
      emptyCount++;
    } else {
      healthyCount++;
    }
  };
  if (hostFilter) {
    for (const hid of hostFilter) check(hid);
  } else {
    for (const hid of Object.keys(src)) check(hid);
  }
  const poolInfo = occVisiblePoolInfo(rawOcc, poolFilter, stripHosts.size > 0 ? stripHosts : null, hostFilter, poolByHost);
  const hasPoolPlanOrPending = poolInfo.hasPlan || (!!planMore && poolInfo.hasPool);
  const hasHealthy = healthyCount > 0 || legacyCount > 0 || hasUnmetaPlan || hasPoolPlanOrPending;
  const hasInvalid = invalidHosts.size > 0;
  const allInvalid = hasInvalid && !hasHealthy;
  const allEmpty = !hasInvalid && emptyCount > 0 && stated === count && emptyCount === count && !hasUnmetaPlan && !hasPoolPlanOrPending;
  const state = allInvalid ? "invalid" : (hasInvalid ? "partial_invalid" : (allEmpty ? "empty" : (stated ? "ok" : "unknown")));
  return {
    state, reason: invalidReason, invalidReason, invalidHosts, stripHosts,
    hasInvalid, allInvalid, hasHealthy, allEmpty, count, stated,
  };
}
function occStripHostsFromMap(occMap, stripHosts, liveBaseOcc = null) {
  if (!occMap || !stripHosts || stripHosts.size === 0) return occMap;
  const out = {};
  for (const hid of Object.keys(occMap)) {
    if (stripHosts.has(hid)) {
      const src = liveBaseOcc && Array.isArray(liveBaseOcc[hid]) ? liveBaseOcc[hid] : occMap[hid];
      out[hid] = (src || []).filter(x => !occIsPlan(x));
    } else {
      out[hid] = occMap[hid];
    }
  }
  if (liveBaseOcc && typeof liveBaseOcc === "object") {
    for (const hid of stripHosts) {
      if (!(hid in out) && Array.isArray(liveBaseOcc[hid])) {
        out[hid] = liveBaseOcc[hid].filter(x => !occIsPlan(x));
      }
    }
  }
  return out;
}
function occEffectiveMeta(base = null) {
  const st = TIMELINE_STORE;
  const dMeta = D?.occ_meta && typeof D.occ_meta === "object" ? D.occ_meta : null;
  const dGen = finiteNum(D?.generated), dExp = occExplicitPlanVersion(dMeta);
  if (base?.meta && typeof base.meta === "object" && base.meta !== dMeta) {
    const bGen = finiteNum(base.gen);
    if (bGen != null && dGen != null && bGen > dGen) return base.meta;
  }
  if (dMeta) {
    const dProj = occProjectionState(dMeta);
    if (dProj.hasInvalid || dProj.allEmpty) return dMeta;
  }
  if (st.planMeta && typeof st.planMeta === "object" && st.metaOwner === currentOccOwner()) {
    const pGen = st.forecast.dataGen ?? st.forecast.gen;
    const pExp = occExplicitPlanVersion(st.planMeta);
    const verMatch = dExp == null || pExp === dExp || (st.forecast.basePlanVer !== undefined && dExp === st.forecast.basePlanVer);
    if (pGen === D?.generated && verMatch) {
      const pProj = occProjectionState(st.planMeta);
      if (pProj.hasInvalid || pProj.allEmpty) return st.planMeta;
    }
  }
  return dMeta || (base?.meta && typeof base.meta === "object" ? base.meta : {});
}
function occMetaSource() {
  const gen = D.generated, who = tlStoreSyncOwner(), st = TIMELINE_STORE;
  const dMeta = (D.occ_meta && typeof D.occ_meta === "object") ? D.occ_meta : null;
  const dExp = occExplicitPlanVersion(dMeta);
  if (dMeta) {
    const dProj = occProjectionState(dMeta);
    if (dProj.hasInvalid || dProj.allEmpty) return dMeta;
  }
  const fullGen = st.history.dataGen ?? st.history.gen;
  if (st.fullOcc && st.metaOwner === who && fullGen === gen && st.fullMeta
      && (dExp == null || occExplicitPlanVersion(st.fullMeta) === dExp)) {
    return st.fullMeta;
  }
  const planGen = st.forecast.dataGen ?? st.forecast.gen;
  if (st.forecast.chunks.length && st.metaOwner === who && planGen === gen && st.planMeta
      && (dExp == null || occExplicitPlanVersion(st.planMeta) === dExp)) {
    return st.planMeta;
  }
  return dMeta || {};
}
const occMetaOf = hid => {
  const m = occMetaSource()[hid];
  return (m && typeof m === "object") ? m : null;
};
function occGapClip(g, now, win = null) {
  if (!g || g.kind !== "par_limited") return null;
  if (typeof g.t0 !== "number" || typeof g.t1 !== "number" || !Number.isFinite(g.t0) || !Number.isFinite(g.t1) || g.t1 <= g.t0) return null;
  if (!Number.isInteger(g.par) || g.par <= 0 || !Number.isInteger(g.cards) || g.cards <= 0 || !Number.isInteger(g.idle) || g.idle <= 0) return null;
  const start = Math.max(g.t0, Number.isFinite(now) ? now : g.t0);
  const end = g.t1;
  if (end <= start) return null;
  if (win && Number.isFinite(win.t0) && Number.isFinite(win.t1)) {
    const va = Math.max(start, win.t0), vb = Math.min(end, win.t1);
    if (vb <= va) return null;
    return {t0: va, t1: vb, fullT0: start, fullT1: end, par: g.par, cards: g.cards, idle: g.idle};
  }
  return {t0: start, t1: end, fullT0: start, fullT1: end, par: g.par, cards: g.cards, idle: g.idle};
}
const occGapTip = (h, gap) => t("member.home_tl_gap_par_tip", {
  host: hostShort(h), t0: tsHM(gap.fullT0), t1: tsHM(gap.fullT1), dur: dur(gap.fullT1 - gap.fullT0),
  par: gap.par, cards: gap.cards, idle: gap.idle,
});
const occGapLegend = () => [
  "occ_gap_par",
  t("member.home_tl_leg_gap_par"),
  tlSw(`<rect x="1" y="1" width="20" height="10" rx="2" fill="var(--accent)" fill-opacity=".10" stroke="var(--accent)" stroke-opacity=".55" stroke-dasharray="2 2"/>`),
  t("member.home_tl_leg_gap_par_tip"),
];
function occMetaItems(hs, range, now) {
  const out = [];
  for (const h of hs || []) {
    const m = occMetaOf(h.id);
    if (!m || m.plan_state === "invalid") continue;
    const host = hostShort(h);
    if (typeof m.plan_t === "number" && Number.isFinite(m.plan_t) && m.plan_t > 0) {
      const age = Math.max(0, (Number.isFinite(now) ? now : m.plan_t) - m.plan_t);
      const args = {host, ts: ts(m.plan_t), age: dur(age)};
      if (m.reuse === "budget") {
        out.push({kind: "budget", cls: "tl-meta-it is-warn", host: h.id, text: t("member.home_tl_plan_budget", args), tip: t("member.home_tl_plan_budget_tip", args)});
      } else if (age >= OCC_PLAN_OLD_S) {
        out.push({kind: "old", cls: "tl-meta-it", host: h.id, text: t("member.home_tl_plan_old", args), tip: t("member.home_tl_plan_old_tip", args)});
      }
    }
    const gap = occGapClip(m.gap, now, range);
    if (gap) {
      out.push({
        kind: "par_limited", cls: "tl-meta-it is-gap", host: h.id,
        text: t("member.home_tl_gap_par", {host, par: gap.par, t0: tsHM(gap.fullT0), t1: tsHM(gap.fullT1)}),
        tip: occGapTip(h, gap),
      });
    }
  }
  return out;
}
function tlMetaBarHtml(hs, range, now) {
  const items = occMetaItems(hs, range, now);
  if (!items.length) return "";
  return items.map(it => `<span class="${it.cls}" data-tl-meta="${esc(it.kind)}" data-host="${esc(it.host)}" ${tip(it.tip)}>${esc(it.text)}</span>`).join("");
}
function occNeedDays() {
  const base = D.occ_days;
  if (base == null || base >= OCC_MAX_DAYS) return base || OCC_MAX_DAYS;
  if (TL.v) {
    const back = Math.max(0, -TL.v.a / 86400);
    if (back <= Math.max(0.5, base - 0.25)) return base;
    const probe = back + 0.25;
    return OCC_DAYS_STEPS.find(d => d >= probe) || OCC_MAX_DAYS;
  }
  const mode = TL.cfg ? TL.cfg.get("tl", "near") : ST.get("ovtl", "near");
  if (mode === "week") return 7;
  return mode === "month" || mode === "all" ? OCC_MAX_DAYS : base;
}
function occBasePlanHours() {
  if (!D.occ_plan_more) return Infinity;
  const pu = finiteNum(D.occ_plan_until), gen = finiteNum(D.generated);
  if (pu == null || gen == null) return Infinity;
  return Math.max(1, Math.round((pu - gen) / 3600));
}
function occFullMatchesGen(gen = D.generated) {
  const st = TIMELINE_STORE;
  if (!st.fullOcc) return false;
  if (st.history.dataGen != null) {
    if (st.history.dataGen === gen || st.history.gen === gen) return true;
    const dg = finiteNum(st.history.dataGen), tg = finiteNum(gen);
    return dg != null && tg != null && dg > tg;
  }
  return st.history.gen === gen;
}
function occPlanAligned(srcGen, srcMeta = null) {
  const fc = TIMELINE_STORE.forecast;
  if (!fc.chunks.length) return false;
  const proj = occProjectionState(srcMeta, D?.occ, srcMeta === D?.occ_meta && !!D?.occ_plan_more);
  if (proj.allInvalid || proj.allEmpty) return false;
  const genOk = (fc.dataGen != null && srcGen != null)
    ? fc.dataGen === srcGen
    : (fc.dataGen == null && fc.gen === srcGen);
  if (!genOk) return false;
  const srcExp = occExplicitPlanVersion(srcMeta);
  if (fc.planVersion != null && srcExp != null && fc.planVersion !== srcExp) {
    return false;
  }
  return true;
}
function occUsingFull() {
  const base = D.occ_days, st = TIMELINE_STORE;
  if (base == null || base >= OCC_MAX_DAYS || !st.fullOcc) return false;
  if (!(st.history.days > base || st.forecast.planComplete)) return false;
  if (occFullMatchesGen(D.generated)) return true;
  if (occNeedDays() > base && st.history.days > base) return true;
  const dProj = occProjectionState(D.occ_meta);
  const dg = finiteNum(st.history.dataGen), tg = finiteNum(D.generated);
  const dRejected = (dProj.allInvalid || dProj.allEmpty) && (dg == null || tg == null || tg >= dg);
  if (!dRejected && st.forecast.planComplete && occNeedPlanH() > occBasePlanHours()) return true;
  return false;
}
function occCurrentBase() {
  const st = TIMELINE_STORE;
  if (occUsingFull()) {
    return {
      occ: st.fullOcc,
      gen: st.history.dataGen ?? st.history.gen ?? null,
      meta: st.fullMeta,
      fromFull: true,
      planComplete: !!st.forecast.planComplete,
    };
  }
  return {
    occ: D.occ || {},
    gen: D.generated ?? null,
    meta: D.occ_meta || null,
    fromFull: false,
    planComplete: false,
  };
}
function occCoveredPlanH() {
  const baseH = occBasePlanHours(), st = TIMELINE_STORE;
  if (!Number.isFinite(baseH)) return Infinity;
  const proj = occProjectionState(occEffectiveMeta());
  if (proj.allInvalid || proj.allEmpty) return baseH;
  if (st.fullOcc && st.forecast.planComplete && occFullMatchesGen(D.generated)) return Infinity;
  if (occPlanAligned(D.generated, D.occ_meta) && st.forecast.untilH > baseH) {
    return st.forecast.more ? st.forecast.untilH : Infinity;
  }
  return baseH;
}
// 仅在近景且未手动拖动时，为缺少窗内正常预测、但带首个远期分段内 pinned 保底块的物理机触发有界预取（只读 D.occ，严禁调 occSource() 防递归）
function occNearPinPrefetchH(now, baseH) {
  if (TL.v || !D.occ_plan_more) return baseH;
  const mode = TL.cfg ? TL.cfg.get("tl", "near") : ST.get("ovtl", "near");
  if (mode !== "near") return baseH;
  const stepH = OCC_PLAN_STEPS_H.find(h => h > baseH);
  if (!stepH) return baseH;
  const rawOcc = D.occ;
  if (!rawOcc || typeof rawOcc !== "object") return baseH;
  const baseUntil = finiteNum(D.occ_plan_until) ?? (now + baseH * 3600);
  const stepLimit = now + stepH * 3600;
  const hostFilter = TLH && Array.isArray(TLH.hs) ? new Set(TLH.hs.map(h => h?.id).filter(Boolean)) : null;
  for (const hid of Object.keys(rawOcc)) {
    if (isPoolId(hid) || (hostFilter && !hostFilter.has(hid)) || D?.occ_meta?.[hid]?.plan_state === "invalid") continue;
    const rows = rawOcc[hid];
    if (!Array.isArray(rows) || !rows.length) continue;
    let hasNearPlan = false, earliestPin = Infinity;
    for (let i = 0; i < rows.length; i++) {
      const x = rows[i];
      if (!occIsPlan(x)) continue;
      const t0 = finiteNum(x.t0), t1 = finiteNum(x.t1);
      if (t0 == null || t1 == null || t1 <= t0 || t1 <= now) continue;
      if (!x.pinned && t0 < baseUntil) { hasNearPlan = true; break; }
      if (x.pinned && t0 >= baseUntil && t0 < earliestPin) earliestPin = t0;
    }
    if (!hasNearPlan && earliestPin < stepLimit) return stepH;
  }
  return baseH;
}
// 纯标量计算当前视图所需的未来推演小时数（严禁调用 tlRange()/tlOccItems()/occSource()/occCurrentBase()，杜绝数据源选择重入递归，#1253/#1876）
function occNeedPlanH(range = null) {
  const baseH = occBasePlanHours();
  if (!Number.isFinite(baseH)) return baseH;
  const now = finiteNum(D.generated);
  if (now == null) return baseH;
  const mode = TL.cfg ? TL.cfg.get("tl", "near") : ST.get("ovtl", "near");
  if (!TL.v && mode === "all") return Infinity;
  const pinH = occNearPinPrefetchH(now, baseH);
  let t0 = now, t1 = now;
  if (range && typeof range.t0 === "number" && typeof range.t1 === "number") {
    t0 = range.t0;
    t1 = range.t1;
  } else if (TL.v) {
    t0 = now + TL.v.a;
    t1 = now + TL.v.b;
  } else if (mode === "day" || mode === "week") {
    const win = TL_WIN[mode];
    t0 = now + win[0] * 3600;
    t1 = now + win[1] * 3600;
  } else if (typeof TL.fw === "number" && TL.fw > 0) {
    t0 = now - TL_FIT.now * TL.fw;
    t1 = now + (1 - TL_FIT.now) * TL.fw;
  } else {
    return pinH;
  }
  const margin = Math.max(3600, (t1 - t0) * 0.25);
  const aheadH = Math.ceil((t1 + margin - now) / 3600);
  if (aheadH <= baseH) return pinH;
  const planEnd = finiteNum(TIMELINE_STORE.forecast.end) ?? finiteNum(D.occ_plan_end);
  const step = OCC_PLAN_STEPS_H.find(h => h >= aheadH);
  if (!step || (planEnd != null && now + step * 3600 >= planEnd)) return Infinity;
  return step;
}
function occBaseSnapOf(baseOcc) {
  const keys = Object.keys(baseOcc || {});
  const snap = new Array(keys.length);
  for (let i = 0; i < keys.length; i++) {
    const k = keys[i], arr = baseOcc[k], len = Array.isArray(arr) ? arr.length : -1;
    snap[i] = [k, arr, len, len > 0 ? arr[0] : null, len > 0 ? arr[len - 1] : null];
  }
  return snap;
}
function occBaseSnapSame(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    if (a[i][0] !== b[i][0] || a[i][1] !== b[i][1] || a[i][2] !== b[i][2] || a[i][3] !== b[i][3] || a[i][4] !== b[i][4]) return false;
  }
  return true;
}
function tlStoreMaterialize(baseOcc, baseGen = null, opts = {}) {
  const st = TIMELINE_STORE, fc = st.forecast, stripPlans = !!opts.stripPlans;
  const stripPlanHosts = !stripPlans && opts.stripPlanHosts && opts.stripPlanHosts.size > 0 ? opts.stripPlanHosts : null;
  const stripKey = stripPlans ? "*" : (stripPlanHosts ? [...stripPlanHosts].sort().join(",") : "");
  const useChunks = !stripPlans && !!opts.useChunks;
  const effBaseGen = baseGen ?? D.generated ?? null;
  // 兜底防御：严禁把不同 generated 代次的 baseOcc 与未来分段拼接（#1618）
  const chunks = useChunks && fc.chunks.length && !(fc.dataGen != null && effBaseGen != null && fc.dataGen !== effBaseGen)
    ? fc.chunks : [];
  const viewKey = `${st.visibilityVersion}|${effBaseGen}|${opts.planVersion || ""}|${chunks.length}|${chunks.length ? fc.until : ""}|${opts.fromFull ? 1 : 0}|${stripKey}`;
  const baseSnap = occBaseSnapOf(baseOcc);
  const prev = st._view;
  if (prev && prev.key === viewKey && prev.baseOcc === baseOcc && occBaseSnapSame(prev.baseSnap, baseSnap)) return prev.occ;
  tlStoreIngestHistory(baseOcc, {gen: effBaseGen, days: opts.days ?? (D.occ_days || 0)});
  tlStoreIngestRunning(baseOcc, {gen: effBaseGen});
  let minFrom = Infinity, maxUntil = -Infinity;
  for (const ch of chunks) {
    if (ch.from < minFrom) minFrom = ch.from;
    if (ch.until > maxUntil) maxUntil = ch.until;
  }
  const keys = new Set(Object.keys(baseOcc || {}));
  for (const ch of chunks) for (const k of Object.keys(ch.occ || {})) keys.add(k);
  const out = {}, hostRefs = {};
  for (const hid of keys) {
    const hHist = st.history.byHost[hid] || [];
    const hRun = st.running.byHost[hid] || [];
    const kept = occDedupeRows(hid, [...hHist, ...hRun]).slice();
    const stripThis = stripPlans || !!(stripPlanHosts && stripPlanHosts.has(hid));
    if (!stripThis) {
      for (const x of baseOcc?.[hid] || []) {
        if (!occIsPlan(x)) continue;
        // 同代次下 baseOcc 中落入已有分段 [minFrom, maxUntil) 的 plan 条（含首屏 pinned 保底）跳过，避免双份
        if (chunks.length && typeof x.t0 === "number" && x.t0 >= minFrom && x.t0 < maxUntil) continue;
        kept.push(x);
      }
    }
    for (const ch of chunks) {
      const add = ch.occ?.[hid];
      if (add?.length) for (const x of add) {
        if (stripThis && occIsPlan(x)) continue;
        kept.push(x);
      }
    }
    const oldHostArr = prev?.hostRefs?.[hid];
    if (occHostListSame(oldHostArr, kept)) {
      out[hid] = hostRefs[hid] = oldHostArr;
    } else {
      out[hid] = hostRefs[hid] = kept;
    }
  }
  st._view = {key: viewKey, baseOcc, baseSnap, occ: out, hostRefs};
  return out;
}
function occSource() {
  tlStoreSyncOwner();
  const st = TIMELINE_STORE, base = occCurrentBase();
  const effMeta = occEffectiveMeta(base);
  const planMore = base.fromFull ? (!st.forecast.planComplete && !!D?.occ_plan_more) : !!D?.occ_plan_more;
  const proj = occProjectionState(effMeta, base.occ, planMore);
  if (proj.allInvalid || proj.allEmpty) {
    if (st.forecast.chunks.length || st.forecast.lastView || st.forecast.planComplete
        || st.coverage.untilH > 0 || st.coverage.planComplete) {
      const keepMeta = st.planMeta && st.planMeta === effMeta ? {
        meta: st.planMeta, gen: st.forecast.gen, dataGen: st.forecast.dataGen,
        planVersion: st.forecast.planVersion, basePlanVer: st.forecast.basePlanVer,
      } : null;
      tlStoreResetPlan({keepLastView: false, bumpReq: true});
      if (keepMeta) {
        st.planMeta = keepMeta.meta;
        st.forecast.gen = keepMeta.gen;
        st.forecast.dataGen = keepMeta.dataGen;
        st.forecast.planVersion = keepMeta.planVersion;
        st.forecast.basePlanVer = keepMeta.basePlanVer;
      }
    }
    return tlStoreMaterialize(base.occ, base.gen, {
      useChunks: false, stripPlans: true, fromFull: base.fromFull,
      days: base.fromFull ? st.history.days : (D.occ_days || 0),
      planVersion: occPlanVersion(effMeta, base.gen),
    });
  }
  if (base.fromFull && base.planComplete) {
    return tlStoreMaterialize(base.occ, base.gen, {
      useChunks: false, stripPlanHosts: proj.stripHosts, fromFull: true,
      days: st.history.days, planVersion: st.forecast.planVersion,
    });
  }
  if (occPlanAligned(base.gen, base.meta)) {
    const merged = tlStoreMaterialize(base.occ, base.gen, {
      useChunks: true, stripPlanHosts: proj.stripHosts, fromFull: base.fromFull,
      days: base.fromFull ? st.history.days : (D.occ_days || 0), planVersion: st.forecast.planVersion,
    });
    if (merged && st.forecast.dataGen != null) {
      const lv = st.forecast.lastView;
      if (!lv || lv.occ !== merged || lv.gen !== st.forecast.dataGen || lv.untilH !== st.forecast.untilH || lv.planVersion !== st.forecast.planVersion) {
        st.forecast.lastView = {
          occ: merged, gen: st.forecast.dataGen, planVersion: st.forecast.planVersion,
          untilH: st.forecast.untilH, until: st.forecast.until, more: st.forecast.more,
          meta: st.planMeta, metaOwner: st.metaOwner,
        };
      }
    }
    return merged;
  }
  // 跨代次刷新或失败期间绝不混拼两代：若当前视窗需要更远未来且存在完整旧视图，则保留健康分量并剔除已失效主机/池的旧 plan
  if (occNeedPlanH() > occBasePlanHours() && st.forecast.lastView?.occ && !base.fromFull) {
    const lvOcc = st.forecast.lastView.occ;
    if (proj.stripHosts.size === 0) return lvOcc;
    const key = [...proj.stripHosts].sort().join(",");
    const sc = st._stripCache;
    if (sc && sc.occMap === lvOcc && sc.liveBaseOcc === base.occ && sc.key === key) return sc.out;
    const out = occStripHostsFromMap(lvOcc, proj.stripHosts, base.occ);
    st._stripCache = {occMap: lvOcc, liveBaseOcc: base.occ, key, out};
    return out;
  }
  return tlStoreMaterialize(base.occ, base.gen, {
    useChunks: false, stripPlanHosts: proj.stripHosts, fromFull: base.fromFull,
    days: base.fromFull ? st.history.days : (D.occ_days || 0),
    planVersion: occPlanVersion(base.meta, base.gen),
  });
}
function occDisplayedGen() {
  const st = TIMELINE_STORE, base = occCurrentBase();
  const planMore = base.fromFull ? (!st.forecast.planComplete && !!D?.occ_plan_more) : !!D?.occ_plan_more;
  const proj = occProjectionState(occEffectiveMeta(base), base.occ, planMore);
  if (proj.allInvalid || proj.allEmpty) return base.gen;
  if (base.fromFull && base.planComplete) return base.gen;
  if (occPlanAligned(base.gen, base.meta)) return st.forecast.dataGen ?? st.forecast.gen ?? base.gen;
  if (occNeedPlanH() > occBasePlanHours() && st.forecast.lastView?.occ && !base.fromFull) {
    return st.forecast.lastView.gen ?? null;
  }
  return base.gen;
}
function occStaleAgeText(oldGen) {
  const oGen = finiteNum(oldGen);
  if (oGen == null) return "";
  const dGen = finiteNum(D.generated);
  if (dGen != null && dGen > oGen) {
    return t("member.home_tl_stale_age", {age: dur(dGen - oGen), ts: tsNear(oGen)});
  }
  return t("member.home_tl_stale_at", {ts: tsNear(oGen)});
}
function occStatusHint() {
  const st = TIMELINE_STORE;
  const proj = occProjectionState(occEffectiveMeta());
  if (proj.hasInvalid) {
    const key = proj.invalidReason === "job_policy" ? "member.home_tl_plan_invalid_policy" : "member.home_tl_plan_invalid";
    return `<span class="sm mut">${esc(t(key))}</span>`;
  }
  const baseDays = D.occ_days || OCC_MAX_DAYS;
  const needDays = occNeedDays();
  const needHist = needDays > baseDays;
  const needFar = occNeedPlanH() > occBasePlanHours();
  if (st.error.full && needHist && (!st.fullOcc || st.history.days < needDays) && (st.error.fullDays || 0) >= needDays) {
    return `<span class="sm mut">${esc(t("member.home_tl_err_days", {n: needDays}))}</span>`;
  }
  const planFailed = needFar && !proj.allEmpty && (
    (st.error.plan && occNeedPlanH() > occCoveredPlanH())
    || (st.error.full && st.forecast.planComplete && !occFullMatchesGen(D.generated))
  );
  if (planFailed) {
    const staleTxt = occStaleAgeText(occDisplayedGen());
    const msg = staleTxt ? t("member.home_tl_err_plan_stale", {stale: staleTxt}) : t("member.home_tl_err_plan");
    return `<span class="sm mut">${esc(msg)}</span>`;
  }
  return "";
}
const occOf = hid => occSource()[hid] || [];
function loadOverviewOcc(days = 7, {force = false} = {}) {
  const reqDays = Math.max(1, Math.min(OCC_MAX_DAYS, Math.ceil(days || 7)));
  const gen = D.generated;
  if (!LIVE) return Promise.resolve(false);
  const who = tlStoreSyncOwner(), st = TIMELINE_STORE, sc = viewScope();
  if (!force && st.inFlight.fullProm && st.inFlight.fullDays >= reqDays && st.inFlight.fullReqGen === gen) return st.inFlight.fullProm;
  const key = `occ:${sc}:${reqDays}`;
  if (!st.fullOcc || st.history.days !== reqDays || st.metaOwner !== who) etagClear(key);
  const seq = ++st.inFlight.fullReq;
  const hadHint = !st.fullOcc || st.history.days < reqDays || !!st.error.full;
  st.inFlight.fullDays = reqDays;
  st.inFlight.fullReqGen = gen;
  const p = (async () => {
    try {
      const res = await etagFetch(withScope(occApiUrl({days: reqDays}), sc), key, {retry: true});
      if (seq !== TIMELINE_STORE.inFlight.fullReq) return false;
      const cur = TIMELINE_STORE;
      if (res.notModified) {
        if (!cur.fullOcc || cur.history.days < reqDays) {
          etagClear(key);
          cur.error.full = t("member.home_tl_err_304_empty");
          cur.error.fullGen = gen;
          cur.error.fullDays = reqDays;
          return false;
        }
        cur.history.gen = gen;
        cur.history.lastAt = Date.now();
        cur.error.full = null;
        cur.error.fullGen = null;
        cur.error.fullDays = 0;
        return hadHint;
      }
      const body = res.body || {};
      const hasRespGen = body.generated != null;
      const respGen = hasRespGen ? body.generated : null;
      const respNum = finiteNum(respGen), dNum = finiteNum(gen);
      // 异常回退防护：服务端返回比当前 D.generated 更老的快照时，绝不覆写较新缓存或伪造成当前代次
      if (respNum != null && dNum != null && respNum < dNum) {
        cur.error.full = t("member.home_tl_err_plan_gen");
        cur.error.fullGen = gen;
        cur.error.fullDays = reqDays;
        return false;
      }
      const bodyOcc = body.occ || {};
      const bodyMeta = (body.occ_meta && typeof body.occ_meta === "object") ? body.occ_meta : null;
      const bodyDays = body.days || reqDays;
      const complete = body.plan_more === false;
      const pVer = occPlanVersion(bodyMeta, respGen ?? gen, body);
      cur.fullOcc = bodyOcc;
      cur.fullMeta = bodyMeta;
      cur.fullColors = body.person_colors || null;
      cur.metaOwner = who;
      cur.coverage.fullDays = bodyDays;
      tlStoreIngestHistory(bodyOcc, {gen: hasRespGen ? respGen : gen, days: bodyDays, lastAt: Date.now(), authoritative: true});
      cur.history.dataGen = respGen;
      cur.history.gen = hasRespGen ? respGen : gen;
      tlStoreIngestRunning(bodyOcc, {gen: hasRespGen ? respGen : gen, lastAt: Date.now()});
      cur.error.full = null;
      cur.error.fullGen = null;
      cur.error.fullDays = 0;
      const bodyProj = occProjectionState(bodyMeta, bodyOcc, !!body.plan_more);
      const prevDExp = occExplicitPlanVersion(D.occ_meta);
      if (bodyProj.allInvalid || bodyProj.allEmpty) {
        tlStoreResetPlan({keepLastView: false, bumpReq: true});
        cur.planMeta = bodyMeta;
        cur.forecast.gen = hasRespGen ? respGen : gen;
        cur.forecast.dataGen = respGen;
        cur.forecast.planVersion = pVer;
        cur.forecast.basePlanVer = prevDExp;
        cur._view = null;
      } else if (complete) {
        // 完整快照已覆盖全量未来推演：原子替换 forecast 并递增 req，作废在途 plan_only 避免回写污染
        tlStoreResetPlan({keepLastView: false, bumpReq: true});
        cur.forecast.planComplete = true;
        cur.forecast.planVersion = pVer;
        cur.forecast.dataGen = respGen;
        cur.forecast.gen = hasRespGen ? respGen : gen;
        cur.forecast.end = finiteNum(body.plan_end);
        cur.forecast.lastAt = Date.now();
        cur.coverage.planComplete = true;
        cur.coverage.end = cur.forecast.end;
        if (bodyProj.hasInvalid) {
          cur.planMeta = bodyMeta;
          cur.forecast.basePlanVer = prevDExp;
        }
      } else {
        cur.planMeta = bodyProj.hasInvalid ? bodyMeta : (cur.forecast.chunks.length ? cur.planMeta : null);
        if (bodyProj.hasInvalid) cur.forecast.basePlanVer = prevDExp;
        cur._view = null;
      }
      tlStoreSyncColors();
      cur.revision++;
      return true;
    } catch (e) {
      if (seq === TIMELINE_STORE.inFlight.fullReq) {
        TIMELINE_STORE.error.full = e.message || String(e);
        TIMELINE_STORE.error.fullGen = gen;
        TIMELINE_STORE.error.fullDays = reqDays;
      }
      return false;
    } finally {
      if (seq === TIMELINE_STORE.inFlight.fullReq) {
        TIMELINE_STORE.inFlight.fullDays = 0;
        TIMELINE_STORE.inFlight.fullProm = null;
      }
    }
  })();
  st.inFlight.fullProm = p;
  return p;
}
function loadOverviewOccPlan(targetH = Infinity, {force = false} = {}) {
  const baseH = occBasePlanHours();
  if (!LIVE || !Number.isFinite(baseH)) return Promise.resolve(false);
  const reqH = Number.isFinite(targetH) ? Math.max(baseH + 1, Math.ceil(targetH)) : Infinity;
  const gen = D.generated;
  const who = tlStoreSyncOwner(), st = TIMELINE_STORE;
  if (!force && st.inFlight.planProm && st.inFlight.planH >= reqH && st.inFlight.planReqGen === gen) return st.inFlight.planProm;
  const base = occCurrentBase();
  const sameGen = occPlanAligned(base.gen, base.meta) && st.forecast.untilH > baseH;
  const fromH = sameGen ? st.forecast.untilH : baseH;
  if (sameGen && fromH >= reqH) return Promise.resolve(false);
  const sc = viewScope();
  const key = `occ-plan:${sc}:${fromH}:${Number.isFinite(reqH) ? reqH : "all"}`;
  if (!sameGen || fromH >= st.forecast.untilH) etagClear(key);
  const seq = ++st.inFlight.planReq;
  const expectedGen = sameGen ? (st.forecast.dataGen ?? base.gen) : base.gen;
  const expectedPlanVer = sameGen ? st.forecast.planVersion : occExplicitPlanVersion(base.meta);
  const needDays = Math.max(1, Math.min(OCC_MAX_DAYS, Math.ceil(occNeedDays() || D.occ_days || 2)));
  st.inFlight.planH = reqH;
  st.inFlight.planReqGen = gen;
  const syncWholeSnapshot = async () => {
    const cur = TIMELINE_STORE;
    const fullDays = Math.max(needDays, cur.fullOcc && cur.forecast.planComplete ? cur.history.days : 0);
    const fullOk = await loadOverviewOcc(fullDays, {force: true});
    if (seq !== TIMELINE_STORE.inFlight.planReq) return fullOk;
    // 未获得覆盖全量的原子快照（失败/异常 304/回退/仍未全量）：保留完整旧视窗，不推进覆盖范围
    TIMELINE_STORE.error.plan = TIMELINE_STORE.error.full || t("member.home_tl_err_plan_gen");
    TIMELINE_STORE.error.planGen = gen;
    return false;
  };
  const p = (async () => {
    try {
      const res = await etagFetch(withScope(occApiUrl({planOnly: true, planFromH: fromH, planUntilH: reqH}), sc), key, {retry: true});
      if (seq !== TIMELINE_STORE.inFlight.planReq) return false;
      const cur = TIMELINE_STORE;
      if (res.notModified) {
        // 仅在已有同代次真实覆盖数据时才视作有效 304；异常空缓存绝不提前推进 untilH 或伪造覆盖范围
        if (sameGen && cur.forecast.chunks.length > 0 && cur.forecast.untilH >= reqH && cur.forecast.dataGen === gen) {
          const hadErr = !!cur.error.plan;
          cur.error.plan = null;
          cur.error.planGen = null;
          cur.forecast.lastAt = Date.now();
          return hadErr;
        }
        etagClear(key);
        cur.error.plan = t("member.home_tl_err_304_empty");
        cur.error.planGen = gen;
        return true;
      }
      const body = res.body || {};
      const respGen = body.generated ?? null;
      const respMeta = (body.occ_meta && typeof body.occ_meta === "object") ? body.occ_meta : null;
      const respExpVer = occExplicitPlanVersion(respMeta, body);
      // 严格校验响应 generated 与显式 plan_version：缺代次或代次/版本不一致一律禁止与旧视图拼接
      if (expectedGen != null && respGen == null) {
        cur.error.plan = t("member.home_tl_err_plan_gen");
        cur.error.planGen = gen;
        return false;
      }
      if (expectedGen != null && respGen !== expectedGen) {
        return await syncWholeSnapshot();
      }
      const respProj = occProjectionState(respMeta, body.occ || {}, !!body.plan_more);
      if (respProj.allInvalid || respProj.allEmpty) {
        const prevDExp = occExplicitPlanVersion(D.occ_meta);
        const effGen = respGen ?? expectedGen;
        tlStoreResetPlan({keepLastView: false, bumpReq: false});
        cur.planMeta = respMeta;
        cur.forecast.gen = effGen;
        cur.forecast.dataGen = effGen;
        cur.forecast.planVersion = occPlanVersion(respMeta, effGen, body);
        cur.forecast.basePlanVer = prevDExp;
        cur.metaOwner = who;
        cur._view = null;
        cur.revision++;
        return true;
      }
      // 无论是续拉还是首段，只要响应显式 plan_version 与期望不一致即整窗重拉，避免写入旧版引发无限重拉风暴
      if (expectedPlanVer != null && respExpVer != null && respExpVer !== expectedPlanVer) {
        return await syncWholeSnapshot();
      }
      const effGen = respGen ?? expectedGen;
      const effGenNum = finiteNum(effGen);
      const chunkFrom = finiteNum(body.plan_from) ?? ((effGenNum ?? finiteNum(D.generated) ?? 0) + fromH * 3600);
      const baseUntil = !base.fromFull ? finiteNum(D.occ_plan_until) : null;
      // 缺口防护：若返回分段起点与已有上界之间存在 >1s 缺口，不拼接也不推进覆盖范围，改为整视窗重拉
      if ((sameGen && Number.isFinite(cur.forecast.until) && chunkFrom > cur.forecast.until + 1)
          || (!sameGen && baseUntil != null && chunkFrom > baseUntil + 1)) {
        return await syncWholeSnapshot();
      }
      const hasMore = !!body.plan_more;
      const chunkUntil = finiteNum(body.plan_until) ?? (hasMore ? NaN : Infinity);
      if (hasMore && !Number.isFinite(chunkUntil)) {
        cur.error.plan = t("member.home_tl_err_plan_gen");
        cur.error.planGen = gen;
        return false;
      }
      const nextUntilH = hasMore
        ? (effGenNum != null ? Math.floor((chunkUntil - effGenNum) / 3600) : reqH)
        : Infinity;
      if (hasMore && nextUntilH <= fromH) {
        cur.error.plan = t("member.home_tl_err_plan_gen");
        cur.error.planGen = gen;
        return false;
      }
      const chunk = {from: chunkFrom, until: chunkUntil, occ: body.occ || {}};
      const nextPlanVer = occPlanVersion(respMeta, effGen, body);
      cur.forecast.chunks = sameGen ? [...cur.forecast.chunks, chunk] : [chunk];
      cur.forecast.person_colors = sameGen
        ? {...(cur.forecast.person_colors || {}), ...(body.person_colors || {})}
        : (body.person_colors || null);
      cur.forecast.more = hasMore;
      cur.forecast.untilH = nextUntilH;
      cur.forecast.until = hasMore ? chunkUntil : Infinity;
      const pe = finiteNum(body.plan_end);
      cur.forecast.end = pe != null ? pe : (sameGen ? cur.forecast.end : null);
      cur.forecast.gen = effGen;
      cur.forecast.dataGen = effGen;
      cur.forecast.planVersion = nextPlanVer;
      cur.forecast.lastAt = Date.now();
      cur.coverage.untilH = nextUntilH;
      cur.coverage.until = cur.forecast.until;
      cur.coverage.more = hasMore;
      cur.coverage.end = cur.forecast.end;
      cur.planMeta = respMeta;
      cur.metaOwner = who;
      cur.error.plan = null;
      cur.error.planGen = null;
      cur._view = null;
      tlStoreSyncColors();
      cur.revision++;
      return true;
    } catch (e) {
      if (seq === TIMELINE_STORE.inFlight.planReq) {
        TIMELINE_STORE.error.plan = e.message || String(e);
        TIMELINE_STORE.error.planGen = gen;
      }
      return false;
    } finally {
      if (seq === TIMELINE_STORE.inFlight.planReq) {
        TIMELINE_STORE.inFlight.planH = 0;
        TIMELINE_STORE.inFlight.planProm = null;
      }
    }
  })();
  st.inFlight.planProm = p;
  return p;
}
function ensureOverviewOcc(range = null) {
  if (!LIVE || !TLH) return;     // 拖着往前或往后看超出首屏覆盖窗时立刻按需拉取（#650/#1253），不等松手
  tlStoreSyncOwner();
  const st = TIMELINE_STORE, gen = D.generated;
  const base = D.occ_days;
  const baseH = occBasePlanHours();
  const needH = Number.isFinite(baseH) ? occNeedPlanH(range) : baseH;
  const needFar = Number.isFinite(baseH) && needH > baseH;
  const proj = occProjectionState(occEffectiveMeta());
  const planBlocked = proj.allInvalid || proj.allEmpty;
  if (base != null && base < OCC_MAX_DAYS) {
    const need = occNeedDays();
    const refreshFullComplete = !planBlocked && !!(st.fullOcc && st.forecast.planComplete && (needFar || need > base) && !occFullMatchesGen(gen));
    const wantDays = refreshFullComplete ? Math.max(need, st.history.days) : need;
    if ((need > base || refreshFullComplete)
        && !(st.fullOcc && st.history.days >= wantDays && occFullMatchesGen(gen))
        && !(st.error.full && st.error.fullGen === gen && (st.error.fullDays || 0) >= wantDays)
        && !(st.inFlight.fullProm && st.inFlight.fullDays >= wantDays && st.inFlight.fullReqGen === gen)) {
      loadOverviewOcc(wantDays).then(changed => {
        if ((changed || TIMELINE_STORE.error.full) && TLH) drawTimeline();     // 拖着时也马上画上（#650）
      });
    }
  }
  if (!planBlocked && Number.isFinite(baseH) && !(st.fullOcc && st.forecast.planComplete)) {
    if (needH > occCoveredPlanH()
        && !(st.error.plan && st.error.planGen === gen)
        && !(st.inFlight.planProm && st.inFlight.planH >= needH && st.inFlight.planReqGen === gen)) {
      loadOverviewOccPlan(needH).then(changed => {
        if ((changed || TIMELINE_STORE.error.plan) && TLH) drawTimeline();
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
  all: () => {
    const hs = TLH?.hs || [], xs = tlOccItems(TLH), now = D.generated;
    let minT0 = Infinity, maxT1 = -Infinity;
    for (let i = 0; i < xs.length; i++) {
      const x = xs[i];
      if (!x) continue;
      if (typeof x.t0 === "number" && Number.isFinite(x.t0) && x.t0 < minT0) minT0 = x.t0;
      const e = occEnd(x, now);
      if (typeof e === "number" && Number.isFinite(e) && e > maxT1) maxT1 = e;
    }
    const ends = [];
    if (maxT1 !== -Infinity) ends.push(maxT1);
    for (let i = 0; i < hs.length; i++) {
      const exp = expiryOf(hs[i], now)?.t;
      if (exp) ends.push(exp);
    }
    const pe = finiteNum(TIMELINE_STORE.forecast.end) ?? finiteNum(D.occ_plan_end);     // 「全部」也包住主机到期截止线、池待领与未拉取最远推演终点（#1253）
    if (pe != null) ends.push(pe);
    return tlSpan(minT0 !== Infinity ? [minT0] : [], ends);
  },
  near: () => tlOccItems(TLH).map(x => [x.t0, occEnd(x, D.generated), x.st === "run" || x.st === "plan"])});
function tlPoolWaitRowObj(p, sep, grp, inWin, farLine, farEnvKey, vpDataRev, poolRes = null) {
  const {xs, entry} = poolRes || occPoolRows(occOf(p.host_id), p.id);
  const view = occGetFarView(entry, D.generated, OCC_OTHER_LAY, "other", farEnvKey);
  inWin(entry, view);
  return {key: `pool:${p.id}`, h: view.lay.h, gap: 0, sep, grp: grp ? `pool:${p.id}` : "", grpCls: "pool-wait",
    draw: (y, hh, c) => poolWaitRow(p, view, y, hh, c, farLine, vpDataRev, entry.rev),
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
  if (k === "__other__") return t("member.home_tl_legend_other");
  if (k.startsWith("__person__:")) return k.slice("__person__:".length);
  return projName(k, {always: true, plain: true}).trim();
}
function tlLegendTip(k, locked) {
  const tail = t(locked ? "member.home_tl_tip_locked" : "member.home_tl_tip_hover");
  if (k === "__other__") return `${t("member.home_tl_legend_other")}${tail}`;
  if (k.startsWith("__person__:")) return `${k.slice("__person__:".length)}${tail}`;
  return `${k} · ${t(isSelfProject(k) ? "member.home_tl_my_proj" : "member.home_tl_proj")}${tail}`;
}
function tlLegendHtml(ordered) {
  const active = tlActiveFocusKey();
  return ordered.map(k => {
    const self = k !== "__other__" && !k.startsWith("__person__:") && isSelfProject(k);
    const locked = TL_FOCUS.locked === k, on = active === k, dim = !!active && !on;
    const cls = `tl-leg-btn${self ? " self" : ""}${locked ? " locked" : ""}${on ? " on" : ""}${dim ? " dim" : ""}`;
    let inner = "";
    if (k === "__other__") {
      inner = `<span class="tl-oth-leg">${tlSw(jobBar("done", false, 0, 1, 22, 10, "var(--muted)", 0, "", true))}</span><span>${esc(t("member.home_tl_legend_other"))}</span>`;
    } else if (k.startsWith("__person__:")) {
      const nm = k.slice("__person__:".length);
      inner = `<span class="dot" style="background:${personColor(nm)}"></span><span>${esc(nm)}</span>`;
    } else {
      inner = `<span class="dot" style="background:${color(k)}"></span><span>${esc(tlLegendLabel(k))}</span>${self ? `<span class="tl-me-tag">${esc(t("member.home_tl_me_tag"))}</span>` : ""}`;
    }
    return `<button type="button" class="${cls}" data-tlf="${esc(k)}" aria-pressed="${locked ? "true" : "false"}" ${tip(tlLegendTip(k, locked))}>${inner}</button>`;
  }).join("");
}
function tlApplyFocus({fromDraw = false} = {}) {
  const active = tlActiveFocusKey();
  const box = document.getElementById("tlbox");
  if (box) {
    const hadBoxFocus = !!box._tlFocusActive;
    if (active || hadBoxFocus || !fromDraw) {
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
      box._tlFocusActive = active || null;
    } else if (box.classList?.contains?.("tl-focusing")) {
      box.classList.remove("tl-focusing");
      box.removeAttribute("data-tl-focus");
    }
  }
  const lg = document.getElementById("tllegend");
  if (lg) {
    const hadLgFocus = !!lg._tlFocusActive;
    if (active || hadLgFocus || !fromDraw) {
      for (const btn of lg.querySelectorAll?.("[data-tlf]") || []) {
        const k = btn.dataset.tlf || "";
        const locked = TL_FOCUS.locked === k, on = active === k;
        btn.classList.toggle("locked", locked);
        btn.classList.toggle("on", on);
        btn.classList.toggle("dim", !!active && !on);
        btn.setAttribute("aria-pressed", locked ? "true" : "false");
        btn.setAttribute("data-tip", tlLegendTip(k, locked));
      }
      lg._tlFocusActive = active || null;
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
function tlCollectWinEntry(entry, view, t0, t1, used, preSeen) {
  const hits = queryIvIndex(entry.ivIdx, t0, t1);
  for (let i = 0; i < hits.length; i++) used.add(tlLegendKey(hits[i].item ?? hits[i]));
  if (view) {
    const nearHits = view.nearIdx === entry.ivIdx ? hits : queryIvIndex(view.nearIdx, t0, t1);
    for (let i = 0; i < nearHits.length; i++) occCollectSeen(nearHits[i], preSeen, {isSelf: isSelfOcc});
    if (view.aggIdx && queryIvIndex(view.aggIdx, t0, t1).length) preSeen.add("occ_far");
  }
  return hits.length > 0;
}
function drawTimeline() {
  const box = document.getElementById("tlbox"); if (!box?.clientWidth || !TLH) return;
  tlBind(box); tlFrame();
  const {pGroups, showPoolFilter, grpKey, pool, visHs, hostRows, canHideIdle, hideIdle} = tlVisibleState(TLH.hs, TLH.showHost);
  TL_POOL = pool;
  const visPools = TLH.showHost ? tlVisiblePools(showPoolFilter ? TL_POOL : "") : [];
  const poolEntries = new Map(visPools.map(p => [p.id, occPoolRows(occOf(p.host_id), p.id)]));
  const poolById = new Map(visPools.map(p => [p.id, p]));
  const placedPools = new Set();
  const lastIdxByPool = new Map();
  visHs.forEach((h, idx) => { if (h.pool_id) lastIdxByPool.set(h.pool_id, idx); });
  const range = tlRange(), {t0, t1} = range, rows = [], used = new Set(), preSeen = new Set();
  ensureOverviewOcc(range);
  const now = D.generated, farEnvKey = tlFarEnvKey(now);
  const vpDataRev = `${TL_FAR}|${farEnvKey}`;
  const inWin = (entry, view = null) => tlCollectWinEntry(entry, view, t0, t1, used, preSeen);
  const farCutoff = Number.isFinite(now) ? now + TL_FAR_HORIZON_S : Infinity;
  let hasFarPlan = false;
  hostRows.forEach(({oc, gs}) => {
    if (hasFarPlan) return;
    for (const g of gs) if (oc.cardEntry(g.i).hasFarPlan) { hasFarPlan = true; return; }
    if (oc.cpuEntry.hasFarPlan) hasFarPlan = true;
  });
  if (!hasFarPlan) for (const pe of poolEntries.values()) if (pe.entry.hasFarPlan) { hasFarPlan = true; break; }
  let idleCount = 0, hiddenIdle = 0, farLineUsed = false;
  const grp = TLH.showHost;
  const sep = visHs.length > 1 || visPools.length > 0;     // 多台主机或含池待领行时每组第一行上面画淡分隔线
  hostRows.forEach(({h, oc, gs, cpu}, idx) => {
    let first = true;
    const hGrp = grp ? h.id : "", hCls = h.online === false ? "off" : "";
    for (const g of gs) {
      const entry = oc.cardEntry(g.i);
      const view = occGetFarView(entry, now, OCC_CARD_LAY, "card", farEnvKey);
      const active = inWin(entry, view);     // 多卡任务每张卡各画一条，各自分道
      const key = `card:${h.id}:${g.i}`;
      if (canHideIdle && !active && !TL.lk?.rows.has(key)) {
        idleCount++;
        if (hideIdle) { hiddenIdle++; continue; }
      }
      const farLine = TL_FAR === "agg" && view.hasFar && t1 > farCutoff ? (farLineUsed ? "line" : (farLineUsed = true, "label")) : "";
      const isFirst = first;
      rows.push({key, h: view.lay.h, gap: 0, sep: sep && isFirst, grp: hGrp, grpCls: hCls, draw: (y, hh, c) => cardRow(h, g, view, y, hh, c, farLine, vpDataRev, entry.rev), lab: (y, hh, c) => cardLab(h, g, y, hh, c, isFirst)});
      first = false;
    }
    if (cpu.length) {
      const entry = oc.cpuEntry, view = occGetFarView(entry, now, OCC_CARD_LAY, "card", farEnvKey);
      inWin(entry, view);
      const key = `cpu:${h.id}`;
      const farLine = TL_FAR === "agg" && view.hasFar && t1 > farCutoff ? (farLineUsed ? "line" : (farLineUsed = true, "label")) : "";
      const isFirst = first;
      rows.push({key, h: view.lay.h, gap: 0, sep: sep && isFirst, grp: hGrp, grpCls: hCls, draw: (y, hh, c) => cardRow(h, null, view, y, hh, c, farLine, vpDataRev, entry.rev), lab: (y, hh, c) => cardLab(h, null, y, hh, c, isFirst)});
    }
    if (h.pool_id && lastIdxByPool.get(h.pool_id) === idx && poolById.has(h.pool_id)) {
      const p = poolById.get(h.pool_id), pRes = poolEntries.get(p.id);
      const pFar = TL_FAR === "agg" && t1 > farCutoff && pRes?.entry.hasFarPlan
        ? (farLineUsed ? "line" : (farLineUsed = true, "label")) : "";
      rows.push(tlPoolWaitRowObj(p, sep, grp, inWin, pFar, farEnvKey, vpDataRev, pRes));
      placedPools.add(p.id);
    }
  });
  for (const p of visPools) {
    if (!placedPools.has(p.id)) {
      const pRes = poolEntries.get(p.id);
      const pFar = TL_FAR === "agg" && t1 > farCutoff && pRes?.entry.hasFarPlan
        ? (farLineUsed ? "line" : (farLineUsed = true, "label")) : "";
      rows.push(tlPoolWaitRowObj(p, sep && rows.length > 0, grp, inWin, pFar, farEnvKey, vpDataRev, pRes));
    }
  }
  if (!tlBusy()) {
    if (TL_FOCUS.locked && !used.has(TL_FOCUS.locked)) TL_FOCUS.locked = null;
    if (TL_FOCUS.hover && !used.has(TL_FOCUS.hover)) TL_FOCUS.hover = null;
  }
  const ctl = document.getElementById("tlctl");
  if (ctl) {
    const pflt = showPoolFilter
      ? `<div class="seg" role="group" aria-label="${esc(t("member.home_tl_pool_filter_aria"))}"><button type="button" data-tlpool="" class="${!TL_POOL ? "on" : ""}">${esc(t("member.home_log_days_all"))}</button>`
        + pGroups.map(g => `<button type="button" data-tlpool="${esc(grpKey(g))}" class="${TL_POOL === grpKey(g) ? "on" : ""}">${esc(g.label)}</button>`).join("") + `</div>` : "";
    const farSeg = hasFarPlan
      ? `<div class="seg tl-far-seg" role="group" aria-label="${esc(t("member.home_tl_far_aria"))}">`
        + `<button type="button" data-tl-far-mode="agg" class="${TL_FAR !== "detail" ? "on" : ""}" aria-pressed="${TL_FAR !== "detail"}">${esc(t("member.home_tl_far_agg"))}</button>`
        + `<button type="button" data-tl-far-mode="detail" class="${TL_FAR === "detail" ? "on" : ""}" aria-pressed="${TL_FAR === "detail"}">${esc(t("member.home_tl_far_detail"))}</button></div>` : "";
    const idleBtn = !TLH.showHost && canHideIdle && idleCount > 0
      ? (hideIdle ? `<button type="button" class="lnk sm" data-tlidle aria-pressed="true">${esc(t("member.home_tl_idle_hidden_btn", {n: hiddenIdle}))}</button>`
        : `<button type="button" class="lnk sm" data-tlidle aria-pressed="false">${esc(t("member.home_tl_idle_hide_btn", {n: idleCount}))}</button>`)
      : TLH.showHost && canHideIdle && hideIdle && hiddenIdle > 0
      ? `<span class="sm mut">${esc(t("member.home_tl_idle_hidden_note", {n: hiddenIdle}))}</span>` : "";
    const occHint = occStatusHint();
    const h = pflt + farSeg + idleBtn + occHint;
    if (ctl._tlh !== h) ctl.innerHTML = ctl._tlh = h;     // 拖着时每帧都画：没变不写
  }
  const stuckEl = document.getElementById("tlstuck");
  const horizonEl = document.getElementById("tlhorizon");
  if (stuckEl || horizonEl) {
    const stuckPools = TLH.showHost
      ? (D.pool?.pools || []).filter(p => !showPoolFilter || !TL_POOL || (TL_POOL !== "__other__" && p.id === TL_POOL))
      : [];
    const {warn: stuckWarn, horizon: stuckHorizon} = splitTimelineStuck(
      collectTimelineStuck(visHs, stuckPools, {selfOnly: !!(TLH.showHost && LIVE && ME)}),
    );
    const syncBar = (el, list, horizon) => {
      if (!el) return;
      const sh = tlStuckBarHtml(list, {horizon});
      const stTip = list.map(x => x.tipLine).join("\n");
      if (el._tlh !== sh || el._tlt !== stTip) {
        el.innerHTML = el._tlh = sh;
        el._tlt = stTip;
        if (stTip) el.setAttribute("data-tip", stTip);
        else el.removeAttribute("data-tip");
      }
    };
    syncBar(stuckEl, stuckWarn, false);
    syncBar(horizonEl, stuckHorizon, true);
  }
  const metaEl = document.getElementById("tlmeta");
  if (metaEl) {
    const mh = tlMetaBarHtml(visHs, range, D.generated);
    if (metaEl._tlh !== mh) metaEl.innerHTML = metaEl._tlh = mh;
  }
  const marks = [...new Map(D.projects.flatMap(p => p.markers || []).map(m => [m.label + m.ts, m])).values()];
  const hasOmittedCpu = visHs.some(h => h.occ_cpu_omitted) && !TIMELINE_STORE.fullOcc && LIVE;
  const emptyText = !rows.length
    ? (!hiddenIdle && hasOmittedCpu
      ? (TIMELINE_STORE.inFlight.fullDays > 0 ? t("member.home_tl_loading_days_full", {n: TIMELINE_STORE.inFlight.fullDays}) : TIMELINE_STORE.error.full ? t("member.home_tl_err_days", {n: TIMELINE_STORE.error.fullDays || occNeedDays() || 7}) : t("member.home_tl_empty_48h"))
      : t("common.tl_empty_window"))
    : "";
  const more = !rows.length && hiddenIdle
    ? `<div class="empty">${esc(t("member.home_tl_empty_idle_hidden", {n: hiddenIdle}))}<button type="button" class="lnk" data-tlidle>${esc(t("member.home_tl_click_expand"))}</button></div>`
    : "";
  const orderedUsed = tlLegendOrder([...used]);
  const firstKey = orderedUsed.find(p => p !== "__other__");
  const firstCol = !firstKey ? "var(--faint)"
    : firstKey.startsWith("__person__:") ? personColor(firstKey.slice("__person__:".length)) : color(firstKey);
  const firstSelfKey = orderedUsed.find(p => p !== "__other__" && !p.startsWith("__person__:") && isSelfProject(p));
  const selfCol = firstSelfKey ? color(firstSelfKey) : firstCol;
  tlShow(box, rows, {markers: marks, sepGap: grp ? 6 : 5, grpBar: grp, lw: grp ? (box.clientWidth < 600 ? 90 : 124) : 0, more, emptyText, virtual: true, seen: preSeen,
    items: () => [...occItems(firstCol, "", selfCol), occFarLegend(firstCol), occGapLegend(), expiryLegend()]});
  const lg = document.getElementById("tllegend");
  if (lg) {
    tlBindLegend(lg);
    if (MORPH_OK) {
      const sig = orderedUsed.map(k => `${k}:${k === "__other__" ? "" : k.startsWith("__person__:") ? personColor(k.slice("__person__:".length)) : `${color(k)}:${tlLegendLabel(k)}:${isSelfProject(k) ? 1 : 0}`}`).join("|");
      if (lg._tlsig !== sig) { lg.innerHTML = tlLegendHtml(orderedUsed); lg._tlsig = sig; lg._tlFocusActive = tlActiveFocusKey(); }
    } else {
      const lgh = tlLegendHtml(orderedUsed);
      if (lg._tlh !== lgh) { lg.innerHTML = lg._tlh = lgh; lg._tlFocusActive = tlActiveFocusKey(); }
    }
  }
  tlApplyFocus({fromDraw: true});
}
// 单次遍历建立按 GPU 分组与 CPU 的索引（#1625），并按行内容复用上一版轨道分配与行高（粘性 tlPack 抑制轮询纵跳）
function occIndexByCard(oc) {
  const cpuRaw = [], byCard = new Map();
  for (const x of oc || []) {
    if (isCpuOcc(x)) { cpuRaw.push(x); continue; }
    const gs = x.g;
    if (gs.length === 1) {
      const gi = gs[0];
      if (typeof gi === "number" && Number.isInteger(gi) && gi >= 0) {
        let list = byCard.get(gi);
        if (!list) byCard.set(gi, list = []);
        list.push(x);
      }
      continue;
    }
    const seen = new Set();
    for (const gi of gs) {
      if (typeof gi !== "number" || !Number.isInteger(gi) || gi < 0 || seen.has(gi)) continue;
      seen.add(gi);
      let list = byCard.get(gi);
      if (!list) byCard.set(gi, list = []);
      list.push(x);
    }
  }
  return {cpuRaw, byCard};
}
function occSameRawRow(a, b) {
  if (a === b) return true;
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) if (!occItemEq(a[i], b[i])) return false;
  return true;
}
const occIsOpenRun = x => occIsRun(x) && tlNum(x.t1) == null;
function occBuildStickyRow(cacheMap, rowKey, rawItems, layOpt, hostId) {
  const prev = cacheMap.get(rowKey);
  const now = TL?.cfg?.now?.() ?? D?.generated ?? 0;
  const len = rawItems.length;
  const first = len ? rawItems[0] : null;
  const last = len ? rawItems[len - 1] : null;
  if (prev && prev.raw === rawItems && prev.rawLen === len && prev.rawFirst === first && prev.rawLast === last && (!prev.hasOpenRun || prev.now === now)) return prev;
  const hasOpenRun = rawItems.some(occIsOpenRun);
  if (prev && occSameRawRow(prev.raw, rawItems) && (!hasOpenRun || prev.now === now)) {
    prev.raw = rawItems;
    prev.rawLen = len;
    prev.rawFirst = first;
    prev.rawLast = last;
    prev.hasOpenRun = hasOpenRun;
    return prev;
  }
  const xs = rawItems.map(x => occToTimelineTask(x, {rowKey, host: hostId, generatedAt: now}));
  const nextTracks = new Map();
  const total = xs.length ? tlPack(xs, {prevTracks: prev?.tracksByKey, outTracks: nextTracks, keyOf: occStickyTrackKey}) : 1;
  const ivIdx = buildIvIndex(xs, IV_SHORT_SPAN, {rangeFn: x => tlTaskRange(x, now), keepZero: true});
  const hasFarPlan = xs.some(x => isFarPlanTask(x, now));
  const entry = {
    rev: ++TIMELINE_STORE.entryRev,
    raw: rawItems, rawLen: len, rawFirst: first, rawLast: last,
    xs, lay: tlRowLayout(total, layOpt), tracksByKey: nextTracks,
    hasOpenRun, hasFarPlan, now, ivIdx, farKey: "", farView: null,
  };
  cacheMap.set(rowKey, entry);
  return entry;
}
function occRows(oc, hid = "") {
  tlStoreSyncOwner();
  const arr = oc || [], len = arr.length;
  const first = len ? arr[0] : null, last = len ? arr[len - 1] : null;
  const visVer = TIMELINE_STORE.visibilityVersion;
  const hic = TIMELINE_STORE.hostIndexCache;
  let idxHit = hic.get(hid);
  if (!idxHit || idxHit.oc !== arr || idxHit.len !== len || idxHit.first !== first || idxHit.last !== last || idxHit.visVer !== visVer) {
    const {cpuRaw, byCard} = occIndexByCard(arr);
    idxHit = {oc: arr, len, first, last, visVer, cpuRaw, byCard, emptyArr: []};
    hic.set(hid, idxHit);
  }
  const rc = TIMELINE_STORE.rowCache;
  const cpuEntry = occBuildStickyRow(rc, `cpu:${hid}`, idxHit.cpuRaw, OCC_CARD_LAY, hid);
  const cardMemo = new Map();
  const cardEntry = i => {
    let hit = cardMemo.get(i);
    if (!hit) {
      hit = occBuildStickyRow(rc, `card:${hid}:${i}`, idxHit.byCard.get(i) || idxHit.emptyArr, OCC_CARD_LAY, hid);
      cardMemo.set(i, hit);
    }
    return hit;
  };
  return {
    cpu: cpuEntry.xs,
    cpuLay: cpuEntry.lay,
    cpuTracks: cpuEntry.tracksByKey,
    cpuEntry,
    cardEntry,
    card: i => {
      const entry = cardEntry(i);
      return {xs: entry.xs, lay: entry.lay, tracksByKey: entry.tracksByKey};
    },
  };
}
// 算力池待领泳道：g=[] 表示未定位具体卡号/落机，绝不走物理机 CPU 行判定；多条重叠时段按 OCC_OTHER_LAY 错行分道
function occPoolRows(oc, pid = "") {
  tlStoreSyncOwner();
  const entry = occBuildStickyRow(TIMELINE_STORE.poolRowCache, `pool:${pid}`, oc || [], OCC_OTHER_LAY, pid);
  return {xs: entry.xs, lay: entry.lay, tracksByKey: entry.tracksByKey, entry};
}
function occGetFarView(entry, now, layOpt, layOptId, envKey) {
  if (TL_FAR !== "agg" || !Number.isFinite(now) || !entry.hasFarPlan) {
    return {nearTasks: entry.xs, aggs: [], lay: entry.lay, hasFar: entry.hasFarPlan, nearIdx: entry.ivIdx, aggIdx: null};
  }
  const key = `${envKey}|${layOptId}`;
  if (entry.farKey === key && entry.farView) return entry.farView;
  const rawView = buildFarHorizonRow(entry.xs, entry.lay, now, layOpt);
  const nearIdx = rawView.nearTasks === entry.xs
    ? entry.ivIdx
    : buildIvIndex(rawView.nearTasks, IV_SHORT_SPAN, {rangeFn: x => tlTaskRange(x, now), keepZero: true});
  const aggIdx = rawView.aggs.length ? buildIvIndex(rawView.aggs, IV_SHORT_SPAN, {keepZero: true}) : null;
  const view = {...rawView, nearIdx, aggIdx};
  entry.farKey = key;
  entry.farView = view;
  return view;
}
// 远景（> now + 12h）未来预测分级聚合（#1625）：默认按资源行连续忙段聚合成占比色条占位块，避免虚假精确落卡
function isFarPlanTask(task, now = D.generated) {
  const raw = task?.item ?? task;
  if (!raw || raw.st !== "plan" || !Number.isFinite(now)) return false;
  const r = tlTaskRange(task, now);
  return r.t0 != null && r.t1 != null && r.t1 > r.t0 && r.t0 >= now + TL_FAR_HORIZON_S;
}
function tlMergedBusyDur(ivs) {
  if (!ivs.length) return 0;
  const ord = [...ivs].sort((a, b) => (a[0] - b[0]) || (a[1] - b[1]));
  let s0 = ord[0][0], s1 = ord[0][1], sum = 0;
  for (let i = 1; i < ord.length; i++) {
    if (ord[i][0] <= s1) s1 = Math.max(s1, ord[i][1]);
    else { sum += s1 - s0; s0 = ord[i][0]; s1 = ord[i][1]; }
  }
  return sum + (s1 - s0);
}
function occFarLegend(col = "var(--faint)") {
  return [
    "occ_far",
    t("member.home_tl_leg_far"),
    tlSw(`<rect x="1" y="1" width="20" height="10" rx="2" fill="${col}" fill-opacity=".18" stroke="var(--muted)" stroke-dasharray="3 2"/><rect x="2" y="8" width="10" height="2" rx="1" fill="${col}"/><rect x="13" y="8" width="7" height="2" rx="1" fill="var(--muted)"/>`),
    t("member.home_tl_leg_far_tip"),
  ];
}
function buildFarHorizonRow(xs, lay, now, layOpt) {
  const nearTasks = [], farRaw = [];
  for (const task of xs || []) {
    if (isFarPlanTask(task, now)) {
      const r = tlTaskRange(task, now);
      if (r.t0 != null && r.t1 != null) farRaw.push({task, t0: r.t0, t1: r.t1});
    } else {
      nearTasks.push(task);
    }
  }
  if (!farRaw.length) return {nearTasks: xs || [], aggs: [], lay, hasFar: false};
  farRaw.sort((a, b) => (a.t0 - b.t0) || (a.t1 - b.t1));
  const spans = [];
  for (const it of farRaw) {
    const prev = spans[spans.length - 1];
    if (prev && it.t0 <= prev.t1 + TL_FAR_GAP_S) {
      prev.t1 = Math.max(prev.t1, it.t1);
      prev.items.push(it);
    } else {
      spans.push({t0: it.t0, t1: it.t1, items: [it]});
    }
  }
  const aggs = spans.map(sp => {
    const byKey = new Map();
    let hasOverrun = false, hasRough = false, hasPoolPlan = false;
    const ivs = [];
    for (const it of sp.items) {
      const raw = it.task.item ?? it.task;
      ivs.push([it.t0, it.t1]);
      if (it.task.estKind === "overrun") hasOverrun = true;
      else if (it.task.estKind === "rough") hasRough = true;
      if (it.task.state === "pool_plan") hasPoolPlan = true;
      const lk = tlLegendKey(raw);
      const isAnon = lk === "__other__";
      const isPers = lk.startsWith("__person__:");
      const self = !isAnon && !isPers && isSelfProject(lk);
      const col = isAnon ? "var(--muted)" : isPers ? personColor(lk.slice("__person__:".length)) : color(lk);
      const label = tlLegendLabel(lk);
      const g = byKey.get(lk);
      const d = Math.max(0, it.t1 - it.t0);
      if (g) { g.count++; g.dur += d; }
      else byKey.set(lk, {key: lk, label, color: col, count: 1, dur: d, anon: isAnon, self});
    }
    const groups = [...byKey.values()].sort((a, b) => (b.dur - a.dur) || (a.self === b.self ? 0 : a.self ? -1 : 1));
    const totalDur = groups.reduce((s, g) => s + g.dur, 0) || 1;
    return {
      t0: sp.t0, t1: sp.t1, count: sp.items.length,
      busyDur: tlMergedBusyDur(ivs), spanDur: Math.max(0, sp.t1 - sp.t0),
      totalDur, groups, keys: groups.map(g => g.key),
      hasOverrun, hasRough, hasPoolPlan, track: -1,
    };
  });
  // 若有跨越 +12h 的近景任务与远景聚合块在时间上重叠，单独分配不冲突的轨道；否则占满行高居中绘制
  const nearRanges = nearTasks.map(task => ({k: task.k || 0, r: tlTaskRange(task, now)})).filter(x => x.r.t0 != null && x.r.t1 != null);
  let maxTrack = 0;
  for (let i = 0; i < nearTasks.length; i++) {
    const k = nearTasks[i].k || 0;
    if (k > maxTrack) maxTrack = k;
  }
  let anyOverlap = false;
  for (const agg of aggs) {
    const busyTracks = new Set();
    for (const nr of nearRanges) {
      if (nr.r.t1 > agg.t0 + 1 && agg.t1 > nr.r.t0 + 1) busyTracks.add(nr.k);
    }
    if (!busyTracks.size) { agg.track = -1; continue; }
    anyOverlap = true;
    let k = 0;
    while (busyTracks.has(k)) k++;
    agg.track = k;
    if (k > maxTrack) maxTrack = k;
  }
  const outLay = anyOverlap ? tlRowLayout(Math.max(lay.total || 1, maxTrack + 1), layOpt)
    : nearTasks.length ? tlRowLayout(Math.max(1, maxTrack + 1), layOpt)
    : tlRowLayout(1, layOpt);
  // 轨道封顶（outLay.over）时，把落入末轨或超封顶轨的远景聚合块交回 nearTasks 参与统一 tlOverflow 溢出聚合，
  // 绝不硬压到末轨覆盖仍在运行的近景任务或截获悬停（#1625 R1）
  const freeAggs = [], mergedNear = [...nearTasks];
  for (const agg of aggs) {
    if (agg.track >= 0 && outLay.over && agg.track >= outLay.n - 1) {
      const raw = {st: "plan", t0: agg.t0, t1: agg.t1, _farAgg: agg, p: agg.groups.length === 1 && !agg.groups[0].anon && !agg.keys[0].startsWith("__person__:") ? agg.keys[0] : null};
      mergedNear.push(makeTimelineTask({
        key: `far:${agg.t0}:${agg.t1}:${agg.count}`,
        id: tlFarLabel(agg),
        project: raw.p,
        lane: "",
        host: "",
        name: tlFarLabel(agg),
        state: "queued",
        plannedStart: agg.t0,
        plannedEnd: agg.t1,
        source: "occ",
        generatedAt: now,
        k: outLay.n - 1,
        item: raw,
      }));
    } else {
      freeAggs.push(agg);
    }
  }
  return {nearTasks: mergedNear, aggs: freeAggs, lay: outLay, hasFar: true};
}
function tlFarLabel(agg) {
  const single = agg.groups.length === 1, dom = agg.groups[0];
  return single
    ? t("member.home_tl_far_lbl_one", {who: dom.label, n: agg.count, dur: dur(agg.busyDur)})
    : t("member.home_tl_far_lbl", {n: agg.count, dur: dur(agg.busyDur)});
}
function tlFarTip(agg) {
  const lines = [
    t("member.home_tl_far_tip_head", {t0: ts(agg.t0), t1: ts(agg.t1)}),
    t("member.home_tl_far_tip_sum", {n: agg.count, dur: dur(agg.busyDur), span: dur(agg.spanDur)}),
  ];
  for (const g of agg.groups.slice(0, 8)) {
    lines.push(t("member.home_tl_far_tip_item", {who: g.label, n: g.count, dur: dur(g.dur)}));
  }
  if (agg.groups.length > 8) lines.push(t("common.occ_more_tail", {n: agg.groups.length - 8}));
  const flags = [
    agg.hasOverrun ? t("member.home_tl_far_tip_overrun") : "",
    agg.hasRough ? t("member.home_tl_far_tip_rough") : "",
    agg.hasPoolPlan ? t("member.home_tl_far_tip_pool") : "",
  ].filter(Boolean);
  if (flags.length) lines.push(t("member.home_tl_far_tip_est", {flags: flags.join(" · ")}));
  lines.push(t("member.home_tl_far_tip_note"));
  return lines.join("\n");
}
function tlFarLineSvg(farLine, y, hh, c) {
  if (!farLine || !Number.isFinite(D.generated)) return "";
  const cut = D.generated + TL_FAR_HORIZON_S;
  if (cut < c.t0 || cut > c.t1) return "";
  const x = c.X(cut);
  let s = `<line class="tl-far-line" x1="${x}" x2="${x}" y1="${y}" y2="${y + hh}"/>`;
  if (farLine === "label" && x + 46 < c.L + c.PW) {
    s += `<text class="tl-far-lbl" x="${x + 3}" y="${y + 8}">${esc(t("member.home_tl_far_line"))}</text>`;
  }
  return s;
}
function tlFarOneSvg(agg, xa, yy, w, bh, activeFocus) {
  const single = agg.groups.length === 1, dom = agg.groups[0];
  const fill = single ? dom.color : "var(--muted)";
  const stroke = single ? dom.color : "var(--muted)";
  let segs = "";
  const stripW = Math.max(0, w - 2), stripY = yy + bh - Math.min(3.5, Math.max(2, bh * 0.24));
  const stripH = Math.min(3, Math.max(1.5, bh * 0.22));
  if (stripW >= 3) {
    let sx = xa + 1;
    for (let i = 0; i < agg.groups.length; i++) {
      const g = agg.groups[i];
      const sw = i === agg.groups.length - 1 ? Math.max(0, xa + 1 + stripW - sx) : Math.max(1, stripW * g.dur / agg.totalDur);
      if (sw > 0) segs += `<rect x="${sx.toFixed(1)}" y="${stripY.toFixed(1)}" width="${sw.toFixed(1)}" height="${stripH.toFixed(1)}" rx=".8" fill="${g.color}" fill-opacity=".9" style="pointer-events:none"/>`;
      sx += sw;
    }
  }
  const lbl = tlFarLabel(agg);
  const txt = w >= 42 && bh >= 10
    ? `<text x="${xa + 5}" y="${yy + Math.max(8, (bh - stripH) / 2 + 3.5)}" style="font-size:9.5px;pointer-events:none;fill:var(--fg)">${esc(fit(lbl, w - 10))}</text>` : "";
  const hasHit = activeFocus && agg.keys.includes(activeFocus);
  const cls = `tl-occ tl-far-block${activeFocus ? (hasHit ? " tl-hit" : " tl-dim") : ""}`;
  const focusAttr = single ? `data-tlk="${esc(agg.keys[0])}"` : `data-tlks="${esc(JSON.stringify(agg.keys))}"`;
  return `<g class="${cls}" data-tl-far="1" ${focusAttr}>`
    + `<rect x="${xa}" y="${yy}" width="${w}" height="${bh}" rx="3" fill="${fill}" fill-opacity="${single ? ".14" : ".10"}" stroke="${stroke}" stroke-opacity=".72" stroke-width="1" stroke-dasharray="4 2" ${tip(tlFarTip(agg))}/>`
    + segs + txt + `</g>`;
}
function tlFarBarsSvg(aggs, lay, y, hh, c, activeFocus, aggIdx = null) {
  const list = aggIdx ? queryIvIndex(aggIdx, c.t0, c.t1) : aggs;
  if (!list?.length) return "";
  const n = Math.max(1, lay.n || 1), pad = lay.pad ?? 2;
  const th = (hh - pad) / n, gap = n > 1 ? (lay.barGap ?? TL_BAR_GAP) : 1;
  let s = "";
  for (const agg of list) {
    if (!c.win(agg.t0, agg.t1)) continue;
    if (c.vwin(agg.t0, agg.t1)) c.seen.add("occ_far");
    const xa = c.cl(agg.t0), xb = c.cl(agg.t1), w = Math.max(4, xb - xa);
    const useFull = agg.track < 0;
    const bh = useFull ? Math.max(12, Math.min(20, hh - 4)) : Math.max(6, th - gap);
    const yy = useFull ? (y + (hh - bh) / 2) : (y + pad / 2 + agg.track * th + gap / 2);
    s += tlFarOneSvg(agg, xa, yy, w, bh, activeFocus);
  }
  return s;
}
function poolWaitLab(p, xs, y, hh, c) {
  const name = p.label || p.id || t("member.home_tl_pool_fallback");
  const suf = t("member.home_tl_pool_wait_suf"), fullLab = `${name} ${suf}`, tx = 9;
  const rowTip = t("member.home_tl_pool_wait_tip", {name, n: xs.length});
  const fitName = fit(name, Math.max(24, c.L - tx - 6 - textW(" " + suf)));
  return `<text class="tl-lbl tl-plbl" x="${tx}" y="${y + hh / 2 + 3.5}" aria-label="${esc(fullLab)}" ${tip(rowTip)}><tspan class="tl-hn">${esc(fitName)}</tspan><tspan class="tl-hs"> ${esc(suf)}</tspan></text>`;
}
function poolWaitGpuDesc(x) {
  if (typeof x.gpu_n === "number" && Number.isInteger(x.gpu_n) && x.gpu_n >= 0) {
    return x.gpu_n > 0 ? t("member.home_tl_gpu_n", {n: x.gpu_n}) : t("member.home_tl_cpu_only");
  }
  return t("member.home_tl_gpu_tbd");
}
function ovRowLayout(rowKey, view, y, hh, c, vpDataRev, entryRev = 0) {
  if (!vpDataRev) return null;
  const vp = tlEnsureVpCache(TIMELINE_STORE.tlCache, vpDataRev, c);
  const lay = view.lay;
  const key = `${rowKey}|${entryRev}|${y}|${hh}|${lay.n}|${lay.over ? 1 : 0}`;
  let rowLay = vp.rows.get(key);
  if (!rowLay) {
    rowLay = tlBuildRowLayout({
      rowKey, tasks: view.nearTasks, y, h: hh, layout: lay, c, now: D.generated,
      ivIdx: view.nearIdx || null, lod: true,
    });
    vp.rows.set(key, rowLay);
  }
  return rowLay;
}
function occWaitDepTip(x) {
  const wait = Array.isArray(x?.wait) && x.wait.length ? x.wait : null;
  if (!wait) return x?.after ? t("member.home_tl_wait_after", {after: afterText(x.after)}) : "";
  const occ = D?.occ && typeof D.occ === "object" ? D.occ : null;
  let latest = null, allMatched = !!occ;
  if (occ) {
    for (const dep of wait) {
      if (!Array.isArray(dep) || dep.length < 2 || !dep[0] || !dep[1]) {
        allMatched = false;
        continue;
      }
      const [dp, dn] = dep;
      let hit = null;
      for (const [hid, rows] of Object.entries(occ)) {
        if (!Array.isArray(rows) || hid.startsWith("pool:")) continue;
        for (const r of rows) {
          if (!r || r.other || (r.st !== "run" && r.st !== "plan") || r.est_kind === "overrun" || r.ph || r.p !== dp || r.n !== dn) continue;
          const end = tlNum(r.t1);
          if (end == null) continue;
          if (!hit || end > hit.t1) hit = {dep, hid, t1: end};
        }
      }
      if (!hit) allMatched = false;
      else if (!latest || hit.t1 > latest.t1) latest = hit;
    }
  }
  if (!allMatched || !latest) return t("member.home_tl_wait_after", {after: afterText(wait, x.p)});
  const at = D.generated && tsMD(latest.t1) === tsMD(D.generated) ? tsHM(latest.t1) : ts(latest.t1);
  if (wait.length === 1) {
    const hObj = (D.hosts || []).find(item => item.id === latest.hid);
    const host = hObj ? hostShort(hObj) : latest.hid;
    return t("member.home_tl_wait_dep_at", {host, job: afterText([latest.dep], x.p), at});
  }
  return t("member.home_tl_wait_after_at", {after: afterText(wait, x.p), at});
}
function poolWaitRow(p, view, y, hh, c, farLine = "", vpDataRev = "", entryRev = 0) {
  const {nearTasks, aggs, lay, nearIdx, aggIdx} = view;
  const af = tlActiveFocusKey(), rowKey = `pool:${p.id}`;
  const rowLayout = ovRowLayout(rowKey, view, y, hh, c, vpDataRev, entryRev);
  let s = `<rect x="${c.L}" y="${y + hh / 2 - .5}" width="${c.PW}" height="1" fill="var(--line)"/>`;
  s += tlFarLineSvg(farLine, y, hh, c);
  s += occBars(nearTasks, y, hh, c, {rowKey, layout: lay, rowLayout, ivIdx: nearIdx || null, lod: true, color: proj => proj ? color(proj) : "var(--faint)",
    isSelf: isSelfOcc, focusKey: tlLegendKey, activeFocus: af,
    drawFar: (agg, bar, focus) => tlFarOneSvg(agg, bar.x, bar.y, bar.width, bar.height, focus),
    label: x => x._farAgg ? tlFarLabel(x._farAgg) : (x.other || !x.p ? otherJobLabel(x) : (x.n || "")),
    text: x => x._farAgg ? tlFarTip(x._farAgg) : (x.other || !x.p ? otherJobLabel(x) : `${projName(x.p, {always: true, plain: true})}${x.lane ? x.lane + " · " : ""}${x.n || ""}`)
      + `\n${t("member.home_tl_pool_wait_bar_tip", {time: occTimeText(x, D.generated), gpu: poolWaitGpuDesc(x)})}`
      + (occEstNote(x) ? ` · ${occEstNote(x)}` : "")
      + (occStaleNote(x) ? ` · ${occStaleNote(x)}` : "")
      + occWaitDepTip(x)});
  s += tlFarBarsSvg(aggs, lay, y, hh, c, af, aggIdx || null);
  return s;
}
// 一张卡（g 为空是纯 CPU）一行的左栏行名（时间线的 lab，#650：拖着平移时不跟着绘图区挪）
function cardLab(h, g, y, hh, c, isFirst = true) {
  const info = h.status?.info, cpuDisp = info ? hostCpuDisplay(info) : null, q = cpuDisp?.total || 0;
  const rowTip = g ? t("member.home_tl_card_tip", {host: h.label, i: g.i, used: mb2g(g.used), tot: mb2g(g.total)})
    : t("member.home_tl_cpu_tip", {host: h.label, now: cpuDisp?.used != null && q ? t("member.home_tl_cpu_now", {used: g1(cpuDisp.used), quota: cpuDisp.totalText}) : ""});
  const suf = g ? t("member.home_tl_card_suf", {i: g.i}) : "CPU";
  if (!TLH.showHost) return `<text x="0" y="${y + hh / 2 + 3.5}" style="font-size:10.5px" ${tip(rowTip)}>${esc(fit(suf, c.L - 6))}</text>`;
  const hn = hostShort(h), fullLab = `${hn} ${suf}`, tx = 9;
  const fitHn = fit(hn, Math.max(24, c.L - tx - 6 - textW(" " + suf)));
  return `<text class="tl-lbl" x="${tx}" y="${y + hh / 2 + 3.5}" aria-label="${esc(fullLab)}" ${tip(rowTip)}><tspan class="tl-hn${isFirst ? "" : " tl-hn-sub"}">${esc(fitHn)}</tspan><tspan class="tl-hs"> ${esc(suf)}</tspan></text>`;
}
// 一张卡一行的绘图区：中线、占用条、远景聚合块、租期到期线（时间线的 draw；c 可能是左右多画的范围，#650）
function cardRow(h, g, view, y, hh, c, farLine = "", vpDataRev = "", entryRev = 0) {
  const {nearTasks, aggs, lay, nearIdx, aggIdx} = view;
  const af = tlActiveFocusKey(), rowKey = g ? `card:${h.id}:${g.i}` : `cpu:${h.id}`;
  const rowLayout = ovRowLayout(rowKey, view, y, hh, c, vpDataRev, entryRev);
  let s = `<rect x="${c.L}" y="${y + hh / 2 - .5}" width="${c.PW}" height="1" fill="var(--line)"/>`;
  s += tlFarLineSvg(farLine, y, hh, c);
  if (g) {
    const m = occMetaOf(h.id);
    const gap = m?.plan_state === "invalid" ? null : occGapClip(m?.gap, D.generated);
    if (gap && c.win(gap.t0, gap.t1)) {
      if (c.vwin(gap.t0, gap.t1)) c.seen.add("occ_gap_par");
      const gx = c.cl(gap.t0), gw = Math.max(2, c.cl(gap.t1) - gx);
      s += `<rect class="tl-gap-par" data-tl-gap="par_limited" data-host="${esc(h.id)}" x="${gx}" y="${y + 1}" width="${gw}" height="${Math.max(2, hh - 2)}" rx="3" ${tip(occGapTip(h, gap))}/>`;
    }
  }
  s += occBars(nearTasks, y, hh, c, {rowKey, layout: lay, rowLayout, ivIdx: nearIdx || null, lod: true, color: p => p ? color(p) : "var(--faint)",
    isSelf: isSelfOcc, focusKey: tlLegendKey, activeFocus: af,
    drawFar: (agg, bar, focus) => tlFarOneSvg(agg, bar.x, bar.y, bar.width, bar.height, focus),
    label: x => x._farAgg ? tlFarLabel(x._farAgg) : (x.other || !x.p ? otherJobLabel(x) : (x.n || "")),
    text: x => x._farAgg ? tlFarTip(x._farAgg) : (x.other || !x.p ? otherJobLabel(x) : `${projName(x.p, {always: true, plain: true})}${x.lane ? x.lane + " · " : ""}${x.n || ""}`)
      + `\n${occState(x)} · ${occTimeText(x, D.generated)}· ${x.g?.length ? t("member.home_tl_cards_join", {list: x.g.join(",")}) : t("member.home_tl_cpu_only")}`
      + occWaitDepTip(x)});
  s += tlFarBarsSvg(aggs, lay, y, hh, c, af, aggIdx || null);
  s += expiryLine(h, y, hh, c, D.generated);
  return s;
}

// 记录卡：最近跑完、事件、临时指令等平时不看的，合成一张，默认收成一行；点哪项展开哪项，再点收起
function recCard(key, tabs) {
  const open = !!ST.get("cardOpen", {})["rec:" + key], cur = tabs.find(tab => tab.id === ST.get("recTab", {})[key]) || tabs[0];
  return `<details class="card fold" data-fold="rec:${key}" ${open ? "open" : ""}><summary class="chd" style="flex-wrap:wrap">${icon("chev")}<b>${esc(t("member.home_rec_card_title"))}</b>
    ${tabs.map(tab => `<span class="rtab ${open && tab === cur ? "on" : ""}" data-rtab="${tab.id}" data-rkey="${key}" role="button">${esc(tab.name)}<span class="mut">${tab.note}</span></span>`).join("")}</summary>${open ? cur.body() : ""}</details>`;
}

/* ---------- 表格（总览与主机页共用） ---------- */
const OPEN = new Set(ST.get("open", []));           // 展开了详情的任务
const jobKey = j => [j.h?.id, j.root, j.queue, j.name].join("|");

function etaOf(j) {
  // 先用项目看板按日志算的进度；没有就用 worker 推演里这条在跑的（plan 的 run 条）；再按 worker 给这条清单行的预计时长（状态 queues[].dur，
  // 同类历史、实际/估时比值，#140）；都没有才按清单估时；他人任务仅消费后端解析好的精确 t1，省略 t1 时返回 null（绝不拿 est_min 兜底，#1187）
  const p = j.prog || {}, t0 = j.t0, at = (ts, src) => ({ts, rem: ts - D.generated, src});
  if (isOtherJob(j)) {
    return typeof j.t1 === "number" && Number.isFinite(j.t1) ? at(j.t1, t("member.home_eta_src_other")) : null;
  }
  const ph = ephemeralPhase(j);
  if (ph && ph.key !== "running") return null;    // 临时主机准备阶段（#576）不推演结束，也不拿 worker 推演或估时补一个
  if (p.eta_ts) return at(p.eta_ts, p.eta_source || t("member.home_eta_src_proj"));
  const r = planLanes(j.h || {}).flatMap(l => l.jobs).find(x => x.run && x.name === j.name);
  if (r?.t1) return at(r.t1, t("member.home_eta_src_plan"));
  const d = ((j.h?.status?.queues || []).find(q => q.root === j.root && q.jobs === j.queue)?.dur || {})[j.name];
  if (d?.min && t0) return at(t0 + d.min * 60, d.src || t("member.home_eta_src_dur"));
  if (j.est_min && t0) return at(t0 + j.est_min * 60, t("member.home_eta_src_list"));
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
  if (!rows.length) return `<div class="empty">${esc(t("member.home_jobs_empty"))}</div>`;
  const n = showHost ? 10 : 9, f = fold ? tkFold(rows, TK_RUN, tkPinJ, "run") : {rows, hid: 0};
  rows = f.rows;
  const lblEta = esc(t("member.home_lbl_eta")), lblEl = esc(t("member.home_lbl_elapsed")), lblVr = esc(t("member.home_lbl_vram")), lblRm = esc(t("member.home_lbl_ram")), lblCr = esc(t("member.home_lbl_cores"));
  return `<div class="scroll"><table class="jobtbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>${esc(t("member.home_th_project"))}</th><th>${esc(t("member.home_th_job"))}</th>${showHost ? `<th>${esc(t("member.home_th_host"))}</th>` : ""}<th>${esc(t("member.home_th_prog"))}</th><th>${esc(t("member.home_th_est_end"))}</th><th class="r">${esc(t("member.home_th_elapsed"))}</th><th>GPU</th>
    <th class="r">${esc(t("member.home_th_vram_gib"))}</th><th class="r">${esc(t("member.home_th_ram_gib"))}</th><th class="r">${esc(t("member.home_th_cores"))}</th></tr>` + rows.map(j => {
    const h = j.h, hGpus = h?.status?.info?.gpus || [];
    const u = j.use || {}, t0 = j.t0, wg = u.with_gpu || [], anon = isOtherJob(j);
    const key = anon ? "" : jobKey(j), open = !anon && OPEN.has(key);
    const gpuMulti = (jobGpuCount(j) || 0) > 1;
    const gpuTxt = gpuIndexText(j, hGpus, {prefix: gpuMulti});
    const vd = gpuMulti ? vramDistInfo(j, hGpus) : null;
    const vramTipAttr = vd && (vd.cards.length > 1 || vd.cardPeakMb != null) ? tip(vd.tip) : "";
    const vramUnbal = vd?.unbalanced ? ` <span class="badge b-warn tag-sm">${esc(t("member.home_job_unbal"))}</span>` : "";
    const ex = j.excl ? (wg.length ? `<span class="badge b-bad" ${tip(t("member.home_job_excl_hit_tip", {list: wg.join("、")}))}>${esc(t("member.home_job_excl_hit"))}</span>`
                                   : `<span class="badge b-ok">${esc(t(j.excl === "host" ? "member.home_job_excl_host" : "member.home_job_excl_card"))}</span>`) : "";
    const old = anon ? ""
      : j.kind === "ephemeral" ? ""
      : j.src !== "worker" ? `<span class="badge b-mute" ${tip(t("member.home_job_old_q_tip"))}>${esc(t("member.home_job_old_q"))}</span>`
      : j.kind === "slot" ? `<span class="badge b-mute" ${tip(t("member.home_job_slot_tip"))}>${esc(t("member.home_job_slot"))}</span>` : "";
    const pr = anon ? otherProgSteps(j) : j.prog?.progress;
    const pct = anon && typeof j.prog_pct === "number" && Number.isFinite(j.prog_pct)
      ? Math.max(0, Math.min(100, Math.round(j.prog_pct))) : null;
    const e = etaOf(j), barBg = anon ? otherPersonColor(j) : color(j.project);
    const prog = pr ? `<div class="prog">${segBar([{w: pr[1] ? Math.min(100, Math.max(0, 100 * pr[0] / pr[1])) : 0, bg: barBg}], {cls: "bar"})}<span class="sm num nw bar-val w-prog" ${tip(`${pr[0]}/${pr[1]}`)}>${pr[0]}/${pr[1]}</span></div>`
      : pct != null ? `<div class="prog" ${tip(t("member.home_job_prog_pct_tip", {pct}))}>${segBar([{w: pct, bg: barBg}], {cls: "bar"})}<span class="sm num nw bar-val w-prog">${pct}%</span></div>`
      : e && t0 ? `<div class="prog" ${tip(t("member.home_job_prog_est_tip"))}>${segBar([{w: e.ts > t0 ? Math.min(100, 100 * (D.generated - t0) / (e.ts - t0)) : 0, bg: barBg, cls: "hatch"}], {cls: "bar"})}<span class="sm mut nw bar-val w-prog">${esc(t("member.home_job_prog_est_lbl"))}</span></div>` : `<span class="mut">—</span>`;
    const eta = e ? `<span class="nw" ${tip(t("member.home_job_eta_src_tip", {src: e.src}))}>${e.rem < 0 ? `<span style="color:var(--warn)">${esc(t("member.home_job_overdue", {dur: dur(-e.rem)}))}</span>` : esc(t("member.home_job_eta_rem", {dur: dur(e.rem), hm: tsHM(e.ts)}))}</span>` : `<span class="mut">—</span>`;
    const nameHtml = anon ? `<span class="nw${otherPersonName(j) ? "" : " mut"}">${esc(otherJobLabel(j, "run"))}</span>` : `<span class="nw">${esc(j.name)}</span>`;
    const rowLtBtn = anon ? "" : jobLogTailBtn(j, {cls: "j-lt"});
    const nameCell = rowLtBtn
      ? `<div class="j-nm-row"><span class="j-nm-main">${nameHtml}${old ? ` ${old}` : ""}${ex ? ` ${ex}` : ""}</span>${rowLtBtn}</div>`
      : `${nameHtml} ${old}${ex}`;
    const trAttr = anon ? ` class="job job-anon"` : ` class="link job ${open ? "open" : ""}" tabindex="0" aria-expanded="${open}" data-job="${esc(key)}" data-mk="j:${esc(key)}"`;     // data-mk：局部更新按它对齐行（morphHtml）；他人行加 job job-anon 复用窄屏卡片网格且不可点击展开
    let tr = `<tr${trAttr}><td>${projCell(j)}</td><td>${nameCell}</td>
      ${showHost ? `<td class="nw"><a href="${esc(DH.host(h.id))}" data-drw="${esc(DH.host(h.id))}">${esc(hostShort(h))}</a></td>` : ""}
      <td>${prog}</td><td class="sm num" data-label="${lblEta}">${eta}</td><td class="r" data-label="${lblEl}">${t0 ? dur(D.generated - t0) : "—"}</td><td class="sm nw" data-label="GPU">${esc(gpuTxt)}</td>
      <td class="r" data-label="${lblVr}" ${vramTipAttr}>${u.vram != null ? esc(mb2gs(u.vram)) : "—"} <span class="mut">/ ${u.vram_peak != null ? esc(mb2gs(u.vram_peak)) : "—"}</span>${vramUnbal}</td>
      <td class="r" data-label="${lblRm}">${u.ram != null ? esc(g1s(u.ram)) : "—"} <span class="mut">/ ${u.ram_peak != null ? esc(g1s(u.ram_peak)) : "—"}</span></td><td class="r" data-label="${lblCr}">${u.cores != null ? esc(g1s(u.cores)) : "—"}</td></tr>`;
    if (open) tr += `<tr class="detail" data-mk="jd:${esc(key)}"><td colspan="${n}">${jobDetail(j)}</td></tr>`;
    return tr;
  }).join("") + tkMore("run", f, n, t("member.home_job_fold_what")) + `</table></div>`;
}

// 推模式单任务临时实例的用量口径与 GPU 活动（任务明细里两行）：所用卡近 10 分钟、1 小时的平均取主机的 gpu_busy（客户端 10 秒一采的滑窗），
// 运行期平均 < 1% 时直说这一路基本没用 GPU，免得把全 0 读成采集坏了
function ephemeralUseRows(j) {
  const u = j.use || {}, rows = [];
  rows.push([esc(t("member.home_eph_use_k")), esc(t("member.home_eph_use_v"))]);
  if (!(j.gpus || []).length) return rows;
  const gb = j.h?.status?.gpu_busy || {}, bs = (j.gpus || []).map(x => gb[x]).filter(Boolean);
  const avg = k => { const v = bs.map(b => b[k]).filter(x => x != null); return v.length ? v.reduce((a, x) => a + x, 0) / v.length : null; };
  const m10 = avg("m10"), h1 = avg("h1"), pk = u.vram_peak, pkTxt = pk != null ? t("member.home_eph_peak_vram", {gb: mb2gs(pk)}) : "";
  const idle = u.util_mean != null && u.util_mean < 1 ? t("member.home_eph_idle_msg", {mean: g1s(u.util_mean), pk: pkTxt}) : "";
  const recent = m10 == null && h1 == null ? ""
    : t("member.home_eph_recent_act", {
      m10: m10 == null ? "—" : g1s(m10) + "%", h1: h1 == null ? "—" : g1s(h1) + "%",
      note: m10 > 0 ? t("member.home_eph_act_m10") : h1 > 0 ? t("member.home_eph_act_h1") : h1 === 0 ? t("member.home_eph_act_none") : "",
    });
  if (idle || recent) rows.push([esc(t("member.home_eph_gpu_act_k")), esc(idle + recent)]);
  return rows;
}

// 任务的 CPU 与读写（运行中的 use、跑完的用量行同一套字段）：峰值是 1 分钟窗口的；读写是 read/write 的量，共享盘与命中页缓存的都算
const ioText = x => [x.cores_peak != null ? t("member.home_io_cpu_peak", {n: g1(x.cores_peak)}) : null,
  x.rd_b != null ? t("member.home_io_rw", {rd: G(x.rd_b), rdp: x.rd_peak != null ? t("member.home_io_peak_mib", {v: g1(x.rd_peak)}) : "", wr: G(x.wr_b), wrp: x.wr_peak != null ? t("member.home_io_peak_mib", {v: g1(x.wr_peak)}) : ""}) : null]
  .filter(Boolean).join("；");
// 清单的 cpus=、scratch=、io= 提示（运行中、等待中的任务带着）
const hintText = x => [x.cpus != null ? `cpus=${x.cpus}` : null, x.scratch ? `scratch=${x.scratch}` : null, x.io ? `io=${x.io}` : null].filter(Boolean).join(" ");
const hintNote = () => t("member.home_hint_note");
// 任务的资源估计一句（等待项与运行中任务的 est；旧 worker 没有 cpus）：内存（ram_src）与显存（src）来源相同时只写一次
const estText = e => `${e.ram_src === e.src ? t("member.home_est_same_src", {ram: g1(e.ram), vram: g1(e.vram), src: e.src}) : t("member.home_est_diff_src", {ram: g1(e.ram), rsrc: e.ram_src || "", vram: g1(e.vram), src: e.src})}${e.cpus != null ? t("member.home_est_cpu", {cpus: e.cpus, csrc: e.cpu_src}) : ""}`;

function jobDetail(j) {
  const u = j.use || {}, p = j.prog || {}, wg = u.with_gpu || [], wh = u.with_host || [], e = etaOf(j);
  const noneTxt = esc(t("member.home_rec_none"));
  const kv = [
    [esc(t("member.home_jd_cmd_k")), j.cmd ? `<code>${esc(j.cmd)}</code>` : `<span class="mut">${esc(t("member.home_jd_no_record"))}</span>`],
    j.kind === "ephemeral" ? [esc(t("member.home_jd_src_k")), esc(t("member.home_jd_src_eph", {proj: j.project}))] : j.kind === "slot" ? [esc(t("member.home_jd_src_k")), esc(t("member.home_jd_src_slot", {proj: j.project}))] : [esc(t("member.home_jd_queue_k")), `<code>${esc(j.root)}/${esc(j.queue)}</code>${j.src === "worker" ? "" : `<span class="mut">${esc(t("member.home_jd_old_sh"))}</span>`}`],
    ...(j.artifact_dir ? [[esc(t("member.home_jd_artifact_k")), `<code>${esc(j.artifact_dir)}</code>`]] : []),
    [esc(t("member.home_jd_log_k")), `${j.log ? `<code>${j.root ? esc(j.root) + "/" : ""}${esc(j.log)}</code>` : "—"}`],
    j.kind === "ephemeral" ? [esc(t("member.home_jd_start_k")), ts(j.t0)] : [esc(t("member.home_jd_proc_k")), esc(t("member.home_jd_proc_v", {pid: j.pid, nproc: u.nproc ?? "?", ts: ts(j.t0)}))],
    ...(ephemeralPhase(j) && ephemeralPhase(j).key !== "running" ? [[esc(t("member.home_jd_phase_k")), ephemeralPhaseBadge(j) + ` <span class="sm mut">${esc(t("member.home_jd_phase_pause"))}</span>`]] : []),
    // 有进度行、还算不出速度（进度刚开始、刚换段、这段不打进度）写“暂无速度”，没有进度行才写“没有进度行”（#17 维护者定）
    [esc(t("member.home_jd_speed_k")), esc(p.rate_per_min ? t("member.home_jd_speed_rate", {rate: g1(p.rate_per_min), src: p.eta_source || "—"})
      : e ? t("member.home_jd_speed_eta_src", {head: p.progress ? t("member.home_jd_speed_prog", {cur: p.progress[0], tot: p.progress[1]}) : t("member.home_jd_speed_no_prog"), src: e.src}) : "—")],
    [esc(t("member.home_jd_same_gpu_k")), wg.length ? esc(wg.join("、")) : noneTxt], [esc(t("member.home_jd_same_host_k")), wh.length ? esc(wh.join("、")) : noneTxt],
    ...(j.kind === "ephemeral" ? ephemeralUseRows(j) : []),
  ];
  if (j.est) kv.push([esc(t("member.home_jd_acct_k")), esc(t("member.home_jd_acct_v", {
    ram: g1(j.acct?.ram),
    shrunk: j.ram_shrunk && typeof j.ram_shrunk.peak === "number" && Number.isFinite(j.ram_shrunk.peak) && typeof j.ram_shrunk.from === "number" && Number.isFinite(j.ram_shrunk.from) ? t("member.home_jd_ram_shrunk", {peak: g1(j.ram_shrunk.peak), from: g1(j.ram_shrunk.from)}) : "",
    vram: mb2g(j.acct?.vram),
    cpu: j.acct?.cpu != null ? t("member.home_jd_acct_cpu", {cpu: g1(j.acct.cpu)}) : "",
    vrel: j.vrel ? t("member.home_jd_vrel", {ts: tsNear(j.vrel)}) : "",
    est: estText(j.est),
  }))]);
  const hGpus = j.h?.status?.info?.gpus || [];
  const isMultiGpu = (jobGpuCount(j) || 0) > 1;
  const vdHtml = isMultiGpu ? vramDistHtml(j, hGpus) : "";
  if (isMultiGpu) {
    const gTxt = gpuIndexText(j, hGpus);
    kv.push([esc(t("member.home_jd_multi_gpu_k")), `<span class="nw">${esc(gTxt)}</span>${vdHtml ? ` ${vdHtml}` : ""}`]);
  }
  if (j.tag || j.stop) kv.push([esc(t("member.home_jd_tag_stop_k")), `${esc(j.tag || "—")} / ${esc(j.stop || "—")}`]);
  if (u.rd != null || u.cores_peak != null) kv.push([esc(t("member.home_jd_cpu_io_k")), esc([t("member.home_jd_cpu_io_now", {cores: g1s(u.cores), rd: g1(u.rd), wr: g1(u.wr)}), ioText(u)].filter(Boolean).join("；"))]);
  if (hintText(j)) kv.push([esc(t("member.home_jd_hint_k")), `${esc(hintText(j))} <span class="mut">（${esc(hintNote())}）</span>`]);
  const ltBtn = jobLogTailBtn(j, {withLabel: true});
  return `<div class="kv">${kv.map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("")}</div>`
    + (j.tail?.length ? `<pre class="tail">${esc(j.tail.join("\n"))}</pre>` : `<div class="empty">${esc(t("member.home_jd_no_tail"))}</div>`)
    + `<div class="row wrap sm" style="margin-top:6px;gap:8px">${ltBtn}${visibleProject(j.link) ? `<a href="#/p/${encodeURIComponent(j.link)}">${esc(t("member.home_jd_open_proj"))}</a>` : ""}</div>`;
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
      const lim = Math.min(500, targetCount - collected.length), sc = viewScope();
      const key = `pq:${sc}:${pid}:0:${curOff}:${lim}`;
      etagClear(key);
      const res = await etagFetch(withScope(`api/pool/${encodeURIComponent(pid)}/queue.json?offset=${curOff}&limit=${lim}`, sc), key, {retry: true});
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
  throw new Error(t("member.home_pq_retry_err"));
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
        const limit = POOL_Q_PAGE, sc = viewScope();
        const key = `pq:${sc}:${pid}:${offset}:${limit}`;
        const res = await etagFetch(withScope(`api/pool/${encodeURIComponent(pid)}/queue.json?offset=${offset}&limit=${limit}`, sc), key, {retry: true});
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
  const jointIdx = new Map();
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
        const row = {...item, h, pool_id: p.id, pool_label: p.label};
        if (!isOtherJob(item) && typeof item.joint === "string" && item.joint) {
          const jk = [item.joint, item.project || "", normListKey(item.root, item.queue), item.name || ""].join("\0");
          const prevI = jointIdx.get(jk);
          if (prevI != null) {
            const prevSt = out[prevI].joint_status;
            const prevBad = prevSt === "skipped" || prevSt === "nofit";
            const curGood = item.joint_status === "expected" || item.joint_status === "shared" || item.joint_status === "eligible";
            if ((item.joint_status === "expected" && prevSt !== "expected") || (prevBad && curGood)) out[prevI] = row;
            continue;
          }
          jointIdx.set(jk, out.length);
        }
        out.push(row);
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
  const managedJointIds = new Set();
  if (poolHasItems.size > 0) {
    for (const rg of D.regs || []) {
      if (rg.host !== DOMAIN_ID) continue;
      for (const q of rg.queues || []) {
        // 仅收录已授权到至少一个已加载可见池的联合登记（避免多清单分页截断时主机等待行被重复计入，且不影响普通 domain 清单）
        if (!q?.joint || !Array.isArray(q.pools) || !q.pools.some(pid => poolHasItems.has(pid))) continue;
        if (typeof q.joint === "string") managedJointIds.add(q.joint);
        const lk = normListKey(q.root, q.jobs || q.queue);
        if (lk) managedSharedLists.add(lk);
      }
    }
  }
  const seenBlocked = new Set();
  const seenFallback = new Set();
  let nonPoolWait = 0, myNonPoolWait = 0;
  for (const h of hs || []) {
    const ws = h.status?.waiting || [];
    const inPool = poolHostIds.has(h.id);
    const managedByPool = managedHostIds.has(h.id);
    for (const w of ws) {
      const shPid = typeof w.shared === "string" ? w.shared : "";
      const lk = (!isOtherJob(w) && w.root && w.queue) ? normListKey(w.root, w.queue) : "";
      const managedJoint = typeof w.joint === "string" && w.joint && managedJointIds.has(w.joint);
      const managedShared = managedJoint || (shPid && poolHasItems.has(shPid)) || (lk && managedSharedLists.has(lk));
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
        nonPoolWait++;
        if (!isOtherJob(w)) myNonPoolWait++;
        out.push({...w, h});
      }
    }
  }
  const shownWait = out.filter(isWaitTask).length;
  const myShownWait = out.filter(x => isWaitTask(x) && !isOtherJob(x)).length;
  const hasPoolUQ = typeof D.pool?.unique_queued === "number" && Number.isFinite(D.pool.unique_queued) && D.pool.unique_queued >= 0;
  const waitTotal = (hasPoolUQ && poolHasItems.size === pools.length)
    ? Math.floor(D.pool.unique_queued) + nonPoolWait
    : shownWait + omitted;
  const hasPoolMyUQ = typeof D.pool?.my_unique_queued === "number"
    && Number.isFinite(D.pool.my_unique_queued)
    && D.pool.my_unique_queued >= 0;
  const myShownPoolWait = myShownWait - myNonPoolWait;
  let myWaitTotal;
  if (hasPoolMyUQ && poolHasItems.size === pools.length) {
    // 分页前跨池去重的本人池内排队总数（0 也有效）；仅缺字段的旧快照回退 my_stat.queued / sched.unique_queued。
    const poolMyUQ = Math.floor(D.pool.my_unique_queued);
    myOmitted = Math.max(0, poolMyUQ - myShownPoolWait);
    myTruncatedPools.length = 0;
    myTruncUnknown = false;
    myWaitTotal = Math.max(myShownPoolWait, poolMyUQ) + myNonPoolWait;
  } else {
    const sUQ = schedUniqueQueued();
    myWaitTotal = (sUQ != null && myOmitted > 0)
      ? Math.max(myShownWait, sUQ)
      : myShownWait + myOmitted;
  }
  return {
    items: out, waitTotal, omitted, truncatedPools,
    myShownWait, myWaitTotal, myOmitted, myTruncatedPools, myTruncUnknown,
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
  const lbl = esc(t("member.home_lbl_dest"));
  const anon = isOtherJob(x);
  if (isJointQueueRow(x)) {
    if (anon || x.joint === true) {
      return `<td class="nw sm mut" data-label="${lbl}">${esc(t("common.joint_dest_anon"))}</td>`;
    }
    if (x.host) {
      const h = x.h || waitHostById(x.host);
      return `<td class="nw" data-label="${lbl}">${h ? esc(hostShort(h)) : `<span class="mut">—</span>`}</td>`;
    }
    if (x.joint_status === "nofit" || x.joint_status === "skipped") {
      const key = x.nofit_reason ? "common.joint_dest_none" : "common.joint_dest_other_pool";
      return `<td class="nw sm mut" data-label="${lbl}">${esc(t(key))}</td>`;
    }
    if (x.est_host) {
      return `<td class="nw sm" data-label="${lbl}"><span class="mut">${esc(t("member.home_wait_est_host"))}</span> ${esc(hostShort(waitHostById(x.est_host)))}</td>`;
    }
    if (x.joint_status === "expected") {
      return `<td class="nw sm mut" data-label="${lbl}">${esc(t("common.joint_dest_expected"))}</td>`;
    }
    return `<td class="nw sm mut" data-label="${lbl}">${esc(t("common.joint_dest_auto"))}</td>`;
  }
  if (x.shared) {
    if (x.est_host) return `<td class="nw sm" data-label="${lbl}"><span class="mut">${esc(t("member.home_wait_est_host"))}</span> ${esc(hostShort(waitHostById(x.est_host)))}</td>`;
    return `<td class="nw sm mut" data-label="${lbl}">${esc(t("member.home_wait_pool_auto"))}</td>`;
  }
  const h = x.h || waitHostById(x.host);
  return `<td class="nw" data-label="${lbl}">${h ? esc(hostShort(h)) : `<span class="mut">—</span>`}</td>`;
}

function waitTaskCell(x, opts = {}) {
  const anon = isOtherJob(x);
  const caps = waitCapsules(x, {anon});
  const jBadge = jointQueueBadge(x, {anon});
  if (anon) {
    const hasP = !!otherPersonName(x);
    return `<td><div class="w-task"><span class="dot" style="background:${otherPersonColor(x)}"></span><span${hasP ? "" : ` class="mut"`}>${esc(otherJobLabel(x, "wait"))}</span>${caps}${jBadge}</div></td>`;
  }
  const tp = x.est ? tip(t("member.home_wait_est_tip", {est: estText(x.est), hint: hintText(x) ? t("member.home_wait_hint_line", {hint: hintText(x), note: hintNote()}) : ""})) : "";
  const pLbl = x.project ? pname(x.project) : "";
  const pLink = x.project && visibleProject(x.link || x.project) ? (x.link || x.project) : null;
  const pHtml = pLbl
    ? (pLink ? `<a class="w-proj sm" href="#/p/${encodeURIComponent(pLink)}">${esc(pLbl)}</a>` : `<span class="w-proj sm mut">${esc(pLbl)}</span>`)
    : "";
  const canCpAct = !!(x.colab_actions && x.project && x.queue && x.name && typeof canControlPoolJob === "function" && canControlPoolJob(x) && typeof colabConfirmBtn === "function" && typeof colabJobKey === "function");
  let cpBtns = "";
  if (canCpAct) {
    const locked = !!x.locked;
    const lockTip = locked ? tip(x.lock_reason || t("member.home_wait_lock_reason")) : "";
    const firstBefore = opts.firstByQueue?.get(`${x.project}|${x.queue}`) || "";
    const alreadyTop = !firstBefore || firstBefore === x.name;
    const topDis = locked || alreadyTop;
    const topTip = locked ? lockTip : (alreadyTop ? tip(t("member.home_wait_already_top")) : "");
    const cancel = colabConfirmBtn(colabJobKey("q-rm", x.pool_id, x.project, x.queue, x.name, String(x.job_id)),
      `data-cp-act="q-rm" data-cpid="${esc(x.pool_id)}" data-proj="${esc(x.project)}" data-jobs="${esc(x.queue)}" data-job="${esc(x.name)}" data-jid="${esc(x.job_id)}"${locked ? " disabled" : ""}${lockTip ? ` ${lockTip}` : ""}`, t("member.home_wait_cancel_btn"), t("member.home_wait_cancel_confirm", {proj: x.project, name: x.name}));
    cpBtns = `<span class="w-acts"><button type="button" class="btn mini-btn" data-cp-act="q-top" data-cpid="${esc(x.pool_id)}" data-proj="${esc(x.project)}" data-jobs="${esc(x.queue)}" data-job="${esc(x.name)}" data-before="${esc(firstBefore)}"${topDis ? " disabled" : ""}${topTip ? ` ${topTip}` : ""}>${esc(t("member.home_wait_top_btn"))}</button>${cancel}</span>`;
  }
  return `<td ${tp}><div class="w-task"><div class="w-task-main"><span class="dot" style="background:${color(x.project)}"></span>${pHtml}<span class="w-nm">${esc(x.name)}</span>${caps}${jBadge}${cpBtns}</div></div></td>`;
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
  if (!(w || []).length) return `<div class="empty">${esc(t("member.home_wait_empty"))}</div>`;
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
  const lblWaited = esc(t("member.home_lbl_waited")), lblEstStart = esc(t("member.home_lbl_est_start"));
  const row = (x, idx) => {
    const anon = isOtherJob(x);
    const isColab = !!x.colab_wait;
    const sm = isColab && typeof colabWaitStateMeta === "function" ? colabWaitStateMeta(x) : waitStateMeta(x);
    const isPoolRow = usePoolRank || x.pool_id != null;
    const rankNum = isPoolRow ? (x.pool_rank ?? null) : (x.pos?.n ?? null);
    const rankHtml = isColab && typeof colabWaitingRankHtml === "function"
      ? colabWaitingRankHtml(x)
      : rankNum != null
        ? `#${rankNum}${x.pos?.barrier ? ` <span class="badge b-warn">${esc(t("member.home_wait_barrier"))}</span>` : ""}`
        : `<span class="mut">—</span>`;
    const rTip = rankTip(x, jobs);
    const stuck = !anon && !isColab && !x.start ? (x.stuck || stuckWhy(x)) : null;
    const staleNote = x.stale ? t("member.home_wait_stale_tip") : "";
    const bd = !anon && x.pos ? behindDesc(x.pos, pname) : "";
    const dbm = !anon && isColab && typeof colabDriveBlockMeta === "function" ? colabDriveBlockMeta(x.drive_block_reason) : null;
    const bdLine = bd ? t("member.home_wait_behind", {desc: bd}) : (dbm ? dbm.text : "");
    const bdTip = bd ? t("member.home_wait_behind_tip", {desc: bd, note: x.pos?.behind_until != null ? t("member.home_wait_behind_note") : ""}) : (dbm ? t("member.home_wait_sync_block", {text: dbm.text}) : "");
    const stTone = x.joint_status === "skipped" && isJobLimitCode(sm.code) && !x.nofit_reason ? "warn" : sm.tone;
    const whyTxt = waitRawWhyText(x, sm);
    const stWhy = anon
      ? [sm.why, staleNote].filter(Boolean).join("\n")
      : [bdTip, (whyTxt && (!bdLine || !whyTxt.includes("让位："))) ? whyTxt : (!bdTip ? sm.why : ""), stuck ? t("member.home_wait_plan_prefix", {stuck}) : "", staleNote].filter(Boolean).join("\n");
    const migBadge = !anon && x.migration ? ` ${jobMigrationBadge(x.migration)}` : "";
    const stCell = `<td${bdLine ? "" : ' class="nw"'} ${stWhy ? tip(stWhy) : ""}><span class="nw"><span class="badge b-${stTone}">${esc(sm.label)}</span>${migBadge}${x.stale ? ` <span class="badge b-mute">${esc(t("member.home_wait_stale_badge"))}</span>` : ""}</span>${bdLine ? `<div class="sm mut w-behind">${esc(bdLine)}</div>` : ""}</td>`;
    const etaTip = x.start ? "" : anon ? tip(t("member.home_wait_no_eta_anon")) : tip(x.held ? t("member.home_wait_blocked_ovr_tip") : stuck && isHorizonStuckReason(stuck, null) ? t("member.home_wait_horizon_tip", {stuck}) : t("member.home_wait_unsched_tip", {stuck: stuck ? "：" + stuck : ""}));
    const rawEtaCell = isColab && typeof colabWaitingEtaCell === "function"
      ? colabWaitingEtaCell(x, D.generated || Date.now() / 1000)
      : `<td class="sm nw num" data-label="${lblEstStart}" ${etaTip}>${x.start ? (x.start <= D.generated + 60 ? esc(t("member.home_wait_soon")) : ts(x.start)) : `<span class="mut">—</span>`}</td>`;
    const etaCell = rawEtaCell.startsWith("<td ") && !rawEtaCell.includes("data-label=")
      ? rawEtaCell.replace("<td ", `<td data-label="${lblEstStart}" `)
      : rawEtaCell;
    const waited = typeof x.wait_s === "number" && Number.isFinite(x.wait_s)
      ? dur(x.wait_s)
      : (x.since ? dur(D.generated - x.since) : `<span class="mut">—</span>`);
    const mk = isColab && x.job_id != null
      ? `${anon ? "wa" : "w"}:colab:${x.pool_id || ""}:${x.job_id}`
      : anon
        ? `wa:${idx}:${x.pool_id || x.h?.id || x.host || ""}:${rankNum ?? ""}`
        : `w:${[x.pool_id || x.h?.id || x.host, typeof x.joint === "string" ? x.joint : "", x.root, x.queue, x.name].map(v => v ?? "").join("|")}`;
    return `<tr data-mk="${esc(mk)}">`
      + `<td class="sm nw num" ${rTip ? tip(rTip) : ""}>${rankHtml}</td>`
      + waitTaskCell(x, {firstByQueue})
      + (showHost ? waitWhereCell(x) : "")
      + stCell
      + `<td class="r sm nw num" data-label="${lblWaited}">${waited}</td>`
      + etaCell
      + `</tr>`;
  };
  const grp = g => {
    const f = fold ? tkFold(g.rows, limit, tkPinW, g.key) : {rows: g.rows, hid: 0, open: false};
    const what = g.label ? `${esc(g.label)} ` : "";
    const lnk = g.h ? ` · <a href="${esc(DH.host(g.h.id))}" data-drw="${esc(DH.host(g.h.id))}">${esc(t("member.home_wait_host_detail"))}</a>` : "";
    const tr = g.poolId ? truncByPool.get(g.poolId) : null;
    const moreN = tr ? Math.max(0, tr.total - tr.shown) : 0;
    let truncRow = "";
    if (tr && moreN > 0) {
      if (LIVE && tr.canLoadMore) {
        const nextN = Math.min(tr.pageSize || POOL_Q_PAGE, moreN);
        const poolLink = flat ? "" : ` · <a href="#/pool">${esc(t("member.home_ob_view_pool"))}</a>`;
        const body = tr.loading
          ? esc(t("member.home_wait_loading_more", {label: tr.label, shown: tr.shown, total: tr.total}))
          : tr.err
            ? `${esc(t("member.home_wait_load_fail", {err: tr.err}))}<button class="lnk" type="button" data-pqmore="${esc(tr.id)}" data-pqkey="${esc(g.key)}">${esc(t("member.home_wait_retry"))}</button>${poolLink}`
            : `<button class="lnk" type="button" data-pqmore="${esc(tr.id)}" data-pqkey="${esc(g.key)}">${esc(t("member.home_wait_load_more", {shown: tr.shown, total: tr.total, next: nextN}))}</button>${poolLink}`;
        truncRow = `<tr class="m-empty tkmore" data-mk="ttr:${esc(tr.id)}"><td colspan="${cols}" class="sm mut">${body}</td></tr>`;
      } else {
        truncRow = `<tr class="m-empty tkmore" data-mk="ttr:${esc(tr.id)}"><td colspan="${cols}" class="sm mut">${esc(t("member.home_wait_trunc_static", {label: tr.label, total: tr.total, shown: tr.shown, more: moreN}))}${flat ? "" : ` · <a href="#/pool">${esc(t("member.home_ob_view_pool"))}</a>`}</td></tr>`;
      }
    }
    return f.rows.map((x, i) => row(x, i)).join("") + tkMore(g.key, f, cols, what, lnk) + truncRow;
  };
  let s = jobs.length ? `<div class="scroll"><table class="waittbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th ${tip(t("member.home_wait_th_rank_tip"))}>${esc(t("member.home_wait_th_rank"))}</th><th>${esc(t("member.home_th_job"))}</th>${showHost ? `<th>${esc(t("member.home_lbl_dest"))}</th>` : ""}<th>${esc(t("member.home_wait_th_status"))}</th><th class="r">${lblWaited}</th><th ${tip(t("member.home_wait_th_est_start_tip"))}>${lblEstStart}</th></tr>`
    + groups.map(grp).join("") + `</table></div>`
    : `<div class="empty">${esc(t("member.home_wait_none_res"))}</div>`;
  if (qs.length) s += `<div class="sub">${esc(t("member.home_wait_blk_sub"))}</div><div class="scroll"><table class="waittbl wqtbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>${esc(t("member.home_th_project"))}</th><th>${esc(t("member.home_wait_blk_th_queue"))}</th>${showHost ? `<th>${esc(t("member.home_th_host"))}</th>` : ""}<th>${esc(t("member.home_wait_blk_th_reason"))}</th></tr>` + qs.map(x => `<tr><td>${projCell(x)}</td>
    <td class="sm">${esc((x.queue || "").replace(/^jobs\//, ""))}</td>${showHost ? `<td class="nw">${x.h ? esc(hostShort(x.h)) : `<span class="mut">—</span>`}</td>` : ""}<td class="sm mut">${esc(x.why)}</td></tr>`).join("") + `</table></div>`;
  return s;
}

function doneTable(d, showHost) {
  if (!d.length) return `<div class="empty">${esc(t("member.home_done_empty"))}</div>`;
  const lblEnd = esc(t("member.home_lbl_end")), lblDur = esc(t("member.home_lbl_dur")), lblVp = esc(t("member.home_lbl_vram_peak")), lblRp = esc(t("member.home_lbl_ram_peak")), lblCa = esc(t("member.home_lbl_cores_avg")), lblSh = esc(t("member.home_lbl_sharing"));
  return `<div class="scroll"><table class="donetbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>${lblEnd}</th><th>${esc(t("member.home_th_project"))}</th><th>${esc(t("member.home_th_job"))}</th>${showHost ? `<th>${esc(t("member.home_th_host"))}</th>` : ""}<th class="r">${lblDur}</th><th>${esc(t("member.home_done_th_result"))}</th>
    <th class="r">${lblVp}</th><th class="r">${lblRp}</th><th class="r">${lblCa}</th><th>${lblSh}</th></tr>` + d.map(r => {
    const wg = r.with_gpu || [], wh = r.with_host || [], noneTxt = t("member.home_rec_none");
    const alone = !wg.length && !wh.length ? `<span class="badge b-ok">${esc(t("member.home_done_alone"))}</span>`
      : `<span class="sm" ${tip(t("member.home_done_share_tip", {wg: wg.join("、") || noneTxt, wh: wh.join("、") || noneTxt}))}>${esc(wg.length ? t("member.home_done_same_gpu_n", {n: wg.length}) : t("member.home_done_card_alone"))} · ${esc(t("member.home_done_same_host_n", {n: wh.length}))}</span>`;
    const rGpuN = jobGpuCount(r) || 0;
    const multiCardPk = finiteNum(r.vram_card_peak) != null && rGpuN > 1;
    const vramCell = multiCardPk
      ? `<td class="r" data-label="${lblVp}" ${tip(t("member.home_done_multi_vram_tip", {card: mb2gs(r.vram_card_peak), tot: mb2gs(r.vram_peak), n: rGpuN}))}>${esc(mb2gs(r.vram_card_peak))}<span class="mut">${esc(t("member.home_done_per_card"))}</span></td>`
      : `<td class="r" data-label="${lblVp}">${esc(mb2gs(r.vram_peak))}</td>`;
    const drHtml = typeof colabDriveResultHtml === "function" && r.drive_result ? colabDriveResultHtml(r, {compact: true}) : "";
    return `<tr><td class="sm nw" data-label="${lblEnd}">${ts(r.t1)}</td><td>${projCell(r)}</td><td>${esc(r.name)}${rGpuN > 1 ? ` <span class="badge b-mute tag-sm num">${esc(t("member.home_cnt_cards", {n: rGpuN}))}</span>` : ""}${r.excl ? ` <span class="badge b-mute">${esc(t("member.home_pool_excl"))}</span>` : ""}</td>
      ${showHost ? `<td class="nw">${esc(r.hostText || hostShort(r.h))}</td>` : ""}<td class="r" data-label="${lblDur}">${esc(t("member.home_done_min", {n: r.min}))}</td>
      <td>${r.kind === "slot" ? `<span class="badge b-mute">${esc(t("member.home_done_slot_end"))}</span>` : (r.st === "unknown" || r.rc === "unknown") ? `<span class="badge b-warn">${esc(t("member.home_done_unknown"))}</span>` : r.rc === "0" ? `<span class="badge b-ok">${esc(t("member.home_done_ok"))}</span>` : `<span class="badge b-bad">${esc(t("member.home_done_fail", {rc: r.rc ?? ""}))}</span>`}${drHtml}</td>
      ${vramCell}<td class="r" data-label="${lblRp}">${esc(g1s(r.ram_peak))}</td><td class="r" data-label="${lblCa}" ${ioText(r) ? tip(ioText(r)) : ""}>${esc(g1s(r.cores_mean))}</td><td data-label="${lblSh}">${alone}</td></tr>`;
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
  let resvSum = 0, accounted = mine.reduce((a, p) => a + (p.mb || 0), 0), hasAnonOther = false;
  if (isEphemeralHost(h) && !mine.length) {
    // 推模式临时主机不采进程级 gpu_procs：按运行中使用该卡的任务显存画彩色段，避免整段画灰误报「没有对应进程的显存」（#365）
    const ephJobs = jobs.filter(j => (j.gpus || []).includes(g.uuid));
    if (ephJobs.length && g.used > 0 && g.total > 0) {
      const j = ephJobs[0], u = j.use || {}, anon = isOtherJob(j);
      const pk = u.vram_peak ? t("member.home_seg_peak_paren", {gb: mb2g(u.vram_peak)}) : "";
      accounted += g.used;
      const oLbl = anon ? otherJobLabel(j) : "";
      segs.push(seg(100 * g.used / g.total, anon ? otherPersonColor(j) : color(j.project),
        anon ? `${oLbl} · ${mb2g(g.used)} GiB${pk}` : t("member.home_seg_eph_vram_tip", {proj: j.project, name: j.name, gb: mb2g(g.used), pk}),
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
        const srcDesc = procMb > 0 ? t("member.home_seg_proc_src", {pids: ps.map(p => p.pid).join(","), hpids: ps.map(p => p.hpid).join(",")}) : t("member.home_seg_per_card_src");
        segs.push(seg(100 * mb / g.total, color(j.project), `${j.project} · ${j.name}\n${mb2g(mb)} GiB（${srcDesc}）`, j.name));
      }
      const resv = (uInfo.isUnsplit && !(mb > 0)) ? 0 : cardResvMb(j, mb);
      if (resv > 256) {
        resvSum += resv;
        resvLines.push(t("member.home_seg_resv_gpu", {name: j.name, gb: mb2g(resv), src: j.est?.src || ""}));
      }
    }
    for (const [who, mb] of otherMbByPerson.entries()) {
      if (mb > 0) segs.push(seg(100 * mb / g.total, personColor(who), `${who} · ${mb2g(mb)} GiB`, who));
    }
    if (otherAnonMb > 0) {
      hasAnonOther = true;
      segs.push(seg(100 * otherAnonMb / g.total, "var(--faint)", t("member.home_seg_other_vram_tip", {gb: mb2g(otherAnonMb)}), t("member.home_other_usage")));
    }
    for (const [who, rMb] of otherResvByPerson.entries()) {
      if (rMb > 256) {
        resvSum += rMb;
        resvLines.push(t("member.home_seg_resv_other_gpu", {who, gb: mb2g(rMb)}));
      }
    }
    if (otherResvAnon > 256) {
      resvSum += otherResvAnon;
      resvLines.push(t("member.home_seg_resv_other_gpu", {who: t("member.home_other_usage"), gb: mb2g(otherResvAnon)}));
    }
    for (const p of mine.filter(p => p.owner !== "job" && p.owner !== "other_job")) {
      const lab = p.owner === "keepalive" ? t("member.home_seg_gpu_ka")
        : p.comm || p.hpid != null ? t("member.home_seg_ext_proc_pid", {comm: p.comm || "", hpid: p.hpid}) : t("member.home_seg_ext_proc");
      segs.push(seg(100 * p.mb / g.total, p.owner === "keepalive" ? "var(--faint)" : "var(--muted)", `${lab}\n${mb2g(p.mb)} GiB`, p.owner === "keepalive" ? t("member.home_tag_keepalive") : p.comm || "", "hatch"));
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
      ? t("member.home_seg_rest_mps", {gb: mb2g(rest)})
      : t("member.home_seg_rest_vram", {gb: mb2g(rest)});
    segs.push(seg(100 * rest / g.total, "var(--line)", restTip));
  }
  const sumW = Math.min(100, segs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
  const acctMb = g.used + resvSum, acctPct = g.total ? Math.min(100, 100 * acctMb / g.total) : 0;
  const mark = resvSum > 0 && acctPct > sumW
    ? `<b class="acct-mark" style="left:${acctPct}%" ${tip(t("member.home_seg_acct_gpu_tip", {acct: mb2g(acctMb), tot: mb2g(g.total), resv: mb2g(resvSum), lines: resvLines.join("\n")}))}></b>` : "";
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
  let resvSum = 0, hasAnonOther = false;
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
      j.kind === "ephemeral" ? t("member.home_seg_mem_eph_tip", {proj: j.project, name: j.name, gb: g1(r), pk: j.use.ram_peak != null ? g1(j.use.ram_peak) : "—"})
        : t("member.home_seg_mem_tip", {proj: j.project, name: j.name, gb: g1(r), pk: g1(j.use.ram_peak), nproc: j.use.nproc}),
      j.name));
    if (resv > 0.2) {
      resvSum += resv;
      resvLines.push(t("member.home_seg_resv_ram", {name: j.name, gb: g1(resv), src: j.est?.ram_src || ""}));
    }
  }
  for (const [who, info] of otherByPerson.entries()) {
    if (info.ram > 0) segs.push(seg(100 * info.ram / m.limit, personColor(who), `${who} · ${g1(info.ram)} GiB`, who));
    if (info.resv > 0.2) {
      resvSum += info.resv;
      resvLines.push(t("member.home_seg_resv_other_gpu", {who, gb: g1(info.resv)}));
    }
  }
  if (otherAnon.ram > 0) {
    hasAnonOther = true;
    segs.push(seg(100 * otherAnon.ram / m.limit, "var(--faint)", t("member.home_seg_other_vram_tip", {gb: g1(otherAnon.ram)}), t("member.home_other_usage")));
  }
  if (otherAnon.resv > 0.2) {
    resvSum += otherAnon.resv;
    resvLines.push(t("member.home_seg_resv_other_gpu", {who: t("member.home_other_usage"), gb: g1(otherAnon.resv)}));
  }
  const mp = memParts(m, jobs.reduce((a, j) => a + (j.use.ram || 0), 0)), anon = mp.anon;
  if (mp.sys > 0.2) segs.push(seg(100 * mp.sys / m.limit, "var(--muted)", t("member.home_seg_mem_sys", {gb: g1(mp.sys)}), "", "hatch"));
  if (mp.cache > 0.2) segs.push(seg(100 * mp.cache / m.limit, "var(--line)", t("member.home_seg_mem_cache", {gb: g1(mp.cache)})));
  // 记账标线按放行口径（anon + sum(resv)）定位，不叠加页缓存
  const sumW = Math.min(100, segs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
  const acctRam = anon + resvSum, acctPct = m.limit ? Math.min(100, 100 * acctRam / m.limit) : 0;
  const mark = resvSum > 0 && acctPct > sumW
    ? `<b class="acct-mark" style="left:${acctPct}%" ${tip(t("member.home_seg_acct_ram_tip", {acct: g1(acctRam), lim: g1(m.limit), resv: g1(resvSum), lines: resvLines.join("\n")}))}></b>` : "";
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
  const sc = viewScope(), hk = sc === "all" ? `${id}:all` : id, c = HSER[hk], gen = D.generated;
  if (c && (c.busy || c.gen === gen || (c.err && c.errGen === gen))) return;
  setTimeout(() => loadHostSeries(id));
}
async function loadHostSeries(id) {
  const sc = viewScope(), hk = sc === "all" ? `${id}:all` : id, gen = D.generated, cur = HSER[hk];
  if (!LIVE || !id || (cur && (cur.busy || cur.gen === gen || (cur.err && cur.errGen === gen)))) return;
  const key = "hser:" + hk;
  if (!cur?.rows) etagClear(key);
  const prevRows = cur?.rows || null, hadErr = !!cur?.err;
  HSER[hk] = {rows: prevRows, gen: cur?.gen ?? null, busy: true, err: null, errGen: null};
  let changed = false;
  try {
    const res = await etagFetch(withScope(`api/host/${encodeURIComponent(id)}/series.json`, sc), key, {retry: true});
    if (res.notModified) {
      HSER[hk] = {rows: prevRows || [], gen, busy: false, err: null, errGen: null};
      changed = prevRows == null || hadErr;
    } else {
      const rows = Array.isArray(res.body?.series) ? res.body.series : [];
      HSER[hk] = {rows, gen, busy: false, err: null, errGen: null};
      changed = true;
    }
  } catch (e) {
    HSER[hk] = {rows: prevRows, gen: cur?.gen ?? null, busy: false, err: e.message || String(e), errGen: gen};
    changed = prevRows == null;
  }
  const cr = route();
  if (changed && ((cr.kind === "host" && cr.id === id) || (cr.drw?.k === "host" && cr.drw.id === id))) render(false);
}

function resCard(h) {
  const st = h.status, info = st.info, now = D.generated, t0 = now - RANGE * 3600;
  const lazySer = !Array.isArray(h.series) && !!h.series_omitted && LIVE;
  if (lazySer) ensureHostSeries(h.id);
  const hser = HSER[viewScope() === "all" ? `${h.id}:all` : h.id], serRows = Array.isArray(h.series) ? h.series : (hser?.rows || []);
  const serLoading = lazySer && hser?.rows == null && !hser?.err, serErr = lazySer && hser?.rows == null && !!hser?.err;
  const rows = serRows.filter(r => r.t >= t0), grp = "h:" + h.id, gs = info.gpus || [];
  SPKG[grp] = {t0, t1: now, at: tv => { const r = nearest(rows, tv); return r ? `${ts(r.t)}\n${t("member.home_res_sp_mem", {mem: g1(r.mem), lim: g1(r.lim), anon: r.anon != null ? t("member.home_res_sp_anon", {anon: g1(r.anon)}) : ""})}`
    + (r.gpu || []).map((g, k) => t("member.home_res_sp_gpu", {i: gs[k]?.i ?? k, used: mb2g(g[0]), tot: mb2g(g[1]), util: pctText(g[3])})).join("")
    + (r.cpu != null ? t("member.home_res_sp_cpu", {cpu: g1(r.cpu), thr: r.thr ? t("member.home_res_sp_thr", {thr: g1(r.thr)}) : ""}) : "")
    + (r.nfs != null ? t("member.home_res_sp_nfs", {ms: g1(r.nfs)}) : "") + (r.busy != null ? t("member.home_res_sp_busy", {pct: Math.round(r.busy)}) : "") : ""; }};
  const sp = (f, opt) => rows.length > 1 ? spark(grp, t0, now, rows.map(r => [r.t, f(r)]), opt)
    : serLoading ? `<span class="sm mut">${esc(t("member.home_res_sp_loading"))}</span>` : serErr ? `<span class="sm mut">${esc(t("member.home_res_sp_err"))}</span>` : `<span>${esc(t("member.home_res_sp_few"))}</span>`;
  const row = (l, bar, v, spk, lt = "") => `<span class="l" ${lt ? tip(lt) : ""}>${l}</span>${bar}<span class="v">${v}</span><div class="spk">${spk}</div>`;
  const big = (segs, marks = "") => segBar(segs, {cls: "bar big", marks});
  const hCards = hostGpuCards(h, {isOtherJob, visibleProject, projLabel: p => pname(p), projColor: p => color(p), etaOf, admin: !LIVE});
  const gpuDiag = hostGpuDiag(h);
  let s = "", hasGpuAnonOther = false, hasUnknownVram = false, hasUnavailVram = false, hasExtVram = false;
  if (!gs.length && gpuDiag.hasIssue) {
    const bkBadge = gpuDiag.backend === "rocm" ? `<span class="badge b-mute tag-sm">${esc(t("common.gpu_rocm_badge"))}</span> ` : "";
    const stBadge = `<span class="badge ${gpuDiag.badgeCls || "b-mute"} tag-sm">${esc(gpuDiag.badge)}</span>`;
    s += row("GPU", big([]), `${bkBadge}${stBadge}<span class="mut"> ${esc(gpuDiag.errorText || gpuDiag.tip)}</span>`, `<span class="sm mut">—</span>`, gpuDiag.tip);
  }
  gs.forEach((g, k) => {
    const isMps = g.backend === "mps", isRocm = g.backend === "rocm", room = st.room?.gpus?.[g.uuid], nm = gs.length > 1 ? `GPU ${g.i} ` : "GPU ";
    const uInfo = gpuUnacctInfo(h, g), up = uInfo.paused, umb = uInfo.mb;
    if (uInfo.isUnknown) hasUnknownVram = true;
    else if (uInfo.isUnavailable) hasUnavailVram = true;
    else if (uInfo.isExternal && uInfo.active) hasExtVram = true;
    const cardSt = hCards?.cards?.[k];
    const holdBadge = cardSt?.holdText ? ` <span class="badge b-warn" ${tip(cardSt.holdText)}>${esc(t("member.home_res_hold_badge"))}</span>` : "";
    const ownerBadge = !up && cardSt?.ownerPaused ? ` <span class="badge b-warn" ${tip(t("member.home_res_owner_paused_tip"))}>${esc(t("member.home_res_owner_paused"))}</span>` : "";
    const hostExclBadge = !up && cardSt?.hostExclLocked ? ` <span class="badge b-warn" ${tip(t("member.home_res_host_excl_tip"))}>${esc(t("member.home_res_host_excl"))}</span>` : "";
    const kaBadge = gs.length > 1 && cardSt?.state === "ka" ? ` <span class="badge b-mute" ${tip(t("member.home_res_ka_tip"))}>${esc(t("member.home_tag_keepalive"))}</span>` : "";
    const rocmBadge = isRocm ? ` <span class="badge b-mute">${esc(t("common.gpu_rocm_badge"))}</span>` : "";
    const diagBadge = gpuDiag.stale ? ` <span class="badge b-warn" ${tip(gpuDiag.tip)}>${esc(t("common.gpu_stale_badge"))}</span>`
      : (gpuDiag.hasIssue && !(uInfo.isUnavailable && up)) ? ` <span class="badge b-warn" ${tip(gpuDiag.tip)}>${esc(gpuDiag.errorText || gpuDiag.badge)}</span>` : "";
    const neutralBadge = (uInfo.isUnsplit || uInfo.isUnavailable)
      ? ` <span class="badge ${uInfo.badgeCls}" ${tip(uInfo.tip)}>${esc(uInfo.badge)}</span>`
      : "";
    const uNote = isMps
      ? ` <span class="badge b-mute" ${tip(t("member.home_res_mps_tip"))}>MPS</span>`
        + (room != null ? `<span class="mut" ${tip(t("member.home_res_room_mps_tip"))}>${esc(t("member.home_res_room_v", {gb: mb2g(room)}))}</span>` : "")
      : (uInfo.isExternal && up)
      ? `${rocmBadge}${diagBadge} <span class="badge b-warn" ${tip(uInfo.tip)}>${esc(t("member.home_res_ext_paused"))}</span>`
      : (uInfo.isUnavailable && up)
      ? `${rocmBadge}${neutralBadge}${diagBadge}`
      : rocmBadge + diagBadge + (room != null && !gpuDiag.stale ? `<span class="mut" ${tip(t("member.home_res_room_gpu_tip"))}>${esc(t("member.home_res_room_v", {gb: mb2g(room)}))}</span>` : "")
        + (uInfo.isExternal && umb >= UNACCT_VRAM_MIN_MB ? `<span class="mut" ${tip(uInfo.tip)}>${esc(t("member.home_res_ext_used", {gb: mb2g(umb)}))}</span>` : "")
        + neutralBadge + ownerBadge + hostExclBadge + holdBadge + kaBadge;
    const gsBar = gpuSegs(h, g);
    if (gsBar.hasAnonOther) hasGpuAnonOther = true;
    const vramTxt = finiteNum(g.total) > 0
      ? `${finiteNum(g.used) != null ? mb2g(g.used) : "—"} / ${mb2g(g.total)} GiB`
      : "—";
    s += row(nm + esc(t(isMps ? "member.home_res_vram_mps_lbl" : "member.home_res_vram_lbl")), big(gsBar.segs, gsBar.mark), `${vramTxt}${uNote}`,
      sp(r => r.gpu?.[k] ? 100 * r.gpu[k][0] / r.gpu[k][1] : null), `GPU ${g.i}：${g.name || ""}${isRocm ? " · ROCm" : ""}${isMps ? t("member.home_res_gpu_tip_mps") : ""}`);
    const U = utilText(gpuBusy(h, g.i), g.util);      // 吃满程度（只有保活时按 0，#51）：条、数与小曲线都是近 10 分钟平均（小曲线是 series 卡的第 4 项，#665）
    if (isMps) {
      s += row(nm + esc(t("member.home_res_util_lbl")), big([]), `—<span class="mut">${esc(t("member.home_res_mps_no_util"))}</span>`, `<span class="sm mut">—</span>`,
        `${g.name || "Apple Silicon (MPS)"}\n${t("member.home_res_mps_no_util_tip")}`);
    } else if (U.v == null) {
      s += row(nm + esc(t("member.home_res_util_lbl")), big([]), `—<span class="mut"> ${esc(t("common.gpu_util_unavail"))}</span>`,
        sp(r => r.gpu?.[k]?.[3]), U.tip);
    } else {
      s += row(nm + esc(t("member.home_res_util_lbl")), big([{w: U.v, bg: "var(--accent)", op: 0.6}]), `${U.big}${U.sub ? `<span class="mut">${esc(U.sub)}</span>` : ""}`,
        sp(r => r.gpu?.[k]?.[3]), t("member.home_res_util_tip", {span: U.span, tip: U.tip}));
    }
  });
  const m = info.mem;
  if (m) {
    const peakExtra = m.peak ? t("member.home_res_mem_peak", {gb: g1(m.peak)}) : null;
    const badExtra = [m.failcnt ? t("member.home_res_mem_failcnt", {n: m.failcnt}) : null, m.oom_kill ? t("member.home_res_mem_oom", {n: m.oom_kill}) : null].filter(Boolean);
    const extra = [peakExtra, ...badExtra].filter(Boolean);
    const mLbl = esc(t(m.src === "cgroup" ? "member.home_res_mem_cgroup" : m.src === "vm_stat" ? "member.home_res_mem_macos" : "member.home_lbl_mem"));
    const msBar = memSegs(h);
    const gateMark = `<b style="left:90%" ${tip(t("member.home_res_mem_gate_tip"))}></b>`;
    s += row(mLbl, big(msBar.segs, msBar.mark + gateMark),
      `${g1(m.used)} / ${g1(m.limit)} GiB${m.anon != null ? `<span class="mut" ${tip(t("member.home_res_mem_anon_tip"))}>${esc(t("member.home_res_mem_anon_v", {gb: g1(m.anon)}))}</span>` : ""}${st.room?.ram != null ? `<span class="mut" ${tip(t("member.home_res_mem_room_tip"))}>${esc(t("member.home_res_room_v", {gb: g1(st.room.ram)}))}</span>` : ""}${badExtra.length ? ` <span style="color:var(--bad)">${esc(badExtra.join("，"))}</span>` : ""}`,
      sp(r => r.lim ? 100 * (r.anon ?? r.mem) / r.lim : null, {ref: 90}), [t(m.src === "vm_stat" ? "member.home_res_mem_src_mac" : "member.home_res_mem_src_cg"), t("member.home_res_mem_spark_note"), ...extra].join("\n"));
  }
  const pr = info.press || {}, PSI = {cpu: "CPU", io: t("member.home_res_psi_io"), memory: t("member.home_res_psi_mem")};
  const psiT = k => pr.psi?.[k] != null ? t("member.home_res_psi_tip", {what: PSI[k], pct: g1(pr.psi[k])}) : "";
  const cpuDisp = hostCpuDisplay(info), q = cpuDisp.total;
  if (cpuDisp.used != null && q) {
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
        t("member.home_res_cpu_job_tip", {proj: j.project, name: j.name, cores: g1s(c), over: ov[j.project + "|" + j.name] ? t("member.home_res_cpu_over", {give: ov[j.project + "|" + j.name].give, meas: g1(ov[j.project + "|" + j.name].cores)}) : ""}),
        j.name));
      if (resv > 0.05) {
        cpuResvSum += resv;
        cpuResvLines.push(t("member.home_res_cpu_resv_line", {name: j.name, gb: g1(resv), src: j.est?.cpu_src || ""}));
      }
    }
    for (const [who, infoC] of otherCpuByPerson.entries()) {
      if (infoC.cores > 0) csegs.push(seg(100 * infoC.cores / q, personColor(who), t("member.home_res_cpu_who_tip", {who, cores: g1(infoC.cores)}), who));
      if (infoC.resv > 0.05) {
        cpuResvSum += infoC.resv;
        cpuResvLines.push(t("member.home_seg_resv_other_gpu", {who, gb: g1(infoC.resv)}));
      }
    }
    if (otherCpuAnon.cores > 0) csegs.push(seg(100 * otherCpuAnon.cores / q, "var(--faint)", t("member.home_res_cpu_who_tip", {who: t("member.home_other_usage"), cores: g1(otherCpuAnon.cores)}), t("member.home_other_usage")));
    if (otherCpuAnon.resv > 0.05) {
      cpuResvSum += otherCpuAnon.resv;
      cpuResvLines.push(t("member.home_seg_resv_other_gpu", {who: t("member.home_other_usage"), gb: g1(otherCpuAnon.resv)}));
    }
    const otherCpu = info.cpu_used - js.reduce((a, j) => a + (j.use?.cores || 0), 0);
    if (otherCpu > 0.05) csegs.push(seg(100 * otherCpu / q, "var(--muted)", t("member.home_res_cpu_other_proc", {n: g1(otherCpu)}), "", "hatch"));
    const cpuSumW = Math.min(100, csegs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
    const acctCpu = info.cpu_used + cpuResvSum, acctCpuPct = q ? Math.min(100, 100 * acctCpu / q) : 0;
    const cpuMark = cpuResvSum > 0 && acctCpuPct > cpuSumW
      ? `<b class="acct-mark" style="left:${acctCpuPct}%" ${tip(t("member.home_res_cpu_acct_tip", {acct: g1(acctCpu), q: g1(q), resv: g1(cpuResvSum), lines: cpuResvLines.join("\n")}))}></b>` : "";
    const cpuHeadTip = info.os === "darwin"
      ? t("member.home_res_cpu_head_mac", {nproc: info.nproc ?? "—", quota: info.cpu_quota ? t("member.home_res_cpu_quota_n", {n: g1(info.cpu_quota)}) : t("member.home_res_cpu_quota_unset"), def: info.cpu_quota_src === "macos_default" ? t("member.home_res_cpu_mac_def") : ""})
      : cpuDisp.softQuota ? cpuDisp.tip
      : t("member.home_res_cpu_head_linux", {nproc: info.nproc ?? "—", quota: info.cpu_quota ? " " + t("member.home_res_cpu_quota_n", {n: g1(info.cpu_quota)}) : t("member.home_res_cpu_linux_unread")});
    s += row("CPU", big(csegs, cpuMark),
      `${esc(t("member.home_res_cpu_val_cores", {used: g1s(cpuDisp.used), q: cpuDisp.totalText}))}${cpuDisp.quotaNote ? `<span class="mut" ${tip(cpuDisp.tip)}>${esc(cpuDisp.quotaNote)}</span>` : ""}${st.room?.cpu_cap != null ? `<span class="mut" ${tip(t("member.home_res_cpu_acct_tip_long"))}>${esc(t("member.home_res_cpu_acct_lbl", {acct: g1(acct), cap: st.room.cpu_cap}))}</span>` : ""}${rc != null ? `<span class="mut" ${tip(t("member.home_res_cpu_room_tip"))}>${esc(t("member.home_res_room_v", {gb: g1(Math.max(0, rc))}))}</span>` : ""}${thrTag(h, "mut")}`,
      sp(r => r.cpu != null ? 100 * r.cpu / q : null),
      t("member.home_res_cpu_full_tip", {head: cpuHeadTip, psi: psiT("cpu")}));
  }
  const hc = hostCaps(h), isEph = hc.source === "ephemeral", isLoc = hc.home?.[0] === "local";
  const x = (isEph || isLoc) ? null : sharedParts();
  if (isEph) {
    for (const d of h.storage || []) {
      const used = Math.max(0, (d.total_gb || 0) - (d.avail_gb || 0));
      const pctUsed = d.total_gb > 0 ? Math.min(100, 100 * used / d.total_gb) : 0;
      const low = d.kind === "cloud" && d.avail_gb < 1;
      const kindTag = t(d.kind === "cloud" ? "member.home_res_disk_cloud" : "member.home_res_disk_temp");
      s += row(`${esc(d.label)} <span class="mut sm">[${esc(kindTag)}]</span>`,
        big([{w: pctUsed, bg: `var(${low ? "--bad" : "--accent"})`, op: 0.65}]),
        `<span style="${low ? "color:var(--bad);font-weight:600" : ""}">${esc(t("member.home_res_disk_avail", {avail: g1(d.avail_gb), tot: g1(d.total_gb)}))}</span>`,
        `<span class="sm mut">${esc(t(d.kind === "cloud" ? "member.home_res_disk_persist" : "member.home_res_disk_ephem"))}</span>`,
        t(d.kind === "cloud" ? "member.home_res_disk_cloud_tip" : "member.home_res_disk_temp_tip", {path: d.path}));
    }
  } else if (isLoc && h.work_disk) {
    const wd = h.work_disk, recN = (wd.reclaimable || []).length, gOn = !!(wd.disk_gate?.on || h.status?.disk_gate?.on);
    const badge = gOn ? ` <span class="badge b-bad">${esc(t("member.home_res_wd_paused"))}</span>` : recN ? ` <span class="badge b-warn">${esc(t("member.home_res_wd_reclaim", {n: recN}))}</span>` : "";
    s += row(esc(t("member.home_res_wd_lbl")), workDiskBar(wd, false),
      `<span style="${wd.low || gOn ? "color:var(--bad)" : ""}">${esc(t("member.home_res_disk_avail", {avail: Math.round((wd.free || 0) / GIB), tot: Math.round((wd.total || 0) / GIB)}))}</span><span class="mut">${esc(t("member.home_res_wd_ws", {ws: wd.work_b != null ? GB(wd.work_b) + " GiB" : t("member.home_res_wd_pending"), quota: wd.quota_gb ? t("member.home_res_wd_quota", {gb: wd.quota_gb}) : ""}))}</span>${badge}`,
      `<span class="sm mut">${esc(t("member.home_res_wd_only_this"))}</span>`,
      t("member.home_res_wd_tip", {root: wd.root, warn: wd.warn_gb, stop: wd.stop_gb}));
  } else if (x) {
    const dkLazy = !!D.disk?.detail_omitted && LIVE;
    if (dkLazy) ensureDiskDetail();
    const dkFull = diskDetailData();
    const pts = (dkFull?.hist || []).filter(r => r[0] >= now - 7 * 86400).map(r => [r[0], x.dk.total - r[1] / GIB]), dg = "d:" + h.id;
    SPKG[dg] = {t0: now - 7 * 86400, t1: now, at: tv => { const r = nearest(pts, tv, r => r[0]); return r ? t("member.home_res_dk_sp_tip", {ts: ts(r[0]), gb: g1(r[1])}) : ""; }};
    const lo = Math.min(x.dk.warn_gb || 0, ...pts.map(r => r[1])) * 0.9, hi = Math.max(1, ...pts.map(r => r[1])) * 1.05;
    const eta = x.dk.eta_days;
    const dkSpk = pts.length > 1 ? spark(dg, now - 7 * 86400, now, pts, {lo, hi, ref: x.dk.warn_gb, gap: 3 * 3600}) + esc(t("member.home_res_dk_7d"))
      : dkLazy && !DISK_DET.d ? (DISK_DET.err ? `<span class="sm mut">${esc(t("member.home_res_dk_7d_err"))}</span>` : `<span class="sm mut">${esc(t("member.home_res_dk_7d_loading"))}</span>`) : esc(t("member.home_res_dk_7d_wait"));
    s += row(`<a href="#/disk">${esc(t("member.home_shared_drive"))}</a>`, sharedBar(x, false), `<span style="${x.dk.free < x.dk.warn_gb ? "color:var(--bad)" : ""}">${esc(t("member.home_res_dk_free_int", {free: Math.round(x.dk.free), tot: Math.round(x.dk.total)}))}</span>${eta != null ? `<span class="mut" style="${eta < 3 ? "color:var(--bad)" : ""}">${esc(t("member.home_res_dk_eta_days", {d: eta}))}</span>` : ""}`,
      dkSpk,
      t("member.home_res_dk_tip", {path: x.dk.path, prog: diskProg(dkFull || D.disk), warn: x.dk.warn_gb, who: LIVE && ME && !ME.admin ? (D.disk?.by_person?.length ? t("member.home_res_dk_tip_user_all") : t("member.home_res_dk_tip_user_me")) : t("member.home_res_dk_tip_adm")}));
  }
  const nf = h.standalone ? null : pr.nfs;
  if (nf) {                                       // 共享盘读写延迟：条的一半是近 14 天基线（竖线），超过基线变红
    const hi = 2 * nf.base, w = nf.ms == null ? 0 : Math.min(100, 100 * nf.ms / hi);
    s += row(esc(t("member.home_res_nfs_lbl")), big([{w, bg: `var(${nf.slow ? "--bad" : "--accent"})`, op: 0.6}], `<b style="left:50%" ${tip(t("member.home_res_nfs_base_tip", {ms: g1(nf.base)}))}></b>`),
      `${nf.ms == null ? `<span class="mut">${esc(t("member.home_res_nfs_idle"))}</span>` : esc(t("member.home_res_nfs_val", {ms: g1(nf.ms)}))}<span class="mut">${esc(t("member.home_res_nfs_base_sub", {ms: g1(nf.base)}))}</span>`,
      sp(r => r.nfs, {lo: 0, hi: Math.max(hi, ...rows.map(r => r.nfs || 0)), ref: nf.base}),
      t("member.home_res_nfs_tip", {
        path: nf.path, addr: nf.addr || "—", ops: g1(nf.ops), mib: g1(nf.mib), minOps: nf.min_ops, floor: nf.floor,
        samp: nf.n < nf.need ? t("member.home_res_nfs_samp_low", {n: nf.n, need: nf.need, floor: nf.floor}) : t("member.home_res_nfs_samp_ok", {n: nf.n}),
        slow: nf.slow ? t("member.home_res_nfs_slow_now") : "", psi: psiT("io"),
      }));
  }
  const sg = st.storage || {}, L = hostLw(h);
  if (L) {
    const ht = heatTag(lwHeat(L));
    s += row(esc(t("member.home_res_lw_lbl")), lwBar(L, sg.local), lwVal(L) + (ht ? " " + ht : ""), esc(t(h.borrow ? "member.home_res_lw_borrow_wipe" : "member.home_res_lw_renew_wipe")),
      t("member.home_res_lw_tip", {base: LW_TIP}));
  }
  const dk = pr.disk;
  if (dk) s += row(esc(t("member.home_res_dk_io_lbl")), big([{w: dk.busy ?? 0, bg: "var(--accent)", op: 0.6}]),
    dk.busy == null ? "—" : `${esc(t("member.home_res_dk_busy", {pct: Math.round(dk.busy)}))}${dk.await != null ? `<span class="mut">${esc(t("member.home_res_dk_await", {ms: g1(dk.await)}))}</span>` : ""}`, sp(r => r.busy),
    t("member.home_res_dk_io_tip", {dev: dk.dev, psi: psiT("io")}));
  const ps = [...new Set([...jobsOf(h).map(j => j.project).filter(Boolean), ...Object.keys(x?.byP || {}), ...Object.keys(sg.local || {})])];
  const any = k => (st.gpu_procs || []).some(p => p.owner === k);
  const otherJobsH = jobsOf(h).filter(isOtherJob);
  const otherGpsH = (st.gpu_procs || []).filter(p => p.owner === "other_job");
  const otherPeople = [...new Set([...otherJobsH, ...otherGpsH].map(otherPersonName).filter(Boolean))];
  const hasAnonOther = hasGpuAnonOther || otherJobsH.some(j => !otherPersonName(j));
  const hasScratch = Object.values(sg.local || {}).some(v => v?.scratch);
  const lg = `<div class="legend">${ps.map(p => `<span><span class="dot" style="background:${color(p)}"></span>${esc(p)}</span>`).join("")}
    ${otherPeople.map(who => `<span><span class="dot" style="background:${personColor(who)}"></span>${esc(who)}</span>`).join("")}
    ${hasAnonOther ? `<span><span class="dot" style="background:var(--faint)"></span>${esc(t("member.home_other_usage"))}</span>` : ""}
    <span><span class="mark-dot"></span>${esc(t("member.home_res_lg_mark"))}</span>
    ${hasScratch ? `<span><span class="dot" style="background:var(--muted);opacity:.4"></span>${esc(t("member.home_res_lg_scratch"))}</span>` : ""}
    ${any("keepalive") ? `<span><span class="dot" style="background:var(--faint)"></span>${esc(t("member.home_seg_gpu_ka"))}</span>` : ""}
    ${hasUnknownVram ? `<span><span class="dot hatch-soft" style="background:var(--vram-unknown)"></span>${esc(t("member.home_res_lg_unknown"))}</span>` : ""}
    ${hasUnavailVram ? `<span><span class="dot hatch-soft" style="background:var(--vram-unavail)"></span>${esc(t("member.home_query_fail"))}</span>` : ""}
    ${hasExtVram ? `<span><span class="dot hatch" style="background:var(--warn)"></span>${esc(t("member.home_ext_gpu"))}</span>` : ""}
    ${x?.common.length ? `<span><span class="dot" style="background:var(--faint)"></span>${esc(t("member.home_res_lg_common"))}</span>` : ""}
    ${x?.rest.length ? `<span><span class="dot" style="background:var(--muted)"></span>${esc(t("member.home_res_lg_rest"))}</span>` : ""}
    <span><span class="dot hatch" style="background:var(--muted)"></span>${esc(t("member.home_res_lg_hatch"))}</span>
    ${L?.risk ? `<span><span class="dot hatch" style="background:var(--heat)"></span>${esc(t("member.home_res_lg_lw_risk"))}</span>` : ""}<span>${esc(t("member.home_res_lg_hover"))}</span></div>`;
  return `<div class="card"><div class="chd"><b>${esc(t("member.home_res_title"))}</b><span class="sm mut">${esc(t("member.home_res_range_sub", {r: RANGE}))}</span>
    <span class="seg">${[6, 24].map(r => `<button data-range="${r}" class="${r === RANGE ? "on" : ""}">${esc(t("member.home_res_range_btn", {r}))}</button>`).join("")}</span></div>
    <div class="rs">${s}</div>${lg}</div>`;
}
