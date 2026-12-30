/* ---------- 资源小图 ---------- */
function projectResourcesCardModel() {
  const hrs = LS.get("rw", 6), t0 = NOW - hrs * 3600;
  const line = (pts, ymax, fmt, o = {}) => chart({series: [{name: "", color: o.color || "var(--accent)", pts}], t0, t1: NOW, ymax, fmt, thr: o.thr});
  const hosts = [];
  // 每台主机一组：组头放状态与小标签（温度功耗、检查、本项目存储），组内小图不再重复主机名
  for (const h of D.hosts) {
    if (h.pool) continue;                              // 算力池（#24）：没有 GPU 与挂载点，车道在下面照常列
    if (h.returned) {
      if (!retShown(h)) continue;                      // 已还、任务都跑完了：顶栏收成「已还 N 台」
      const ls = D.lanes.filter(l => l.host === h.id), via = ls.find(l => l.read_via)?.read_via;
      hosts.push({
        key: String(h.id || h.label || ""),
        pool: "",
        returned: true,
        headHtml: `<span class="cdot" style="background:var(--faint)"></span> ${esc(h.label)}`,
        retNote: t("member.page_res_ret", {at: ts(h.returned)}) + (ls.length ? (via ? t("member.page_res_ret_via", {via}) : t("member.page_res_ret_frozen")) : ""),
        chipsHtml: "",
        tiles: [],
      });
      continue;
    }
    const H = HIST(h.id), cg = h.cgroup || {}, gp = h.gpus || [], tiles = [], chips = [];
    if (gp.length) {
      const series = gp.map((g, k) => ({name: gp.length > 1 ? "GPU" + g.index : "", color: CC[k % CC.length], pts: H.filter(r => r.busy && r.busy[k] != null).map(r => [r.t, r.busy[k]])}));
      const U = utilText(utilAvg(gp.map(g => gpuBusy(h, g.index)), gp.map(g => g.util)));
      tiles.push({
        labelHtml: esc(t(gp.length > 1 ? "member.page_res_gpu_n" : "member.page_res_gpu", {n: gp.length})),
        valHtml: `${U.big}${U.span ? `<span class="mut" style="font-weight:400"> ${esc(U.span)}</span>` : ""}`,
        chartHtml: chart({series, t0, t1: NOW, ymax: 100, fmt: v => f1(v, 0) + "%"}),
        tip: U.tip + "\n" + t("member.page_res_gpu_curve") + "\n\n" + gp.map(g => g.backend === "mps"
          ? t("member.page_res_mps_tip", {idx: g.index, name: g.name || "Apple Silicon (MPS)"})
          : `GPU${g.index} ${g.name}  ${utilText(gpuBusy(h, g.index), g.util).big}  ${f1(g.temp, 0)}°C  ${f1(g.power, 0)}/${f1(g.power_limit, 0)} W`).join("\n"),
      });
      const tot = sum(gp.map(g => g.mem_total)) / 1024;     // 显存探针给的是 MiB
      const uInfos = gp.map(g => ({g, u: gpuUnacctInfo(null, g)}));
      const unacctG = uInfos.filter(x => x.u.active);
      const anyExtPaused = unacctG.some(x => x.u.isExternal && x.u.paused);
      const anyUnavailPaused = unacctG.some(x => x.u.isUnavailable && x.u.paused);
      const unsplitBadges = gpuUnsplitBadges(unacctG.map(x => x.u), t("member.page_res_proc_hidden"));
      const anyUnavail = unacctG.some(x => x.u.isUnavailable);
      const unacctTip = unacctG.map(x => `GPU${x.g.index} ${x.u.tip.split("\n")[0] || x.u.line}`).join("\n");
      const procTip = (h.gpu_procs || []).map(p => {
        const mem = f1((p.mem || 0) / 1024);
        return p.pid != null ? `PID ${p.pid}  ${mem} GiB  ${(p.cmd || "").slice(0, 60)}` : `${gpuProcName(p)}  ${mem} GiB`;
      }).join("\n");
      const vBadge = anyExtPaused
        ? ` <span class="badge b-warn">${esc(t("member.page_res_ext_gpu"))}</span>`
        : anyUnavailPaused
          ? ` <span class="badge b-mute">${esc(t("member.page_res_qfail_paused"))}</span>`
          : unsplitBadges || (anyUnavail
              ? ` <span class="badge b-mute">${esc(t("member.page_res_qfail"))}</span>`
              : "");
      const mpsOnly = gp.every(g => g.backend === "mps");
      tiles.push({
        labelHtml: esc(`${t(mpsOnly ? "member.page_res_mps_vram" : "member.page_res_vram")} · ${f1(tot, 0)} GiB`),
        valHtml: f1(sum(gp.map(g => g.mem_used)) / 1024, 1) + " GiB" + vBadge,
        chartHtml: line(H.filter(r => r.mem).map(r => [r.t, sum(r.mem) / 1024]), tot, v => f1(v) + " GiB"),
        tip: [unacctTip, procTip || (mpsOnly ? t("member.page_res_mps_mem_note") : unacctTip ? "" : t("member.page_no_gpu_proc"))].filter(Boolean).join("\n"),
      });
      // 8 卡等高密主机（> 4 卡）收拢温度/功耗为单个汇总芯片，防 .hhd .chips 平铺撑爆标题行（#889）；悬停列出全卡明细
      if (gp.length > 4 && !mpsOnly) {
        const temps = gp.map(g => finiteNum(g.temp)).filter(v => v != null);
        const pwrs = gp.map(g => finiteNum(g.power)).filter(v => v != null);
        const tRng = temps.length ? (Math.round(Math.min(...temps)) === Math.round(Math.max(...temps)) ? `${f1(temps[0], 0)}°C` : `${f1(Math.min(...temps), 0)}–${f1(Math.max(...temps), 0)}°C`) : "—";
        const pRng = pwrs.length ? (Math.round(Math.min(...pwrs)) === Math.round(Math.max(...pwrs)) ? `${f1(pwrs[0], 0)}W` : `${f1(Math.min(...pwrs), 0)}–${f1(Math.max(...pwrs), 0)}W`) : "—";
        const gModel = gpuModelSummary(gp, {singleCount: true});
        const allTip = gp.map(g => t("member.page_res_gpu_all_tip", {idx: g.index, name: g.name || "", temp: f1(g.temp, 0), pwr: f1(g.power, 0), plim: f1(g.power_limit, 0), used: f1((g.mem_used || 0) / 1024, 1), tot: f1((g.mem_total || 0) / 1024, 0)})).join("\n");
        chips.push(`<span class="chip num" ${tip(allTip)}>${esc(t("member.page_res_gpu_sum_chip", {model: gModel || t("member.page_n_gpus_compact", {n: gp.length}), temp: tRng, pwr: pRng}))}</span>`);
      } else {
        for (const g of gp) {
          if (g.backend === "mps") chips.push(`<span class="chip">${esc(g.name || "Apple Silicon (MPS)")}</span>`);
          else chips.push(`<span class="chip">${gp.length > 1 ? "GPU" + g.index + " " : ""}${f1(g.temp, 0)}°C · ${f1(g.power, 0)} W</span>`);
        }
      }
    }
    const cv = cpuView(h);
    if (cv.has) tiles.push({
      labelHtml: esc(cv.quota ? t("member.page_res_cpu_q", {q: Number.isInteger(cv.quota) ? cv.quota : f1(cv.quota, 1)}) : "CPU"),
      valHtml: `<span style="${cv.level ? `color:var(--${cv.level})` : ""}">${esc(cv.short)}${cv.thrStr ? ` · ${esc(cv.thrStr)}` : ""}</span>`,
      chartHtml: line(H.filter(r => r.cpu_pct != null).map(r => [r.t, Math.min(100, Math.max(0, r.cpu_pct))]), 100, v => f1(v, 0) + "%", {color: "var(--cpu)"}),
      tip: cv.tip,
    });
    if (cg.mem_rss || cg.mem_used) tiles.push({
      labelHtml: esc(t("member.page_res_ram") + (cg.mem_limit ? " · " + f1(cg.mem_limit / GIB, 0) + " GiB" : "")),
      valHtml: esc(f1((cg.mem_rss || 0) / GIB, 1) + " GiB"),
      chartHtml: line(H.filter(r => r.ram).map(r => [r.t, r.ram / GIB]), 0, v => f1(v) + " GiB"),
      tip: t("member.page_res_ram_tip", {rss: f1((cg.mem_rss || 0) / GIB), used: f1((cg.mem_used || 0) / GIB)}),
    });
    const isEph = isEphemeralHost(h);
    for (const m of h.mounts || []) {     // 采集给的是 GB（历史曲线也是），换成 GiB
      const low = m.min_gb != null && m.avail_gb < m.min_gb;
      const kindNote = m.kind === "cloud" ? "\n" + t("member.page_res_mnt_cloud_tip") : m.kind === "local" ? "\n" + t("member.page_res_mnt_local_tip") : "";
      const mLabel = esc(m.label) + (m.kind === "cloud" ? esc(t("member.page_res_mnt_cloud")) : m.kind === "local" && isEph ? esc(t("member.page_res_mnt_local")) : "");
      tiles.push({
        labelHtml: mLabel,
        valHtml: `<span style="${low ? "color:var(--bad)" : ""}">${esc(t("member.page_res_free_gib", {free: f1(m.avail_gb)}))}</span>`,
        chartHtml: line(H.filter(r => r.disk && r.disk[m.path] != null).map(r => [r.t, r.disk[m.path]]), 0, v => t("member.page_res_free_gib", {free: f1(v)}), {color: low ? "var(--bad)" : "var(--muted)", thr: m.min_gb != null ? m.min_gb : null}),
        tip: `${m.path}\n${t("member.page_res_mnt_tip", {tot: f1(m.total_gb, 0), pct: f1(m.used_pct, 1)})}${m.min_gb != null ? t("member.page_res_mnt_min", {min: f1(m.min_gb, 0)}) : ""}${kindNote}`,
      });
    }
    for (const c of h.checks || []) {
      const col = c.state === "ok" ? "var(--ok)" : c.state === "fail" ? "var(--faint)" : "var(--line)";
      chips.push(`<span class="chip" ${tip([c.out, ...(c.detail || [])].filter(Boolean).join("\n") || t("member.page_res_no_out"))}><span class="cdot" style="background:${col}"></span> ${esc(c.label)}${t("member.page_colon")}${esc(t(c.state === "ok" ? "member.page_yes" : c.state === "fail" ? "member.page_no" : "member.page_na"))}</span>`);
    }
    // 共享盘各服务器挂的是同一块，只在第一台非临时非独立主机上写一次；独立主机按各自本地工作盘显示；本地临时按主机
    const sg = D.storage || {}, wd = isEph ? null : sg.standalone?.[h.id];
    const firstShared = D.hosts.find(x => !x.pool && !isEphemeralHost(x) && !sg.standalone?.[x.id]);
    const sh = !isEph && !wd && h === firstShared ? sg.dirs || [] : [], loc = isEph ? null : sg.local?.[h.id], lb = loc ? (loc.cache || 0) + (loc.scratch || 0) : 0;
    if (wd || sh.length || loc) chips.push(storageChip(sg, sh, loc, lb, wd));
    const st = hostState(h, NOW), opL = !h.ok && !isEph ? hostOpLabel(h) : "";
    const tagsHtml = hostTags(h, {now: NOW}), exHtml = expiryHtml(h, NOW);
    const headHtml = `<span class="cdot" style="background:${st.dot}" ${tip(st.tip)}></span> ${esc(h.label)} ${hostStateBadge(h, NOW)}${tagsHtml ? " " + tagsHtml : ""}${outOfScopeBadge(h)}${exHtml ? ` <span class="sm mut">· ${exHtml}</span>` : ""}${h.stale ? ` <span class="sm${opL ? " mut" : ""}"${opL ? "" : ' style="color:var(--bad)"'}>${esc(t("member.page_res_stale", {at: ts(h.last_ok)}))}</span>` : ""}`;
    hosts.push({key: String(h.id || h.label || ""), pool: String(h.pool_label || ""), returned: false, headHtml, retNote: "", chipsHtml: chips.join(""), tiles});
  }
  const bannerKind = D.lite && D.lite_meta?.history_omitted
    ? (RES_STATE.err ? "err" : !RES_STATE.loaded ? "loading" : "")
    : (D.lite && RES_STATE.err ? "err" : "");
  return {hrs, helpHtml: helpTip("p_resources"), bannerKind, bannerErr: bannerKind === "err" ? String(RES_STATE.err || "") : "", hosts};
}
function resourcesCardFromModel(m) {
  const tile = tl => `<div class="mini" ${tl.tip ? tip(tl.tip) : ""}><div class="row sm"><span class="mut ell">${tl.labelHtml}</span><span class="sp"></span><b class="num nw">${tl.valHtml}</b></div>${tl.chartHtml}</div>`;
  const out = m.hosts.map(h => h.returned
    ? `<div class="hgrp"><div class="row hhd mut"><b class="nw">${h.headHtml}</b><span class="sm">${esc(h.retNote)}</span></div></div>`
    : `<div class="hgrp"${h.pool ? ` data-pool="${esc(h.pool)}"` : ""}><div class="row hhd"><b class="nw">${h.headHtml}</b><span class="chips">${h.chipsHtml}</span></div><div class="minis">${h.tiles.length ? h.tiles.map(tile).join("") : `<div class="sm mut">${esc(t("member.page_no_data"))}</div>`}</div></div>`);
  const resBanner = m.bannerKind === "err"
    ? `<div class="res-loading sm" role="alert"><span class="jdet-err">${esc(t("member.page_res_load_err", {msg: m.bannerErr}))}</span><button type="button" class="btn" data-res-retry>${esc(t("member.page_retry"))}</button></div>`
    : m.bannerKind === "loading" ? `<div class="res-loading sm mut" role="status">${esc(t("member.page_res_loading"))}</div>` : "";
  return `<div class="card" id="res-sec" style="margin-top:10px"><div class="row"><span class="hd">${esc(t("member.page_res_title"))}</span>${m.helpHtml}<span class="sm mut hide-sm">${esc(t("member.page_res_sub"))}</span><span class="sp"></span>
    <div class="seg">${[6, 24].map(v => `<button data-rw="${v}" class="${v === m.hrs ? "on" : ""}">${esc(t("member.page_res_hrs", {n: v}))}</button>`).join("")}</div></div>
    ${resBanner}${out.length ? out.join("") : `<div class="sm mut" style="margin-top:8px">${esc(t("member.page_res_empty"))}</div>`}</div>`;
}
function resourcesCardInner() { return resourcesCardFromModel(projectResourcesCardModel()); }
function projectResourcesShellModel() {
  const open = !!SS.get("resOpen", false);
  // 嵌在工作台里时主机资源与主机页重复，默认收起；独立项目页主机数 ≥ 4 时也默认折叠，并提示告警台数（#259）；折叠态懒渲染跳过重型 SVG 构建（#519）
  if (EMBED) return {folded: true, open, foldEmbed: true, hostCount: 0, warnHtml: "", card: open ? projectResourcesCardModel() : null};
  const activeHosts = D.hosts.filter(h => !h.pool && (!h.returned || retShown(h)));
  if (activeHosts.length >= 4) {
    const hostWarn = h => ((!h.ok || !!h.stale) && !hostOpLabel(h)) || !!cpuView(h).level
      || (h.mounts || []).some(m => m.min_gb != null && m.avail_gb < m.min_gb)
      || (h.gpus || []).some(g => { const u = gpuUnacctInfo(null, g); return u.isExternal && u.paused; });
    const warnHosts = activeHosts.filter(h => !h.returned && hostWarn(h));
    const warnHtml = warnHosts.length
      ? ` · <span style="color:var(--bad)">${esc(t("member.page_res_fold_warn", {n: warnHosts.length, names: warnHosts.slice(0, 3).map(h => hostShort(h)).join(t("member.page_list_sep")) + (warnHosts.length > 3 ? t("member.page_etc") : "")}))}</span>`
      : "";
    return {folded: true, open, foldEmbed: false, hostCount: activeHosts.length, warnHtml, card: open ? projectResourcesCardModel() : null};
  }
  return {folded: false, open: true, foldEmbed: false, hostCount: activeHosts.length, warnHtml: "", card: projectResourcesCardModel()};
}
function resourcesCard() {
  const m = projectResourcesShellModel();
  if (!m.folded) return resourcesCardFromModel(m.card);
  const sumHtml = m.foldEmbed ? esc(t("member.page_res_fold_embed")) : `${t("member.page_res_fold_n", {n: m.hostCount})}${m.warnHtml}${esc(t("member.page_res_fold_hint"))}`;
  return `<details class="res" ${m.open ? "open" : 'data-lazy="res"'}><summary>${sumHtml}</summary><div class="lazy-body">${m.card ? resourcesCardFromModel(m.card) : ""}</div></details>`;
}

// 项目根下一个目录的叫法（storage.dirs 的 name）：「.」是项目根本层的文件，空串是还没拆开时的整个项目目录（collect.dir_name 同一口径）
const dirName = n => n === "." ? t("member.page_dir_root") : n || t("member.page_dir_all");
// 「资源」里本项目的存储一格（项目快照的 storage，disk.project_storage，#53）：共享盘上本项目的合计与近 24 小时增量（涨得快时标色，同 disk: 告警），
// 悬停按项目根下的一级目录列占用与增量，再列近来写得多的任务（跑的期间本项目目录净增，同期本项目别的任务也算在内）；本地盘这台的缓存与单格临时
function storageChip(sg, sh, loc, lb, wd) {
  if (wd) {
    const gOn = !!wd.disk_gate?.on;
    const lines = [t("member.page_st_wd_hdr", {root: wd.root}),
      t("member.page_st_wd_used", {b: GB(wd.b), d24: dGB(wd.d24)}),
      t("member.page_st_wd_free", {free: GB(wd.free), tot: GB(wd.total), warn: wd.warn_gb, stop: wd.stop_gb})];
    if (gOn) lines.push(t("member.page_st_wd_gate", {why: diskGateWhy(wd.disk_gate, t("member.page_st_wd_gate_def"))}));
    if (wd.reclaimable?.length) lines.push(t("member.page_st_wd_recl", {list: wd.reclaimable.map(x => `${x.u || x.path} ${GB(x.b)} GiB`).join(t("member.page_list_sep"))}));
    if (loc) lines.push(t("member.page_st_wd_loc", {cache: f1((loc.cache || 0) / GIB, 2), scratch: f1((loc.scratch || 0) / GIB, 2)}));
    const label = t("member.page_st_wd_chip", {b: GB(wd.b), free: Math.round((wd.free || 0) / GIB)}) + (gOn ? t("member.page_st_wd_gate_sfx") : "");
    return `<span class="chip" ${tip(lines.join("\n"))}${gOn || wd.low ? ` style="color:var(--bad);font-weight:600"` : ""}>${esc(label)}</span>`;
  }
  const dirs = [...sh].sort((a, b) => (b.b || 0) - (a.b || 0)), jobs = (sg.jobs || []).filter(j => j.wait || Math.abs(j.b) >= GIB).slice(0, 6);
  const lines = [];
  if (sh.length) {
    lines.push(t("member.page_st_sh_hdr", {roots: (sg.roots || []).join(t("member.page_list_sep")) || t("member.page_st_proj_dir")}),
      ...dirs.map(d => t("member.page_st_sh_dir", {name: dirName(d.name), b: GB(d.b), d24: dGB(d.d24), d7: dGB(d.d7), at: ts(d.t)})),
      ...(sg.gone || []).filter(g => g.d7).map(g => t("member.page_st_sh_gone", {name: dirName(g.name), d7: dGB(g.d7)})));
    if (sg.pending) lines.push(t("member.page_st_sh_pending", {n: sg.pending}));
    if (jobs.length) lines.push("", t("member.page_st_sh_jobs_hdr"),
      ...jobs.map(j => t("member.page_st_sh_job", {name: j.name, b: dGB(j.b)}) + (j.top?.[0] && j.top[0][1] > 0 ? t("member.page_paren", {text: `${dirName(j.top[0][0])} ${dGB(j.top[0][1])}`}) : "") + (j.wait ? t("member.page_st_sh_wait") : "") + t("member.page_st_sh_end", {at: ts(j.t1)})));
    if (sg.free != null) lines.push("", t("member.page_st_sh_free", {free: GB(sg.free)}) + (sg.eta != null ? t("member.page_st_sh_eta", {days: sg.eta}) : "") + t("member.page_st_sh_where", {where: t(ME && !ME.admin ? "member.page_my_servers" : "member.page_team_servers")}));
  }
  if (loc) lines.push(t("member.page_st_loc_tip", {cache: f1((loc.cache || 0) / GIB, 2), scratch: f1((loc.scratch || 0) / GIB, 2)}));
  const d24 = sg.d24 && Math.abs(sg.d24) >= GIB ? t("member.page_st_d24", {d24: dGB(sg.d24)}) : "";
  const label = sh.length ? t("member.page_st_sh_chip", {b: GB(sg.b)}) + d24 + (lb >= GIB ? t("member.page_st_loc_sfx", {lb: f1(lb / GIB, 1)}) : "") : t("member.page_st_loc_chip", {lb: f1(lb / GIB, 1)});
  return `<span class="chip" ${tip(lines.join("\n"))}${sg.burst ? ` style="color:var(--warn);font-weight:600"` : ""}>${esc(label)}</span>`;
}

function resCardFolded() {
  if (!D) return false;
  if (EMBED) return true;
  return D.hosts.filter(h => !h.pool && (!h.returned || retShown(h))).length >= 4;
}
function resAreaActive() {
  if (FRAME_DESTROYED || !LIVE || !D?.lite || !frameVisible()) return false;
  if (KPI_OPEN === "gpu" || KPI_OPEN === "cpu") return true;
  if (RES_STATE.tlVisible) return true;
  const det = document.querySelector?.("details.res");
  if (det) return !!det.open && RES_STATE.active;
  if (resCardFolded()) return !!SS.get("resOpen", false) && RES_STATE.active;
  return RES_STATE.active;
}
function shouldFetchResources(force = false) {
  if (FRAME_DESTROYED || !LIVE || !D?.lite || !D?.revisions?.resources) return false;
  if (!force && !resAreaActive()) return false;
  if (!force && !RES_STATE.loaded && !D.lite_meta?.history_omitted) return false;
  if (!force && RES_STATE.loaded && (RES_STATE.rev === D.revisions.resources || RES_STATE.fetchedForRev === D.revisions.resources)) return false;
  if (!force && RES_STATE.errRev === D.revisions.resources) return false;
  if (RES_STATE.loading && RES_STATE.inflightRev === D.revisions.resources) return false;
  return true;
}
async function loadResources({force = false} = {}) {
  if (!shouldFetchResources(force)) return false;
  const projId = D.id, reqRev = D.revisions.resources, gen = FRAME_GEN, reqAc = FRAME_AC;
  const seq = ++RES_STATE.reqSeq;
  RES_STATE.loading = true;
  RES_STATE.inflightRev = reqRev;
  if (!RES_STATE.loaded) etagClear("resources.json");
  try {
    const res = await etagFetch(projUrl("resources.json"), "resources.json", reqAc ? {signal: reqAc.signal} : undefined, () => !FRAME_DESTROYED && gen === FRAME_GEN && seq === RES_STATE.reqSeq && D?.id === projId);
    if (FRAME_DESTROYED || gen !== FRAME_GEN || res.stale || seq !== RES_STATE.reqSeq || D?.id !== projId) return false;
    RES_STATE.loading = false;
    RES_STATE.inflightRev = null;
    RES_STATE.err = null;
    RES_STATE.errRev = null;
    if (res.notModified) {
      RES_STATE.loaded = true;
      RES_STATE.rev = reqRev;
      RES_STATE.fetchedForRev = reqRev;
      return false;
    }
    const body = res.body || {};
    if (body.id && body.id !== projId) { RES_STATE.errRev = reqRev; return false; }
    RES_STATE.history = Array.isArray(body.history) ? body.history : [];
    RES_STATE.history_step = body.history_step ?? null;
    RES_STATE.util_hourly = body.util_hourly || {};
    RES_STATE.cpu_hourly = body.cpu_hourly || {};
    RES_STATE.rev = body.resources_rev || reqRev;
    RES_STATE.fetchedForRev = reqRev;
    RES_STATE.loaded = true;
    rebuildHist(D);
    if (TL.d) PENDING = true;
    else if (RES_STATE.active || KPI_OPEN === "gpu" || KPI_OPEN === "cpu") redraw();
    else drawTimeline();
    return true;
  } catch (e) {
    if (FRAME_DESTROYED || gen !== FRAME_GEN || reqAc?.signal?.aborted || seq !== RES_STATE.reqSeq || D?.id !== projId) return false;
    RES_STATE.loading = false;
    RES_STATE.inflightRev = null;
    RES_STATE.err = e?.message || String(e);
    RES_STATE.errRev = reqRev;
    if (!RES_STATE.loaded) etagClear("resources.json");
    if (TL.d) PENDING = true;
    else if (RES_STATE.active || KPI_OPEN === "gpu" || KPI_OPEN === "cpu") redraw();
    return false;
  }
}
function maybeLoadResources(opts) {
  if (FRAME_DESTROYED || !LIVE || !D?.lite) return;
  if (shouldFetchResources(!!opts?.force)) loadResources(opts);
}
function scheduleTlResLoad() {
  if (FRAME_DESTROYED || !LIVE || !D?.lite || !D?.revisions?.resources || !frameVisible()) return;
  if (!D.lite_meta?.history_omitted && !RES_STATE.loaded) return;
  if (RES_STATE.tlIdleQueued || RES_STATE.loading) return;
  const run = () => {
    RES_STATE.tlIdle = 0;
    RES_STATE.tlIdleKind = "";
    RES_STATE.tlIdleQueued = false;
    if (FRAME_DESTROYED || !LIVE || !D?.lite || !frameVisible()) return;
    RES_STATE.tlVisible = true;
    maybeLoadResources();
  };
  RES_STATE.tlIdleQueued = true;
  if (typeof requestIdleCallback === "function") {
    RES_STATE.tlIdleKind = "ric";
    RES_STATE.tlIdle = requestIdleCallback(run, {timeout: 300});
  } else {
    RES_STATE.tlIdleKind = "micro";
    Promise.resolve().then(run);
  }
}
function syncResourcesObserver() {
  if (FRAME_DESTROYED || !LIVE || !D?.lite || !D?.revisions?.resources || !frameVisible()) {
    disconnectResObserver();
    cancelTlResIdle();
    return;
  }
  const folded = resCardFolded() && !SS.get("resOpen", false);
  if (folded) {
    if (RES_STATE.tlVisible) { disconnectResObserver(); maybeLoadResources(); return; }
    if (!D.lite_meta?.history_omitted && !RES_STATE.loaded) { disconnectResObserver(); return; }
    const tlEl = document.getElementById("tlbox");
    if (!tlEl) { disconnectResObserver(); return; }
    if (typeof IntersectionObserver !== "function") {
      // 无 IntersectionObserver 时仅内嵌可见时间线走微任务补拉，避免抢跑独立页 >=4 机折叠测试契约
      if (EMBED && tlEl.clientWidth > 0) scheduleTlResLoad();
      return;
    }
    if (RES_STATE.io && RES_STATE.ioEl === tlEl) return;
    disconnectResObserver();
    RES_STATE.ioEl = tlEl;
    RES_STATE.io = new IntersectionObserver(entries => {
      if (!entries.some(x => x.isIntersecting) || FRAME_DESTROYED || !frameVisible()) return;
      disconnectResObserver();
      RES_STATE.tlVisible = true;
      scheduleTlResLoad();
    });
    RES_STATE.io.observe(tlEl);
    return;
  }
  cancelTlResIdle();
  if (RES_STATE.active) { disconnectResObserver(); maybeLoadResources(); return; }
  if (!D.lite_meta?.history_omitted && !RES_STATE.loaded) return;
  if (typeof IntersectionObserver !== "function") {
    Promise.resolve().then(() => {
      if (FRAME_DESTROYED || !LIVE || !D?.lite || !frameVisible() || RES_STATE.active) return;
      if (resCardFolded() && !SS.get("resOpen", false)) return;
      RES_STATE.active = true;
      maybeLoadResources();
    });
    return;
  }
  const el = document.getElementById("res-sec");
  if (!el) return;
  if (RES_STATE.io && RES_STATE.ioEl === el) return;
  disconnectResObserver();
  RES_STATE.ioEl = el;
  RES_STATE.io = new IntersectionObserver(entries => {
    if (!entries.some(x => x.isIntersecting) || FRAME_DESTROYED || !frameVisible()) return;
    disconnectResObserver();
    RES_STATE.active = true;
    maybeLoadResources();
  });
  RES_STATE.io.observe(el);
}
