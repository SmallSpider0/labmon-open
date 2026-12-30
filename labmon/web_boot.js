/* 总览与项目页共享轻壳纯 JSON 并发启动器（V2 M2-3/M2-4）：零运行时依赖，兼容在线轻壳与离线单文件。 */
(function (root) {
  "use strict";

  var BOOT_FALLBACK = {
    loading: "Loading…",
    waiting: "Initial collection has not finished yet. Retrying automatically.",
    mismatch: "Session identity does not match the snapshot. Please retry.",
    forbidden: "You don’t have access to this project.",
    not_found: "Project not found. It may have been deleted.",
    back_home: "Back to overview",
    net_err: "Unable to reach the board right now. Please retry.",
    net_retrying: "Connection interrupted. Retrying automatically ({n}/{max})…",
    http_err: "Failed to load initial data",
    script_err: "Failed to load page scripts. Please reload.",
    retry: "Retry",
    reload: "Reload",
  };

  var BOOT_NET_DELAYS = [1000, 2000, 4000];
  var bootTimer = 0;
  var bootClearTimer = null;
  var bootState = {busy: false, done: false, redirected: false, aborted: false, promise: null};

  function isTransientBootStatus(status) {
    return status === 502 || status === 504;
  }

  function formatBootText(key, lang, vars) {
    var s = bootText(key, lang);
    if (!vars) return s;
    return s.replace(/\{(\w+)\}/g, function (_, k) { return Object.prototype.hasOwnProperty.call(vars, k) ? String(vars[k]) : "{" + k + "}"; });
  }

  function bootMode(override) {
    var m = override || root.__LABMON_BOOT_MODE__ || "overview";
    return m === "project" ? "project" : "overview";
  }

  function bootLang(override) {
    var lang = override || root.__LABMON_BOOT_LANG__ || (root.document && root.document.documentElement && root.document.documentElement.lang) || "zh-CN";
    return lang === "en" ? "en" : "zh-CN";
  }

  function bootText(key, lang) {
    var eff = bootLang(lang);
    var dict = root.__LABMON_I18N__ && root.__LABMON_I18N__[eff] && root.__LABMON_I18N__[eff].common;
    var val = dict && dict["boot_" + key];
    if (typeof val === "string" && val) return val;
    return BOOT_FALLBACK[key] || key;
  }

  function escHtml(s) {
    return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function cancelBootTimer() {
    if (bootTimer && typeof bootClearTimer === "function") {
      bootClearTimer(bootTimer);
    }
    bootTimer = 0;
  }

  function abortPageBoot() {
    bootState.aborted = true;
    root.__LABMON_BOOT_ABORTED__ = true;
    cancelBootTimer();
  }

  function labmonToLogin() {
    var w = root;
    try {
      if (root.top && root.top !== root && root.top.location && root.top.location.pathname) w = root.top;
    } catch (e) { /* 嵌在别处：只跳自己 */ }
    var loc = w.location || {pathname: "/", href: "/", hash: ""};
    var p = loc.pathname || "/";
    var m = /(?:^|\/)(p\/[^/]+\/)(?:index\.html)?$/.exec(p);
    var next = m ? m[1] : "";
    var target = new URL((m ? "../../" : "") + "login?next=" + encodeURIComponent(next), loc.href).href + (loc.hash || "");
    loc.href = target;
  }

  function readOfflineBootstrapData(doc) {
    var d = doc || root.document;
    var el = d && typeof d.getElementById === "function" ? d.getElementById("labmon-offline-data") : null;
    if (!el) return null;
    return JSON.parse(el.textContent || "null");
  }

  function isPlainObject(v) {
    return !!v && typeof v === "object" && !Array.isArray(v);
  }

  function renderPanel(viewEl, msg, btnLabel, onAction, link) {
    if (!viewEl) return;
    if (!btnLabel && !link) {
      viewEl.innerHTML = '<div class="card empty" role="status" data-boot-state="loading">' + escHtml(msg) + "</div>";
      return;
    }
    var acts = "";
    if (btnLabel) {
      acts += '<button type="button" class="btn" data-boot-retry="1">' + escHtml(btnLabel) + "</button>";
    }
    if (link && link.href && link.label) {
      acts += (acts ? " " : "") + '<a class="btn" href="' + escHtml(link.href) + '" target="_top" data-boot-home="1">' + escHtml(link.label) + "</a>";
    }
    viewEl.innerHTML =
      '<div class="card empty" role="alert" data-boot-state="error">' +
      "<p>" + escHtml(msg) + "</p>" +
      '<div class="boot-acts">' + acts + "</div>" +
      "</div>";
    var btn = typeof viewEl.querySelector === "function" ? viewEl.querySelector("[data-boot-retry]") : null;
    if (btn && typeof btn.addEventListener === "function" && typeof onAction === "function") {
      btn.addEventListener("click", onAction);
    }
  }

  function defaultLoadScripts(urls, doc) {
    var d = doc || root.document;
    var head = d && (d.head || (typeof d.getElementsByTagName === "function" && d.getElementsByTagName("head")[0]) || d.documentElement);
    if (!head || typeof d.createElement !== "function") return Promise.reject(new Error("missing document head"));
    return Promise.all(urls.map(function (src) {
      return new Promise(function (resolve, reject) {
        var el = d.createElement("script");
        el.src = src;
        el.async = false;
        el.onload = function () { el.onload = el.onerror = null; resolve(src); };
        el.onerror = function () { el.onload = el.onerror = null; reject(new Error(src)); };
        head.appendChild(el);
      });
    }));
  }

  function defaultLoadSingleScript(src, doc) {
    return defaultLoadScripts([src], doc);
  }

  async function readJsonResp(fetchFn, url, cacheMode) {
    var r = await fetchFn(url, {cache: cacheMode, credentials: "same-origin"});
    if (r.status === 401 || r.status === 403 || r.status === 404 || r.status === 503) return {status: r.status, ok: false};
    if (!r.ok) return {status: r.status || 0, ok: false};
    var body;
    try {
      body = await r.json();
    } catch (e) {
      return {status: r.status || 200, ok: false, badJson: true};
    }
    if (!isPlainObject(body)) return {status: r.status || 200, ok: false, badJson: true};
    return {status: r.status, ok: true, body: body};
  }

  async function fetchBootPair(fetchFn, meUrl, snapUrl) {
    var pair = await Promise.all([
      readJsonResp(fetchFn, meUrl, "no-store"),
      readJsonResp(fetchFn, snapUrl, "no-cache"),
    ]);
    return {me: pair[0], snap: pair[1]};
  }

  function bootAborted() {
    return !!(bootState.aborted || root.__LABMON_BOOT_ABORTED__);
  }

  async function loadPageBootstrap(opts) {
    var o = opts || {};
    var mode = bootMode(o.mode);
    var isProject = mode === "project";
    if (bootState.done && !o.retry) return {status: "ok", me: root.ME, data: root.D};
    if (bootState.busy && bootState.promise && !o.retry) return bootState.promise;
    if (bootAborted()) return {status: "aborted"};
    var fetchFn = o.fetch || root.fetch;
    var meUrl = o.meUrl || (isProject ? "../../api/me" : "api/me");
    var snapUrl = o.snapUrl || (isProject ? "snapshot.json?lite=1" : "overview.json");
    var homeHref = o.homeHref || "../../";
    var scripts = Array.isArray(o.scripts) ? o.scripts : (Array.isArray(root.__LABMON_BOOT_SCRIPTS__) ? root.__LABMON_BOOT_SCRIPTS__ : []);
    var i18nAssets = o.i18nAssets || root.__LABMON_I18N_ASSETS__ || null;
    var lang = bootLang(o.lang);
    var onLogin = o.onLogin || labmonToLogin;
    var setTimer = o.setTimeout || root.setTimeout;
    var clearTimer = o.clearTimeout || root.clearTimeout;
    var retryDelayMs = typeof o.retryDelayMs === "number" ? o.retryDelayMs : 5000;
    var netRetryDelays = Array.isArray(o.netRetryDelays) ? o.netRetryDelays : BOOT_NET_DELAYS;
    var netAttempt = typeof o.retryAttempt === "number" && o.retryAttempt >= 0 ? o.retryAttempt : 0;
    var doc = o.document || root.document;
    var viewId = isProject ? "app" : "view";
    var viewEl = Object.prototype.hasOwnProperty.call(o, "viewEl")
      ? o.viewEl
      : (doc && typeof doc.getElementById === "function" ? doc.getElementById(viewId) : null);
    var runScript = o.loadScript || null;
    var runScripts = o.loadScripts || (runScript ? function (urls) {
      var seq = Promise.resolve();
      urls.forEach(function (src) { seq = seq.then(function () { return runScript(src); }); });
      return seq;
    } : function (urls) { return defaultLoadScripts(urls, doc); });
    var loadDict = o.loadScript || function (src) { return defaultLoadSingleScript(src, doc); };

    cancelBootTimer();
    bootClearTimer = clearTimer;
    var triggerRetry = function () { return loadPageBootstrap({...o, mode: mode, retry: true, retryAttempt: 0}); };
    var scheduleNetRetry = function (reason, httpStatus) {
      if (netAttempt >= netRetryDelays.length || typeof setTimer !== "function" || bootAborted()) return null;
      var delay = Number(netRetryDelays[netAttempt]);
      if (!Number.isFinite(delay) || delay < 0) return null;
      var nextAttempt = netAttempt + 1;
      renderPanel(viewEl, formatBootText("net_retrying", lang, {n: nextAttempt, max: netRetryDelays.length}), bootText("retry", lang), triggerRetry);
      bootTimer = setTimer(function () {
        bootTimer = 0;
        if (bootAborted()) return;
        void loadPageBootstrap({...o, mode: mode, retry: true, retryAttempt: nextAttempt});
      }, delay);
      if (bootTimer && typeof bootTimer.unref === "function") bootTimer.unref();
      return {status: "retrying", reason: reason, httpStatus: httpStatus, attempt: nextAttempt, nextRetryMs: delay};
    };
    var triggerReload = function () {
      if (root.location && typeof root.location.reload === "function") root.location.reload();
      else void triggerRetry();
    };
    var redirectOnce = function () {
      if (!bootState.redirected) {
        bootState.redirected = true;
        onLogin();
      }
      return {status: "login"};
    };

    renderPanel(viewEl, bootText("loading", lang));
    bootState.busy = true;
    var prom = (async function () {
      try {
        if (typeof fetchFn !== "function") {
          renderPanel(viewEl, bootText("net_err", lang), bootText("retry", lang), triggerRetry);
          return {status: "error", reason: "no_fetch"};
        }
        var res = null;
        var me = null;
        var snap = null;
        for (var attempt = 0; attempt < 2; attempt++) {
          try {
            res = await fetchBootPair(fetchFn, meUrl, snapUrl);
          } catch (e) {
            if (bootAborted()) return {status: "aborted"};
            var retryingNet = scheduleNetRetry("network", 0);
            if (retryingNet) return retryingNet;
            renderPanel(viewEl, bootText("net_err", lang), bootText("retry", lang), triggerRetry);
            return {status: "error", reason: "network"};
          }
          if (bootAborted()) return {status: "aborted"};
          if (res.me.status === 401 || res.snap.status === 401) return redirectOnce();
          if (isProject && (res.me.status === 403 || res.snap.status === 403)) {
            renderPanel(viewEl, bootText("forbidden", lang), bootText("retry", lang), triggerRetry, {href: homeHref, label: bootText("back_home", lang)});
            return {status: "forbidden", httpStatus: 403};
          }
          if (isProject && res.snap.status === 404) {
            renderPanel(viewEl, bootText("not_found", lang), "", null, {href: homeHref, label: bootText("back_home", lang)});
            return {status: "not_found", httpStatus: 404};
          }
          if (res.snap.status === 503) {
            renderPanel(viewEl, bootText("waiting", lang), bootText("retry", lang), triggerRetry);
            if (typeof setTimer === "function" && retryDelayMs > 0) {
              bootTimer = setTimer(function () { bootTimer = 0; void triggerRetry(); }, retryDelayMs);
            }
            return {status: "waiting", httpStatus: 503};
          }
          if (!res.me.ok || !res.snap.ok) {
            var bad = !res.me.ok ? res.me : res.snap;
            if (!bad.badJson && isTransientBootStatus(bad.status)) {
              var retryingHttp = scheduleNetRetry("http", bad.status);
              if (retryingHttp) return retryingHttp;
            }
            var msg = bad.badJson ? bootText("http_err", lang) : bootText("http_err", lang) + " (HTTP " + bad.status + ")";
            renderPanel(viewEl, msg, bootText("retry", lang), triggerRetry);
            return {status: "error", reason: bad.badJson ? "bad_json" : "http", httpStatus: bad.status};
          }
          me = res.me.body;
          snap = res.snap.body;
          // 项目页权限字段为 owner/can_manage/readonly，不套用总览 admin/access 一致性校验
          if (isProject || Boolean(me.admin) !== Boolean(snap.access)) break;
          if (attempt === 1) {
            renderPanel(viewEl, bootText("mismatch", lang), bootText("retry", lang), triggerRetry);
            return {status: "error", reason: "identity_mismatch"};
          }
        }
        if (!me || !snap) {
          renderPanel(viewEl, bootText("mismatch", lang), bootText("retry", lang), triggerRetry);
          return {status: "error", reason: "identity_mismatch"};
        }
        var wantLang = me.resolved_lang === "en" || me.resolved_lang === "zh-CN" ? me.resolved_lang : lang;
        if (wantLang !== lang && i18nAssets && typeof i18nAssets[wantLang] === "string") {
          try { await loadDict(i18nAssets[wantLang]); } catch (e) { /* 回退已加载词典，不阻塞首屏 */ }
        }
        if (bootAborted()) return {status: "aborted"};
        if (isProject && doc && typeof snap.title === "string" && snap.title) {
          doc.title = snap.title + " · labmon";
        }
        root.ME = me;
        root.D = snap;
        try {
          await runScripts(scripts);
        } catch (e) {
          if (bootAborted()) return {status: "aborted"};
          renderPanel(viewEl, bootText("script_err", wantLang), bootText("reload", wantLang), triggerReload);
          return {status: "error", reason: "script_load"};
        }
        if (bootAborted()) return {status: "aborted"};
        bootState.done = true;
        root.__LABMON_BOOT_READY__ = true;
        return {status: "ok", me: me, data: snap};
      } finally {
        bootState.busy = false;
      }
    })();
    bootState.promise = prom;
    root.__LABMON_BOOT_PROMISE__ = prom;
    return prom;
  }

  function loadOverviewBootstrap(opts) {
    return loadPageBootstrap({...(opts || {}), mode: "overview"});
  }

  function loadProjectBootstrap(opts) {
    return loadPageBootstrap({...(opts || {}), mode: "project"});
  }

  root.labmonToLogin = labmonToLogin;
  root.readOfflineBootstrapData = readOfflineBootstrapData;
  root.__LABMON_BOOT_ABORT__ = abortPageBoot;
  root.loadOverviewBootstrap = loadOverviewBootstrap;
  root.loadProjectBootstrap = loadProjectBootstrap;

  if (Array.isArray(root.__LABMON_BOOT_SCRIPTS__) && root.__LABMON_BOOT_SCRIPTS__.length > 0 && !root.__LABMON_MANUAL_BOOT__) {
    void loadPageBootstrap();
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
