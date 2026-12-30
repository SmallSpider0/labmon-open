import { mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { describe, expect, it, vi } from "vitest";
import type { Language } from "../../labmon/types/api.generated";
import type {
  OverviewHomeBridge,
  OverviewHostContext,
  OverviewTlCtlContext,
} from "../src/bridge/types";
import OverviewPage from "../src/pages/overview/OverviewPage.vue";

const DICT: Readonly<Record<Language, Readonly<Record<string, string>>>> = {
  "zh-CN": {
    "member.home_al_collapse": "收起告警",
    "member.home_al_expand": "展开其余 {n} 条",
    "member.home_rpt_pending": "有 {n} 条待处理反馈",
    "member.home_rpt_go": "去处理",
    "member.home_svc_alert_bar": "{title}：{parts}",
    "member.home_svc_show_btn": "恢复显示",
    "member.home_kpi_details_lbl": "明细",
    "member.home_svc_not_checked": "尚未体检",
    "member.home_tl_pool_filter_aria": "按算力池筛选",
    "member.home_log_days_all": "全部",
    "member.home_tl_far_aria": "远景预测显示方式",
    "member.home_tl_far_agg": "远景聚合",
    "member.home_tl_far_detail": "展开明细",
    "member.home_tl_idle_hidden_btn": "显示 {n} 个空闲项",
    "member.home_tl_idle_hide_btn": "隐藏 {n} 个空闲项",
    "member.home_tl_idle_hidden_note": "已隐藏 {n} 张空闲卡",
    "member.home_tk_no_tl": "暂无时间线",
    "member.home_all_hidden": "已隐藏全部首页模块",
    "member.home_custom_btn": "自定义首页",
    "member.home_reset_prefs": "恢复默认",
    "member.home_pool_more": "算力池",
    "member.home_colab_more": "Colab",
    "member.home_pool_detail_more": "查看算力池",
    "member.home_colab_detail_more": "查看 Colab",
    "member.home_new_proj_btn": "登记新项目",
    "member.home_no_projects": "暂无项目",
    "member.home_hosts_density_aria": "主机显示密度",
    "member.home_mode_compact": "紧凑",
    "member.home_mode_card": "卡片",
    "member.home_all_hosts_more": "全部主机",
    "member.home_folded_paren": "（已折叠）",
    "member.home_hosts_collapse": "收起至 {n} 台",
    "member.home_hosts_expand_rest": "展开其余 {n} 台",
    "member.home_ck_progress_aria": "完成 {done} / 3",
    "member.home_ob_progress": "{done} / 4",
    "member.home_ob_done": "已完成",
    "member.home_ob_pending": "待完成",
    "member.home_rec_card_title": "最近记录",
    "common.fm_all": "全部",
    "common.fm_opt_def": "选项",
    "common.fm_aria": "筛选",
    "common.fm_aria_p": "按{p}筛选",
    "common.fm_search_ph": "搜索{p}…",
    "common.fm_search_aria": "搜索{p}",
    "common.fm_empty": "没有匹配的选项",
  },
  en: {
    "member.home_al_collapse": "Collapse alerts",
    "member.home_al_expand": "Show {n} more",
    "member.home_rpt_pending": "{n} pending reports",
    "member.home_rpt_go": "Review",
    "member.home_svc_alert_bar": "{title}: {parts}",
    "member.home_svc_show_btn": "Show card",
    "member.home_kpi_details_lbl": "Details",
    "member.home_svc_not_checked": "Not checked yet",
    "member.home_tl_pool_filter_aria": "Filter by pool",
    "member.home_log_days_all": "All",
    "member.home_tl_far_aria": "Far horizon mode",
    "member.home_tl_far_agg": "Far grouped",
    "member.home_tl_far_detail": "Show jobs",
    "member.home_tl_idle_hidden_btn": "Show {n} idle",
    "member.home_tl_idle_hide_btn": "Hide {n} idle",
    "member.home_tl_idle_hidden_note": "{n} idle hidden",
    "member.home_tk_no_tl": "No timeline",
    "member.home_all_hidden": "All overview modules hidden",
    "member.home_custom_btn": "Customize",
    "member.home_reset_prefs": "Reset default",
    "member.home_pool_more": "Pools",
    "member.home_colab_more": "Colab",
    "member.home_pool_detail_more": "All pools",
    "member.home_colab_detail_more": "All Colab",
    "member.home_new_proj_btn": "Add project",
    "member.home_no_projects": "No projects",
    "member.home_hosts_density_aria": "Host density",
    "member.home_mode_compact": "Compact",
    "member.home_mode_card": "Card",
    "member.home_all_hosts_more": "All hosts",
    "member.home_folded_paren": "(folded)",
    "member.home_hosts_collapse": "Collapse to {n}",
    "member.home_hosts_expand_rest": "Show {n} more",
    "member.home_ck_progress_aria": "Progress {done} / 3",
    "member.home_ob_progress": "{done} / 4",
    "member.home_ob_done": "Done",
    "member.home_ob_pending": "Pending",
    "member.home_rec_card_title": "Recent records",
    "common.fm_all": "All",
    "common.fm_opt_def": "options",
    "common.fm_aria": "Filter",
    "common.fm_aria_p": "Filter by {p}",
    "common.fm_search_ph": "Search {p}…",
    "common.fm_search_aria": "Search {p}",
    "common.fm_empty": "No matching options",
  },
};

function makeT(langRef: { value: Language }) {
  return (key: string, params?: Readonly<Record<string, unknown>>): string => {
    const raw = DICT[langRef.value][key];
    if (!raw) throw new Error(`Missing test i18n key: ${key}`);
    return raw.replace(/\{(\w+)\}/g, (_, k: string) => String(params?.[k] ?? ""));
  };
}

function makeBridge(lang: Language = "zh-CN") {
  const langRef = { value: lang };
  let tlCtlCb: ((next: OverviewTlCtlContext) => void) | null = null;
  const bridge: OverviewHomeBridge = {
    t: makeT(langRef),
    lang: () => langRef.value,
    nav: vi.fn(),
    toggleAlerts: vi.fn(),
    runHomeAction: vi.fn(),
    selectTlPool: vi.fn(),
    setTlFarMode: vi.fn(),
    toggleTlIdle: vi.fn(),
    drawTimeline: vi.fn(),
    registerTlCtl: (cb) => { tlCtlCb = cb; },
    syncTopHeight: vi.fn(),
    iconSvg: (name) => `<svg class="ico" data-ico="${name}"></svg>`,
  };
  return {
    bridge,
    setLang: (l: Language) => { langRef.value = l; },
    emitTlCtl: (next: OverviewTlCtlContext) => { tlCtlCb?.(next); },
  };
}

function makeContext(overrides: Partial<OverviewHostContext> = {}): OverviewHostContext {
  return {
    live: true,
    isAdmin: true,
    emptyOnboardOnly: false,
    onboard: null,
    checklist: null,
    personalHintHtml: "",
    alerts: {
      na: 0,
      expanded: false,
      items: [],
      toggleMode: "",
      toggleMoreN: 0,
      toggleMobN: 0,
      ackErr: "",
      platformFaultHtml: "",
      reportPending: 0,
      reportHref: "#/log?view=report&pending=1",
      svcHidden: null,
    },
    activeOrder: ["kpi", "projects", "tasks", "hosts", "svc", "rec"],
    alertsAfterKpi: true,
    allHidden: false,
    customHref: "#/home/custom",
    kpis: {
      colsCls: "k4",
      cards: [
        {
          id: "compute",
          title: "Compute",
          valHtml: "4<small> free</small>",
          valStyle: "",
          subHtml: "VRAM 20%",
          tip: "tip-compute",
          href: "#/kpi/compute",
          active: true,
        },
        {
          id: "work",
          title: "Work",
          valHtml: "2 / 1",
          valStyle: "",
          subHtml: "ETA",
          tip: "tip-work",
          href: "#/kpi/work",
          active: false,
        },
      ],
    },
    svc: {
      state: "ready",
      title: "Service Health",
      roleLabel: "Primary",
      sumBitsHtml: "HOST · Windows + WSL",
      howTip: "how",
      badgeText: "1 warning",
      badgeCls: "b-warn",
      expand: true,
      inMaint: true,
      maintText: "Maintenance until 18:00",
      tiles: [
        { key: "uptime", kHtml: "Uptime", vHtml: "3d", sHtml: "since Mon", hit: false, cls: "", tip: "t1" },
        { key: "mem", kHtml: "Memory", vHtml: "12 GiB", sHtml: "of 64 GiB", hit: true, cls: "subhit", tip: "t2" },
      ],
      warns: ["Disk almost full"],
      errs: ["Read failed"],
    },
    projects: {
      title: "Projects",
      helpHtml: "",
      showNewBtn: true,
      hdSubHtml: `<span class="sm mut">Fair share</span>`,
      smsg: "",
      myCompHtml: "",
      rows: [
        {
          id: "proj-a",
          href: "#/p/proj-a",
          title: "Alpha",
          color: "#378add",
          pinned: true,
          dense: false,
          pinBtnHtml: "",
          ctlHtml: "",
          badgesHtml: "",
          actHtml: `<span class="prow-act num">1 run</span>`,
          etaHtml: `<span class="prow-eta">ETA</span>`,
          mkHtml: "",
          wtHtml: "",
          totHtml: "",
          shareHtml: "",
        },
      ],
    },
    hosts: {
      title: "Hosts",
      helpHtml: "",
      sumText: "2 / 2 online",
      scopeSegHtml: "",
      showModeSeg: true,
      mode: "compact",
      poolStrip: {
        label: "Pools",
        helpHtml: "",
        moreKind: "both",
        items: [
          {
            kind: "pool",
            key: "p:pub",
            href: "#/pool/public/pub",
            tip: "pool tip",
            label: "Pool A",
            iconName: "",
            badgesHtml: `<span class="badge b-ok tag-sm">Open</span>`,
            valHtml: "<b>2</b> / 4",
            maxFreeHtml: "",
            barHtml: "",
            metaHtml: "2/2 online",
          },
          {
            kind: "colab",
            key: "c:cb1",
            href: "#/colab/mine/cb1",
            tip: "",
            label: "Colab 1",
            iconName: "cloud",
            badgesHtml: "",
            valHtml: "<b>12.0 CU</b>",
            maxFreeHtml: "",
            barHtml: "",
            metaHtml: "1/2",
          },
        ],
      },
      hasHosts: true,
      hasPoolGroup: true,
      flatListHtml: "",
      groups: [
        { key: "pub", label: "Pool A", metaText: "2/2", folded: false, listHtml: `<div class="hrows">row</div>` },
        { key: "__other__", label: "Other", metaText: "1/1", folded: true, listHtml: "" },
      ],
      moreMode: "expand",
      moreCount: 2,
      emptyHtml: "",
      endedOpen: false,
      endedTitle: "Ended (1)",
      endedHint: "Details",
      endedBodyHtml: `<div class="eph-end">done</div>`,
    },
    rec: {
      key: "home",
      open: true,
      activeId: "done",
      tabs: [
        { id: "done", name: "Done", noteHtml: "job1" },
        { id: "events", name: "Events", noteHtml: "" },
      ],
      bodyHtml: `<table id="done-mock"><tbody><tr><td>done1</td></tr></tbody></table>`,
    },
    tasks: {
      visible: true,
      title: "Tasks",
      helpHtml: `<span class="htip-mock">?</span>`,
      headHtml: "2 running",
      hasTl: true,
      tlOpen: true,
      listOpen: true,
      tlKeyOpen: false,
      dispMenuHtml: `<div class="popw"><button type="button">Display</button></div>`,
      listHtml: `<table id="jobs-mock"><tbody><tr><td>job1</td></tr></tbody></table>`,
      showNoTlEmpty: false,
      tlCtl: {
        sig: "s1",
        showHost: true,
        showPoolFilter: true,
        poolGroups: [
          { key: "pool-a", label: "Pool A" },
          { key: "pool-b", label: "Pool B" },
          { key: "__other__", label: "Other" },
        ],
        pool: "pool-a",
        hasFarPlan: true,
        tlFar: "agg",
        canHideIdle: true,
        hideIdle: true,
        idleCount: 4,
        hiddenIdle: 3,
        occHintHtml: `<span class="sm mut">hint</span>`,
      },
    },
    ...overrides,
  };
}

describe("OverviewPage", () => {
  it("renders KPI cards after-kpi alert placement, svc card, and draws timeline on mount", () => {
    const { bridge } = makeBridge("zh-CN");
    const ctx = makeContext({
      alerts: {
        na: 6,
        expanded: false,
        items: Array.from({ length: 6 }, (_, i) => ({
          html: `<span>Alert ${i}</span>`,
          hasAct: i === 0,
          tier: i >= 5 ? "more" : i >= 3 ? "dsk" : "top",
        })),
        toggleMode: "all",
        toggleMoreN: 1,
        toggleMobN: 3,
        ackErr: "ack error",
        platformFaultHtml: `<div id="pf-note">fault</div>`,
        reportPending: 2,
        reportHref: "#/log?view=report&pending=1",
        svcHidden: { title: "Service", parts: "warn A" },
      },
    });
    const w = mount(OverviewPage, { props: { lang: "zh-CN", context: ctx, bridge } });

    expect(w.find(".kpis.k4").exists()).toBe(true);
    const activeKpi = w.find('[data-hkpi="compute"]');
    expect(activeKpi.classes()).toContain("on");
    expect(activeKpi.attributes("aria-expanded")).toBe("true");
    expect(activeKpi.attributes("data-drw")).toBe("#/kpi/compute");

    const sections = w.findAll("section.home-mod");
    expect(sections.map((s) => s.attributes("data-hmod"))).toEqual(["kpi", "projects", "tasks", "hosts", "svc", "rec"]);
    const html = w.html();
    expect(html.indexOf('id="hmod-kpi"')).toBeLessThan(html.indexOf('id="home-alerts"'));
    expect(html.indexOf('id="home-alerts"')).toBeLessThan(html.indexOf('id="hmod-projects"'));
    expect(w.findAll("#home-alerts .al-it")).toHaveLength(6);
    expect(w.find("#home-alerts .al-it").classes()).toContain("al-has-act");
    expect(w.find(".al-dsk").exists()).toBe(true);
    expect(w.find(".al-more").exists()).toBe(true);
    expect(w.find("#home-report-notice").text()).toContain("2");
    expect(w.find("#home-svc-alert").text()).toContain("warn A");
    expect(w.find("details.svc-fold").attributes("open")).toBeDefined();
    expect(w.findAll(".svc-t")).toHaveLength(2);
    expect(w.find(".svc-t.hit").exists()).toBe(true);
    expect(w.find("#tlbox").attributes("data-own")).toBe("1");
    expect(w.find("#tlctl").attributes("data-v2-owned")).toBe("1");
    expect(bridge.drawTimeline).toHaveBeenCalledTimes(1);
    expect(html).not.toMatch(/\b(?:member|common)\.[a-z0-9_]+/);
  });

  it("handles alert toggle, report nav, svc-show, pool seg, and far horizon mode", async () => {
    const { bridge } = makeBridge("zh-CN");
    const ctx = makeContext({
      alerts: {
        na: 4,
        expanded: false,
        items: Array.from({ length: 4 }, (_, i) => ({ html: `A${i}`, hasAct: false, tier: i >= 3 ? "dsk" : "top" })),
        toggleMode: "mob",
        toggleMoreN: 0,
        toggleMobN: 1,
        ackErr: "",
        platformFaultHtml: "",
        reportPending: 3,
        reportHref: "#/log?view=report&pending=1",
        svcHidden: { title: "Svc", parts: "down" },
      },
    });
    const w = mount(OverviewPage, { props: { lang: "zh-CN", context: ctx, bridge } });

    await w.find("[data-alexp]").trigger("click");
    expect(bridge.toggleAlerts).toHaveBeenCalledTimes(1);
    await w.find(".hrn-go").trigger("click");
    expect(bridge.nav).toHaveBeenCalledWith("#/log?view=report&pending=1");
    await w.find('[data-hact="svc-show"]').trigger("click");
    expect(bridge.runHomeAction).toHaveBeenCalledWith("svc-show");
    await w.find('[data-tlpool="pool-b"]').trigger("click");
    expect(bridge.selectTlPool).toHaveBeenCalledWith("pool-b");
    await w.find('[data-tl-far-mode="detail"]').trigger("click");
    expect(bridge.setTlFarMode).toHaveBeenCalledWith("detail");
  });

  it("uses shared FilterMenu with search when pool groups exceed 8 and reacts to live tlCtl updates", async () => {
    const { bridge, emitTlCtl } = makeBridge("zh-CN");
    const manyPools = Array.from({ length: 9 }, (_, i) => ({ key: `p${i}`, label: `Pool ${i}` }));
    const ctx = makeContext({
      tasks: {
        ...makeContext().tasks,
        tlCtl: {
          sig: "many-1",
          showHost: true,
          showPoolFilter: true,
          poolGroups: manyPools,
          pool: "",
          hasFarPlan: false,
          tlFar: "agg",
          canHideIdle: false,
          hideIdle: false,
          idleCount: 0,
          hiddenIdle: 0,
          occHintHtml: "",
        },
      },
    });
    const w = mount(OverviewPage, { props: { lang: "zh-CN", context: ctx, bridge } });
    expect(w.find('[data-tlpool]').exists()).toBe(false);
    await w.find("#fm-tl_pool").trigger("click");
    expect(w.find(".fm-q").exists()).toBe(true);
    expect(w.find('[data-fmval=""]').exists()).toBe(true);
    await w.find('[data-fmval="p3"]').trigger("click");
    expect(bridge.selectTlPool).toHaveBeenCalledWith("p3");
    await w.find("#fm-tl_pool").trigger("click");
    await w.find('[data-fmval=""]').trigger("click");
    expect(bridge.selectTlPool).toHaveBeenCalledWith("");

    emitTlCtl({
      sig: "many-2",
      showHost: false,
      showPoolFilter: false,
      poolGroups: [],
      pool: "",
      hasFarPlan: true,
      tlFar: "detail",
      canHideIdle: true,
      hideIdle: false,
      idleCount: 5,
      hiddenIdle: 0,
      occHintHtml: "",
    });
    await nextTick();
    expect(w.find('[data-tl-far-mode="detail"]').classes()).toContain("on");
    await w.find("[data-tlidle]").trigger("click");
    expect(bridge.toggleTlIdle).toHaveBeenCalledTimes(1);

    // 后续轮询/抽屉开关传入初始快照（hasFarPlan: false）时不得覆盖 drawTimeline 推送的实时模型
    await w.setProps({
      context: makeContext({
        tasks: {
          ...makeContext().tasks,
          tlCtl: {
            sig: "reset-attempt",
            showHost: true,
            showPoolFilter: false,
            poolGroups: [],
            pool: "",
            hasFarPlan: false,
            tlFar: "agg",
            canHideIdle: false,
            hideIdle: false,
            idleCount: 0,
            hiddenIdle: 0,
            occHintHtml: "",
          },
        },
      }),
    });
    await nextTick();
    expect(w.find('[data-tl-far-mode="detail"]').classes()).toContain("on");
    expect(w.find("[data-tlidle]").exists()).toBe(true);
  });

  it("renders empty onboard-only state, all-hidden state, and English switch cleanly", async () => {
    const { bridge, setLang } = makeBridge("zh-CN");
    const wEmpty = mount(OverviewPage, {
      props: {
        lang: "zh-CN",
        context: makeContext({
          emptyOnboardOnly: true,
          onboard: {
            title: "Start here",
            doneN: 1,
            neverText: "Never share secrets.",
            steps: [
              { n: 1, ok: true, locked: false, title: "Compute", descHtml: "Ready", actsHtml: "" },
              { n: 2, ok: false, locked: false, title: "CLI", descHtml: "Login", actsHtml: `<a href="#/me">Guide</a>` },
            ],
          },
          alerts: { ...makeContext().alerts, na: 1, items: [{ html: "warn", hasAct: false, tier: "top" }] },
        }),
        bridge,
      },
    });
    expect(wEmpty.find("#home-alerts").exists()).toBe(true);
    expect(wEmpty.findAll(".ob-step")).toHaveLength(2);
    expect(wEmpty.find(".ob-mark").text()).toBe("✓");
    expect(wEmpty.find(".ob-never").text()).toContain("Never share secrets");
    expect(wEmpty.find(".kpis").exists()).toBe(false);

    const wCheck = mount(OverviewPage, {
      props: {
        lang: "zh-CN",
        context: makeContext({
          checklist: {
            title: "Checklist",
            pushOk: false,
            doneN: 1,
            pctDone: 33,
            scene: "home_onboard_push",
            ttlMs: 86400000,
            dismissLabel: "Hide today",
            rows: [
              { key: "push", ok: false, pri: true, opt: false, title: "Push", badgeHtml: `<span class="badge b-bad">Required</span>`, descHtml: "Set up", actHtml: "" },
              { key: "tok", ok: true, pri: false, opt: false, title: "Token", badgeHtml: "", descHtml: "OK", actHtml: "" },
            ],
          },
        }),
        bridge,
      },
    });
    expect(wCheck.find("[data-home-checklist]").exists()).toBe(true);
    expect(wCheck.findAll(".ob-ck-row")).toHaveLength(2);
    expect(wCheck.findAll(".ob-ck-ico")[1]?.text()).toBe("✓");
    expect(wCheck.find(".hpool-strip").exists()).toBe(true);
    expect(wCheck.findAll(".hp-item")).toHaveLength(2);
    expect(wCheck.findAll(".prow")).toHaveLength(1);
    expect(wCheck.findAll(".hpool-gh")).toHaveLength(2);
    expect(wCheck.find('[data-fold="rec:home"]').attributes("open")).toBeDefined();
    expect(wCheck.find('[data-rtab="done"]').classes()).toContain("on");
    expect(wCheck.find('[data-hact="host-mode"][data-v="compact"]').classes()).toContain("on");
    expect(wCheck.find('[data-hact="hosts-more"]').exists()).toBe(true);
    expect(wCheck.find('[data-fold="ephEnd"]').exists()).toBe(true);

    const wHid = mount(OverviewPage, {
      props: {
        lang: "zh-CN",
        context: makeContext({
          activeOrder: [],
          alertsAfterKpi: false,
          allHidden: true,
        }),
        bridge,
      },
    });
    expect(wHid.find(".home-all-hidden").exists()).toBe(true);
    expect(wHid.find('[data-drw="#/home/custom"]').exists()).toBe(true);
    await wHid.find('[data-hact="reset-prefs"]').trigger("click");
    expect(bridge.runHomeAction).toHaveBeenCalledWith("reset-prefs");

    setLang("en");
    await wHid.setProps({ lang: "en" });
    expect(wHid.text()).toContain("All overview modules hidden");
    expect(wHid.text()).toContain("Reset default");
    expect(wHid.html()).not.toMatch(/\b(?:member|common)\.[a-z0-9_]+/);
  });
});
