/* ---------- 账号（#160）：「我的账号」#/me（登录了都有）、组内服务器的人员抽屉（管理员）。
   数据现取 /api/me、/api/users（不进快照，进页时取一次，动了以后重取）；口令只在表单里，令牌原文与设置码只显示这一次（关掉、离开这页就没了） ---------- */
const ACC = {me: null, users: null, googleEmail: null, googleEmailUser: null, at: {}, load: {}, loadError: {}, busy: false, msg: null, err: null, show: null, view: null, visit: 0, sess: null, sessWinOpen: false, av: null, cliOs: null, tokOpen: false};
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
  const s = ua || "", b = /Edg\//.test(s) ? "Edge" : /Firefox\//.test(s) ? "Firefox" : /Chrome\//.test(s) ? "Chrome" : /Safari\//.test(s) ? "Safari" : s ? "其他客户端" : "浏览器";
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
}
const ACC_LAN = "账号管理只在内网入口：从内网打开看板再管理账号";
const accLan = () => ME?.entry === "lan";
// 账号列表读不了的那句：公网入口的提示不标红、不给重试
const accErr = (e, retry = true) => !e ? "" : e === ACC_LAN ? `<p class="sm mut">${esc(e)}</p>`
  : `<p class="rn-err">${esc(e)}${retry ? ' <button class="lnk" data-acc="reload">重试</button>' : ""}</p>`;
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
    ACC.err = {k: errKey, m: "离线预览或未登录状态为只读，请登录后在线保存 Google 邮箱"};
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
          ? "请填写新的 Google 邮箱；如需清空，请点右侧「清空」按钮确认"
          : "请填写有效的 Google 邮箱",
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
        ? (aff > 0 ? `已清空 Google 邮箱，正在撤销 ${aff} 个 Colab 池的托管共享（算力资格与历史文件保留）` : "已清空 Google 邮箱")
        : (aff > 0 ? `已保存 Google 邮箱，正在同步更新 ${aff} 个 Colab 池的目录共享` : "已保存 Google 邮箱"),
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
  if (k === "users" && !accLan()) { ACC.users = null; ACC.loadError.users = ACC_LAN; return; }   // 公网入口没有 /api/users（#17）：不发请求，直接说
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
        ACC.loadError.googleEmail = "读不了：" + (e.message || e);
      }
    } else {
      ACC[k] = null; ACC.loadError[k] = "读不了：" + (e.message || e);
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
      ACC.msg = {k, m: j.msg || "好了"};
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
    ACC.av = null; ACC.err = {k: "av", m: "仅支持 PNG、JPEG、WebP 等静态图片，不支持 SVG 或非图片文件"}; return render(false);
  }
  if (file.size > AV_MAX_FILE) {
    ACC.av = null; ACC.err = {k: "av", m: "所选图片超过 10 MiB，请换一张小一点的图片"}; return render(false);
  }
  const visit = ACC.visit, reader = new FileReader();
  reader.onerror = () => {
    if (visit !== ACC.visit) return;
    ACC.av = null; ACC.err = {k: "av", m: "读取图片文件失败，请重试"}; render(false);
  };
  reader.onload = () => {
    const img = new Image();
    img.onerror = () => {
      if (visit !== ACC.visit) return;
      ACC.av = null; ACC.err = {k: "av", m: "无法解析该图片，请换一张 PNG、JPEG 或 WebP 图片"}; render(false);
    };
    img.onload = () => {
      if (visit !== ACC.visit) return;
      const w = img.naturalWidth || 0, h = img.naturalHeight || 0;
      if (!w || !h) { ACC.av = null; ACC.err = {k: "av", m: "图片尺寸无效"}; return render(false); }
      const s = Math.min(w, h), sx = Math.floor((w - s) / 2), sy = Math.floor((h - s) / 2);
      const cv = document.createElement("canvas");
      cv.width = AV_SIZE; cv.height = AV_SIZE;
      const ctx = cv.getContext("2d");
      if (!ctx) { ACC.av = null; ACC.err = {k: "av", m: "当前浏览器不支持画布裁剪"}; return render(false); }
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
        ACC.av = null; ACC.err = {k: "av", m: "裁剪后图片仍超过 128 KiB 上限，请换一张细节更简洁的图片"}; return render(false);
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
  if (act === "open-onboard") {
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
        ACC.msg = {k: "av", m: j.msg || "已恢复默认头像"};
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
        ACC.err = {k: "pop", m: "未填写新密钥或勾选清除项，配置无变化"}; return render(false);
      }
      const conf = {};
      if (target) conf[k === "bark" ? "key" : "topic"] = target;
      if (secret) conf[k === "bark" ? "encrypt_key" : "token"] = secret;
      const body = {push: k, keep_credentials: true, [k]: conf};
      if (clearSecret) body.clear_secret = true;
      return accPost("push", body, "push", "me", j => syncMyPush(j.push));
    }
    if (!target) {
      ACC.err = {k: "pop", m: k === "bark" ? "要填 Bark 推送密钥" : "要填 ntfy 主题"}; return render(false);
    }
    const conf = k === "bark" ? {key: target, encrypt_key: secret} : {topic: target, token: secret};
    return accPost("push", {push: k, [k]: conf}, "push", "me", j => syncMyPush(j.push));
  }
  if (act === "showx") { ACC.show = null; return render(false); }
  if (act === "out") { accClearSensitive(); await postJSON("api/logout", {}).catch(() => null); return toLogin(); }
  if (act === "pw" && popIs("acc-pw", ME.name)) {
    document.activeElement?.blur();
    if (!v("acpo") || !v("acpn")) { ACC.err = {k: "pop", m: "原口令、新口令都要填"}; return render(false); }
    if (v("acpn") !== v("acpn2")) { ACC.err = {k: "pop", m: "两遍新口令不一样"}; return render(false); }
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
    if (!name || !person) { ACC.err = {k: "pop", m: "要填登录名并确认组内人员"}; return render(false); }
    return accPost("users/add", {name, admin: POP.draft?.ur === "admin", person, ssh_setup: sshSetup}, act, "users",
      j => { ACC.show = {k: "code", where: act, name, subject: person, ssh_setup: sshSetup, v: j.code}; ACC.msg = null; });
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
        ACC.msg = {k: "list", m: j.msg || "已完成"};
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
    const tag = String(h.tag || (tier === 0 ? "所属算力池" : tier === 1 ? "可用主机" : tier === 2 ? "实验室主机" : "SSH 主机"));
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
      "# 1. 创建 .ssh 目录并设置固定私钥权限（原生 Windows PowerShell；管理员私下发的固定私钥可存至下述路径，若已在 ~/.ssh/ 下请保留原路径并修改下方 IdentityFile，勿移动原密钥）",
      'New-Item -ItemType Directory -Force "$env:USERPROFILE\\.ssh" | Out-Null',
      `icacls "$env:USERPROFILE\\.ssh\\${info.keyFile}" /inheritance:r /grant:r "$($env:USERNAME):(R)"`,
      "",
      "# 2. 追加写入 %USERPROFILE%\\.ssh\\config（重要：原生 Windows 严禁写 ControlMaster / ControlPath / ControlPersist）",
      `Host ${info.alias}`,
      `  HostName ${info.host}`,
      `  Port ${info.port}`,
      ...userLine,
      `  IdentityFile ~/.ssh/${info.keyFile}`,
      "  IdentitiesOnly yes",
      "  ServerAliveInterval 60",
      "",
      "# 3. 首次连通测试（看到 ok 即连通；若服务器换容器报 HostKey 变更，先执行清旧指纹）",
      `ssh ${info.alias} "echo ok"`,
      `# ssh-keygen -R "${info.hostKeySpec}"`,
    ].join("\n");
  }
  return [
    `# 1. 创建 ~/.ssh 目录并设置固定私钥权限（macOS / Linux；管理员私下发的固定私钥可存为 ~/.ssh/${info.keyFile}，若已在 ~/.ssh/ 下请保留原路径并修改下方 IdentityFile，勿移动原密钥）`,
    "mkdir -p ~/.ssh && chmod 700 ~/.ssh",
    `chmod 600 ~/.ssh/${info.keyFile}`,
    "",
    "# 2. 追加写入 ~/.ssh/config（支持连接复用）",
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
    "# 3. 首次连通测试（看到 ok 即连通；若服务器换容器报 HostKey 变更，先执行清旧指纹）",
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
function guideAccessSummary(u, L) {
  if (!u) return {pools: [], hosts: [], rootPrefixes: []};
  const pools = (u.pools || []).map(pid => {
    const cleanId = String(pid).replace(/^pool:/, "");
    const p = L?.pools?.[cleanId] || (D.pool?.pools || []).find(x => x.id === cleanId || x.host_id === pid || x.host_id === `pool:${cleanId}`);
    const entry = p?.host_id || (cleanId === "pool" ? "pool" : `pool:${cleanId}`);
    return p?.label && p.label !== entry ? `${p.label}（${entry}）` : entry;
  });
  const hosts = u.role === "admin" ? [] : [...new Set([...(u.hosts || []), ...(u.member_hosts || [])])];
  const rootPrefixes = Array.isArray(u.root_prefixes) ? u.root_prefixes.filter(x => x && x.prefix) : [];
  return {pools, hosts, rootPrefixes};
}
const setupLoginUrl = (baseUrl, name) => baseUrl ? `${baseUrl.replace(/\/+$/, "")}/login?setup&name=${encodeURIComponent(name)}` : "";
// 管理员发给新成员的精简接入指引（~10–12 行，绝不含设置码与私钥；连服务器 SSH 与 AI 提示词收口至用户登录后看板按权限自动带出，#655、#822、#861、#1105）
function setupGuideText(name, base, opts = {}) {
  const urls = guideBoardUrls(base, opts);
  const u = opts.user || null;
  const L = opts.listing || null;
  const sum = guideAccessSummary(u, L);
  const caBrowserNote = urls.hasCa ? "（首次打开若见自签 HTTPS 安全警告，点「高级 → 继续访问」即可）" : "";
  const pubPrefixNote = urls.pubExact ? "" : "（如管理员另告知公网路径前缀，请补在域名后）";
  const pwaTip = target => `   - 手机看进度建议：在手机浏览器中把${target}保存为网页 App（iOS Safari 点「分享 → 添加到主屏幕」，Android 浏览器点菜单「添加到主屏幕 / 安装应用」），外出随时看实验进度。`;
  const loginLines = [];
  if (urls.dual) {
    loginLines.push(`   - 内网入口（日常使用）：${setupLoginUrl(urls.lanUrl, name)} — 日常在实验室操作看板、首次激活登录与接入均使用此入口${caBrowserNote}`);
    loginLines.push(`   - 公网入口（仅实验室外手机看进度）：${setupLoginUrl(urls.pubUrl, name)} — 仅在实验室外用手机等设备查看实验进度时使用${pubPrefixNote}`);
    loginLines.push(pwaTip("公网入口"));
  } else if (urls.primary) {
    const isPubOnly = urls.primary === urls.pubUrl && !urls.lanUrl;
    const isLanOnly = urls.primary === urls.lanUrl && !urls.pubUrl;
    const needWarn = urls.hasCa && urls.primary.startsWith("https://") && urls.primary === urls.lanUrl;
    const needPubNote = !urls.pubExact && urls.primary === urls.pubUrl;
    if (isPubOnly) {
      loginLines.push(`   - 打开 ${setupLoginUrl(urls.primary, name)}${needPubNote ? pubPrefixNote : ""}`);
      loginLines.push(pwaTip("此入口"));
    } else if (isLanOnly) {
      loginLines.push(`   - 内网入口（日常使用）：${setupLoginUrl(urls.primary, name)} — 日常在实验室操作看板、首次激活登录与接入均使用此入口${needWarn ? caBrowserNote : ""}`);
    } else {
      loginLines.push(`   - 打开 ${setupLoginUrl(urls.primary, name)}${needWarn ? caBrowserNote : needPubNote ? pubPrefixNote : ""}`);
    }
  } else {
    loginLines.push(`   - 打开 看板网址/login?setup&name=${encodeURIComponent(name)}`);
  }

  const lines = [
    `labmon 账号接入指引（登录名：${name}）：`,
    "1. 激活并登录看板（用管理员另发的一次性设置码在「用设置码激活」设个人口令；设置码不是登录口令，24 小时有效、用一次即作废）：",
    ...loginLines,
  ];

  const resLines = [];
  if (sum.pools.length) resLines.push(`   - 共有算力池：${sum.pools.join("、")}`);
  if (sum.hosts.length) resLines.push(`   - 可用主机：${sum.hosts.join("、")}`);
  if (sum.rootPrefixes.length) {
    const rpTxt = sum.rootPrefixes.map(r => `${r.label || r.target} → ${r.prefix}${r.require_child ? "/<项目>/" : "/"}`).join("；");
    resLines.push(`   - 目录围栏：${rpTxt}（项目代码与任务清单请放在此目录内）`);
  }
  if (resLines.length) {
    lines.push("已开通算力与目录围栏：", ...resLines);
  }

  const needSsh = !!(u?.ssh_setup);
  if (needSsh) {
    lines.push(
      "2. 登录后在首页或「我的 → 账号与安装」点「复制给 AI 开始上手」贴给 AI 助手，它会顺带帮你装好 labmon、配置连服务器的 SSH 并接入项目（不用 AI 也可在该页手动安装与配 SSH）。",
      `3. 安全提醒：${ONBOARD.never}请将管理员私下发的固定 SSH 私钥文件存到本机，给 AI 上手时仅告知文件路径，绝不粘贴私钥内容。`,
    );
  } else {
    lines.push(
      "2. 登录后在首页或「我的 → 账号与安装」点「复制给 AI 开始上手」贴给 AI 助手，它会帮你装好 labmon 并接入项目（不用 AI 也可在该页手动安装）。",
      `3. 安全提醒：${ONBOARD.never}`,
    );
  }
  lines.push(`4. ${ONBOARD.projectRule}不要每个实验单独建项目。`);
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
  let guideBtn = "";
  let needSsh = false;
  if (!tok) {
    const L = ACC.users;
    const u = L?.users?.find(x => x.name === S.name) || {name: S.name, fleet_person: S.subject || null, ssh_setup: !!S.ssh_setup};
    needSsh = !!u.ssh_setup;
    const guide = setupGuideText(S.name, undefined, {user: u, listing: L, board: L?.board});
    guideBtn = `<button class="btn mini-btn" data-copy="${esc(guide)}">复制接入指引</button>`;
  }
  const tokExp = S.until ? `；${tsNear(S.until)} 过期` : Array.isArray(S.scopes) && S.scopes.includes("admin") ? "；长期有效（无限期，可随时吊销）" : "";
  return `<div class="secret" role="status"><div class="row wrap"><b>${tok ? `令牌「${esc(S.name)}」` : `${esc(S.name)} 的设置码`}</b><span class="sp"></span>
      <button class="btn mini-btn" data-copy="${esc(S.v)}">复制${tok ? "" : "设置码"}</button>${guideBtn}<button class="btn mini-btn" data-acc="showx">知道了</button></div>
    <code class="v">${esc(S.v)}</code>
    <div class="sm mut">${tok ? `只显示这一次，关掉或离开这页就看不到了（看板只存哈希）。脚本里带请求头 <code>Authorization: Bearer &lt;令牌&gt;</code>${tokExp}。`
      : `一次性激活码（<b>不是登录口令</b>），24 小时内有效、用一次就作废，只显示这一次。把设置码和「复制接入指引」分开交给这人，提醒先在登录页「用设置码激活」设个人口令（接入指引不含设置码与私钥）。${needSsh ? "<b>记得私下把固定 SSH 私钥文件发给这人。</b>" : ""}`}</div></div>`;
}
const accGo = (act, n, text, danger = false) => `<button class="btn pri${danger ? " dz" : ""}" data-acc="${act}" data-n="${esc(n)}" ${ACC.busy ? "disabled" : ""}>${text}</button>`;
const accScopes = (ss, info) => ss.map(s => `<span class="chip" ${tip(info?.[s]?.[1] || "")}>${esc(info?.[s]?.[0] || s)}</span>`).join(" ");
const clientLabels = {outdated: "可更新", below_minimum: "低于最低版本", unknown: "版本待确认", inactive: "超过 30 天未报告"};
function accClient(x) {
  if (!x.client_commit) return "";
  const status = x.client_status;
  const label = clientLabels[status];
  const action = status === "outdated" || status === "below_minimum";
  const short = x.client_commit.slice(0, 7);
  if (!action && !label) {
    return `<div class="sm mut"><span ${tip(`客户端版本 ${short}`)}>客户端</span> · ${tsNear(x.client_seen)}</div>`;
  }
  return `<div class="sm mut"><span ${tip(`客户端版本 ${short}`)}>客户端</span>${action ? ` <code>${esc(short)}</code>` : ""} · ${tsNear(x.client_seen)}
    ${label ? `<span class="badge ${status === "below_minimum" ? "b-bad" : action ? "b-warn" : "b-mute"}">${label}</span>` : ""}
    ${action ? "运行 <code>labmon update</code>" : ""}</div>`;
}
// 一行会话或令牌（「我的账号」两张卡、「账号」里展开的明细共用）：x 是会话（有 ua）或令牌（有 scopes）
function accItem(x, info, owner = "") {
  const tok = !!x.scopes;
  const permAdmin = tok && x.scopes.includes("admin") && x.until == null;
  const name = tok ? `<b>${esc(x.name)}</b> ${accScopes(x.scopes, info)}${permAdmin ? ` <span class="badge b-warn" ${tip("长期有效的管理员令牌，可随时吊销")}>长期有效</span>` : ""}` : `<b ${tip(x.ua || "")}>${esc(uaName(x.ua))}</b>${x.this ? ` <span class="badge b-ok">这个浏览器</span>` : ""}`;
  const recent = x.seen ? `最后用 ${tsNear(x.seen)}` : "还没用过";
  const when = [tok ? recent : "", tok ? `${tsNear(x.t)} 创建` : `${esc(x.entry_name || "")} · ${tsNear(x.t)} 登录`,
    x.until ? `${tsNear(x.until)} ${tok ? "过期" : "到期"}` : tok ? (permAdmin ? "长期有效（无限期）" : "不过期") : ""].filter(Boolean).join(" · ");
  const attr = `data-id="${esc(x.id)}"${owner ? ` data-n="${esc(owner)}"` : ""}`;
  const btn = x.this && !owner ? "" : popConfirm(
    `<button class="btn mini-btn" data-acc="${owner ? "urv1" : "rv"}" ${attr}>吊销${tok ? "令牌" : "会话"}</button>`,
    popIs("acc-revoke", x.id) && POP.name === (owner || undefined),
    `<b>吊销这个${tok ? "令牌" : "会话"}？</b><div class="rn-note">${tok ? "使用此令牌的脚本和命令行将无法继续访问看板。" : "这个浏览器下次请求时需要重新登录。"}</div>${accLine("pop")}`,
    `<button class="btn pri dz" data-acc="revokego" ${attr} data-where="${owner ? "list" : tok ? "tok" : "session"}" ${ACC.busy ? "disabled" : ""}>确认吊销</button>`);
  return `<div class="urow sm-row"><div class="u">${icon(tok ? "lock" : "user")}<div class="t">${name}${tok ? "" : ` <span class="sm mut">${recent}</span>`}<div class="sm mut">${when}</div>${tok ? accClient(x) : ""}</div></div>
    ${btn ? `<div class="acts">${btn}</div>` : ""}</div>`;
}
const SESS_DAYS = [[1, "一"], [2, "二"], [3, "三"], [4, "四"], [5, "五"], [6, "六"], [7, "日"]];
const SESS_DAY_KIND = {holiday: "中国法定节假日", workday_makeup: "调休补班日", weekday: "工作日", weekend: "周末"};
const SESS_PRESETS = {
  offwork: {
    label: "非工作时间（推荐）",
    desc: "工作日 18:30–次日 09:00（含早间 00:00–09:00）+ 周末全天 + 中国法定节假日，补班日按工作日计",
    cn_holidays: true,
    windows: [
      {days: [1, 2, 3, 4, 5], start: "00:00", end: "09:00"},
      {days: [1, 2, 3, 4, 5], start: "18:30", end: "24:00"},
      {days: [6, 7], start: "00:00", end: "24:00"},
    ],
  },
  weekend: {
    label: "仅周末与节假日",
    desc: "仅周六日全天与中国法定节假日允许推送，调休补班日不推送",
    cn_holidays: true,
    windows: [{days: [6, 7], start: "00:00", end: "24:00"}],
  },
  always: {
    label: "全天候",
    desc: "每天 24 小时均允许（仍受项目白名单与冷却/24 小时上限约束）",
    cn_holidays: true,
    windows: [{days: [1, 2, 3, 4, 5, 6, 7], start: "00:00", end: "24:00"}],
  },
  custom: {
    label: "自定义",
    desc: "自由组合星期与起止时段（结束早于开始即跨午夜，次日凌晨按前一天日类型判定）",
  },
};
const SESS_MAX_WIN = 8;
const ME_PUSH_POLL_MS = 60000, ME_ONBOARD_POLL_MS = 30000;
function mePushRefreshIfDue(nowMs = Date.now()) {
  if (!LIVE || !ME?.account || ACC.busy || ACC.load.me || POP) return false;
  const r = route();
  const onPush = r.kind === "me" && r.tab === "push";
  const onOnboard = r.kind === "home" && typeof showHomeOnboard === "function" && showHomeOnboard();
  if (!onPush && !onOnboard) return false;
  const last = ACC.at.me || 0;
  if (onOnboard) {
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
  if (d.mode === "pick" && !d.projects.size) return "选择「指定项目」时请至少勾选一个项目，或切回「关闭」";
  if (d.mode !== "off") {
    if (!d.windows.length && !d.cn_holidays) return "请至少添加一条允许时段，或开启「跟随中国法定节假日与调休」";
    for (let i = 0; i < d.windows.length; i++) {
      const w = d.windows[i];
      if (!w.days.length) return `第 ${i + 1} 条时段请至少选一天`;
      if (!/^\d{2}:\d{2}$/.test(w.start) || !/^\d{2}:\d{2}$/.test(w.end)) return `第 ${i + 1} 条时段的时间格式不对`;
      if (w.start === w.end) return `第 ${i + 1} 条时段的起止时间不能相同（全天请勾选「全天」）`;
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
    if (!(M.push || {}).set) { ACC.err = {k: "sess", m: "请先在上方配置个人推送通道"}; return render(false); }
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
    if (!(M.push || {}).set) { ACC.err = {k: "sess", m: "请先在上方配置个人推送通道"}; return render(false); }
    const err = sessValidate(d);
    if (err) { ACC.err = {k: "sess", m: err}; return render(false); }
    return accPost("push", {session: sessPayload(d)}, "sess", "me", j => { syncMyPush(j.push); ACC.sess = null; });
  }
}
function sessWinNote(w) {
  const allDay = w.start === "00:00" && w.end === "24:00";
  if (allDay) return "";
  if (w.end === "24:00" || (w.end === "00:00" && w.start !== "00:00")) return '<span class="sm mut">至当日午夜 24:00</span>';
  if (w.start > w.end) return `<span class="badge b-warn">跨午夜至次日 ${esc(w.end)}（按前一天日类型）</span>`;
  if (w.start === w.end) return '<span class="badge b-bad">起止时间不能相同</span>';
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
function sessionPushSec(M) {
  const P = M.push || {};
  if (!P.set) {
    return dSec("实验会话主动推送", `<p class="sm mut">配置上方推送通道后，可在此设置实验会话主动推送时段。</p>${accLine("sess")}`, helpTip("acc_sess_push"));
  }
  const st = P.session_status || {}, hs = st.holiday_status || {};
  const d = sessEnsure(M), preset = sessPresetOf(d), dis = ACC.busy ? "disabled" : "";
  const candProjs = [...new Set([...(M.admin ? (D.projects || []).map(p => p.id) : (M.own || [])), ...d.projects])];
  const dirty = JSON.stringify(sessPayload(d)) !== d.src;
  const q = P.session_quota || {};
  const qLimit = Number.isFinite(Number(q.limit)) && Number(q.limit) > 0 ? Number(q.limit) : (M.admin ? 100 : 30);
  const qUsed = Number.isFinite(Number(q.used)) && Number(q.used) >= 0 ? Number(q.used) : 0;
  const qCls = qUsed >= qLimit ? "b-bad" : qUsed >= Math.ceil(qLimit * 0.8) ? "b-warn" : "b-mute";
  const statusBar = `<div class="sess-bar"><span class="badge ${st.allowed ? "b-ok" : st.code === "muted" ? "b-warn" : "b-mute"}">${st.allowed ? "当前允许推送" : "当前拦截"}</span>
        <span>${esc(st.reason || "默认关闭")}</span>
        ${st.day_kind ? `<span class="badge b-mute">${esc(SESS_DAY_KIND[st.day_kind] || st.day_kind)}</span>` : ""}
        <span class="badge ${qCls}">24 小时已用 ${qUsed} / ${qLimit} 条</span></div>`;
  const holWarn = hs.warning && d.cn_holidays ? `<div class="sess-warn">${esc(hs.warning)}</div>` : "";
  const modeBtns = [["off", "关闭"], ["all", "全部本人项目"], ["pick", "指定项目"]].map(([k, label]) =>
    `<button type="button" role="radio" aria-checked="${d.mode === k}" class="${d.mode === k ? "on" : ""}" data-sess="mode" data-val="${k}" ${dis}>${label}</button>`).join("");
  const projPick = d.mode === "pick" ? `<div class="rg-tos sess-projs">${candProjs.length ? candProjs.map(pid =>
    `<label class="rg-to"><input type="checkbox" data-sessproj="${esc(pid)}"${d.projects.has(pid) ? " checked" : ""} ${dis}><span><b>${esc(pid)}</b>${D.projects?.find(p => p.id === pid)?.title ? ` <span class="sm mut">${esc(D.projects.find(p => p.id === pid).title)}</span>` : ""}</span></label>`).join("")
    : `<div class="sm mut">当前没有可勾选的项目（请先接入并登记项目）。</div>`}</div>` : "";
  const presetBtns = ["offwork", "weekend", "always", "custom"].map(k =>
    `<button type="button" role="radio" aria-checked="${preset === k}" class="${preset === k ? "on" : ""}" data-sess="preset" data-val="${k}" ${dis}>${esc(SESS_PRESETS[k].label)}</button>`).join("");
  const winRows = d.windows.map((w, i) => {
    const allDay = w.start === "00:00" && w.end === "24:00";
    const daysHtml = SESS_DAYS.map(([n, lb]) =>
      `<button type="button" class="sess-day${w.days.includes(n) ? " on" : ""}" aria-pressed="${w.days.includes(n)}" data-sess="day" data-idx="${i}" data-day="${n}" ${dis}>${lb}</button>`).join("");
    return `<div class="sess-win">
      <div class="sess-days" role="group" aria-label="第 ${i + 1} 条时段星期">${daysHtml}</div>
      <div class="sess-times">
        <label class="sess-all sm"><input type="checkbox" data-sessall="${i}"${allDay ? " checked" : ""} ${dis}> 全天</label>
        ${allDay ? `<span class="sm mut">00:00 – 24:00</span>`
          : `<input type="time" class="ain sess-tin" aria-label="第 ${i + 1} 条开始时间" data-sesstime="${i}:start" value="${esc(w.start)}" ${dis}><span class="sm mut">至</span><input type="time" class="ain sess-tin" aria-label="第 ${i + 1} 条结束时间" data-sesstime="${i}:end" value="${esc(w.end === "24:00" ? "00:00" : w.end)}" ${dis}>`}
        <span class="sess-note">${sessWinNote(w)}</span>
        <span class="sp"></span>
        <button type="button" class="btn mini-btn" data-sess="rm-win" data-idx="${i}" ${dis}>删除</button>
      </div></div>`;
  }).join("");
  const yearsNote = hs.years?.length ? `已内置 ${hs.years.join("、")} 年中国法定节假日数据。` : "已内置中国法定节假日数据。";
  const winsDetail = `<div class="field"><span>自定义时段（最多 ${SESS_MAX_WIN} 条，时区 ${esc(d.tz)}）</span>
        <div class="sess-wins">${winRows || '<div class="sm mut">当前无自定义时段（仅法定节假日允许时可留空）。</div>'}</div>
        <div class="row wrap" style="gap:8px;align-items:center;margin-top:4px">
          <button type="button" class="btn mini-btn" data-sess="add-win" ${d.windows.length >= SESS_MAX_WIN || ACC.busy ? "disabled" : ""}>+ 添加时段</button>
          <span class="sm mut">${d.windows.length} / ${SESS_MAX_WIN} 条</span>
        </div></div>
      <label class="rg-to sess-hol"><input type="checkbox" data-sesshol${d.cn_holidays ? " checked" : ""} ${dis}><span><b>跟随中国法定节假日与调休</b><div class="sm mut">法定节假日全天允许推送，调休补班日按工作日规则计算。${esc(yearsNote)}</div></span></label>`;
  const winFoldOpen = preset === "custom" || !!ACC.sessWinOpen || ACC.err?.k === "sess";
  const winSection = preset === "custom"
    ? winsDetail
    : `<details class="dfold sess-fold" data-sessfold${winFoldOpen ? " open" : ""}>
        <summary><span class="sm">查看 / 微调具体时段</span><span class="sm mut">（${d.windows.length} 条规则 · 时区 ${esc(d.tz)}；修改任意项自动切换为自定义）</span></summary>
        <div class="sess-fold-body">${winsDetail}</div>
      </details>`;
  const schedArea = d.mode === "off" ? "" : `<div class="sess-block">
      <div class="field"><span>推送时段预设</span><div class="seg form-seg sess-seg" role="radiogroup" aria-label="推送时段预设">${presetBtns}</div>
        <div class="sm mut sess-preset-sum">${esc(SESS_PRESETS[preset].desc)}${preset !== "custom" ? `（时区 ${esc(d.tz)}）` : ""}</div></div>
      ${winSection}
    </div>`;
  const saveDis = !P.set || ACC.busy ? "disabled" : "";
  return dSec("实验会话主动推送", `${statusBar}${holWarn}
    <div class="aform sess-form">
      <div class="field"><span>允许推送的项目</span><div class="seg form-seg" role="radiogroup" aria-label="允许推送的项目">${modeBtns}</div>
        <div class="sm mut">仅作用于实验会话主动发起的推送，不影响主机掉线、租期等系统运维告警；每项目 10 分钟冷却 1 条，24 小时上限 ${M.admin ? "100" : "30"} 条。</div>
        ${projPick}</div>
      ${schedArea}
      <div class="row wrap" style="gap:8px;align-items:center">
        <button type="button" class="btn pri" data-sess="save" ${saveDis}>${ACC.busy ? "保存中…" : "保存规则"}</button>
        ${dirty ? '<span class="sm mut">有未保存修改</span>' : ""}
        <span class="sm mut">只更新此卡片规则，不改动上方推送密钥；上方「测试推送」不受时段限制。</span>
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
    if (low.startsWith(pref)) return "检测到完整 Bark 链接：保存时将自动提取设备 key";
    return `注意：链接域名与当前生效地址（${srv}）不一致，保存将被拦截，请只填域名后的设备 key`;
  }
  if (/[\s/?#]/.test(s)) return "注意：设备 key 不能含 /、?、# 或空白，请只填域名后的随机字符段";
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
  const cats = Array.isArray(P.cats) && P.cats.length ? P.cats : pushCatsFor(!!M.admin);
  const sameSet = !!(P.set && P.kind === kind);
  const hasSecret = bark ? !!P.encrypted : !!P.token;
  const dr = open ? pushDraft(kind) : {key: "", secret: "", clear: false};
  const clearOn = !!(sameSet && hasSecret && dr.clear);
  const curSrv = (sameSet && P.server) ? P.server : PUSH_DEF_SERVERS[kind];
  const customSrvNote = sameSet && P.server && P.server !== PUSH_DEF_SERVERS[kind]
    ? `<div class="sm mut">当前自建地址 <code>${esc(P.server)}</code> 将自动保留。</div>` : "";
  const b = (act, title) => `<button class="btn" data-acc="${act}" ${ACC.busy ? "disabled" : ""}>${title}</button>`;
  const guideSteps = bark
    ? `<ol class="push-guide-ol">
        <li>在 iPhone App Store 下载 Bark App 并打开，允许通知权限；</li>
        <li>首页会显示类似 <code>https://api.day.app/AbCdEf123456/...</code> 的地址，<b>只复制域名后那一段随机字符（如 <code>AbCdEf123456</code>）</b>填到下方「推送密钥」（若误贴同服完整链接，保存时会自动提取设备 key）；</li>
        <li>下方「加密密钥」<b>一般直接留空即可</b>；如需端到端加密，在 Bark 顶部「推送加密」开启后把 16 / 24 / 32 位密钥贴过来。</li>
      </ol>`
    : `<ol class="push-guide-ol">
        <li>安卓 / 多端安装 <b>ntfy App</b>，点右下角 <code>+</code> 订阅一个<b>不易被猜到的随机主题名</b>（如 <code>labmon-alice-9x4k</code>）；</li>
        <li>把<b>完全相同的主题名</b>填到下方「主题」框；</li>
        <li>使用官方公开服（<code>ntfy.sh</code>）时，「访问令牌」<b>留空即可</b>（仅自建鉴权服才需要填）。</li>
      </ol>`;
  const guide = `<div class="push-guide" data-push-guide="${bark ? "bark" : "ntfy"}">
    <div class="push-guide-hd"><b>${bark ? "Bark 拿值步骤（iOS）" : "ntfy 拿值步骤（安卓 / 多端）"}</b>
      <a class="push-guide-more" href="${esc(DH.help("faq"))}" data-help-go="faq" data-help-deep="push">查看图文配置步骤 →</a></div>
    ${guideSteps}
  </div>`;
  const keyPh = sameSet ? "已保存，留空保持不变" : bark ? "只填域名后那段 key，如 AbCdEf123456" : "填入与 App 相同的随机主题名，如 labmon-alice-9x4k";
  const secPh = clearOn ? "已勾选清除，保存后将移除" : sameSet ? (hasSecret ? "已保存，留空保持不变" : "未设置，留空即可") : bark ? "日常可留空；开启加密时填 16 / 24 / 32 位密钥" : "公开服 ntfy.sh 留空即可；自建鉴权服选填";
  const clearBox = sameSet && hasSecret
    ? `<label class="pop-ck"><input type="checkbox" data-pushclear${clearOn ? " checked" : ""} ${ACC.busy ? "disabled" : ""}><span>${bark ? "清除已保存的加密密钥（改为明文推送）" : "清除已保存的访问令牌"}</span></label>` : "";
  const urlHint = bark ? pushBarkUrlHint(dr.key, curSrv) : "";
  const edit = popConfirm(b("push", P.set ? "更换推送配置" : "设置推送"), open, open ? `<div class="aform acc-pop-form push-pop-form">
    <div class="field"><span>推送方式</span><div class="seg form-seg" role="radiogroup" aria-label="推送方式">
      <button type="button" role="radio" aria-checked="${bark}" class="${bark ? "on" : ""}" data-pushkind="bark">Bark</button>
      <button type="button" role="radio" aria-checked="${!bark}" class="${!bark ? "on" : ""}" data-pushkind="ntfy">ntfy</button>
    </div></div>
    ${guide}
    <label>${bark ? "推送密钥（必填）" : "主题（必填）"}<input id="acpushkey" class="ain" type="password" data-pushf="key" value="${esc(dr.key || "")}" placeholder="${esc(keyPh)}" autocomplete="off"></label>
    ${bark ? `<div class="sm mut push-url-hint" id="acpushhint">${esc(urlHint)}</div>` : ""}
    <label>${bark ? "加密密钥（可选，一般留空）" : "访问令牌（可选，公开服留空）"}<input id="acpushsecret" class="ain" type="password" data-pushf="secret" value="${esc(clearOn ? "" : (dr.secret || ""))}" placeholder="${esc(secPh)}" autocomplete="off" ${clearOn ? "disabled" : ""}></label>
    ${clearBox}${customSrvNote}
    <p class="sm mut">保存后可点「测试推送」验证手机能否收到（测试推送不受类别开关静音影响）。</p></div>
    ${accLine("pop")}` : "", accGo("pushgo", name, "保存"), true);
  const rm = P.set || P.error ? popConfirm(b("pushrm", "删除推送配置"), popIs("acc-pushrm", name),
    `<div class="rn-note">删除这份配置后，看板停止向这个目标推送。</div>${accLine("pop")}`, accGo("pushrmgo", name, "删除", true)) : "";
  const mutedSet = new Set(P.mute || []);
  const mutedNames = (P.mute || []).map(id => cats.find(c => c.id === id)?.label || id);
  const catCard = P.set ? `<div class="push-cats">
    <div class="push-cats-hd"><b>接收推送类别</b><span class="sm mut">${mutedNames.length ? `已关闭类别：${mutedNames.map(esc).join("、")}` : "已开启全部可选推送类别"}</span></div>
    <div class="rg-tos">${cats.map(c =>
      `<label class="rg-to"><input type="checkbox" data-pushcat="${esc(c.id)}"${!mutedSet.has(c.id) ? " checked" : ""} ${ACC.busy ? "disabled" : ""}><span><b>${esc(c.label)}</b><div class="sm mut">${esc(c.desc)}</div></span></label>`).join("")}</div>
  </div>` : `<div class="sm mut" style="margin-top:6px">配置推送通道后，可在此直接开关各类推送通知。</div>`;
  const sessOffNudge = P.set && sessModeOf(P) === "off"
    ? `<div class="sess-nudge${ACC.msg?.k === "push" ? " hi" : ""}" role="status">
        <div class="sess-nudge-txt"><b>顺手开启「实验会话主动推送」？</b><span class="sm mut">下方开关当前为关闭，AI 遇阻塞或需你确认时不会发手机提醒。</span></div>
        <div class="row wrap sess-nudge-acts">
          <button type="button" class="btn pri mini-btn" data-sess="quick-all" data-preset="offwork" ${ACC.busy ? "disabled" : ""}>一键开启全部本人项目（非工作时间）</button>
          <button type="button" class="btn mini-btn" data-sess="quick-all" data-preset="always" ${ACC.busy ? "disabled" : ""}>全天开启</button>
        </div></div>` : "";
  return dSec("推送", `<div class="row wrap account-push"><span class="account-target">${P.set ? esc(P.target) : "还没设置推送"}</span>
    ${edit}${P.set ? b("pushtest", "测试推送") : ""}${rm}</div>${catCard}${P.error ? `<div class="rn-err">${esc(P.error)}</div>` : ""}${accLine("push")}${sessOffNudge}`, helpTip("acc_push"));
}
function recentPushSec(M) {
  const f = {cat: "notify", to: M.name};
  const note = `<span class="sm mut">最近 5 条发给本账号的推送（保留 30 天）</span>`;
  return dSec("最近推送", recSlice(f, 5, "最近还没有推给你的记录。", {
    hideTo: true,
    hideHost: true,
    moreHref: "#/log?cat=notify",
    moreLabel: "查看全部 →",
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
// 接入主机 AI 提示词选项定义（#690 U3b、#754）：精简为「个人电脑 / 外部服务器（临时租借 | 固定服务器）」，全站唯一真相源
const AI_HOST_GROUPS = [
  {id: "personal", label: "个人电脑"},
  {id: "server", label: "外部服务器"},
];
const AI_SERVER_TYPES = [
  {id: "server_temp", label: "临时租借（默认）"},
  {id: "server_fixed", label: "固定服务器"},
];
const AI_HOST_SCENES = {
  personal: {id: "personal", desc: "个人 Mac / Windows / Linux / WSL2：AI 会逐项确认系统、防卡顿上限与工作目录，默认使用客户端直连（无需开放 SSH 端口）。"},
  server_temp: {id: "server_temp", desc: "临时租借的外部服务器：AI 会逐项确认连通方式（SSH 公钥授权或客户端直连）、租期到期时间与工作目录，并自动开启临期保护。"},
  server_fixed: {id: "server_fixed", desc: "长期固定使用的外部服务器：AI 会逐项确认连通方式、是否属实验室共享盘主机以及工作目录与资源上限。"},
};
const _boardBaseUrl = () => typeof location !== "undefined" ? new URL(".", location.href).href : "";
// 向用户提问确认时的跨客户端可点击选择题工具引导（#842）：aiOnboardPrompt 的 setup / project / host 共用唯一短句
const AI_QA_TOOL_HINT = "向我提问确认时，若当前客户端提供可点击选择题工具（如 Antigravity 的 `ask_question`、Claude Code 的 `AskUserQuestion`、Codex 的 `request_user_input`），请直接调用该工具弹出选项让我点选（推荐项放第一位），避免只发大段纯文本问题列表；若无此类 GUI 工具（如纯终端 CLI），再退回简短编号文字提问。";

// 复制给 AI 的统一提示词生成函数（#655、#690 U3b、#754、#822、#842、#1184）：全站唯一实现，按 opts.kind 覆盖上手安装（setup）、接入主机（host）、登记新项目（project）、Colab 池主接入（colab）与 Colab 共享池成员使用（colab_member）；
// 绝不附带口令、设置码、令牌或私钥，具体执行细节以 lab-experiments skill 为准
function aiOnboardPrompt(base, entry, opts = {}) {
  const b = String(base || "").trim().replace(/\/+$/, "");
  const lanUrl = String(opts?.lanUrl || "").trim().replace(/\/+$/, "");
  const pubUrl = String(opts?.publicUrl || "").trim().replace(/\/+$/, "");
  const hasDual = !!(lanUrl && pubUrl && lanUrl !== pubUrl);
  const urlPart = hasDual
    ? `（看板内网：${lanUrl}；公网：${pubUrl}）`
    : (b ? `（看板地址：${b}）` : "");
  const peerLan = lanUrl || String(opts?.peerBase || "").trim().replace(/\/+$/, "");
  const hasCa = opts?.hasCa != null
    ? (!!opts.hasCa && (entry !== "public" || /^https:\/\//i.test(peerLan)))
    : (entry !== "public");
  const caPart = hasCa ? "；内网自签 HTTPS 时请先让我在已登录浏览器下载本地 CA 公钥证书（labmon-ca.crt），再通过 --ca-file / -CaFile 传入（勿在未登录终端直接 curl 看板下载）" : "";
  const caBrowserExtra = (opts?.lanUrl || opts?.publicUrl || opts?.hasCa != null) && hasCa
    ? "（首次在浏览器打开内网看板若遇自签 HTTPS 安全警告，点「高级 → 继续访问」即可）" : "";
  const kind = opts?.kind || "setup";
  const projectScope = ONBOARD.projectRule + "不要每个实验单独建项目。请先确认我是否已有同课题项目，已有就直接用 `--project <已有id>` 复用。";

  if (kind === "colab_drive_setup") {
    const pid = String(opts?.poolId || "").trim() || "colab:<你的账号>";
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? `（${label}）` : "";
    const poolRoot = String(opts?.poolRoot || "").trim();
    const rootShow = poolRoot || "labmon_pool";
    const driveSetupCmd = poolRoot
      ? `labmon colab drive-setup --pool ${pid} --pool-root ${poolRoot} --json`
      : `labmon colab drive-setup --pool ${pid} --json`;
    const isSyncOnly = !!opts?.shareReady && !opts?.autoSyncReady;
    const isUpgrade = !!opts?.upgradeRequired;
    const goalLine = isUpgrade
      ? `请帮我升级本机 Colab 供给端并体检配置 Colab 池 \`${pid}\`${labelPart} 的 Google Drive 目录共享与自动同步${urlPart}：`
      : isSyncOnly
        ? `请帮我为 Colab 池 \`${pid}\`${labelPart} 补齐 Google Drive 自动同步配置（开跑前预拉输入、运行中存断点、结束后自动回传产物与完整日志）${urlPart}：`
        : `请帮我检查并配通 Colab 池 \`${pid}\`${labelPart} 的 Google Drive 目录共享与自动同步${urlPart}：`;
    const step2Line = isSyncOnly
      ? `2. 完成本机纯 Python Google Drive 登录：运行 \`labmon colab drive-login\` 完成 Drive-only 授权（无需安装外部同步工具；本机未配客户端时会自动拉取看板团队配置，个人凭据仅 0600 保存在本机绝不上传看板）。提示我：首次浏览器授权如出现 Google 未验证应用警告，点左下角「高级 → 转至应用（不安全）→ 继续」即可，仅首次需要，后续长期免重复确认。${AI_QA_TOOL_HINT}`
      : `2. 完成本机纯 Python Google Drive 登录并体检：先运行 \`labmon colab drive-login\` 完成 Drive-only 授权（本机未配客户端时自动拉取看板团队桌面 OAuth 配置；若两端均未配置，提醒管理员在看板 \`#/colab\` 顶部配置一次或用 \`--client-file\` 导入自建桌面 JSON），再运行 \`${driveSetupCmd}\` 验证目录共享与全自动同步一次就绪。提示我：首次浏览器授权如出现 Google 未验证应用警告，点左下角「高级 → 转至应用（不安全）→ 继续」即可，仅首次需要，后续长期免重复确认。${AI_QA_TOOL_HINT}`;
    const step3Line = isUpgrade
      ? `3. 重装常驻守护并核验：运行 \`labmon colab host install --pool ${pid}\` 重装本机常驻守护使新版生效，再运行 \`labmon colab host status --pool ${pid} --json\` 确认守护在线且 \`drive_share_ready: true\` 与 \`drive_sync_ready: true\`，并顺带运行 \`labmon colab sync --scan-drive --pool-root ${rootShow}\` 刷新云盘空间分布。`
      : isSyncOnly
        ? `3. 体检并重启守护核验：运行 \`${driveSetupCmd}\` 确认 \`drive_share_ready: true\` 且 \`drive_sync_ready: true\`，再运行 \`labmon colab host install --pool ${pid}\` 更新常驻守护并用 \`labmon colab host status --pool ${pid} --json\` 验证；随后可顺带运行 \`labmon colab sync --scan-drive --pool-root ${rootShow}\` 刷新空间分布。`
        : `3. 核验守护与空间分布：确认 \`drive_share_ready: true\` 与 \`drive_sync_ready: true\` 后，运行 \`labmon colab host status --pool ${pid} --json\` 核验常驻守护，并顺带运行 \`labmon colab sync --scan-drive --pool-root ${rootShow}\` 刷新云盘空间分布。`;
    return [
      goalLine,
      "",
      `1. 检查版本与现状：先运行 \`labmon update\` 确认本机命令行与 \`lab-experiments\` skill 为最新版，然后读 \`lab-experiments\` skill 的 \`colab.md\`，并运行 \`labmon colab host status --pool ${pid} --json\` 查看当前供给端与 Drive 体检状态。`,
      step2Line,
      step3Line,
      "4. 安全边界：绝不要向我索要看板口令、设置码、供给端令牌、Google 账号密码或任何私钥内容；所有登录与授权均由我本人在本机完成。",
    ].join("\n");
  }

  if (kind === "colab") {
    const pid = String(opts?.poolId || "").trim() || "colab:<你的账号>";
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? `（${label}）` : "";
    const poolRoot = String(opts?.poolRoot || "").trim();
    const rootShow = poolRoot || "labmon_pool";
    const driveSetupCmd = poolRoot
      ? `labmon colab drive-setup --pool ${pid} --pool-root ${poolRoot} --json`
      : `labmon colab drive-setup --pool ${pid} --json`;
    return [
      `请帮我把个人 Google Colab 供给端接入 labmon 看板${urlPart}，目标 Colab 池为 \`${pid}\`${labelPart}：`,
      "",
      `1. 更新命令行与 skill：先运行 \`labmon update\` 确认本机命令行与 \`lab-experiments\` skill 为最新版（若尚未安装或未登录，先帮我安装${caPart}并停下来让我本人在终端运行 \`labmon login\`）；然后读已安装的 \`lab-experiments\` skill（\`SKILL.md\` 与 \`colab.md\`）。`,
      "2. 检测并安装 `google-colab-cli`（最低要求 `>= 0.8.0`，推荐最新）：检查本机是否已有 `colab` 命令及版本（`colab --version`），缺失时按当前操作系统帮我安装 `google-colab-cli`，若低于 `0.8.0` 先征得我同意再运行 `pip install -U google-colab-cli`（或 `pipx upgrade google-colab-cli`）升级（勿静默自动升级），并停下来引导我本人完成一次 Google OAuth 登录（`colab login`）；绝不要向我索要 Google 账号密码或 OAuth 凭据。",
      `3. 纯 Python Google Drive 授权与体检（零外部同步依赖、一步到位）：\`google-colab-cli\` 仅管 Colab 算力，Drive 目录共享与全自动三段同步统一走纯 Python Drive-only OAuth（只申请 \`drive\` 权限，凭据以 \`0600\` 留在 \`~/.config/labmon/drive_oauth.json\` 绝不上传看板，VM 仅在内存消费短寿命 \`access_token\`）。引导我本人在终端运行 \`labmon colab drive-login\`（自动发现本机 \`~/.config/labmon/drive_oauth_client.json\` 或看板团队配置；首次浏览器授权如出现 Google 未验证应用警告，提示我点左下角「高级 → 转至应用（不安全）→ 继续」即可，仅首次需要，后续长期免重复确认），再运行 \`${driveSetupCmd}\` 一次性完成池目录共享、撤权与远端 VM 全自动三段同步体检；若需开启「切单/释卡前要求确认 Google Drive 同步完成」，通过 \`POST /api/colab/pools/${pid}/config\`（或池编辑抽屉）开启，应急补传用 \`labmon colab drive push-out --out-dir <租约out目录> --log <日志路径> --ckpt-dir <断点目录> --run-id <instance_id> --attempt-id <attempt_id>\`（统一池租约 \`LABMON_OUT_DIR\` 与 \`work/\` 平级而非 \`<base-dir>/output\`，严禁向 VM 导出 \`refresh_token\`）。Drive 暂未就绪时先完成算力供给端接入，不阻塞算力使用。${AI_QA_TOOL_HINT}`,
      `4. 领取受限供给端令牌（零明文粘贴）：在本机运行 \`labmon colab host token --pool ${pid} --save\`，自动走我已登录的 labmon 会话领取受限供给端令牌并以 \`0600\` 权限落盘；严禁要求我贴明文令牌、看板口令、设置码或任何私钥，也不要用工具读取或打印令牌文件内容。`,
      `5. 安装本机常驻守护并完成验收：运行 \`labmon colab host install --pool ${pid}\` 安装本机常驻守护，再运行 \`labmon colab host status --pool ${pid} --json\` 确认守护在线与 Drive 分级体检结果（\`drive_scope_level\` / \`drive_share_ready\` / \`drive_sync_ready\`），且看板 \`#/colab\` 显示本机供给端在线；若同时开启了收尾同步保护，顺带确认 \`effective_require_drive_sync\` 为 \`true\` 且 \`labmon colab sync --scan-drive --pool-root ${rootShow}\` 空间摘要可刷新。`,
    ].join("\n");
  }

  if (kind === "colab_member") {
    const pid = String(opts?.poolId || "").trim() || "colab:<池主>";
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? `（${label}）` : "";
    const member = String(opts?.member || "").trim() || "<成员>";
    const poolRoot = String(opts?.poolRoot || "").trim();
    const hasDrive = typeof opts?.hasDrive === "boolean" ? opts.hasDrive : !!poolRoot;
    const rootShow = poolRoot || "labmon_pool";
    const steps = [
      `检查客户端与 skill：确认本机已安装并登录 \`labmon\`（若旧版先运行 \`labmon update\`，未安装先帮我装好${caPart}，未登录时停下来让我本人在终端运行 \`labmon login\`；绝不要向我索要看板口令、设置码、令牌或任何私钥），然后读已安装的 \`lab-experiments\` skill（\`SKILL.md\` 与 \`colab.md\`）。`,
      `自动发现可用池、待接受邀请与个人共享目录：先运行 \`labmon colab pools --json\` 查看可用池（\`pools\`，重点核对 \`drive_sync_ready\` 与 \`my_drive\`）与待接受邀请（\`invitations\`）。若尚未加入 \`${pid}\`，停下来请我本人在看板 \`#/colab\` 确认本人 Google 邮箱并点击接受邀请；加入后直接从返回结果的 \`my_drive\` 自动读取共享目录 \`folder_id\` 与授权状态（绝不要让我手抄 \`folder_id\`，也不要向池主索要 OAuth 凭据）。`,
      `核对课题项目并按 AI 优先主流程跑实验：${projectScope}默认按以下四步闭环执行，开卡、三段自动同步、热卡复用与空闲释卡均由池主供给端自动完成：① 若需上传轻量源码与配置，运行 \`labmon colab drive push ${pid} --project <proj> ./src\`（仅传轻量源码与配置；数据集、底座权重等大资产请优先投轻量 CPU/低耗卡任务在 Colab VM 内网直接下载或构建落盘 Drive；热卡增量环境用 \`python3 -m venv --system-site-packages .venv\` 隔离并复用自动注入的 \`PIP_CACHE_DIR=/tmp/labmon/pip-cache\`，不改全局 Python）；② 运行 \`labmon queue new ${pid} jobs.txt --project <proj>\` 与 \`labmon queue add ${pid} jobs.txt --project <proj> --line '...'\` 投放任务（行尾支持 \`gpu=\`、\`high_mem=\`、\`timeout_min=\`、\`max_cu=\` 及 \`drive=<相对子目录>\` / \`drive=none\` / \`pull=none\`）；③ 用 \`labmon wait\` 盯进度（计算结束后自动等待产物与完整日志确认，并直接返回 \`fetch_command\`，实时日志用 \`labmon queue log\`）；④ 结束后直接运行返回的 \`labmon colab drive fetch ${pid} --project <proj> --job <编号> --dst ./results\` 取回产物与完整日志（如需按子目录直接拉取，运行 \`labmon colab drive pull --local --pool ${pid} --src projects/<proj>/<子目录> --dst ./results\`）。`,
    ];
    if (hasDrive || opts?.driveShareReady || opts?.autoSyncReady) {
      steps.push(
        `个人共享目录与本机 Drive 登录：我的源码、断点与产物位于个人共享目录 \`${rootShow}/users/${member}/projects/<proj>/\`（公共只读资产在 \`${rootShow}/shared/\`）。首次使用 \`labmon colab drive push\` / \`fetch\` / \`ls\` 前，先引导我本人在终端运行一次 \`labmon colab drive-login\`（自动拉取看板团队桌面 OAuth 客户端，凭据 0600 留在本机；首次浏览器授权如出现 Google 未验证应用警告，点左下角「高级 → 转至应用（不安全）→ 继续」即可，仅首次需要，后续长期免重复确认），也可通过看板任务页或 Drive 网页链接人工查看。Drive 暂时不可用时继续处理不依赖 Drive 的算力排队步骤。`,
      );
    } else {
      steps.push(
        `结果取回与异常降级：加入后若池主已配置 Drive 自动同步，可直接通过 \`labmon colab pools --json\` 发现本人 \`my_drive\` 目录，本机运行一次 \`labmon colab drive-login\` 后即可按 \`labmon colab drive push\` / \`fetch\` / \`ls\` 或看板网页链接取回结果；Drive 尚未就绪时不影响正常使用算力池排队。`,
      );
    }
    return [
      `请帮我在当前课题项目里按需使用共享 Colab 算力池 \`${pid}\`${labelPart}${urlPart} 跑实验（无需把现有实验全量迁移过来）：`,
      "",
      "先说明权限边界：我是该共享池的普通成员，**无需安装 `google-colab-cli`、也无需启动本机供给端**；接受邀请和自动接收个人 Drive 目录共享时由我本人在看板确认 Google 邮箱，池主凭据绝不跨人共享。",
      "",
      ...steps.map((s, i) => `${i + 1}. ${s}`),
    ].join("\n");
  }

  if (kind === "project") {
    return [
      `请帮我把当前课题接入 labmon 看板${urlPart}：`,
      "",
      "1. 检查客户端：确认本机已安装并登录 `labmon`（未安装先装好并提示我本人运行 `labmon login`，绝不要向我索要口令、设置码、令牌或私钥）；读已安装的 `lab-experiments` skill（SKILL.md）。",
      `2. 核对项目与算力：${projectScope}运行 \`labmon host list\` 查看我可用的服务器、共有算力池与个人主机，按项目需求与我确认目标算力及目录位置。${AI_QA_TOOL_HINT}`,
      "3. 首次登记：课题尚未登记时，按 skill 生成配置，运行 `labmon check` 校验，再由命令行登记到看板，不在网页手动建项目。",
      "4. 规范跑实验：后续实验全部按 skill 经 labmon 排队并用 `labmon wait` 盯进度，不再绕过 labmon 直接上卡。",
    ].join("\n");
  }

  if (kind === "host") {
    const scene = Object.prototype.hasOwnProperty.call(AI_HOST_SCENES, opts?.scene) ? opts.scene : "auto";
    const sceneQuestions = {
      auto: "请先问清楚我要接入的是「个人电脑」还是「外部服务器（临时租借 / 固定服务器）」，再按机器类型逐项交互式向我提问确认连通方式（免开 SSH 的客户端直连或 SSH 零私钥公钥授权）、租期到期时间（`--until`）或防卡顿资源上限、以及工作目录（WSL2 放在 Linux ext4 盘）。",
      personal: "目标机器是我的个人电脑。请先逐项向我交互式提问确认（不要让我一次性手填所有参数）：① 操作系统（Mac / Windows / Linux / WSL2）；② 是否需要配置防卡顿 CPU/内存/显存上限；③ 工作目录（WSL2 放在 Linux ext4 盘，不要放 `/mnt/c` 等 Windows 9p 盘）。确认后默认采用免开 SSH 的客户端直连（`labmon host add --transport agent`）完成接入。",
      server_temp: "目标机器是临时租借的外部服务器。请先逐项向我交互式提问确认（不要让我一次性手填所有参数）：① 连通方式（SSH 零私钥专用 Ed25519 公钥授权，或免开 SSH 的客户端直连）；② 租期到期时间（登记 `--until` 开启临期提醒与到期前不放跑不完长任务的截止准入）；③ 工作目录。确认后再执行接入。",
      server_fixed: "目标机器是长期使用的固定外部服务器。请先逐项向我交互式提问确认（不要让我一次性手填所有参数）：① 连通方式（SSH 零私钥专用 Ed25519 公钥授权，或免开 SSH 的客户端直连）；② 是否属于实验室共享盘主机（若需并入共享域或共有算力池，请提示由管理员在看板配置，客户端直连主机不可入池）；③ 工作目录与资源上限。确认后再执行接入。",
    }[scene];
    return [
      `请帮我把一台算力主机接入 labmon 看板${urlPart}：`,
      "",
      "1. 确认环境：检查本机 `labmon --version` 与 `labmon skill status`（未安装或未登录时先帮我安装" + caPart + "，并停下来让我本人在终端运行 `labmon login`）。读已安装的 `lab-experiments` skill（SKILL.md）。",
      `2. 交互式确认信息：${sceneQuestions}${AI_QA_TOOL_HINT}`,
      "3. 自动完成接入与自检：全部确认后，按 skill 与 `labmon host` 命令自动完成主机接入、连通测试与 worker 拉起，确认 `labmon host list` 中状态正常。",
      "4. 安全边界：绝不要向我索要看板口令、设置码、令牌或任何 SSH 私钥（我会自己保留私钥并在终端完成授权）。",
    ].join("\n");
  }

  const extraBits = [];
  const pools = Array.isArray(opts?.pools) ? opts.pools.filter(Boolean) : [];
  const hosts = Array.isArray(opts?.hosts) ? opts.hosts.filter(Boolean) : [];
  const rps = Array.isArray(opts?.rootPrefixes) ? opts.rootPrefixes.filter(x => x?.prefix) : [];
  if (pools.length) extraBits.push(`已开通共有算力池：${pools.join("、")}`);
  if (hosts.length) extraBits.push(`已分配主机：${hosts.join("、")}`);
  if (rps.length) extraBits.push(`目录围栏：${rps.map(r => `${r.label || r.target} 限 ${r.prefix}${r.require_child ? "/<项目>/" : "/"}`).join("；")}`);
  const sshHost = opts?.sshHost || null;
  const sshInfo = sshHost ? parseSshTarget(sshHost.ssh, sshHost.port, sshHost.id) : null;
  const sshNote = sshInfo
    ? `上传代码优先使用上面已验通的 SSH 入口/别名（如 \`${sshInfo.alias}\` 或我本机已有可用别名；私钥留在本机，绝不读取或粘贴私钥内容）。`
    : "上传代码沿用本机已配好的 SSH 连接即可（绝不向我索要或读取私钥内容）。";
  const scopeNote = extraBits.length ? `（${extraBits.join("；")}）` : "";
  const steps = [
    "安装：按当前操作系统（macOS / Linux / Windows），从 https://github.com/SmallSpider0/labmon-open 把 labmon 装进独立虚拟环境，配置上面的看板地址" + caPart + caBrowserExtra + "，并同步 lab-experiments skill；确认 `labmon --version` 和 `labmon skill status` 正常。",
    "停下来让我登录：提示我本人在终端运行 `labmon login`。绝不要向我索要看板口令、设置码、令牌或任何 SSH 私钥内容，我也不会把私钥内容发给你。",
  ];
  if (sshInfo) {
    const userClause = sshInfo.user ? `、User \`${sshInfo.user}\`` : "";
    steps.push(
      `配置连服务器的 SSH（目标：${sshHost.label || sshHost.id}，\`${sshInfo.raw}\`，端口 ${sshInfo.port}，推荐别名 \`${sshInfo.alias}\`）：`
      + `先检查别名 \`${sshInfo.alias}\` 或本机现有 SSH 配置是否已能免密连通该主机，若已可用则直接沿用该已验通的别名/连接方式并跳过私钥配置（不要假设 \`${sshInfo.alias}\` 必然存在）；`
      + "未配置时只向我询问管理员私下发来的固定 SSH 私钥文件在本机的保存路径（红线：绝不要生成新密钥，绝不要要求我粘贴私钥内容，也绝不要用工具读取或打印私钥文件内容）；"
      + `确认路径后保留已有私钥原路径（若私钥已在 \`~/.ssh/\` 下切勿移动或重命名以免破坏其他连接；仅当其位于下载/临时目录且为专用固定私钥时才可移入 \`~/.ssh/${sshInfo.keyFile}\`），`
      + "按当前操作系统确保目录与该私钥文件仅本人可读（macOS / Linux：`mkdir -p ~/.ssh && chmod 700 ~/.ssh && chmod 600 <私钥路径>`；原生 Windows PowerShell：`New-Item -ItemType Directory -Force \"$env:USERPROFILE\\.ssh\" | Out-Null` 后 `icacls \"<私钥路径>\" /inheritance:r /grant:r \"$($env:USERNAME):(R)\"`），"
      + `写入 \`~/.ssh/config\`（Host \`${sshInfo.alias}\`、HostName \`${sshInfo.host}\`、Port ${sshInfo.port}${userClause}、IdentityFile 指向上述确认的私钥路径、IdentitiesOnly yes、ServerAliveInterval 60；macOS / Linux 加 \`ControlMaster auto\` / \`ControlPath ~/.ssh/cm-%r@%h:%p\` / \`ControlPersist 15m\`，原生 Windows 严禁写 \`ControlMaster\` 类选项），`
      + `最后执行 \`ssh ${sshInfo.alias} "echo ok"\` 验通（若遇 \`REMOTE HOST IDENTIFICATION HAS CHANGED\` 先跑 \`ssh-keygen -R "${sshInfo.hostKeySpec}"\` 清旧指纹再试）。`,
    );
  }
  steps.push(
    `接入项目：我登录后，读已安装的 \`lab-experiments\` skill（SKILL.md），运行 \`labmon host list\` 看我能用的服务器和共有算力池${scopeNote}，再按 skill 接入当前课题。${projectScope}代码怎么上传、任务交到哪里都以 skill 为准；${sshNote}${AI_QA_TOOL_HINT}`,
    "以后只经 labmon 跑实验：清理项目里原有的直连 SSH 跑实验脚本、`nohup`/`tmux` 后台跑法、自管 GPU 保活脚本和相关旧说明；之后所有实验按 skill 经 labmon 排队，不再绕过 labmon 直接上卡。命令行提示客户端或 skill 落后时，自己运行 `labmon update`。",
  );
  return [
    `请帮我在这台电脑上安装 labmon，并用它接入当前课题${urlPart}：`,
    "",
    ...steps.map((s, i) => `${i + 1}. ${s}`),
  ].join("\n");
}

// 三类算力（共有池 / 共享主机 / Colab 池）统一「复制给 AI」提示词与按钮唯一实现（#1377）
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
    return model ? `${model}${memG > 0 ? `（${memG}G）` : ""}` : `${gs.length} 张 GPU${memG > 0 ? `（${memG}G）` : ""}`;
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
    bits.push(`${cpuTxt} 核 CPU`);
  }
  if (ramG > 0) bits.push(`${Math.round(ramG)}G 内存`);
  return bits.join(" · ");
}

function computeAiPrompt(kind, target, opts = {}) {
  const k = kind === "shared_host" || kind === "colab" ? kind : "pool";
  const hw = String(opts?.hwSummary || "").trim();
  if (k === "pool") {
    const pid = String(target?.host_id || target?.id || "").trim() || "pool:default";
    const label = String(target?.label || "").trim();
    const labelPart = label && label !== pid ? `（${label}）` : "";
    const hwPart = hw ? `，硬件：${hw}` : "";
    return [
      `当前可用共有算力池 \`${pid}\`${labelPart}${hwPart}，请结合排队情况和任务需求按需把适合的实验排进这个池，不必把已有实验全迁过来。`,
      `1. 已登录且已登记项目时，直接按 \`lab-experiments\` skill 往 \`${pid}\` 排队并用 \`labmon wait\` 盯进度。`,
      "2. 若本机尚未安装/登录 `labmon` 或课题尚未登记，按 `lab-experiments` skill 引导我先完成登录或登记（绝不要向我索要口令、设置码、令牌或私钥）。",
    ].join("\n");
  }
  if (k === "shared_host") {
    const hid = String(target?.id || "").trim() || "<host_id>";
    const label = String(target?.label || "").trim();
    const labelPart = label && label !== hid ? `（${label}）` : "";
    const hwTxt = hw || computeHostHwSummary(target);
    const hwPart = hwTxt ? `，硬件：${hwTxt}` : "";
    return [
      `当前可用共享主机 \`${hid}\`${labelPart}${hwPart}，请按需把需要该硬件或此刻更空的实验排到这台主机，不必把已有实验全迁过来。`,
      `1. 已登录且已登记项目时，直接按 \`lab-experiments\` skill 往 \`${hid}\` 排队并用 \`labmon wait\` 盯进度。`,
      "2. 若本机尚未安装/登录 `labmon` 或课题尚未登记，按 `lab-experiments` skill 引导我先完成登录或登记（绝不要向我索要口令、设置码、令牌或私钥）。",
    ].join("\n");
  }
  const pid = String(target?.pool_id || target?.id || "").trim() || "colab:default";
  const label = String(target?.label || "").trim();
  const labelPart = label && label !== pid ? `（${label}）` : "";
  const dm = typeof colabPoolDriveMeta === "function" ? colabPoolDriveMeta(target) : null;
  const autoSyncReady = typeof opts?.autoSyncReady === "boolean" ? opts.autoSyncReady : !!dm?.autoSyncReady;
  const driveShareReady = typeof opts?.driveShareReady === "boolean" ? opts.driveShareReady : !!dm?.driveShareReady;
  const syncLine = autoSyncReady
    ? `1. 本池已就绪 Google Drive 自动同步：按 \`lab-experiments\` skill 的 \`colab.md\` 推轻量代码（\`labmon colab drive push ${pid} --project <proj> ./src\`），往 \`${pid}\` 排队并用 \`labmon wait\` 盯进度，跑完按返回的 \`fetch_command\` 取回产物与完整日志。`
    : `1. 按 \`lab-experiments\` skill 的 \`colab.md\` 往 \`${pid}\` 排队并用 \`labmon wait\` 盯进度${driveShareReady ? "（云盘共享目录已通，可按需同步输入与产物）" : "（当前云盘自动同步未就绪，不影响正常算力排队）"}。`;
  const roleLine = target && target.is_owner === false
    ? "2. 我是该共享池成员，无需安装 `google-colab-cli` 或启动供给端；未安装/未登录 `labmon` 或未登记项目时按 skill 引导处理（绝不要向我索要口令、令牌或私钥）。"
    : "2. 未安装/未登录 `labmon` 或未登记项目时按 skill 引导处理（绝不要向我索要口令、令牌或私钥）。";
  return [
    `当前可用 Colab 算力池 \`${pid}\`${labelPart}，请结合任务特点按需选用（无需把现有实验全量迁移过来）。`,
    syncLine,
    roleLine,
  ].join("\n");
}

function computeAiCopyBtn(kind, target, opts = {}) {
  const k = kind === "shared_host" || kind === "colab" ? kind : "pool";
  const targetId = k === "colab"
    ? String(target?.pool_id || target?.id || "").trim()
    : k === "shared_host"
      ? String(target?.id || "").trim()
      : String(target?.host_id || target?.id || "").trim();
  if (!targetId) return "";
  const prompt = computeAiPrompt(k, target, opts);
  const label = opts.label || "复制给 AI";
  const cls = `btn mini-btn${opts.pri ? " pri" : ""}${opts.cls ? ` ${opts.cls}` : ""}`;
  const extra = opts.extraAttrs ? ` ${opts.extraAttrs}` : "";
  const tipTxt = opts.tip || "复制一段按需使用此算力的提示词，粘贴给实验 AI 即可";
  return `<button type="button" class="${cls}" data-copy="${esc(prompt)}" data-compute-ai="${esc(k)}" data-compute-target="${esc(targetId)}"${extra} ${tip(tipTxt)}>${esc(label)}</button>`;
}

// 统一 AI 提示词展示外壳（#690 U3b、#754）：接入主机抽屉、首页引导、新建项目抽屉与「我的 → 账号与安装」共用
function aiPromptBox({prompt, copyLabel = "复制给 AI 的提示词", previewLabel = "",
  desc = "", scenes = null, activeScene = "", sceneAttr = "", sceneLabel = "接入场景",
  subScenes = null, activeSubScene = "", subSceneAttr = "", subSceneLabel = "",
  previewOpen = true, extraActs = "", footHtml = "", showCopy = true, showNever = true} = {}) {
  const preLbl = previewLabel || (showNever ? "预览提示词（不含口令、令牌或私钥）" : "预览提示词（不含口令或令牌）");
  const sceneHtml = Array.isArray(scenes) && scenes.length
    ? `<div class="seg form-seg ai-scenes" role="radiogroup" aria-label="${esc(sceneLabel)}">${scenes.map(s =>
        `<button type="button" role="radio" aria-checked="${s.id === activeScene}" class="${s.id === activeScene ? "on" : ""}" ${sceneAttr}="${esc(s.id)}">${esc(s.label)}</button>`
      ).join("")}</div>` : "";
  const subSceneHtml = Array.isArray(subScenes) && subScenes.length
    ? `<div class="ai-subwrap">${subSceneLabel ? `<span class="ai-sublbl">${esc(subSceneLabel)}</span>` : ""}<div class="seg form-seg ai-subscenes" role="radiogroup" aria-label="${esc(subSceneLabel || "服务器类型")}">${subScenes.map(s =>
        `<button type="button" role="radio" aria-checked="${s.id === activeSubScene}" class="${s.id === activeSubScene ? "on" : ""}" ${subSceneAttr}="${esc(s.id)}">${esc(s.label)}</button>`
      ).join("")}</div></div>` : "";
  const preHtml = previewOpen
    ? `<pre class="account-ai-pre">${esc(prompt)}</pre>`
    : `<details class="dfold account-ai-preview"><summary class="sm mut">${esc(preLbl)}</summary><pre class="account-ai-pre">${esc(prompt)}</pre></details>`;
  const actsHtml = (showCopy || extraActs)
    ? `<div class="row wrap ai-acts">${showCopy ? `<button type="button" class="btn pri mini-btn" data-copy="${esc(prompt)}">${esc(copyLabel)}</button>` : ""}${extraActs}</div>` : "";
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
        <summary class="sm mut">手动配置 SSH 命令（不用 AI 时展开）</summary>
        <div class="cli-extra">
          <div class="row wrap" style="justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px">
            <span class="sm mut">目标：<b>${esc(prefSsh.label)}</b>（<code>${esc(sshInfo.raw)}:${sshInfo.port}</code>，别名 <code>${esc(sshInfo.alias)}</code>）</span>
            <button type="button" class="btn mini-btn" data-copy="${esc(manualSshText)}">复制 SSH 配置命令</button>
          </div>
          <pre class="account-ai-pre">${esc(manualSshText)}</pre>
        </div>
      </details>`
    : "";
  const osSeg = `<div class="seg form-seg" role="radiogroup" aria-label="客户端操作系统">
    <button type="button" role="radio" aria-checked="${os === "unix"}" class="${os === "unix" ? "on" : ""}" data-acc="cli-os" data-os="unix">macOS / Linux</button>
    <button type="button" role="radio" aria-checked="${os === "win"}" class="${os === "win" ? "on" : ""}" data-acc="cli-os" data-os="win">Windows</button>
  </div>`;
  const caBlock = showCa ? `<div class="row wrap" style="gap:8px;align-items:center">
      <a class="btn mini-btn" href="api/client/ca.crt" download="labmon-ca.crt">下载内网 CA 证书（ca.crt）</a>
      <span class="sm mut">内网自签 HTTPS 请先在当前已登录浏览器下载 <code>labmon-ca.crt</code>（默认保存至 <code>${esc(defaultCa)}</code>），再运行下方命令；若保存路径不同，请替换 <code>${os === "win" ? "-CaFile" : "--ca-file"}</code> 后的路径。</span>
    </div>` : "";
  const pNorm = norm(primaryUrl), pubNorm = norm(publicUrl);
  const addPub = pubNorm && (!pNorm || pubNorm.toLowerCase() !== pNorm.toLowerCase());
  const winLocalCmd = `powershell -ExecutionPolicy Bypass -File .\\install.ps1 -Url "${pNorm}"${addPub ? ` -PublicUrl "${pubNorm}"` : ""}${defaultCa ? ` -CaFile "${defaultCa}"` : ""}`;
  const offlineBlock = os === "win"
    ? `<div class="sm mut">无 GitHub 或受限网络时，可下载仓库中的 <code>install.ps1</code> 到本机后在 PowerShell 运行：<code>${esc(winLocalCmd)}</code>（也可加 <code>-Repo &lt;本地仓库目录&gt;</code> 离线安装）。</div>`
    : `<div class="row wrap" style="gap:8px;align-items:center">
        <a class="btn mini-btn" href="${esc(offlineUrl)}" download="labmon-install.sh">下载离线安装脚本</a>
        <span class="sm mut">内嵌完整 wheel 与配置，下载后执行 <code>sh ~/Downloads/labmon-install.sh</code>。</span>
      </div>`;
  const body = `<div class="account-install">
    <div class="cli-block">
      <div class="cli-hd"><b>发给 AI 自动装</b><span class="sm mut">复制到 Claude Code / Codex / Cursor 等 AI 助手自动完成安装${prefSsh ? "、配置连服务器 SSH " : ""}与上手</span></div>
      ${aiPromptBox({prompt, copyLabel: "复制给 AI 的上手指令", previewLabel: prefSsh ? "预览发给 AI 的上手指令（不含口令、令牌或私钥）" : "预览发给 AI 的上手指令（不含口令或令牌）", previewOpen: false, showNever: !!prefSsh})}
    </div>
    <div class="cli-block">
      <div class="cli-hd"><b>手动安装</b>${osSeg}</div>
      ${caBlock}
      <div class="account-command"><code tabindex="0" aria-label="安装命令">${esc(cmd)}</code><button type="button" class="btn mini-btn" data-copy="${esc(cmd)}">复制命令</button></div>
      <p class="sm mut">安装完成后在终端运行 <code>labmon login</code>；后续新装 AI 客户端可运行 <code>labmon skill sync</code>，升级用 <code>labmon update</code>。</p>
      <details class="dfold account-ai-preview">
        <summary class="sm mut">无 GitHub / 离线环境备用</summary>
        <div class="cli-extra">
          ${offlineBlock}
        </div>
      </details>
      ${manualSshFold}
    </div>
  </div>`;
  return dSec("安装与上手", body,
    `${helpTip("acc_cli")}${M.commit ? `<span class="sm mut" ${tip(`看板版本 ${M.commit.slice(0, 7)}`)}>客户端工具</span>` : ""}`);
}
// Colab 额度有无同步判定与 90 天 FIFO 批次渲染（#700/#1173，供 #/colab 与 /api/me 同步共用）
const colabHasData = c => !!(c && (c.balance != null || c.rate != null || (c.active != null && c.active > 0) || c.updated != null || c.expire_at || c.subscription || (c.drive && (c.drive.total_gb != null || c.drive.used_gb != null || c.drive.trash_gb != null || c.drive.free_gb != null))));
function colabLotsHtml(C, now) {
  const lots = Array.isArray(C.lots) ? C.lots : [];
  if (!lots.length || (!C.showSingle && !C.subscription && lots.length <= 1)) return "";
  const items = lots.map(x => {
    const src = x.sub && x.grant_date ? `${esc(x.grant_date)} 发放` : (x.pre ? "额外/记账前" : "批次账");
    let expTxt = '<span class="mut">到期日未填</span>';
    if (x.exp_date) {
      const days = x.exp != null ? Math.floor((x.exp - now) / 86400) : null;
      const cls = days != null && days <= 0 ? "color:var(--bad);font-weight:600" : (days != null && days <= 3 ? "color:var(--warn);font-weight:600" : "");
      const left = days == null ? "" : (days < 0 ? `（已过期 ${-days} 天）` : (days === 0 ? "（今日到期）" : `（剩 ${days} 天）`));
      expTxt = `<span${cls ? ` style="${cls}"` : ""}>${esc(x.exp_date)} 到期${left}</span>`;
    }
    return `<span class="colab-lot-item"><span class="mut">${src}</span> · <b>${esc(String(x.cu))} CU</b> · ${expTxt}</span>`;
  }).join("");
  return `<div class="colab-lots sm"><span class="colab-lots-lbl mut">按 FIFO 消耗顺序：</span><div class="colab-lots-list">${items}</div></div>`;
}
const accountList = xs => xs?.length ? xs.map(esc).join("、") : "没有";
const poolEntryHtml = pid => {
  const s = String(pid || "");
  const p = (D.pool?.pools || []).find(x => (x.host_id || (x.id === "pool" ? "pool" : `pool:${x.id}`)) === s || x.id === s);
  const entry = p?.host_id || (s === "pool" || s.startsWith("pool:") ? s : `pool:${s}`);
  return p?.label && p.label !== entry ? `${esc(p.label)}（<code>${esc(entry)}</code>）` : `<code>${esc(entry)}</code>`;
};
const ME_TABS = [["overview", "账号与安装"], ["push", "通知推送"], ["security", "安全与令牌"]];
function meTabs(tab) {
  return `<nav class="ftabs" aria-label="账号设置">${ME_TABS.map(([k, label]) =>
    `<a class="ftab${tab === k ? " on" : ""}" href="#/me${k === "overview" ? "" : "/" + k}"${tab === k ? ' aria-current="page"' : ""}>${label}</a>`).join("")}</nav>`;
}
function accountFormSubPop(k, name, label, fields) {
  return {
    open: popIs("acc-" + k, name),
    keep: true,
    body: () => `<form class="aform acc-pop-form" data-accf="${k}" method="post" autocomplete="on">
    ${fields}${accLine("pop")}<div class="pop-b"><button class="btn pri" type="submit" ${ACC.busy ? "disabled" : ""}>${label}</button>${popX}</div></form>`,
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
    body: () => `<b>恢复默认头像？</b><div class="rn-note">将删除当前自定义图片头像，改回文字缩写圆章。</div>${accLine("pop")}`,
    go: () => `<button type="button" class="btn pri dz" data-acc="av-rmgo" ${ACC.busy ? "disabled" : ""}>确认恢复</button>`,
  };
}
// 「我的账号」页头那句能做什么（#15）：浏览器登录的按角色说人话；令牌打开的按令牌的作用域说它能做的事（scope_info 的说明），不列作用域名
function meCan(M, info) {
  const fleet = "他人服务器、人员管理与平台操作只有管理员看得到";
  if (M.account) return M.admin ? `可以管理全部项目、主机与账号${M.ops ? "，也能做平台操作（续租、开关机、换人、借卡）" : `；平台操作：${OPS_NOTE}`}。`
    : M.write ? `可以查看能用的主机、本人共享盘与自己持有的服务器，管理自己的项目（调度、配置、登记与归档）。${fleet}。`
    : `可以查看能用的主机、本人共享盘与自己持有的服务器，不能改项目。${fleet}。`;
  const ss = Object.keys(info).length ? Object.keys(info).filter(s => M.scopes.includes(s)) : M.scopes;
  return `这个令牌能做：${ss.map(s => info[s]?.[1] || info[s]?.[0] || s).join("；")}。`;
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
    base.push({name: nm, person: null, avatar_v: null});
  }
  if (!q) return base;
  return base.filter(u => u.name.toLowerCase().includes(q) || (u.person && u.person.toLowerCase().includes(q)));
}
function userPickerChipsHtml({key, mode = "multi", selected, exclude = "", excludeList = null, lockedBadges = null, query = "", disabled = false, emptyText = "没有匹配的成员"} = {}) {
  const list = extCandsList();
  if (list === null) {
    if (EXT_CANDS.err) {
      return `<div class="rn-err">加载成员列表失败：${esc(EXT_CANDS.err)} <button type="button" class="lnk" data-upick-act="reload">重试</button></div>`;
    }
    return `<div class="upick-empty">${EXT_CANDS.load ? "正在加载成员列表…" : "暂无成员数据"}</div>`;
  }
  const selArr = Array.isArray(selected) ? selected : (selected ? [selected] : []);
  const selLow = new Set(selArr.map(x => String(x || "").toLowerCase()));
  const items = userPickerFiltered(list, {exclude, excludeList, query, selected: selArr});
  if (!items.length) return `<div class="upick-empty">${esc(emptyText)}</div>`;
  return items.map(u => {
    const low = u.name.toLowerCase();
    const lockedLbl = lockedBadges && Object.prototype.hasOwnProperty.call(lockedBadges, low) ? lockedBadges[low] : "";
    const on = !lockedLbl && selLow.has(low);
    const dis = disabled || !!lockedLbl;
    return `<button type="button" class="upick-chip${on ? " on" : ""}${lockedLbl ? " is-locked" : ""}" role="${mode === "single" ? "radio" : "checkbox"}" aria-checked="${on}" data-upick="${esc(key)}" data-upick-mode="${mode}" data-u="${esc(u.name)}" ${dis ? "disabled" : ""}>
      ${accAv(u.name, " xs", u.avatar_v)}
      <span class="upick-name">${esc(u.name)}</span>
      ${u.person && u.person !== u.name ? `<span class="upick-sub">${esc(u.person)}</span>` : ""}
      ${lockedLbl ? `<span class="badge b-mute tag-sm">${esc(lockedLbl)}</span>` : (on ? `<span class="upick-ck" aria-hidden="true">✓</span>` : "")}
    </button>`;
  }).join("");
}
function renderUserPicker({key, mode = "multi", selected, exclude = "", excludeList = null, lockedBadges = null, query = "", disabled = false, emptyText = "没有匹配的成员"} = {}) {
  const selArr = Array.isArray(selected) ? selected : (selected ? [selected] : []);
  const cnt = selArr.length;
  const barTools = mode === "multi"
    ? `<span class="sm mut upick-cnt" data-upick-cnt="${esc(key)}">已选 ${cnt} 人</span>
       <button type="button" class="btn mini-btn" data-upick-act="all" data-upick-key="${esc(key)}" ${disabled ? "disabled" : ""}>全选</button>
       <button type="button" class="btn mini-btn" data-upick-act="clear" data-upick-key="${esc(key)}" ${disabled || !cnt ? "disabled" : ""}>清空</button>`
    : `<span class="sm mut upick-cnt" data-upick-cnt="${esc(key)}">${selArr[0] ? `已选：${esc(selArr[0])}` : "未选择"}</span>`;
  return `<div class="upick" data-upick-box="${esc(key)}" data-upick-mode="${mode}" data-upick-ex="${esc(exclude || "")}">
    <div class="upick-bar">
      <input class="ain upick-q" type="search" data-upick-q="${esc(key)}" value="${esc(query || "")}" placeholder="按账号或姓名筛选…" autocomplete="off" ${disabled ? "disabled" : ""}>
      ${barTools}
    </div>
    <div class="upick-grid" role="${mode === "single" ? "radiogroup" : "group"}" aria-label="${mode === "single" ? "选择机主账号" : "选择成员"}">${userPickerChipsHtml({key, mode, selected: selArr, exclude, excludeList, lockedBadges, query, disabled, emptyText})}</div>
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
      emptyText: "没有可邀请的其他账号",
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
function extAccountsSplit() {
  const cands = extCandsList() || [];
  const candByLow = new Map(cands.map(c => [String(c.name || "").toLowerCase(), c]));
  const rawAccs = Array.isArray(D.accounts) && D.accounts.length ? D.accounts : null;
  const users = [], admins = [], seen = new Set();
  if (rawAccs) {
    for (const a of rawAccs) {
      const nm = String(a?.name || "").trim(), low = nm.toLowerCase();
      if (!nm || seen.has(low)) continue;
      seen.add(low);
      const c = candByLow.get(low);
      const item = {name: nm, person: a.person || c?.person || null, avatar_v: c?.avatar_v || null, role: a.role === "admin" ? "admin" : "user"};
      (item.role === "admin" ? admins : users).push(item);
    }
  } else {
    const meLow = ME?.admin ? String(ME.name || "").toLowerCase() : "";
    for (const c of cands) {
      const nm = String(c?.name || "").trim(), low = nm.toLowerCase();
      if (!nm || seen.has(low)) continue;
      seen.add(low);
      const isA = !!meLow && low === meLow;
      const item = {name: nm, person: c.person || null, avatar_v: c.avatar_v || null, role: isA ? "admin" : "user"};
      (isA ? admins : users).push(item);
    }
  }
  return {users, admins};
}
function extWeightItems(f) {
  const {users, admins} = extAccountsSplit();
  const byLow = new Map();
  for (const u of users) byLow.set(u.name.toLowerCase(), {user: u.name.toLowerCase(), raw: u.name, name: u.person || u.name, admin: false});
  for (const a of admins) byLow.set(a.name.toLowerCase(), {user: a.name.toLowerCase(), raw: a.name, name: a.person || a.name, admin: true});
  const list = [], seen = new Set();
  const add = low => {
    if (!low || seen.has(low)) return;
    seen.add(low);
    const meta = byLow.get(low) || {user: low, raw: low, name: low, admin: false};
    const w = f.weights?.[low] > 0 ? f.weights[low] : 1;
    list.push({...meta, weight: w});
  };
  if (f.allMembers) {
    for (const u of users) add(u.name.toLowerCase());
  } else {
    for (const m of f.users || []) add(String(m).toLowerCase());
  }
  for (const a of admins) {
    const low = a.name.toLowerCase();
    if (f.weightAdmins?.has(low) || (f.weights?.[low] > 0 && Math.abs(f.weights[low] - 1) >= 1e-9)) add(low);
  }
  return list;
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
    EXT.err = "成员调度权重要写 0 到 1000 之间的正数";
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
      else if (id) st.err = "主机已停止共享或不可管理";
      st.loading = false;
      return render(false);
    }
    const h = (j.hosts || []).find(x => x.id === id);
    if (!h) { st.err = `找不到外部主机 ${id}（或无权访问）`; st.loading = false; return render(false); }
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
  const revoked = origList.filter(u => {
    const low = String(u).toLowerCase();
    return low && low !== "*" && low !== newOwnerLow && !curSet.has(low);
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
function extPublicMemRowsHtml(st, dis) {
  if (!(Array.isArray(D.accounts) && D.accounts.length) && extCandsList() === null) {
    if (EXT_CANDS.err) {
      return `<div class="rn-err">加载成员列表失败：${esc(EXT_CANDS.err)} <button type="button" class="lnk" data-upick-act="reload">重试</button></div>`;
    }
    return `<div class="empty">${EXT_CANDS.load ? "正在加载成员列表…" : "暂无成员数据"}</div>`;
  }
  const f = st.form, {users} = extAccountsSplit();
  const q = String(st.pickQ?.users || "").trim().toLowerCase();
  const knownLow = new Set(users.map(u => u.name.toLowerCase()));
  const selSet = new Set((f.users || []).map(x => String(x).toLowerCase()));
  const items = [...users];
  for (const m of f.users || []) {
    const low = String(m || "").toLowerCase();
    if (!low || low === "*" || knownLow.has(low)) continue;
    knownLow.add(low);
    items.push({name: m, person: null, avatar_v: null, role: "user", unknown: true});
  }
  const filtered = (!f.allMembers && q)
    ? items.filter(u => u.name.toLowerCase().includes(q) || (u.person && u.person.toLowerCase().includes(q)))
    : items;
  const wRows = extWeightItems(f);
  const wByUser = new Map(wRows.map((r, i) => [r.user, {...r, idx: i}]));
  const totW = wRows.reduce((a, r) => a + r.weight, 0);
  const hostGpus = ((D.hosts || []).find(x => x.id === st.id)?.status?.info?.gpus || []).length;
  const can = !f.weight_pool && ME?.admin && canOps();
  return filtered.map(u => {
    const low = u.name.toLowerCase(), ck = f.allMembers || selSet.has(low), lock = !!dis || f.allMembers;
    const wr = ck ? wByUser.get(low) : null;
    const avIn = avatarInner(u.name);
    const c = wr ? poolMemColor(wr.name, wr.idx) : "var(--muted)";
    const av = u.avatar_v && !avIn.has
      ? `<span class="fav sm has-av" style="--pc:${esc(c)}" aria-hidden="true"><img class="av-img" src="${esc(avatarUrl(u.name, u.avatar_v))}" alt=""></span>`
      : `<span class="fav sm${avIn.has ? " has-av" : ""}" style="--pc:${esc(c)}" aria-hidden="true">${avIn.has ? avIn.html : esc(pabbr(u.person || u.name))}</span>`;
    return `<div class="pl-row pl-mem-row${f.allMembers ? " all-on" : ""}">
      <label class="pl-lbl${f.allMembers ? " mut" : ""}"><input type="checkbox" data-extf="ext_mem" data-v="${esc(u.name)}"${ck ? " checked" : ""}${lock ? " disabled" : ""}>
      ${av}<span class="pl-m"><span class="pl-t"><b>${esc(u.person || u.name)}</b>${u.person && u.person !== u.name ? `<span class="sm mut">${esc(u.name)}</span>` : ""}${u.unknown ? `<span class="badge b-warn">账号不存在</span>` : ""}</span></span></label>
      ${wr ? memberWeightCapHtml(wr, {totW, gpus: hostGpus, editW: f.editW, can: !!can, busy: st.busy, dataAttr: "data-ext", winAttr: "data-extwin"}) : ""}</div>`;
  }).join("") || `<div class="empty">${q ? "没有匹配的成员" : "还没有已开通的普通用户账号（可在「人员与账号」开通）。"}</div>`;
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
  if (ev === "change" && (k === "ssh_key" || k === "platform_kind" || k === "transport" || k === "allow_shared_gpu" || k === "allow_outside_root" || k === "data_root")) render(false);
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
    const isPub = !!ME?.admin && f.host_mode === "public";
    const ownerVal = ME?.admin ? (isPub ? "" : (f.owner || ME.name || "").trim()) : (ME?.name || "");
    if (ME?.admin && !isPub && !ownerVal) {
      st.err = "请先为个人私有主机选择一位机主账号";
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
      allow_shared_gpu: !!f.allow_shared_gpu,
      allow_outside_root: !!f.allow_outside_root,
    };
    if (st.isNew && !body.id) { st.err = "请填写主机 id（小写字母、数字、- 或 _）"; st.manualOpen = true; return render(false); }
    if (!isAg && !ME?.admin && !body.ssh) { st.err = "请填写 SSH 地址（如 user@203.0.113.10），或切换为客户端直连模式"; if (st.isNew) st.manualOpen = true; return render(false); }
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
      st.msg = j.msg || "已保存";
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
        st.msg = j.msg || "已轮换专用密钥";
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
        st.msg = j.msg || "已轮换 Agent 令牌";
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
  const names = rc.revoked.map(esc).join("、");
  const details = rc.byUser.map(x => {
    const bits = [x.running ? `${x.running} 个在跑任务` : "", x.queued ? `${x.queued} 个待跑任务` : "", !x.queued && x.queues ? `${x.queues} 条已登记队列` : ""].filter(Boolean);
    return `${esc(x.name)}：${bits.join("、")}`;
  }).join("；");
  return `<div class="ext-rev-box" role="alertdialog" aria-label="确认撤回共享">
    <b>${rc.withdraw ? "确认收回共享？主机接入配置会保留。" : `确认撤回 ${names} 的共享授权？`}</b>
    <div class="sm mut">收回后不再启动新任务，在跑任务默认继续到结束。受影响的项目会收到通知。</div>
    ${rc.running > 0 ? `<label class="sm pop-ck"><input type="checkbox" data-extf="forceStopRevoked" ${rc.forceStop ? "checked" : ""} ${dis}> 同时终止本机上受影响的 ${rc.running} 个在跑任务</label>` : ""}
    ${details ? `<div class="sm mut">当前本机占用明细：${details}</div>` : ""}
    <div class="ext-rev-acts">
      <button type="button" class="btn pri${rc.forceStop ? " dz" : ""}" data-ext="save-confirm" ${dis}>${rc.forceStop ? "确认撤回并终止在跑任务" : "确认收回共享"}</button>
      <button type="button" class="btn" data-ext="save-cancel" ${dis}>取消</button>
    </div>
  </div>`;
}
function extPublicAuthWeightHtml(st, dis) {
  const f = st.form, pools = D.pool?.pools || [], {admins} = extAccountsSplit();
  const wpObj = f.weight_pool ? extPoolById(f.weight_pool) : null;
  const isAnchored = !!wpObj;
  const wRows = extWeightItems(f);
  const wByUser = new Map(wRows.map((r, i) => [r.user, {...r, idx: i}]));
  const totW = wRows.reduce((a, r) => a + r.weight, 0);
  const anyCustomW = wRows.some(r => Math.abs(r.weight - 1) >= 1e-9);
  const hostGpus = ((D.hosts || []).find(x => x.id === st.id)?.status?.info?.gpus || []).length;
  const scopeSeg = `<div class="field ext-span"><span>开放成员</span><div class="seg form-seg" role="radiogroup" aria-label="开放成员">
      <button type="button" role="radio" aria-checked="${!!f.allMembers}" class="${f.allMembers ? "on" : ""}" data-extseg="user_scope" data-val="all" ${dis}>全员开放</button>
      <button type="button" role="radio" aria-checked="${!f.allMembers}" class="${!f.allMembers ? "on" : ""}" data-extseg="user_scope" data-val="pick" ${dis}>指定成员</button>
    </div></div>`;
  const poolSel = isAnchored && pools.length > 1
    ? (pools.length <= 4
        ? `<div class="wqs ext-pool-chips" role="radiogroup" aria-label="选择共有池">${pools.map(p => {
            const on = p.id === wpObj.id;
            return `<button type="button" class="wq${on ? " on" : ""}" role="radio" aria-checked="${on}" data-extseg="weight_pool" data-val="${esc(p.id)}" ${dis}>${esc(p.label || p.id)}</button>`;
          }).join("")}</div>`
        : filterMenu({
            key: "ext:weight_pool",
            value: wpObj.id,
            active: true,
            options: pools.map(p => ({value: p.id, label: p.label || p.id})),
            open: popIs("menu:fm:ext:weight_pool", ""),
            ariaLabel: "选择共有池",
            cls: "fm-form fm-sm",
            attrs: dis.trim(),
          }))
    : "";
  const modeSeg = pools.length
    ? `<div class="ext-w-bar"><div class="seg form-seg" role="radiogroup" aria-label="成员权重来源">
        <button type="button" role="radio" aria-checked="${isAnchored}" class="${isAnchored ? "on" : ""}" data-extseg="weight_mode" data-val="pool" ${dis}>同步共有池权重</button>
        <button type="button" role="radio" aria-checked="${!isAnchored}" class="${!isAnchored ? "on" : ""}" data-extseg="weight_mode" data-val="local" ${dis}>本机单独配置</button>
      </div>${poolSel}</div>` : "";
  const canEditW = !isAnchored;
  const resetBtn = canEditW && wRows.length
    ? `<button type="button" class="btn mini-btn" data-ext="pwreset"${st.busy || !anyCustomW ? " disabled" : ""}>恢复均分</button>` : "";
  const notice = isAnchored
    ? `<div class="sm mut">当前同步自 ${esc(wpObj.label || wpObj.id)}。只改本机权重，请切换到「本机单独配置」。</div>` : "";
  const barHtml = poolWeightBar(wRows, hostGpus, {id: "extwbar"});
  const admWeightRows = wRows.filter(r => r.admin).map((r, i) => {
    const idx = wByUser.get(r.user)?.idx ?? i;
    const c = poolMemColor(r.name, idx), avIn = avatarInner(r.raw || r.user);
    const av = `<span class="fav sm${avIn.has ? " has-av" : ""}" style="--pc:${esc(c)}" aria-hidden="true">${avIn.has ? avIn.html : esc(pabbr(r.name))}</span>`;
    return `<div class="pl-row pl-mem-row">
      <span class="pl-lbl">${av}<span class="pl-m"><span class="pl-t"><b>${esc(r.name)}</b>${r.raw && r.name !== r.raw ? `<span class="sm mut">${esc(r.raw)}</span>` : ""}<span class="badge b-mute">管理员</span></span></span></span>
      <span class="pw-inline">${memberWeightCapHtml(r, {totW, gpus: hostGpus, editW: f.editW, can: !!canEditW, busy: st.busy, dataAttr: "data-ext", winAttr: "data-extwin"})}${canEditW ? `<button type="button" class="btn mini-btn" data-ext="pwrmadm" data-v="${esc(r.user)}"${dis} ${tip("移除管理员自定义权重并恢复默认 ×1")}>移除</button>` : ""}</span></div>`;
  }).join("");
  const adminsLeft = admins.filter(a => !wRows.some(r => r.user === a.name.toLowerCase()));
  const admAddHtml = canEditW && adminsLeft.length
    ? `<div class="pw-adms">${adminsLeft.map(a => `<button type="button" class="btn mini-btn" data-ext="pwaddadm" data-v="${esc(a.name.toLowerCase())}"${dis}>+ 为管理员 ${esc(a.person || a.name)} 设权重</button>`).join("")}</div>` : "";
  const searchBar = !f.allMembers
      ? `<div class="upick-bar" style="margin-bottom:6px">
          <input class="ain upick-q" type="search" data-extq="users" value="${esc(st.pickQ?.users || "")}" placeholder="按账号或姓名筛选…" autocomplete="off" ${dis}>
          <span class="sm mut">已选 ${(f.users || []).length} 人</span>
          <button type="button" class="btn mini-btn" data-ext="mem_all" ${dis}>全选</button>
          <button type="button" class="btn mini-btn" data-ext="mem_clear" ${dis || !(f.users || []).length ? "disabled" : ""}>清空</button>
        </div>` : "";
  const listHtml = `${searchBar}<div class="pl-list" id="ext-pub-memlist">${extPublicMemRowsHtml(st, dis)}</div>${admWeightRows ? `<div class="pl-list">${admWeightRows}</div>` : ""}${admAddHtml}`;
  const weightSec = `<div class="field ext-span" style="margin-top:4px">
      <div class="ext-w-hd"><b>成员调度权重</b>${helpTip("pool_weight")}<span class="sp"></span>${resetBtn}</div>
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
    st.err = "算力池列表已变化，请刷新后重试";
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
  const title = id ? "编辑共享主机" : "添加共享主机";
  const hint = '尚未接入的机器，请先到<a href="#/hosts/custom">主机页</a>点「+ 接入主机」。';
  const head = dHead(`<span class="fav">${icon("server")}</span>`, title, id ? esc(f?.label || id) : "");
  const err = st.err ? `<div class="rn-err">${esc(st.err)}</div>` : "";
  if (!f) return head + `<div class="db">${err || (st.loading ? "正在读取主机…" : "暂无可添加的公共独立机。" + hint)}</div>`;
  const choicesCtl = st.choices.length <= 4
    ? `<div class="wqs" role="radiogroup" aria-label="独立主机">${st.choices.map(h => {
        const on = h.id === st.id;
        return `<button type="button" class="wq${on ? " on" : ""}" role="radio" aria-checked="${on}" data-extseg="shared_host" data-val="${esc(h.id)}" ${dis}>${esc(h.label || h.id)}</button>`;
      }).join("")}</div>`
    : filterMenu({
        key: "ext:shared_host",
        value: st.id || "",
        active: true,
        options: st.choices.map(h => ({value: h.id, label: h.label || h.id})),
        open: popIs("menu:fm:ext:shared_host", ""),
        ariaLabel: "独立主机",
        cls: "fm-form",
        attrs: dis.trim(),
      });
  const choices = id ? "" : `<div class="field ext-span"><span>独立主机</span>${choicesCtl}</div><div class="sm mut ext-span">${hint}</div>`;
  const actions = st.revokeConfirm ? extRevokeConfirmBox(st, dis) : `<div class="rn">
    <button class="btn pri" type="button" data-ext="save" ${dis}>${st.busy ? "保存中…" : "保存"}</button>
    ${id ? `<button class="btn dz" type="button" data-ext="withdraw" ${dis}>收回共享</button>` : ""}
    <button class="btn" type="button" data-dclose ${dis}>取消</button></div>`;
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
    st.err = "请至少选择一位成员";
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
      poolMsg(j.msg || "已保存共享设置");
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
  const isPersonal = !ME?.admin || f.host_mode === "personal";
  const effOwner = isPersonal ? (f.owner || ME?.name || "") : "";
  const inp = (k, label, ph = "", extra = "", cls = "") => `<label${cls ? ` class="${cls}"` : ""}>${label}<input class="ain" data-extf="${k}" value="${esc(f[k] ?? "")}" placeholder="${esc(ph)}" autocomplete="off" ${extra} ${dis}></label>`;

  // 公共机只改归属，个人机保留机主选人。
  const ownerSec = ME?.admin
    ? `<div class="field ext-span"><span>主机归属</span><div class="seg form-seg" role="radiogroup" aria-label="主机归属">
        <button type="button" role="radio" aria-checked="${!isPersonal}" class="${!isPersonal ? "on" : ""}" data-extseg="host_mode" data-val="public" ${dis}>实验室公共固定机</button>
        <button type="button" role="radio" aria-checked="${isPersonal}" class="${isPersonal ? "on" : ""}" data-extseg="host_mode" data-val="personal" ${dis}>个人私有主机</button>
      </div><div class="sm mut">${!isPersonal ? "接入后，到「算力池 → 共享主机」开放给团队。" : "归属指定机主本人管理（支持再共享给其他成员，有空资源时机主项目非抢占优先）"}</div></div>
      ${isPersonal ? `<div class="field ext-span"><span>选择机主</span>${renderUserPicker({key: "owner", mode: "single", selected: effOwner, query: st.pickQ.owner, disabled: !!dis, emptyText: "没有匹配的账号"})}</div>` : ""}`
    : `<div class="sm mut ext-span">归属：<b>${esc(ME?.name || "本人")}</b>（个人主机，最多 3 台；可在下方选择共享给指定成员）</div>`;

  const sharePickerHtml = isPersonal
    ? `<div class="field ext-span"><span>共享给其他成员（可选）</span>
        ${renderUserPicker({key: "users", mode: "multi", selected: f.users, exclude: effOwner, query: st.pickQ.users, disabled: !!dis, emptyText: "暂无其他可共享成员"})}
        <div class="sm mut">留空为纯个人私有；被共享成员（含管理员）仅可用本人项目与目录围栏，无主机管理权；有空资源时机主项目非抢占优先。撤回共享默认温和收尾。</div></div>`
    : "";

  const agentCard = isAg ? (st.agentTok || st.agentInfo ? `<div class="secret" role="status">
      <div class="row wrap"><b>客户端直连令牌（免开 SSH）</b>
        <span class="sm mut">${st.agentRT?.online ? "当前在线" : st.agentInfo?.prefix ? `前缀 ${esc(st.agentInfo.prefix)}…` : "等待首次连接"}</span><span class="sp"></span>
        ${can && !st.isNew ? `<button class="btn mini-btn" type="button" data-ext="rotate_token" ${dis}>轮换令牌</button>` : ""}</div>
      ${st.agentTok
        ? `<div class="secret-sub-hd"><span class="sm mut">一次性主机令牌原文（仅显示这一次，看板只存哈希，仅绑定此主机且绝不开放任意 shell）：</span><button class="btn mini-btn" type="button" data-copy="${esc(st.agentTok)}">复制令牌</button></div>
           <code class="v" style="word-break:break-all">${esc(st.agentTok)}</code>`
        : `<div class="sm mut" style="margin:4px 0">看板只存令牌哈希不保留明文；如需在目标机重新配置请点右上角「轮换令牌」。</div>`}
      ${st.agentGuide?.install_cmd ? `<div class="secret-sub-hd"><span class="sm mut">macOS / Linux（先下载 <code>/api/client/agent.py</code> 到 <code>~/.local/share/labmon/labmon_agent.py</code>）：</span><button class="btn mini-btn" type="button" data-copy="${esc(st.agentGuide.install_cmd)}">复制常驻安装命令</button></div>
        <code class="v" style="word-break:break-all">${esc(st.agentGuide.install_cmd)}</code>` : ""}
      ${st.agentGuide?.win_install_cmd ? `<div class="secret-sub-hd"><span class="sm mut">原生 Windows（PowerShell，免提权无弹窗计划任务；已装客户端也可直接 <code>python -m labmon.labmon_agent install …</code>）：</span><button class="btn mini-btn" type="button" data-copy="${esc(st.agentGuide.win_install_cmd)}">复制 Windows 安装命令</button></div>
        <code class="v" style="word-break:break-all">${esc(st.agentGuide.win_install_cmd)}</code>` : ""}
    </div>`
    : `<div class="sm mut" style="margin-top:8px">保存后将自动颁发绑定此主机的受限客户端令牌与 macOS / Linux / Windows 常驻安装命令（无需开放 SSH 端口，仅接受白名单队列与 worker 控制动作）。</div>`) : "";
  const keyCardRaw = isAg ? agentCard : (st.key ? `<div class="secret" role="status">
      <div class="row wrap"><b>看板专用公钥（零私钥上传）</b><span class="sm mut">${esc(st.key.fingerprint || "")}</span><span class="sp"></span>
        <button class="btn mini-btn" type="button" data-copy="${esc(st.key.pubkey)}">复制公钥</button>
        ${can ? `<button class="btn mini-btn" type="button" data-ext="rotate" ${dis}>轮换密钥</button>` : ""}</div>
      <div class="secret-sub-hd"><span class="sm mut">将下面命令粘贴到目标机执行一次，授权看板公钥登录（私钥仅留看板本机隔离目录，绝不索要个人私钥）：</span><button class="btn mini-btn" type="button" data-copy="${esc(st.key.auth_cmd)}">复制授权命令</button></div>
      <code class="v" style="word-break:break-all">${esc(st.key.auth_cmd)}</code></div>`
    : `<div class="sm mut" style="margin-top:8px">${f.ssh_key === "system" ? "使用看板宿主机的默认 SSH 密钥（仅管理员可用）。" : "保存后将自动为这台主机生成专属 Ed25519 公钥与一行 authorized_keys 授权命令（零私钥上传）。"}</div>`);
  const hasExistingCred = !st.isNew && ((isAg && !!(st.agentTok || st.agentInfo)) || (!isAg && !!st.key));
  const credSummary = isAg
    ? `安装命令与 Agent 令牌（${st.agentRT?.online ? "当前在线" : st.agentInfo?.prefix ? `前缀 ${st.agentInfo.prefix}…` : "等待首次连接"}）`
    : `看板专用公钥与授权命令（${st.key?.fingerprint || "已生成"}）`;
  const keyCard = hasExistingCred && !st.agentTok && !st.keyFresh
    ? `<details class="dfold ext-key-fold" data-extkey${st.keyOpen ? " open" : ""}><summary><span class="sm">查看 ${esc(credSummary)}</span></summary><div style="margin-top:8px">${keyCardRaw}</div></details>`
    : keyCardRaw;
  const testRes = st.test ? (st.test.ok
    ? `<div class="rn-state">${esc(st.test.msg || "连通正常")}</div>`
    : `<div class="rn-err">${esc(st.test.error || "连通失败")}${st.test.hint ? `<div class="sm mut" style="margin-top:4px">建议：${esc(st.test.hint)}</div>` : ""}</div>`) : "";
  const mainForm = `<div class="aform ext-grid">
      <div class="field ext-span"><span>接入方式 ${helpTip("ext_transport")}</span><div class="seg form-seg" role="radiogroup" aria-label="接入方式">
        <button type="button" role="radio" aria-checked="${!isAg}" class="${!isAg ? "on" : ""}" data-extseg="transport" data-val="ssh" ${dis}>SSH 连接</button>
        <button type="button" role="radio" aria-checked="${isAg}" class="${isAg ? "on" : ""}" data-extseg="transport" data-val="agent" ${dis}>客户端直连（免开 SSH）</button>
      </div><div class="sm mut">${isAg ? "经本机客户端主动连接看板，无需开放 SSH 端口，适合个人电脑与内网固定服务器" : "看板经专用 Ed25519 公钥连目标机（零私钥上传）"}</div></div>
      ${inp("id", "主机 ID", isAg ? "mac-studio" : "ext-4090", st.isNew ? "" : "readonly")}
      ${inp("label", "显示名称", isAg ? "MacBook / 实验室固定机" : "外租 4090 / WSL2-本机")}
      <div class="field ext-span"><span>平台类型 ${helpTip("ext_lease")}</span><div class="seg form-seg" role="radiogroup" aria-label="平台类型">
        <button type="button" role="radio" aria-checked="${f.platform_kind === "other"}" class="${f.platform_kind === "other" ? "on" : ""}" data-extseg="platform_kind" data-val="other" ${dis}>外租平台</button>
        <button type="button" role="radio" aria-checked="${f.platform_kind === "none"}" class="${f.platform_kind === "none" ? "on" : ""}" data-extseg="platform_kind" data-val="none" ${dis}>自有机器</button>
      </div><div class="sm mut">${f.platform_kind === "other" ? "只做租期提醒，不做平台操作" : "个人电脑（Mac/Windows/Linux）或实验室固定独立服务器"}</div></div>
      ${f.platform_kind === "other" ? inp("lease_until", "租期到期（可选）", "2026-12-01 18:00", "", "ext-span") : ""}
      ${isAg ? "" : `${inp("ssh", ME?.admin ? "SSH 地址（留空为看板本机）" : "SSH 地址（user@host）", "ubuntu@203.0.113.10")}
      ${inp("port", "SSH 端口", "22", 'type="number" min="1" max="65535"')}
      ${ME?.admin ? `<div class="field ext-span"><span>SSH 密钥</span><div class="seg form-seg" role="radiogroup" aria-label="SSH 密钥">
        <button type="button" role="radio" aria-checked="${f.ssh_key !== "system"}" class="${f.ssh_key !== "system" ? "on" : ""}" data-extseg="ssh_key" data-val="managed" ${dis}>看板专用</button>
        <button type="button" role="radio" aria-checked="${f.ssh_key === "system"}" class="${f.ssh_key === "system" ? "on" : ""}" data-extseg="ssh_key" data-val="system" ${dis}>宿主机默认</button>
      </div></div>` : ""}`}
    </div>${keyCard}`;
  const shareFormHtml = `<div class="aform ext-grid">${ownerSec}${sharePickerHtml}</div>`;
  const shareTitle = isPersonal ? "归属与共享成员" : "主机归属";
  const shareSec = dSec(shareTitle, shareFormHtml,
    isShareMode ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(st.id))}">完整主机配置</button>` : "");
  const shareCnt = (f.users || []).length;
  const shareSummary = isPersonal
    ? `机主 ${effOwner || "本人"} · ${shareCnt ? `已共享给 ${shareCnt} 人` : "仅本人使用"}`
    : "实验室公共固定机";
  const shareFoldSec = `<section class="card"><details class="dfold ext-share-fold" data-extshare${st.shareOpen || st.revokeConfirm ? " open" : ""}>
      <summary><b>${shareTitle}</b><span class="sm mut">（${esc(shareSummary)}）</span></summary>
      <div class="aform ext-grid" style="margin-top:8px">${ownerSec}${sharePickerHtml}</div>
    </details></section>`;
  const quotaBodyHtml = `<div class="sm mut" style="margin-bottom:8px">设置该主机允许 labmon 使用的资源上限，避免实验抢占个人电脑日常交互（修改后无需重启 worker 自动生效；macOS 默认保留 2 核，外部占卡默认暂停放行）。</div>
    <div class="aform ext-grid">
      ${inp("cpu_quota", "CPU 核数上限", "留空自动（Mac 留 2 核）", 'type="number" min="1"')}
      ${inp("mem_quota_gb", "内存上限（GiB）", "留空按宿主机自动", 'type="number" min="1"')}
      ${inp("vram_quota_gb", "单卡显存上限（GiB）", "留空按卡满额", 'type="number" min="1"')}
      ${inp("mps_vram_gb", "MPS 显存上限（GiB）", "仅 Apple Silicon 用", 'type="number" min="1"')}
      <label class="sm pop-ck ext-span"><input type="checkbox" data-extf="allow_shared_gpu" ${f.allow_shared_gpu ? "checked" : ""} ${dis}> 外部（如宿主机桌面/游戏）占卡时允许按剩余显存共享放行（默认整卡暂停，个人电脑与 WSL2 建议关闭）</label>
    </div>`;
  const quotaSec = dSec("资源上限（防卡顿）", quotaBodyHtml, helpTip("ext_quota"));
  const hasWslWarn = /^\/mnt\/[a-zA-Z](?:\/|$)/.test((f.data_root || "").trim());
  const wslMntWarn = hasWslWarn
    ? `<div class="sm ext-span" style="color:var(--warn)">⚠ 路径指向 Windows 盘（WSL2 9p 挂载），大量小文件、日志与检查点读写极慢；WSL2 下建议改到 Linux ext4 盘（如 ~/.local/share/labmon/work）</div>` : "";
  const isSharedHost = !!ME?.admin && extIsShared(f);
  const advDirty = hasWslWarn
    || !!f.allow_outside_root
    || (f.python || "python3").trim() !== "python3"
    || (f.data_root || "~/.local/share/labmon/work").trim() !== "~/.local/share/labmon/work"
    || String(f.disk_warn_gb ?? "20") !== "20"
    || String(f.disk_stop_gb ?? "10") !== "10"
    || String(f.disk_quota_gb ?? "").trim() !== "";
  const adv = `<details class="dfold" data-extadv${st.advOpen || advDirty ? " open" : ""}>
      <summary>高级选项（工作目录、原地直跑、Python 与磁盘水位）</summary>
      <div class="aform ext-grid" style="margin-top:8px">
        ${inp("data_root", "工作目录", isAg ? "~/.local/share/labmon/work 或 D:/labmon-work" : "~/.local/share/labmon/work", "", "ext-span")}
        ${wslMntWarn}
        <label class="sm pop-ck ext-span"><input type="checkbox" data-extf="allow_outside_root" ${f.allow_outside_root ? "checked" : ""} ${dis}> 允许在工作目录外原地运行项目（<code>labmon queue new</code> 自动将状态与日志外置到工作目录 <code>runs/</code>，不污染 Git 仓库；仍禁止敏感系统目录） ${helpTip("ext_outside")}</label>
        ${isSharedHost ? `<div class="sm mut ext-span">当前为多人共享/公共主机，非机主成员始终受目录围栏约束；原地直跑仅建议个人专用本机按需开启。</div>` : ""}
        ${inp("python", "远端 Python", isAg ? "python3 或 C:/Python311/python.exe" : "python3")}
        ${inp("disk_quota_gb", "工作区配额（GiB）", "留空不限", 'type="number" min="1"')}
        ${inp("disk_warn_gb", "磁盘预警线（GiB）", "20", 'type="number" min="0"')}
        ${inp("disk_stop_gb", "磁盘停止线（GiB）", "10", 'type="number" min="0"')}
      </div></details>`;
  const delOpen = popIs("ext-del", st.id);
  const delHint = isAg ? "将从主机清单移除并同步吊销 Agent 主机令牌、清理服务端状态。" : "将从主机清单移除并同步销毁看板专用私钥、断开 SSH 长连接。";
  const delPop = !st.isNew && can ? popConfirm(
    `<button class="btn danger" type="button" data-ext="delask" ${dis}>删除外部主机</button>`,
    delOpen,
    !delOpen ? "" : `<b>确认删除外部主机 ${esc(st.id)}？</b><div class="sm mut">${delHint}</div>
      <label class="sm pop-ck"><input type="checkbox" data-extf="forceDel" ${st.forceDel ? "checked" : ""}> 强制删除（即使仍有排队或在跑任务）</label>${st.err ? `<div class="rn-err">${esc(st.err)}</div>` : ""}`,
    `<button class="btn pri dz" type="button" data-ext="delgo" ${dis}>确认删除</button>`, true) : "";
  const dangerSec = delPop ? `<section class="card dz"><div class="dz-r"><div><b>删除外部主机</b><div class="sm mut">${delHint}</div></div><span class="pop-l">${delPop}</span></div></section>` : "";
  const revBox = extRevokeConfirmBox(st, dis);
  const saveTxt = st.busy ? "保存中…" : st.isNew ? (isAg ? "保存并生成 Agent 令牌" : "保存并生成公钥") : isShareMode ? "保存共享设置" : "保存修改";
  const manualOpen = !!(st.manualOpen || st.err || st.msg || st.key || st.agentTok);
  const aiHostSec = st.isNew ? (() => {
    const isServer = st.aiGroup === "server";
    const sceneId = isServer ? (st.aiServerType === "server_fixed" ? "server_fixed" : "server_temp") : "personal";
    const curScene = AI_HOST_SCENES[sceneId] || AI_HOST_SCENES.personal;
    const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
    const prompt = aiOnboardPrompt(urls.primary, ME?.entry, {kind: "host", scene: curScene.id, hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
    const colabBtn = LIVE && ME ? `<a class="btn mini-btn" href="#/colab">前往 Colab 池</a>` : "";
    const colabNote = `<div class="ai-colab-note"><span>Google Colab 临时算力会在实验会话里按需自动调用，无需在此接入。</span>${colabBtn}</div>`;
    return dSec("让 AI 帮你接入主机", aiPromptBox({
      prompt,
      copyLabel: "复制给 AI 的接入提示词",
      desc: curScene.desc,
      scenes: AI_HOST_GROUPS,
      activeScene: isServer ? "server" : "personal",
      sceneAttr: 'data-extseg="ai_group" data-val',
      sceneLabel: "机器类型",
      subScenes: isServer ? AI_SERVER_TYPES : null,
      activeSubScene: st.aiServerType === "server_fixed" ? "server_fixed" : "server_temp",
      subSceneAttr: 'data-extseg="ai_server_type" data-val',
      subSceneLabel: "服务器类型",
      previewOpen: false,
      showNever: isServer,
      extraActs: `<a class="btn mini-btn" href="${esc(DH.help("standalone"))}">查看接入说明</a>`,
      footHtml: colabNote,
    }), helpTip("ai_onboard"));
  })() : "";
  const extSubSec = (title, body, extra = "") => `<div class="ext-subsec"><div class="ext-subhd"><b>${esc(title)}</b>${extra}</div>${body}</div>`;
  const manualBody = st.isNew
    ? `${revBox}${extSubSec(shareTitle, shareFormHtml)}${extSubSec("基本信息与连接", mainForm)}${extSubSec("资源上限（防卡顿）", quotaBodyHtml, helpTip("ext_quota"))}<div class="ext-subsec">${adv}</div>`
    : `${revBox}${dSec("基本信息与连接", mainForm)}${shareFoldSec}${quotaSec}<section class="card">${adv}</section>`;
  const manualSaveRow = can
    ? `<div class="row wrap ext-manual-acts"><button class="btn pri" type="button" data-ext="save" ${dis || st.revokeConfirm ? "disabled" : ""}>${saveTxt}</button></div>`
    : `<div class="ext-manual-acts">${opsNote()}</div>`;
  const manualFold = `<details class="dfold ext-manual-fold" data-extmanual${manualOpen ? " open" : ""}>
      <summary><b>不用 AI，手动填写主机配置</b><span class="sm mut">（归属、连接、资源上限与高级选项）</span></summary>
      <div class="ext-manual-body">${manualBody}${manualSaveRow}</div>
    </details>`;
  const foot = st.isNew
    ? `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose ${dis}>关闭</button></div></footer>`
    : can ? `<footer class="dft"><div class="rn">
      <button class="btn pri" type="button" data-ext="save" ${dis || st.revokeConfirm ? "disabled" : ""}>${saveTxt}</button>
      ${!isShareMode ? `<button class="btn" type="button" data-ext="test" ${st.testing || st.busy ? "disabled" : ""}>${st.testing ? "测试中…" : "测试连通"}</button>` : ""}
      <button class="btn" type="button" data-dclose ${dis}>关闭</button></div></footer>` : `<footer class="dft">${opsNote()}</footer>`;
  const sections = st.isNew
    ? `${aiHostSec}${manualFold}`
    : isShareMode
    ? `${revBox}${shareSec}`
    : `${manualBody}${dangerSec}`;
  return dHead(`<span class="fav">${icon(isShareMode ? "users" : "server")}</span>`,
      st.isNew ? "接入主机" : isShareMode ? `共享主机 · ${esc(st.id)}` : `主机配置 · ${esc(st.id)}`,
      st.isNew ? "选择机器类型复制给 AI 引导接入，或展开手动配置"
        : isShareMode ? "管理这台个人主机的共享成员；机主项目优先，共享成员按目录隔离"
        : (isAg ? "独立工作盘，通过本机客户端直连看板，无需开放 SSH" : "独立工作盘，使用看板专用公钥经 SSH 连接，不触发平台操作"))
    + `<div class="db">${st.loading ? `<div class="empty">正在读取配置…</div>` : ""}${st.msg ? `<div class="rn-state">${esc(st.msg)}</div>` : ""}${st.err && !delOpen ? `<div class="rn-err">${esc(st.err)}</div>` : ""}${testRes}${sections}</div>${foot}`;
}

// 轻量「+ 新项目」引导抽屉（#/project/new，#690 U3b / Q16）：仅复制 AI 登记项目提示词，不新增网页直接建项目的后端写接口
function newProjectDrawer() {
  const urls = guideBoardUrls(null, {me: (typeof ACC !== "undefined" && ACC.me) || ME});
  const prompt = aiOnboardPrompt(urls.primary, ME?.entry, {kind: "project", hasCa: urls.hasCa, lanUrl: urls.lanUrl, publicUrl: urls.pubUrl});
  const steps = `<ol class="onboard-list sm">
    <li>AI 会先查同课题是否已登记，再按 <code>lab-experiments</code> skill 复用项目或登记新项目。</li>
    <li>登记完成后项目会自动出现在总览与侧边栏，无需在网页手动填写表单。</li>
  </ol>`;
  const manual = `<details class="dfold" style="margin-top:8px"><summary class="sm mut">不用 AI，手动在项目目录命令行登记</summary>
    <div class="sm mut" style="margin-top:6px;line-height:1.6">先确认看板上还没有同课题项目，再按顺序执行：<code>labmon host list</code> 查看可用算力 → <code>labmon project init &lt;主机|pool|pool:&lt;id&gt;&gt; &lt;项目名&gt;</code> 初始化远端项目目录 → 在本地项目根目录编写 <code>monitor.toml</code> → <code>labmon check -c monitor.toml</code> 校验 → <code>labmon project push -c monitor.toml</code> 正式登记到看板。详细流程见 <a href="${esc(DH.help("quickstart"))}">快速上手</a>。</div></details>`;
  return dHead(`<span class="fav">${icon("plus")}</span>`, "新项目", ONBOARD.projectRule + ONBOARD.projectReuse)
    + `<div class="db">${dSec("让 AI 帮你登记新项目", aiPromptBox({
        prompt,
        copyLabel: "复制给 AI 的登记项目提示词",
        desc: "在课题 / 论文代码根目录打开 AI 编码助手，粘贴这段提示词。",
        previewOpen: false,
        showNever: false,
        extraActs: `<a class="btn mini-btn" href="${esc(DH.help("quickstart"))}">快速上手</a>`,
      }) + steps + manual, helpTip("ai_onboard"))}</div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>关闭</button></div></footer>`;
}
function googleEmailSec(M) {
  if (!M?.account) return "";
  if (LIVE && (!ACC.at.googleEmail || ACC.googleEmailUser !== M.name)) accLoad("googleEmail");
  const valid = ACC.googleEmailUser === M.name ? ACC.googleEmail : null;
  const ge = valid?.google_email || null;
  const loading = !!ACC.load.googleEmail && !valid;
  const open = popIs("acc-gemail", M.name);
  const draft = open ? (POP.draft || {}) : {};
  const editPop = accountFormPop("gemail", M.name, ge ? "修改" : "设置", `
    <label>Google 邮箱<input class="ain" id="acge" type="email" data-pop-field="ge" value="${esc(draft.ge ?? (ge || ""))}" placeholder="如 name@example.com" autocomplete="email" required></label>
    <p class="sm mut">修改后将先撤销旧邮箱的托管共享，再自动共享给新邮箱（同步覆盖你已加入的全部 Colab 池）。</p>`);
  const rmPop = ge ? popConfirm(
    `<button type="button" class="btn" data-acc="gemail-rm" ${ACC.busy ? "disabled" : ""}>清空</button>`,
    popIs("acc-gemailrm", M.name),
    `<b>清空 Google 邮箱？</b><div class="rn-note">将撤销你已加入 Colab 池的托管 Google Drive 目录共享；你的算力使用资格与历史文件均会保留，之后可随时重新填写邮箱恢复自动共享。</div>${accLine("pop")}`,
    accGo("gemail-rmgo", M.name, "确认清空", true)) : "";
  const valHtml = loading
    ? `<span class="account-target mut" data-google-email-val="1">正在读取…</span>`
    : ge
      ? `<span class="account-target mono" data-google-email-val="1">${esc(ge)}</span>`
      : `<span class="account-target mut" data-google-email-val="1">未设置</span>`;
  const loadErr = ACC.loadError.googleEmail
    ? `<div class="rn-err">${esc(ACC.loadError.googleEmail)} <button type="button" class="lnk" data-acc="gemail-reload">重试</button></div>` : "";
  return dSec("Google 邮箱", `<div class="row wrap account-push account-gemail">${valHtml}${editPop}${rmPop}</div>
    <div class="sm mut" style="margin-top:6px">用于接收共享 Colab 池的个人 Google Drive 目录自动共享；仅本人、已加入池的池主及该池授权管理员在管理视图可见。</div>${loadErr}${accLine("gemail")}`, helpTip("colab_drive"));
}
function mePage(tab, r = null) {
  if (!LIVE || !ME) return `<div class="card"><div class="empty">账号要经看板服务（labmon serve）打开才看得到。</div></div>`;
  if (!ACC.at.me) accLoad("me");
  const M = ACC.me || ME, info = M.scope_info || {};
  const pwSub = M.account ? accountFormSubPop("pw", M.name, "修改口令", `
    <input type="text" name="username" autocomplete="username" value="${esc(M.name)}" hidden>
    <label>原口令<input class="ain" id="acpo" type="password" autocomplete="current-password" required></label>
    <label>新口令<input class="ain" id="acpn" type="password" autocomplete="new-password" required></label>
    <label>确认新口令<input class="ain" id="acpn2" type="password" autocomplete="new-password" required></label>
    <p class="sm mut">修改后，其他浏览器需要重新登录。</p>`) : null;
  const avRmSub = M.account && M.avatar_v ? avatarRemoveSubPop(M) : null;
  const avInner = ACC.av ? `<span class="uav has-av" aria-hidden="true"><img class="av-img" src="${esc(ACC.av.data)}" alt=""></span>` : accAv(M.name);
  const accBusy = !!ACC.busy;
  const avEl = M.account
    ? `<button type="button" class="acc-av-btn" data-acc="av-pick" aria-label="更换头像" ${tip("点击更换头像")} ${accBusy ? "disabled" : ""}>${avInner}<span class="acc-av-ov" aria-hidden="true">更换</span></button>`
    : avInner;
  const avFileInp = M.account ? `<input type="file" id="acavfile" data-avfile accept="image/png,image/jpeg,image/webp" hidden>` : "";
  const accMenu = M.account ? popMenu("acc-actions", M.name, {label: "账号操作", disabled: accBusy}, [
    {label: "修改口令", ico: "lock", id: "open-pw", attrs: 'data-acc="open-pw"'},
    {label: "更换头像", ico: "user", disabled: accBusy, attrs: 'data-acc="av-pick"'},
    M.avatar_v ? {sep: true} : null,
    M.avatar_v ? {label: "恢复默认头像", ico: "undo", danger: true, disabled: accBusy, attrs: 'data-acc="av-rm"'} : null,
  ], {subPops: [pwSub, avRmSub]}) : "";
  const avPrev = M.account && ACC.av ? `<div class="av-prev" role="status"><span class="uav s has-av" aria-hidden="true"><img class="av-img" src="${esc(ACC.av.data)}" alt=""></span>
      <span class="sm">已居中裁剪为 ${AV_SIZE}×${AV_SIZE}（约 ${Math.max(1, Math.round(ACC.av.bytes / 1024))} KiB），确认后生效</span><span class="sp"></span>
      <button type="button" class="btn pri mini-btn" data-acc="av-save" ${ACC.busy ? "disabled" : ""}>${ACC.busy ? "上传中…" : "保存头像"}</button>
      <button type="button" class="btn mini-btn" data-acc="av-cancel" ${ACC.busy ? "disabled" : ""}>取消</button></div>` : "";
  const hostN = M.admin ? (D.hosts || []).length : myHosts().length;
  const poolN = M.admin ? (D.pool?.pools || []).length : Math.max((M.pools || []).length, (D.pool?.pools || []).length);
  const projN = M.admin ? (D.projects || []).length : (M.own || []).length;
  const sumParts = [
    hostN ? `可用 ${hostN} 台主机` : "",
    poolN ? `${poolN} 个算力池` : "",
    projN ? `${projN} 个项目` : "",
  ].filter(Boolean);
  const head = `<section class="card"><div class="acc-hd">${avEl}${avFileInp}<div class="who"><div class="acc-name"><b>${esc(M.name)}</b>
      <span class="badge ${M.admin ? "b-ok" : "b-mute"}">${esc(M.role_name)}</span>${M.admin ? `<span class="badge b-mute">从${esc(M.entry_name)}来</span>` : ""}</div>
      <div class="sm mut acc-can">${esc(meCan(M, info))}</div>${sumParts.length ? `<div class="sm mut acc-summary">${esc(sumParts.join(" · "))}</div>` : ""}</div>
      ${M.account ? `<div class="acc-hd-actions">${accMenu}<button class="btn" data-acc="out">${icon("power")}退出登录</button></div>` : ""}</div>${avPrev}${accLine("av")}${accLine("pw")}${accLine("top")}${ACC.loadError.me ? `<div class="rn-err">${esc(ACC.loadError.me)}</div>` : ""}</section>`;
  if (!M.account) return head + clientSec(M) + `<div class="card"><div class="empty">用令牌打开的页面不能改账号：在浏览器里登录后再来。</div></div>`;
  if (tab === "push") return head + pushSec(M) + sessionPushSec(M) + recentPushSec(M);
  if (tab === "security") {
    const ss = M.sessions || [], tk = M.tokens || [];
    const sess = dSec("登录的浏览器", (ss.length ? `<div class="ulist">${ss.map(x => accItem(x, info)).join("")}</div>`
      : `<div class="empty">没有。</div>`) + accLine("session"), `${helpTip("acc_sessions")}<span class="sm mut">${ss.length} 个，30 天没用的自动过期</span>`);
    const draft = popIs("acc-tok", M.name) ? POP.draft : {};
    const sel = draft.toks || (M.token_scopes || [])[0];
    const opts = (M.token_scopes || []).map(s => `<label class="rg-to"><input type="radio" name="acs" data-pop-field="toks" value="${esc(s)}"${s === sel ? " checked" : ""}><span><b>${esc(info[s]?.[0] || s)}</b>${info[s]?.[1] ? `<div class="sm mut">${esc(info[s][1])}</div>` : ""}</span></label>`).join("");
    const hasAdmScope = !!(M.admin && (M.token_scopes || []).includes("admin"));
    const admOpt = hasAdmScope ? `<div class="field" id="acne-wrap"${sel === "admin" ? "" : " hidden"}>${
      M.entry === "lan"
        ? `<label class="pop-ck"><input type="checkbox" id="acne" data-pop-field="tokne"${draft.tokne ? " checked" : ""}><span>长期有效（无限期，仅限个人可信本机，可随时吊销）</span></label>`
        : `<label class="pop-ck"><input type="checkbox" id="acne" disabled><span>长期有效（仅内网可签发长期管理员令牌）</span></label>`
    }</div>` : "";
    const tokPop = accountFormPop("tok", M.name, "创建令牌", `
      <label>名称<input class="ain" id="acn" data-pop-field="tokn" value="${esc(draft.tokn || "")}" placeholder="如：部署脚本" maxlength="40" autocomplete="off"></label>
      <div class="field"><span>能做什么</span><div class="rg-tos" id="acs" role="radiogroup" aria-label="能做什么">${opts}</div></div>${admOpt}`);
    const tokBody = `<div class="sm mut" style="margin-bottom:8px">日常命令行/AI 用 <code>labmon login</code> 自动生成，一般无需手动新建；仅独立脚本（部署、备份、Colab 无头接入）才需手动创建。请求头带 <code>Authorization: Bearer &lt;令牌&gt;</code>，原文只在建好时显示一次，看板只存哈希。</div>
      ${tk.length ? `<div class="ulist">${tk.map(x => accItem(x, info)).join("")}</div>` : `<div class="empty">还没有令牌。</div>`}
      ${accShow("tok")}${accLine("tok")}`;
    let toks = "";
    if (M.admin) {
      toks = dSec("令牌", tokBody, `${helpTip("acc_tokens")}<span class="sm mut">${tk.length} 个 · 日常用 <code>labmon login</code> 自动生成</span><span class="sp"></span>${tokPop}`);
    } else {
      const tokOpen = !!(r?.openTokens || ACC.tokOpen || popIs("acc-tok", M.name) || ACC.show?.k === "tok" || ACC.msg?.k === "tok" || ACC.err?.k === "tok");
      toks = `<section class="card"><details class="dfold tok-fold" data-tokfold${tokOpen ? " open" : ""}>
        <summary class="tok-sum"><b>高级：手动创建脚本令牌</b><span class="sm mut">${tk.length ? `已有 ${tk.length} 个` : "日常用 labmon login 自动管理，一般无需手动创建"}</span></summary>
        <div class="tok-body"><div class="row wrap" style="gap:8px;align-items:center;margin-bottom:8px">${helpTip("acc_tokens")}<span class="sp"></span>${tokPop}</div>${tokBody}</div>
      </details></section>`;
    }
    return head + sess + toks;
  }
  return head + googleEmailSec(M) + clientSec(M);
}
function accStatus(u, brief = false) {
  if (u.lock) return `<span class="badge b-bad">${brief ? "已锁定" : `锁到 ${tsNear(u.lock)}`}</span>`;
  if (u.pw) return brief ? "" : `<span class="badge b-ok">可登录</span>`;
  if (u.setup > Date.now() / 1000) return `<span class="badge b-warn">等设口令${brief ? "" : ` · ${tsNear(u.setup)} 前有效`}</span>`;
  return `<span class="badge b-bad">设置码已过期</span>`;
}
// 人员卡上「看板账号」那一行（#15）：账号的角色与要处理的状态单独一行、带标签，不与下面服务器那一行（人员在组内的状态）混在一起
function accountCardStatus(u, roles, known = true) {
  const k = '<span class="pk">看板账号</span>';
  // 账号列表没取到（公网入口不取、只读令牌、正在读或读不了）：不说“未开通”（#17）
  if (!known) return `<div class="people-meta sm">${k}<span class="mut">${accLan() ? "—" : "在内网入口查看"}</span></div>`;
  if (!u) return `<div class="people-meta sm">${k}<span class="mut">未开通</span></div>`;
  const lagging = u.tokens.filter(t => t.client_commit && ["outdated", "below_minimum"].includes(t.client_status)).length;
  const status = accStatus(u, true);
  const alert = status || (u.fleet_person_error ? `<span class="badge b-bad" ${tip(u.fleet_person_error)}>关联有误</span>`
    : lagging ? `<span class="badge b-warn">${lagging} 个待更新</span>` : "");
  return `<div class="people-meta sm">${k}<span${u.name !== u.fleet_person ? ` ${tip("账号 " + u.name)}` : ""}>${esc(roles?.[u.role] || u.role)}</span>${alert}</div>`;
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
  const role = popConfirm(b("role", "mini-btn", "更改角色", last, last ? "最后一个管理员撤不掉：先把别人设为管理员" : ""), pk("role"),
    (adm ? `<b>把 ${n} 改成普通用户</b>：这人的会话与令牌从下一次请求起按项目和主机授权，看不到组内服务器、平台操作与账号。${self ? `<div class="pop-w">这是你自己：改完你就不能再管账号了。</div>` : ""}`
      : `<b>把 ${n} 设为管理员</b>：此账号可以管理所有项目和账号。<div class="sm mut">续租、开关机、换人和借卡可从内网操作，也可按账号开启公网平台操作。</div>`) + err, accGo("rolego", u.name, adm ? "改成普通用户" : "设为管理员"));
  const publicops = adm ? popConfirm(b("publicops", "mini-btn", u.public_ops ? "关闭" : "开启", ME.entry !== "lan", ME.entry !== "lan" ? "从内网入口修改此设置" : ""), pk("publicops"), `<b>${u.public_ops ? "关闭" : "开启"} ${n} 的公网平台操作</b><p>包括续租、开关机、换人、借还和保活管理。</p>${err}`, accGo("publicopsgo", u.name, "确认")) : "";
  const sshSetup = popConfirm(
    b("sshsetup", "mini-btn", u.ssh_setup ? "改为不要" : "改为要", ME.entry !== "lan", ME.entry !== "lan" ? "从内网入口修改此设置" : ""),
    pk("sshsetup"),
    (u.ssh_setup
      ? `<b>将 ${n} 的「连服务器 SSH」设为不要（已配好）</b><p>表示这人已配好连服务器的 SSH：看板 AI 提示词与手动安装区将省略配 SSH 步骤，上传代码沿用本机已配好的 SSH 连接。</p>`
      : `<b>为 ${n} 开启「连服务器 SSH」</b><p>表示这人尚未配好连服务器的 SSH：记得私下把固定 SSH 私钥文件发给这人；这人登录后，看板 AI 提示词与手动安装区会自动附带实验室 SSH 配置步骤。</p>`) + err,
    accGo("sshsetupgo", u.name, "确认"));
  const sshSetupHint = u.ssh_setup && !u.has_lab_ssh
    ? `<div class="sm mut" style="flex-basis:100%">暂无已分配的实验室 SSH 主机，分配主机或加入共有池后生效</div>` : "";
  const opsItems = [
    !self ? {label: "重置口令", sub: "生成 24 小时设置码并吊销现有令牌", attrs: `data-acc="reset" data-n="${n}"`} : null,
    {label: "吊销全部会话与令牌", sub: nk ? `${u.sessions.length} 个会话、${u.tokens.length} 个令牌` : "当前无会话与令牌", disabled: !nk, attrs: `data-acc="urv" data-n="${n}"`},
    !self ? {sep: true} : null,
    !self ? {label: "删除账号", sub: last ? "最后一个管理员删不掉" : "会话、令牌与推送一并删除", danger: true, disabled: last, attrs: `data-acc="rm" data-n="${n}"`} : null,
  ];
  const opsMenu = popMenu("acc-ops", u.name, {label: "账号操作", cls: "mini-btn", id: "acc-ops-" + u.name}, opsItems, {
    subPops: [
      {open: !self && pk("reset"),
        body: `<b>重置 ${n} 的口令</b>：原口令立即失效，这人已登录的浏览器都要重新登录，${u.tokens.length ? `${u.tokens.length} 个令牌一并吊销（命令行与实验会话要重新 labmon login）` : "令牌也一并吊销"}。给一个新的设置码（24 小时有效），交给这人在登录页设新口令。${err}`,
        go: accGo("resetgo", u.name, "重置")},
      {open: pk("urv"),
        body: `<b>吊销 ${n} 的全部会话与令牌</b>（${u.sessions.length} 个会话、${u.tokens.length} 个令牌）：下一次请求就失效，口令不变。${err}`,
        go: accGo("urvgo", u.name, "吊销")},
      {open: !self && pk("rm"),
        body: `<b>删除账号 ${n}</b>：这人的会话、令牌与推送配置一并删除，名下项目归管理员。${err}`,
        go: accGo("rmgo", u.name, "删除", true)},
    ],
  });
  const pick = L.hosts || [], open = pk("hosts");
  const hostHint = L.hosts_error ? "主机清单暂不可用" : "主机清单里没有可分配的主机";
  const edit = adm ? "" : popConfirm(b("hosts", "mini-btn", "分配主机", !pick.length, !pick.length ? hostHint : ""),
    open, open ? `<div class="rg-tos">${pick.map(h => h.standalone
      ? `<label class="rg-to mut"><input type="checkbox"${h.all_users || POP.sel.has(h.id) ? " checked" : ""} disabled><b>${esc(h.label)}</b><span class="sm mut">${esc(h.id)} · ${h.all_users ? "全组成员 · " : ""}<a href="#/pool/shared">在算力池页修改</a></span></label>`
      : `<label class="rg-to"><input type="checkbox" data-achost="${esc(h.id)}"${POP.sel.has(h.id) ? " checked" : ""}><b>${esc(h.label)}</b><span class="sm mut">${esc(h.id)}${h.returned ? " · 已归还" : ""}</span></label>`
    ).join("")}</div>${err}` : "",
    accGo("hostsgo", u.name, "保存"), true);
  const ownerOpts = `<option value="">归管理员（无特定主人）</option>` + (L.users || []).map(x => `<option value="${esc(x.name)}"${x.name === u.name ? " selected" : ""}>${esc(x.name)}${x.role === "admin" ? "（管理员）" : ""}</option>`).join("");
  const projects = (u.projects || []).map(id => {
    const eid = esc(id);
    const lbl = visibleProject(id) ? `<a href="#/p/${encodeURIComponent(id)}">${esc(pname(id))}</a>` : `<code>${eid}</code>`;
    const poOpen = popIs("acc-powner", id);
    const poBtn = `<button class="btn mini-btn" data-acc="powner" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>移交</button>`;
    const poPop = popConfirm(poBtn, poOpen, poOpen ? `<b>移交项目 ${eid}</b><label class="field"><span>新主人</span><select class="ain" id="acpo-u">${ownerOpts}</select></label>${err}` : "",
      `<button class="btn pri" data-acc="pownergo" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>确认移交</button>`);
    return `<span class="row wrap" style="gap:4px;display:inline-flex;align-items:center">${lbl}${poPop}</span>`;
  }).join(" ") || "暂无直接归属项目";
  const archList = u.archived || [];
  const archRows = archList.map(a => {
    const eid = esc(a.id), erev = esc(a.revision || ""), ttl = a.title && a.title !== a.id ? `${esc(a.title)}（<code>${eid}</code>）` : `<code>${eid}</code>`;
    const rBtn = `<button class="btn mini-btn" data-acc="prestore" data-n="${n}" data-p="${eid}" ${ACC.busy ? "disabled" : ""}>恢复</button>`;
    const dOpen = popIs("acc-pdel", a.id);
    const dBtn = `<button class="btn mini-btn danger" data-acc="pdel" data-n="${n}" data-p="${eid}" data-rev="${erev}" ${ACC.busy ? "disabled" : ""}>永久删除</button>`;
    const dPop = popConfirm(dBtn, dOpen, dOpen ? `<b>永久删除已归档项目 ${eid}</b><p class="sm mut">仅删除看板登记目录与归档记录，不动共享盘实验文件与用量日志；删完无法从已归档恢复。</p>${err}` : "",
      `<button class="btn pri dz" data-acc="pdelgo" data-n="${n}" data-p="${eid}" data-rev="${erev}" ${ACC.busy ? "disabled" : ""}>确认删除</button>`);
    return `<div class="acc-arch-row"><span class="acc-arch-ttl">${ttl}</span><span class="row" style="gap:4px;flex:none">${rBtn}${dPop}</span></div>`;
  }).join("");
  const archOpen = archList.some(a => popIs("acc-pdel", a.id));
  const archSec = archList.length
    ? `<details class="dfold acc-arch-fold"${archOpen ? " open" : ""}><summary class="sm mut">已归档项目（${archList.length}）</summary><div class="acc-arch-list">${archRows}</div></details>`
    : "";
  const poolDisp = (u.pools || []).map(poolEntryHtml);
  const hasExtra = !!(u.member_hosts?.length || poolDisp.length);
  const hosts = adm ? "全部主机 · 管理员权限" : L.hosts_error ? hostHint
    : (u.hosts?.length ? accountList(u.hosts) : hasExtra ? "未单独分配" : "未分配主机")
      + (poolDisp.length ? `<span class="sm mut">（所属算力池：${poolDisp.join("、")}）</span>` : "")
      + (u.member_hosts?.length ? `<span class="sm mut">（自动接入本人服务器：${accountList(u.member_hosts)}）</span>` : "");
  const access = permissionRow("账号角色", esc(L.roles[u.role] || u.role), role)
    + (adm ? permissionRow("公网平台操作", u.public_ops ? "已开启" : "未开启", publicops) : "")
    + permissionRow("连服务器 SSH", u.ssh_setup ? "要（需配固定私钥）" : "不要（已配好）", sshSetup + sshSetupHint)
    + permissionRow("手机推送", u.push ? '<span class="badge b-ok">已配置</span>' : '<span class="badge b-mute">未配置</span>',
      `<a class="btn mini-btn" href="${esc(logHref({cat: "notify", to: u.name}))}">推送记录 →</a>`)
    + permissionRow("直接归属项目", projects)
    + permissionRow("主机使用权限", hosts, edit);
  const items = xs => xs.length ? `<div class="ulist">${xs.map(x => accItem(x, L.scope_info, u.name)).join("")}</div>` : '<div class="empty">没有。</div>';
  const meta = [u.by ? `${esc(u.by)} ${tsNear(u.t)} 添加` : "", u.seen ? `最后用 ${tsNear(u.seen)}` : "还没用过"].filter(Boolean);
  const created = `<p class="account-created sm mut">${meta.join(" · ")}</p>`;
  const guideText = setupGuideText(u.name, undefined, {user: u, listing: L, board: L?.board});
  const guideCopyBtn = `<span class="sp"></span><button type="button" class="btn mini-btn" data-copy="${esc(guideText)}">复制接入指引</button>`;
  const guideSec = dSec("接入指引", `<p class="sm mut" style="margin:0 0 6px">含看板双入口、已开通算力与 AI 上手引导（${u.ssh_setup ? "含固定私钥连服务器 SSH" : "已配好连服务器的 SSH，省略配 SSH"}），<b>不含设置码与私钥</b>。</p>
    <details class="dfold guide-preview"><summary class="sm mut">预览接入指引全文（不含设置码与私钥）</summary><pre class="account-ai-pre">${esc(guideText)}</pre></details>`, guideCopyBtn);
  const opsFeedback = accShow("code", "list", u.name) + accLine("list");
  const opsSec = opsMenu || opsFeedback
    ? dSec("账号操作", opsFeedback || `<p class="sm mut" style="margin:0">重置口令、吊销会话或删除账号均需二次确认。</p>`, opsMenu ? `<span class="sp"></span>${opsMenu}` : "")
    : "";
  return `${dSec("访问权限", access + archSec + created)}
    ${guideSec}
    ${dSec("登录的浏览器", items(u.sessions), `<span class="sm mut">${u.sessions.length} 个</span>`)}
    ${dSec("令牌", items(u.tokens), `<span class="sm mut">${u.tokens.length} 个</span>`)}
    ${opsSec}`;
}
function onboardPop(n) {
  const open = popIs("acc-onboard", n), draft = open ? POP.draft : {};
  const btn = `<button class="btn mini-btn" id="open-onboard" data-acc="open-onboard" data-n="${esc(n)}"
    aria-haspopup="dialog" aria-expanded="${open}">开通账号</button>`;
  return popConfirm(btn, open, open ? `<form class="aform acc-pop-form" data-accf="onboard" method="post">
    <p class="sm mut">为 <b>${esc(n)}</b> 开通看板账号</p>
    <label>登录名<input class="ain" id="acun" data-pop-field="un" value="${esc(draft.un || "")}" maxlength="32" autocomplete="off" autocapitalize="off" spellcheck="false" required></label>
    <div class="field"><span>账号角色</span><div class="seg form-seg" id="acur" role="radiogroup" aria-label="账号角色">
      <button type="button" role="radio" aria-checked="${draft.ur !== "admin"}" class="${draft.ur !== "admin" ? "on" : ""}" data-pop-seg="ur" data-val="user">普通用户</button>
      <button type="button" role="radio" aria-checked="${draft.ur === "admin"}" class="${draft.ur === "admin" ? "on" : ""}" data-pop-seg="ur" data-val="admin">管理员</button>
    </div></div>
    <div class="field"><span>连服务器 SSH</span><div class="seg form-seg" id="acss" role="radiogroup" aria-label="连服务器 SSH">
      <button type="button" role="radio" aria-checked="${draft.ss !== "1"}" class="${draft.ss !== "1" ? "on" : ""}" data-pop-seg="ss" data-val="0">不要（已配好）</button>
      <button type="button" role="radio" aria-checked="${draft.ss === "1"}" class="${draft.ss === "1" ? "on" : ""}" data-pop-seg="ss" data-val="1">要（需配固定私钥）</button>
    </div></div>
    ${accLine("pop")}<div class="pop-b"><button class="btn pri" type="submit" ${ACC.busy ? "disabled" : ""}>开通账号</button>${popX}</div></form>` : "", null, true);
}
