import { readFileSync } from "node:fs";
import path from "node:path";
import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import type { Language } from "../../labmon/types/api.generated";
import type { DiskHostBridge, DiskHostContext, DiskWideRowItem } from "../src/bridge/types";
import "../src/entries/v2-disk";
import DiskPage from "../src/pages/disk/DiskPage.vue";

const REPO_ROOT = path.resolve(__dirname, "../..");
const HAN = /[\u4e00-\u9fff]/;

const DICTS: Record<Language, Record<string, Record<string, string>>> = {
  "zh-CN": {
    common: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/zh-CN/common.json"), "utf8")) as Record<string, string>,
    disk: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/zh-CN/disk.json"), "utf8")) as Record<string, string>,
  },
  en: {
    common: JSON.parse(readFileSync(path.join(REPO_ROOT, "labmon/locales/en/common.json"), "utf8")) as Record<string, string>,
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

function makeBridge(lang: Language = "zh-CN"): DiskHostBridge {
  return {
    t: makeT(lang),
    lang: () => lang,
    nav: vi.fn(),
    selectDomain: vi.fn(),
    setSort: vi.fn(),
    syncTopHeight: vi.fn(),
    fitPops: vi.fn(),
    hideTip: vi.fn(),
    iconSvg: (name) => `<svg data-ico="${name}"></svg>`,
  };
}

function makeRow(overrides: Partial<DiskWideRowItem> = {}): DiskWideRowItem {
  return {
    key: "OWNER",
    name: "OWNER",
    label: "OWNER",
    href: "#/disk-drw/%40shared/OWNER",
    dot: "var(--accent)",
    isPublic: false,
    isPerson: true,
    pending: 0,
    pendingText: "",
    pendingTip: "",
    scannedText: "5m ago",
    heatLv: "hi",
    heatTagHtml: '<span class="heat-t hi">⇈SURGE</span>',
    highlightKey: "owner:OWNER",
    pubTip: "",
    pubDirsAll: "",
    pubDirsSub: "",
    over: false,
    overTip: "",
    usedBytes: 100,
    usedText: "100.0",
    usedBarHtml: '<div class="bar thin" style="flex:1"><span class="bar-fill" style="width:100%"><i style="flex:100 1 0;background:var(--accent)"></i></span></div>',
    d24Text: "+6.5",
    d24HeatHtml: '<span class="heat-n hi">+6.5</span>',
    d7Text: "+12.0",
    d7HeatHtml: "",
    sparkHtml: '<svg class="spark"></svg>',
    coldText: "20.0",
    filesText: "123",
    modifiedText: "1h ago",
    notScanned: false,
    ...overrides,
  };
}

function makeContext(overrides: Partial<DiskHostContext> = {}): DiskHostContext {
  return {
    live: true,
    activeTab: "all",
    tabs: [
      { key: "all", label: "Shared", href: "#/disk", active: true, badgeText: "", badgeBad: false },
      { key: "drive", label: "Google Drive", href: "#/disk/drive", active: false, badgeText: "2", badgeBad: true },
    ],
    hasDisk: true,
    isAdmin: true,
    domains: [
      { id: "@shared", label: "Default" },
      { id: "bay", label: "Bay" },
      { id: "local:gpu-ext", label: "Local" },
    ],
    activeDomainId: "@shared",
    activeDomainLabel: "Default",
    overviewHtml: '<section class="card stg-ov-strip">OV</section>',
    publicHtml: '<section class="card stg-pub-card" data-stg-pub="1">PUB</section>',
    workspaceMode: "table",
    workspaceBodyHtml: "",
    workspaceZoomHtml: "",
    workspaceErrHtml: "",
    workspaceTitle: "Workspace",
    workspaceHelpHtml: "",
    workspaceCtrlHtml: '<div class="seg"></div>',
    workspaceDepth: 2,
    workspaceColorMode: "owner",
    wideTable: {
      sortCol: "d24",
      sortDir: -1,
      highlightedKey: "",
      rows: [
        makeRow(),
        makeRow({
          key: "PUB",
          name: "PUB",
          label: "Public",
          isPublic: true,
          isPerson: false,
          heatLv: "",
          heatTagHtml: "",
          highlightKey: "",
          dot: "var(--pub)",
          pubTip: "public tip",
          pubDirsAll: "datasets/, envs/",
          pubDirsSub: "datasets/...",
          d24HeatHtml: "",
        }),
        makeRow({
          key: "stray_dir",
          name: "stray_dir",
          label: "stray_dir",
          isPerson: false,
          notScanned: true,
          pending: 3,
          pendingText: "pending 3",
          heatLv: "",
          heatTagHtml: "",
        }),
      ],
    },
    driveHtml: "",
    ...overrides,
  };
}

describe("DiskPage Vue 3 岛", () => {
  it("注册 window.__LABMON_V2__.mountDisk", () => {
    expect(typeof window.__LABMON_V2__?.mountDisk).toBe("function");
  });

  it("顶栏 Teleport 双选项卡、<=5 存储域分段切换、零原生 select", async () => {
    document.body.innerHTML = '<nav id="v2-disk-tabs" class="ftabs" data-own></nav>';
    const bridge = makeBridge("zh-CN");
    const w = mount(DiskPage, {
      attachTo: document.body,
      props: { lang: "zh-CN", context: makeContext(), bridge },
    });
    await nextTick();
    const tabsEl = document.getElementById("v2-disk-tabs")!;
    expect(tabsEl.querySelectorAll(".ftab").length).toBe(2);
    expect(tabsEl.querySelector(".ct.bad")?.textContent).toBe("2");
    expect(w.html()).not.toMatch(/<select\b/i);
    expect(w.find('[data-stg-domain="@shared"]').exists()).toBe(true);
    expect(w.find('[data-stg-domain="bay"]').exists()).toBe(true);
    await w.find('[data-stg-domain="local:gpu-ext"]').trigger("click");
    expect(bridge.selectDomain).toHaveBeenCalledWith("local:gpu-ext");
    w.unmount();
  });

  it(">5 存储域切换为共享 FilterMenu（无原生 select）", async () => {
    const bridge = makeBridge("zh-CN");
    const domains = Array.from({ length: 6 }, (_, i) => ({ id: `dom-${i}`, label: `Domain ${i}` }));
    const w = mount(DiskPage, {
      props: {
        lang: "zh-CN",
        context: makeContext({ domains, activeDomainId: "dom-0", activeDomainLabel: "Domain 0" }),
        bridge,
      },
    });
    expect(w.html()).not.toMatch(/<select\b/i);
    const trigger = w.find('[data-fmenu="stg:domain"]');
    expect(trigger.exists()).toBe(true);
    await trigger.trigger("click");
    await w.find('[data-fmopt="stg:domain"][data-fmval="dom-4"]').trigger("click");
    expect(bridge.selectDomain).toHaveBeenCalledWith("dom-4");
    w.unmount();
  });

  it("宽表排序、aria-sort、暴涨热力标记、公共资源徽标、待扫描行与 XSS 转义", async () => {
    const evil = '<script>alert(1)</script><i id=x>';
    const bridge = makeBridge("zh-CN");
    const ctx = makeContext();
    const w = mount(DiskPage, {
      props: {
        lang: "zh-CN",
        context: {
          ...ctx,
          wideTable: {
            ...ctx.wideTable!,
            rows: [...ctx.wideTable!.rows, makeRow({ key: "evil", label: evil, pubDirsSub: evil })],
          },
        },
        bridge,
      },
    });
    expect(w.find("table.dkp").exists()).toBe(true);
    expect(w.find("table.dkp .bar-fill").attributes("style")).toContain("width:100%");
    expect(w.find('th.dk-sort.on[aria-sort="descending"] button[data-dksort="d24"]').exists()).toBe(true);
    expect(w.find("tr.heat-hi").exists()).toBe(true);
    expect(w.html()).toContain("⇈SURGE");
    expect(w.html()).toContain('<span class="heat-n hi">+6.5</span>');
    expect(w.find("span.badge.b-pub").exists()).toBe(true);
    expect(w.text()).toContain("pending 3");
    expect(w.element.querySelectorAll("script").length).toBe(0);
    expect(w.element.querySelectorAll("#x").length).toBe(0);
    expect(w.find("table.dkp").text()).toContain(evil);
    expect(w.html()).not.toMatch(/\b(NaN|undefined|Infinity)\b/);

    await w.find('button[data-dksort="cold"]').trigger("click");
    expect(bridge.setSort).toHaveBeenCalledWith("cold");
    w.unmount();
  });

  it("Drive 选项卡直出宿主共享卡片且英文界面零汉字残留", () => {
    const bridge = makeBridge("en");
    const w = mount(DiskPage, {
      props: {
        lang: "en",
        context: makeContext({
          activeTab: "drive",
          tabs: [{ key: "drive", label: "Google Drive", href: "#/disk/drive", active: true, badgeText: "", badgeBad: false }],
          driveHtml: '<section class="drive-owner-card">Drive Owner</section>',
        }),
        bridge,
      },
    });
    expect(w.text()).toContain("Drive Owner");
    expect(w.text()).not.toMatch(HAN);
    w.unmount();

    const wWide = mount(DiskPage, {
      props: { lang: "en", context: makeContext(), bridge },
    });
    expect(wWide.text()).not.toMatch(HAN);
    wWide.unmount();
  });

  it("更新公共资源分区时复用 bridge.morphHtml 保留 #stg-pub-q 输入节点与焦点", async () => {
    const morphSpy = vi.fn((el: HTMLElement, html: string) => {
      const m = /value="([^"]*)"/.exec(html);
      const inp = el.querySelector<HTMLInputElement>("#stg-pub-q");
      if (inp && m) inp.value = m[1] ?? "";
    });
    const bridge: DiskHostBridge = { ...makeBridge("zh-CN"), morphHtml: morphSpy };
    const w = mount(DiskPage, {
      attachTo: document.body,
      props: {
        lang: "zh-CN",
        context: makeContext({
          publicHtml: '<section class="card"><input id="stg-pub-q" value="a"></section>',
        }),
        bridge,
      },
    });
    const inpBefore = w.element.querySelector("#stg-pub-q") as HTMLInputElement | null;
    expect(inpBefore).toBeTruthy();
    await w.setProps({
      context: makeContext({
        publicHtml: '<section class="card"><input id="stg-pub-q" value="ab"></section>',
      }),
    });
    await nextTick();
    expect(morphSpy).toHaveBeenCalledTimes(1);
    expect(w.element.querySelector("#stg-pub-q")).toBe(inpBefore);
    expect(inpBefore?.value).toBe("ab");
    w.unmount();
  });

  it("从平台存储页切到 #/disk/drive/<pool_id> 时等待 Vue 更新完成后再定位并高亮目标卡", async () => {
    const scrollSpy = vi.fn();
    const origScroll = (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    const origRaf = globalThis.requestAnimationFrame;
    const origCaf = globalThis.cancelAnimationFrame;
    const rafQueue: FrameRequestCallback[] = [];
    (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView = scrollSpy;
    globalThis.requestAnimationFrame = (cb) => { rafQueue.push(cb); return rafQueue.length; };
    globalThis.cancelAnimationFrame = () => {};
    try {
      const w = mount(DiskPage, {
        attachTo: document.body,
        props: { lang: "zh-CN", context: makeContext({ activeTab: "all" }), bridge: makeBridge("zh-CN") },
      });
      await w.setProps({
        context: makeContext({
          activeTab: "drive",
          driveHtml: '<section data-drive-pool="colab:boss">Boss Pool</section>',
          focusDrivePool: "colab:boss",
          focusToken: 1,
        }),
      });
      await nextTick();
      while (rafQueue.length) rafQueue.shift()!(16);
      const card = w.element.querySelector('[data-drive-pool="colab:boss"]') as HTMLElement;
      expect(card).toBeTruthy();
      expect(scrollSpy).toHaveBeenCalledWith({ block: "start" });
      expect(card.classList.contains("jump-hi")).toBe(true);
      w.unmount();
    } finally {
      (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView = origScroll;
      globalThis.requestAnimationFrame = origRaf;
      globalThis.cancelAnimationFrame = origCaf;
    }
  });
});
