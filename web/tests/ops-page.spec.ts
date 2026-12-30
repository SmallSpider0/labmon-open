import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import type {
  HostDetailContext,
  HostsHostContext,
  MeHostContext,
  OpsHostBridge,
  PoolHostContext,
} from "../src/bridge/types";
import HostDetailPage from "../src/pages/ops/HostDetailPage.vue";
import HostsPage from "../src/pages/ops/HostsPage.vue";
import MePage from "../src/pages/ops/MePage.vue";
import PoolPage from "../src/pages/ops/PoolPage.vue";
import PoolSwitcher from "../src/pages/ops/PoolSwitcher.vue";

const DICT: Readonly<Record<string, string>> = {
  "admin.host_all_title": "All Hosts",
  "admin.host_folded": "Folded",
  "common.core_htab_custom": "Custom Hosts",
  "common.core_htab_scm": "Platform Servers",
  "common.renew": "Renew",
  "admin.fleet_batch_renew_tip": "Batch renew expiring servers",
  "admin.fleet_unk_title": "Unregistered Workloads",
  "member.home_log_host_prefix": "Host",
  "admin.fleet_th_workload": "Workload",
  "member.sh_res_vram": "VRAM",
  "admin.fleet_th_dir": "Directory",
  "disk.host_not_found": "Host not found",
  "common.hst_other_ro_banner": "Personal host (read-only)",
  "common.hst_other_ro_tag": "Other member host (read-only)",
  "admin.pool_page_empty_user": "No pools available",
  "admin.pool_shared_page_empty": "No shared hosts available",
  "admin.pool_page_title": "Compute Pools",
  "admin.pool_page_empty_admin": "Create a pool to start scheduling.",
  "member.sh_toggle_fold": "Toggle details",
  "member.acct_me_offline": "Account settings require an online server",
  "member.acct_av_change_aria": "Change avatar",
  "member.acct_av_change_tip": "Click to upload avatar",
  "member.acct_av_change_short": "Edit",
  "member.acct_me_logout": "Log out",
  "member.acct_cancel": "Cancel",
  "member.acct_me_token_ro": "Token sessions are read-only",
};

function makeBridge(overrides: Partial<OpsHostBridge> = {}): OpsHostBridge {
  return {
    t: (key) => DICT[key] ?? `__MISSING__:${key}`,
    lang: () => "en",
    nav: vi.fn(),
    iconSvg: (name) => `<svg data-ico="${name}"></svg>`,
    syncTopHeight: vi.fn(),
    fitPops: vi.fn(),
    hideTip: vi.fn(),
    onFlush: vi.fn(),
    togglePoolFold: vi.fn(),
    setPoolQueueFilter: vi.fn(),
    setPoolRacksOpen: vi.fn(),
    syncPoolSwitcherScroll: vi.fn(),
    ...overrides,
  };
}

function assertCleanRenderedText(text: string): void {
  expect(text).not.toContain("__MISSING__:");
  expect(text).not.toMatch(/::|\uFF1A\uFF1A/);
  expect(text).not.toMatch(/\b(?:admin|common|member|disk)\.[a-z0-9_]+\b/);
}

describe("HostsPage", () => {
  it("renders all tab pool groups, keyboard/click fold toggle, alerts, and ended fold", async () => {
    const bridge = makeBridge();
    const context: HostsHostContext = {
      tab: "all",
      custom: null,
      scm: null,
      all: {
        summary: [
          { key: "active", label: "Active", valueText: "2 / 3", tone: "warn", tip: "Mixed" },
          { key: "lease", label: "Earliest Expiry", valueHtml: "<span>2d</span> &middot; h1", tone: "bad" },
        ],
        alerts: [
          { key: "h:0", text: "Disk low" },
          { key: "f:0", text: "Expiring soon", prefixLink: { label: "Platform Servers", href: "#/hosts/scm" }, sep: ": " },
        ],
        personalBannerHtml: '<div class="pbanner">Banner</div>',
        helpHtml: '<span class="help">?</span>',
        sessionPillHtml: '<span class="pill">Active Session</span>',
        hasPoolGroup: true,
        flatWallHtml: "",
        groups: [
          { key: "p1", label: "Pool One", metaText: "1/2 online · 4 GPUs", folded: false, wallHtml: '<article class="hcard">H1</article>' },
          { key: "p2", label: "Pool Two", metaText: "1/1 online · 2 GPUs", folded: true, wallHtml: "" },
        ],
        empty: null,
        endedCount: 1,
        endedOpen: true,
        endedSummary: "Ended (1)",
        endedHint: "Auto cleaned",
        endedBodyHtml: '<div class="ended-row">Old</div>',
      },
    };
    const w = mount(HostsPage, { props: { lang: "en", context, bridge } });
    assertCleanRenderedText(w.text());
    expect(w.findAll(".fsum .fs")).toHaveLength(2);
    expect(w.find(".fsum .fs.warn").exists()).toBe(true);
    expect(w.find(".fsum .fs.bad").exists()).toBe(true);
    expect(w.findAll(".alerts > div")).toHaveLength(2);
    expect(w.find('.alerts a[href="#/hosts/scm"]').exists()).toBe(true);
    expect(w.find(".pbanner").exists()).toBe(true);
    expect(w.findAll(".hpool")).toHaveLength(2);
    expect(w.find(".hcard").text()).toBe("H1");
    expect(w.find("details[data-fold='ephEnd']").attributes("open")).toBeDefined();

    const firstHead = w.find('.hpool-gh[data-pfold="tbl:p1"]');
    await firstHead.trigger("click");
    await firstHead.trigger("keydown", { key: "Enter" });
    await firstHead.trigger("keydown", { key: " " });
    expect(bridge.togglePoolFold).toHaveBeenCalledTimes(3);
    expect(bridge.togglePoolFold).toHaveBeenNthCalledWith(1, "hosts", "p1");
    w.unmount();
  });

  it("renders all tab empty state and custom tab wall/error", () => {
    const bridge = makeBridge();
    const emptyCtx: HostsHostContext = {
      tab: "all",
      custom: null,
      scm: null,
      all: {
        summary: [],
        alerts: [],
        personalBannerHtml: "",
        helpHtml: "",
        sessionPillHtml: "",
        hasPoolGroup: false,
        flatWallHtml: "",
        groups: [],
        empty: {
          title: "No hosts",
          desc: "Add your first host",
          actions: [
            { key: "scm", kind: "link", label: "View Platform", cls: "btn mini-btn", href: "#/hosts/scm" },
            { key: "add", kind: "button", label: "+ Add Host", cls: "btn pri mini-btn", drw: "#/ext/new" },
          ],
        },
        endedCount: 0,
        endedOpen: false,
        endedSummary: "",
        endedHint: "",
        endedBodyHtml: "",
      },
    };
    const wEmpty = mount(HostsPage, { props: { lang: "en", context: emptyCtx, bridge } });
    assertCleanRenderedText(wEmpty.text());
    expect(wEmpty.find('.he-acts a[href="#/hosts/scm"]').text()).toBe("View Platform");
    expect(wEmpty.find('.he-acts button[data-drw="#/ext/new"]').text()).toBe("+ Add Host");
    wEmpty.unmount();

    const customCtx: HostsHostContext = {
      tab: "custom",
      all: null,
      scm: null,
      custom: {
        summary: [{ key: "active", label: "Custom", valueText: "1 / 1" }],
        alerts: ["Disk warning"],
        metaErr: "Metadata timeout",
        personalBannerHtml: "",
        helpHtml: "",
        wallHtml: '<article class="cust-card">C1</article>',
        empty: null,
      },
    };
    const wCustom = mount(HostsPage, { props: { lang: "en", context: customCtx, bridge } });
    assertCleanRenderedText(wCustom.text());
    expect(wCustom.find(".rn-err").text()).toBe("Metadata timeout");
    expect(wCustom.find(".cust-card").text()).toBe("C1");
    wCustom.unmount();
  });

  it("renders scm admin view, disabled renew, native unknown table, and escapes hostile text", () => {
    const bridge = makeBridge();
    const xss = '<img src=x onerror="window.__xss=1">';
    const context: HostsHostContext = {
      tab: "scm",
      all: null,
      custom: null,
      scm: {
        mode: "admin",
        summary: [{ key: "priv", label: "Private Pool", valueText: "1 / 2" }],
        alertBoxHtml: '<div class="albox">Alert</div>',
        faultNotesHtml: "",
        opStripHtml: '<div class="fstrip">Op</div>',
        panelHtml: '<div class="fp-in">Panel</div>',
        ferr: xss,
        helpHtml: "",
        syncHtml: '<span class="sync">Synced</span>',
        canOps: true,
        opActive: true,
        renewHref: "#/hosts/scm/renew",
        opsNoteHtml: "",
        grabOpsHtml: "",
        moreMenuHtml: "",
        poolsHtml: '<div class="pgroup">P1</div>',
        poolsEmpty: null,
        legendHtml: '<div class="legend">Legend</div>',
        unlistedHtml: '<div class="unlisted">Unlisted</div>',
        unknownSub: "Admin view",
        unknownRows: [
          {
            key: "s1:0",
            drwHref: "#/hosts/scm/srv/s1",
            holder: xss,
            id: "s1",
            label: "Python worker",
            chainTip: "root -> python",
            namesText: "train.py × 2",
            namesTip: "train.py a\ntrain.py b",
            vramText: "12.0 GiB",
            cwd: "/data/exp",
          },
        ],
        empty: null,
      },
    };
    const w = mount(HostsPage, { props: { lang: "en", context, bridge } });
    assertCleanRenderedText(w.text());
    expect(w.find("img").exists()).toBe(false);
    expect(w.find("#fpanel .fp-in").exists()).toBe(true);
    const renewBtn = w.find('button[data-drw="#/hosts/scm/renew"]');
    expect(renewBtn.attributes("disabled")).toBeDefined();
    const row = w.find('tbody tr[data-drw="#/hosts/scm/srv/s1"]');
    expect(row.exists()).toBe(true);
    expect(row.text()).toContain("train.py × 2");
    expect(row.text()).toContain("12.0 GiB");
    expect(row.text()).toContain("/data/exp");
    w.unmount();
  });

  it("renders scm error and unconfigured empty modes", () => {
    const bridge = makeBridge();
    const errCtx: HostsHostContext = {
      tab: "scm",
      all: null,
      custom: null,
      scm: {
        mode: "error",
        summary: [],
        alertBoxHtml: '<div class="albox">API Down</div>',
        faultNotesHtml: "",
        opStripHtml: "",
        panelHtml: "",
        ferr: "",
        helpHtml: "",
        syncHtml: "",
        canOps: false,
        opActive: false,
        renewHref: "#/hosts/scm/renew",
        opsNoteHtml: "",
        grabOpsHtml: "",
        moreMenuHtml: "",
        poolsHtml: "",
        poolsEmpty: null,
        legendHtml: "",
        unlistedHtml: "",
        unknownSub: "",
        unknownRows: [],
        empty: { title: "Load failed", desc: "Retry later", actions: [] },
      },
    };
    const w = mount(HostsPage, { props: { lang: "en", context: errCtx, bridge } });
    assertCleanRenderedText(w.text());
    expect(w.find(".albox").text()).toBe("API Down");
    expect(w.find(".he-t").text()).toBe("Load failed");
    w.unmount();
  });
});

describe("HostDetailPage", () => {
  it("handles missing, ended, wait, and full readonly states", () => {
    const bridge = makeBridge();
    const miss: HostDetailContext = {
      id: "h0",
      state: "missing",
      missing: { before: "Host not found. ", href: "#/hosts", linkText: "Back to Hosts", after: "" },
      endedHtml: "",
      roTone: "",
      alertHtml: "",
      hostCardHtml: "",
      renewHtml: "",
      waitText: "",
      adoptHtml: "",
      resHtml: "",
      tasksHtml: "",
      recHtml: "",
    };
    const wMiss = mount(HostDetailPage, { props: { lang: "en", context: miss, bridge } });
    assertCleanRenderedText(wMiss.text());
    expect(wMiss.text()).toContain("Host not found");
    expect(wMiss.text()).not.toContain("<a");
    expect(wMiss.find('a[href="#/hosts"]').text()).toBe("Back to Hosts");
    wMiss.unmount();

    const ended: HostDetailContext = { ...miss, state: "ended", endedHtml: '<div class="eph-end">Ended</div>' };
    const wEnd = mount(HostDetailPage, { props: { lang: "en", context: ended, bridge } });
    expect(wEnd.find(".eph-end").text()).toBe("Ended");
    wEnd.unmount();

    const waitCtx: HostDetailContext = {
      ...miss,
      state: "ok",
      roTone: "personal",
      hostCardHtml: '<div class="hc">Host</div>',
      waitText: "Waiting for worker",
      adoptHtml: '<div class="adopt">Should hide</div>',
      recHtml: '<div class="rec">Recs</div>',
    };
    const wWait = mount(HostDetailPage, { props: { lang: "en", context: waitCtx, bridge } });
    assertCleanRenderedText(wWait.text());
    expect(wWait.find('[data-host-ro="1"]').text()).toBe("Personal host (read-only)");
    expect(wWait.find(".adopt").exists()).toBe(false);
    expect(wWait.find(".rec").exists()).toBe(true);
    expect(wWait.text()).toContain("Waiting for worker");
    wWait.unmount();

    const fullCtx: HostDetailContext = {
      ...miss,
      state: "ok",
      roTone: "host",
      alertHtml: '<div class="al">Warn</div>',
      hostCardHtml: '<div class="hc">Host</div>',
      renewHtml: '<div class="rnw">Renew</div>',
      adoptHtml: '<div class="adopt">Adopt</div>',
      resHtml: '<div class="res">Res</div>',
      tasksHtml: '<div class="tsk">Tasks</div>',
      recHtml: '<div class="rec">Recs</div>',
    };
    const wFull = mount(HostDetailPage, { props: { lang: "en", context: fullCtx, bridge } });
    assertCleanRenderedText(wFull.text());
    expect(wFull.find('[data-host-ro="1"]').text()).toBe("Other member host (read-only)");
    expect(wFull.find(".adopt").exists()).toBe(true);
    expect(wFull.find(".res").exists()).toBe(true);
    expect(wFull.find(".tsk").exists()).toBe(true);
    wFull.unmount();
  });
});

describe("PoolPage", () => {
  it("renders msg banner, shared empty, error, and admin empty modes", () => {
    const bridge = makeBridge();
    const sharedEmpty: PoolHostContext = {
      mode: "empty-user",
      sharedEmpty: true,
      msgText: "Updated",
      msgAct: { label: "Manage", href: "#/pool/new" },
      newBtnHtml: "",
      lanTip: "",
      candHtml: "",
      candModel: null,
      errorText: "",
      canPoolManage: false,
      fixLanText: "",
      switcher: null,
      card: null,
      schedHtml: "",
    };
    const wSh = mount(PoolPage, { props: { lang: "en", context: sharedEmpty, bridge } });
    assertCleanRenderedText(wSh.text());
    expect(wSh.find('.rn-state a[data-drw="#/pool/new"]').text()).toBe("Manage");
    expect(wSh.text()).toContain("No shared hosts available");
    wSh.unmount();

    const errCtx: PoolHostContext = {
      ...sharedEmpty,
      sharedEmpty: false,
      msgText: "",
      msgAct: null,
      mode: "error",
      errorText: "Invalid pool config",
      newBtnHtml: '<button class="newb">New</button>',
      canPoolManage: true,
      fixLanText: "Fix on LAN",
    };
    const wErr = mount(PoolPage, { props: { lang: "en", context: errCtx, bridge } });
    assertCleanRenderedText(wErr.text());
    expect(wErr.find(".alerts").text()).toBe("Invalid pool config");
    expect(wErr.text()).toContain("Fix on LAN");
    wErr.unmount();
  });

  it("renders switcher navigation, user summary grid, queue filter seg, and racks toggle", async () => {
    const bridge = makeBridge();
    const context: PoolHostContext = {
      mode: "ok",
      msgText: "",
      msgAct: null,
      newBtnHtml: "",
      lanTip: "",
      candHtml: "",
      candModel: null,
      errorText: "",
      canPoolManage: false,
      fixLanText: "",
      switcher: {
        ariaLabel: "Switch pool",
        headHtml: "<b>2 pools</b>",
        items: [
          { id: "p1", label: "Pool A", href: "#/pool/public/p1", dot: "ok", meta: "2 free", tip: "Pool A tip", active: true },
          { id: "p2", label: "Pool B", href: "#/pool/public/p2", dot: "warn", meta: "1 queued", tip: "Pool B tip", active: false },
        ],
      },
      card: {
        id: "p1",
        label: "Pool A",
        adminView: false,
        loadBadgeHtml: '<span class="badge b-ok">Ready</span>',
        kindHtml: '<code>pool:p1</code>',
        tagsHtml: '<span class="badge b-mute">2xA100</span>',
        topRightStat: "2/2 online",
        u24Html: '<span class="u24">65%</span>',
        actionHtml: "",
        roNoteText: "",
        memTagText: "",
        hostMaintHtml: "",
        slimBarHtml: '<div class="pbar">Bar</div>',
        userSummary: {
          ariaLabel: "Pool summary",
          cards: [
            { key: "occ", label: "My Usage", labelTip: "Scope", labelBadgesHtml: '<span class="badge">x2</span>', valueText: "1 GPU · 0 queued", valueBadgesHtml: "", subText: "Solo", subTip: "", numValue: true, numSub: false },
            { key: "run", label: "Available", labelTip: "", labelBadgesHtml: "", valueText: "2 GPUs", valueBadgesHtml: '<span class="badge b-ok">Ready</span>', subText: "0 queued", subTip: "", numValue: true, numSub: true },
            { key: "des", label: "Fair Share", labelTip: "", labelBadgesHtml: "", valueText: "1.0 GPU", valueBadgesHtml: "", subText: "Pool of 2", subTip: "", numValue: true, numSub: false },
          ],
        },
        leftRestHtml: '<div class="ranks">Ranks</div>',
        rightHistHtml: '<div class="hist">Hist</div>',
        details: {
          mode: "public",
          sharedHtml: "",
          showQueueSection: true,
          queueHeading: "Queue",
          queueBadgesHtml: '<span class="badge">2</span>',
          queueSummary: "1 list",
          queueFilter: "all",
          queueFilterAria: "Filter queue",
          queueFilters: [
            { key: "all", label: "All" },
            { key: "local", label: "Local" },
            { key: "joint", label: "Joint" },
          ],
          queueBodyHtml: "",
          queueEmptyText: "No matching rows. ",
          queueLoadMore: { pid: "p1", key: "pq:p1:joint", label: "Load more" },
          fallbackEmptyHtml: "",
          racksFoldKey: "racks:p1",
          racksOpen: false,
          racksTitle: "Hosts",
          racksMeta: "2/2 online",
          racksBodyHtml: '<div class="pracks">Racks</div>',
          candHtml: "",
          candModel: {
            inline: true,
            countParts: [
              { key: "admin.pool_cand_hosts_n", before: "", bold: "1", after: " host" },
              { key: "admin.pool_cand_fleet_n", before: "", bold: "6", after: " servers" },
            ],
            title: "Unassigned Resources: ",
            expandText: "Expand",
            collapseText: "Collapse",
            hostsLabel: "Hosts",
            fleetLabel: "Fleet",
            hostChips: [{ key: "h:h1", href: "#/host/h1", dot: "var(--ok)", label: "Node 1", meta: "2 GPUs" }],
            fleetChips: [{ key: "s:s1", href: "#/hosts/scm/srv/s1", dot: "", label: "OWNER", meta: "" }],
            newBtnHtml: '<button class="btn mini-btn" type="button">+ New pool</button>',
            goScmLabel: "Platform Servers",
          },
        },
      },
      schedHtml: '<div class="sched">Sched</div>',
    };
    const w = mount(PoolPage, { props: { lang: "en", context, bridge } });
    assertCleanRenderedText(w.text());
    expect(w.findAll(".pmy-card")).toHaveLength(3);
    expect(w.find(".pcand-t").text()).not.toMatch(/<\/?b\b/);
    expect(w.findAll(".pcand-t b").map((el) => el.text())).toEqual(["1", "6"]);
    expect(w.find(".pcand-hint-open").text()).toBe("Expand");
    expect(w.find(".pcand-hint-close").text()).toBe("Collapse");
    expect(w.find('.pcand-chip[href="#/hosts/scm/srv/s1"]').text()).toBe("OWNER");
    expect(w.find('.ent-sw-item[aria-current="page"]').attributes("data-ent-id")).toBe("p1");

    const swLink = w.find('.ent-sw-item[data-ent-id="p2"]');
    expect(swLink.attributes("href")).toBe("#/pool/public/p2");
    expect(swLink.attributes("data-ent-sw")).toBe("1");
    const swEv = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    swLink.element.dispatchEvent(swEv);
    expect(swEv.defaultPrevented).toBe(false);

    await w.find('button[data-pqf="joint"]').trigger("click");
    expect(bridge.setPoolQueueFilter).toHaveBeenCalledWith("p1", "joint");

    expect(w.find('button[data-pqmore="p1"]').attributes("data-pqkey")).toBe("pq:p1:joint");
    const racks = w.find('details[data-pfold="racks:p1"]');
    (racks.element as HTMLDetailsElement).open = true;
    await racks.trigger("toggle");
    expect(bridge.setPoolRacksOpen).toHaveBeenCalledWith("p1", true);
    w.unmount();
  });
});

describe("MePage", () => {
  it("renders offline, token-ro, and ok account states safely", () => {
    const bridge = makeBridge();
    const offlineCtx: MeHostContext = {
      mode: "offline",
      tab: "profile",
      name: "",
      isAdmin: false,
      isAccount: false,
      roleLabel: "",
      entryLabel: "",
      canText: "",
      summaryText: "",
      avHtml: "",
      avPick: false,
      avBusy: false,
      avPreview: null,
      actionsMenuHtml: "",
      logoutIconHtml: "",
      feedbackHtml: "",
      loadErr: "",
      sections: [],
      tokFold: null,
    };
    const wOff = mount(MePage, { props: { lang: "en", context: offlineCtx, bridge } });
    assertCleanRenderedText(wOff.text());
    expect(wOff.text()).toContain("Account settings require an online server");
    wOff.unmount();

    const roCtx: MeHostContext = {
      ...offlineCtx,
      mode: "token-ro",
      name: "bot",
      roleLabel: "Member",
      canText: "Read only",
      avHtml: '<span class="uav">B</span>',
      sections: ['<section class="card client">CLI</section>'],
    };
    const wRo = mount(MePage, { props: { lang: "en", context: roCtx, bridge } });
    assertCleanRenderedText(wRo.text());
    expect(wRo.text()).toContain("Token sessions are read-only");
    expect(wRo.find(".client").exists()).toBe(true);
    wRo.unmount();

    const xss = '<img src=x onerror="window.__xss=1">';
    const okCtx: MeHostContext = {
      ...offlineCtx,
      mode: "ok",
      tab: "security",
      name: xss,
      isAdmin: false,
      isAccount: true,
      roleLabel: "Member",
      entryLabel: "LAN",
      canText: "Manage own projects",
      summaryText: "2 hosts · 1 pool",
      avHtml: '<span class="uav">A</span>',
      avPick: true,
      avPreview: { src: "data:image/png;base64,AA==", label: "Preview 128px", saveLabel: "Save", busy: false },
      actionsMenuHtml: '<button class="menu">Actions</button>',
      logoutIconHtml: '<svg data-ico="power"></svg>',
      feedbackHtml: '<div class="rn-state">Saved</div>',
      loadErr: xss,
      sections: ['<section class="card sess">Sessions</section>'],
      tokFold: {
        open: true,
        summary: "API Tokens",
        meta: "1 token",
        headHtml: '<span class="help">?</span>',
        bodyHtml: '<div class="tok-list">T1</div>',
      },
    };
    const wOk = mount(MePage, { props: { lang: "en", context: okCtx, bridge } });
    assertCleanRenderedText(wOk.text());
    expect(wOk.findAll('img[src="x"]')).toHaveLength(0);
    expect(wOk.find(".av-prev").text()).toContain("Preview 128px");
    expect(wOk.find("details[data-tokfold]").attributes("open")).toBeDefined();
    expect(wOk.find(".tok-list").text()).toBe("T1");
    wOk.unmount();
  });

  it("PoolSwitcher delegates click to global nav without preventDefault", () => {
    const w = mount(PoolSwitcher, {
      props: {
        model: {
          ariaLabel: "Switch pool",
          headHtml: "",
          items: [
            { id: "p1", label: "P1", href: "#/pool/all/p1", dot: "ok", meta: "", tip: "", active: true },
            { id: "p2", label: "P2", href: "#/pool/all/p2", dot: "warn", meta: "", tip: "", active: false },
          ],
        },
      },
    });
    const links = w.findAll("a.ent-sw-item");
    expect(links).toHaveLength(2);
    expect(links[1]?.attributes("data-ent-sw")).toBe("1");
    const ev = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    links[1]?.element.dispatchEvent(ev);
    expect(ev.defaultPrevented).toBe(false);
    w.unmount();
  });
});
