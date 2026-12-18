/* ---------- 全站公告管理抽屉（#/announcements，Issue #1291） ----------
   - 仅管理员可打开抽屉查看全部手工公告（D.announcements_all / GET api/announcements 的 all）；
   - 写操作（发布 / 编辑 / 撤下）严格限内网入口 + admin 作用域 + 可写主节点（canAnnounceWrite）；
   - 4 个一键快捷模板仅填充手工预告草稿，不触发真实维护或目标暂停；
   - 草稿驻留 ANN_DRW，编辑或输入期间定时轮询绝不冲掉用户输入，请求失败保留草稿并展示服务端 error。 */

const ANNOUNCE_TEMPLATES = Object.freeze([
  Object.freeze({id: "maint", label: "计划维护预告", level: "warn", dur: "4h", scopeKind: "all", title: "计划维护预告", body: "看板将短暂中断，请提前保存未提交的修改。"}),
  Object.freeze({id: "pool", label: "算力池调整", level: "warn", dur: "1h", scopeKind: "firstPool", title: "算力池调整", body: "即将调整池内资源，新任务可能需要排队。"}),
  Object.freeze({id: "disk", label: "磁盘清理", level: "warn", dur: "24h", scopeKind: "all", title: "磁盘清理", body: "请检查共享盘用量，移走不再使用的临时文件。"}),
  Object.freeze({id: "feature", label: "新功能通知", level: "info", dur: "3d", scopeKind: "all", title: "新功能通知", body: "新功能已上线，使用方法见帮助。"}),
]);

const ANN_DUR_SECONDS = Object.freeze({"1h": 3600, "4h": 14400, "24h": 86400, "3d": 259200});
const ANN_DUR_LABELS = Object.freeze({"1h": "1 小时", "4h": "4 小时", "24h": "24 小时", "3d": "3 天", none: "长期有效", custom: "自定义到期"});
const ANN_URGENT_MAX_S = 86400;

let ANN_DRW = null;

const canAnnounceManage = () => LIVE && !!ME?.admin;
const canAnnounceWrite = () => canAnnounceManage() && !LANOFF() && ME?.entry === "lan" && !!ME?.scopes?.includes("admin") && D?.server?.role !== "standby";

function announceReadonlyTip() {
  if (!LIVE || !ME?.admin) return "仅管理员可管理全站公告";
  if (D?.server?.role === "standby") return "当前为备用看板（只读），请到主看板发布、编辑或撤下公告";
  if (LANOFF()) return "本机不在内网：回到内网后再发布或修改公告";
  if (ME.entry !== "lan") return "仅内网管理员入口可发布、编辑或撤下公告（不随公网平台操作开放）";
  if (!ME.scopes?.includes("admin")) return "当前会话缺少管理员（admin）作用域，仅可只读查看";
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
  const opts = [{value: "all", label: "全员可见（所有登录用户）"}];
  const seen = new Set(["all"]);
  for (const p of D?.pool?.pools || []) {
    if (!p?.id && !p?.host_id) continue;
    const val = annPoolScopeValue(p);
    if (seen.has(val)) continue;
    seen.add(val);
    const pid = val.slice(5);
    const name = p.label || (pid === "pool" ? "默认池" : pid);
    opts.push({value: val, label: `算力池 · ${name}（${val}）`});
  }
  for (const h of D?.hosts || []) {
    if (!h?.id) continue;
    if (h.pool_id) {
      const pval = `pool:${h.pool_id}`;
      if (!seen.has(pval)) {
        seen.add(pval);
        opts.push({value: pval, label: `算力池 · ${h.pool_label || h.pool_id}（${pval}）`});
      }
    }
    if (h.pool || isPoolId(h.id) || h.id === DOMAIN_ID) continue;
    const hval = `host:${h.id}`;
    if (seen.has(hval)) continue;
    seen.add(hval);
    const lbl = h.label && h.label !== h.id ? `${h.label}（${h.id}）` : h.id;
    opts.push({value: hval, label: `主机 · ${lbl}`});
  }
  if (currentScope && !seen.has(currentScope)) {
    opts.push({value: currentScope, label: `${announceScopeLabel(currentScope, D)}（原范围）`});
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
  if (startSec == null) return {startSec: null, endSec: null, err: "请选择有效的定时开始时间"};
  let endSec = null;
  if (f.durMode === "none") {
    endSec = null;
  } else if (f.durMode === "custom") {
    endSec = annPartsToEpoch(f.endDate, f.endHour, f.endMin);
    if (endSec == null) return {startSec, endSec: null, err: "请选择有效的自定义到期时间"};
  } else {
    const durS = ANN_DUR_SECONDS[f.durMode] || 86400;
    endSec = startSec + durS;
  }
  if (endSec != null && endSec <= Math.max(startSec, nowSec)) {
    return {startSec, endSec, err: f.startMode === "keep" && f.durMode !== "custom"
      ? "按原开始时刻算出的到期时间已过去，请延长有效期或改选「立即生效」"
      : "到期时间必须晚于开始时间和当前时间"};
  }
  if (f.level === "urgent") {
    if (endSec == null || endSec - startSec > ANN_URGENT_MAX_S) {
      return {startSec, endSec, err: "紧急公告必须设置到期时间，且距开始最长 24 小时"};
    }
  }
  return {startSec, endSec, err: ""};
}

function announceValidate(f, nowSec = Date.now() / 1000) {
  const title = (f.title || "").trim(), body = (f.body || "").trim(), link = (f.link || "").trim();
  if (title.length > 80) return {field: "title", err: "标题最多 80 字"};
  if (!body) return {field: "body", err: "请填写公告正文"};
  if (body.length > 500) return {field: "body", err: "公告正文最多 500 字"};
  if (link.length > 2048) return {field: "link", err: "链接最多 2048 字"};
  if (link && !safeAnnounceLink(link)) return {field: "link", err: "链接仅支持 #/…、单斜线开头的站内路径或 http(s):// 地址"};
  const scopeOpts = announceScopeOptions(f.scope);
  if (!scopeOpts.some(o => o.value === f.scope)) return {field: "scope", err: "请从列表选择有效的可见范围"};
  const win = annComputeWindow(f, nowSec);
  const field = win.startSec == null ? "startDate" : f.durMode === "custom" ? "endDate" : "durMode";
  return {field: win.err ? field : "", err: win.err};
}

function annAdvancedSummary(f) {
  const at = prefix => `${f[prefix + "Date"] || "待选日期"} ${f[prefix + "Hour"]}:${f[prefix + "Min"]}`;
  const start = f.startMode === "now" ? "立即生效" : (f.startMode === "keep" ? safeTs(f.origStartsAt) : at("start")) + " 生效";
  const duration = f.durMode === "custom" ? at("end") + " 到期" : ANN_DUR_LABELS[f.durMode];
  const short = text => text.length > 24 ? text.slice(0, 23) + "…" : text;
  return [announceScopeLabel(f.scope, D), start, duration, short(f.title.trim()), short(f.link.trim()),
    !f.dismissible && "不可关闭", f.notify && "同步手机推送"].filter(Boolean).join(" · ");
}

function annHourMinSelects(prefix, hourVal, minVal, dis) {
  const curMin = Number(minVal);
  const mins = [];
  for (let m = 0; m < 60; m += 5) mins.push(pad(m));
  if (Number.isInteger(curMin) && curMin >= 0 && curMin <= 59 && !mins.includes(pad(curMin))) {
    mins.push(pad(curMin));
    mins.sort();
  }
  const hOpts = Array.from({length: 24}, (_, h) => `<option value="${pad(h)}"${pad(h) === hourVal ? " selected" : ""}>${pad(h)} 时</option>`).join("");
  const mOpts = mins.map(m => `<option value="${m}"${m === minVal ? " selected" : ""}>${m} 分</option>`).join("");
  return `<select class="ain" data-annf="${prefix}Hour" aria-label="${prefix === "start" ? "开始小时" : "到期小时"}"${dis}>${hOpts}</select>`
    + `<select class="ain" data-annf="${prefix}Min" aria-label="${prefix === "start" ? "开始分钟" : "到期分钟"}"${dis}>${mOpts}</select>`;
}

function announceRowStatus(row, nowSec = Date.now() / 1000) {
  const st = finiteNum(row.starts_at) ?? 0;
  const ed = finiteNum(row.ends_at);
  const stTxt = safeTs(st) || "—";
  const edTxt = safeTs(ed);
  if (st > nowSec) {
    return {code: "scheduled", label: "定时待生效", badgeCls: "b-acc", windowTxt: `${stTxt} 生效` + (edTxt ? ` → ${edTxt}` : " · 长期有效")};
  }
  if (ed != null && nowSec >= ed) {
    return {code: "expired", label: "已到期", badgeCls: "b-mute", windowTxt: `${stTxt} → ${edTxt || "—"}`};
  }
  return {code: "active", label: "生效中", badgeCls: "b-ok", windowTxt: `${stTxt} 起` + (edTxt ? ` → ${edTxt} 到期` : " · 长期有效")};
}

function annFormSecHtml(st, canW, dis) {
  const f = st.form, isEdit = st.mode === "edit", isUrgent = f.level === "urgent";
  const tplsHtml = `<div class="ann-tpls" role="group" aria-label="快捷模板">${ANNOUNCE_TEMPLATES.map(t =>
    `<button type="button" class="btn mini-btn ann-tpl" data-ann-tpl="${t.id}"${dis} ${tip(`填充「${t.label}」草稿（仅填表单，不触发真实维护或暂停）`)}>+ ${esc(t.label)}</button>`
  ).join("")}</div>`;
  const lvHtml = `<div class="ann-fgrp"><div class="ann-flbl"><span>公告级别</span><span class="sm mut">${isUrgent ? "红色强提醒 · 强制展示不可关闭 · 最长 24 小时" : f.level === "warn" ? "黄色提醒 · CLI 同步提示一次" : "蓝色常规通知"}</span></div>`
    + `<div class="ann-lv-seg" role="radiogroup" aria-label="公告级别">${[
      ["info", "通知（蓝）"],
      ["warn", "注意（黄）"],
      ["urgent", "紧急（红）"],
    ].map(([k, lbl]) => {
      const m = announceLevelMeta(k), on = f.level === k;
      return `<button type="button" class="ann-lv-opt${on ? " on" : ""}" role="radio" aria-checked="${on}" data-ann-act="level" data-v="${k}"${dis}>${m.svg}<span>${lbl}</span></button>`;
    }).join("")}</div></div>`;
  const scopeOpts = announceScopeOptions(f.scope);
  const scopeCtl = scopeOpts.length <= 4
    ? `<div class="ann-chips" id="ann-scope" role="radiogroup" aria-label="可见范围">${scopeOpts.map(o => {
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
        ariaLabel: "可见范围",
        cls: "fm-form",
        attrs: dis.trim(),
      });
  const scopeHtml = `<div class="ann-fgrp"><div class="ann-flbl"><span>可见范围</span><span class="sm mut">限定池/主机时仅对应可见成员与管理员可见</span></div>${scopeCtl}</div>`;
  const titleHtml = `<div class="ann-fgrp"><label class="ann-flbl" for="ann-title"><span>标题（可选）</span><span class="sm mut num" id="ann-title-cnt">${(f.title || "").trim().length}/80</span></label>`
    + `<input class="ain" id="ann-title" type="text" data-annf="title" maxlength="80" value="${esc(f.title)}" placeholder="如 共享盘清理 / 计划维护预告（纯文本）" autocomplete="off"${dis}></div>`;
  const bodyHtml = `<div class="ann-fgrp"><label class="ann-flbl" for="ann-body"><span>正文（必填，纯文本）</span><span class="sm mut num" id="ann-body-cnt">${(f.body || "").trim().length}/500</span></label>`
    + `<textarea class="ann-ta" id="ann-body" data-annf="body" maxlength="500" rows="3" placeholder="简明说明影响范围、时间与需要成员配合的动作…"${dis}>${esc(f.body)}</textarea></div>`;
  const startModes = isEdit && finiteNum(f.origStartsAt) != null
    ? [["keep", `保持原开始（${safeTs(f.origStartsAt)}）`], ["now", "改为立即生效"], ["custom", "自定义时刻"]]
    : [["now", "立即生效"], ["+1h", "1 小时后"], ["custom", "定时开始"]];
  const startPicker = f.startMode === "custom"
    ? `<div class="ann-dt"><input class="ain" type="date" data-annf="startDate" value="${esc(f.startDate)}" aria-label="开始日期"${dis}>${annHourMinSelects("start", f.startHour, f.startMin, dis)}</div>`
    : "";
  const startHtml = `<div class="ann-fgrp"><div class="ann-flbl"><span>开始时间</span></div>`
    + `<div class="ann-chips">${startModes.map(([k, lbl]) =>
      `<button type="button" class="ann-chip${f.startMode === k ? " on" : ""}" data-ann-act="startMode" data-v="${k}"${dis}>${esc(lbl)}</button>`
    ).join("")}</div>${startPicker}</div>`;
  const durChoices = Object.entries(ANN_DUR_LABELS).map(([k, label]) =>
    [k, label, isUrgent && (k === "3d" || k === "none")]);
  const endPicker = f.durMode === "custom"
    ? `<div class="ann-dt"><input class="ain" type="date" data-annf="endDate" value="${esc(f.endDate)}" aria-label="到期日期"${dis}>${annHourMinSelects("end", f.endHour, f.endMin, dis)}</div>`
    : "";
  const win = annComputeWindow(f);
  const winPreview = !win.err && win.startSec != null
    ? `生效窗口：${f.startMode === "now" ? "保存后立即生效" : (safeTs(win.startSec) || "—")} → ${win.endSec != null ? `${safeTs(win.endSec)} 到期` : "长期有效（手动撤下前持续展示）"}`
    : "";
  const durHtml = `<div class="ann-fgrp"><div class="ann-flbl"><span>有效期（从开始时间算起）</span>${isUrgent ? '<span class="sm" style="color:var(--bad)">紧急最长 24h</span>' : ""}</div>`
    + `<div class="ann-chips">${durChoices.map(([k, lbl, lock]) =>
      `<button type="button" class="ann-chip${f.durMode === k ? " on" : ""}" data-ann-act="durMode" data-v="${k}"${!canW || st.busy || lock ? " disabled" : ""}${lock ? " " + tip("紧急公告必须设置到期时间，最长 24 小时") : ""}>${esc(lbl)}</button>`
    ).join("")}</div>${endPicker}`
    + `<div class="sm mut" id="ann-win-preview" style="margin-top:3px">${esc(winPreview)}</div></div>`;
  const linkHtml = `<div class="ann-fgrp"><label class="ann-flbl" for="ann-link"><span>跳转链接（可选）</span><span class="sm mut">支持 #/…、/站内路径 或 https://…</span></label>`
    + `<input class="ain" id="ann-link" type="text" data-annf="link" maxlength="2048" value="${esc(f.link)}" placeholder="如 #/disk 或 https://…" autocomplete="off"${dis}></div>`;
  const disChecked = !isUrgent && !!f.dismissible;
  const checksHtml = `<div class="ann-checks">`
    + `<label class="ann-ck${isUrgent || !canW ? " dis" : ""}"><input type="checkbox" data-annf="dismissible"${disChecked ? " checked" : ""}${!canW || st.busy || isUrgent ? " disabled" : ""}>`
    + `<span><b>允许用户关闭横幅</b><br><span class="sm mut">${isUrgent ? "紧急公告强制展示，不可关闭" : "关闭状态按账号独立保存在本机浏览器，不影响其他账号"}</span></span></label>`
    + (!isEdit
      ? `<label class="ann-ck${!canW ? " dis" : ""}"><input type="checkbox" data-annf="notify"${f.notify ? " checked" : ""}${dis}>`
        + `<span><b>同步手机推送</b><br><span class="sm mut">默认不勾选；勾选后按可见范围推送（沿用告警通道与个人静音，即时推送间隔至少 1 分钟，定时公告在生效后采集轮次推送）</span></span></label>`
      : `<div class="sm mut">编辑现有公告不重复触发手机推送；如需再次推送请撤下后新建。</div>`)
    + `</div>`;
  const {err: vErr, field} = canW ? announceValidate(f) : {err: "", field: ""};
  const advError = field && field !== "body";
  const actRow = canW
    ? `<div class="rn" style="margin-top:4px">`
      + `<button type="button" class="btn pri" id="ann-submit" data-ann-act="save"${st.busy || !!vErr ? " disabled" : ""}>${st.busy && !st.removingId ? "保存中…" : isEdit ? "保存修改" : "发布公告"}</button>`
      + (isEdit
        ? `<button type="button" class="btn" data-ann-act="cancel-edit"${st.busy ? " disabled" : ""}>取消编辑</button>`
        : `<button type="button" class="btn" data-ann-act="reset"${st.busy ? " disabled" : ""}>清空草稿</button>`)
      + `<span class="sm mut" id="ann-verr"${advError ? " data-advanced" : ""} role="status">${esc(vErr)}</span></div>`
    : `<div class="sm mut">${esc(announceReadonlyTip())}</div>`;
  const feedback = (st.note ? `<div class="rn-state" role="status">${esc(st.note)}</div>` : "")
    + (st.err ? `<div class="rn-err" role="alert">${esc(st.err)}</div>` : "");
  const open = f.advOpen || f.advDirty || advError;
  const advanced = `<details class="dfold pl-adv" id="ann-adv"${open ? " open" : ""}>`
    + `<summary><b>高级选项</b><span class="sm mut" id="ann-adv-summary">${esc(annAdvancedSummary(f))}</span></summary>`
    + tplsHtml + `<div class="ann-form">${titleHtml}${scopeHtml}${startHtml}${durHtml}${linkHtml}${checksHtml}</div></details>`;
  return `<div class="ann-form">${feedback}${lvHtml}${bodyHtml}${actRow}${advanced}</div>`;
}

function annListSecHtml(st, canW) {
  const nowSec = Date.now() / 1000;
  const sysRows = (D?.announcements || []).filter(r => r && r.source && r.source !== "manual");
  const sysHtml = sysRows.length
    ? `<div class="ann-sys-list">${sysRows.map(r => {
        const srcLbl = r.source === "maint" ? "系统联动 · 计划维护" : "系统联动 · 暂停放行";
        const endFull = safeTs(r.ends_at);
        return `<div class="ann-sys-row" data-mk="annsys:${esc(r.id)}">`
          + `<div class="ann-card-hd"><span class="badge b-warn">注意</span><span class="badge b-mute">${esc(srcLbl)}</span>`
          + (r.scope && r.scope !== "all" ? `<span class="ann-tag">${esc(announceScopeLabel(r.scope, D))}</span>` : "")
          + `<span class="sm mut" style="margin-left:auto">自动生效与撤下（不可在此编辑）</span></div>`
          + `<div class="ann-card-bd">${r.title ? `<b>${esc(r.title)}</b> ` : ""}${esc(r.body || "")}</div>`
          + (endFull ? `<div class="ann-card-ft"><span>预计至 ${esc(endFull)}</span></div>` : "")
          + `</div>`;
      }).join("")}</div>`
    : "";
  if (st.loading && !Array.isArray(st.list)) {
    return sysHtml + `<div class="empty">正在读取手工公告列表…</div>`;
  }
  const rows = Array.isArray(st.list) ? st.list : [];
  if (!rows.length) {
    return sysHtml + `<div class="empty">当前没有未撤下的手工公告。</div>`;
  }
  const order = {active: 0, scheduled: 1, expired: 2};
  const enriched = rows.map(r => ({r, st: announceRowStatus(r, nowSec)}))
    .sort((a, b) => (order[a.st.code] - order[b.st.code]) || ((b.r.created_at || 0) - (a.r.created_at || 0)));
  const cards = enriched.map(({r, st: rs}) => {
    const lv = announceLevelMeta(r.level);
    const isEditing = st.mode === "edit" && st.editId === r.id;
    const isRemoving = st.removingId === r.id;
    const lk = safeAnnounceLink(r.link);
    const rmLabel = isRemoving ? "撤下中…" : rs.code === "scheduled" ? "取消定时" : rs.code === "expired" ? "移除" : "提前撤下";
    const acts = canW
      ? `<span class="ann-card-acts">`
        + `<button type="button" class="btn mini-btn" data-ann-act="edit" data-id="${esc(r.id)}"${st.busy ? " disabled" : ""}>${isEditing ? "编辑中" : "编辑"}</button>`
        + `<button type="button" class="btn mini-btn" data-ann-act="remove" data-id="${esc(r.id)}"${st.busy ? " disabled" : ""}>${rmLabel}</button>`
        + `</span>`
      : "";
    return `<div class="ann-card${isEditing ? " ed" : ""}${rs.code === "expired" ? " exp" : ""}" data-mk="annrow:${esc(r.id)}" data-ann-row="${esc(r.id)}" data-ann-state="${rs.code}">`
      + `<div class="ann-card-hd"><span class="badge ${lv.badgeCls}">${esc(lv.label)}</span>`
      + `<span class="badge ${rs.badgeCls}">${esc(rs.label)}</span>`
      + `<span class="ann-tag">${esc(announceScopeLabel(r.scope, D))}</span>`
      + (!r.dismissible || r.level === "urgent" ? `<span class="ann-tag">不可关闭</span>` : "")
      + `${acts}</div>`
      + (r.title ? `<div style="font-weight:650;font-size:13px">${esc(r.title)}</div>` : "")
      + `<div class="ann-card-bd">${esc(r.body || "")}</div>`
      + `<div class="ann-card-ft"><span class="num">${esc(rs.windowTxt)}</span>`
      + (r.by ? `<span>发布人：${esc(r.by)}</span>` : "")
      + (lk ? `<a class="ann-link" href="${esc(resolveAnnounceHref(lk, false))}"${lk.external ? ' target="_blank" rel="noopener noreferrer"' : ""}>链接${lk.external ? " ↗" : " →"}</a>` : "")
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
    ? `<span class="sm mut num">生效中 ${actN} · 定时 ${schN} · 已到期 ${expN}</span>`
    : "";
  return dHead(
    `<span class="fav">${icon("bell")}</span>`,
    "全站公告",
    canW ? "工作台、项目页顶栏与 CLI 双端同步触达" : announceReadonlyTip()
  )
    + `<div class="db">`
    + dSec(isEdit ? "编辑手工公告" : "发布新公告", annFormSecHtml(st, canW, dis), helpTip("announcements"))
    + dSec(`手工公告列表（${rows.length}）`, annListSecHtml(st, canW), listCountSummary)
    + `</div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose${st.busy ? " disabled" : ""}>关闭</button>`
    + (!canW ? `<span class="sm mut">${esc(announceReadonlyTip())}</span>` : `<span class="sm mut">到期自动下线，也可随时提前撤下</span>`)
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
  if (wp) {
    const win = annComputeWindow(f);
    wp.textContent = !win.err && win.startSec != null
      ? `生效窗口：${f.startMode === "now" ? "保存后立即生效" : (safeTs(win.startSec) || "—")} → ${win.endSec != null ? `${safeTs(win.endSec)} 到期` : "长期有效（手动撤下前持续展示）"}`
      : "";
  }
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
  const tpl = ANNOUNCE_TEMPLATES.find(t => t.id === tplId);
  if (!tpl) return;
  const f = annBlankForm();
  f.advDirty = true;
  f.level = tpl.level;
  f.durMode = tpl.dur;
  f.title = tpl.title;
  f.body = tpl.body;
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
  ANN_DRW.note = `已填入「${tpl.label}」模板草稿，核对后点击「发布公告」生效。`;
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
    if (!row) { st.err = "找不到这条手工公告，可能已被撤下"; return render("keep"); }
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
        st.note = "已撤下该条手工公告。";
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
        st.note = isEdit ? "公告修改已保存。" : "新公告已发布。";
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
