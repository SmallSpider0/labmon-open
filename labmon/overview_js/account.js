/* ---------- 账号（#160）：「我的账号」#/me（登录了都有）、组内服务器的人员抽屉（管理员）。
   数据现取 /api/me、/api/users（不进快照，进页时取一次，动了以后重取）；口令只在表单里，令牌原文与设置码只显示这一次（关掉、离开这页就没了） ---------- */
const ACC = {me: null, users: null, googleEmail: null, googleEmailUser: null, at: {}, load: {}, loadError: {}, busy: false, msg: null, err: null, show: null, view: null, visit: 0, sess: null, sessWinOpen: false, av: null, cliOs: null, tokOpen: false, guideLang: null, guideLangCtx: null};
function accClearSensitive() {
  ACC.googleEmail = null;
  ACC.googleEmailUser = null;
  delete ACC.at.googleEmail;
  delete ACC.loadError.googleEmail;
  if (typeof colabClearSensitive === "function") colabClearSensitive();
}
// show：刚拿到、只显示这一次的 {page, k: "tok" | "code", where, name, v, until}；msg、err：{k: 显示在哪, m}
const accAv = (n, cls = "", verHint = null) => { const av = avatarInner(n, "", "user", verHint); return `<span class="uav${cls}${av.has ? " has-av" : ""}" aria-hidden="true">${av.html}</span>`; };
function uaName(ua) {                                  // 会话的浏览器写成「Safari · macOS」，全文在悬停里
  const s = ua || "", b = /Edg\//.test(s) ? "Edge" : /Firefox\//.test(s) ? "Firefox" : /Chrome\//.test(s) ? "Chrome" : /Safari\//.test(s) ? "Safari" : s ? t("member.acct_ua_other") : t("member.acct_ua_browser");
  const o = /iPhone/.test(s) ? "iPhone" : /iPad/.test(s) ? "iPad" : /Android/.test(s) ? "Android" : /Mac OS X|Macintosh/.test(s) ? "macOS" : /Windows/.test(s) ? "Windows" : /Linux/.test(s) ? "Linux" : "";
  return o ? `${b} · ${o}` : b;
}
const accLine = k => (ACC.msg?.k === k ? `<div class="rn-state">${esc(ACC.msg.m)}</div>` : "") + (ACC.err?.k === k ? `<div class="rn-err">${esc(ACC.err.m)}</div>` : "");
function accLeave(r) {
  const directory = r.kind === "people" || r.drw?.k === "person";
  const colabView = r.kind === "colab" || r.drw?.k === "colabedit";
  const view = directory || r.kind === "me" || colabView ? location.hash : null;
  if (ACC.view === view) return;
  ACC.view = view; ACC.visit++;
  ACC.show = ACC.msg = ACC.err = ACC.sess = ACC.av = null;
  ACC.guideLang = null; ACC.guideLangCtx = null;
  if (POP?.k.startsWith("acc-")) popClose();
  if (!directory) { delete ACC.at.users; }
  if (r.kind !== "me" && !colabView) {
    delete ACC.at.me;
    delete ACC.at.googleEmail;
    delete ACC.loadError.googleEmail;
    ACC.googleEmail = null;
    ACC.googleEmailUser = null;
    ACC.tokOpen = false;
    ACC.sessWinOpen = false;
  }
  if (r.kind === "me" && r.tab === "push" && LIVE && ME?.account && !POP && isPushConfigured(ACC.me || ME) === false) {
    const P = (ACC.me || ME).push || {};
    popToggle("acc-push", ME.name, {kind: P.kind || "bark", drafts: {bark: {key: "", secret: "", clear: false}, ntfy: {key: "", secret: "", clear: false}}});
  }
}
const ACC_LAN_KEY = "member.acct_lan_only";
const isAccLanErr = e => e === ACC_LAN_KEY || e === t(ACC_LAN_KEY, undefined, {lang: "zh-CN"}) || e === t(ACC_LAN_KEY, undefined, {lang: "en"});
const accLan = () => ME?.entry === "lan";
// 账号列表读不了的那句：公网入口的提示不标红、不给重试
const accErr = (e, retry = true) => !e ? "" : isAccLanErr(e) ? `<p class="sm mut">${esc(t(ACC_LAN_KEY))}</p>`
  : `<p class="rn-err">${esc(e)}${retry ? ` <button class="lnk" data-acc="reload">${esc(t("member.acct_retry"))}</button>` : ""}</p>`;
/** 读取当前登录用户已知 Google 邮箱（在线读 ACC.googleEmail，离线预览读 D._google_email；全站唯一实现）。 */
function accGoogleEmail() {
  if (LIVE) {
    return (ACC.googleEmailUser === ME?.name && ACC.googleEmail?.google_email)
      ? String(ACC.googleEmail.google_email).trim()
      : "";
  }
  return typeof D?._google_email === "string" ? D._google_email.trim() : "";
}
/**
 * 保存或清空本人 Google 邮箱（POST /api/account/google-email，全站唯一实现，供 #/me 与 #/colab 就地表单共用）。
 * @param {string | null} rawEmail 传入 null 表示清空；传入字符串表示设置或修改
 * @param {{msgKey?: string, errKey?: string, allowEmptyClearHint?: boolean, onSuccess?: (j: any) => void}} [opts]
 */
async function accSaveGoogleEmail(rawEmail, opts = {}) {
  const msgKey = opts.msgKey || "gemail";
  const errKey = opts.errKey || (POP ? "pop" : msgKey);
  if (!LIVE || !ME?.account) {
    ACC.err = {k: errKey, m: t("member.acct_gemail_offline")};
    render(false);
    return false;
  }
  if (ACC.busy) return false;
  const isClear = rawEmail === null;
  let payload = null;
  if (!isClear) {
    const raw = String(rawEmail ?? "").trim();
    if (!raw) {
      const hasCur = !!accGoogleEmail();
      ACC.err = {
        k: errKey,
        m: opts.allowEmptyClearHint && hasCur
          ? t("member.acct_gemail_need_new")
          : t("member.acct_gemail_need_valid"),
      };
      render(false);
      return false;
    }
    payload = raw;
  }
  let saved = false;
  await accPost("account/google-email", {google_email: payload}, msgKey, "googleEmail", j => {
    saved = true;
    ACC.googleEmail = {google_email: j.google_email || null, revision: Number(j.revision || 0)};
    ACC.googleEmailUser = ME?.name || null;
    const aff = Number(j.affected_pools || 0);
    ACC.msg = {
      k: msgKey,
      m: isClear
        ? (aff > 0 ? t("member.acct_gemail_cleared_pools", {n: aff}) : t("member.acct_gemail_cleared"))
        : (aff > 0 ? t("member.acct_gemail_saved_pools", {n: aff}) : t("member.acct_gemail_saved")),
    };
    if (typeof colabEnsureLive === "function") colabEnsureLive(true);
    opts.onSuccess?.(j);
    poll();
  });
  return saved;
}
function accSyncGoogleEmailInputs(ge) {
  if (!ge || !POP) return;
  if ((POP.k === "colab-inv-accept" || POP.k === "acc-gemail") && !POP.touched) {
    const curDraft = String(POP.draft?.ge || "").trim();
    const inp = /** @type {HTMLInputElement | null} */ (document.getElementById(POP.k === "colab-inv-accept" ? "cbinv-ge" : "acge"));
    const curVal = inp ? String(inp.value || "").trim() : "";
    if (!curDraft && !curVal) {
      POP.draft = {...(POP.draft || {}), ge};
      if (inp) inp.value = ge;
    }
  }
}
async function accLoad(k) {                            // k：me、users、googleEmail
  if (ACC.load[k]) return;
  ACC.at[k] = Date.now();
  if (k === "users" && !accLan()) { ACC.users = null; ACC.loadError.users = ACC_LAN_KEY; return; }   // 公网入口没有 /api/users（#17）：不发请求，直接说
  if (k === "googleEmail" && (!LIVE || !ME?.account)) { ACC.googleEmail = null; ACC.googleEmailUser = null; ACC.loadError.googleEmail = null; return; }
  const reqUser = ME?.name || null;
  ACC.load[k] = true;
  try {
    const path = k === "me" ? "api/me" : k === "googleEmail" ? "api/account/google-email" : "api/users";
    const r = await api(path, {cache: "no-store"}, {retry: true}), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (k === "googleEmail") {
      if (ME?.name === reqUser) {
        ACC.googleEmail = {google_email: j.google_email || null, revision: Number(j.revision || 0)};
        ACC.googleEmailUser = reqUser;
        ACC.loadError.googleEmail = null;
        if (ACC.googleEmail.google_email) accSyncGoogleEmailInputs(ACC.googleEmail.google_email);
      }
    } else {
      ACC[k] = j;
      if (k === "me") {
        const switched = !!(ME?.name && j.name && ME.name !== j.name);
        ME = j;                            // 角色变了（被撤了管理员）：侧栏、按钮跟着变
        if (switched) accClearSensitive();
        if (j.colab && (colabHasData(j.colab) || D.my_colab)) D.my_colab = j.colab;
      }
      ACC.loadError[k] = null;
    }
  } catch (e) {
    if (k === "googleEmail") {
      if (ME?.name === reqUser) {
        ACC.googleEmail = null;
        ACC.googleEmailUser = reqUser;
        ACC.loadError.googleEmail = t("member.acct_read_err", {msg: e.message || e});
      }
    } else {
      ACC[k] = null; ACC.loadError[k] = t("member.acct_read_err", {msg: e.message || e});
    }
  }
  ACC.load[k] = false;
  render(false);
}
async function accPost(path, body, k, reload, after) {
  document.activeElement?.blur?.();                    // 回车提交时焦点还在输入框里：不失焦的话 render 一直被 editing 挡住
  const popup = POP, visit = ACC.visit;
  ACC.busy = true; ACC.err = ACC.msg = null; render(false);
  let ok = false;
  try {
    const r = await postJSON("api/" + path, body), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    ok = true;
    if (visit === ACC.visit && (!popup || POP === popup)) {
      if (popup) { FFOCUS = popup.trigger || FFOCUS; popClose(); }
      ACC.msg = {k, m: j.msg || t("member.acct_done")};
      clearTimeout(ACC.mt); ACC.mt = setTimeout(() => { ACC.msg = null; render(false); }, 60000);
      after?.(j);
    }
  } catch (e) { if (visit === ACC.visit && (!popup || POP === popup)) ACC.err = {k: popup ? "pop" : k, m: e.message || String(e)}; }
  ACC.busy = false;
  render(false);
  if (ok) { accLoad(reload); if (reload !== "me" && body?.name === ME?.name) accLoad("me"); }
}
const AV_SIZE = 160, AV_MAX_FILE = 10 * 1024 * 1024, AV_MAX_OUT = 120 * 1024;
function syncMyPush(p) {
  if (!p || typeof p !== "object") return;
  const configured = !!p.set;
  if (ME) ME = {...ME, push: p, push_configured: configured};
  if (ACC.me) ACC.me = {...ACC.me, push: p, push_configured: configured};
}
function syncMyDriveAuth(ts) {
  const val = typeof ts === "number" && Number.isFinite(ts) && ts > 0 ? ts : null;
  if (ME) ME = {...ME, drive_auth_at: val};
  if (ACC.me) ACC.me = {...ACC.me, drive_auth_at: val};
}
function syncMyAvatar(v) {
  const val = v || null;
  if (ME) ME = {...ME, avatar_v: val};
  if (ACC.me) ACC.me = {...ACC.me, avatar_v: val};
  const users = {...(D.avatars?.users || {})}, people = {...(D.avatars?.people || {})};
  if (ME?.name) { if (val) users[ME.name] = val; else delete users[ME.name]; }
  if (ME?.fleet_person) { if (val) people[ME.fleet_person] = [ME.name, val]; else delete people[ME.fleet_person]; }
  D.avatars = Object.keys(users).length || Object.keys(people).length ? {users, people} : null;
}
function avatarPickFile(file) {
  if (!file) return;
  ACC.err = ACC.msg = null;
  const name = String(file.name || "").toLowerCase(), type = String(file.type || "").toLowerCase();
  if (type === "image/svg+xml" || name.endsWith(".svg") || name.endsWith(".svgz") || (type && !type.startsWith("image/"))) {
    ACC.av = null; ACC.err = {k: "av", m: t("member.acct_av_type_err")}; return render(false);
  }
  if (file.size > AV_MAX_FILE) {
    ACC.av = null; ACC.err = {k: "av", m: t("member.acct_av_size_err")}; return render(false);
  }
  const visit = ACC.visit, reader = new FileReader();
  reader.onerror = () => {
    if (visit !== ACC.visit) return;
    ACC.av = null; ACC.err = {k: "av", m: t("member.acct_av_read_err")}; render(false);
  };
  reader.onload = () => {
    const img = new Image();
    img.onerror = () => {
      if (visit !== ACC.visit) return;
      ACC.av = null; ACC.err = {k: "av", m: t("member.acct_av_parse_err")}; render(false);
    };
    img.onload = () => {
      if (visit !== ACC.visit) return;
      const w = img.naturalWidth || 0, h = img.naturalHeight || 0;
      if (!w || !h) { ACC.av = null; ACC.err = {k: "av", m: t("member.acct_av_dim_err")}; return render(false); }
      const s = Math.min(w, h), sx = Math.floor((w - s) / 2), sy = Math.floor((h - s) / 2);
      const cv = document.createElement("canvas");
      cv.width = AV_SIZE; cv.height = AV_SIZE;
      const ctx = cv.getContext("2d");
      if (!ctx) { ACC.av = null; ACC.err = {k: "av", m: t("member.acct_av_canvas_err")}; return render(false); }
      ctx.imageSmoothingEnabled = true; ctx.imageSmoothingQuality = "high";
      const draw = bg => {
        ctx.clearRect(0, 0, AV_SIZE, AV_SIZE);
        if (bg) { ctx.fillStyle = bg; ctx.fillRect(0, 0, AV_SIZE, AV_SIZE); }
        ctx.drawImage(img, sx, sy, s, s, 0, 0, AV_SIZE, AV_SIZE);
      };
      const estBytes = u => Math.floor(((u.split(",")[1] || "").length * 3) / 4);
      let out = "";
      draw(null);
      const tryEnc = (mime, bg) => {
        if (bg) draw(bg);
        for (const q of [0.86, 0.72, 0.56]) {
          const u = cv.toDataURL(mime, q);
          if (!u.startsWith(`data:${mime};`)) return "";
          if (estBytes(u) <= AV_MAX_OUT) return u;
        }
        return "";
      };
      out = tryEnc("image/webp", null) || tryEnc("image/jpeg", "#ffffff");
      if (!out) {
        draw(null);
        const png = cv.toDataURL("image/png");
        if (png.startsWith("data:image/png;") && estBytes(png) <= AV_MAX_OUT) out = png;
      }
      if (!out) {
        ACC.av = null; ACC.err = {k: "av", m: t("member.acct_av_out_err")}; return render(false);
      }
      ACC.av = {data: out, bytes: estBytes(out)};
      render(false);
    };
    img.src = String(reader.result || "");
  };
  reader.readAsDataURL(file);
}
async function accAct(act, d = {}) {
  const v = id => document.getElementById(id)?.value || "", n = d.n;
  if (act === "reload") return accLoad("users");
  if (act === "gemail-reload") return accLoad("googleEmail");
  if (act === "open-gemail") {
    const curGe = accGoogleEmail();
    popToggle("acc-gemail", ME.name, {route: location.hash, trigger: "open-gemail", draft: {ge: curGe}});
    ACC.show = ACC.err = ACC.msg = null;
    FFOCUS = POP ? "acge" : "open-gemail";
    return render(false);
  }
  if (act === "gemail" && popIs("acc-gemail", ME.name)) {
    document.activeElement?.blur();
    const raw = String(POP.draft?.ge ?? v("acge")).trim();
    return accSaveGoogleEmail(raw, {msgKey: "gemail", errKey: "pop", allowEmptyClearHint: true});
  }
  if (act === "gemail-rm") { popToggle("acc-gemailrm", ME.name); ACC.err = null; return render(false); }
  if (act === "gemail-rmgo" && popIs("acc-gemailrm", ME.name)) {
    return accSaveGoogleEmail(null, {msgKey: "gemail", errKey: "pop"});
  }
  if (act === "guide-lang") {
    ACC.guideLang = d.lang === "en" ? "en" : "zh-CN";
    ACC.guideLangCtx = d.ctx || "";
    return render(false);
  }
  if (act === "open-onboard") {
    if (ACC.guideLangCtx !== "onboard:" + n) { ACC.guideLang = null; ACC.guideLangCtx = null; }
    popToggle("acc-onboard", n, {route: location.hash, trigger: "open-onboard",
      draft: {un: /^[a-z][a-z0-9._-]{0,31}$/i.test(n) ? n : ""}});
    ACC.show = ACC.err = ACC.msg = null;
    FFOCUS = POP ? "acun" : "open-onboard";
    return render(false);
  }
  if (act === "open-pw" || act === "open-tok") {
    const k = act.slice(5);
    popToggle("acc-" + k, ME.name, {route: location.hash, trigger: act, draft: {}});
    ACC.show = ACC.err = ACC.msg = null;
    FFOCUS = POP ? (k === "pw" ? "acpo" : "acn") : act;
    return render(false);
  }
  if (act === "rv" || act === "urv1") {
    popToggle("acc-revoke", d.id, {name: n}); ACC.err = null; return render(false);
  }
  if (act === "revokego" && popIs("acc-revoke", d.id) && POP.name === n)
    return accPost(n ? "users/revoke" : "revoke", n ? {name: n, id: d.id} : {id: d.id}, d.where, n ? "users" : "me");
  if (["role", "publicops", "sshsetup", "reset", "urv", "rm"].includes(act)) { popToggle("acc-" + act, n); ACC.err = null; return render(false); }
  if (act === "hosts") {
    const u = ACC.users?.users?.find(u => u.name === n && u.role !== "admin");
    if (!u) return;
    popToggle("acc-hosts", n, {sel: new Set(u.hosts || [])}); ACC.err = null; return render(false);
  }
  if (act === "hostsgo" && popIs("acc-hosts", n)) return accPost("users/hosts", {name: n, hosts: [...POP.sel], keep_standalone: true}, "list", "users");
  if (act === "push") {
    const P = (ACC.me || ME).push || {};
    popToggle("acc-push", ME.name, {
      kind: P.kind || "bark",
      drafts: {bark: {key: "", secret: "", clear: false}, ntfy: {key: "", secret: "", clear: false}},
    });
    ACC.err = null; return render(false);
  }
  if (act === "pushrm") {
    popToggle("acc-pushrm", ME.name); ACC.err = null; return render(false);
  }
  if (act === "pushrmgo") return accPost("push", {push: null}, "push", "me", j => syncMyPush(j.push));
  if (act === "pushtest") return accPost("push/test", {}, "push", "me").finally(() => {
    for (const k of Object.keys(RECS)) if (k.includes("cat=notify")) { delete RECS[k]; etagClear("recs:" + k); }
    render(false);
  });
  if (act === "av-pick") { if (ACC.busy) return; if (POP?.k === "menu:acc-actions") popClose(); document.getElementById("acavfile")?.click(); return; }
  if (act === "av-cancel") { ACC.av = null; ACC.err = null; return render(false); }
  if (act === "av-save") {
    if (!ACC.av?.data) return;
    return accPost("account/avatar", {data: ACC.av.data}, "av", "me", j => { ACC.av = null; syncMyAvatar(j.avatar_v); });
  }
  if (act === "av-rm") { popToggle("acc-avrm", ME.name); ACC.err = null; return render(false); }
  if (act === "av-rmgo" && popIs("acc-avrm", ME.name)) {
    const popup = POP, visit = ACC.visit;
    ACC.busy = true; ACC.err = ACC.msg = null; render(false);
    let ok = false;
    try {
      const r = await sendJSON("DELETE", "api/account/avatar", {}), j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      ok = true;
      if (visit === ACC.visit && (!popup || POP === popup)) {
        if (popup) { FFOCUS = popup.trigger || FFOCUS; popClose(); }
        ACC.av = null; syncMyAvatar(null);
        ACC.msg = {k: "av", m: j.msg || t("member.acct_av_restored")};
        clearTimeout(ACC.mt); ACC.mt = setTimeout(() => { ACC.msg = null; render(false); }, 60000);
      }
    } catch (e) { if (visit === ACC.visit && (!popup || POP === popup)) ACC.err = {k: popup ? "pop" : "av", m: e.message || String(e)}; }
    ACC.busy = false;
    render(false);
    if (ok) accLoad("me");
    return;
  }
  if (act === "cli-os") {
    ACC.cliOs = d.os === "win" ? "win" : "unix";
    return render(false);
  }
  if (act === "pushgo" && popIs("acc-push", ME.name)) {
    const P = (ACC.me || ME).push || {}, k = POP.kind || "bark", dr = pushDraft(k);
    const target = (dr.key || v("acpushkey")).trim();
    const hasSecret = k === "bark" ? !!P.encrypted : !!P.token;
    const sameSet = !!(P.set && P.kind === k);
    const clearSecret = !!(sameSet && hasSecret && dr.clear);
    const secret = clearSecret ? "" : (dr.secret || v("acpushsecret"));
    if (sameSet) {
      if (!target && !secret && !clearSecret) {
        ACC.err = {k: "pop", m: t("member.acct_push_no_change")}; return render(false);
      }
      const conf = {};
      if (target) conf[k === "bark" ? "key" : "topic"] = target;
      if (secret) conf[k === "bark" ? "encrypt_key" : "token"] = secret;
      const body = {push: k, keep_credentials: true, [k]: conf};
      if (clearSecret) body.clear_secret = true;
      return accPost("push", body, "push", "me", j => syncMyPush(j.push));
    }
    if (!target) {
      ACC.err = {k: "pop", m: k === "bark" ? t("member.acct_push_need_bark") : t("member.acct_push_need_ntfy")}; return render(false);
    }
    const conf = k === "bark" ? {key: target, encrypt_key: secret} : {topic: target, token: secret};
    return accPost("push", {push: k, [k]: conf}, "push", "me", j => syncMyPush(j.push));
  }
  if (act === "showx") { ACC.show = null; return render(false); }
  if (act === "out") { accClearSensitive(); if (typeof destroyAllFrames === "function") destroyAllFrames({keepView: false}); await postJSON("api/logout", {}).catch(() => null); return toLogin(); }
  if (act === "pw" && popIs("acc-pw", ME.name)) {
    document.activeElement?.blur();
    if (!v("acpo") || !v("acpn")) { ACC.err = {k: "pop", m: t("member.acct_pw_need_both")}; return render(false); }
    if (v("acpn") !== v("acpn2")) { ACC.err = {k: "pop", m: t("member.acct_pw_mismatch")}; return render(false); }
    return accPost("password", {old: v("acpo"), new: v("acpn")}, "pw", "me");
  }
  if (act === "tok" && popIs("acc-tok", ME.name)) {
    const M = ACC.me || ME;
    const scope = POP.draft?.toks || document.querySelector('input[name="acs"]:checked')?.value || M?.token_scopes?.[0] || "";
    const neverExpire = scope === "admin" && !!M?.admin && M?.entry === "lan" && !!(POP.draft?.tokne ?? document.getElementById("acne")?.checked);
    const body = {name: v("acn").trim(), scopes: [scope]};
    if (neverExpire) body.never_expire = true;
    return accPost("tokens/add", body, "tok", "me",
      j => { ACC.show = {page: "me", k: "tok", name: j.name, v: j.token, until: j.until, scopes: j.scopes}; ACC.msg = null; });
  }
  if (act === "onboard" && POP?.k === "acc-onboard") {
    const name = v("acun").trim(), person = POP.id, sshSetup = POP.draft?.ss === "1";
    if (!name || !person) { ACC.err = {k: "pop", m: t("member.acct_onboard_need_fields")}; return render(false); }
    return accPost("users/add", {name, admin: POP.draft?.ur === "admin", person, ssh_setup: sshSetup}, act, "users",
      j => {
        if (ACC.guideLang && ACC.guideLangCtx === "onboard:" + person) ACC.guideLangCtx = "user:" + name;
        ACC.show = {k: "code", where: act, name, subject: person, ssh_setup: sshSetup, v: j.code};
        ACC.msg = null;
      });
  }
  const U = ACC.users?.users?.find(u => u.name === n);
  if (act === "publicopsgo") return accPost("users/public-ops", {name: n, enabled: !U?.public_ops}, "list", "users");
  if (act === "sshsetupgo") return accPost("users/ssh-setup", {name: n, enabled: !U?.ssh_setup}, "list", "users");
  if (act === "rolego") return accPost("users/role", {name: n, admin: U?.role !== "admin"}, "list", "users");
  if (act === "resetgo") return accPost("users/reset", {name: n}, "list", "users", j => { ACC.show = {page: "users", k: "code", where: "list", name: n, ssh_setup: !!U?.ssh_setup, v: j.code}; ACC.msg = null; });
  if (act === "urvgo") return accPost("users/revoke", {name: n}, "list", "users");
  if (act === "rmgo") return accPost("users/remove", {name: n}, "list", "users", closeDrw);
  // #479：在人员与账号管理中保留被隔离项目的管理员后台管理入口（移交、恢复归档、永久删除归档）
  const projPost = async (path, body) => {
    const popup = POP, visit = ACC.visit;
    ACC.busy = true; ACC.err = ACC.msg = null; render(false);
    let ok = false;
    try {
      const r = await postJSON(path, body), j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      ok = true;
      if (visit === ACC.visit && (!popup || POP === popup)) {
        if (popup) { FFOCUS = popup.trigger || FFOCUS; popClose(); }
        ACC.msg = {k: "list", m: j.msg || t("member.acct_completed")};
        clearTimeout(ACC.mt); ACC.mt = setTimeout(() => { ACC.msg = null; render(false); }, 60000);
      }
    } catch (e) { if (visit === ACC.visit && (!popup || POP === popup)) ACC.err = {k: popup ? "pop" : "list", m: e.message || String(e)}; }
    ACC.busy = false; render(false);
    if (ok) { accLoad("users"); poll(); }
  };
  if (act === "powner" || act === "pdel") { popToggle("acc-" + act, d.p, {name: n, rev: d.rev || ""}); ACC.err = null; return render(false); }
  if (act === "pownergo" && popIs("acc-powner", d.p)) return projPost("project/owner", {project: d.p, owner: v("acpo-u") || null});
  if (act === "prestore" && d.p) return projPost("project/restore", {project: d.p});
  if (act === "pdelgo" && popIs("acc-pdel", d.p)) return projPost("project/delete", {project: d.p, revision: POP.rev || d.rev || ""});
}
// 解析 SSH 地址（user@host / host / [ipv6]）与端口，生成跨平台 SSH 配置与清 HostKey 所需的干净字段（#822）
function parseSshTarget(ssh, port = 22, id = "") {
  const raw = String(ssh || "").trim();
  if (!raw) return null;
  const at = raw.lastIndexOf("@");
  const user = at > 0 ? raw.slice(0, at).trim() : "";
  const hostRaw = (at >= 0 ? raw.slice(at + 1) : raw).trim();
  const host = hostRaw.replace(/^\[|\]$/g, "");
  if (!host) return null;
  const pNum = Number(port);
  const p = Number.isInteger(pNum) && pNum >= 1 && pNum <= 65535 ? pNum : 22;
  const alias = (String(id || host).trim().replace(/[^a-zA-Z0-9._-]+/g, "-").replace(/^-+|-+$/g, "")) || "lab-gpu";
  const keyFile = `lab_${alias}`;
  const hostKeySpec = p === 22 ? host : `[${host}]:${p}`;
  return {user, host, port: p, alias, keyFile, hostKeySpec, raw};
}
// 汇总当前登录用户有权使用的活跃实验室 SSH 入口（受管理员开关 ssh_setup 门禁，仅消费后端 /api/me 权限过滤后的 ssh_hosts，结合快照在线状态按「所属算力池 > 可用主机 > 在线优先」排序，#861、#865）
function mySshHosts(M) {
  if (!M?.ssh_setup) return {list: [], defaultId: "", preferred: null};
  const src = Array.isArray(M?.ssh_hosts) ? M.ssh_hosts : [];
  const snapById = new Map((D.hosts || []).map(h => [String(h.id), h]));
  const byId = new Map();
  for (const h of src) {
    if (!h?.id || !h?.ssh) continue;
    const id = String(h.id);
    if (byId.has(id)) continue;
    const parsed = parseSshTarget(h.ssh, h.port, id);
    if (!parsed) continue;
    const snap = snapById.get(id);
    const online = !!(snap && snap.worker_up && !snap.error);
    const tier = Number.isInteger(h.tier) ? h.tier : (h.pool ? 0 : 1);
    const tag = String(h.tag || (tier === 0 ? t("member.acct_ssh_tag_pool") : tier === 1 ? t("member.acct_ssh_tag_host") : tier === 2 ? t("member.acct_ssh_tag_lab") : t("member.acct_ssh_tag_ssh")));
    byId.set(id, {
      id,
      label: String(h.label || snap?.label || id),
      ssh: parsed.raw,
      port: parsed.port,
      pool: h.pool || null,
      tier,
      tag,
      online,
    });
  }
  const list = [...byId.values()].sort((a, b) =>
    (a.tier - b.tier) || ((a.online ? 0 : 1) - (b.online ? 0 : 1)) || a.id.localeCompare(b.id)
  );
  return {list, defaultId: list.length ? list[0].id : "", preferred: list.length ? list[0] : null};
}
// 跨平台手动配置连服务器 SSH 命令片段（#861、#865，「我的 → 账号与安装」手动安装区默认折叠兜底，仅当管理员开启 ssh_setup 且有实验室 SSH 主机时渲染，复用唯一 parseSshTarget）
function manualSshSetupText(sshHost, os = "unix") {
  const info = sshHost ? parseSshTarget(sshHost.ssh, sshHost.port, sshHost.id) : null;
  if (!info) return "";
  const userLine = info.user ? [`  User ${info.user}`] : [];
  if (os === "win") {
    return [
      t("member.acct_mssh_win_1"),
      'New-Item -ItemType Directory -Force "$env:USERPROFILE\\.ssh" | Out-Null',
      `icacls "$env:USERPROFILE\\.ssh\\${info.keyFile}" /inheritance:r /grant:r "$($env:USERNAME):(R)"`,
      "",
      t("member.acct_mssh_win_2"),
      `Host ${info.alias}`,
      `  HostName ${info.host}`,
      `  Port ${info.port}`,
      ...userLine,
      `  IdentityFile ~/.ssh/${info.keyFile}`,
      "  IdentitiesOnly yes",
      "  ServerAliveInterval 60",
      "",
      t("member.acct_mssh_win_3"),
      `ssh ${info.alias} "echo ok"`,
      `# ssh-keygen -R "${info.hostKeySpec}"`,
    ].join("\n");
  }
  return [
    t("member.acct_mssh_unix_1", {keyFile: info.keyFile}),
    "mkdir -p ~/.ssh && chmod 700 ~/.ssh",
    `chmod 600 ~/.ssh/${info.keyFile}`,
    "",
    t("member.acct_mssh_unix_2"),
    `Host ${info.alias}`,
    `  HostName ${info.host}`,
    `  Port ${info.port}`,
    ...userLine,
    `  IdentityFile ~/.ssh/${info.keyFile}`,
    "  IdentitiesOnly yes",
    "  ServerAliveInterval 60",
    "  ControlMaster auto",
    "  ControlPath ~/.ssh/cm-%r@%h:%p",
    "  ControlPersist 15m",
    "",
    t("member.acct_mssh_unix_3"),
    `ssh ${info.alias} "echo ok"`,
    `# ssh-keygen -R "${info.hostKeySpec}"`,
  ].join("\n");
}
function guideBoardUrls(base, opts = {}) {
  const explicitBase = base != null && String(base).trim() !== "";
  const curUrl = String(explicitBase ? base : _boardBaseUrl()).trim().replace(/\/+$/, "");
  const me = opts.me || (typeof ACC !== "undefined" && ACC.me) || (typeof ME !== "undefined" ? ME : null);
  const board = opts.board || opts.listing?.board || (!explicitBase && me?.board_urls ? {lan: me.board_urls.lan, public: me.board_urls.public, public_exact: me.board_urls.public_exact, has_ca: me.has_ca} : null);
  let lanUrl = String(board?.lan || "").trim().replace(/\/+$/, "");
  let pubUrl = String(board?.public || "").trim().replace(/\/+$/, "");
  let pubExact = !!board?.public_exact;
  if (curUrl) {
    if (me?.entry === "public" && pubUrl && !pubExact && curUrl.startsWith(pubUrl + "/")) {
      pubUrl = curUrl;
      pubExact = true;
    }
    if (!lanUrl && !pubUrl) {
      if (me?.entry === "public" && !explicitBase) pubUrl = curUrl;
      else lanUrl = curUrl;
    } else if (!lanUrl && me?.entry === "lan" && !explicitBase && curUrl !== pubUrl) {
      lanUrl = curUrl;
    } else if (!pubUrl && me?.entry === "public" && !explicitBase && curUrl !== lanUrl) {
      pubUrl = curUrl;
    }
  }
  const hasCa = board ? !!board.has_ca : (opts.hasCa ?? (!explicitBase && me?.entry !== "public" && me?.has_ca !== false));
  const primary = lanUrl || pubUrl || curUrl;
  return {lanUrl, pubUrl, pubExact, primary, hasCa, dual: !!(lanUrl && pubUrl && lanUrl !== pubUrl)};
}
function accGuideLang(ctx = "") {
  if (ctx && ACC.guideLangCtx && ACC.guideLangCtx !== ctx) {
    ACC.guideLang = null;
    ACC.guideLangCtx = null;
  }
  if (ACC.guideLang === "zh-CN" || ACC.guideLang === "en") return ACC.guideLang;
  return langResolved();
}
function guideLangSegHtml(lang, ctx = "") {
  const zhLbl = I18N?.["zh-CN"]?.common?.lang_zh || "ZH";
  const enLbl = I18N?.en?.common?.lang_en || "EN";
  const cur = lang === "en" ? "en" : "zh-CN";
  const btn = (code, label) => `<button type="button" role="radio" aria-checked="${cur === code}" class="${cur === code ? "on" : ""}" lang="${code}" data-acc="guide-lang" data-lang="${code}"${ctx ? ` data-ctx="${esc(ctx)}"` : ""}>${esc(label)}</button>`;
  return `<div class="seg" style="margin-left:0" role="radiogroup" aria-label="${esc(t("onboard.guide_lang_aria", undefined, {lang: cur}))}">${btn("zh-CN", zhLbl)}${btn("en", enLbl)}</div>`;
}
function guideAccessSummary(u, L, opts) {
  if (!u) return {pools: [], hosts: [], rootPrefixes: []};
  const pools = (u.pools || []).map(pid => {
    const cleanId = String(pid).replace(/^pool:/, "");
    const p = L?.pools?.[cleanId] || (D.pool?.pools || []).find(x => x.id === cleanId || x.host_id === pid || x.host_id === `pool:${cleanId}`);
    const entry = p?.host_id || (cleanId === "pool" ? "pool" : `pool:${cleanId}`);
    return p?.label && p.label !== entry ? t("onboard.guide_res_pool_named", {label: p.label, entry}, opts) : entry;
  });
  const hosts = u.role === "admin" ? [] : [...new Set([...(u.hosts || []), ...(u.member_hosts || [])])];
  const rootPrefixes = Array.isArray(u.root_prefixes) ? u.root_prefixes.filter(x => x && x.prefix) : [];
  return {pools, hosts, rootPrefixes};
}
const setupLoginUrl = (baseUrl, name) => baseUrl ? `${baseUrl.replace(/\/+$/, "")}/login?setup&name=${encodeURIComponent(name)}` : "";
// 管理员发给新成员的精简接入指引（~10–12 行，绝不含设置码与私钥；连服务器 SSH 与 AI 提示词收口至用户登录后看板按权限自动带出，#655、#822、#861、#1105）
function setupGuideText(name, base, opts = {}) {
  const gLang = opts?.lang === "en" || opts?.lang === "zh-CN" ? opts.lang : langResolved();
  const gOpts = {lang: gLang};
  const gt = (k, p) => t("onboard." + k, p, gOpts);
  const urls = guideBoardUrls(base, opts);
  const u = opts.user || null;
  const L = opts.listing || null;
  const sum = guideAccessSummary(u, L, gOpts);
  const caBrowserNote = urls.hasCa ? gt("guide_ca_browser_note") : "";
  const pubPrefixNote = urls.pubExact ? "" : gt("guide_pub_prefix_note");
  const pwaTip = target => gt("guide_pwa_tip", {target});
  const loginLines = [];
  if (urls.dual) {
    loginLines.push(gt("guide_dual_lan", {url: setupLoginUrl(urls.lanUrl, name), note: caBrowserNote}));
    loginLines.push(gt("guide_dual_pub", {url: setupLoginUrl(urls.pubUrl, name), note: pubPrefixNote}));
    loginLines.push(pwaTip(gt("guide_pwa_target_pub")));
  } else if (urls.primary) {
    const isPubOnly = urls.primary === urls.pubUrl && !urls.lanUrl;
    const isLanOnly = urls.primary === urls.lanUrl && !urls.pubUrl;
    const needWarn = urls.hasCa && urls.primary.startsWith("https://") && urls.primary === urls.lanUrl;
    const needPubNote = !urls.pubExact && urls.primary === urls.pubUrl;
    if (isPubOnly) {
      loginLines.push(gt("guide_open_url", {url: setupLoginUrl(urls.primary, name), note: needPubNote ? pubPrefixNote : ""}));
      loginLines.push(pwaTip(gt("guide_pwa_target_this")));
    } else if (isLanOnly) {
      loginLines.push(gt("guide_dual_lan", {url: setupLoginUrl(urls.primary, name), note: needWarn ? caBrowserNote : ""}));
    } else {
      loginLines.push(gt("guide_open_url", {url: setupLoginUrl(urls.primary, name), note: needWarn ? caBrowserNote : needPubNote ? pubPrefixNote : ""}));
    }
  } else {
    loginLines.push(gt("guide_open_placeholder", {name: encodeURIComponent(name)}));
  }

  const lines = [
    gt("guide_header", {name}),
    gt("guide_step1"),
    ...loginLines,
  ];

  const listSep = gt("guide_list_sep"), semiSep = gt("guide_semi_sep"), childSuf = gt("ai_child_suffix");
  const resLines = [];
  if (sum.pools.length) resLines.push(gt("guide_res_pools", {items: sum.pools.join(listSep)}));
  if (sum.hosts.length) resLines.push(gt("guide_res_hosts", {items: sum.hosts.join(listSep)}));
  if (sum.rootPrefixes.length) {
    const rpTxt = sum.rootPrefixes.map(r => `${r.label || r.target} → ${r.prefix}${r.require_child ? childSuf : "/"}`).join(semiSep);
    resLines.push(gt("guide_res_root", {items: rpTxt}));
  }
  if (resLines.length) {
    lines.push(gt("guide_res_title"), ...resLines);
  }

  const needSsh = !!(u?.ssh_setup);
  const never = onboardText("never", gOpts);
  if (needSsh) {
    lines.push(
      gt("guide_step2_ssh"),
      gt("guide_step3_ssh", {never}),
    );
  } else {
    lines.push(
      gt("guide_step2_no_ssh"),
      gt("guide_step3_no_ssh", {never}),
    );
  }
  lines.push(gt("guide_step4", {rule: onboardText("projectRule", gOpts)}));
  return lines.join("\n");
}
function tokAdminOptSync(scope) {
  const isAdm = scope === "admin";
  const wrap = document.getElementById("acne-wrap");
  if (wrap) wrap.hidden = !isAdm;
  if (!isAdm && POP?.draft) {
    POP.draft.tokne = false;
    const ck = document.getElementById("acne");
    if (ck) ck.checked = false;
  }
}
// 只显示这一次的令牌原文、设置码：复制、知道了；设置码面板附精简「复制接入指引」（#822、#861、#865）
function accShow(k, where, name) {
  const S = ACC.show;
  if (S?.k !== k || (where && S.where !== where) || (name && S.name !== name)) return "";
  const tok = k === "tok";
  let guideBtn = "", guidePanel = "";
  let needSsh = false;
  if (!tok) {
    const L = ACC.users;
    const u = L?.users?.find(x => x.name === S.name) || {name: S.name, fleet_person: S.subject || null, ssh_setup: !!S.ssh_setup};
    needSsh = !!u.ssh_setup;
    const gCtx = "user:" + S.name;
    const gLang = accGuideLang(gCtx);
    const gOpts = {lang: gLang};
    const guide = setupGuideText(S.name, undefined, {user: u, listing: L, board: L?.board, lang: gLang});
    guideBtn = `<button class="btn mini-btn" data-copy="${esc(guide)}">${esc(t("onboard.copy_guide", undefined, gOpts))}</button>`;
    guidePanel = `<div class="guide-lang-bar" style="margin-top:6px"><div class="row wrap" style="align-items:center;gap:8px;margin-bottom:4px"><span class="sm mut">${esc(t("onboard.guide_lang_label"))}</span>${guideLangSegHtml(gLang, gCtx)}</div><details class="dfold guide-preview"><summary class="sm mut">${esc(t("onboard.guide_preview_summary", undefined, gOpts))}</summary><pre class="account-ai-pre">${esc(guide)}</pre></details></div>`;
  }
  const tokExp = S.until ? t("member.acct_tok_exp", {when: tsNear(S.until)}) : Array.isArray(S.scopes) && S.scopes.includes("admin") ? t("member.acct_tok_perm") : "";
  const tokHeader = `<code>Authorization: Bearer &lt;${esc(t("member.acct_tok_header_ph"))}&gt;</code>`;
  const note = tok
    ? t("member.acct_show_tok_note", {header: tokHeader, exp: esc(tokExp)})
    : t("member.acct_show_code_note") + (needSsh ? t("member.acct_show_code_ssh_note") : "");
  const shownName = tok ? tokenDisplayName(S.name) : S.name;
  return `<div class="secret" role="status"><div class="row wrap"><b>${esc(tok ? t("member.acct_show_tok_title", {name: shownName}) : t("member.acct_show_code_title", {name: shownName}))}</b><span class="sp"></span>
      <button class="btn mini-btn" data-copy="${esc(S.v)}">${esc(t(tok ? "member.acct_copy_tok" : "member.acct_copy_code"))}</button>${guideBtn}<button class="btn mini-btn" data-acc="showx">${esc(t("member.acct_got_it"))}</button></div>
    <code class="v">${esc(S.v)}</code>
    <div class="sm mut">${note}</div></div>${guidePanel}`;
}
const accGo = (act, n, text, danger = false) => `<button class="btn pri${danger ? " dz" : ""}" data-acc="${act}" data-n="${esc(n)}" ${ACC.busy ? "disabled" : ""}>${text}</button>`;
const accScopes = (ss, info) => ss.map(s => `<span class="chip" ${tip(scopeDisplayHelp(s, info?.[s]?.[1] || ""))}>${esc(scopeDisplayName(s, info?.[s]?.[0] || s))}</span>`).join(" ");
const clientLabel = status => ({outdated: t("member.acct_cli_outdated"), below_minimum: t("member.acct_cli_below_min"), unknown: t("member.acct_cli_unknown"), inactive: t("member.acct_cli_inactive")})[status];
function accClient(x) {
  if (!x.client_commit) return "";
  const status = x.client_status;
  const label = clientLabel(status);
  const action = status === "outdated" || status === "below_minimum";
  const short = x.client_commit.slice(0, 7);
  if (!action && !label) {
    return `<div class="sm mut"><span ${tip(t("member.acct_cli_ver_tip", {ver: short}))}>${esc(t("member.acct_cli_label"))}</span> · ${tsNear(x.client_seen)}</div>`;
  }
  return `<div class="sm mut"><span ${tip(t("member.acct_cli_ver_tip", {ver: short}))}>${esc(t("member.acct_cli_label"))}</span>${action ? ` <code>${esc(short)}</code>` : ""} · ${tsNear(x.client_seen)}
    ${label ? `<span class="badge ${status === "below_minimum" ? "b-bad" : action ? "b-warn" : "b-mute"}">${esc(label)}</span>` : ""}
    ${action ? `${esc(t("member.acct_cli_run_update"))}<code>labmon update</code>` : ""}</div>`;
}
// 一行会话或令牌（「我的账号」两张卡、「账号」里展开的明细共用）：x 是会话（有 ua）或令牌（有 scopes）
const LEGACY_CLI_TOK_HOST_RE = /^\u547d\u4ee4\u884c(?:\uff08(.+?)\uff09|\((.+?)\))(?:\uff08\u7ba1\u7406\u5458\uff09|\(\u7ba1\u7406\u5458\))?$/;
const LEGACY_CLI_TOK_BARE_RE = /^\u547d\u4ee4\u884c(?:\uff08\u7ba1\u7406\u5458\uff09|\(\u7ba1\u7406\u5458\))?$/;
function tokenDisplayName(name) {
  const raw = String(name || "");
  if (langResolved() !== "en") return raw;
  const m = LEGACY_CLI_TOK_HOST_RE.exec(raw);
  if (m) {
    const inner = (m[1] || m[2] || "").trim();
    if (inner === "\u7ba1\u7406\u5458") return "CLI";
    if (inner) return `CLI (${inner})`;
  }
  if (LEGACY_CLI_TOK_BARE_RE.test(raw)) return "CLI";
  return raw;
}
function accItem(x, info, owner = "") {
  const tok = !!x.scopes;
  const permAdmin = tok && x.scopes.includes("admin") && x.until == null;
  const name = tok ? `<b>${esc(tokenDisplayName(x.name))}</b> ${accScopes(x.scopes, info)}${permAdmin ? ` <span class="badge b-warn" ${tip(t("member.acct_perm_admin_tip"))}>${esc(t("member.acct_perm_badge"))}</span>` : ""}` : `<b ${tip(x.ua || "")}>${esc(uaName(x.ua))}</b>${x.this ? ` <span class="badge b-ok">${esc(t("member.acct_this_browser"))}</span>` : ""}`;
  const recent = x.seen ? t("member.acct_last_used", {when: tsNear(x.seen)}) : t("member.acct_never_used");
  const when = [tok ? recent : "", tok ? t("member.acct_created_at", {when: tsNear(x.t)}) : t("member.acct_signed_in_at", {entry: esc(entryDisplayName(x.entry, x.entry_name || "")), when: tsNear(x.t)}),
    x.until ? t(tok ? "member.acct_expires_tok" : "member.acct_expires_sess", {when: tsNear(x.until)}) : tok ? t(permAdmin ? "member.acct_perm_long" : "member.acct_no_expiry") : ""].filter(Boolean).join(" · ");
  const attr = `data-id="${esc(x.id)}"${owner ? ` data-n="${esc(owner)}"` : ""}`;
  const btn = x.this && !owner ? "" : popConfirm(
    `<button class="btn mini-btn" data-acc="${owner ? "urv1" : "rv"}" ${attr}>${esc(t(tok ? "member.acct_revoke_tok" : "member.acct_revoke_sess"))}</button>`,
    popIs("acc-revoke", x.id) && POP.name === (owner || undefined),
    `<b>${esc(t(tok ? "member.acct_revoke_tok_title" : "member.acct_revoke_sess_title"))}</b><div class="rn-note">${esc(t(tok ? "member.acct_revoke_tok_note" : "member.acct_revoke_sess_note"))}</div>${accLine("pop")}`,
    `<button class="btn pri dz" data-acc="revokego" ${attr} data-where="${owner ? "list" : tok ? "tok" : "session"}" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_confirm_revoke"))}</button>`);
  return `<div class="urow sm-row"><div class="u">${icon(tok ? "lock" : "user")}<div class="t">${name}${tok ? "" : ` <span class="sm mut">${recent}</span>`}<div class="sm mut">${when}</div>${tok ? accClient(x) : ""}</div></div>
    ${btn ? `<div class="acts">${btn}</div>` : ""}</div>`;
}
const sessDays = () => [[1, t("member.acct_day_1")], [2, t("member.acct_day_2")], [3, t("member.acct_day_3")], [4, t("member.acct_day_4")], [5, t("member.acct_day_5")], [6, t("member.acct_day_6")], [7, t("member.acct_day_7")]];
const sessDayKind = k => ({holiday: t("member.acct_dk_holiday"), workday_makeup: t("member.acct_dk_makeup"), weekday: t("member.acct_dk_weekday"), weekend: t("member.acct_dk_weekend")})[k] || k;
const sessPresetLabel = k => t(`member.acct_sp_${k}_label`);
const sessPresetDesc = k => t(`member.acct_sp_${k}_desc`);
const SESS_PRESETS = {
  offwork: {
    cn_holidays: true,
    windows: [
      {days: [1, 2, 3, 4, 5], start: "00:00", end: "09:00"},
      {days: [1, 2, 3, 4, 5], start: "18:30", end: "24:00"},
      {days: [6, 7], start: "00:00", end: "24:00"},
    ],
  },
  weekend: {
    cn_holidays: true,
    windows: [{days: [6, 7], start: "00:00", end: "24:00"}],
  },
  always: {
    cn_holidays: true,
    windows: [{days: [1, 2, 3, 4, 5, 6, 7], start: "00:00", end: "24:00"}],
  },
  custom: {},
};
const SESS_MAX_WIN = 8;
const ME_PUSH_POLL_MS = 60000, ME_ONBOARD_POLL_MS = 30000;
function mePushRefreshIfDue(nowMs = Date.now()) {
  if (!LIVE || !ME?.account || ACC.busy || ACC.load.me || POP) return false;
  const r = route();
  const onPush = r.kind === "me" && r.tab === "push";
  const onOnboard = r.kind === "home" && typeof showHomeOnboard === "function" && showHomeOnboard();
  const onColabGuide = r.kind === "colab" && typeof colabDriveAuthRefreshNeeded === "function" && colabDriveAuthRefreshNeeded();
  if (!onPush && !onOnboard && !onColabGuide) return false;
  const last = ACC.at.me || 0;
  if (onOnboard || onColabGuide) {
    if (last && nowMs - last < ME_ONBOARD_POLL_MS) return false;
    accLoad("me");
    return true;
  }
  const nw = (ACC.me || ME)?.push?.session_status?.next_window;
  const crossed = typeof nw === "number" && Number.isFinite(nw) && nowMs / 1000 >= nw && last / 1000 < nw;
  if (!crossed && nowMs - last < ME_PUSH_POLL_MS) return false;
  accLoad("me");
  return true;
}
const cloneWins = ws => (ws || []).map(w => ({days: [...(w.days || [])].sort((a, b) => a - b), start: String(w.start || "00:00"), end: String(w.end || "24:00")}));
function sessNorm(raw) {
  const s = raw && typeof raw === "object" ? raw : {};
  return {
    projects: Array.isArray(s.projects) ? s.projects.map(String) : [],
    tz: s.tz || "Asia/Shanghai",
    cn_holidays: s.cn_holidays !== false,
    windows: cloneWins(s.windows),
  };
}
const sessModeOf = p => {
  const ps = p?.session?.projects;
  return !Array.isArray(ps) || !ps.length ? "off" : ps.includes("*") ? "all" : "pick";
};
function sessEnsure(M) {
  const norm = sessNorm((M.push || {}).session), src = JSON.stringify(norm);
  if (ACC.sess && ACC.sess.src === src) return ACC.sess;
  const ps = norm.projects, mode = sessModeOf({session: norm});
  ACC.sess = {src, mode, projects: new Set(mode === "pick" ? ps : []), tz: norm.tz, cn_holidays: norm.cn_holidays, windows: cloneWins(norm.windows)};
  return ACC.sess;
}
function sessPresetOf(d) {
  if (d?.forceCustom) return "custom";
  const sig = JSON.stringify({cn_holidays: !!d.cn_holidays, windows: cloneWins(d.windows)});
  for (const k of ["offwork", "weekend", "always"]) {
    const p = SESS_PRESETS[k];
    if (sig === JSON.stringify({cn_holidays: p.cn_holidays, windows: cloneWins(p.windows)})) return k;
  }
  return "custom";
}
function sessPayload(d) {
  const projects = d.mode === "off" ? [] : d.mode === "all" ? ["*"] : [...d.projects];
  return {projects, tz: d.tz || "Asia/Shanghai", cn_holidays: !!d.cn_holidays, windows: cloneWins(d.windows)};
}
function sessValidate(d) {
  if (d.mode === "pick" && !d.projects.size) return t("member.acct_sess_err_pick");
  if (d.mode !== "off") {
    if (!d.windows.length && !d.cn_holidays) return t("member.acct_sess_err_empty");
    for (let i = 0; i < d.windows.length; i++) {
      const w = d.windows[i];
      if (!w.days.length) return t("member.acct_sess_err_days", {i: i + 1});
      if (!/^\d{2}:\d{2}$/.test(w.start) || !/^\d{2}:\d{2}$/.test(w.end)) return t("member.acct_sess_err_fmt", {i: i + 1});
      if (w.start === w.end) return t("member.acct_sess_err_same", {i: i + 1});
    }
  }
  return null;
}
function sessAct(act, ds = {}) {
  const M = ACC.me || ME;
  if (!M) return;
  const d = sessEnsure(M);
  ACC.err = ACC.err?.k === "sess" ? null : ACC.err;
  if (act === "mode") {
    const prev = d.mode;
    d.mode = ds.val || "off";
    if (prev === "off" && d.mode !== "off" && !d.windows.length) {
      d.cn_holidays = SESS_PRESETS.offwork.cn_holidays;
      d.windows = cloneWins(SESS_PRESETS.offwork.windows);
    }
    return render(false);
  }
  if (act === "preset") {
    const k = ds.val;
    if (SESS_PRESETS[k]?.windows) {
      d.forceCustom = false;
      d.cn_holidays = SESS_PRESETS[k].cn_holidays;
      d.windows = cloneWins(SESS_PRESETS[k].windows);
      ACC.sessWinOpen = false;
    } else if (k === "custom") {
      d.forceCustom = true;
      ACC.sessWinOpen = true;
      if (!d.windows.length) d.windows = [{days: [1, 2, 3, 4, 5], start: "18:30", end: "09:00"}];
    }
    return render(false);
  }
  if (act === "day") {
    const w = d.windows[+ds.idx], day = +ds.day;
    if (!w || !day) return;
    d.forceCustom = false;
    w.days = w.days.includes(day) ? w.days.filter(x => x !== day) : [...w.days, day].sort((a, b) => a - b);
    return render(false);
  }
  if (act === "add-win") {
    if (d.windows.length >= SESS_MAX_WIN) return;
    d.forceCustom = false;
    d.windows.push({days: [1, 2, 3, 4, 5], start: "18:30", end: "09:00"});
    return render(false);
  }
  if (act === "rm-win") {
    d.forceCustom = false;
    d.windows.splice(+ds.idx, 1);
    return render(false);
  }
  if (act === "quick-all") {
    if (!(M.push || {}).set) { ACC.err = {k: "sess", m: t("member.acct_sess_need_push")}; return render(false); }
    const pk = ds.preset === "always" ? "always" : "offwork";
    const pr = SESS_PRESETS[pk];
    d.mode = "all";
    d.forceCustom = false;
    d.cn_holidays = pr.cn_holidays;
    d.windows = cloneWins(pr.windows);
    ACC.sessWinOpen = false;
    return accPost("push", {session: sessPayload(d)}, "sess", "me", j => { syncMyPush(j.push); ACC.sess = null; });
  }
  if (act === "save") {
    if (!(M.push || {}).set) { ACC.err = {k: "sess", m: t("member.acct_sess_need_push")}; return render(false); }
    const err = sessValidate(d);
    if (err) { ACC.err = {k: "sess", m: err}; return render(false); }
    return accPost("push", {session: sessPayload(d)}, "sess", "me", j => { syncMyPush(j.push); ACC.sess = null; });
  }
}
function sessWinNote(w) {
  const allDay = w.start === "00:00" && w.end === "24:00";
  if (allDay) return "";
  if (w.end === "24:00" || (w.end === "00:00" && w.start !== "00:00")) return `<span class="sm mut">${esc(t("member.acct_win_midnight"))}</span>`;
  if (w.start > w.end) return `<span class="badge b-warn">${esc(t("member.acct_win_cross", {end: w.end}))}</span>`;
  if (w.start === w.end) return `<span class="badge b-bad">${esc(t("member.acct_win_same"))}</span>`;
  return "";
}
function sessInput(el, how = "change") {
  const M = ACC.me || ME;
  if (!M) return;
  const d = sessEnsure(M), ds = el.dataset || {};
  ACC.err = ACC.err?.k === "sess" ? null : ACC.err;
  if ("sessproj" in ds) { el.checked ? d.projects.add(ds.sessproj) : d.projects.delete(ds.sessproj); return render(false); }
  if ("sesshol" in ds) { d.forceCustom = false; d.cn_holidays = !!el.checked; return render(false); }
  if ("sessall" in ds) {
    const w = d.windows[+ds.sessall];
    if (!w) return;
    d.forceCustom = false;
    if (el.checked) { w.start = "00:00"; w.end = "24:00"; }
    else { w.start = "18:30"; w.end = "09:00"; }
    return render(false);
  }
  if ("sesstime" in ds) {
    const [i, field] = ds.sesstime.split(":"), w = d.windows[+i];
    if (!w || !["start", "end"].includes(field)) return;
    d.forceCustom = false;
    const prevPreset = sessPresetOf(d);
    const raw = el.value || (field === "start" ? "00:00" : "24:00");
    w[field] = (field === "end" && raw === "00:00" && w.start !== "00:00") ? "24:00" : raw;
    const noteEl = el.closest?.(".sess-win")?.querySelector?.(".sess-note");
    if (noteEl) noteEl.innerHTML = sessWinNote(w);
    if (how === "change") {
      // 同模式防护：时间输入完成若导致内置预设切换为自定义，先失焦避免 selecting() 阻断 render(false)
      if (sessPresetOf(d) !== prevPreset && document.activeElement === el) el.blur?.();
      return render(false);
    }
    return;
  }
}
function sessionStatusText(st, d) {
  const code = st?.code || "";
  if (code === "no_push") return t("member.acct_sess_st_no_push");
  if (code === "muted") return t("member.acct_sess_st_muted", {cat: pushCatLabel("session_action")});
  if (code === "disabled") return t("member.acct_sess_st_disabled");
  if (code === "project_not_allowed") return t("member.acct_sess_st_proj_denied");
  if (code === "ok") return t(st?.day_kind === "holiday" ? "member.acct_sess_st_holiday" : "member.acct_sess_st_ok");
  if (code === "outside_window") {
    if (d && !d.windows?.length && !d.cn_holidays) return t("member.acct_sess_st_no_windows");
    const hasNum = typeof st?.next_window === "number" && Number.isFinite(st.next_window);
    const next = langResolved() === "en"
      ? (hasNum ? tsNear(st.next_window) : (st?.next_window_text || ""))
      : (st?.next_window_text || (hasNum ? tsNear(st.next_window) : ""));
    return next ? t("member.acct_sess_st_outside_next", {next}) : t("member.acct_sess_st_outside");
  }
  return st?.reason || t("member.acct_sess_default_off");
}
function sessionHolidayWarn(hs, d) {
  if (!d?.cn_holidays || !hs) return "";
  if (hs.warning_code === "expired") {
    return t("member.acct_sess_hol_expired", {year: hs.year || new Date().getFullYear()});
  }
  if (hs.warning_code === "read_failed") {
    if (langResolved() === "zh-CN" && hs.warning) return String(hs.warning);
    const base = t("member.acct_sess_hol_read_failed");
    return hs.warning ? `${base} (${hs.warning})` : base;
  }
  return hs.warning ? String(hs.warning) : "";
}
function sessionPushSec(M) {
  const P = M.push || {};
  if (!P.set) {
    return dSec(t("member.acct_sess_title"), `<p class="sm mut">${esc(t("member.acct_sess_unset"))}</p>${accLine("sess")}`, helpTip("acc_sess_push"));
  }
  const st = P.session_status || {}, hs = st.holiday_status || {};
  const d = sessEnsure(M), preset = sessPresetOf(d), dis = ACC.busy ? "disabled" : "";
  const candProjs = [...new Set([...(M.admin ? (D.projects || []).map(p => p.id) : (M.own || [])), ...d.projects])];
  const dirty = JSON.stringify(sessPayload(d)) !== d.src;
  const q = P.session_quota || {};
  const qLimit = Number.isFinite(Number(q.limit)) && Number(q.limit) > 0 ? Number(q.limit) : (M.admin ? 100 : 30);
  const qUsed = Number.isFinite(Number(q.used)) && Number(q.used) >= 0 ? Number(q.used) : 0;
  const qCls = qUsed >= qLimit ? "b-bad" : qUsed >= Math.ceil(qLimit * 0.8) ? "b-warn" : "b-mute";
  const statusBar = `<div class="sess-bar"><span class="badge ${st.allowed ? "b-ok" : st.code === "muted" ? "b-warn" : "b-mute"}">${esc(t(st.allowed ? "member.acct_sess_allowed" : "member.acct_sess_blocked"))}</span>
        <span>${esc(sessionStatusText(st, d))}</span>
        ${st.day_kind ? `<span class="badge b-mute">${esc(sessDayKind(st.day_kind))}</span>` : ""}
        <span class="badge ${qCls}">${esc(t("member.acct_sess_quota", {used: qUsed, limit: qLimit}))}</span></div>`;
  const holWarnText = sessionHolidayWarn(hs, d);
  const holWarn = holWarnText ? `<div class="sess-warn">${esc(holWarnText)}</div>` : "";
  const modeBtns = [["off", t("member.acct_sess_mode_off")], ["all", t("member.acct_sess_mode_all")], ["pick", t("member.acct_sess_mode_pick")]].map(([k, label]) =>
    `<button type="button" role="radio" aria-checked="${d.mode === k}" class="${d.mode === k ? "on" : ""}" data-sess="mode" data-val="${k}" ${dis}>${esc(label)}</button>`).join("");
  const projPick = d.mode === "pick" ? `<div class="rg-tos sess-projs">${candProjs.length ? candProjs.map(pid =>
    `<label class="rg-to"><input type="checkbox" data-sessproj="${esc(pid)}"${d.projects.has(pid) ? " checked" : ""} ${dis}><span><b>${esc(pid)}</b>${D.projects?.find(p => p.id === pid)?.title ? ` <span class="sm mut">${esc(D.projects.find(p => p.id === pid).title)}</span>` : ""}</span></label>`).join("")
    : `<div class="sm mut">${esc(t("member.acct_sess_no_projs"))}</div>`}</div>` : "";
  const presetBtns = ["offwork", "weekend", "always", "custom"].map(k =>
    `<button type="button" role="radio" aria-checked="${preset === k}" class="${preset === k ? "on" : ""}" data-sess="preset" data-val="${k}" ${dis}>${esc(sessPresetLabel(k))}</button>`).join("");
  const winRows = d.windows.map((w, i) => {
    const allDay = w.start === "00:00" && w.end === "24:00";
    const daysHtml = sessDays().map(([n, lb]) =>
      `<button type="button" class="sess-day${w.days.includes(n) ? " on" : ""}" aria-pressed="${w.days.includes(n)}" data-sess="day" data-idx="${i}" data-day="${n}" ${dis}>${esc(lb)}</button>`).join("");
    return `<div class="sess-win">
      <div class="sess-days" role="group" aria-label="${esc(t("member.acct_sess_day_aria", {i: i + 1}))}">${daysHtml}</div>
      <div class="sess-times">
        <label class="sess-all sm"><input type="checkbox" data-sessall="${i}"${allDay ? " checked" : ""} ${dis}> ${esc(t("member.acct_sess_all_day"))}</label>
        ${allDay ? `<span class="sm mut">00:00 – 24:00</span>`
          : `<input type="time" class="ain sess-tin" aria-label="${esc(t("member.acct_sess_start_aria", {i: i + 1}))}" data-sesstime="${i}:start" value="${esc(w.start)}" ${dis}><span class="sm mut">${esc(t("member.acct_sess_to"))}</span><input type="time" class="ain sess-tin" aria-label="${esc(t("member.acct_sess_end_aria", {i: i + 1}))}" data-sesstime="${i}:end" value="${esc(w.end === "24:00" ? "00:00" : w.end)}" ${dis}>`}
        <span class="sess-note">${sessWinNote(w)}</span>
        <span class="sp"></span>
        <button type="button" class="btn mini-btn" data-sess="rm-win" data-idx="${i}" ${dis}>${esc(t("member.acct_delete"))}</button>
      </div></div>`;
  }).join("");
  const yearsNote = hs.years?.length ? t("member.acct_sess_years_known", {years: hs.years.join(t("member.acct_sep_enum"))}) : t("member.acct_sess_years_def");
  const winsDetail = `<div class="field"><span>${esc(t("member.acct_sess_custom_hd", {max: SESS_MAX_WIN, tz: d.tz}))}</span>
        <div class="sess-wins">${winRows || `<div class="sm mut">${esc(t("member.acct_sess_custom_empty"))}</div>`}</div>
        <div class="row wrap" style="gap:8px;align-items:center;margin-top:4px">
          <button type="button" class="btn mini-btn" data-sess="add-win" ${d.windows.length >= SESS_MAX_WIN || ACC.busy ? "disabled" : ""}>${esc(t("member.acct_sess_add_win"))}</button>
          <span class="sm mut">${esc(t("member.acct_sess_win_cnt", {n: d.windows.length, max: SESS_MAX_WIN}))}</span>
        </div></div>
      <label class="rg-to sess-hol"><input type="checkbox" data-sesshol${d.cn_holidays ? " checked" : ""} ${dis}><span><b>${esc(t("member.acct_sess_hol_title"))}</b><div class="sm mut">${esc(t("member.acct_sess_hol_desc", {years: yearsNote}))}</div></span></label>`;
  const winFoldOpen = preset === "custom" || !!ACC.sessWinOpen || ACC.err?.k === "sess";
  const winSection = preset === "custom"
    ? winsDetail
    : `<details class="dfold sess-fold" data-sessfold${winFoldOpen ? " open" : ""}>
        <summary><span class="sm">${esc(t("member.acct_sess_fold_sum"))}</span><span class="sm mut">${esc(t("member.acct_sess_fold_meta", {n: d.windows.length, tz: d.tz}))}</span></summary>
        <div class="sess-fold-body">${winsDetail}</div>
      </details>`;
  const schedArea = d.mode === "off" ? "" : `<div class="sess-block">
      <div class="field"><span>${esc(t("member.acct_sess_preset_lbl"))}</span><div class="seg form-seg sess-seg" role="radiogroup" aria-label="${esc(t("member.acct_sess_preset_lbl"))}">${presetBtns}</div>
        <div class="sm mut sess-preset-sum">${esc(sessPresetDesc(preset))}${preset !== "custom" ? esc(t("member.acct_sess_preset_tz", {tz: d.tz})) : ""}</div></div>
      ${winSection}
    </div>`;
  const saveDis = !P.set || ACC.busy ? "disabled" : "";
  return dSec(t("member.acct_sess_title"), `${statusBar}${holWarn}
    <div class="aform sess-form">
      <div class="field"><span>${esc(t("member.acct_sess_projs_lbl"))}</span><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_sess_projs_lbl"))}">${modeBtns}</div>
        <div class="sm mut">${esc(t("member.acct_sess_projs_desc", {limit: M.admin ? "100" : "30"}))}</div>
        ${projPick}</div>
      ${schedArea}
      <div class="row wrap" style="gap:8px;align-items:center">
        <button type="button" class="btn pri" data-sess="save" ${saveDis}>${esc(t(ACC.busy ? "member.acct_saving" : "member.acct_sess_save"))}</button>
        ${dirty ? `<span class="sm mut">${esc(t("member.acct_sess_dirty"))}</span>` : ""}
        <span class="sm mut">${esc(t("member.acct_sess_foot"))}</span>
      </div>
    </div>${accLine("sess")}`, helpTip("acc_sess_push"));
}
const PUSH_DEF_SERVERS = {bark: "https://api.day.app", ntfy: "https://ntfy.sh"};
function pushDraft(kind = POP?.kind || "bark") {
  if (!POP) return {key: "", secret: "", clear: false};
  POP.drafts ||= {bark: {key: "", secret: "", clear: false}, ntfy: {key: "", secret: "", clear: false}};
  const k = kind === "ntfy" ? "ntfy" : "bark";
  POP.drafts[k] ||= {key: "", secret: "", clear: false};
  return POP.drafts[k];
}
function pushBarkUrlHint(val, server) {
  const s = String(val || "").trim();
  if (!s) return "";
  const srv = String(server || PUSH_DEF_SERVERS.bark).replace(/\/+$/, "");
  if (/^https?:\/\//i.test(s)) {
    const low = s.toLowerCase(), pref = srv.toLowerCase() + "/";
    if (low.startsWith(pref)) return t("member.acct_bark_url_ok");
    return t("member.acct_bark_url_mismatch", {srv});
  }
  if (/[\s/?#]/.test(s)) return t("member.acct_bark_key_bad");
  return "";
}
function pushDraftInput(el) {
  if (POP?.k !== "acc-push") return;
  const field = el.dataset.pushf, k = POP.kind || "bark", dr = pushDraft(k);
  if (field === "key" || field === "secret") dr[field] = el.value;
  if (field === "key" && k === "bark") {
    const P = (ACC.me || ME)?.push || {};
    const srv = (P.set && P.kind === "bark" && P.server) ? P.server : PUSH_DEF_SERVERS.bark;
    const hintEl = document.getElementById("acpushhint");
    if (hintEl) hintEl.textContent = pushBarkUrlHint(el.value, srv);
  }
}
function pushCatToggle(catId, checked) {
  const M = ACC.me || ME, P = M?.push || {};
  if (!P.set || ACC.busy) return;
  const cur = new Set(P.mute || []);
  if (checked) cur.delete(catId); else cur.add(catId);
  const nextMute = [...cur];
  return accPost("push", {mute: nextMute}, "push", "me", j => syncMyPush(j.push || {...P, mute: nextMute}));
}
function pushSec(M) {
  const P = M.push || {}, name = M.name, open = popIs("acc-push", name), kind = POP?.kind === "ntfy" ? "ntfy" : "bark", bark = kind === "bark";
  const cats = (Array.isArray(P.cats) && P.cats.length ? P.cats : pushCatsFor(!!M.admin)).map(pushCatLocal);
  const sameSet = !!(P.set && P.kind === kind);
  const hasSecret = bark ? !!P.encrypted : !!P.token;
  const dr = open ? pushDraft(kind) : {key: "", secret: "", clear: false};
  const clearOn = !!(sameSet && hasSecret && dr.clear);
  const curSrv = (sameSet && P.server) ? P.server : PUSH_DEF_SERVERS[kind];
  const customSrvNote = sameSet && P.server && P.server !== PUSH_DEF_SERVERS[kind]
    ? `<div class="sm mut">${t("member.acct_push_custom_srv", {srv: `<code>${esc(P.server)}</code>`})}</div>` : "";
  const b = (act, title) => `<button class="btn" data-acc="${act}" ${ACC.busy ? "disabled" : ""}>${esc(title)}</button>`;
  const guideSteps = bark
    ? `<ol class="push-guide-ol">
        <li>${t("member.acct_bark_step_1")}</li>
        <li>${t("member.acct_bark_step_2")}</li>
        <li>${t("member.acct_bark_step_3")}</li>
      </ol>`
    : `<ol class="push-guide-ol">
        <li>${t("member.acct_ntfy_step_1")}</li>
        <li>${t("member.acct_ntfy_step_2")}</li>
        <li>${t("member.acct_ntfy_step_3")}</li>
      </ol>`;
  const guide = `<div class="push-guide" data-push-guide="${bark ? "bark" : "ntfy"}">
    <div class="push-guide-hd"><b>${esc(t(bark ? "member.acct_bark_guide_hd" : "member.acct_ntfy_guide_hd"))}</b>
      <a class="push-guide-more" href="${esc(DH.help("faq"))}" data-help-go="faq" data-help-deep="push">${esc(t("member.acct_push_guide_more"))}</a></div>
    ${guideSteps}
  </div>`;
  const keyPh = sameSet ? t("member.acct_push_key_ph_saved") : t(bark ? "member.acct_push_key_ph_bark" : "member.acct_push_key_ph_ntfy");
  const secPh = clearOn ? t("member.acct_push_sec_ph_clear") : sameSet ? t(hasSecret ? "member.acct_push_key_ph_saved" : "member.acct_push_sec_ph_unset") : t(bark ? "member.acct_push_sec_ph_bark" : "member.acct_push_sec_ph_ntfy");
  const clearBox = sameSet && hasSecret
    ? `<label class="pop-ck"><input type="checkbox" data-pushclear${clearOn ? " checked" : ""} ${ACC.busy ? "disabled" : ""}><span>${esc(t(bark ? "member.acct_push_clear_bark" : "member.acct_push_clear_ntfy"))}</span></label>` : "";
  const urlHint = bark ? pushBarkUrlHint(dr.key, curSrv) : "";
  const edit = popConfirm(b("push", t(P.set ? "member.acct_push_edit" : "member.acct_push_set")), open, open ? `<div class="aform acc-pop-form push-pop-form">
    <div class="field"><span>${esc(t("member.acct_push_kind_lbl"))}</span><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_push_kind_lbl"))}">
      <button type="button" role="radio" aria-checked="${bark}" class="${bark ? "on" : ""}" data-pushkind="bark">Bark</button>
      <button type="button" role="radio" aria-checked="${!bark}" class="${!bark ? "on" : ""}" data-pushkind="ntfy">ntfy</button>
    </div></div>
    ${guide}
    <label>${esc(t(bark ? "member.acct_push_key_bark" : "member.acct_push_key_ntfy"))}<input id="acpushkey" class="ain" type="password" data-pushf="key" value="${esc(dr.key || "")}" placeholder="${esc(keyPh)}" autocomplete="off"></label>
    ${bark ? `<div class="sm mut push-url-hint" id="acpushhint">${esc(urlHint)}</div>` : ""}
    <label>${esc(t(bark ? "member.acct_push_sec_bark" : "member.acct_push_sec_ntfy"))}<input id="acpushsecret" class="ain" type="password" data-pushf="secret" value="${esc(clearOn ? "" : (dr.secret || ""))}" placeholder="${esc(secPh)}" autocomplete="off" ${clearOn ? "disabled" : ""}></label>
    ${clearBox}${customSrvNote}
    <p class="sm mut">${esc(t("member.acct_push_test_note"))}</p></div>
    ${accLine("pop")}` : "", accGo("pushgo", name, esc(t("member.acct_save"))), true);
  const rm = P.set || P.error ? popConfirm(b("pushrm", t("member.acct_push_rm")), popIs("acc-pushrm", name),
    `<div class="rn-note">${esc(t("member.acct_push_rm_note"))}</div>${accLine("pop")}`, accGo("pushrmgo", name, esc(t("member.acct_delete")), true)) : "";
  const mutedSet = new Set(P.mute || []);
  const mutedNames = (P.mute || []).map(id => cats.find(c => c.id === id)?.label || pushCatLabel(id));
  const catCard = P.set ? `<div class="push-cats">
    <div class="push-cats-hd"><b>${esc(t("member.acct_push_cats_hd"))}</b><span class="sm mut">${esc(mutedNames.length ? t("member.acct_push_cats_muted", {names: mutedNames.join(t("member.acct_sep_enum"))}) : t("member.acct_push_cats_all"))}</span></div>
    <div class="rg-tos">${cats.map(c =>
      `<label class="rg-to"><input type="checkbox" data-pushcat="${esc(c.id)}"${!mutedSet.has(c.id) ? " checked" : ""} ${ACC.busy ? "disabled" : ""}><span><b>${esc(c.label)}</b><div class="sm mut">${esc(c.desc)}</div></span></label>`).join("")}</div>
  </div>` : `<div class="sm mut" style="margin-top:6px">${esc(t("member.acct_push_cats_unset"))}</div>`;
  const sessOffNudge = P.set && sessModeOf(P) === "off"
    ? `<div class="sess-nudge${ACC.msg?.k === "push" ? " hi" : ""}" role="status">
        <div class="sess-nudge-txt"><b>${esc(t("member.acct_push_nudge_title"))}</b><span class="sm mut">${esc(t("member.acct_push_nudge_desc"))}</span></div>
        <div class="row wrap sess-nudge-acts">
          <button type="button" class="btn pri mini-btn" data-sess="quick-all" data-preset="offwork" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_push_nudge_offwork"))}</button>
          <button type="button" class="btn mini-btn" data-sess="quick-all" data-preset="always" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_push_nudge_always"))}</button>
        </div></div>` : "";
  return dSec(t("member.acct_push_title"), `<div class="row wrap account-push"><span class="account-target">${P.set ? esc(pushTargetText(P)) : esc(t("member.acct_push_unset"))}</span>
    ${edit}${P.set ? b("pushtest", t("member.acct_push_test")) : ""}${rm}</div>${catCard}${P.error ? `<div class="rn-err">${esc(P.error)}</div>` : ""}${accLine("push")}${sessOffNudge}`, helpTip("acc_push"));
}
function recentPushSec(M) {
  const f = {cat: "notify", to: M.name};
  const note = `<span class="sm mut">${esc(t("member.acct_recent_push_note"))}</span>`;
  return dSec(t("member.acct_recent_push_title"), recSlice(f, 5, t("member.acct_recent_push_empty"), {
    hideTo: true,
    hideHost: true,
    moreHref: "#/log?cat=notify",
    moreLabel: t("member.acct_recent_push_more"),
  }), note);
}
const CLI_REPO_RAW = "https://raw.githubusercontent.com/SmallSpider0/labmon-open/main";
function clientInstallCmd(base, os = "unix", opts = {}) {
  const norm = u => String(u || "").trim().replace(/\/+$/, "");
  const b = norm(base);
  const pub = norm(opts?.publicUrl);
  const ca = String(opts?.caFile || "").trim();
  const addPub = pub && (!b || pub.toLowerCase() !== b.toLowerCase());
  if (os === "win") {
    let cmd = `& ([scriptblock]::Create((irm ${CLI_REPO_RAW}/install.ps1).TrimStart([char]0xFEFF))) -Url "${b}"`;
    if (addPub) cmd += ` -PublicUrl "${pub}"`;
    if (ca) cmd += ` -CaFile "${ca}"`;
    return cmd;
  }
  let cmd = `curl -fsSL ${CLI_REPO_RAW}/install.sh | bash -s -- --url "${b}"`;
  if (addPub) cmd += ` --public-url "${pub}"`;
  if (ca) cmd += ` --ca-file "${ca}"`;
  return cmd;
}
// 接入主机 AI 提示词选项定义（#690 U3b、#754、#1542）：按使用习惯分为「自用日常机 / 专用外部机（临时租借 | 固定服务器）」，全站唯一真相源
const AI_HOST_GROUPS = [
  {id: "personal", get label() { return t("onboard.host_group_personal"); }},
  {id: "server", get label() { return t("onboard.host_group_server"); }},
];
const AI_SERVER_TYPES = [
  {id: "server_temp", get label() { return t("onboard.server_type_temp"); }},
  {id: "server_fixed", get label() { return t("onboard.server_type_fixed"); }},
];
const AI_HOST_SCENES = {
  personal: {id: "personal", get desc() { return t("onboard.host_scene_personal_desc"); }},
  server_temp: {id: "server_temp", get desc() { return t("onboard.host_scene_server_temp_desc"); }},
  server_fixed: {id: "server_fixed", get desc() { return t("onboard.host_scene_server_fixed_desc"); }},
};
const _boardBaseUrl = () => typeof location !== "undefined" ? new URL(".", location.href).href : "";
// 向用户提问确认时的跨客户端可点击选择题工具引导（#842）：aiOnboardPrompt 的 setup / project / host 共用唯一短句
const aiQaToolHint = opts => t("onboard.ai_qa_tool_hint", undefined, opts);
Object.defineProperty(globalThis, "AI_QA_TOOL_HINT", {get: () => aiQaToolHint(), configurable: true});

// 复制给 AI 的统一提示词生成函数（#655、#690 U3b、#754、#822、#842、#1184）：全站唯一实现，按 opts.kind 覆盖上手安装（setup）、接入主机（host）、登记新项目（project）、Colab 池主接入（colab）与 Colab 共享池成员使用（colab_member）；
// 绝不附带口令、设置码、令牌或私钥，具体执行细节以 lab-experiments skill 为准
function aiOnboardPrompt(base, entry, opts = {}) {
  const gLang = opts?.lang === "en" || opts?.lang === "zh-CN" ? opts.lang : langResolved();
  const gOpts = {lang: gLang};
  const gt = (k, p) => t("onboard." + k, p, gOpts);
  const qaHint = aiQaToolHint(gOpts);
  const b = String(base || "").trim().replace(/\/+$/, "");
  const lanUrl = String(opts?.lanUrl || "").trim().replace(/\/+$/, "");
  const pubUrl = String(opts?.publicUrl || "").trim().replace(/\/+$/, "");
  const hasDual = !!(lanUrl && pubUrl && lanUrl !== pubUrl);
  const urlPart = hasDual
    ? gt("ai_url_dual", {lanUrl, pubUrl})
    : (b ? gt("ai_url_single", {url: b}) : "");
  const peerLan = lanUrl || String(opts?.peerBase || "").trim().replace(/\/+$/, "");
  const hasCa = opts?.hasCa != null
    ? (!!opts.hasCa && (entry !== "public" || /^https:\/\//i.test(peerLan)))
    : (entry !== "public");
  const caPart = hasCa ? gt("ai_ca_part") : "";
  const caBrowserExtra = (opts?.lanUrl || opts?.publicUrl || opts?.hasCa != null) && hasCa
    ? gt("ai_ca_browser_extra") : "";
  const kind = opts?.kind || "setup";
  const projectScope = gt("ai_project_scope", {rule: onboardText("projectRule", gOpts)});

  if (kind === "colab_drive_setup") {
    const pid = String(opts?.poolId || "").trim() || gt("ai_default_colab_owner");
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? gt("ai_label_part", {label}) : "";
    const poolRoot = String(opts?.poolRoot || "").trim();
    const rootShow = poolRoot || "labmon_pool";
    const driveSetupCmd = poolRoot
      ? `labmon colab drive-setup --pool ${pid} --pool-root ${poolRoot} --json`
      : `labmon colab drive-setup --pool ${pid} --json`;
    const cliReady = opts?.cliReady === true;
    const isSyncOnly = !!opts?.shareReady && !opts?.autoSyncReady;
    const isUpgrade = !!opts?.upgradeRequired;
    const goalKey = isUpgrade ? "ai_ds_goal_upgrade" : isSyncOnly ? "ai_ds_goal_sync" : "ai_ds_goal_default";
    const actKey = isUpgrade ? "ai_ds_act_upgrade" : isSyncOnly ? "ai_ds_act_sync" : "ai_ds_act_default";
    const cliLine = cliReady
      ? gt("ai_ds_step2_ready", {pid})
      : gt("ai_ds_step2_missing", {pid, caPart});
    return [
      gt(goalKey, {pid, labelPart, urlPart}),
      cliLine,
      gt(actKey, {pid, driveSetupCmd, rootShow}),
      gt("ai_ds_step4"),
    ].join("\n");
  }

  if (kind === "colab") {
    const pid = String(opts?.poolId || "").trim() || gt("ai_default_colab_owner");
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? gt("ai_label_part", {label}) : "";
    const poolRoot = String(opts?.poolRoot || "").trim();
    const driveSetupCmd = poolRoot
      ? `labmon colab drive-setup --pool ${pid} --pool-root ${poolRoot} --json`
      : `labmon colab drive-setup --pool ${pid} --json`;
    const cliReady = opts?.cliReady === true;
    const cliLine = cliReady
      ? gt("ai_colab_cli_ready")
      : gt("ai_colab_cli_missing", {caPart});
    return [
      gt("ai_colab_goal", {urlPart, pid, labelPart}),
      cliLine,
      gt("ai_colab_steps", {driveSetupCmd, pid}),
      gt("ai_colab_verify", {pid}),
      gt("ai_colab_sec"),
    ].join("\n");
  }

  if (kind === "colab_member") {
    const pid = String(opts?.poolId || "").trim() || gt("ai_default_colab_host");
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? gt("ai_label_part", {label}) : "";
    const member = String(opts?.member || "").trim() || gt("ai_default_member");
    const poolRoot = String(opts?.poolRoot || "").trim();
    const hasDrive = typeof opts?.hasDrive === "boolean" ? opts.hasDrive : !!poolRoot;
    const rootShow = poolRoot || "labmon_pool";
    const cliReady = opts?.cliReady === true;
    const driveHint = hasDrive || opts?.driveShareReady || opts?.autoSyncReady
      ? gt("ai_cm_drive_on", {rootShow, member})
      : gt("ai_cm_drive_off");
    const cliLine = cliReady
      ? gt("ai_cm_cli_ready")
      : gt("ai_cm_cli_missing", {caPart});
    return [
      gt("ai_cm_goal", {pid, labelPart, urlPart: cliReady ? "" : urlPart}),
      gt("ai_cm_work", {driveHint}),
      cliLine,
      gt("ai_cm_sec"),
    ].join("\n");
  }

  if (kind === "project") {
    return [
      gt("ai_proj_goal", {urlPart}),
      "",
      gt("ai_proj_step1"),
      gt("ai_proj_step2", {projectScope, qaHint}),
      gt("ai_proj_step3"),
      gt("ai_proj_step4"),
    ].join("\n");
  }

  if (kind === "host") {
    const scene = Object.prototype.hasOwnProperty.call(AI_HOST_SCENES, opts?.scene) ? opts.scene : "auto";
    const sceneQuestions = gt("ai_host_q_" + scene);
    return [
      gt("ai_host_goal", {urlPart}),
      "",
      gt("ai_host_step1", {caPart}),
      gt("ai_host_step2", {sceneQuestions, qaHint}),
      gt("ai_host_step3"),
      gt("ai_host_step4"),
    ].join("\n");
  }

  const listSep = gt("guide_list_sep"), semiSep = gt("guide_semi_sep"), childSuf = gt("ai_child_suffix");
  const extraBits = [];
  const pools = Array.isArray(opts?.pools) ? opts.pools.filter(Boolean) : [];
  const hosts = Array.isArray(opts?.hosts) ? opts.hosts.filter(Boolean) : [];
  const rps = Array.isArray(opts?.rootPrefixes) ? opts.rootPrefixes.filter(x => x?.prefix) : [];
  if (pools.length) extraBits.push(gt("ai_setup_extra_pools", {items: pools.join(listSep)}));
  if (hosts.length) extraBits.push(gt("ai_setup_extra_hosts", {items: hosts.join(listSep)}));
  if (rps.length) {
    extraBits.push(gt("ai_setup_extra_rp", {
      items: rps.map(r => gt("ai_setup_rp_item", {label: r.label || r.target, prefix: r.prefix, suffix: r.require_child ? childSuf : "/"})).join(semiSep),
    }));
  }
  const sshHost = opts?.sshHost || null;
  const sshInfo = sshHost ? parseSshTarget(sshHost.ssh, sshHost.port, sshHost.id) : null;
  const sshNote = sshInfo
    ? gt("ai_setup_ssh_note_with_host", {alias: sshInfo.alias})
    : gt("ai_setup_ssh_note_none");
  const scopeNote = extraBits.length ? gt("ai_setup_scope_note", {items: extraBits.join(semiSep)}) : "";
  const steps = [
    gt("ai_setup_step_install", {caPart, caBrowserExtra}),
    gt("ai_setup_step_login"),
  ];
  if (sshInfo) {
    const userClause = sshInfo.user ? gt("ai_setup_ssh_user_clause", {user: sshInfo.user}) : "";
    steps.push(gt("ai_setup_step_ssh", {
      label: sshHost.label || sshHost.id,
      raw: sshInfo.raw,
      port: sshInfo.port,
      alias: sshInfo.alias,
      keyFile: sshInfo.keyFile,
      host: sshInfo.host,
      userClause,
      hostKeySpec: sshInfo.hostKeySpec,
    }));
  }
  steps.push(
    gt("ai_setup_step_project", {scopeNote, projectScope, sshNote, qaHint}),
    gt("ai_setup_step_done"),
  );
  return [
    gt("ai_setup_goal", {urlPart}),
    "",
    ...steps.map((s, i) => `${i + 1}. ${s}`),
  ].join("\n");
}

// 主机硬件摘要（GPU 卡型与显存 / CPU 核数与内存）
function computeHostHwSummary(h) {
  if (!h || typeof h !== "object") return "";
  const info = h.status?.info;
  const gs = Array.isArray(info?.gpus) ? info.gpus : [];
  if (gs.length) {
    const names = gs.map(g => g?.name).filter(Boolean);
    const model = names.length && typeof gpuModelSummary === "function"
      ? gpuModelSummary(names, {singleCount: gs.length > 1})
      : "";
    const memG = Math.round(Math.max(...gs.map(g => Number(g?.total || 0))) / 1024);
    return model ? `${model}${memG > 0 ? `（${memG}G）` : ""}` : `${t("member.acct_hw_gpus", {n: gs.length})}${memG > 0 ? `（${memG}G）` : ""}`;
  }
  const posNum = (...vs) => {
    for (const v of vs) {
      const n = Number(v);
      if (Number.isFinite(n) && n > 0) return n;
    }
    return 0;
  };
  const cpus = posNum(info?.cpu_quota, info?.nproc, info?.cpus, h.cpu_quota, h.cpus);
  const ramG = posNum(info?.mem?.limit, info?.mem_total, h.mem_quota_gb, h.ram_gb);
  const bits = [];
  if (cpus > 0) {
    const cpuTxt = Number.isInteger(cpus) ? String(cpus) : String(Math.round(cpus * 10) / 10);
    bits.push(t("member.acct_hw_cpus", {n: cpuTxt}));
  }
  if (ramG > 0) bits.push(t("member.acct_hw_ram", {n: Math.round(ramG)}));
  return bits.join(" · ");
}

// 统一 AI 提示词展示外壳（#690 U3b、#754）：接入主机抽屉、首页引导、新建项目抽屉与「我的 → 账号与安装」共用
function aiPromptBox({prompt, copyLabel = "", previewLabel = "",
  desc = "", scenes = null, activeScene = "", sceneAttr = "", sceneLabel = "",
  subScenes = null, activeSubScene = "", subSceneAttr = "", subSceneLabel = "",
  previewOpen = true, extraActs = "", footHtml = "", showCopy = true, showNever = true} = {}) {
  const cLbl = copyLabel || t("onboard.ai_box_default_copy");
  const sLbl = sceneLabel || t("onboard.ai_box_default_scene_label");
  const subLbl = subSceneLabel || t("onboard.ai_box_default_sub_label");
  const preLbl = previewLabel || t(showNever ? "onboard.ai_box_preview_key" : "onboard.ai_box_preview_tok");
  const sceneHtml = Array.isArray(scenes) && scenes.length
    ? `<div class="seg form-seg ai-scenes" role="radiogroup" aria-label="${esc(sLbl)}">${scenes.map(s =>
        `<button type="button" role="radio" aria-checked="${s.id === activeScene}" class="${s.id === activeScene ? "on" : ""}" ${sceneAttr}="${esc(s.id)}">${esc(s.label)}</button>`
      ).join("")}</div>` : "";
  const subSceneHtml = Array.isArray(subScenes) && subScenes.length
    ? `<div class="ai-subwrap">${subSceneLabel ? `<span class="ai-sublbl">${esc(subSceneLabel)}</span>` : ""}<div class="seg form-seg ai-subscenes" role="radiogroup" aria-label="${esc(subLbl)}">${subScenes.map(s =>
        `<button type="button" role="radio" aria-checked="${s.id === activeSubScene}" class="${s.id === activeSubScene ? "on" : ""}" ${subSceneAttr}="${esc(s.id)}">${esc(s.label)}</button>`
      ).join("")}</div></div>` : "";
  const preHtml = previewOpen
    ? `<pre class="account-ai-pre">${esc(prompt)}</pre>`
    : `<details class="dfold account-ai-preview"><summary class="sm mut">${esc(preLbl)}</summary><pre class="account-ai-pre">${esc(prompt)}</pre></details>`;
  const actsHtml = (showCopy || extraActs)
    ? `<div class="row wrap ai-acts">${showCopy ? `<button type="button" class="btn pri mini-btn" data-copy="${esc(prompt)}">${esc(cLbl)}</button>` : ""}${extraActs}</div>` : "";
  return `<div class="ai-box">${sceneHtml}${subSceneHtml}${desc ? `<p class="sm mut ai-desc">${esc(desc)}</p>` : ""}${actsHtml}${preHtml}${showNever ? `<p class="sm mut ai-never">${esc(ONBOARD.never)}</p>` : ""}${footHtml}</div>`;
}
function clientSec(M) {
  const norm = u => String(u || "").trim().replace(/\/+$/, "");
  const base = _boardBaseUrl();
  const urls = guideBoardUrls(null, {me: M});
  const primaryUrl = urls.primary;
  const publicUrl = urls.dual ? urls.pubUrl : "";
  const os = ACC.cliOs || (typeof navigator !== "undefined" && /Windows/i.test(navigator.userAgent || "") ? "win" : "unix");
  const showCa = (M.entry !== "public" && M.has_ca !== false) ||
    (M.entry === "public" && /^https:\/\//i.test(urls.lanUrl) && M.has_ca === true);
  const defaultCa = showCa ? (os === "win" ? "~\\Downloads\\labmon-ca.crt" : "~/Downloads/labmon-ca.crt") : "";
  const cmd = clientInstallCmd(primaryUrl, os, {publicUrl, caFile: defaultCa});
  const offlineUrl = `api/client/install.sh?base=${encodeURIComponent(base)}`;
  const prefSsh = mySshHosts(M).preferred;
  const prompt = aiOnboardPrompt(urls.primary, M.entry, {hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl, sshHost: prefSsh});
  const sshInfo = prefSsh ? parseSshTarget(prefSsh.ssh, prefSsh.port, prefSsh.id) : null;
  const manualSshText = prefSsh ? manualSshSetupText(prefSsh, os) : "";
  const manualSshFold = manualSshText
    ? `<details class="dfold account-ai-preview">
        <summary class="sm mut">${esc(t("member.acct_ssh_manual_sum"))}</summary>
        <div class="cli-extra">
          <div class="row wrap" style="justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px">
            <span class="sm mut">${esc(t("member.acct_ssh_target"))}<b>${esc(prefSsh.label)}</b>（<code>${esc(sshInfo.raw)}:${sshInfo.port}</code>${esc(t("member.acct_ssh_alias_lbl"))}<code>${esc(sshInfo.alias)}</code>）</span>
            <button type="button" class="btn mini-btn" data-copy="${esc(manualSshText)}">${esc(t("member.acct_ssh_copy_cmd"))}</button>
          </div>
          <pre class="account-ai-pre">${esc(manualSshText)}</pre>
        </div>
      </details>`
    : "";
  const osSeg = `<div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_cli_os_aria"))}">
    <button type="button" role="radio" aria-checked="${os === "unix"}" class="${os === "unix" ? "on" : ""}" data-acc="cli-os" data-os="unix">macOS / Linux</button>
    <button type="button" role="radio" aria-checked="${os === "win"}" class="${os === "win" ? "on" : ""}" data-acc="cli-os" data-os="win">Windows</button>
  </div>`;
  const caBlock = showCa ? `<div class="row wrap" style="gap:8px;align-items:center">
      <a class="btn mini-btn" href="api/client/ca.crt" download="labmon-ca.crt">${esc(t("member.acct_ca_dl"))}</a>
      <span class="sm mut">${t("member.acct_ca_note", {cert: "<code>labmon-ca.crt</code>", path: `<code>${esc(defaultCa)}</code>`, flag: `<code>${os === "win" ? "-CaFile" : "--ca-file"}</code>`})}</span>
    </div>` : "";
  const pNorm = norm(primaryUrl), pubNorm = norm(publicUrl);
  const addPub = pubNorm && (!pNorm || pubNorm.toLowerCase() !== pNorm.toLowerCase());
  const winLocalCmd = `powershell -ExecutionPolicy Bypass -File .\\install.ps1 -Url "${pNorm}"${addPub ? ` -PublicUrl "${pubNorm}"` : ""}${defaultCa ? ` -CaFile "${defaultCa}"` : ""}`;
  const offlineBlock = os === "win"
    ? `<div class="sm mut">${t("member.acct_offline_win", {script: "<code>install.ps1</code>", cmd: `<code>${esc(winLocalCmd)}</code>`, flag: `<code>${esc(t("member.acct_offline_repo_arg"))}</code>`})}</div>`
    : `<div class="row wrap" style="gap:8px;align-items:center">
        <a class="btn mini-btn" href="${esc(offlineUrl)}" download="labmon-install.sh">${esc(t("member.acct_offline_dl"))}</a>
        <span class="sm mut">${t("member.acct_offline_note", {cmd: "<code>sh ~/Downloads/labmon-install.sh</code>"})}</span>
      </div>`;
  const body = `<div class="account-install">
    <div class="cli-block">
      <div class="cli-hd"><b>${esc(t("member.acct_cli_ai_hd"))}</b><span class="sm mut">${esc(t(prefSsh ? "member.acct_cli_ai_sub_ssh" : "member.acct_cli_ai_sub_nossh"))}</span></div>
      ${aiPromptBox({prompt, copyLabel: t("member.acct_cli_ai_copy"), previewLabel: t(prefSsh ? "member.acct_cli_ai_prev_ssh" : "member.acct_cli_ai_prev_nossh"), previewOpen: false, showNever: !!prefSsh})}
    </div>
    <div class="cli-block">
      <div class="cli-hd"><b>${esc(t("member.acct_cli_manual_hd"))}</b>${osSeg}</div>
      ${caBlock}
      <div class="account-command"><code tabindex="0" aria-label="${esc(t("member.acct_cli_cmd_aria"))}">${esc(cmd)}</code><button type="button" class="btn mini-btn" data-copy="${esc(cmd)}">${esc(t("member.acct_cli_copy_cmd"))}</button></div>
      <p class="sm mut">${t("member.acct_cli_after", {login: "<code>labmon login</code>", sync: "<code>labmon skill sync</code>", update: "<code>labmon update</code>"})}</p>
      <details class="dfold account-ai-preview">
        <summary class="sm mut">${esc(t("member.acct_cli_offline_sum"))}</summary>
        <div class="cli-extra">
          ${offlineBlock}
        </div>
      </details>
      ${manualSshFold}
    </div>
  </div>`;
  return dSec(t("member.acct_cli_sec_title"), body,
    `${helpTip("acc_cli")}${M.commit ? `<span class="sm mut" ${tip(t("member.acct_cli_ver_tip_board", {ver: M.commit.slice(0, 7)}))}>${esc(t("member.acct_cli_tool_lbl"))}</span>` : ""}`);
}
// Colab 额度有无同步判定与 90 天 FIFO 批次渲染（#700/#1173，供 #/colab 与 /api/me 同步共用）
const colabHasData = c => !!(c && (c.balance != null || c.rate != null || (c.active != null && c.active > 0) || c.updated != null || c.expire_at || c.subscription || (c.drive && (c.drive.total_gb != null || c.drive.used_gb != null || c.drive.trash_gb != null || c.drive.free_gb != null))));
function colabLotsHtml(C, now) {
  const lots = Array.isArray(C.lots) ? C.lots : [];
  if (!lots.length || (!C.showSingle && !C.subscription && lots.length <= 1)) return "";
  const items = lots.map(x => {
    const src = x.sub && x.grant_date ? esc(t("member.acct_lot_grant", {date: x.grant_date})) : esc(t(x.pre ? "member.acct_lot_pre" : "member.acct_lot_batch"));
    let expTxt = `<span class="mut">${esc(t("member.acct_lot_no_exp"))}</span>`;
    if (x.exp_date) {
      const days = x.exp != null ? Math.floor((x.exp - now) / 86400) : null;
      const cls = days != null && days <= 0 ? "color:var(--bad);font-weight:600" : (days != null && days <= 3 ? "color:var(--warn);font-weight:600" : "");
      const left = days == null ? "" : (days < 0 ? t("member.acct_lot_expired", {days: -days}) : (days === 0 ? t("member.acct_lot_today") : t("member.acct_lot_left", {days})));
      expTxt = `<span${cls ? ` style="${cls}"` : ""}>${esc(t("member.acct_lot_exp_lbl", {date: x.exp_date, left}))}</span>`;
    }
    return `<span class="colab-lot-item"><span class="mut">${src}</span> · <b>${esc(String(x.cu))} CU</b> · ${expTxt}</span>`;
  }).join("");
  return `<div class="colab-lots sm"><span class="colab-lots-lbl mut">${esc(t("member.acct_lot_fifo"))}</span><div class="colab-lots-list">${items}</div></div>`;
}
const accountList = xs => xs?.length ? xs.map(esc).join(t("member.acct_sep_enum")) : esc(t("member.acct_none"));
const poolEntryHtml = pid => {
  const s = String(pid || "");
  const p = (D.pool?.pools || []).find(x => (x.host_id || (x.id === "pool" ? "pool" : `pool:${x.id}`)) === s || x.id === s);
  const entry = p?.host_id || (s === "pool" || s.startsWith("pool:") ? s : `pool:${s}`);
  return p?.label && p.label !== entry ? `${esc(p.label)}（<code>${esc(entry)}</code>）` : `<code>${esc(entry)}</code>`;
};
const meTabsList = () => [["overview", t("member.acct_tab_overview")], ["push", t("member.acct_tab_push")], ["security", t("member.acct_tab_security")]];
function meTabs(tab) {
  return `<nav class="ftabs" aria-label="${esc(t("member.acct_tabs_aria"))}">${meTabsList().map(([k, label]) =>
    `<a class="ftab${tab === k ? " on" : ""}" href="#/me${k === "overview" ? "" : "/" + k}"${tab === k ? ' aria-current="page"' : ""}>${esc(label)}</a>`).join("")}</nav>`;
}
function accountFormSubPop(k, name, label, fields) {
  return {
    open: popIs("acc-" + k, name),
    keep: true,
    body: () => `<form class="aform acc-pop-form" data-accf="${k}" method="post" autocomplete="on">
    ${fields}${accLine("pop")}<div class="pop-b"><button class="btn pri" type="submit" ${ACC.busy ? "disabled" : ""}>${label}</button>${popXBtn()}</div></form>`,
    go: null,
  };
}
function accountFormPop(k, name, label, fields) {
  const sp = accountFormSubPop(k, name, label, fields), open = sp.open, act = "open-" + k;
  const btn = `<button class="btn" id="${act}" data-acc="${act}" aria-haspopup="dialog" aria-expanded="${open}">${label}</button>`;
  return popConfirm(btn, open, open ? sp.body() : "", null, true);
}
function avatarRemoveSubPop(M) {
  return {
    open: popIs("acc-avrm", M.name),
    keep: false,
    body: () => `<b>${esc(t("member.acct_av_rm_title"))}</b><div class="rn-note">${esc(t("member.acct_av_rm_note"))}</div>${accLine("pop")}`,
    go: () => `<button type="button" class="btn pri dz" data-acc="av-rmgo" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_av_rm_go"))}</button>`,
  };
}
// 「我的账号」页头那句能做什么（#15）：浏览器登录的按角色说人话；令牌打开的按令牌的作用域说它能做的事（scope_info 的说明），不列作用域名
function meCan(M, info) {
  const fleet = t("member.acct_can_fleet");
  if (M.account) return M.admin ? (M.ops ? t("member.acct_can_admin_ops") : t("member.acct_can_admin_noops", {note: opsNoteText()}))
    : M.write ? t("member.acct_can_write", {fleet})
    : t("member.acct_can_read", {fleet});
  const ss = Object.keys(info).length ? Object.keys(info).filter(s => M.scopes.includes(s)) : M.scopes;
  return t("member.acct_can_token", {items: ss.map(s => scopeDisplayHelp(s, info[s]?.[1] || "") || scopeDisplayName(s, info[s]?.[0] || s)).join(t("member.acct_sep_semi"))});
}

/* ---------- 外部主机右侧抽屉（#/ext/new、#/ext/<id>、#/ext/share/<id>）：
   公共固定机与私有机统一带头像成员芯片选人 UI、撤回共享轻量确认框、出站 Agent 与零私钥 SSH ---------- */
const EXT_CANDS = {list: null, at: 0, load: false, err: null};
function extCandsList() {
  if (Array.isArray(EXT_CANDS.list)) return EXT_CANDS.list;
  if (Array.isArray(D.share_candidates)) return D.share_candidates;
  return null;
}
async function extCandsNeed(force = false) {
  if (!LIVE || !ME || EXT_CANDS.load) return;
  const now = Date.now();
  if (!force && EXT_CANDS.err) return;
  if (!force && EXT_CANDS.at && now - EXT_CANDS.at < 30000 && Array.isArray(EXT_CANDS.list)) return;
  EXT_CANDS.load = true;
  EXT_CANDS.at = now;
  EXT_CANDS.err = null;
  try {
    const r = await api("api/hosts/external/candidates", {cache: "no-store"}, {retry: true});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    EXT_CANDS.list = Array.isArray(j.candidates) ? j.candidates : [];
    EXT_CANDS.at = Date.now();
    EXT_CANDS.err = null;
  } catch (e) {
    EXT_CANDS.err = e.message || String(e);
    EXT_CANDS.at = Date.now();
  }
  EXT_CANDS.load = false;
  if (EXT || (typeof CED !== "undefined" && CED)) render(false);
}
function userPickerFiltered(list, {exclude = "", excludeList = null, query = "", selected = []} = {}) {
  const exSet = new Set();
  const exLow = String(exclude || "").trim().toLowerCase();
  if (exLow) exSet.add(exLow);
  for (const x of Array.isArray(excludeList) ? excludeList : []) {
    const low = String(x || "").trim().toLowerCase();
    if (low) exSet.add(low);
  }
  const q = String(query || "").trim().toLowerCase();
  const base = [];
  const seen = new Set();
  for (const u of list || []) {
    if (!u?.name) continue;
    const low = String(u.name).toLowerCase();
    if (exSet.has(low)) continue;
    if (seen.has(low)) continue;
    seen.add(low);
    base.push({name: String(u.name), person: u.person ? String(u.person) : null, avatar_v: u.avatar_v || null});
  }
  // 保留已选但尚未出现在候选列表中的历史项（防止失真）
  for (const s of Array.isArray(selected) ? selected : (selected ? [selected] : [])) {
    const nm = String(s || "").trim(), low = nm.toLowerCase();
    if (!nm || exSet.has(low) || seen.has(low)) continue;
    seen.add(low);
    base.push({name: nm, person: null, avatar_v: null, missing: true});
  }
  if (!q) return base;
  return base.filter(u => u.name.toLowerCase().includes(q) || (u.person && u.person.toLowerCase().includes(q)));
}
function userPickerChipsHtml({key, mode = "multi", selected, exclude = "", excludeList = null, lockedBadges = null, query = "", disabled = false, emptyText = ""} = {}) {
  const list = extCandsList();
  if (list === null) {
    if (EXT_CANDS.err) {
      return `<div class="rn-err">${esc(t("member.acct_upick_err", {err: EXT_CANDS.err}))} <button type="button" class="lnk" data-upick-act="reload">${esc(t("member.acct_retry"))}</button></div>`;
    }
    return `<div class="upick-empty">${esc(t(EXT_CANDS.load ? "member.acct_upick_loading" : "member.acct_upick_no_data"))}</div>`;
  }
  const selArr = Array.isArray(selected) ? selected : (selected ? [selected] : []);
  const selLow = new Set(selArr.map(x => String(x || "").toLowerCase()));
  const items = userPickerFiltered(list, {exclude, excludeList, query, selected: selArr});
  if (!items.length) return `<div class="upick-empty">${esc(emptyText || t("member.acct_upick_empty"))}</div>`;
  const ready = extCandsReady();
  return items.map(u => {
    const low = u.name.toLowerCase();
    const lockedLbl = lockedBadges && Object.prototype.hasOwnProperty.call(lockedBadges, low) ? lockedBadges[low] : "";
    const on = !lockedLbl && selLow.has(low);
    const dis = disabled || !!lockedLbl;
    const gone = ready && u.missing ? `<span class="badge b-warn tag-sm">${esc(t("member.acct_upick_missing"))}</span>` : "";
    return `<button type="button" class="upick-chip${on ? " on" : ""}${lockedLbl ? " is-locked" : ""}" role="${mode === "single" ? "radio" : "checkbox"}" aria-checked="${on}" data-upick="${esc(key)}" data-upick-mode="${mode}" data-u="${esc(u.name)}" ${dis ? "disabled" : ""}>
      ${accAv(u.name, " xs", u.avatar_v)}
      <span class="upick-name">${esc(u.name)}</span>
      ${u.person && u.person !== u.name ? `<span class="upick-sub">${esc(u.person)}</span>` : ""}${gone}
      ${lockedLbl ? `<span class="badge b-mute tag-sm">${esc(lockedLbl)}</span>` : (on ? `<span class="upick-ck" aria-hidden="true">✓</span>` : "")}
    </button>`;
  }).join("");
}
function renderUserPicker({key, mode = "multi", selected, exclude = "", excludeList = null, lockedBadges = null, query = "", disabled = false, emptyText = ""} = {}) {
  const selArr = Array.isArray(selected) ? selected : (selected ? [selected] : []);
  const cnt = selArr.length;
  const barTools = mode === "multi"
    ? `<span class="sm mut upick-cnt" data-upick-cnt="${esc(key)}">${esc(t("member.acct_upick_cnt", {n: cnt}))}</span>
       <button type="button" class="btn mini-btn" data-upick-act="all" data-upick-key="${esc(key)}" ${disabled ? "disabled" : ""}>${esc(t("member.acct_upick_all"))}</button>
       <button type="button" class="btn mini-btn" data-upick-act="clear" data-upick-key="${esc(key)}" ${disabled || !cnt ? "disabled" : ""}>${esc(t("member.acct_clear"))}</button>`
    : `<span class="sm mut upick-cnt" data-upick-cnt="${esc(key)}">${esc(selArr[0] ? t("member.acct_upick_sel", {name: selArr[0]}) : t("member.acct_upick_unsel"))}</span>`;
  return `<div class="upick" data-upick-box="${esc(key)}" data-upick-mode="${mode}" data-upick-ex="${esc(exclude || "")}">
    <div class="upick-bar">
      <input class="ain upick-q" type="search" data-upick-q="${esc(key)}" value="${esc(query || "")}" placeholder="${esc(t("member.acct_upick_ph"))}" autocomplete="off" ${disabled ? "disabled" : ""}>
      ${barTools}
    </div>
    <div class="upick-grid" role="${mode === "single" ? "radiogroup" : "group"}" aria-label="${esc(t(mode === "single" ? "member.acct_upick_owner_aria" : "member.acct_upick_mem_aria"))}">${userPickerChipsHtml({key, mode, selected: selArr, exclude, excludeList, lockedBadges, query, disabled, emptyText})}</div>
  </div>`;
}
function userPickerSearch(el) {
  const key = el.dataset.upickQ || "";
  const box = el.closest?.(".upick");
  const grid = box?.querySelector?.(".upick-grid");
  if (!grid) return;
  if (key === "colab_members" && typeof CED !== "undefined" && CED) {
    CED.pickQ = el.value;
    const owner = CED.owner || CED.pid.replace(/^colab:/, "");
    const locked = typeof colabInviteLockedBadges === "function" ? colabInviteLockedBadges(CED) : null;
    grid.innerHTML = userPickerChipsHtml({
      key: "colab_members",
      mode: "multi",
      selected: CED.inviteDraft || [],
      exclude: owner,
      excludeList: CED.activeMembers || [],
      lockedBadges: locked,
      query: el.value,
      disabled: !LIVE || CED.busy,
      emptyText: t("member.acct_upick_colab_empty"),
    });
    return;
  }
  if (!EXT) return;
  EXT.pickQ[key] = el.value;
  const f = EXT.form;
  const dis = EXT.busy || EXT.loading;
  if (key === "owner") {
    grid.innerHTML = userPickerChipsHtml({key: "owner", mode: "single", selected: f.owner, query: el.value, disabled: dis});
  } else if (key === "users") {
    const ex = f.host_mode === "personal" ? (f.owner || ME?.name || "") : "";
    grid.innerHTML = userPickerChipsHtml({key: "users", mode: "multi", selected: f.users, exclude: ex, query: el.value, disabled: dis});
  }
}
function userPickerToggle(key, u, mode) {
  if (key === "colab_members" && typeof colabEditUserPick === "function") return colabEditUserPick("toggle", u);
  if (!EXT || EXT.busy || EXT.loading) return;
  const f = EXT.form;
  EXT.revokeConfirm = null;
  const low = String(u || "").toLowerCase();
  if (key === "owner" && mode === "single") {
    f.owner = u;
    f.host_mode = "personal";
    f.users = (f.users || []).filter(x => String(x).toLowerCase() !== low);
    return render(false);
  }
  if (key === "users") {
    const wasShared = extIsShared(f);
    const cur = Array.isArray(f.users) ? [...f.users] : [];
    const idx = cur.findIndex(x => String(x).toLowerCase() === low);
    if (idx >= 0) cur.splice(idx, 1);
    else cur.push(u);
    f.users = cur;
    if (ME?.admin && !wasShared && extIsShared(f) && f.allow_outside_root) f.allow_outside_root = false;
    return render(false);
  }
}
function userPickerAct(act, key) {
  if (act === "reload") { extCandsNeed(true); return; }
  if (key === "colab_members" && typeof colabEditUserPick === "function") return colabEditUserPick(act, "");
  if (!EXT || EXT.busy || EXT.loading) return;
  const f = EXT.form;
  EXT.revokeConfirm = null;
  if (key === "users") {
    if (act === "clear") {
      f.users = [];
      return render(false);
    }
    if (act === "all") {
      const wasShared = extIsShared(f);
      const ex = f.host_mode === "personal" ? (f.owner || ME?.name || "") : "";
      const list = userPickerFiltered(extCandsList() || [], {exclude: ex, query: EXT.pickQ.users || "", selected: f.users});
      const cur = Array.isArray(f.users) ? [...f.users] : [];
      const seen = new Set(cur.map(x => String(x).toLowerCase()));
      for (const item of list) {
        const low = item.name.toLowerCase();
        if (!seen.has(low)) { cur.push(item.name); seen.add(low); }
      }
      f.users = cur;
      if (ME?.admin && !wasShared && extIsShared(f) && f.allow_outside_root) f.allow_outside_root = false;
      return render(false);
    }
  }
}

let EXT = null;   // {id, mode, isNew, origNew, visit, loading, busy, testing, form, origShared, origAllMembers, userActivity, revokeConfirm, pickQ, key, agentTok, agentInfo, agentGuide, agentRT, test, msg, err, forceDel, advOpen}
function extLeave() { if (POP?.k === "ext-del") popClose(); EXT = null; }
function extSharedFromHost(h) {
  const raw = Array.isArray(h?.users) ? h.users.map(x => String(x).trim()).filter(Boolean) : [];
  const ownerLow = String(h?.owner || "").trim().toLowerCase();
  const out = [], seen = new Set();
  for (const u of raw) {
    if (u === "*") continue;
    const low = u.toLowerCase();
    if (ownerLow && low === ownerLow) continue;
    if (!seen.has(low)) { out.push(u); seen.add(low); }
  }
  return out;
}
function extPoolById(pid) {
  if (!pid) return null;
  return (D.pool?.pools || []).find(p => p && p.id === pid) || null;
}
// 判断公共固定机的 member_weights 是否代表完整锚定池权重（未受指定成员名单裁剪，与后端 config.host_member_weights 一致）
function extHostHasFullPoolWeights(h) {
  if (!h) return false;
  if (h.all_users) return true;
  if (!Array.isArray(h.users)) return false;
  const us = h.users.map(u => String(u || "").trim()).filter(Boolean);
  return !us.length || us.includes("*");
}
// 按受限主机授权名单 + 管理员过滤池权重（与后端 config.weight_users 一致）
function extFilterHostWeights(mw, users) {
  const norm = extNormWeights(mw);
  const us = Array.isArray(users) ? users.map(u => String(u || "").trim().toLowerCase()).filter(Boolean) : [];
  if (!us.length || us.includes("*")) return norm;
  const allowed = new Set(us);
  for (const a of extAccountsSplit().admins) allowed.add(a.name.toLowerCase());
  const out = {};
  for (const [k, v] of Object.entries(norm)) if (allowed.has(k)) out[k] = v;
  return out;
}
function extSyncPoolWeights(wp, weights) {
  const norm = extNormWeights(weights);
  const wpObj = extPoolById(wp);
  if (wpObj) wpObj.member_weights = {...norm};
  const isEmpty = !Object.keys(norm).length;
  for (const dh of D.hosts || []) {
    if (!dh || dh.weight_pool !== wp) continue;
    if (extHostHasFullPoolWeights(dh) || isEmpty) dh.member_weights = {...norm};
    else if (Array.isArray(dh.users)) dh.member_weights = extFilterHostWeights(norm, dh.users);
  }
}
function extNormWeights(raw) {
  const out = {};
  if (!raw || typeof raw !== "object") return out;
  for (const [k, v] of Object.entries(raw)) {
    const n = Number(v);
    if (k && Number.isFinite(n) && n > 0 && n <= 1000 && Math.abs(n - 1) >= 1e-9) out[String(k).toLowerCase()] = +(n.toFixed(3));
  }
  return out;
}
// 快照 D.accounts（带角色）与实时候选合并：快照滞后时不遮蔽新开通的账号；ready 仅在候选正常加载后为真，用于判定查无此人
function extCandsReady() { return extCandsList() !== null && !EXT_CANDS.err; }
function extAccountsSplit() {
  const cands = extCandsList() || [];
  const candByLow = new Map(cands.map(c => [String(c.name || "").toLowerCase(), c]));
  const meLow = ME?.admin ? String(ME.name || "").toLowerCase() : "";
  const users = [], admins = [], seen = new Set();
  const put = (a, isA) => {
    const nm = String(a?.name || "").trim(), low = nm.toLowerCase();
    if (!nm || seen.has(low)) return;
    seen.add(low);
    const c = candByLow.get(low);
    const item = {name: nm, person: a.person || c?.person || null, avatar_v: c?.avatar_v || null, role: isA ? "admin" : "user"};
    (isA ? admins : users).push(item);
  };
  for (const a of Array.isArray(D.accounts) ? D.accounts : []) put(a, a?.role === "admin");
  for (const c of cands) put(c, !!meLow && String(c?.name || "").trim().toLowerCase() === meLow);
  return {users, admins, ready: extCandsReady()};
}
function extMemberModel(f) {
  const {users, admins, ready} = extAccountsSplit();
  return memberModel({users, admins, members: f.users || [], allMembers: !!f.allMembers, weights: f.weights || {}, weightAdmins: f.weightAdmins, ready});
}
function extWeightSet(user, w) {
  if (!EXT?.team || EXT.form.weight_pool) return;
  const low = String(user || "").toLowerCase(), n = +(Number(w).toFixed(3));
  if (!low || !Number.isFinite(n) || n <= 0 || n > 1000) return;
  if (Math.abs(n - 1) < 1e-9) delete EXT.form.weights[low];
  else EXT.form.weights[low] = n;
  EXT.formTouched = true;
  EXT.err = null;
  render(false);
}
function extWCancel() {
  if (!EXT?.form?.editW) return;
  EXT.form.editW = null;
  render(false);
}
function extWCommit(user, raw) {
  if (!EXT?.form?.editW || EXT.form.editW.user !== user) return;
  EXT.form.editW = null;
  const s = String(raw ?? "").trim().replace(/^[×xX]\s*/, "");
  if (!s) return render(false);
  const v = Number(s);
  if (!Number.isFinite(v) || v <= 0 || v > 1000) {
    EXT.err = t("member.acct_ext_w_err");
    return render(false);
  }
  extWeightSet(user, v);
}
function extDefaultForm(h = null) {
  const isAdm = !!ME?.admin;
  const owner = h ? (h.owner || "") : (isAdm ? "" : (ME?.name || ""));
  const host_mode = owner ? "personal" : "public";
  const rawU = Array.isArray(h?.users) ? h.users.map(x => String(x).trim()).filter(Boolean) : [];
  const allMembers = host_mode === "public" && (!!h?.all_users || rawU.includes("*"));
  return {
    id: h?.id || "", label: h?.label || "", transport: h?.transport || "ssh",
    ssh: h?.ssh || "", port: h?.port != null ? String(h.port) : "22",
    platform_kind: h?.platform_kind || "other", ssh_key: h?.ssh_key_mode || (isAdm && h && !h.ssh ? "system" : "managed"),
    host_mode, owner, allMembers, users: allMembers ? [] : extSharedFromHost(h),
    lease_until: h?.lease_until || "", data_root: h?.data_root || "~/.local/share/labmon/work",
    python: h?.python || "python3",
    disk_warn_gb: h?.disk_warn_gb != null ? String(h.disk_warn_gb) : "20",
    disk_stop_gb: h?.disk_stop_gb != null ? String(h.disk_stop_gb) : "10",
    disk_quota_gb: h?.disk_quota_gb != null ? String(h.disk_quota_gb) : "",
    cpu_quota: h?.cpu_quota != null ? String(h.cpu_quota) : "",
    mem_quota_gb: h?.mem_quota_gb != null ? String(h.mem_quota_gb) : "",
    vram_quota_gb: h?.vram_quota_gb != null ? String(h.vram_quota_gb) : "",
    mps_vram_gb: h?.mps_vram_gb != null ? String(h.mps_vram_gb) : "",
    quiet_offline: !!h?.quiet_offline,
    allow_shared_gpu: !!h?.allow_shared_gpu,
    allow_outside_root: !!h?.allow_outside_root,
  };
}
async function extLoad(id) {
  const st = EXT, visit = st.visit;
  st.loading = true; st.err = null;
  try {
    const r = await api("api/hosts", {cache: "no-store"}, {retry: true}), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (EXT !== st || st.visit !== visit) return;
    if (st.team) {
      st.choices = (j.hosts || []).filter(h => canShareHost(h) && (id ? h.id === id && h.users?.length : !h.users?.length));
      if (st.choices.length) selectSharedHost(st, st.choices[0]);
      else if (id) st.err = t("member.acct_ext_gone");
      st.loading = false;
      return render(false);
    }
    const h = (j.hosts || []).find(x => x.id === id);
    if (!h) { st.err = t("member.acct_ext_not_found", {id}); st.loading = false; return render(false); }
    st.form = extDefaultForm(h);
    st.origShared = [...st.form.users];
    st.origAllMembers = !!st.form.allMembers;
    st.userActivity = h.user_activity || {};
    st.revokeConfirm = null;
    st.fp = h.ssh_key_fp || null;
    st.agentRT = h.agent || null;
    if (h.transport === "agent") {
      const tr = await postJSON(`api/hosts/external/${encodeURIComponent(id)}/token`, {rotate: false});
      const tj = await tr.json().catch(() => ({}));
      if (EXT === st && st.visit === visit && tr.ok) {
        st.agentInfo = tj.token_info || null;
        st.agentGuide = tj.agent_guide || null;
        if (tj.agent) st.agentRT = tj.agent;
        if (tj.agent_token) st.agentTok = tj.agent_token;
      }
    } else if (h.ssh && h.ssh_key_mode === "managed") {
      const kr = await postJSON(`api/hosts/external/${encodeURIComponent(id)}/key`, {rotate: false});
      const kj = await kr.json().catch(() => ({}));
      if (EXT === st && st.visit === visit && kr.ok) st.key = {pubkey: kj.pubkey, fingerprint: kj.fingerprint, auth_cmd: kj.auth_cmd};
    }
  } catch (e) { if (EXT === st && st.visit === visit) st.err = e.message || String(e); }
  if (EXT === st && st.visit === visit) { st.loading = false; render(false); }
}
function extIsShared(f) {
  if (f?.host_mode === "public" || !(f?.owner || "").trim()) return true;
  const owner = (f.owner || "").trim().toLowerCase();
  return (f.users || []).some(u => String(u).trim().toLowerCase() !== owner);
}
function extSyncManualDefaults(st) {
  if (!st?.isNew || st.formTouched) return;
  const f = st.form;
  if (st.aiGroup === "server") {
    f.transport = "ssh";
    f.platform_kind = st.aiServerType === "server_fixed" ? "none" : "other";
  } else {
    f.transport = "agent";
    f.platform_kind = "none";
  }
}
function extApplyAnchorPool(f, pid, local = {}) {
  const wpObj = extPoolById(pid);
  f.weight_pool = wpObj ? wpObj.id : "";
  f.weights = extNormWeights(wpObj?.member_weights ?? local);
  const admSet = new Set(extAccountsSplit().admins.map(a => a.name.toLowerCase()));
  f.weightAdmins = new Set(Object.keys(f.weights).filter(k => admSet.has(k)));
  f.editW = null;
}
function extSegAct(k, val) {
  if (!EXT || EXT.busy || EXT.loading) return;
  if (k === "ai_group") {
    EXT.aiGroup = val === "server" ? "server" : "personal";
    extSyncManualDefaults(EXT);
    return render(false);
  }
  if (k === "ai_server_type") {
    EXT.aiServerType = val === "server_fixed" ? "server_fixed" : "server_temp";
    extSyncManualDefaults(EXT);
    return render(false);
  }
  const f = EXT.form;
  EXT.formTouched = true;
  EXT.revokeConfirm = null;
  if (k === "host_mode" && ME?.admin) {
    const wasPublic = f.host_mode === "public";
    f.host_mode = val === "personal" ? "personal" : "public";
    if (f.host_mode === "public") {
      f.owner = "";
      if (!wasPublic) f.users = [];
      if (!wasPublic && f.allow_outside_root) f.allow_outside_root = false;
    } else {
      f.owner = f.owner || ME.name || "";
      f.allMembers = false;
      const oLow = f.owner.toLowerCase();
      f.users = (f.users || []).filter(u => String(u).toLowerCase() !== oLow);
    }
    return render(false);
  }
  if (k === "user_scope" && EXT.team) {
    f.allMembers = val === "all";
    return render(false);
  }
  if (k === "weight_mode" && EXT.team) {
    if (val === "pool") {
      const firstPool = EXT.defaultPool || (D.pool?.pools || [])[0]?.id || "";
      if (firstPool) extApplyAnchorPool(f, f.weight_pool || firstPool);
    } else {
      f.weight_pool = "";
      f.editW = null;
    }
    return render(false);
  }
  if (k === "weight_pool" && EXT.team) {
    extApplyAnchorPool(f, val);
    return render(false);
  }
  if (k === "shared_host" && EXT.team) {
    const h = EXT.choices.find(x => x.id === val);
    if (h) selectSharedHost(EXT, h);
    return render(false);
  }
  f[k] = val;
  render(false);
}
function extRevokedInfo(st) {
  if (!st || st.isNew) return {revoked: [], running: 0, queued: 0, queues: 0, byUser: []};
  const f = st.form;
  if (f.host_mode === "public" && f.allMembers) return {revoked: [], running: 0, queued: 0, queues: 0, byUser: []};
  const curSet = new Set((f.users || []).map(u => String(u).toLowerCase()));
  const newOwnerLow = f.host_mode === "personal" ? String(f.owner || ME?.name || "").trim().toLowerCase() : "";
  const actMap = st.userActivity || {};
  let origList = st.origShared || [];
  if (st.origAllMembers) {
    const admLows = new Set(extAccountsSplit().admins.map(a => a.name.toLowerCase()));
    const names = new Set([
      ...extAccountsSplit().users.map(u => u.name),
      ...Object.keys(actMap).filter(u => !admLows.has(String(u).toLowerCase())),
    ]);
    origList = [...names];
  }
  // 公共主机上管理员默认可用，后端不撤其权；个人主机共享给管理员则按实际授权算
  const keepAdm = f.host_mode === "public" ? new Set(extAccountsSplit().admins.map(a => a.name.toLowerCase())) : null;
  const revoked = origList.filter(u => {
    const low = String(u).toLowerCase();
    return low && low !== "*" && low !== newOwnerLow && !curSet.has(low) && !keepAdm?.has(low);
  });
  let running = 0, queued = 0, queues = 0;
  const byUser = [];
  for (const u of revoked) {
    const k = _ciKey(actMap, u);
    const a = k ? actMap[k] : null;
    const r = Number(a?.running) || 0, q = Number(a?.queued) || 0, qs = Number(a?.queues) || 0;
    running += r; queued += q; queues += qs;
    if (r || q || qs) byUser.push({name: u, running: r, queued: q, queues: qs});
  }
  return {revoked, running, queued, queues, byUser};
}
function extCandsErrHtml() {
  return `<div class="rn-err">${esc(t("member.acct_upick_err", {err: EXT_CANDS.err}))} <button type="button" class="lnk" data-upick-act="reload">${esc(t("member.acct_retry"))}</button></div>`;
}
function extPublicMemRowsHtml(st, dis, mm = extMemberModel(st.form)) {
  if (!(Array.isArray(D.accounts) && D.accounts.length) && extCandsList() === null) {
    if (EXT_CANDS.err) return extCandsErrHtml();
    return `<div class="empty">${esc(t(EXT_CANDS.load ? "member.acct_upick_loading" : "member.acct_upick_no_data"))}</div>`;
  }
  const f = st.form;
  const q = String(st.pickQ?.users || "").trim().toLowerCase();
  const filtered = (!f.allMembers && q)
    ? mm.rows.filter(u => u.name.toLowerCase().includes(q) || (u.person && u.person.toLowerCase().includes(q)))
    : mm.rows;
  const wByUser = new Map(mm.wRows.map(r => [r.user, r]));
  const hostGpus = ((D.hosts || []).find(x => x.id === st.id)?.status?.info?.gpus || []).length;
  const can = !f.weight_pool && ME?.admin && canOps();
  const cap = r => memberWeightCapHtml(r, {totW: mm.totW, gpus: hostGpus, editW: f.editW, can: !!can, busy: st.busy, dataAttr: "data-ext", winAttr: "data-extwin"});
  const rows = filtered.map(u => memberRowHtml(u, u.checked ? wByUser.get(u.low) : null,
    {allMembers: f.allMembers, lock: !!dis || f.allMembers, memAttr: 'data-extf="ext_mem"', memVal: u.name, cap})).join("");
  return (EXT_CANDS.err ? extCandsErrHtml() : "")
    + (rows || `<div class="empty">${esc(t(q ? "member.acct_ext_no_match" : "member.acct_ext_no_users"))}</div>`);
}
function extSearchInput(el) {
  if (!EXT) return;
  EXT.pickQ.users = el.value;
  const box = document.getElementById("ext-pub-memlist");
  if (box) box.innerHTML = extPublicMemRowsHtml(EXT, EXT.busy || EXT.loading ? "disabled" : "");
}
function extInput(el, ev) {
  if (!EXT) return;
  const k = el.dataset.extf;
  if (k === "forceDel") { EXT.forceDel = !!el.checked; return render(false); }
  if (k === "forceStopRevoked") {
    if (EXT.revokeConfirm) EXT.revokeConfirm.forceStop = !!el.checked;
    return render(false);
  }
  if (k === "shared_host" && EXT.team) {
    if (ev === "change") {
      const h = EXT.choices.find(x => x.id === el.value);
      if (h) selectSharedHost(EXT, h);
      render(false);
    }
    return;
  }
  if (k === "weight_pool") {
    EXT.formTouched = true;
    extApplyAnchorPool(EXT.form, el.value);
    return render(false);
  }
  if (k === "ext_mem") {
    const nm = String(el.dataset.v || "").trim(), low = nm.toLowerCase();
    if (!nm) return;
    EXT.formTouched = true;
    EXT.revokeConfirm = null;
    const cur = Array.isArray(EXT.form.users) ? [...EXT.form.users] : [];
    const idx = cur.findIndex(x => String(x).toLowerCase() === low);
    if (el.checked && idx < 0) cur.push(nm);
    else if (!el.checked && idx >= 0) cur.splice(idx, 1);
    EXT.form.users = cur;
    return render(false);
  }
  EXT.formTouched = true;
  EXT.form[k] = el.type === "checkbox" ? !!el.checked : el.value;
  if (ev === "change" && (k === "ssh_key" || k === "platform_kind" || k === "transport" || k === "quiet_offline" || k === "allow_shared_gpu" || k === "allow_outside_root" || k === "data_root")) render(false);
}
async function extAct(act, d = {}) {
  if (!EXT || EXT.busy) return;
  const st = EXT, visit = st.visit, f = st.form;
  if (st.team && (act === "withdraw" || act === "save" || act === "save-confirm")) return saveSharedHost(st, act);
  if (act.startsWith("pw") && (!st.team || f.weight_pool)) return;
  if (act === "pwe" && d.v) {
    const low = String(d.v).toLowerCase(), cur = f.weights?.[low] > 0 ? f.weights[low] : 1;
    f.editW = {user: low, val: wtxt(cur)};
    render(false);
    const escU = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(low) : low;
    const inp = document.querySelector?.(`input[data-extwin="${escU}"]`);
    if (inp) { inp.focus?.(); inp.select?.(); }
    return;
  }
  if ((act === "pwd" || act === "pwu") && d.v) {
    const low = String(d.v).toLowerCase(), cur = f.weights?.[low] > 0 ? f.weights[low] : 1;
    f.editW = null;
    const to = wStep(cur, act === "pwd" ? -1 : 1);
    if (to != null) extWeightSet(low, to);
    return;
  }
  if (act === "pwreset") {
    f.editW = null;
    f.weights = {};
    st.formTouched = true;
    st.err = null;
    return render(false);
  }
  if (act === "pwaddadm" && d.v) {
    f.weightAdmins.add(String(d.v).toLowerCase());
    st.formTouched = true;
    return render(false);
  }
  if (act === "pwrmadm" && d.v) {
    const low = String(d.v).toLowerCase();
    f.weightAdmins.delete(low);
    delete f.weights[low];
    if (f.editW?.user === low) f.editW = null;
    st.formTouched = true;
    return render(false);
  }
  if (act === "mem_all") {
    const {users} = extAccountsSplit();
    const q = String(st.pickQ?.users || "").trim().toLowerCase();
    const cur = Array.isArray(f.users) ? [...f.users] : [];
    const seen = new Set(cur.map(x => String(x).toLowerCase()));
    for (const u of users) {
      if (q && !u.name.toLowerCase().includes(q) && !(u.person && u.person.toLowerCase().includes(q))) continue;
      const low = u.name.toLowerCase();
      if (!seen.has(low)) { cur.push(u.name); seen.add(low); }
    }
    f.users = cur;
    st.formTouched = true;
    st.revokeConfirm = null;
    return render(false);
  }
  if (act === "mem_clear") {
    f.users = [];
    st.formTouched = true;
    st.revokeConfirm = null;
    return render(false);
  }
  if (act === "delask") { popToggle("ext-del", st.id); st.err = null; return render(false); }
  if (act === "save-cancel") { st.revokeConfirm = null; return render(false); }
  if (act === "save" || act === "save-confirm") {
    const confirmed = act === "save-confirm";
    if (!confirmed && !st.isNew) {
      const rev = extRevokedInfo(st);
      if (rev.revoked.length && (rev.running > 0 || rev.queued > 0 || rev.queues > 0)) {
        st.revokeConfirm = {...rev, forceStop: false};
        st.err = null;
        return render(false);
      }
    }
    const isAg = f.transport === "agent";
    const snapH = !st.isNew ? (D.hosts || []).find(x => x.id === st.id) : null;
    const canQuietOffline = st.isNew || !snapH || hostSupports(snapH, "quiet_offline").ok;
    const isPub = !!ME?.admin && f.host_mode === "public";
    const ownerVal = ME?.admin ? (isPub ? "" : (f.owner || ME.name || "").trim()) : (ME?.name || "");
    if (ME?.admin && !isPub && !ownerVal) {
      st.err = t("member.acct_ext_need_owner");
      if (st.isNew) st.manualOpen = true;
      return render(false);
    }
    const body = {
      ...(st.isNew ? {id: (f.id || "").trim()} : {}),
      label: (f.label || "").trim() || (f.id || "").trim(),
      transport: isAg ? "agent" : "ssh",
      ...(isAg ? {} : {
        ssh: (f.ssh || "").trim(),
        port: f.port ? Number(f.port) : 22,
        ssh_key: ME?.admin ? (f.ssh_key || "managed") : "managed",
      }),
      platform_kind: f.platform_kind || (isAg ? "none" : "other"),
      ...(ME?.admin ? {owner: ownerVal} : {}),
      ...(!isPub ? {users: f.users} : {}),
      ...(confirmed && st.revokeConfirm?.forceStop ? {force_stop_revoked: true} : {}),
      lease_until: (f.lease_until || "").trim() || null,
      data_root: (f.data_root || "").trim() || "~/.local/share/labmon/work",
      python: (f.python || "").trim() || "python3",
      disk_warn_gb: f.disk_warn_gb === "" ? null : Number(f.disk_warn_gb),
      disk_stop_gb: f.disk_stop_gb === "" ? null : Number(f.disk_stop_gb),
      disk_quota_gb: f.disk_quota_gb === "" ? null : Number(f.disk_quota_gb),
      cpu_quota: f.cpu_quota === "" ? null : Number(f.cpu_quota),
      mem_quota_gb: f.mem_quota_gb === "" ? null : Number(f.mem_quota_gb),
      vram_quota_gb: f.vram_quota_gb === "" ? null : Number(f.vram_quota_gb),
      mps_vram_gb: f.mps_vram_gb === "" ? null : Number(f.mps_vram_gb),
      ...(canQuietOffline ? {quiet_offline: !!f.quiet_offline} : {}),
      allow_shared_gpu: !!f.allow_shared_gpu,
      allow_outside_root: !!f.allow_outside_root,
    };
    if (st.isNew && !body.id) { st.err = t("member.acct_ext_need_id"); st.manualOpen = true; return render(false); }
    if (!isAg && !ME?.admin && !body.ssh) { st.err = t("member.acct_ext_need_ssh"); if (st.isNew) st.manualOpen = true; return render(false); }
    st.busy = true; st.err = st.msg = null; render(false);
    try {
      const url = st.isNew ? "api/hosts/external" : `api/hosts/external/${encodeURIComponent(st.id)}`;
      const r = await sendJSON(st.isNew ? "POST" : "PATCH", url, body);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT !== st || st.visit !== visit) return;
      st.isNew = false; st.id = j.host?.id || st.id;
      st.revokeConfirm = null;
      if (j.host) {
        st.form = extDefaultForm({...j.host, ssh_key_mode: j.host.ssh_key});
        st.origShared = [...st.form.users];
        st.origAllMembers = !!st.form.allMembers;
      }
      if (j.pubkey) { st.key = {pubkey: j.pubkey, fingerprint: j.fingerprint, auth_cmd: j.auth_cmd}; st.keyFresh = true; }
      if (j.agent_token) { st.agentTok = j.agent_token; st.keyFresh = true; }
      if (j.agent_token_info) st.agentInfo = j.agent_token_info;
      if (j.agent_guide) st.agentGuide = j.agent_guide;
      if (j.host?.agent) st.agentRT = j.host.agent;
      st.msg = j.msg || t("member.acct_ext_saved");
      if (typeof standaloneMetaInvalidate === "function") standaloneMetaInvalidate();
      if (ME?.admin) collectNow(true); else poll();
    } catch (e) { if (EXT === st && st.visit === visit) { st.err = e.message || String(e); if (st.isNew) st.manualOpen = true; } }
    if (EXT === st && st.visit === visit) { st.busy = false; render(false); }
    return;
  }
  if (act === "test" && !st.isNew) {
    st.testing = true; st.err = null; st.test = null; render(false);
    try {
      const r = await postJSON(`api/hosts/external/${encodeURIComponent(st.id)}/test`, {});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT === st && st.visit === visit) st.test = j;
    } catch (e) { if (EXT === st && st.visit === visit) st.test = {ok: false, error: e.message || String(e)}; }
    if (EXT === st && st.visit === visit) { st.testing = false; render(false); }
    return;
  }
  if (act === "rotate" && !st.isNew) {
    st.busy = true; st.err = st.msg = null; render(false);
    try {
      const r = await postJSON(`api/hosts/external/${encodeURIComponent(st.id)}/key`, {rotate: true});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT === st && st.visit === visit) {
        st.key = {pubkey: j.pubkey, fingerprint: j.fingerprint, auth_cmd: j.auth_cmd};
        st.keyFresh = true;
        st.msg = j.msg || t("member.acct_ext_key_rotated");
      }
    } catch (e) { if (EXT === st && st.visit === visit) { st.err = e.message || String(e); if (st.isNew) st.manualOpen = true; } }
    if (EXT === st && st.visit === visit) { st.busy = false; render(false); }
    return;
  }
  if (act === "rotate_token" && !st.isNew) {
    st.busy = true; st.err = st.msg = null; render(false);
    try {
      const r = await postJSON(`api/hosts/external/${encodeURIComponent(st.id)}/token`, {rotate: true});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT === st && st.visit === visit) {
        st.agentTok = j.agent_token || null;
        st.agentInfo = j.token_info || null;
        st.agentGuide = j.agent_guide || null;
        st.keyFresh = true;
        st.msg = j.msg || t("member.acct_ext_tok_rotated");
      }
    } catch (e) { if (EXT === st && st.visit === visit) { st.err = e.message || String(e); if (st.isNew) st.manualOpen = true; } }
    if (EXT === st && st.visit === visit) { st.busy = false; render(false); }
    return;
  }
  if (act === "delgo" && !st.isNew) {
    st.busy = true; st.err = null; render(false);
    try {
      const r = await sendJSON("DELETE", `api/hosts/external/${encodeURIComponent(st.id)}`, {force: !!st.forceDel});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (EXT === st && st.visit === visit) {
        const onDeleted = BG?.kind === "host" && BG.id === st.id;
        extLeave();
        if (typeof standaloneMetaInvalidate === "function") standaloneMetaInvalidate();
        if (ME?.admin) collectNow(true); else poll();
        if (onDeleted) { BG = null; return nav("#/"); }
        return closeDrw();
      }
    } catch (e) { if (EXT === st && st.visit === visit) { st.err = e.message || String(e); st.busy = false; render(false); } }
  }
}
function extRevokeConfirmBox(st, dis) {
  const rc = st.revokeConfirm;
  if (!rc) return "";
  const sep = t("member.acct_sep_enum"), semi = t("member.acct_sep_semi");
  const names = rc.revoked.map(esc).join(sep);
  const details = rc.byUser.map(x => {
    const bits = [x.running ? t("member.acct_ext_rev_run", {n: x.running}) : "", x.queued ? t("member.acct_ext_rev_queued", {n: x.queued}) : "", !x.queued && x.queues ? t("member.acct_ext_rev_queues", {n: x.queues}) : ""].filter(Boolean);
    return `${esc(x.name)}: ${bits.join(sep)}`;
  }).join(semi);
  return `<div class="ext-rev-box" role="alertdialog" aria-label="${esc(t("member.acct_ext_rev_aria"))}">
    <b>${rc.withdraw ? esc(t("member.acct_ext_rev_withdraw")) : t("member.acct_ext_rev_members", {names})}</b>
    <div class="sm mut">${esc(t("member.acct_ext_rev_note"))}</div>
    ${rc.running > 0 ? `<label class="sm pop-ck"><input type="checkbox" data-extf="forceStopRevoked" ${rc.forceStop ? "checked" : ""} ${dis}> ${esc(t("member.acct_ext_rev_force", {n: rc.running}))}</label>` : ""}
    ${details ? `<div class="sm mut">${t("member.acct_ext_rev_detail", {details})}</div>` : ""}
    <div class="ext-rev-acts">
      <button type="button" class="btn pri${rc.forceStop ? " dz" : ""}" data-ext="save-confirm" ${dis}>${esc(t(rc.forceStop ? "member.acct_ext_rev_go_force" : "member.acct_ext_rev_go"))}</button>
      <button type="button" class="btn" data-ext="save-cancel" ${dis}>${esc(t("member.acct_cancel"))}</button>
    </div>
  </div>`;
}
function extPublicAuthWeightHtml(st, dis) {
  const f = st.form, pools = D.pool?.pools || [];
  const wpObj = f.weight_pool ? extPoolById(f.weight_pool) : null;
  const isAnchored = !!wpObj;
  const mm = extMemberModel(f), wRows = mm.wRows, totW = mm.totW;
  const anyCustomW = wRows.some(r => Math.abs(r.weight - 1) >= 1e-9);
  const hostGpus = ((D.hosts || []).find(x => x.id === st.id)?.status?.info?.gpus || []).length;
  const scopeSeg = `<div class="field ext-span"><span>${esc(t("member.acct_ext_scope_lbl"))}</span><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_ext_scope_lbl"))}">
      <button type="button" role="radio" aria-checked="${!!f.allMembers}" class="${f.allMembers ? "on" : ""}" data-extseg="user_scope" data-val="all" ${dis}>${esc(t("member.acct_ext_scope_all"))}</button>
      <button type="button" role="radio" aria-checked="${!f.allMembers}" class="${!f.allMembers ? "on" : ""}" data-extseg="user_scope" data-val="pick" ${dis}>${esc(t("member.acct_ext_scope_pick"))}</button>
    </div></div>`;
  const poolSel = isAnchored && pools.length > 1
    ? (pools.length <= 4
        ? `<div class="wqs ext-pool-chips" role="radiogroup" aria-label="${esc(t("member.acct_ext_pool_aria"))}">${pools.map(p => {
            const on = p.id === wpObj.id;
            return `<button type="button" class="wq${on ? " on" : ""}" role="radio" aria-checked="${on}" data-extseg="weight_pool" data-val="${esc(p.id)}" ${dis}>${esc(p.label || p.id)}</button>`;
          }).join("")}</div>`
        : filterMenu({
            key: "ext:weight_pool",
            value: wpObj.id,
            active: true,
            options: pools.map(p => ({value: p.id, label: p.label || p.id})),
            open: popIs("menu:fm:ext:weight_pool", ""),
            ariaLabel: t("member.acct_ext_pool_aria"),
            cls: "fm-form fm-sm",
            attrs: dis.trim(),
          }))
    : "";
  const modeSeg = pools.length
    ? `<div class="ext-w-bar"><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_ext_wsrc_aria"))}">
        <button type="button" role="radio" aria-checked="${isAnchored}" class="${isAnchored ? "on" : ""}" data-extseg="weight_mode" data-val="pool" ${dis}>${esc(t("member.acct_ext_wsrc_pool"))}</button>
        <button type="button" role="radio" aria-checked="${!isAnchored}" class="${!isAnchored ? "on" : ""}" data-extseg="weight_mode" data-val="local" ${dis}>${esc(t("member.acct_ext_wsrc_local"))}</button>
      </div>${poolSel}</div>` : "";
  const canEditW = !isAnchored;
  const resetBtn = canEditW && wRows.length
    ? `<button type="button" class="btn mini-btn" data-ext="pwreset"${st.busy || !anyCustomW ? " disabled" : ""}>${esc(t("member.acct_ext_w_reset"))}</button>` : "";
  const notice = isAnchored
    ? `<div class="sm mut">${esc(t("member.acct_ext_w_sync_note", {pool: wpObj.label || wpObj.id}))}</div>` : "";
  const barHtml = poolWeightBar(wRows, hostGpus, {id: "extwbar"});
  const admWeightRows = wRows.filter(r => r.admin).map(r => memberAdminRowHtml(r, {
    memAttr: 'data-extf="ext_mem"', memVal: r.raw, lock: !!dis,
    cap: memberWeightCapHtml(r, {totW, gpus: hostGpus, editW: f.editW, can: !!canEditW, busy: st.busy, dataAttr: "data-ext", winAttr: "data-extwin"}),
    actAttr: "data-ext", canRm: canEditW, busy: !!dis})).join("");
  const admAddHtml = canEditW && mm.adminsLeft.length
    ? `<div class="pw-adms">${mm.adminsLeft.map(a => `<button type="button" class="btn mini-btn" data-ext="pwaddadm" data-v="${esc(a.low)}"${dis}>${esc(t("member.acct_ext_adm_add", {name: a.person || a.name}))}</button>`).join("")}</div>` : "";
  const searchBar = !f.allMembers
      ? `<div class="upick-bar" style="margin-bottom:6px">
          <input class="ain upick-q" type="search" data-extq="users" value="${esc(st.pickQ?.users || "")}" placeholder="${esc(t("member.acct_upick_ph"))}" autocomplete="off" ${dis}>
          <span class="sm mut">${esc(t("member.acct_upick_cnt", {n: (f.users || []).length}))}</span>
          <button type="button" class="btn mini-btn" data-ext="mem_all" ${dis}>${esc(t("member.acct_upick_all"))}</button>
          <button type="button" class="btn mini-btn" data-ext="mem_clear" ${dis || !(f.users || []).length ? "disabled" : ""}>${esc(t("member.acct_clear"))}</button>
        </div>` : "";
  const listHtml = `${searchBar}<div class="pl-list" id="ext-pub-memlist">${extPublicMemRowsHtml(st, dis, mm)}</div>${admWeightRows ? `<div class="pl-list">${admWeightRows}</div>` : ""}${admAddHtml}`;
  const weightSec = `<div class="field ext-span" style="margin-top:4px">
      <div class="ext-w-hd"><b>${esc(t("member.acct_ext_w_title"))}</b>${helpTip("pool_weight")}<span class="sp"></span>${resetBtn}</div>
      ${modeSeg}${notice}${barHtml}${listHtml}
    </div>`;
  return `${scopeSeg}${weightSec}`;
}
function selectSharedHost(st, h) {
  const f = extDefaultForm(h);
  st.id = h.id;
  st.origShared = [...f.users];
  st.origAllMembers = f.allMembers;
  st.userActivity = h.user_activity || {};
  st.defaultPool = h.default_weight_pool;
  st.pickQ = {users: ""};
  st.revokeConfirm = st.err = null;
  if (st.isNew) f.allMembers = true;
  const source = h.weight_pool || st.defaultPool;
  if (source && !extPoolById(source)) {
    st.form = null;
    st.err = t("member.acct_ext_pools_changed");
    return;
  }
  extApplyAnchorPool(f, source, h.member_weights);
  st.form = f;
}

function sharedDrawer(id) {
  if (!EXT?.team || EXT.routeId !== id) {
    EXT = {team: true, routeId: id, id, origNew: !id, isNew: !id, visit: Date.now(), choices: [], form: null};
    extLoad(id);
    extCandsNeed();
  }
  const st = EXT, f = st.form, dis = st.busy ? "disabled" : "";
  const title = t(id ? "member.acct_sh_edit_title" : "member.acct_sh_add_title");
  const hint = `${esc(t("member.acct_sh_hint_pre"))}<a href="#/hosts/custom">${esc(t("member.acct_sh_hint_link"))}</a>${esc(t("member.acct_sh_hint_post"))}`;
  const head = dHead(`<span class="fav">${icon("server")}</span>`, esc(title), id ? esc(f?.label || id) : "");
  const err = st.err ? `<div class="rn-err">${esc(st.err)}</div>` : "";
  if (!f) return head + `<div class="db">${err || (st.loading ? esc(t("member.acct_sh_loading")) : esc(t("member.acct_sh_empty")) + hint)}</div>`;
  const choicesCtl = st.choices.length <= 4
    ? `<div class="wqs" role="radiogroup" aria-label="${esc(t("member.acct_sh_host_lbl"))}">${st.choices.map(h => {
        const on = h.id === st.id;
        return `<button type="button" class="wq${on ? " on" : ""}" role="radio" aria-checked="${on}" data-extseg="shared_host" data-val="${esc(h.id)}" ${dis}>${esc(h.label || h.id)}</button>`;
      }).join("")}</div>`
    : filterMenu({
        key: "ext:shared_host",
        value: st.id || "",
        active: true,
        options: st.choices.map(h => ({value: h.id, label: h.label || h.id})),
        open: popIs("menu:fm:ext:shared_host", ""),
        ariaLabel: t("member.acct_sh_host_lbl"),
        cls: "fm-form",
        attrs: dis.trim(),
      });
  const choices = id ? "" : `<div class="field ext-span"><span>${esc(t("member.acct_sh_host_lbl"))}</span>${choicesCtl}</div><div class="sm mut ext-span">${hint}</div>`;
  const actions = st.revokeConfirm ? extRevokeConfirmBox(st, dis) : `<div class="rn">
    <button class="btn pri" type="button" data-ext="save" ${dis}>${esc(t(st.busy ? "member.acct_saving" : "member.acct_save"))}</button>
    ${id ? `<button class="btn dz" type="button" data-ext="withdraw" ${dis}>${esc(t("member.acct_sh_withdraw"))}</button>` : ""}
    <button class="btn" type="button" data-dclose ${dis}>${esc(t("member.acct_cancel"))}</button></div>`;
  return head + `<div class="db"><div class="card aform ext-grid">${choices}${extPublicAuthWeightHtml(st, dis)}</div></div>
    <footer class="dft">${err}${actions}</footer>`;
}

async function saveSharedHost(st, act) {
  if (!st.form || !ME?.admin || !canOps()) return;
  const f = st.form, withdraw = act === "withdraw" || st.revokeConfirm?.withdraw;
  if (act === "save-confirm" && !st.revokeConfirm) return;
  if (f.editW && !withdraw) {
    extWCommit(f.editW.user, f.editW.val);
    if (st.err) return;
  }
  const users = withdraw ? [] : f.allMembers ? ["*"] : f.users;
  if (!withdraw && !users.length) {
    st.err = t("member.acct_sh_need_member");
    return render(false);
  }
  if (act !== "save-confirm") {
    const rev = extRevokedInfo(withdraw ? {...st, form: {...f, allMembers: false, users: []}} : st);
    if (withdraw || rev.running || rev.queued || rev.queues) {
      st.revokeConfirm = {...rev, withdraw, forceStop: false};
      st.err = null;
      return render(false);
    }
  }
  const body = {users};
  if (!withdraw) {
    body.weight_pool = f.weight_pool || null;
    if (!f.weight_pool) body.member_weights = f.allMembers ? f.weights : extFilterHostWeights(f.weights, users);
  }
  if (st.revokeConfirm?.forceStop) body.force_stop_revoked = true;
  st.busy = true;
  st.err = null;
  render(false);
  try {
    const r = await sendJSON("PATCH", `api/hosts/external/${encodeURIComponent(st.id)}`, body);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    standaloneMetaInvalidate();
    if (EXT === st) {
      poolMsg(j.msg || t("member.acct_sh_saved"));
      closeDrw();
    }
    return collectNow(false);
  } catch (e) {
    if (EXT === st) { st.busy = false; st.err = e.message || String(e); render(false); }
  }
}

function extHostDrawer(id, mode = "") {
  const isNew = !id;
  if (!EXT || (isNew ? !EXT.isNew && EXT.origNew !== true : EXT.id !== id)) {
    const snapH = !isNew ? (D.hosts || []).find(x => x.id === id) : null;
    const initForm = extDefaultForm(snapH);
    EXT = {id, mode: mode || "", isNew, origNew: isNew, visit: Date.now(), loading: false, busy: false, testing: false,
      form: initForm, origShared: [...initForm.users], origAllMembers: !!initForm.allMembers, userActivity: snapH?.user_activity || {}, revokeConfirm: null,
      pickQ: {owner: "", users: ""},
      key: null, agentTok: null, agentInfo: null, agentGuide: null, agentRT: null,
      test: null, msg: null, err: null, forceDel: false, advOpen: false, shareOpen: false, keyOpen: false, keyFresh: false,
      aiGroup: "personal", aiServerType: "server_temp", manualOpen: false, formTouched: false};
    if (isNew) extSyncManualDefaults(EXT);
    if (!isNew && LIVE) extLoad(id);
  } else if (EXT.mode !== (mode || "")) {
    EXT.mode = mode || "";
  }
  if (LIVE && ME) extCandsNeed();
  const st = EXT, f = st.form, isAg = f.transport === "agent", dis = st.busy || st.loading ? "disabled" : "";
  const isShareMode = st.mode === "share" && !st.isNew && f.host_mode === "personal";
  const can = LIVE && ME && (ME.admin ? canOps() : ME.write);
  const snapH = !st.isNew ? (D.hosts || []).find(x => x.id === st.id) : null;
  const canQuietOffline = st.isNew || !snapH || hostSupports(snapH, "quiet_offline").ok;
  const isPersonal = !ME?.admin || f.host_mode === "personal";
  const effOwner = isPersonal ? (f.owner || ME?.name || "") : "";
  const inp = (k, label, ph = "", extra = "", cls = "") => `<label${cls ? ` class="${cls}"` : ""}>${label}<input class="ain" data-extf="${k}" value="${esc(f[k] ?? "")}" placeholder="${esc(ph)}" autocomplete="off" ${extra} ${dis}></label>`;

  // 公共机只改归属，个人机保留机主选人。
  const ownerSec = ME?.admin
    ? `<div class="field ext-span"><span>${esc(t("member.acct_ext_owner_lbl"))}</span><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_ext_owner_lbl"))}">
        <button type="button" role="radio" aria-checked="${!isPersonal}" class="${!isPersonal ? "on" : ""}" data-extseg="host_mode" data-val="public" ${dis}>${esc(t("member.acct_ext_mode_pub"))}</button>
        <button type="button" role="radio" aria-checked="${isPersonal}" class="${isPersonal ? "on" : ""}" data-extseg="host_mode" data-val="personal" ${dis}>${esc(t("member.acct_ext_mode_pers"))}</button>
      </div><div class="sm mut">${esc(t(!isPersonal ? "member.acct_ext_mode_pub_desc" : "member.acct_ext_mode_pers_desc"))}</div></div>
      ${isPersonal ? `<div class="field ext-span"><span>${esc(t("member.acct_ext_pick_owner"))}</span>${renderUserPicker({key: "owner", mode: "single", selected: effOwner, query: st.pickQ.owner, disabled: !!dis, emptyText: t("member.acct_ext_no_owner_match")})}</div>` : ""}`
    : `<div class="sm mut ext-span">${t("member.acct_ext_owner_self", {name: `<b>${esc(ME?.name || t("member.acct_ext_owner_me_fallback"))}</b>`})}</div>`;

  const sharePickerHtml = isPersonal
    ? `<div class="field ext-span"><span>${esc(t("member.acct_ext_share_opt"))}</span>
        ${renderUserPicker({key: "users", mode: "multi", selected: f.users, exclude: effOwner, query: st.pickQ.users, disabled: !!dis, emptyText: t("member.acct_ext_share_empty")})}
        <div class="sm mut">${esc(t("member.acct_ext_share_desc"))}</div></div>`
    : "";

  const agentState = st.agentRT?.online ? t("member.acct_ext_ag_online") : st.agentInfo?.prefix ? t("member.acct_ext_ag_prefix", {prefix: st.agentInfo.prefix}) : t("member.acct_ext_ag_wait");
  const agentCard = isAg ? (st.agentTok || st.agentInfo ? `<div class="secret" role="status">
      <div class="row wrap"><b>${esc(t("member.acct_ext_ag_title"))}</b>
        <span class="sm mut">${esc(agentState)}</span><span class="sp"></span>
        ${can && !st.isNew ? `<button class="btn mini-btn" type="button" data-ext="rotate_token" ${dis}>${esc(t("member.acct_ext_ag_rotate"))}</button>` : ""}</div>
      ${st.agentTok
        ? `<div class="secret-sub-hd"><span class="sm mut">${esc(t("member.acct_ext_ag_tok_note"))}</span><button class="btn mini-btn" type="button" data-copy="${esc(st.agentTok)}">${esc(t("member.acct_ext_ag_copy_tok"))}</button></div>
           <code class="v" style="word-break:break-all">${esc(st.agentTok)}</code>`
        : `<div class="sm mut" style="margin:4px 0">${esc(t("member.acct_ext_ag_hash_note"))}</div>`}
      ${st.agentGuide?.install_cmd ? `<div class="secret-sub-hd"><span class="sm mut">${t("member.acct_ext_ag_unix_note", {src: "<code>/api/client/agent.py</code>", dst: "<code>~/.local/share/labmon/labmon_agent.py</code>"})}</span><button class="btn mini-btn" type="button" data-copy="${esc(st.agentGuide.install_cmd)}">${esc(t("member.acct_ext_ag_copy_cmd"))}</button></div>
        <code class="v" style="word-break:break-all">${esc(st.agentGuide.install_cmd)}</code>` : ""}
      ${st.agentGuide?.win_install_cmd ? `<div class="secret-sub-hd"><span class="sm mut">${t("member.acct_ext_ag_win_note", {cmd: "<code>python -m labmon.labmon_agent install …</code>"})}</span><button class="btn mini-btn" type="button" data-copy="${esc(st.agentGuide.win_install_cmd)}">${esc(t("member.acct_ext_ag_copy_win"))}</button></div>
        <code class="v" style="word-break:break-all">${esc(st.agentGuide.win_install_cmd)}</code>` : ""}
    </div>`
    : `<div class="sm mut" style="margin-top:8px">${esc(t("member.acct_ext_ag_pending"))}</div>`) : "";
  const keyCardRaw = isAg ? agentCard : (st.key ? `<div class="secret" role="status">
      <div class="row wrap"><b>${esc(t("member.acct_ext_key_title"))}</b><span class="sm mut">${esc(st.key.fingerprint || "")}</span><span class="sp"></span>
        <button class="btn mini-btn" type="button" data-copy="${esc(st.key.pubkey)}">${esc(t("member.acct_ext_key_copy"))}</button>
        ${can ? `<button class="btn mini-btn" type="button" data-ext="rotate" ${dis}>${esc(t("member.acct_ext_key_rotate"))}</button>` : ""}</div>
      <div class="secret-sub-hd"><span class="sm mut">${esc(t("member.acct_ext_key_note"))}</span><button class="btn mini-btn" type="button" data-copy="${esc(st.key.auth_cmd)}">${esc(t("member.acct_ext_key_copy_auth"))}</button></div>
      <code class="v" style="word-break:break-all">${esc(st.key.auth_cmd)}</code></div>`
    : `<div class="sm mut" style="margin-top:8px">${esc(t(f.ssh_key === "system" ? "member.acct_ext_key_sys" : "member.acct_ext_key_gen"))}</div>`);
  const hasExistingCred = !st.isNew && ((isAg && !!(st.agentTok || st.agentInfo)) || (!isAg && !!st.key));
  const credSummary = isAg
    ? t("member.acct_ext_cred_ag", {state: agentState})
    : t("member.acct_ext_cred_key", {fp: st.key?.fingerprint || t("member.acct_ext_cred_gen")});
  const keyCard = hasExistingCred && !st.agentTok && !st.keyFresh
    ? `<details class="dfold ext-key-fold" data-extkey${st.keyOpen ? " open" : ""}><summary><span class="sm">${esc(t("member.acct_ext_cred_view", {sum: credSummary}))}</span></summary><div style="margin-top:8px">${keyCardRaw}</div></details>`
    : keyCardRaw;
  const testRes = st.test ? (st.test.ok
    ? `<div class="rn-state">${esc(st.test.msg || t("member.acct_ext_test_ok"))}</div>`
    : `<div class="rn-err">${esc(st.test.error || t("member.acct_ext_test_fail"))}${st.test.hint ? `<div class="sm mut" style="margin-top:4px">${esc(t("member.acct_ext_test_hint", {hint: st.test.hint}))}</div>` : ""}</div>`) : "";
  const mainForm = `<div class="aform ext-grid">
      <div class="field ext-span"><span>${esc(t("member.acct_ext_tr_lbl"))} ${helpTip("ext_transport")}</span><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_ext_tr_lbl"))}">
        <button type="button" role="radio" aria-checked="${!isAg}" class="${!isAg ? "on" : ""}" data-extseg="transport" data-val="ssh" ${dis}>${esc(t("member.acct_ext_tr_ssh"))}</button>
        <button type="button" role="radio" aria-checked="${isAg}" class="${isAg ? "on" : ""}" data-extseg="transport" data-val="agent" ${dis}>${esc(t("member.acct_ext_tr_ag"))}</button>
      </div><div class="sm mut">${esc(t(isAg ? "member.acct_ext_tr_ag_desc" : "member.acct_ext_tr_ssh_desc"))}</div></div>
      ${inp("id", t("member.acct_ext_f_id"), isAg ? "mac-studio" : "ext-4090", st.isNew ? "" : "readonly")}
      ${inp("label", t("member.acct_ext_f_label"), t(isAg ? "member.acct_ext_f_label_ag_ph" : "member.acct_ext_f_label_ssh_ph"))}
      <div class="field ext-span"><span>${esc(t("member.acct_ext_pk_lbl"))} ${helpTip("ext_lease")}</span><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_ext_pk_lbl"))}">
        <button type="button" role="radio" aria-checked="${f.platform_kind === "other"}" class="${f.platform_kind === "other" ? "on" : ""}" data-extseg="platform_kind" data-val="other" ${dis}>${esc(t("member.acct_ext_pk_other"))}</button>
        <button type="button" role="radio" aria-checked="${f.platform_kind === "none"}" class="${f.platform_kind === "none" ? "on" : ""}" data-extseg="platform_kind" data-val="none" ${dis}>${esc(t("member.acct_ext_pk_none"))}</button>
      </div><div class="sm mut">${esc(t(f.platform_kind === "other" ? "member.acct_ext_pk_other_desc" : "member.acct_ext_pk_none_desc"))}</div></div>
      ${f.platform_kind === "other" ? inp("lease_until", t("member.acct_ext_f_lease"), "2026-12-01 18:00", "", "ext-span") : ""}
      ${canQuietOffline ? `<div class="field ext-span"><label class="pop-ck"><input type="checkbox" data-extf="quiet_offline" ${f.quiet_offline ? "checked" : ""} ${dis}> <span>${esc(t("member.acct_ext_quiet_lbl"))}</span></label><div class="sm mut">${esc(t("member.acct_ext_quiet_desc"))}</div></div>` : ""}
      ${isAg ? "" : `${inp("ssh", t(ME?.admin ? "member.acct_ext_f_ssh_adm" : "member.acct_ext_f_ssh_user"), "ubuntu@203.0.113.10")}
      ${inp("port", t("member.acct_ext_f_port"), "22", 'type="number" min="1" max="65535"')}
      ${ME?.admin ? `<div class="field ext-span"><span>${esc(t("member.acct_ext_f_key"))}</span><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("member.acct_ext_f_key"))}">
        <button type="button" role="radio" aria-checked="${f.ssh_key !== "system"}" class="${f.ssh_key !== "system" ? "on" : ""}" data-extseg="ssh_key" data-val="managed" ${dis}>${esc(t("member.acct_ext_f_key_managed"))}</button>
        <button type="button" role="radio" aria-checked="${f.ssh_key === "system"}" class="${f.ssh_key === "system" ? "on" : ""}" data-extseg="ssh_key" data-val="system" ${dis}>${esc(t("member.acct_ext_f_key_system"))}</button>
      </div></div>` : ""}`}
    </div>${keyCard}`;
  const shareFormHtml = `<div class="aform ext-grid">${ownerSec}${sharePickerHtml}</div>`;
  const shareTitle = t(isPersonal ? "member.acct_ext_share_title_pers" : "member.acct_ext_share_title_pub");
  const shareSec = dSec(shareTitle, shareFormHtml,
    isShareMode ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(st.id))}">${esc(t("member.acct_ext_share_full_btn"))}</button>` : "");
  const shareCnt = (f.users || []).length;
  const shareSummary = isPersonal
    ? t("member.acct_ext_share_sum_pers", {owner: effOwner || t("member.acct_ext_owner_me_fallback"), state: shareCnt ? t("member.acct_ext_share_sum_cnt", {n: shareCnt}) : t("member.acct_ext_share_sum_only")})
    : t("member.acct_ext_mode_pub");
  const shareFoldSec = `<section class="card"><details class="dfold ext-share-fold" data-extshare${st.shareOpen || st.revokeConfirm ? " open" : ""}>
      <summary><b>${esc(shareTitle)}</b><span class="sm mut">（${esc(shareSummary)}）</span></summary>
      <div class="aform ext-grid" style="margin-top:8px">${ownerSec}${sharePickerHtml}</div>
    </details></section>`;
  const quotaBodyHtml = `<div class="sm mut" style="margin-bottom:8px">${esc(t("member.acct_ext_quota_desc"))}</div>
    <div class="aform ext-grid">
      ${inp("cpu_quota", t("member.acct_ext_q_cpu"), t("member.acct_ext_q_cpu_ph"), 'type="number" min="1"')}
      ${inp("mem_quota_gb", t("member.acct_ext_q_mem"), t("member.acct_ext_q_mem_ph"), 'type="number" min="1"')}
      ${inp("vram_quota_gb", t("member.acct_ext_q_vram"), t("member.acct_ext_q_vram_ph"), 'type="number" min="1"')}
      ${inp("mps_vram_gb", t("member.acct_ext_q_mps"), t("member.acct_ext_q_mps_ph"), 'type="number" min="1"')}
      <label class="sm pop-ck ext-span"><input type="checkbox" data-extf="allow_shared_gpu" ${f.allow_shared_gpu ? "checked" : ""} ${dis}> ${esc(t("member.acct_ext_q_shared_gpu"))}</label>
    </div>`;
  const quotaSec = dSec(t("member.acct_ext_q_title"), quotaBodyHtml, helpTip("ext_quota"));
  const hasWslWarn = /^\/mnt\/[a-zA-Z](?:\/|$)/.test((f.data_root || "").trim());
  const wslMntWarn = hasWslWarn
    ? `<div class="sm ext-span" style="color:var(--warn)">${esc(t("member.acct_ext_wsl_warn"))}</div>` : "";
  const isSharedHost = !!ME?.admin && extIsShared(f);
  const advDirty = hasWslWarn
    || !!f.allow_outside_root
    || (f.python || "python3").trim() !== "python3"
    || (f.data_root || "~/.local/share/labmon/work").trim() !== "~/.local/share/labmon/work"
    || String(f.disk_warn_gb ?? "20") !== "20"
    || String(f.disk_stop_gb ?? "10") !== "10"
    || String(f.disk_quota_gb ?? "").trim() !== "";
  const adv = `<details class="dfold" data-extadv${st.advOpen || advDirty ? " open" : ""}>
      <summary>${esc(t("member.acct_ext_adv_sum"))}</summary>
      <div class="aform ext-grid" style="margin-top:8px">
        ${inp("data_root", t("member.acct_ext_f_root"), isAg ? t("member.acct_ext_f_root_ag_ph") : "~/.local/share/labmon/work", "", "ext-span")}
        ${wslMntWarn}
        <label class="sm pop-ck ext-span"><input type="checkbox" data-extf="allow_outside_root" ${f.allow_outside_root ? "checked" : ""} ${dis}> ${t("member.acct_ext_f_outside", {cmd: "<code>labmon queue new</code>", runs: "<code>runs/</code>"})} ${helpTip("ext_outside")}</label>
        ${isSharedHost ? `<div class="sm mut ext-span">${esc(t("member.acct_ext_f_outside_shared"))}</div>` : ""}
        ${inp("python", t("member.acct_ext_f_py"), isAg ? t("member.acct_ext_f_py_ag_ph") : "python3")}
        ${inp("disk_quota_gb", t("member.acct_ext_f_dquota"), t("member.acct_ext_f_dquota_ph"), 'type="number" min="1"')}
        ${inp("disk_warn_gb", t("member.acct_ext_f_dwarn"), "20", 'type="number" min="0"')}
        ${inp("disk_stop_gb", t("member.acct_ext_f_dstop"), "10", 'type="number" min="0"')}
      </div></details>`;
  const delOpen = popIs("ext-del", st.id);
  const delHint = t(isAg ? "member.acct_ext_del_hint_ag" : "member.acct_ext_del_hint_ssh");
  const delPop = !st.isNew && can ? popConfirm(
    `<button class="btn danger" type="button" data-ext="delask" ${dis}>${esc(t("member.acct_ext_del_btn"))}</button>`,
    delOpen,
    !delOpen ? "" : `<b>${esc(t("member.acct_ext_del_ask", {id: st.id}))}</b><div class="sm mut">${esc(delHint)}</div>
      <label class="sm pop-ck"><input type="checkbox" data-extf="forceDel" ${st.forceDel ? "checked" : ""}> ${esc(t("member.acct_ext_del_force"))}</label>${st.err ? `<div class="rn-err">${esc(st.err)}</div>` : ""}`,
    `<button class="btn pri dz" type="button" data-ext="delgo" ${dis}>${esc(t("member.acct_ext_del_go"))}</button>`, true) : "";
  const dangerSec = delPop ? `<section class="card dz"><div class="dz-r"><div><b>${esc(t("member.acct_ext_del_btn"))}</b><div class="sm mut">${esc(delHint)}</div></div><span class="pop-l">${delPop}</span></div></section>` : "";
  const revBox = extRevokeConfirmBox(st, dis);
  const saveTxt = st.busy ? t("member.acct_saving") : st.isNew ? t(isAg ? "member.acct_ext_save_ag" : "member.acct_ext_save_ssh") : t(isShareMode ? "member.acct_ext_save_share" : "member.acct_ext_save_edit");
  const manualOpen = !!(st.manualOpen || st.err || st.msg || st.key || st.agentTok);
  const aiHostSec = st.isNew ? (() => {
    const isServer = st.aiGroup === "server";
    const sceneId = isServer ? (st.aiServerType === "server_fixed" ? "server_fixed" : "server_temp") : "personal";
    const curScene = AI_HOST_SCENES[sceneId] || AI_HOST_SCENES.personal;
    const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
    const prompt = aiOnboardPrompt(urls.primary, ME?.entry, {kind: "host", scene: curScene.id, hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
    const colabBtn = LIVE && ME ? `<a class="btn mini-btn" href="#/colab">${esc(t("member.acct_ext_colab_btn"))}</a>` : "";
    const colabNote = `<div class="ai-colab-note"><span>${esc(t("member.acct_ext_colab_note"))}</span>${colabBtn}</div>`;
    return dSec(t("member.acct_ext_ai_title"), aiPromptBox({
      prompt,
      copyLabel: t("member.acct_ext_ai_copy"),
      desc: curScene.desc,
      scenes: AI_HOST_GROUPS,
      activeScene: isServer ? "server" : "personal",
      sceneAttr: 'data-extseg="ai_group" data-val',
      sceneLabel: t("onboard.ai_box_default_scene_label"),
      subScenes: isServer ? AI_SERVER_TYPES : null,
      activeSubScene: st.aiServerType === "server_fixed" ? "server_fixed" : "server_temp",
      subSceneAttr: 'data-extseg="ai_server_type" data-val',
      subSceneLabel: t("onboard.ai_box_default_sub_label"),
      previewOpen: false,
      showNever: isServer,
      extraActs: `<a class="btn mini-btn" href="${esc(DH.help("standalone"))}">${esc(t("member.acct_ext_ai_help"))}</a>`,
      footHtml: colabNote,
    }), helpTip("ai_onboard"));
  })() : "";
  const extSubSec = (title, body, extra = "") => `<div class="ext-subsec"><div class="ext-subhd"><b>${esc(title)}</b>${extra}</div>${body}</div>`;
  const basicTitle = t("member.acct_ext_basic_title"), qTitle = t("member.acct_ext_q_title");
  const manualBody = st.isNew
    ? `${revBox}${extSubSec(shareTitle, shareFormHtml)}${extSubSec(basicTitle, mainForm)}${extSubSec(qTitle, quotaBodyHtml, helpTip("ext_quota"))}<div class="ext-subsec">${adv}</div>`
    : `${revBox}${dSec(basicTitle, mainForm)}${shareFoldSec}${quotaSec}<section class="card">${adv}</section>`;
  const manualSaveRow = can
    ? `<div class="row wrap ext-manual-acts"><button class="btn pri" type="button" data-ext="save" ${dis || st.revokeConfirm ? "disabled" : ""}>${esc(saveTxt)}</button></div>`
    : `<div class="ext-manual-acts">${opsNote()}</div>`;
  const manualFold = `<details class="dfold ext-manual-fold" data-extmanual${manualOpen ? " open" : ""}>
      <summary><b>${esc(t("member.acct_ext_manual_sum"))}</b><span class="sm mut">${esc(t("member.acct_ext_manual_sub"))}</span></summary>
      <div class="ext-manual-body">${manualBody}${manualSaveRow}</div>
    </details>`;
  const foot = st.isNew
    ? `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose ${dis}>${esc(t("member.acct_close"))}</button></div></footer>`
    : can ? `<footer class="dft"><div class="rn">
      <button class="btn pri" type="button" data-ext="save" ${dis || st.revokeConfirm ? "disabled" : ""}>${esc(saveTxt)}</button>
      ${!isShareMode ? `<button class="btn" type="button" data-ext="test" ${st.testing || st.busy ? "disabled" : ""}>${esc(t(st.testing ? "member.acct_ext_testing" : "member.acct_ext_test"))}</button>` : ""}
      <button class="btn" type="button" data-dclose ${dis}>${esc(t("member.acct_close"))}</button></div></footer>` : `<footer class="dft">${opsNote()}</footer>`;
  const sections = st.isNew
    ? `${aiHostSec}${manualFold}`
    : isShareMode
    ? `${revBox}${shareSec}`
    : `${manualBody}${dangerSec}`;
  return dHead(`<span class="fav">${icon(isShareMode ? "users" : "server")}</span>`,
      esc(st.isNew ? t("member.acct_ext_head_new") : isShareMode ? t("member.acct_ext_head_share", {id: st.id}) : t("member.acct_ext_head_edit", {id: st.id})),
      esc(st.isNew ? t("member.acct_ext_sub_new")
        : isShareMode ? t("member.acct_ext_sub_share")
        : t(isAg ? "member.acct_ext_sub_ag" : "member.acct_ext_sub_ssh")))
    + `<div class="db">${st.loading ? `<div class="empty">${esc(t("member.acct_ext_loading"))}</div>` : ""}${st.msg ? `<div class="rn-state">${esc(st.msg)}</div>` : ""}${st.err && !delOpen ? `<div class="rn-err">${esc(st.err)}</div>` : ""}${testRes}${sections}</div>${foot}`;
}

// 轻量「+ 新项目」引导抽屉（#/project/new，#690 U3b / Q16）：仅复制 AI 登记项目提示词，不新增网页直接建项目的后端写接口
function newProjectDrawer() {
  const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
  const prompt = aiOnboardPrompt(urls.primary, ME?.entry, {kind: "project", hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
  const steps = `<ol class="onboard-list sm">
    <li>${t("member.acct_np_step1", {skill: "<code>lab-experiments</code>"})}</li>
    <li>${esc(t("member.acct_np_step2"))}</li>
  </ol>`;
  const manual = `<details class="dfold" style="margin-top:8px"><summary class="sm mut">${esc(t("member.acct_np_manual_sum"))}</summary>
    <div class="sm mut" style="margin-top:6px;line-height:1.6">${t("member.acct_np_manual_body", {
      c1: "<code>labmon host list</code>",
      c2: `<code>${esc(t("member.acct_np_init_cmd"))}</code>`,
      f1: "<code>monitor.toml</code>",
      c3: "<code>labmon check -c monitor.toml</code>",
      c4: "<code>labmon project push -c monitor.toml</code>",
      link: `<a href="${esc(DH.help("quickstart"))}">${esc(t("member.acct_np_help_link"))}</a>`,
    })}</div></details>`;
  return dHead(`<span class="fav">${icon("plus")}</span>`, esc(t("member.acct_np_title")), esc(ONBOARD.projectRule + ONBOARD.projectReuse))
    + `<div class="db">${dSec(t("member.acct_np_sec_title"), aiPromptBox({
        prompt,
        copyLabel: t("member.acct_np_copy"),
        desc: t("member.acct_np_desc"),
        previewOpen: false,
        showNever: false,
        extraActs: `<a class="btn mini-btn" href="${esc(DH.help("quickstart"))}">${esc(t("member.acct_np_help_link"))}</a>`,
      }) + steps + manual, helpTip("ai_onboard"))}</div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("member.acct_close"))}</button></div></footer>`;
}
function googleEmailSec(M) {
  if (!M?.account) return "";
  if (LIVE && (!ACC.at.googleEmail || ACC.googleEmailUser !== M.name)) accLoad("googleEmail");
  const valid = ACC.googleEmailUser === M.name ? ACC.googleEmail : null;
  const ge = valid?.google_email || null;
  const loading = !!ACC.load.googleEmail && !valid;
  const open = popIs("acc-gemail", M.name);
  const draft = open ? (POP.draft || {}) : {};
  const editPop = accountFormPop("gemail", M.name, t(ge ? "member.acct_edit" : "member.acct_set"), `
    <label>${esc(t("member.acct_ge_title"))}<input class="ain" id="acge" type="email" data-pop-field="ge" value="${esc(draft.ge ?? (ge || ""))}" placeholder="${esc(t("member.acct_ge_ph"))}" autocomplete="email" required></label>
    <p class="sm mut">${esc(t("member.acct_ge_edit_note"))}</p>`);
  const rmPop = ge ? popConfirm(
    `<button type="button" class="btn" data-acc="gemail-rm" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_clear"))}</button>`,
    popIs("acc-gemailrm", M.name),
    `<b>${esc(t("member.acct_ge_rm_title"))}</b><div class="rn-note">${esc(t("member.acct_ge_rm_note"))}</div>${accLine("pop")}`,
    accGo("gemail-rmgo", M.name, esc(t("member.acct_ge_rm_go")), true)) : "";
  const valHtml = loading
    ? `<span class="account-target mut" data-google-email-val="1">${esc(t("member.acct_ge_loading"))}</span>`
    : ge
      ? `<span class="account-target mono" data-google-email-val="1">${esc(ge)}</span>`
      : `<span class="account-target mut" data-google-email-val="1">${esc(t("member.acct_ge_unset"))}</span>`;
  const loadErr = ACC.loadError.googleEmail
    ? `<div class="rn-err">${esc(ACC.loadError.googleEmail)} <button type="button" class="lnk" data-acc="gemail-reload">${esc(t("member.acct_retry"))}</button></div>` : "";
  return dSec(t("member.acct_ge_title"), `<div class="row wrap account-push account-gemail">${valHtml}${editPop}${rmPop}</div>
    <div class="sm mut" style="margin-top:6px">${esc(t("member.acct_ge_desc"))}</div>${loadErr}${accLine("gemail")}`, helpTip("colab_invite_drive"));
}
function mePage(tab, r = null) {
  if (!LIVE || !ME) return `<div class="card"><div class="empty">${esc(t("member.acct_me_offline"))}</div></div>`;
  if (!ACC.at.me) accLoad("me");
  const M = ACC.me || ME, info = M.scope_info || {};
  const pwSub = M.account ? accountFormSubPop("pw", M.name, t("member.acct_me_pw_btn"), `
    <input type="text" name="username" autocomplete="username" value="${esc(M.name)}" hidden>
    <label>${esc(t("member.acct_me_pw_old"))}<input class="ain" id="acpo" type="password" autocomplete="current-password" required></label>
    <label>${esc(t("member.acct_me_pw_new"))}<input class="ain" id="acpn" type="password" autocomplete="new-password" required></label>
    <label>${esc(t("member.acct_me_pw_new2"))}<input class="ain" id="acpn2" type="password" autocomplete="new-password" required></label>
    <p class="sm mut">${esc(t("member.acct_me_pw_note"))}</p>`) : null;
  const avRmSub = M.account && M.avatar_v ? avatarRemoveSubPop(M) : null;
  const avInner = ACC.av ? `<span class="uav has-av" aria-hidden="true"><img class="av-img" src="${esc(ACC.av.data)}" alt=""></span>` : accAv(M.name);
  const accBusy = !!ACC.busy;
  const avEl = M.account
    ? `<button type="button" class="acc-av-btn" data-acc="av-pick" aria-label="${esc(t("member.acct_av_change_aria"))}" ${tip(t("member.acct_av_change_tip"))} ${accBusy ? "disabled" : ""}>${avInner}<span class="acc-av-ov" aria-hidden="true">${esc(t("member.acct_av_change_short"))}</span></button>`
    : avInner;
  const avFileInp = M.account ? `<input type="file" id="acavfile" data-avfile accept="image/png,image/jpeg,image/webp" hidden>` : "";
  const accMenu = M.account ? popMenu("acc-actions", M.name, {label: t("member.acct_me_actions"), disabled: accBusy}, [
    {label: t("member.acct_me_pw_btn"), ico: "lock", id: "open-pw", attrs: 'data-acc="open-pw"'},
    {label: t("member.acct_av_change_aria"), ico: "user", disabled: accBusy, attrs: 'data-acc="av-pick"'},
    M.avatar_v ? {sep: true} : null,
    M.avatar_v ? {label: t("member.acct_av_rm_btn"), ico: "undo", danger: true, disabled: accBusy, attrs: 'data-acc="av-rm"'} : null,
  ], {subPops: [pwSub, avRmSub]}) : "";
  const avPrev = M.account && ACC.av ? `<div class="av-prev" role="status"><span class="uav s has-av" aria-hidden="true"><img class="av-img" src="${esc(ACC.av.data)}" alt=""></span>
      <span class="sm">${esc(t("member.acct_av_preview", {size: AV_SIZE, kb: Math.max(1, Math.round(ACC.av.bytes / 1024))}))}</span><span class="sp"></span>
      <button type="button" class="btn pri mini-btn" data-acc="av-save" ${ACC.busy ? "disabled" : ""}>${esc(t(ACC.busy ? "member.acct_av_uploading" : "member.acct_av_save"))}</button>
      <button type="button" class="btn mini-btn" data-acc="av-cancel" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_cancel"))}</button></div>` : "";
  const hostN = M.admin ? (D.hosts || []).length : myHosts().length;
  const poolN = M.admin ? (D.pool?.pools || []).length : Math.max((M.pools || []).length, (D.pool?.pools || []).length);
  const projN = M.admin ? (D.projects || []).length : (M.own || []).length;
  const sumParts = [
    hostN ? t("member.acct_me_host_n", {n: hostN}) : "",
    poolN ? t("member.acct_me_pool_n", {n: poolN}) : "",
    projN ? t("member.acct_me_proj_n", {n: projN}) : "",
  ].filter(Boolean);
  const head = `<section class="card"><div class="acc-hd">${avEl}${avFileInp}<div class="who"><div class="acc-name"><b>${esc(M.name)}</b>
      <span class="badge ${M.admin ? "b-ok" : "b-mute"}">${esc(roleDisplayName(M.role, M.role_name))}</span>${M.admin ? `<span class="badge b-mute">${esc(t("member.acct_me_from_entry", {entry: entryDisplayName(M.entry, M.entry_name)}))}</span>` : ""}</div>
      <div class="sm mut acc-can">${esc(meCan(M, info))}</div>${sumParts.length ? `<div class="sm mut acc-summary">${esc(sumParts.join(" · "))}</div>` : ""}</div>
      ${M.account ? `<div class="acc-hd-actions">${accMenu}<button class="btn" data-acc="out">${icon("power")}${esc(t("member.acct_me_logout"))}</button></div>` : ""}</div>${avPrev}${accLine("av")}${accLine("pw")}${accLine("top")}${ACC.loadError.me ? `<div class="rn-err">${esc(ACC.loadError.me)}</div>` : ""}</section>`;
  if (!M.account) return head + clientSec(M) + `<div class="card"><div class="empty">${esc(t("member.acct_me_token_ro"))}</div></div>`;
  if (tab === "push") return head + pushSec(M) + sessionPushSec(M) + recentPushSec(M);
  if (tab === "security") {
    const ss = M.sessions || [], tk = M.tokens || [];
    const sess = dSec(t("member.acct_me_sess_title"), (ss.length ? `<div class="ulist">${ss.map(x => accItem(x, info)).join("")}</div>`
      : `<div class="empty">${esc(t("member.acct_empty_dot"))}</div>`) + accLine("session"), `${helpTip("acc_sessions")}<span class="sm mut">${esc(t("member.acct_me_sess_meta", {n: ss.length}))}</span>`);
    const draft = popIs("acc-tok", M.name) ? POP.draft : {};
    const sel = draft.toks || (M.token_scopes || [])[0];
    const opts = (M.token_scopes || []).map(s => `<label class="rg-to"><input type="radio" name="acs" data-pop-field="toks" value="${esc(s)}"${s === sel ? " checked" : ""}><span><b>${esc(info[s]?.[0] || s)}</b>${info[s]?.[1] ? `<div class="sm mut">${esc(info[s][1])}</div>` : ""}</span></label>`).join("");
    const hasAdmScope = !!(M.admin && (M.token_scopes || []).includes("admin"));
    const admOpt = hasAdmScope ? `<div class="field" id="acne-wrap"${sel === "admin" ? "" : " hidden"}>${
      M.entry === "lan"
        ? `<label class="pop-ck"><input type="checkbox" id="acne" data-pop-field="tokne"${draft.tokne ? " checked" : ""}><span>${esc(t("member.acct_me_tok_perm_lan"))}</span></label>`
        : `<label class="pop-ck"><input type="checkbox" id="acne" disabled><span>${esc(t("member.acct_me_tok_perm_pub"))}</span></label>`
    }</div>` : "";
    const tokPop = accountFormPop("tok", M.name, t("member.acct_me_tok_create"), `
      <label>${esc(t("member.acct_me_tok_name"))}<input class="ain" id="acn" data-pop-field="tokn" value="${esc(draft.tokn || "")}" placeholder="${esc(t("member.acct_me_tok_name_ph"))}" maxlength="40" autocomplete="off"></label>
      <div class="field"><span>${esc(t("member.acct_me_tok_scope"))}</span><div class="rg-tos" id="acs" role="radiogroup" aria-label="${esc(t("member.acct_me_tok_scope"))}">${opts}</div></div>${admOpt}`);
    const tokHeader = `<code>Authorization: Bearer &lt;${esc(t("member.acct_tok_header_ph"))}&gt;</code>`;
    const tokBody = `<div class="sm mut" style="margin-bottom:8px">${t("member.acct_me_tok_note", {login: "<code>labmon login</code>", header: tokHeader})}</div>
      ${tk.length ? `<div class="ulist">${tk.map(x => accItem(x, info)).join("")}</div>` : `<div class="empty">${esc(t("member.acct_me_tok_empty"))}</div>`}
      ${accShow("tok")}${accLine("tok")}`;
    let toks = "";
    if (M.admin) {
      toks = dSec(t("member.acct_me_tok_title"), tokBody, `${helpTip("acc_tokens")}<span class="sm mut">${t("member.acct_me_tok_meta_adm", {n: tk.length, login: "<code>labmon login</code>"})}</span><span class="sp"></span>${tokPop}`);
    } else {
      const tokOpen = !!(r?.openTokens || ACC.tokOpen || popIs("acc-tok", M.name) || ACC.show?.k === "tok" || ACC.msg?.k === "tok" || ACC.err?.k === "tok");
      toks = `<section class="card"><details class="dfold tok-fold" data-tokfold${tokOpen ? " open" : ""}>
        <summary class="tok-sum"><b>${esc(t("member.acct_me_tok_fold_sum"))}</b><span class="sm mut">${esc(tk.length ? t("member.acct_me_tok_fold_has", {n: tk.length}) : t("member.acct_me_tok_fold_none"))}</span></summary>
        <div class="tok-body"><div class="row wrap" style="gap:8px;align-items:center;margin-bottom:8px">${helpTip("acc_tokens")}<span class="sp"></span>${tokPop}</div>${tokBody}</div>
      </details></section>`;
    }
    return head + sess + toks;
  }
  return head + googleEmailSec(M) + clientSec(M);
}
function accStatus(u, brief = false) {
  if (u.lock) return `<span class="badge b-bad">${esc(brief ? t("member.acct_st_locked_short") : t("member.acct_st_locked_full", {when: tsNear(u.lock)}))}</span>`;
  if (u.pw) return brief ? "" : `<span class="badge b-ok">${esc(t("member.acct_st_ok"))}</span>`;
  if (u.setup > Date.now() / 1000) return `<span class="badge b-warn">${esc(brief ? t("member.acct_st_setup_short") : t("member.acct_st_setup_full", {when: tsNear(u.setup)}))}</span>`;
  return `<span class="badge b-bad">${esc(t("member.acct_st_expired"))}</span>`;
}
// 人员卡上「看板账号」那一行（#15）：账号的角色与要处理的状态单独一行、带标签，不与下面服务器那一行（人员在组内的状态）混在一起
function accountCardStatus(u, roles, known = true) {
  const k = `<span class="pk">${esc(t("member.acct_card_acct_lbl"))}</span>`;
  // 账号列表没取到（公网入口不取、只读令牌、正在读或读不了）：不说“未开通”（#17）
  if (!known) return `<div class="people-meta sm">${k}<span class="mut">${esc(accLan() ? "—" : t("member.acct_card_lan_only"))}</span></div>`;
  if (!u) return `<div class="people-meta sm">${k}<span class="mut">${esc(t("member.acct_card_uncreated"))}</span></div>`;
  const lagging = u.tokens.filter(t => t.client_commit && ["outdated", "below_minimum"].includes(t.client_status)).length;
  const status = accStatus(u, true);
  const alert = status || (u.fleet_person_error ? `<span class="badge b-bad" ${tip(u.fleet_person_error)}>${esc(t("member.acct_card_bad_link"))}</span>`
    : lagging ? `<span class="badge b-warn">${esc(t("member.acct_card_lagging", {n: lagging}))}</span>` : "");
  return `<div class="people-meta sm">${k}<span${u.name !== u.fleet_person ? ` ${tip(t("member.acct_card_acct_tip", {name: u.name}))}` : ""}>${esc(roleDisplayName(u.role, roles?.[u.role]))}</span>${alert}</div>`;
}
function directoryUsers() {
  if (LIVE && ME?.admin && ME.scopes.includes("admin")) {
    if (!ACC.at.users) accLoad("users");
    return ACC.users;
  }
  return null;
}
function directoryPeople(L) {
  const people = new Map(Object.entries(fops(false).people || {}));
  for (const n of L?.people || []) if (!people.has(n)) people.set(n, {});
  for (const h of D.fleet?.holders || []) if (!people.has(h.holder)) people.set(h.holder, null);
  return people;
}
function directoryAccount(n, L) {
  return L?.users.find(u => u.fleet_person === n);
}
const permissionRow = (label, value, action = "") => `<div class="fr permission-row"><div class="l">${label}</div><div class="c">${value}${action}</div></div>`;
function accountSections(u, L) {
  const self = u.name === ME?.name, adm = u.role === "admin", last = adm && L.admins <= 1, n = esc(u.name), pk = k => popIs("acc-" + k, u.name);
  const b = (k, cls, text, dis, hint) => `<button class="btn ${cls}" data-acc="${k}" data-n="${n}" ${dis ? "disabled" : ""} ${hint ? tip(hint) : ""}>${text}</button>`;
  const err = accLine("pop"), nk = u.sessions.length + u.tokens.length;
  const role = popConfirm(b("role", "mini-btn", esc(t("member.acct_sec_role_btn")), last, last ? t("member.acct_sec_role_last_tip") : ""), pk("role"),
    (adm ? t("member.acct_sec_role_to_user", {name: n}) + (self ? `<div class="pop-w">${esc(t("member.acct_sec_role_self_warn"))}</div>` : "")
      : t("member.acct_sec_role_to_admin", {name: n})) + err, accGo("rolego", u.name, esc(t(adm ? "member.acct_sec_role_go_user" : "member.acct_sec_role_go_admin"))));
  const publicops = adm ? popConfirm(b("publicops", "mini-btn", esc(t(u.public_ops ? "member.acct_sec_turn_off" : "member.acct_sec_turn_on")), ME.entry !== "lan", ME.entry !== "lan" ? t("member.acct_sec_lan_edit_tip") : ""), pk("publicops"), t("member.acct_sec_pubops_body", {act: esc(t(u.public_ops ? "member.acct_sec_turn_off" : "member.acct_sec_turn_on")), name: n}) + err, accGo("publicopsgo", u.name, esc(t("member.acct_confirm")))) : "";
  const sshSetup = popConfirm(
    b("sshsetup", "mini-btn", esc(t(u.ssh_setup ? "member.acct_sec_ssh_off_btn" : "member.acct_sec_ssh_on_btn")), ME.entry !== "lan", ME.entry !== "lan" ? t("member.acct_sec_lan_edit_tip") : ""),
    pk("sshsetup"),
    t(u.ssh_setup ? "member.acct_sec_ssh_off_body" : "member.acct_sec_ssh_on_body", {name: n}) + err,
    accGo("sshsetupgo", u.name, esc(t("member.acct_confirm"))));
  const sshSetupHint = u.ssh_setup && !u.has_lab_ssh
    ? `<div class="sm mut" style="flex-basis:100%">${esc(t("member.acct_sec_ssh_no_host"))}</div>` : "";
  const opsItems = [
    !self ? {label: t("member.acct_sec_ops_reset"), sub: t("member.acct_sec_ops_reset_sub"), attrs: `data-acc="reset" data-n="${n}"`} : null,
    {label: t("member.acct_sec_ops_rv"), sub: nk ? t("member.acct_sec_ops_rv_has", {s: u.sessions.length, t: u.tokens.length}) : t("member.acct_sec_ops_rv_none"), disabled: !nk, attrs: `data-acc="urv" data-n="${n}"`},
    !self ? {sep: true} : null,
    !self ? {label: t("member.acct_sec_ops_rm"), sub: last ? t("member.acct_sec_ops_rm_last") : t("member.acct_sec_ops_rm_sub"), danger: true, disabled: last, attrs: `data-acc="rm" data-n="${n}"`} : null,
  ];
  const opsMenu = popMenu("acc-ops", u.name, {label: t("member.acct_me_actions"), cls: "mini-btn", id: "acc-ops-" + u.name}, opsItems, {
    subPops: [
      {open: !self && pk("reset"),
        body: t("member.acct_sec_ops_reset_body", {name: n, toks: esc(u.tokens.length ? t("member.acct_sec_ops_reset_tok_has", {n: u.tokens.length}) : t("member.acct_sec_ops_reset_tok_none"))}) + err,
        go: accGo("resetgo", u.name, esc(t("member.acct_sec_ops_reset_go")))},
      {open: pk("urv"),
        body: t("member.acct_sec_ops_rv_body", {name: n, s: u.sessions.length, t: u.tokens.length}) + err,
        go: accGo("urvgo", u.name, esc(t("member.acct_sec_ops_rv_go")))},
      {open: !self && pk("rm"),
        body: t("member.acct_sec_ops_rm_body", {name: n}) + err,
        go: accGo("rmgo", u.name, esc(t("member.acct_delete")), true)},
    ],
  });
  const pick = L.hosts || [], open = pk("hosts");
  const hostHint = t(L.hosts_error ? "member.acct_sec_hosts_err" : "member.acct_sec_hosts_empty");
  const edit = adm ? "" : popConfirm(b("hosts", "mini-btn", esc(t("member.acct_sec_hosts_btn")), !pick.length, !pick.length ? hostHint : ""),
    open, open ? `<div class="rg-tos">${pick.map(h => h.standalone
      ? `<label class="rg-to mut"><input type="checkbox"${h.all_users || POP.sel.has(h.id) ? " checked" : ""} disabled><b>${esc(h.label)}</b><span class="sm mut">${esc(h.id)} · ${h.all_users ? esc(t("member.acct_sec_hosts_all")) : ""}<a href="#/pool/shared">${esc(t("member.acct_sec_hosts_pool_link"))}</a></span></label>`
      : `<label class="rg-to"><input type="checkbox" data-achost="${esc(h.id)}"${POP.sel.has(h.id) ? " checked" : ""}><b>${esc(h.label)}</b><span class="sm mut">${esc(h.id)}${h.returned ? esc(t("member.acct_sec_hosts_ret")) : ""}</span></label>`
    ).join("")}</div>${err}` : "",
    accGo("hostsgo", u.name, esc(t("member.acct_save"))), true);
  const ownerOpts = `<option value="">${esc(t("member.acct_sec_owner_none"))}</option>` + (L.users || []).map(x => `<option value="${esc(x.name)}"${x.name === u.name ? " selected" : ""}>${esc(x.name)}${x.role === "admin" ? esc(t("member.acct_sec_owner_adm")) : ""}</option>`).join("");
  const projects = (u.projects || []).map(id => {
    const eid = esc(id);
    const lbl = visibleProject(id) ? `<a href="#/p/${encodeURIComponent(id)}">${esc(pname(id))}</a>` : `<code>${eid}</code>`;
    const poOpen = popIs("acc-powner", id);
    const poBtn = `<button class="btn mini-btn" data-acc="powner" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_sec_proj_handover"))}</button>`;
    const poPop = popConfirm(poBtn, poOpen, poOpen ? `<b>${esc(t("member.acct_sec_proj_handover_t", {id}))}</b><label class="field"><span>${esc(t("member.acct_sec_proj_new_owner"))}</span><select class="ain" id="acpo-u">${ownerOpts}</select></label>${err}` : "",
      `<button class="btn pri" data-acc="pownergo" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_sec_proj_handover_go"))}</button>`);
    return `<span class="row wrap" style="gap:4px;display:inline-flex;align-items:center">${lbl}${poPop}</span>`;
  }).join(" ") || esc(t("member.acct_sec_proj_empty"));
  const archList = u.archived || [];
  const archRows = archList.map(a => {
    const eid = esc(a.id), erev = esc(a.revision || ""), ttl = a.title && a.title !== a.id ? `${esc(a.title)}（<code>${eid}</code>）` : `<code>${eid}</code>`;
    const rBtn = `<button class="btn mini-btn" data-acc="prestore" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_sec_arch_restore"))}</button>`;
    const dOpen = popIs("acc-pdel", a.id);
    const dBtn = `<button class="btn mini-btn danger" data-acc="pdel" data-n="${n}" data-p="${eid}" data-rev="${erev}" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_sec_arch_del"))}</button>`;
    const dPop = popConfirm(dBtn, dOpen, dOpen ? `<b>${esc(t("member.acct_sec_arch_del_t", {id: a.id}))}</b><p class="sm mut">${esc(t("member.acct_sec_arch_del_note"))}</p>${err}` : "",
      `<button class="btn pri dz" data-acc="pdelgo" data-n="${n}" data-p="${eid}" data-rev="${erev}" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_sec_arch_del_go"))}</button>`);
    return `<div class="acc-arch-row"><span class="acc-arch-ttl">${ttl}</span><span class="row" style="gap:4px;flex:none">${rBtn}${dPop}</span></div>`;
  }).join("");
  const archOpen = archList.some(a => popIs("acc-pdel", a.id));
  const archSec = archList.length
    ? `<details class="dfold acc-arch-fold"${archOpen ? " open" : ""}><summary class="sm mut">${esc(t("member.acct_sec_arch_sum", {n: archList.length}))}</summary><div class="acc-arch-list">${archRows}</div></details>`
    : "";
  const poolDisp = (u.pools || []).map(poolEntryHtml);
  const hasExtra = !!(u.member_hosts?.length || poolDisp.length);
  const hosts = adm ? esc(t("member.acct_sec_hosts_all_adm")) : L.hosts_error ? esc(hostHint)
    : (u.hosts?.length ? accountList(u.hosts) : esc(t(hasExtra ? "member.acct_sec_hosts_no_sep" : "member.acct_sec_hosts_none")))
      + (poolDisp.length ? `<span class="sm mut">${t("member.acct_sec_hosts_pools", {items: poolDisp.join(t("member.acct_sep_enum"))})}</span>` : "")
      + (u.member_hosts?.length ? `<span class="sm mut">${t("member.acct_sec_hosts_member", {items: accountList(u.member_hosts)})}</span>` : "");
  const access = permissionRow(esc(t("member.acct_sec_row_role")), esc(roleDisplayName(u.role, L.roles?.[u.role])), role)
    + (adm ? permissionRow(esc(t("member.acct_sec_row_pubops")), esc(t(u.public_ops ? "member.acct_sec_on" : "member.acct_sec_off")), publicops) : "")
    + permissionRow(esc(t("member.acct_sec_row_ssh")), esc(t(u.ssh_setup ? "member.acct_sec_ssh_yes" : "member.acct_sec_ssh_no")), sshSetup + sshSetupHint)
    + permissionRow(esc(t("member.acct_sec_row_push")), u.push ? `<span class="badge b-ok">${esc(t("member.acct_sec_push_on"))}</span>` : `<span class="badge b-mute">${esc(t("member.acct_sec_push_off"))}</span>`,
      `<a class="btn mini-btn" href="${esc(logHref({cat: "notify", to: u.name}))}">${esc(t("member.acct_sec_push_log"))}</a>`)
    + permissionRow(esc(t("member.acct_sec_row_proj")), projects)
    + permissionRow(esc(t("member.acct_sec_row_hosts")), hosts, edit);
  const items = xs => xs.length ? `<div class="ulist">${xs.map(x => accItem(x, L.scope_info, u.name)).join("")}</div>` : `<div class="empty">${esc(t("member.acct_empty_dot"))}</div>`;
  const meta = [u.by ? t("member.acct_sec_meta_add", {by: u.by, when: tsNear(u.t)}) : "", u.seen ? t("member.acct_last_used", {when: tsNear(u.seen)}) : t("member.acct_never_used")].filter(Boolean);
  const created = `<p class="account-created sm mut">${esc(meta.join(" · "))}</p>`;
  const gCtx = "user:" + u.name;
  const gLang = accGuideLang(gCtx);
  const gOpts = {lang: gLang};
  const guideText = setupGuideText(u.name, undefined, {user: u, listing: L, board: L?.board, lang: gLang});
  const guideCopyBtn = `<span class="sp"></span><button type="button" class="btn mini-btn" data-copy="${esc(guideText)}">${esc(t("onboard.copy_guide", undefined, gOpts))}</button>`;
  const guideSec = dSec(t("onboard.guide_sec_title", undefined, gOpts), `<p class="sm mut" style="margin:0 0 6px">${esc(t(u.ssh_setup ? "onboard.guide_sec_desc_ssh" : "onboard.guide_sec_desc_no_ssh", undefined, gOpts))}<b>${esc(t("onboard.guide_sec_desc_secret_note", undefined, gOpts))}</b>${gLang === "en" ? "." : "。"}</p>
    <div class="row wrap" style="align-items:center;gap:8px;margin-bottom:6px"><span class="sm mut">${esc(t("onboard.guide_lang_label"))}</span>${guideLangSegHtml(gLang, gCtx)}</div>
    <details class="dfold guide-preview"><summary class="sm mut">${esc(t("onboard.guide_preview_summary", undefined, gOpts))}</summary><pre class="account-ai-pre">${esc(guideText)}</pre></details>`, guideCopyBtn);
  const opsFeedback = accShow("code", "list", u.name) + accLine("list");
  const opsSec = opsMenu || opsFeedback
    ? dSec(t("member.acct_me_actions"), opsFeedback || `<p class="sm mut" style="margin:0">${esc(t("member.acct_sec_ops_note"))}</p>`, opsMenu ? `<span class="sp"></span>${opsMenu}` : "")
    : "";
  return `${dSec(t("member.acct_sec_access_title"), access + archSec + created)}
    ${guideSec}
    ${dSec(t("member.acct_me_sess_title"), items(u.sessions), `<span class="sm mut">${esc(t("member.acct_sec_cnt", {n: u.sessions.length}))}</span>`)}
    ${dSec(t("member.acct_me_tok_title"), items(u.tokens), `<span class="sm mut">${esc(t("member.acct_sec_cnt", {n: u.tokens.length}))}</span>`)}
    ${opsSec}`;
}
function onboardPop(n) {
  const open = popIs("acc-onboard", n), draft = open ? POP.draft : {};
  const gCtx = "onboard:" + n, gLang = open ? accGuideLang(gCtx) : langResolved();
  const btn = `<button class="btn mini-btn" id="open-onboard" data-acc="open-onboard" data-n="${esc(n)}"
    aria-haspopup="dialog" aria-expanded="${open}">${esc(t("member.acct_ob_btn"))}</button>`;
  return popConfirm(btn, open, open ? `<form class="aform acc-pop-form" data-accf="onboard" method="post">
    <p class="sm mut">${t("member.acct_ob_title", {name: `<b>${esc(n)}</b>`})}</p>
    <label>${esc(t("member.acct_ob_username"))}<input class="ain" id="acun" data-pop-field="un" value="${esc(draft.un || "")}" maxlength="32" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
    <div class="field"><span>${esc(t("member.acct_ob_role"))}</span><div class="seg form-seg" id="acur" role="radiogroup" aria-label="${esc(t("member.acct_ob_role"))}">
      <button type="button" role="radio" aria-checked="${draft.ur !== "admin"}" class="${draft.ur !== "admin" ? "on" : ""}" data-pop-seg="ur" data-val="user">${esc(t("member.acct_ob_role_user"))}</button>
      <button type="button" role="radio" aria-checked="${draft.ur === "admin"}" class="${draft.ur === "admin" ? "on" : ""}" data-pop-seg="ur" data-val="admin">${esc(t("member.acct_ob_role_admin"))}</button>
    </div></div>
    <div class="field"><span>${esc(t("member.acct_ob_ssh"))}</span><div class="seg form-seg" id="acss" role="radiogroup" aria-label="${esc(t("member.acct_ob_ssh"))}">
      <button type="button" role="radio" aria-checked="${draft.ss !== "1"}" class="${draft.ss !== "1" ? "on" : ""}" data-pop-seg="ss" data-val="0">${esc(t("member.acct_ob_ssh_no"))}</button>
      <button type="button" role="radio" aria-checked="${draft.ss === "1"}" class="${draft.ss === "1" ? "on" : ""}" data-pop-seg="ss" data-val="1">${esc(t("member.acct_ob_ssh_yes"))}</button>
    </div></div>
    <div class="field"><span>${esc(t("onboard.guide_lang_label"))}</span>${guideLangSegHtml(gLang, gCtx)}</div>
    ${accLine("pop")}<div class="pop-b"><button class="btn pri" type="submit" ${ACC.busy ? "disabled" : ""}>${esc(t("member.acct_ob_btn"))}</button>${popXBtn()}</div></form>` : "", null, true);
}
