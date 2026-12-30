import { nextTick } from "vue";
import { describe, expect, it } from "vitest";
import "../src/entries/v2-log";
import { mountLogSmoke } from "../src/entries/v2-log-smoke";

describe("web/src/entries/v2-log 入口与冒烟岛", () => {
  it("注册全局入口 mountLog 且冒烟岛支持响应式更新、切语与干净卸载", async () => {
    expect(window.__LABMON_V2__?.version).toBe(1);
    expect(typeof window.__LABMON_V2__?.mountLog).toBe("function");

    const host = document.createElement("div");
    document.body.appendChild(host);

    const dict: Record<string, Record<string, string>> = {
      "zh-CN": { "common.nav_log": "记录" },
      en: { "common.nav_log": "Activity" },
    };
    let curLang: "zh-CN" | "en" = "zh-CN";

    const handle = mountLogSmoke(
      host,
      {
        t: (key) => dict[curLang]?.[key] ?? key,
        lang: () => curLang,
        nav: () => {},
      },
      { count: 3 },
    );

    expect(host.querySelector('[data-v2-island="log-smoke"]')?.textContent).toContain("记录");
    expect(host.querySelector(".badge")?.textContent).toBe("3");

    curLang = "en";
    handle.onLangChange("en");
    handle.update({ count: 7 });
    await nextTick();

    const el = host.querySelector('[data-v2-island="log-smoke"]');
    expect(el?.getAttribute("data-lang")).toBe("en");
    expect(el?.textContent).toContain("Activity");
    expect(host.querySelector(".badge")?.textContent).toBe("7");

    handle.unmount();
    expect(host.innerHTML).toBe("");
    host.remove();
  });
});
