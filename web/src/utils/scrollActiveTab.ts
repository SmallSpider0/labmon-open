import { nextTick } from "vue";

export interface ActiveTabScroller {
  readonly schedule: (container: HTMLElement | null) => void;
  readonly cancel: () => void;
}

const EDGE_PAD = 8;

function alignActiveTab(container: HTMLElement): void {
  const active = container.querySelector?.(".ftab.on") as HTMLElement | null;
  if (!active) return;
  const maxScroll = Math.max(0, (container.scrollWidth || 0) - (container.clientWidth || 0));
  if (maxScroll > 0 && typeof container.getBoundingClientRect === "function" && typeof active.getBoundingClientRect === "function") {
    const cRect = container.getBoundingClientRect();
    const aRect = active.getBoundingClientRect();
    if (cRect.width > 0 && aRect.width > 0) {
      let delta = 0;
      if (aRect.left < cRect.left + EDGE_PAD) {
        delta = aRect.left - (cRect.left + EDGE_PAD);
      } else if (aRect.right > cRect.right - EDGE_PAD) {
        delta = aRect.right - (cRect.right - EDGE_PAD);
      }
      if (delta !== 0) {
        container.scrollLeft = Math.max(0, Math.min(maxScroll, (container.scrollLeft || 0) + delta));
      }
      return;
    }
  }
  active.scrollIntoView?.({ block: "nearest", inline: "nearest" });
}

/**
 * 窄屏顶栏横向选项卡滚动辅助（等待 Teleport 挂载与首帧 flex 布局稳定，避免直进深链时激活标签被截断）。
 */
export function createActiveTabScroller(): ActiveTabScroller {
  let raf1 = 0;
  let raf2 = 0;
  let disposed = false;

  const cancel = (): void => {
    disposed = true;
    if (raf1 && typeof cancelAnimationFrame === "function") cancelAnimationFrame(raf1);
    if (raf2 && typeof cancelAnimationFrame === "function") cancelAnimationFrame(raf2);
    raf1 = 0;
    raf2 = 0;
  };

  const resetAndClearRaf = (): void => {
    if (raf1 && typeof cancelAnimationFrame === "function") cancelAnimationFrame(raf1);
    if (raf2 && typeof cancelAnimationFrame === "function") cancelAnimationFrame(raf2);
    raf1 = 0;
    raf2 = 0;
    disposed = false;
  };

  const schedule = (container: HTMLElement | null): void => {
    resetAndClearRaf();
    if (!container) return;
    void nextTick(() => {
      if (disposed || !container.isConnected) return;
      alignActiveTab(container);
      if (typeof requestAnimationFrame !== "function") return;
      raf1 = requestAnimationFrame(() => {
        raf1 = 0;
        if (disposed || !container.isConnected) return;
        alignActiveTab(container);
        raf2 = requestAnimationFrame(() => {
          raf2 = 0;
          if (disposed || !container.isConnected) return;
          alignActiveTab(container);
        });
      });
    });
  };

  return { schedule, cancel };
}
