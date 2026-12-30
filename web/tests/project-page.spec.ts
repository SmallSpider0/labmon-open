import { mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { describe, expect, it, vi } from "vitest";
import type { Language } from "../../labmon/types/api.generated";
import type {
  ProjectHostBridge,
  ProjectHostContext,
} from "../src/bridge/types";
import ProjectPage from "../src/pages/project/ProjectPage.vue";

const DICT: Readonly<Record<Language, Readonly<Record<string, string>>>> = {
  "zh-CN": {
    "member.page_switch_loading": "Loading project…",
    "member.page_switch_err": "Load failed: {msg}",
    "member.page_retry": "Retry",
    "member.page_no_data": "No data",
    "member.page_back_overview": "Overview",
    "member.page_collect_now": "Collect now",
    "member.page_manage": "Manage",
    "member.page_manage_tip": "Manage settings",
    "member.page_alerts_n": "{n} alerts",
    "member.page_alerts_ok": "Healthy",
    "member.page_esc_title": "Pending ({n})",
    "member.page_esc_fold": "Fold",
    "member.page_esc_expand": "Expand",
    "member.page_esc_resolve": "Resolve",
    "member.page_esc_resolving": "Resolving…",
    "member.page_esc_ask": "Action: ",
    "member.page_kpi_detail": "Detail",
    "member.page_tl_title": "Timeline",
    "member.page_grp_title": "Groups",
    "member.page_grp_hdr": "Done / ETA",
    "member.page_grp_done_sum": "Completed {n} ({jobs})",
    "member.page_grp_done_old": " earlier",
    "member.page_grp_cal_lbl": "Cal: ",
    "member.page_st_running": "Running",
    "member.page_n_items": "{n} items",
    "member.page_run_compact": "Compact",
    "member.page_run_full": "Full",
    "member.page_run_hdr": "Progress / ETA",
    "member.page_run_empty": "Idle",
    "member.page_res_fold_embed": "Resources (collapsed)",
    "member.page_res_fold_n": "Resources · {n} hosts",
    "member.page_res_fold_hint": " (expand)",
    "member.page_res_title": "Resources",
    "member.page_res_sub": "GPU / CPU / RAM / Disk",
    "member.page_res_hrs": "{n}h",
    "member.page_res_load_err": "Res err: {msg}",
    "member.page_res_loading": "Loading resources…",
    "member.page_res_empty": "No host resources",
    "member.page_jdet_sum": "Jobs ({n})",
    "member.page_jdet_search_ph": "Search jobs",
    "member.page_jdet_search_aria": "Search jobs",
    "member.page_jdet_clear": "Clear",
    "member.page_jdet_lane_pfx": "Lane",
    "member.page_jdet_lane_all_n": "All {n} lanes",
    "member.page_jdet_lane_aria": "Filter by lane",
    "member.page_jdet_lane_search": "Search lane",
    "member.page_tl_hf_all": "All {n}",
    "member.page_jdet_gfilt_aria": "Filter by group",
    "member.page_jdet_gfilt_search": "Search group",
    "member.page_jdet_load_err": "Jobs err: {msg}",
    "member.page_jdet_loading": "Loading jobs…",
    "member.page_jdet_page_zero": "0 items",
    "member.page_jdet_prev": "Prev",
    "member.page_jdet_next": "Next",
    "member.page_jdet_th_job": "Job",
    "member.page_jdet_th_st": "Status",
    "member.page_jdet_th_est": "Est",
    "member.page_jdet_th_used": "Used",
    "member.page_jdet_th_start": "Start",
    "member.page_jdet_th_end": "End",
    "member.page_jdet_th_out": "Output",
    "member.page_jdet_dl_est": "Est",
    "member.page_jdet_dl_used": "Used",
    "member.page_jdet_dl_end": "End",
    "common.fm_all": "All",
    "common.fm_opt_def": "option",
    "common.fm_aria": "Filter",
    "common.fm_aria_p": "Filter by {p}",
    "common.fm_search_ph": "Search {p}…",
    "common.fm_search_aria": "Search {p}",
    "common.fm_empty": "No matches",
    "common.feat_maintenance_retry_label": "Maint retry",
  },
  en: {
    "member.page_switch_loading": "Loading project…",
    "member.page_switch_err": "Load failed: {msg}",
    "member.page_retry": "Retry",
    "member.page_no_data": "No data",
    "member.page_back_overview": "Overview",
    "member.page_collect_now": "Collect",
    "member.page_manage": "Manage",
    "member.page_manage_tip": "Settings",
    "member.page_alerts_n": "{n} alerts",
    "member.page_alerts_ok": "OK",
    "member.page_esc_title": "Actions ({n})",
    "member.page_esc_fold": "Fold",
    "member.page_esc_expand": "Show",
    "member.page_esc_resolve": "Done",
    "member.page_esc_resolving": "Saving…",
    "member.page_esc_ask": "Ask: ",
    "member.page_kpi_detail": "Detail",
    "member.page_tl_title": "Timeline",
    "member.page_grp_title": "Groups",
    "member.page_grp_hdr": "Done / ETA",
    "member.page_grp_done_sum": "Done {n} ({jobs})",
    "member.page_grp_done_old": " old",
    "member.page_grp_cal_lbl": "Cal: ",
    "member.page_st_running": "Running",
    "member.page_n_items": "{n} jobs",
    "member.page_run_compact": "Compact",
    "member.page_run_full": "Detail",
    "member.page_run_hdr": "Progress",
    "member.page_run_empty": "None",
    "member.page_res_fold_embed": "Resources",
    "member.page_res_fold_n": "Resources · {n}",
    "member.page_res_fold_hint": " (open)",
    "member.page_res_title": "Resources",
    "member.page_res_sub": "GPU / CPU / RAM / Disk",
    "member.page_res_hrs": "{n}h",
    "member.page_res_load_err": "Res err: {msg}",
    "member.page_res_loading": "Loading resources…",
    "member.page_res_empty": "No host resources",
    "member.page_jdet_sum": "Job details ({n})",
    "member.page_jdet_search_ph": "Search jobs",
    "member.page_jdet_search_aria": "Search jobs",
    "member.page_jdet_clear": "Clear",
    "member.page_jdet_lane_pfx": "Lane",
    "member.page_jdet_lane_all_n": "All {n} lanes",
    "member.page_jdet_lane_aria": "Filter by lane",
    "member.page_jdet_lane_search": "Search lane",
    "member.page_tl_hf_all": "All {n}",
    "member.page_jdet_gfilt_aria": "Filter by group",
    "member.page_jdet_gfilt_search": "Search group",
    "member.page_jdet_load_err": "Jobs err: {msg}",
    "member.page_jdet_loading": "Loading jobs…",
    "member.page_jdet_page_zero": "0 items",
    "member.page_jdet_prev": "Prev",
    "member.page_jdet_next": "Next",
    "member.page_jdet_th_job": "Job",
    "member.page_jdet_th_st": "Status",
    "member.page_jdet_th_est": "Est",
    "member.page_jdet_th_used": "Used",
    "member.page_jdet_th_start": "Start",
    "member.page_jdet_th_end": "End",
    "member.page_jdet_th_out": "Output",
    "member.page_jdet_dl_est": "Est",
    "member.page_jdet_dl_used": "Used",
    "member.page_jdet_dl_end": "End",
    "common.fm_all": "All",
    "common.fm_opt_def": "option",
    "common.fm_aria": "Filter",
    "common.fm_aria_p": "Filter by {p}",
    "common.fm_search_ph": "Search {p}…",
    "common.fm_search_aria": "Search {p}",
    "common.fm_empty": "No matches",
    "common.feat_maintenance_retry_label": "Retry",
  },
};

function makeBridge(langRef: { cur: Language }): ProjectHostBridge & {
  morphHtml: ReturnType<typeof vi.fn>;
  onToggleDetails: ReturnType<typeof vi.fn>;
  onJobFilter: ReturnType<typeof vi.fn>;
  onMenuState: ReturnType<typeof vi.fn>;
  onFlush: ReturnType<typeof vi.fn>;
} {
  return {
    t: (k, p) => {
      let s = DICT[langRef.cur][k] ?? k;
      if (p) {
        for (const [pk, pv] of Object.entries(p)) {
          s = s.replaceAll(`{${pk}}`, String(pv));
        }
      }
      return s;
    },
    lang: () => langRef.cur,
    morphHtml: vi.fn((el: HTMLElement, html: string) => {
      el.innerHTML = html;
    }),
    onToggleDetails: vi.fn(),
    onJobFilter: vi.fn(),
    onMenuState: vi.fn(),
    onFlush: vi.fn(),
  };
}

function sampleContext(overrides: Partial<ProjectHostContext> = {}): ProjectHostContext {
  return {
    mode: "ready",
    switchTitle: "",
    switchMsg: "",
    switchErr: "",
    annHtml: "",
    topline: {
      embed: false,
      live: true,
      projectId: "proj-a",
      title: "Demo Alpha",
      colorDotHtml: '<span class="dot" style="background:#378ADD"></span>',
      roBadgeText: "",
      themeBtnHtml: '<button type="button" class="btn">T</button>',
      canCollect: true,
      busy: false,
      canMaint: false,
      maintHref: "",
      canManage: true,
      manageHref: "../../#/p/proj-a/manage",
      updatedText: "10:00",
      stale: false,
      hostsHtml: '<span class="nw">srv-a</span>',
      badgesHtml: "",
      alertCount: 1,
      feedbackHtml: "",
      alertsHtml: "",
      ackErr: "",
      escalations: {
        projectId: "proj-a",
        items: [
          {
            key: "esc-1",
            holdingCls: "b-bad",
            holdingLabel: "Blocked",
            isBlocked: true,
            reasonLabel: "Quota",
            relTime: "5m ago",
            updatedTip: "10:00",
            summary: "Need approval",
            ask: "Confirm slot",
            busy: false,
          },
        ],
        folded: false,
        hasBlocked: true,
        writable: true,
        msg: "",
        err: "",
      },
      platformFaultHtml: "",
    },
    pushHtml: "",
    kpis: {
      cards: [
        {
          id: "done",
          titleHtml: "ETA",
          valHtml: "12:00",
          valStyle: "",
          midHtml: "",
          subHtml: "2 lanes",
          tip: "tip-done",
          open: false,
        },
        {
          id: "jobs",
          titleHtml: "Jobs",
          valHtml: "4<small> / 10</small>",
          valStyle: "",
          midHtml: "",
          subHtml: "run 2",
          tip: "tip-jobs",
          open: true,
        },
      ],
    },
    timeline: { helpHtml: "" },
    colsStack: false,
    groups: {
      cntWidth: "max(46px, calc(5ch + 4px))",
      helpHtml: "",
      activeRows: [
        {
          id: "g1",
          label: "train",
          color: "#378ADD",
          active: true,
          barHtml: '<div class="meter"></div>',
          countText: "2/5",
          statusHtml: '<span class="sm num">12:00</span>',
          tip: "tip-g1",
        },
      ],
      doneCount: 1,
      doneJobs: 3,
      doneMany: true,
      doneOpen: false,
      doneTip: "tip-done",
      doneCut: 0,
      doneCutTip: "",
      doneSquares: [{ id: "g2", color: "#5DCAA5", tip: "sq-g2" }],
      doneRows: [
        {
          id: "g2",
          label: "prep",
          color: "#5DCAA5",
          active: false,
          barHtml: '<div class="meter"></div>',
          countText: "3/3",
          statusHtml: '<span class="badge b-ok">OK</span>',
          tip: "tip-g2",
        },
      ],
      calHtml: "train x1.10",
      calTip: "cal-tip",
    },
    running: {
      helpHtml: "",
      many: true,
      runCount: 7,
      compact: true,
      compactHintsHtml: "",
      groups: [
        {
          key: "g1",
          label: "train",
          color: "#378ADD",
          open: true,
          metaText: "7 jobs",
          tip: "rg-tip",
          rows: [
            {
              id: "l1\0j1",
              name: "j1",
              lane: "srv-a",
              barHtml: '<div class="meter"></div>',
              rightHtml: "10m",
              mgTag: "0,1",
              unbalLabel: "Unbalanced",
              ltBtnHtml: "",
              tip: "j1-tip",
            },
          ],
        },
      ],
      idleText: "1 idle lane",
      idleBad: false,
      idleTip: "idle-tip",
      fullHtml: "",
    },
    resources: {
      folded: true,
      open: false,
      foldEmbed: false,
      hostCount: 4,
      warnHtml: "",
      card: null,
    },
    jobs: {
      total: 10,
      open: false,
      inner: null,
    },
    footText: "Auto refresh 60s",
    ...overrides,
  };
}

const RAW_KEY_RE = /\b(?:common|auth|member|disk|colab|onboard)\.[a-z0-9_]+\b/;

describe("ProjectPage", () => {
  it("renders standalone shell, escalations, KPIs, timeline slots, groups and compact running card", async () => {
    const langRef: { cur: Language } = { cur: "zh-CN" };
    const bridge = makeBridge(langRef);
    const w = mount(ProjectPage, {
      props: { lang: "zh-CN", context: sampleContext(), bridge },
    });
    const html = w.html();
    expect(html).not.toMatch(RAW_KEY_RE);
    expect(html).not.toContain("::");
    expect(html).toContain("Demo Alpha");
    expect(html).toContain("Need approval");
    expect(w.find('[data-kpi="jobs"]').attributes("aria-expanded")).toBe("true");
    expect(w.find("#tlbox").attributes("data-own")).toBeDefined();
    expect(w.find('[data-gid="g1"]').classes()).toContain("on");
    expect(w.findAll(".gsq")).toHaveLength(1);
    expect(w.findAll("details.gdone .grow")).toHaveLength(0);
    expect(w.find('[data-rv="compact"]').classes()).toContain("on");
    expect(bridge.onFlush).toHaveBeenCalledTimes(1);

    langRef.cur = "en";
    await w.setProps({
      lang: "en",
      context: sampleContext({
        groups: { ...sampleContext().groups!, doneOpen: true },
        running: { ...sampleContext().running!, compact: false, fullHtml: '<div class="job">full-item</div>' },
      }),
    });
    await nextTick();
    expect(w.findAll("details.gdone .grow")).toHaveLength(1);
    expect(w.html()).toContain("full-item");
    expect(w.html()).toContain("Job details (10)");
    expect(w.html()).not.toMatch(RAW_KEY_RE);
  });

  it("renders loading, error and empty states cleanly", () => {
    const langRef: { cur: Language } = { cur: "en" };
    const bridge = makeBridge(langRef);
    const loading = mount(ProjectPage, {
      props: {
        lang: "en",
        context: sampleContext({ mode: "loading", switchTitle: "proj-x", switchMsg: "" }),
        bridge,
      },
    });
    expect(loading.text()).toContain("proj-x");
    expect(loading.text()).toContain("Loading project");

    const err = mount(ProjectPage, {
      props: {
        lang: "en",
        context: sampleContext({ mode: "error", switchErr: "HTTP 502" }),
        bridge,
      },
    });
    expect(err.find("[data-switch-retry]").exists()).toBe(true);
    expect(err.text()).toContain("HTTP 502");

    const empty = mount(ProjectPage, {
      props: { lang: "en", context: sampleContext({ mode: "empty" }), bridge },
    });
    expect(empty.text()).toBe("No data");
  });

  it("escapes user text and notifies details toggles without feedback loops", async () => {
    const langRef: { cur: Language } = { cur: "en" };
    const bridge = makeBridge(langRef);
    const xss = '<script>alert(1)</script>';
    const ctx = sampleContext({
      topline: {
        ...sampleContext().topline!,
        title: xss,
        escalations: {
          ...sampleContext().topline!.escalations,
          items: [{ ...sampleContext().topline!.escalations.items[0]!, summary: xss, ask: xss }],
        },
      },
      jobs: { total: 10, open: false, inner: null },
      resources: { folded: true, open: false, foldEmbed: true, hostCount: 0, warnHtml: "", card: null },
    });
    const w = mount(ProjectPage, { props: { lang: "en", context: ctx, bridge } });
    expect(w.find("script").exists()).toBe(false);
    expect(w.find("h1").element.innerHTML).toBe("&lt;script&gt;alert(1)&lt;/script&gt;");
    expect(w.find(".esc-summary").element.innerHTML).toBe("&lt;script&gt;alert(1)&lt;/script&gt;");

    const jobsEl = w.find("details.jobs").element as HTMLDetailsElement;
    jobsEl.open = true;
    await w.find("details.jobs").trigger("toggle");
    expect(bridge.onToggleDetails).toHaveBeenCalledWith("jobs", true);

    const resEl = w.find("details.res").element as HTMLDetailsElement;
    resEl.open = true;
    await w.find("details.res").trigger("toggle");
    expect(bridge.onToggleDetails).toHaveBeenCalledWith("res", true);

    const gdoneEl = w.find("details.gdone").element as HTMLDetailsElement;
    gdoneEl.open = true;
    await w.find("details.gdone").trigger("toggle");
    expect(bridge.onToggleDetails).toHaveBeenCalledWith("gdone", true);

    const rgrpEl = w.find("details.rgrp").element as HTMLDetailsElement;
    rgrpEl.open = false;
    await w.find("details.rgrp").trigger("toggle");
    expect(bridge.onToggleDetails).toHaveBeenCalledWith("rgrp", false, "g1");
  });

  it("renders native resources card and lite job table with shared FilterMenu", async () => {
    const langRef: { cur: Language } = { cur: "en" };
    const bridge = makeBridge(langRef);
    const xss = '<script>bad()</script>';
    const laneOpts = [
      { value: "", label: "All 6 lanes", dot: "", search: "" },
      ...[1, 2, 3, 4, 5, 6].map((i) => ({ value: `l${i}`, label: `lane-${i}`, dot: "", search: `lane-${i}` })),
    ];
    const ctx = sampleContext({
      resources: {
        folded: false,
        open: true,
        foldEmbed: false,
        hostCount: 1,
        warnHtml: "",
        card: {
          hrs: 24,
          helpHtml: "",
          bannerKind: "err",
          bannerErr: "timeout",
          hosts: [
            {
              key: "srv-a",
              pool: "p1",
              returned: false,
              headHtml: "srv-a",
              retNote: "",
              chipsHtml: '<span class="chip">ok</span>',
              tiles: [
                {
                  labelHtml: "CPU",
                  valHtml: "95%",
                  chartHtml: '<svg class="ch"></svg>',
                  tip: "cpu-tip",
                },
              ],
            },
          ],
        },
      },
      jobs: {
        total: 12,
        open: true,
        inner: {
          isLite: true,
          statuses: [
            { key: "active", label: "Active", active: true },
            { key: "all", label: "All", active: false },
          ],
          q: "alpha",
          laneValue: "",
          laneUseMenu: true,
          laneOptions: laneOpts,
          groupValue: "",
          groupUseMenu: false,
          groupOptions: [{ value: "", label: "All", dot: "", search: "" }],
          net: {
            focusNote: "",
            err: "",
            loading: false,
            loaded: true,
            emptyText: "Empty",
            showZeroPrev: false,
            rows: [
              {
                domId: "job-l1-j1",
                idx: 0,
                lane: "l1",
                id: xss,
                running: true,
                hl: true,
                color: "#378ADD",
                gpuBadge: "0,1",
                ltBtnHtml: "",
                laneSub: "srv-a",
                vramHtml: "",
                drHtml: "",
                blkHtml: "",
                artText: "out/j1",
                artTip: "out/j1",
                statusBadgeHtml: '<span class="badge b-ok">run</span>',
                migBadgeHtml: "",
                prog: "2/5",
                execTxt: "",
                execPool: false,
                estHtml: "10m",
                usedText: "4m",
                startText: "10:00",
                endText: "10:10",
                outCls: "mut",
                outTxt: xss,
                outTip: xss,
              },
            ],
            rangeText: "1-1 / 12",
            pageText: "1 / 1",
            canPrev: false,
            canNext: true,
          },
          legacyBodyHtml: "",
        },
      },
    });
    const w = mount(ProjectPage, { props: { lang: "en", context: ctx, bridge } });
    expect(w.find("script").exists()).toBe(false);
    expect(w.find("#res-sec").exists()).toBe(true);
    expect(w.find('[data-rw="24"]').classes()).toContain("on");
    expect(w.find("[data-res-retry]").exists()).toBe(true);
    expect(w.find("#jdet-body tr.run.hl").exists()).toBe(true);
    expect(w.find('[data-jpage="next"]').attributes("disabled")).toBeUndefined();
    expect(w.find('[data-jpage="prev"]').attributes("disabled")).toBeDefined();
    expect(w.find("tr.run").text()).toContain(xss);
    expect(w.html()).not.toMatch(RAW_KEY_RE);

    await w.find('[data-fmenu="jlane"]').trigger("click");
    expect(bridge.onMenuState).toHaveBeenLastCalledWith("jlane");
    await w.find('[data-fmopt="jlane"][data-fmval="l2"]').trigger("click");
    expect(bridge.onJobFilter).toHaveBeenCalledWith("lane", "l2");
    expect(bridge.onMenuState).toHaveBeenLastCalledWith(null);

    await w.find('[data-fmenu="jlane"]').trigger("click");
    expect(bridge.onMenuState).toHaveBeenLastCalledWith("jlane");
    w.unmount();
    expect(bridge.onMenuState).toHaveBeenLastCalledWith(null);
  });
});
