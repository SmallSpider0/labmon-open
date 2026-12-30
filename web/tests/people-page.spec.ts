import { readFileSync } from "node:fs";
import path from "node:path";
import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import type { Language } from "../../labmon/types/api.generated";
import type { PeopleCardItem, PeopleHostBridge, PeopleHostContext } from "../src/bridge/types";
import "../src/entries/v2-people";
import PeoplePage from "../src/pages/people/PeoplePage.vue";

const REPO_ROOT = path.resolve(__dirname, "../..");
const HAN = /[\u4e00-\u9fff]/;

const DICTS: Record<Language, Record<string, Record<string, string>>> = {
  "zh-CN": {
    common: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/zh-CN/common.json"), "utf8")) as Record<string, string>,
    admin: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/zh-CN/admin.json"), "utf8")) as Record<string, string>,
    disk: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/zh-CN/disk.json"), "utf8")) as Record<string, string>,
  },
  en: {
    common: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/en/common.json"), "utf8")) as Record<string, string>,
    admin: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/en/admin.json"), "utf8")) as Record<string, string>,
    disk: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/en/disk.json"), "utf8")) as Record<string, string>,
  },
};

function makeT(lang: Language) {
  return (key: string, params?: Readonly<Record<string, unknown>>) => {
    const dot = key.indexOf(".");
    const dom = dot > 0 ? key.slice(0, dot) : "common";
    const sub = dot > 0 ? key.slice(dot + 1) : key;
    let text = DICTS[lang][dom]?.[sub] ?? key;
    if (params) {
      for (const [k, v] of Object.entries(params)) text = text.replaceAll(`{${k}}`, String(v));
    }
    return text;
  };
}

function makeBridge(lang: Language = "zh-CN"): PeopleHostBridge {
  return {
    t: makeT(lang),
    lang: () => lang,
    nav: vi.fn(),
    iconSvg: (name) => `<svg data-ico="${name}"></svg>`,
    syncTopHeight: vi.fn(),
  };
}

function makeCard(overrides: Partial<PeopleCardItem> = {}): PeopleCardItem {
  return {
    name: "ME",
    href: "#/people/ME",
    selected: false,
    isMe: false,
    avatarHtml: '<span class="fav" style="--pc:#378ADD">ME</span>',
    nameTip: "ME",
    accountHtml: '<div class="acct"><span class="pk">Account</span></div>',
    slots: [],
    usage: null,
    disk: null,
    ...overrides,
  };
}

function makeContext(overrides: Partial<PeopleHostContext> = {}): PeopleHostContext {
  return {
    live: true,
    isAdmin: true,
    canOps: true,
    hasFleet: true,
    fleetError: false,
    alertsHtml: "",
    opStripHtml: "",
    panelHtml: "",
    ferr: "",
    defaultImage: "registry.example.com/lab/torch:cu124",
    defaultRunCmd: "bash start.sh",
    defaultPopHtml: '<button class="btn mini-btn" data-fop="pdef">Edit default</button>',
    feedbackHtml: "",
    missingNames: [],
    listSep: ", ",
    usageHelpHtml: '<button data-help="usage_scopes">?</button>',
    cards: [
      makeCard({
        name: "ME",
        isMe: true,
        slots: [
          { id: "srv-a", href: "#/hosts/scm/srv/srv-a", dot: "var(--ok)", caption: "srv-a · Self", tip: "srv-a", borrowed: false },
          { id: "srv-b", href: "#/hosts/scm/srv/srv-b", dot: "var(--accent)", caption: "Borrow OWNER · 15105", tip: "borrow", borrowed: true },
        ],
        usage: {
          tip: "job 88%",
          caption: "Job 88%",
          barHtml: '<div class="bar thin" style="flex:1"><span class="bar-fill" style="width:88%"><i style="flex:88 1 0;background:var(--ok)" data-tip="job"></i></span></div>',
        },
        disk: {
          tip: "dir-a",
          total: "42.0 GiB",
          over: false,
          heatHtml: '<span class="heat-t hi">Surge</span>',
        },
      }),
      makeCard({
        name: "PERSON3",
        href: "#/people/PERSON3",
        avatarHtml: '<span class="fav">P3</span>',
        nameTip: "PERSON3",
      }),
    ],
    gone: [{ name: "GONE", href: "#/people/GONE", tip: "gone 12h" }],
    ...overrides,
  };
}

describe("PeoplePage Vue 3 岛", () => {
  it("注册 window.__LABMON_V2__.mountPeople", () => {
    expect(typeof window.__LABMON_V2__?.mountPeople).toBe("function");
  });

  it("[ledger:overview:8a7a0e22d5] 人员卡按当前管理员显示我（#70）", async () => {
    const bridge = makeBridge("zh-CN");
    const w = mount(PeoplePage, { props: { lang: "zh-CN", context: makeContext(), bridge } });
    expect(w.html()).toContain('>ME</b><span class="chip">我</span>');
    expect(w.html()).not.toContain('>PERSON3</b><span class="chip">我</span>');

    await w.setProps({
      context: makeContext({
        cards: [
          makeCard({ name: "ME", isMe: false }),
          makeCard({ name: "PERSON3", href: "#/people/PERSON3", isMe: true }),
        ],
      }),
    });
    expect(w.html()).toContain('>PERSON3</b><span class="chip">我</span>');
    expect(w.html()).not.toContain('>ME</b><span class="chip">我</span>');
    w.unmount();
  });

  it("非管理员与离线单文件安全降级，无车队/故障态正常展示", () => {
    const bridge = makeBridge("zh-CN");
    const wOff = mount(PeoplePage, { props: { lang: "zh-CN", context: makeContext({ live: false }), bridge } });
    expect(wOff.text()).toContain("labmon serve");
    expect(wOff.find(".people-grid").exists()).toBe(false);
    wOff.unmount();

    const wUser = mount(PeoplePage, { props: { lang: "zh-CN", context: makeContext({ isAdmin: false }), bridge } });
    expect(wUser.text()).toContain(makeT("zh-CN")("admin.people_admin_only"));
    expect(wUser.find(".people-grid").exists()).toBe(false);
    wUser.unmount();

    const wNoFleet = mount(PeoplePage, { props: { lang: "zh-CN", context: makeContext({ hasFleet: false }), bridge } });
    expect(wNoFleet.text()).toContain(makeT("zh-CN")("admin.people_no_fleet"));
    expect(wNoFleet.find(".pdef").exists()).toBe(false);
    wNoFleet.unmount();

    const wErr = mount(PeoplePage, { props: { lang: "zh-CN", context: makeContext({ fleetError: true, alertsHtml: '<div class="alerts">ERR</div>' }), bridge } });
    expect(wErr.text()).toContain("ERR");
    expect(wErr.find(".pdef").exists()).toBe(false);
    expect(wErr.find('[data-fop="padd"]').exists()).toBe(false);
    wErr.unmount();
  });

  it("默认设置条、槽位计数、用量条、盘摘要、添加入口、离组列表与恶意名称转义", () => {
    const evil = '<script>alert(1)</script><i id=x>';
    const w = mount(PeoplePage, {
      props: {
        lang: "zh-CN",
        context: makeContext({
          cards: [
            ...makeContext().cards,
            makeCard({ name: evil, href: "#/people/evil", disk: { tip: evil, total: "1.0 GiB", over: true, heatHtml: "" } }),
          ],
          gone: [{ name: evil, href: "#/people/gone-evil", tip: evil }],
        }),
        bridge: makeBridge("zh-CN"),
      },
    });
    expect(w.find(".pdef b").text()).toBe("cu124");
    expect(w.find(".pdef code").text()).toBe("bash start.sh");
    expect(w.text()).toContain("+1 台");
    expect(w.text()).toContain("Job 88%");
    expect(w.find(".usage-track .bar-fill").attributes("style")).toContain("width:88%");
    expect(w.text()).toContain("Surge");
    expect(w.text()).toContain("42.0 GiB");
    expect(w.find('[data-fop="padd"]').exists()).toBe(true);
    expect(w.find(".pmore").exists()).toBe(true);
    expect(w.element.querySelectorAll("script").length).toBe(0);
    expect(w.element.querySelectorAll("#x").length).toBe(0);
    expect(w.find('.people-card[data-drw="#/people/evil"] b').element.innerHTML).toContain("&lt;script&gt;alert(1)&lt;/script&gt;&lt;i id=x&gt;");
    expect(w.html()).not.toMatch(/\b(NaN|undefined|Infinity)\b/);
    w.unmount();
  });

  it("英文界面零汉字残留", () => {
    const w = mount(PeoplePage, {
      props: {
        lang: "en",
        context: makeContext({
          cards: [makeCard({ name: "ALICE", isMe: true, disk: { tip: "data/", total: "10 GiB", over: true, heatHtml: "" } })],
          gone: [{ name: "BOB", href: "#/people/BOB", tip: "10h" }],
        }),
        bridge: makeBridge("en"),
      },
    });
    expect(w.text()).not.toMatch(HAN);
    w.unmount();
  });

  it("更新 defaultPopHtml 插入输入框后回调 bridge.onFlush 以恢复自动聚焦与定位", async () => {
    const onFlush = vi.fn();
    const bridge: PeopleHostBridge = { ...makeBridge("zh-CN"), onFlush };
    const w = mount(PeoplePage, {
      attachTo: document.body,
      props: { lang: "zh-CN", context: makeContext({ defaultPopHtml: '<button data-fop="pdef">Edit</button>' }), bridge },
    });
    onFlush.mockClear();
    await w.setProps({
      context: makeContext({ defaultPopHtml: '<div class="pop"><input id="fpimg" value=""></div>' }),
    });
    expect(onFlush).toHaveBeenCalled();
    expect(w.element.querySelector("#fpimg")).toBeTruthy();
    w.unmount();
  });
});
