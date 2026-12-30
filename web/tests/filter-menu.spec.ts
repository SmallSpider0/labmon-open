import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";
import FilterMenu, { type FilterMenuOption } from "../src/components/FilterMenu.vue";

const t = (key: string, params?: Readonly<Record<string, unknown>>) => {
  const dict: Record<string, string> = {
    "common.fm_all": "全部",
    "common.fm_opt_def": "选项",
    "common.fm_aria": "筛选",
    "common.fm_aria_p": `按${String(params?.p ?? "")}筛选`,
    "common.fm_search_ph": `搜索${String(params?.p ?? "")}…`,
    "common.fm_search_aria": `搜索${String(params?.p ?? "")}`,
    "common.fm_empty": "无匹配项",
  };
  return dict[key] ?? key;
};

function makeOptions(n: number): FilterMenuOption[] {
  return [
    { value: "", label: "全部" },
    ...Array.from({ length: n }, (_, i) => ({
      value: `opt-${i}`,
      label: `节点 ${i}`,
      search: `opt-${i} node-${i} 节点 ${i}`,
      count: i + 1,
    })),
  ];
}

describe("FilterMenu", () => {
  it("无原生 select；<=8 项无搜索框，>8 项自动展示搜索框并实时过滤与显示空态", async () => {
    const wSmall = mount(FilterMenu, {
      props: {
        menuKey: "lg:cat",
        value: "",
        options: makeOptions(5),
        open: true,
        lang: "zh-CN",
        t,
        prefix: "分类",
      },
    });
    expect(wSmall.find("select").exists()).toBe(false);
    expect(wSmall.find(".fm-q").exists()).toBe(false);
    expect(wSmall.findAll("[data-fmopt]").length).toBe(6);
    wSmall.unmount();

    const wBig = mount(FilterMenu, {
      props: {
        menuKey: "lg:host",
        value: "",
        options: makeOptions(10),
        open: true,
        lang: "en",
        t,
        prefix: "Host",
      },
    });
    expect(wBig.find(".fm-pre").text()).toBe("Host:");
    const search = wBig.find(".fm-q");
    expect(search.exists()).toBe(true);
    await search.setValue("node-9");
    expect(wBig.findAll("[data-fmopt]").length).toBe(1);
    expect(wBig.find(".fm-empty").exists()).toBe(false);
    await search.setValue("not-exists");
    expect(wBig.findAll("[data-fmopt]").length).toBe(0);
    expect(wBig.find(".fm-empty").text()).toBe("无匹配项");
    wBig.unmount();
  });

  it("支持键盘上下/Home/End 导航、搜索框回车选首项、Esc 与点击当前已选项关闭并回焦", async () => {
    const onSelect = vi.fn();
    const onClose = vi.fn();
    const onToggle = vi.fn();
    const onFitPops = vi.fn();
    const onHideTip = vi.fn();
    const w = mount(FilterMenu, {
      attachTo: document.body,
      props: {
        menuKey: "lg:host",
        value: "opt-1",
        options: makeOptions(10),
        open: true,
        lang: "zh-CN",
        t,
        prefix: "服务器",
        onSelect,
        onClose,
        onToggle,
        onFitPops,
        onHideTip,
      },
    });
    await nextTick();
    expect(onFitPops).toHaveBeenCalledTimes(1);
    expect(onHideTip).toHaveBeenCalledTimes(1);
    const trig = w.find("#fm-lg_host").element as HTMLButtonElement;
    const panel = w.find("#fm-lg_host-panel");
    const search = w.find(".fm-q");
    await search.setValue("node-2");
    await nextTick();
    expect(onFitPops.mock.calls.length).toBeGreaterThanOrEqual(2);
    onSelect.mockClear();
    onClose.mockClear();
    await search.trigger("keydown", { key: "Enter", isComposing: true });
    expect(onSelect).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    await search.trigger("keydown", { key: "Enter" });
    expect(onSelect).toHaveBeenCalledWith("opt-2");
    expect(onClose).toHaveBeenCalledWith(true);
    await nextTick();
    expect(document.activeElement).toBe(trig);

    // 键盘方向键、Home、End
    await panel.trigger("keydown", { key: "ArrowDown" });
    await panel.trigger("keydown", { key: "End" });
    await panel.trigger("keydown", { key: "Home" });
    await panel.trigger("keydown", { key: "Escape" });
    expect(onClose).toHaveBeenCalledWith(true);

    // 清空搜索后再点击当前已选项，仍触发关闭并回焦
    await search.setValue("");
    await nextTick();
    onClose.mockClear();
    onSelect.mockClear();
    await w.find('[data-fmval="opt-1"]').trigger("click");
    expect(onSelect).toHaveBeenCalledWith("opt-1");
    expect(onClose).toHaveBeenCalledWith(true);
    await nextTick();
    expect(document.activeElement).toBe(trig);

    // 点击外部关闭（不回焦）
    onClose.mockClear();
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    expect(onClose).toHaveBeenCalledWith(false);

    // 验证搜索 input 与菜单按钮/选项 click 不冒泡到外层旧监听
    const leakedInput = vi.fn();
    const leakedClick = vi.fn();
    document.body.addEventListener("input", leakedInput);
    document.body.addEventListener("click", leakedClick);
    await search.setValue("node-3");
    await w.find("#fm-lg_host").trigger("click");
    await w.find('[data-fmval="opt-3"]').trigger("click");
    expect(leakedInput).not.toHaveBeenCalled();
    expect(leakedClick).not.toHaveBeenCalled();
    document.body.removeEventListener("input", leakedInput);
    document.body.removeEventListener("click", leakedClick);
    w.unmount();
  });
});
