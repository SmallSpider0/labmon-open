/* ---------- 全站公告管理抽屉（#/announcements，Issue #1291） ----------
   - 仅管理员可打开抽屉查看全部手工公告（D.announcements_all / GET api/announcements 的 all）；
   - 写操作（发布 / 编辑 / 撤下）严格限内网入口 + admin 作用域 + 可写主节点（canAnnounceWrite）；
   - 4 个一键快捷模板仅填充手工预告草稿，不触发真实维护或目标暂停；
   - 草稿驻留 ANN_DRW，编辑或输入期间定时轮询绝不冲掉用户输入，请求失败保留草稿并展示服务端 error。 */

const ANNOUNCE_TEMPLATES = Object.freeze([
  Object.freeze({id: "maint", level: "warn", dur: "4h", scopeKind: "all", labelKey: "admin.announce_tpl_maint_label", titleKey: "admin.announce_tpl_maint_title", bodyKey: "admin.announce_tpl_maint_body"}),
  Object.freeze({id: "pool", level: "warn", dur: "1h", scopeKind: "firstPool", labelKey: "admin.announce_tpl_pool_label", titleKey: "admin.announce_tpl_pool_title", bodyKey: "admin.announce_tpl_pool_body"}),
  Object.freeze({id: "disk", level: "warn", dur: "24h", scopeKind: "all", labelKey: "admin.announce_tpl_disk_label", titleKey: "admin.announce_tpl_disk_title", bodyKey: "admin.announce_tpl_disk_body"}),
  Object.freeze({id: "feature", level: "info", dur: "3d", scopeKind: "all", labelKey: "admin.announce_tpl_feature_label", titleKey: "admin.announce_tpl_feature_title", bodyKey: "admin.announce_tpl_feature_body"}),
]);

const ANN_DUR_SECONDS = Object.freeze({"1h": 3600, "4h": 14400, "24h": 86400, "3d": 259200});
const ANN_DUR_ORDER = Object.freeze(["1h", "4h", "24h", "3d", "none", "custom"]);
const annDurLabel = k => t(`admin.announce_dur_${k}`);
const annMsgText = v => !v ? "" : (typeof v === "string" ? v : t(v.key, v.params));
const ANN_URGENT_MAX_S = 86400;

let ANN_DRW = null;

const canAnnounceManage = () => LIVE && !!ME?.admin;
const canAnnounceWrite = () => canAnnounceManage() && !LANOFF() && ME?.entry === "lan" && !!ME?.scopes?.includes("admin") && D?.server?.role !== "standby";

function announceReadonlyTip() {
  if (!LIVE || !ME?.admin) return t("admin.announce_ro_admin_only");
  if (D?.server?.role === "standby") return t("admin.announce_ro_standby");
  if (LANOFF()) return t("admin.announce_ro_lan_off");
  if (ME.entry !== "lan") return t("admin.announce_ro_entry");
  if (!ME.scopes?.includes("admin")) return t("admin.announce_ro_scope");
  return "";
}

function annNext5Min(baseSec = Date.now() / 1000) {
  const d = new Date(baseSec * 1000);
  const m = d.getMinutes() + (d.getSeconds() || d.getMilliseconds() ? 1 : 0);
  d.setMinutes(Math.ceil(m / 5) * 5, 0, 0);
  return Math.floor(d.getTime() / 1000);
}

function annEpochToParts(sec) {
  const n = finiteNum(sec);
  if (n == null || n <= 0) return {date: "", hour: "00", min: "00"};
  const d = new Date(n * 1000);
  if (!Number.isFinite(d.getTime())) return {date: "", hour: "00", min: "00"};
  return {
    date: `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`,
    hour: pad(d.getHours()),
    min: pad(d.getMinutes()),
  };
}

function annPartsToEpoch(dateStr, hourStr, minStr) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(dateStr || "").trim());
  if (!m) return null;
  const hh = Number(hourStr), mm = Number(minStr);
  if (!Number.isInteger(hh) || hh < 0 || hh > 23 || !Number.isInteger(mm) || mm < 0 || mm > 59) return null;
  const yr = Number(m[1]), mo = Number(m[2]), dy = Number(m[3]);
  const d = new Date(yr, mo - 1, dy, hh, mm, 0, 0);
  if (!Number.isFinite(d.getTime()) || d.getFullYear() !== yr || d.getMonth() !== mo - 1 || d.getDate() !== dy) return null;
  const sec = Math.floor(d.getTime() / 1000);
  return sec > 0 ? sec : null;
}

function annPoolScopeValue(p) {
  const hid = typeof p?.host_id === "string" ? p.host_id.trim() : "";
  if (hid === "pool") return "pool:pool";
  if (hid.startsWith("pool:")) return hid;
  return `pool:${p.id}`;
}

function announceScopeOptions(currentScope = "all") {
  const opts = [{value: "all", label: t("admin.announce_scope_all_opt")}];
  const seen = new Set(["all"]);
  for (const p of D?.pool?.pools || []) {
    if (!p?.id && !p?.host_id) continue;
    const val = annPoolScopeValue(p);
    if (seen.has(val)) continue;
    seen.add(val);
    const pid = val.slice(5);
    const name = p.label || (pid === "pool" ? t("admin.announce_default_pool") : pid);
    opts.push({value: val, label: t("admin.announce_scope_pool_opt", {name, val})});
  }
  for (const h of D?.hosts || []) {
    if (!h?.id) continue;
    if (h.pool_id) {
      const pval = `pool:${h.pool_id}`;
      if (!seen.has(pval)) {
        seen.add(pval);
        opts.push({value: pval, label: t("admin.announce_scope_pool_opt", {name: h.pool_label || h.pool_id, val: pval})});
      }
    }
    if (h.pool || isPoolId(h.id) || h.id === DOMAIN_ID) continue;
    const hval = `host:${h.id}`;
    if (seen.has(hval)) continue;
    seen.add(hval);
    const lbl = h.label && h.label !== h.id ? (langResolved() === "en" ? `${h.label} (${h.id})` : `${h.label}（${h.id}）`) : h.id;
    opts.push({value: hval, label: t("admin.announce_scope_host_opt", {name: lbl})});
  }
  if (currentScope && !seen.has(currentScope)) {
    opts.push({value: currentScope, label: t("admin.announce_scope_orig_opt", {label: announceScopeLabel(currentScope, D)})});
  }
  return opts;
}

function annBlankForm() {
  const sParts = annEpochToParts(annNext5Min(Date.now() / 1000 + 3600));
  const eParts = annEpochToParts(annNext5Min(Date.now() / 1000 + 4 * 3600));
  return {
    advOpen: false,
    advDirty: false,
    level: "info",
    title: "",
    body: "",
    scope: "all",
    startMode: "now",
    origStartsAt: null,
    startDate: sParts.date,
    startHour: sParts.hour,
    startMin: sParts.min,
    durMode: "24h",
    endDate: eParts.date,
    endHour: eParts.hour,
    endMin: eParts.min,
    link: "",
    dismissible: true,
    notify: false,
  };
}

function annFormFromRow(row) {
  const f = annBlankForm();
  const lv = row.level === "urgent" || row.level === "warn" ? row.level : "info";
  f.level = lv;
  f.title = typeof row.title === "string" ? row.title : "";
  f.body = typeof row.body === "string" ? row.body : "";
  f.scope = typeof row.scope === "string" && row.scope ? row.scope : "all";
  f.link = typeof row.link === "string" ? row.link : "";
  f.dismissible = lv === "urgent" ? false : row.dismissible !== false;
  f.notify = false;
  const stSec = finiteNum(row.starts_at) ?? Math.floor(Date.now() / 1000);
  f.startMode = "keep";
  f.origStartsAt = stSec;
  const sp = annEpochToParts(stSec);
  f.startDate = sp.date; f.startHour = sp.hour; f.startMin = sp.min;
  const endSec = finiteNum(row.ends_at);
  if (endSec == null) {
    f.durMode = lv === "urgent" ? "24h" : "none";
  } else {
    const diff = Math.round(endSec - stSec);
    const matchDur = Object.entries(ANN_DUR_SECONDS).find(([k, s]) => s === diff && !(lv === "urgent" && k === "3d"));
    if (matchDur && endSec > Date.now() / 1000) {
      f.durMode = matchDur[0];
    } else {
      f.durMode = "custom";
    }
    const ep = annEpochToParts(endSec);
    f.endDate = ep.date; f.endHour = ep.hour; f.endMin = ep.min;
  }
  f.advOpen = !!(f.title || f.link || f.scope !== "all" || stSec > Date.now() / 1000
    || f.durMode !== "24h" || !f.dismissible);
  return f;
}

function announceLeave() {
  ANN_DRW = null;
}

function annEnsureState() {
  if (!ANN_DRW) {
    ANN_DRW = {
      visit: Date.now(),
      mode: "add",
      editId: "",
      dirty: false,
      busy: false,
      removingId: "",
      loading: false,
      err: "",
      note: "",
      list: Array.isArray(D?.announcements_all) ? D.announcements_all : null,
      form: annBlankForm(),
    };
    if (canAnnounceManage() && !Array.isArray(D?.announcements_all)) announceFetchAll(ANN_DRW.visit);
  } else if (!ANN_DRW.loading && Array.isArray(D?.announcements_all)) {
    ANN_DRW.list = D.announcements_all;
  }
  return ANN_DRW;
}

async function announceFetchAll(visit) {
  if (!ANN_DRW || ANN_DRW.visit !== visit || !canAnnounceManage()) return;
  ANN_DRW.loading = true;
  try {
    const res = await api("api/announcements", {cache: "no-store"}, {retry: true, json: true});
    if (!ANN_DRW || ANN_DRW.visit !== visit) return;
    if (res.ok && res.body && typeof res.body === "object") {
      if (Array.isArray(res.body.announcements)) D.announcements = res.body.announcements;
      if (Array.isArray(res.body.all)) {
        D.announcements_all = res.body.all;
        ANN_DRW.list = res.body.all;
      }
    }
  } catch (e) {}
  if (ANN_DRW && ANN_DRW.visit === visit) {
    ANN_DRW.loading = false;
    if (!selecting()) render("keep");
  }
}

function annComputeWindow(f, nowSec = Date.now() / 1000) {
  let startSec = Math.floor(nowSec);
  if (f.startMode === "keep" && finiteNum(f.origStartsAt) != null) startSec = Math.floor(f.origStartsAt);
  else if (f.startMode === "custom") startSec = annPartsToEpoch(f.startDate, f.startHour, f.startMin);
  if (startSec == null) return {startSec: null, endSec: null, err: t("admin.announce_err_start_invalid")};
  let endSec = null;
  if (f.durMode === "none") {
    endSec = null;
  } else if (f.durMode === "custom") {
    endSec = annPartsToEpoch(f.endDate, f.endHour, f.endMin);
    if (endSec == null) return {startSec, endSec: null, err: t("admin.announce_err_end_invalid")};
  } else {
    const durS = ANN_DUR_SECONDS[f.durMode] || 86400;
    endSec = startSec + durS;
  }
  if (endSec != null && endSec <= Math.max(startSec, nowSec)) {
    return {startSec, endSec, err: f.startMode === "keep" && f.durMode !== "custom"
      ? t("admin.announce_err_end_past_keep")
      : t("admin.announce_err_end_past")};
  }
  if (f.level === "urgent") {
    if (endSec == null || endSec - startSec > ANN_URGENT_MAX_S) {
      return {startSec, endSec, err: t("admin.announce_err_urgent_dur")};
    }
  }
  return {startSec, endSec, err: ""};
}

function announceValidate(f, nowSec = Date.now() / 1000) {
  const title = (f.title || "").trim(), body = (f.body || "").trim(), link = (f.link || "").trim();
  if (title.length > 80) return {field: "title", err: t("admin.announce_err_title_len")};
  if (!body) return {field: "body", err: t("admin.announce_err_body_req")};
  if (body.length > 500) return {field: "body", err: t("admin.announce_err_body_len")};
  if (link.length > 2048) return {field: "link", err: t("admin.announce_err_link_len")};
  if (link && !safeAnnounceLink(link)) return {field: "link", err: t("admin.announce_err_link_fmt")};
  const scopeOpts = announceScopeOptions(f.scope);
  if (!scopeOpts.some(o => o.value === f.scope)) return {field: "scope", err: t("admin.announce_err_scope")};
  const win = annComputeWindow(f, nowSec);
  const field = win.startSec == null ? "startDate" : f.durMode === "custom" ? "endDate" : "durMode";
  return {field: win.err ? field : "", err: win.err};
}

function annAdvancedSummary(f) {
  const at = prefix => `${f[prefix + "Date"] || t("admin.announce_pick_date")} ${f[prefix + "Hour"]}:${f[prefix + "Min"]}`;
  const start = f.startMode === "now" ? t("admin.announce_start_now")
    : t("admin.announce_start_at", {at: f.startMode === "keep" ? safeTs(f.origStartsAt) : at("start")});
  const duration = f.durMode === "custom" ? t("admin.announce_end_at", {at: at("end")}) : annDurLabel(f.durMode);
  const short = text => text.length > 24 ? text.slice(0, 23) + "…" : text;
  return [announceScopeLabel(f.scope, D), start, duration, short(f.title.trim()), short(f.link.trim()),
    !f.dismissible && t("admin.announce_no_dismiss"), f.notify && t("admin.announce_sync_push")].filter(Boolean).join(" · ");
}

function annHourMinSelects(prefix, hourVal, minVal, dis) {
  const curMin = Number(minVal);
  const mins = [];
  for (let m = 0; m < 60; m += 5) mins.push(pad(m));
  if (Number.isInteger(curMin) && curMin >= 0 && curMin <= 59 && !mins.includes(pad(curMin))) {
    mins.push(pad(curMin));
    mins.sort();
  }
  const hOpts = Array.from({length: 24}, (_, h) => `<option value="${pad(h)}"${pad(h) === hourVal ? " selected" : ""}>${esc(t("admin.announce_hour_opt", {h: pad(h)}))}</option>`).join("");
  const mOpts = mins.map(m => `<option value="${m}"${m === minVal ? " selected" : ""}>${esc(t("admin.announce_min_opt", {m}))}</option>`).join("");
  return `<select class="ain" data-annf="${prefix}Hour" aria-label="${esc(t(prefix === "start" ? "admin.announce_start_hour_aria" : "admin.announce_end_hour_aria"))}"${dis}>${hOpts}</select>`
    + `<select class="ain" data-annf="${prefix}Min" aria-label="${esc(t(prefix === "start" ? "admin.announce_start_min_aria" : "admin.announce_end_min_aria"))}"${dis}>${mOpts}</select>`;
}

function announceRowStatus(row, nowSec = Date.now() / 1000) {
  const st = finiteNum(row.starts_at) ?? 0;
  const ed = finiteNum(row.ends_at);
  const stTxt = safeTs(st) || "—";
  const edTxt = safeTs(ed);
  if (st > nowSec) {
    return {
      code: "scheduled",
      label: t("admin.announce_st_scheduled"),
      badgeCls: "b-acc",
      windowTxt: edTxt ? t("admin.announce_win_sched_end", {st: stTxt, ed: edTxt}) : t("admin.announce_win_sched_none", {st: stTxt}),
    };
  }
  if (ed != null && nowSec >= ed) {
    return {code: "expired", label: t("admin.announce_st_expired"), badgeCls: "b-mute", windowTxt: `${stTxt} → ${edTxt || "—"}`};
  }
  return {
    code: "active",
    label: t("admin.announce_st_active"),
    badgeCls: "b-ok",
    windowTxt: edTxt ? t("admin.announce_win_active_end", {st: stTxt, ed: edTxt}) : t("admin.announce_win_active_none", {st: stTxt}),
  };
}

function annWinPreviewText(f) {
  const win = annComputeWindow(f);
  if (win.err || win.startSec == null) return "";
  return t("admin.announce_win_preview", {
    start: f.startMode === "now" ? t("admin.announce_win_now_save") : (safeTs(win.startSec) || "—"),
    end: win.endSec != null ? t("admin.announce_win_end_at", {ts: safeTs(win.endSec)}) : t("admin.announce_win_end_none"),
  });
}

function annFormSecHtml(st, canW, dis) {
  const f = st.form, isEdit = st.mode === "edit", isUrgent = f.level === "urgent";
  const tplsHtml = `<div class="ann-tpls" role="group" aria-label="${esc(t("admin.announce_tpl_group_aria"))}">${ANNOUNCE_TEMPLATES.map(tpl => {
    const lbl = t(tpl.labelKey);
    return `<button type="button" class="btn mini-btn ann-tpl" data-ann-tpl="${tpl.id}"${dis} ${tip(t("admin.announce_tpl_tip", {label: lbl}))}>+ ${esc(lbl)}</button>`;
  }).join("")}</div>`;
  const lvHtml = `<div class="ann-fgrp"><div class="ann-flbl"><span>${esc(t("admin.announce_lv_lbl"))}</span><span class="sm mut">${esc(t(isUrgent ? "admin.announce_lv_hint_urgent" : f.level === "warn" ? "admin.announce_lv_hint_warn" : "admin.announce_lv_hint_info"))}</span></div>`
    + `<div class="ann-lv-seg" role="radiogroup" aria-label="${esc(t("admin.announce_lv_lbl"))}">${[
      ["info", t("admin.announce_lv_opt_info")],
      ["warn", t("admin.announce_lv_opt_warn")],
      ["urgent", t("admin.announce_lv_opt_urgent")],
    ].map(([k, lbl]) => {
      const m = announceLevelMeta(k), on = f.level === k;
      return `<button type="button" class="ann-lv-opt${on ? " on" : ""}" role="radio" aria-checked="${on}" data-ann-act="level" data-v="${k}"${dis}>${m.svg}<span>${esc(lbl)}</span></button>`;
    }).join("")}</div></div>`;
  const scopeOpts = announceScopeOptions(f.scope);
  const scopeCtl = scopeOpts.length <= 4
    ? `<div class="ann-chips" id="ann-scope" role="radiogroup" aria-label="${esc(t("admin.announce_scope_lbl"))}">${scopeOpts.map(o => {
        const on = o.value === f.scope;
        return `<button type="button" class="ann-chip${on ? " on" : ""}" role="radio" aria-checked="${on}" data-ann-act="scope" data-v="${esc(o.value)}"${dis}>${esc(o.label)}</button>`;
      }).join("")}</div>`
    : filterMenu({
        key: "ann:scope",
        id: "ann-scope",
        value: f.scope,
        active: true,
        options: scopeOpts.map(o => ({value: o.value, label: o.label})),
        open: popIs("menu:fm:ann:scope", ""),
        ariaLabel: t("admin.announce_scope_lbl"),
        cls: "fm-form",
        attrs: dis.trim(),
      });
  const scopeHtml = `<div class="ann-fgrp"><div class="ann-flbl"><span>${esc(t("admin.announce_scope_lbl"))}</span><span class="sm mut">${esc(t("admin.announce_scope_hint"))}</span></div>${scopeCtl}</div>`;
  const titleHtml = `<div class="ann-fgrp"><label class="ann-flbl" for="ann-title"><span>${esc(t("admin.announce_title_lbl"))}</span><span class="sm mut num" id="ann-title-cnt">${(f.title || "").trim().length}/80</span></label>`
    + `<input class="ain" id="ann-title" type="text" data-annf="title" maxlength="80" value="${esc(f.title)}" placeholder="${esc(t("admin.announce_title_ph"))}" autocomplete="off"${dis}></div>`;
  const bodyHtml = `<div class="ann-fgrp"><label class="ann-flbl" for="ann-body"><span>${esc(t("admin.announce_body_lbl"))}</span><span class="sm mut num" id="ann-body-cnt">${(f.body || "").trim().length}/500</span></label>`
    + `<textarea class="ann-ta" id="ann-body" data-annf="body" maxlength="500" rows="3" placeholder="${esc(t("admin.announce_body_ph"))}"${dis}>${esc(f.body)}</textarea></div>`;
  const startModes = isEdit && finiteNum(f.origStartsAt) != null
    ? [["keep", t("admin.announce_start_keep", {ts: safeTs(f.origStartsAt)})], ["now", t("admin.announce_start_to_now")], ["custom", t("admin.announce_start_custom")]]
    : [["now", t("admin.announce_start_now")], ["+1h", t("admin.announce_start_1h")], ["custom", t("admin.announce_start_sched")]];
  const startPicker = f.startMode === "custom"
    ? `<div class="ann-dt"><input class="ain" type="date" data-annf="startDate" value="${esc(f.startDate)}" aria-label="${esc(t("admin.announce_start_date_aria"))}"${dis}>${annHourMinSelects("start", f.startHour, f.startMin, dis)}</div>`
    : "";
  const startHtml = `<div class="ann-fgrp"><div class="ann-flbl"><span>${esc(t("admin.announce_start_lbl"))}</span></div>`
    + `<div class="ann-chips">${startModes.map(([k, lbl]) =>
      `<button type="button" class="ann-chip${f.startMode === k ? " on" : ""}" data-ann-act="startMode" data-v="${k}"${dis}>${esc(lbl)}</button>`
    ).join("")}</div>${startPicker}</div>`;
  const durChoices = ANN_DUR_ORDER.map(k => [k, annDurLabel(k), isUrgent && (k === "3d" || k === "none")]);
  const endPicker = f.durMode === "custom"
    ? `<div class="ann-dt"><input class="ain" type="date" data-annf="endDate" value="${esc(f.endDate)}" aria-label="${esc(t("admin.announce_end_date_aria"))}"${dis}>${annHourMinSelects("end", f.endHour, f.endMin, dis)}</div>`
    : "";
  const winPreview = annWinPreviewText(f);
  const durHtml = `<div class="ann-fgrp"><div class="ann-flbl"><span>${esc(t("admin.announce_dur_lbl"))}</span>${isUrgent ? `<span class="sm" style="color:var(--bad)">${esc(t("admin.announce_dur_urgent_cap"))}</span>` : ""}</div>`
    + `<div class="ann-chips">${durChoices.map(([k, lbl, lock]) =>
      `<button type="button" class="ann-chip${f.durMode === k ? " on" : ""}" data-ann-act="durMode" data-v="${k}"${!canW || st.busy || lock ? " disabled" : ""}${lock ? " " + tip(t("admin.announce_dur_urgent_tip")) : ""}>${esc(lbl)}</button>`
    ).join("")}</div>${endPicker}`
    + `<div class="sm mut" id="ann-win-preview" style="margin-top:3px">${esc(winPreview)}</div></div>`;
  const linkHtml = `<div class="ann-fgrp"><label class="ann-flbl" for="ann-link"><span>${esc(t("admin.announce_link_lbl"))}</span><span class="sm mut">${esc(t("admin.announce_link_hint"))}</span></label>`
    + `<input class="ain" id="ann-link" type="text" data-annf="link" maxlength="2048" value="${esc(f.link)}" placeholder="${esc(t("admin.announce_link_ph"))}" autocomplete="off"${dis}></div>`;
  const disChecked = !isUrgent && !!f.dismissible;
  const checksHtml = `<div class="ann-checks">`
    + `<label class="ann-ck${isUrgent || !canW ? " dis" : ""}"><input type="checkbox" data-annf="dismissible"${disChecked ? " checked" : ""}${!canW || st.busy || isUrgent ? " disabled" : ""}>`
    + `<span><b>${esc(t("admin.announce_dismiss_title"))}</b><br><span class="sm mut">${esc(t(isUrgent ? "admin.announce_dismiss_hint_urgent" : "admin.announce_dismiss_hint"))}</span></span></label>`
    + (!isEdit
      ? `<label class="ann-ck${!canW ? " dis" : ""}"><input type="checkbox" data-annf="notify"${f.notify ? " checked" : ""}${dis}>`
        + `<span><b>${esc(t("admin.announce_sync_push"))}</b><br><span class="sm mut">${esc(t("admin.announce_notify_hint"))}</span></span></label>`
      : `<div class="sm mut">${esc(t("admin.announce_notify_edit_note"))}</div>`)
    + `</div>`;
  const {err: vErr, field} = canW ? announceValidate(f) : {err: "", field: ""};
  const advError = field && field !== "body";
  const actRow = canW
    ? `<div class="rn" style="margin-top:4px">`
      + `<button type="button" class="btn pri" id="ann-submit" data-ann-act="save"${st.busy || !!vErr ? " disabled" : ""}>${esc(st.busy && !st.removingId ? t("common.saving") : isEdit ? t("member.acct_ext_save_edit") : t("admin.announce_btn_publish"))}</button>`
      + (isEdit
        ? `<button type="button" class="btn" data-ann-act="cancel-edit"${st.busy ? " disabled" : ""}>${esc(t("admin.announce_btn_cancel_edit"))}</button>`
        : `<button type="button" class="btn" data-ann-act="reset"${st.busy ? " disabled" : ""}>${esc(t("admin.announce_btn_clear"))}</button>`)
      + `<span class="sm mut" id="ann-verr"${advError ? " data-advanced" : ""} role="status">${esc(vErr)}</span></div>`
    : `<div class="sm mut">${esc(announceReadonlyTip())}</div>`;
  const noteTxt = annMsgText(st.note), errTxt = annMsgText(st.err);
  const feedback = (noteTxt ? `<div class="rn-state" role="status">${esc(noteTxt)}</div>` : "")
    + (errTxt ? `<div class="rn-err" role="alert">${esc(errTxt)}</div>` : "");
  const open = f.advOpen || f.advDirty || advError;
  const advanced = `<details class="dfold pl-adv" id="ann-adv"${open ? " open" : ""}>`
    + `<summary><b>${esc(t("admin.announce_adv_title"))}</b><span class="sm mut" id="ann-adv-summary">${esc(annAdvancedSummary(f))}</span></summary>`
    + tplsHtml + `<div class="ann-form">${titleHtml}${scopeHtml}${startHtml}${durHtml}${linkHtml}${checksHtml}</div></details>`;
  return `<div class="ann-form">${feedback}${lvHtml}${bodyHtml}${actRow}${advanced}</div>`;
}

function annListSecHtml(st, canW) {
  const nowSec = Date.now() / 1000;
  const sysRows = (D?.announcements || []).filter(r => r && r.source && r.source !== "manual");
  const sysHtml = sysRows.length
    ? `<div class="ann-sys-list">${sysRows.map(r => {
        const srcLbl = t(r.source === "maint" ? "admin.announce_sys_maint" : "admin.announce_sys_pause");
        const endFull = safeTs(r.ends_at);
        return `<div class="ann-sys-row" data-mk="annsys:${esc(r.id)}">`
          + `<div class="ann-card-hd"><span class="badge b-warn">${esc(t("common.ann_lv_warn"))}</span><span class="badge b-mute">${esc(srcLbl)}</span>`
          + (r.scope && r.scope !== "all" ? `<span class="ann-tag">${esc(announceScopeLabel(r.scope, D))}</span>` : "")
          + `<span class="sm mut" style="margin-left:auto">${esc(t("admin.announce_sys_readonly"))}</span></div>`
          + `<div class="ann-card-bd">${r.title ? `<b>${esc(r.title)}</b> ` : ""}${esc(r.body || "")}</div>`
          + (endFull ? `<div class="ann-card-ft"><span>${esc(t("admin.announce_sys_until", {ts: endFull}))}</span></div>` : "")
          + `</div>`;
      }).join("")}</div>`
    : "";
  if (st.loading && !Array.isArray(st.list)) {
    return sysHtml + `<div class="empty">${esc(t("admin.announce_list_loading"))}</div>`;
  }
  const rows = Array.isArray(st.list) ? st.list : [];
  if (!rows.length) {
    return sysHtml + `<div class="empty">${esc(t("admin.announce_list_empty"))}</div>`;
  }
  const order = {active: 0, scheduled: 1, expired: 2};
  const enriched = rows.map(r => ({r, st: announceRowStatus(r, nowSec)}))
    .sort((a, b) => (order[a.st.code] - order[b.st.code]) || ((b.r.created_at || 0) - (a.r.created_at || 0)));
  const cards = enriched.map(({r, st: rs}) => {
    const lv = announceLevelMeta(r.level);
    const isEditing = st.mode === "edit" && st.editId === r.id;
    const isRemoving = st.removingId === r.id;
    const lk = safeAnnounceLink(r.link);
    const rmLabel = isRemoving ? t("admin.announce_rm_busy")
      : rs.code === "scheduled" ? t("admin.announce_rm_cancel_sched")
      : rs.code === "expired" ? t("admin.announce_rm_expired")
      : t("admin.announce_rm_now");
    const acts = canW
      ? `<span class="ann-card-acts">`
        + `<button type="button" class="btn mini-btn" data-ann-act="edit" data-id="${esc(r.id)}"${st.busy ? " disabled" : ""}>${esc(t(isEditing ? "admin.announce_btn_editing" : "admin.announce_btn_edit"))}</button>`
        + `<button type="button" class="btn mini-btn" data-ann-act="remove" data-id="${esc(r.id)}"${st.busy ? " disabled" : ""}>${esc(rmLabel)}</button>`
        + `</span>`
      : "";
    return `<div class="ann-card${isEditing ? " ed" : ""}${rs.code === "expired" ? " exp" : ""}" data-mk="annrow:${esc(r.id)}" data-ann-row="${esc(r.id)}" data-ann-state="${rs.code}">`
      + `<div class="ann-card-hd"><span class="badge ${lv.badgeCls}">${esc(lv.label)}</span>`
      + `<span class="badge ${rs.badgeCls}">${esc(rs.label)}</span>`
      + `<span class="ann-tag">${esc(announceScopeLabel(r.scope, D))}</span>`
      + (!r.dismissible || r.level === "urgent" ? `<span class="ann-tag">${esc(t("admin.announce_no_dismiss"))}</span>` : "")
      + `${acts}</div>`
      + (r.title ? `<div style="font-weight:650;font-size:13px">${esc(r.title)}</div>` : "")
      + `<div class="ann-card-bd">${esc(r.body || "")}</div>`
      + `<div class="ann-card-ft"><span class="num">${esc(rs.windowTxt)}</span>`
      + (r.by ? `<span>${esc(t("admin.announce_row_by", {by: r.by}))}</span>` : "")
      + (lk ? `<a class="ann-link" href="${esc(resolveAnnounceHref(lk, false))}"${lk.external ? ' target="_blank" rel="noopener noreferrer"' : ""}>${esc(t("admin.announce_row_link"))}${lk.external ? " ↗" : " →"}</a>` : "")
      + `</div></div>`;
  }).join("");
  return sysHtml + `<div class="ann-list">${cards}</div>`;
}

function announceDrawer() {
  const st = annEnsureState();
  const canW = canAnnounceWrite();
  const dis = !canW || st.busy ? " disabled" : "";
  const isEdit = st.mode === "edit";
  const rows = Array.isArray(st.list) ? st.list : [];
  const nowSec = Date.now() / 1000;
  const actN = rows.filter(r => announceRowStatus(r, nowSec).code === "active").length;
  const schN = rows.filter(r => announceRowStatus(r, nowSec).code === "scheduled").length;
  const expN = rows.length - actN - schN;
  const listCountSummary = rows.length
    ? `<span class="sm mut num">${esc(t("admin.announce_list_summary", {active: actN, sched: schN, exp: expN}))}</span>`
    : "";
  return dHead(
    `<span class="fav">${icon("bell")}</span>`,
    t("common.nav_announcements"),
    canW ? t("admin.announce_drawer_sub") : announceReadonlyTip()
  )
    + `<div class="db">`
    + dSec(t(isEdit ? "admin.announce_sec_edit" : "admin.announce_sec_new"), annFormSecHtml(st, canW, dis), helpTip("announcements"))
    + dSec(t("admin.announce_list_hd", {n: rows.length}), annListSecHtml(st, canW), listCountSummary)
    + `</div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose${st.busy ? " disabled" : ""}>${esc(t("common.close"))}</button>`
    + (!canW ? `<span class="sm mut">${esc(announceReadonlyTip())}</span>` : `<span class="sm mut">${esc(t("admin.announce_ft_hint"))}</span>`)
    + `</div></footer>`;
}

function announceSyncLiveDom() {
  if (!ANN_DRW) return;
  const f = ANN_DRW.form, canW = canAnnounceWrite();
  const tc = document.getElementById("ann-title-cnt");
  if (tc) tc.textContent = `${(f.title || "").trim().length}/80`;
  const bc = document.getElementById("ann-body-cnt");
  if (bc) bc.textContent = `${(f.body || "").trim().length}/500`;
  const {err: vErr, field} = canW ? announceValidate(f) : {err: "", field: ""};
  const summary = document.getElementById("ann-adv-summary");
  if (summary) summary.textContent = annAdvancedSummary(f);
  const advError = !!field && field !== "body";
  if (f.advDirty || advError) document.getElementById("ann-adv")?.setAttribute("open", "");
  const ve = document.getElementById("ann-verr");
  if (ve) {
    ve.textContent = vErr;
    ve.toggleAttribute("data-advanced", advError);
  }
  const sb = document.getElementById("ann-submit");
  if (sb) sb.disabled = ANN_DRW.busy || !!vErr;
  const wp = document.getElementById("ann-win-preview");
  if (wp) wp.textContent = annWinPreviewText(f);
}

function announceInput(el, how) {
  if (!ANN_DRW || !canAnnounceWrite() || ANN_DRW.busy) return;
  const k = el.dataset.annf, f = ANN_DRW.form;
  if (!k) return;
  if (k !== "body") f.advDirty = true;
  ANN_DRW.dirty = true;
  ANN_DRW.err = "";
  ANN_DRW.note = "";
  if (el.type === "checkbox") {
    f[k] = !!el.checked;
    return render("keep");
  }
  f[k] = el.value;
  if (how === "input" && (k === "title" || k === "body" || k === "link")) {
    announceSyncLiveDom();
    return;
  }
  render("keep");
}

function announceApplyTemplate(tplId) {
  if (!ANN_DRW || !canAnnounceWrite() || ANN_DRW.busy) return;
  const tpl = ANNOUNCE_TEMPLATES.find(x => x.id === tplId);
  if (!tpl) return;
  const f = annBlankForm();
  f.advDirty = true;
  f.level = tpl.level;
  f.durMode = tpl.dur;
  f.title = t(tpl.titleKey);
  f.body = t(tpl.bodyKey);
  f.dismissible = tpl.level !== "urgent";
  f.notify = false;
  if (tpl.scopeKind === "firstPool") {
    const firstPool = announceScopeOptions("all").find(o => o.value.startsWith("pool:"));
    f.scope = firstPool ? firstPool.value : "all";
  } else {
    f.scope = "all";
  }
  ANN_DRW.mode = "add";
  ANN_DRW.editId = "";
  ANN_DRW.form = f;
  ANN_DRW.dirty = true;
  ANN_DRW.err = "";
  ANN_DRW.note = {key: "admin.announce_note_tpl", params: {label: t(tpl.labelKey)}};
  render("keep");
}

async function announceRefreshAfterWrite(visit) {
  try {
    const res = await api("api/announcements", {cache: "no-store"}, {retry: true, json: true});
    if (res.ok && res.body && typeof res.body === "object") {
      if (Array.isArray(res.body.announcements)) D.announcements = res.body.announcements;
      if (Array.isArray(res.body.all)) {
        D.announcements_all = res.body.all;
        if (ANN_DRW && ANN_DRW.visit === visit) ANN_DRW.list = res.body.all;
      }
    }
  } catch (e) {}
  etagClear("overview.json");
  poll();
}

async function announceAct(act, d = {}) {
  if (!ANN_DRW || !canAnnounceWrite() || ANN_DRW.busy) return;
  const st = ANN_DRW, f = st.form, visit = st.visit;
  st.err = "";
  st.note = "";
  if (act === "level") {
    const v = d.v === "urgent" || d.v === "warn" ? d.v : "info";
    const wasUrgent = f.level === "urgent";
    if (wasUrgent !== (v === "urgent")) f.advDirty = true;
    f.level = v;
    if (v === "urgent") {
      f.dismissible = false;
      if (f.durMode === "3d" || f.durMode === "none") f.durMode = "4h";
    } else if (wasUrgent) {
      f.dismissible = true;
    }
    st.dirty = true;
    return render("keep");
  }
  if (act === "scope") {
    f.scope = d.v || "all";
    f.advDirty = true;
    st.dirty = true;
    return render("keep");
  }
  if (act === "startMode") {
    const v = d.v || "now";
    f.advDirty = true;
    if (v === "+1h") {
      const p = annEpochToParts(annNext5Min(Date.now() / 1000 + 3600));
      f.startMode = "custom";
      f.startDate = p.date; f.startHour = p.hour; f.startMin = p.min;
    } else {
      f.startMode = v;
      if (v === "custom" && !f.startDate) {
        const p = annEpochToParts(annNext5Min(Date.now() / 1000 + 1800));
        f.startDate = p.date; f.startHour = p.hour; f.startMin = p.min;
      }
    }
    st.dirty = true;
    return render("keep");
  }
  if (act === "durMode") {
    const v = d.v || "24h";
    if (f.level === "urgent" && (v === "3d" || v === "none")) return;
    f.advDirty = true;
    f.durMode = v;
    if (v === "custom" && !f.endDate) {
      const base = f.startMode === "custom" ? (annPartsToEpoch(f.startDate, f.startHour, f.startMin) || Date.now() / 1000) : Date.now() / 1000;
      const p = annEpochToParts(annNext5Min(base + 4 * 3600));
      f.endDate = p.date; f.endHour = p.hour; f.endMin = p.min;
    }
    st.dirty = true;
    return render("keep");
  }
  if (act === "reset" || act === "cancel-edit") {
    st.mode = "add";
    st.editId = "";
    st.form = annBlankForm();
    st.dirty = false;
    return render("keep");
  }
  if (act === "edit" && d.id) {
    const rows = Array.isArray(st.list) ? st.list : (D?.announcements_all || []);
    const row = rows.find(x => x && x.id === d.id);
    if (!row) { st.err = {key: "admin.announce_err_missing"}; return render("keep"); }
    st.mode = "edit";
    st.editId = row.id;
    st.form = annFormFromRow(row);
    st.dirty = false;
    render("keep");
    document.getElementById("ann-body")?.focus?.({preventScroll: true});
    return;
  }
  if (act === "remove" && d.id) {
    st.busy = true;
    st.removingId = d.id;
    render("keep");
    try {
      const res = await postJSON("api/announcements/remove", {id: d.id}, {json: true});
      if (!ANN_DRW || ANN_DRW.visit !== visit) return;
      if (!res.ok) {
        st.err = res.body?.error || ("HTTP " + res.status);
      } else {
        if (st.mode === "edit" && st.editId === d.id) {
          st.mode = "add";
          st.editId = "";
          st.form = annBlankForm();
          st.dirty = false;
        }
        st.note = {key: "admin.announce_note_removed"};
        await announceRefreshAfterWrite(visit);
      }
    } catch (e) {
      if (ANN_DRW && ANN_DRW.visit === visit) st.err = e.message || String(e);
    } finally {
      if (ANN_DRW && ANN_DRW.visit === visit) {
        st.busy = false;
        st.removingId = "";
        render("keep");
      }
    }
    return;
  }
  if (act === "save") {
    const nowSec = Date.now() / 1000;
    const {err, field} = announceValidate(f, nowSec);
    if (err) {
      st.err = err;
      render("keep");
      if (field !== "body") document.getElementById("ann-adv")?.setAttribute("open", "");
      const selector = field === "durMode" ? '[data-ann-act="durMode"].on'
        : field === "scope" ? '[data-ann-act="scope"].on, #ann-scope'
        : `[data-annf="${field}"]`;
      document.querySelector(selector)?.focus();
      return;
    }
    const win = annComputeWindow(f, nowSec);
    const isEdit = st.mode === "edit" && !!st.editId;
    const payload = {
      level: f.level,
      title: (f.title || "").trim(),
      body: (f.body || "").trim(),
      ends_at: win.endSec,
      scope: f.scope,
      link: (f.link || "").trim(),
      dismissible: f.level === "urgent" ? false : !!f.dismissible,
    };
    if (isEdit) {
      payload.id = st.editId;
      payload.starts_at = f.startMode === "now" ? Math.floor(nowSec) : win.startSec;
    } else {
      if (f.startMode !== "now") payload.starts_at = win.startSec;
      payload.notify = !!f.notify;
    }
    st.busy = true;
    render("keep");
    try {
      const url = isEdit ? "api/announcements/update" : "api/announcements";
      const res = await postJSON(url, payload, {json: true});
      if (!ANN_DRW || ANN_DRW.visit !== visit) return;
      if (!res.ok) {
        if (res.status === 400) f.advOpen = true;
        st.err = res.body?.error || ("HTTP " + res.status);
      } else {
        st.mode = "add";
        st.editId = "";
        st.form = annBlankForm();
        st.dirty = false;
        st.note = {key: isEdit ? "admin.announce_note_updated" : "admin.announce_note_created"};
        await announceRefreshAfterWrite(visit);
      }
    } catch (e) {
      if (ANN_DRW && ANN_DRW.visit === visit) st.err = e.message || String(e);
    } finally {
      if (ANN_DRW && ANN_DRW.visit === visit) {
        st.busy = false;
        render("keep");
      }
    }
  }
}
