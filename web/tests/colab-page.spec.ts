import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import type {
  ColabHostBridge,
  ColabHostContext,
  ColabPoolCardModel,
  ColabSwitcherModel,
} from "../src/bridge/types";
import ColabPage from "../src/pages/colab/ColabPage.vue";
import ColabPoolCard from "../src/pages/colab/ColabPoolCard.vue";
import ColabSwitcher from "../src/pages/colab/ColabSwitcher.vue";

const DICT: Readonly<Record<string, string>> = {
  "common.copy_id_aria": "Copy ID {id}",
  "common.copy_id_tip": "Click to copy ID",
  "colab.actions_missing": "This snapshot is read-only.",
  "colab.pc_leg_run": "Running {n}",
  "colab.pc_leg_warm": "Warm {n}",
  "colab.pc_leg_sub": "Requesting {n}",
  "colab.pc_leg_ext": "External {n}",
  "colab.pc_leg_cap": "Cap {cap}",
};

function fmt(tpl: string, params?: Readonly<Record<string, unknown>>): string {
  if (!params) return tpl;
  return tpl.replace(/\{(\w+)\}/g, (_, k: string) => String(params[k] ?? ""));
}

function makeBridge(overrides: Partial<ColabHostBridge> = {}): ColabHostBridge {
  return {
    t: (key, params) => {
      const tpl = DICT[key];
      return tpl ? fmt(tpl, params) : `__MISSING__:${key}`;
    },
    lang: () => "en",
    nav: vi.fn(),
    syncTopHeight: vi.fn(),
    fitPops: vi.fn(),
    hideTip: vi.fn(),
    onFlush: vi.fn(),
    syncColabSwitcherScroll: vi.fn(),
    ...overrides,
  };
}

function assertCleanText(text: string): void {
  expect(text).not.toContain("__MISSING__:");
  expect(text).not.toMatch(/::|\uFF1A\uFF1A/);
  expect(text).not.toMatch(/\b(?:colab|common|admin|member|disk)\.[a-z0-9_]+\b/);
}

function makeCard(overrides: Partial<ColabPoolCardModel> = {}): ColabPoolCardModel {
  return {
    poolId: "colab:alice",
    label: "Alice Pool",
    helpHtml: '<button type="button" class="htip">?</button>',
    topKeyTag: {
      text: "Solo pool",
      cls: "badge b-mute tag-sm",
      ro: false,
      driveBadgePid: "",
      tip: "",
    },
    topActsHtml: '<button type="button" class="btn mini-btn">Settings</button>',
    subParts: [
      { key: "cap", kind: "span", cls: "colab-cap-hint", text: "Cap 2", capPid: "colab:alice", tip: "Limit 2" },
      { key: "stale", kind: "code-tpl", before: "Balance stale - run ", code: "labmon colab sync", after: " to refresh" },
    ],
    slimBar: {
      segs: [
        { key: "run", w: 50, bg: "var(--accent)", tip: "Running: 1" },
        { key: "warm", w: 25, bg: "var(--ok)", op: 0.65, tip: "Warm: 1" },
      ],
      runSlots: 1,
      warmIdleSlots: 1,
      grabSub: 0,
      extCnt: 0,
      effCap: 2,
    },
    manualBannerHtml: "",
    showActionsMissing: false,
    obsRoNote: "",
    supplyBannerHtml: "",
    upgradeBannerHtml: "",
    driveStripHtml: "",
    cliHintHtml: "",
    grabPanelHtml: "",
    checklistHtml: "",
    leftBodyHtml: '<div class="colab-mem">Members</div>',
    rightHistHtml: '<div class="colab-hist">History</div>',
    bottomHtml: '<div class="colab-racks">Racks</div>',
    ...overrides,
  };
}

function makeSwitcher(activeId = "colab:alice"): ColabSwitcherModel {
  return {
    ariaLabel: "Switch Colab pool",
    headCountText: "2 Colab pools",
    headHelpHtml: "",
    headParts: [
      { key: "active", before: "Active ", bold: "1/4", after: "" },
      { key: "q", before: "Queued ", bold: "2", after: "" },
      { key: "bal", before: "Total ", bold: "88.5", after: " CU" },
    ],
    items: [
      {
        id: "colab:alice",
        label: "Alice Pool",
        href: "#/colab/mine/colab%3Aalice",
        dot: "ok",
        meta: "1 active · 50 CU",
        tip: "Alice summary",
        active: activeId === "colab:alice",
      },
      {
        id: "colab:bob",
        label: "Bob Pool",
        href: "#/colab/mine/colab%3Abob",
        dot: "warn",
        meta: "Offline",
        tip: "Bob summary",
        active: activeId === "colab:bob",
      },
    ],
  };
}

describe("ColabSwitcher", () => {
  it("renders structured bold head counts and delegates click to global nav", () => {
    const wrapper = mount(ColabSwitcher, {
      props: { model: makeSwitcher() },
    });
    const html = wrapper.html();
    expect(html).not.toContain("&lt;b");
    expect(wrapper.findAll(".ent-sw-head b").map((n) => n.text())).toEqual(["2 Colab pools", "1/4", "2", "88.5"]);
    assertCleanText(wrapper.text());
    const items = wrapper.findAll("a.ent-sw-item");
    expect(items).toHaveLength(2);
    expect(items[0]?.attributes("aria-current")).toBe("page");
    expect(items[1]?.attributes("aria-current")).toBeUndefined();
    expect(items[1]?.attributes("href")).toBe("#/colab/mine/colab%3Abob");
    expect(items[1]?.attributes("data-ent-sw")).toBe("1");
    const ev = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    items[1]?.element.dispatchEvent(ev);
    expect(ev.defaultPrevented).toBe(false);
  });

  it("hides switcher when fewer than two pools exist", () => {
    const model = { ...makeSwitcher(), items: makeSwitcher().items.slice(0, 1) };
    const wrapper = mount(ColabSwitcher, { props: { model } });
    expect(wrapper.find(".ent-sw-bar").exists()).toBe(false);
  });
});

describe("ColabPoolCard", () => {
  it("renders structured code template, slim bar, copy button and escapes XSS text", () => {
    const card = makeCard({
      label: "<img src=x onerror=1>",
      subParts: [
        { key: "stale", kind: "code-tpl", before: "Run ", code: "labmon colab sync", after: " now" },
        { key: "xss", kind: "text", text: "<script>alert(1)</script>" },
      ],
    });
    const wrapper = mount(ColabPoolCard, {
      props: { lang: "en", card, bridge: makeBridge() },
    });
    const html = wrapper.html();
    expect(html).not.toContain("<img src=x");
    expect(html).not.toContain("<script>alert");
    expect(html).not.toContain("&lt;code");
    expect(wrapper.find(".pool-top-sub code").text()).toBe("labmon colab sync");
    expect(wrapper.find("button.copy-id.sm").attributes("data-copy")).toBe("colab:alice");
    expect(wrapper.find(".pool-slim-bar .bar-fill").attributes("style")).toContain("width: 75%");
    expect(wrapper.findAll(".colab-slim-leg > span.is-zero")).toHaveLength(2);
    assertCleanText(wrapper.text());
  });

  it("shows read-only banner when actions are missing and observer note without supply banner", () => {
    const card = makeCard({
      topKeyTag: { text: "Read-only", cls: "badge b-mute tag-sm", ro: true, driveBadgePid: "", tip: "" },
      showActionsMissing: true,
      obsRoNote: "Observer read-only notice",
      supplyBannerHtml: '<div class="should-hide">Supply</div>',
    });
    const wrapper = mount(ColabPoolCard, {
      props: { lang: "en", card, bridge: makeBridge() },
    });
    expect(wrapper.find('[data-colab-ro="1"]').text()).toBe("Read-only");
    expect(wrapper.find('[data-colab-ro-note="1"]').text()).toBe("Observer read-only notice");
    expect(wrapper.find(".should-hide").exists()).toBe(false);
    expect(wrapper.text()).toContain("This snapshot is read-only.");
    assertCleanText(wrapper.text());
  });
});

describe("ColabPage", () => {
  it("renders empty guide state and hides pool card", () => {
    const context: ColabHostContext = {
      tab: "mine",
      activePoolId: "",
      msgText: "Status saved",
      invHtml: '<div class="inv-slot">Inv</div>',
      oauthAdminHtml: "",
      emptyHtml: '<div class="empty-guide">Guide</div>',
      pushBannerHtml: "",
      switcher: null,
      card: null,
      sharedGhostHtml: "",
    };
    const bridge = makeBridge();
    const wrapper = mount(ColabPage, { props: { lang: "en", context, bridge } });
    expect(wrapper.find(".rn-state").text()).toBe("Status saved");
    expect(wrapper.find(".inv-slot").exists()).toBe(true);
    expect(wrapper.find(".empty-guide").exists()).toBe(true);
    expect(wrapper.find(".colab-pool-card").exists()).toBe(false);
    expect(bridge.syncTopHeight).toHaveBeenCalled();
    assertCleanText(wrapper.text());
  });

  it("renders switcher, card, push banner and shared ghost card", () => {
    const context: ColabHostContext = {
      tab: "shared",
      activePoolId: "colab:alice",
      msgText: "",
      invHtml: "",
      oauthAdminHtml: "",
      emptyHtml: "",
      pushBannerHtml: '<div class="push-rec">Push</div>',
      switcher: makeSwitcher("colab:alice"),
      card: makeCard(),
      sharedGhostHtml: '<div class="ghost-card">Invite more</div>',
    };
    const bridge = makeBridge();
    const wrapper = mount(ColabPage, { props: { lang: "en", context, bridge } });
    expect(wrapper.find(".push-rec").exists()).toBe(true);
    expect(wrapper.find(".ent-sw-bar").exists()).toBe(true);
    expect(wrapper.find(".colab-pool-card").exists()).toBe(true);
    expect(wrapper.find(".ghost-card").exists()).toBe(true);
    expect(bridge.syncColabSwitcherScroll).toHaveBeenCalled();
    assertCleanText(wrapper.text());
  });
});
