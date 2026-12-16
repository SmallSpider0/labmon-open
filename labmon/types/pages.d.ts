// 模板注入的全局值。登录页没有快照，项目页没有工作台登记表。
import type {MeResp, OverviewSnap, ProjectSnap} from "./api";

declare global {
  let ME: MeResp | null;
  let D: Partial<Pick<OverviewSnap | ProjectSnap, "generated" | "hosts"> & Pick<OverviewSnap, "regs">> & Record<string, any>;

  // 工作台脚本提供的自动刷新互斥状态与跨脚本共用助手，其他页面由 typeof 守卫。
  const SWB: Map<string, {timer?: number; post?: boolean}>;
  let POP: object | null;
  function popIs(k: string, id: string): boolean;
  function popToggle(k: string, id: string, extra?: object): void;
  function popClose(): void;
  function popConfirm(btn: string, open: boolean, body: string, go: string): string;
  function popMenu(menuKey: string, id: string, triggerOpts: Record<string, any>, items: Array<Record<string, any> | null | undefined>, opts?: {subPops?: Array<Record<string, any> | null | undefined>}): string;
  function ephStopPop(h: any, where?: string, label?: string): string;
  let DKEY: string | null;
  let MORE: boolean;
  let PROJ_POP: boolean;
  const frameWin: () => Window | null;
  const ACC: Record<string, any>;
  const ST: {get: (k: string, def?: any) => any; set: (k: string, v: any) => void};
  const DH: Record<string, (...args: any[]) => string>;
  const PHKG: Record<string, any>;
  function render(mode?: any): void;
  function route(h?: string, bg?: any): any;
  function poll(signal?: any): any;
  function jobsOf(h: any): any[];
  function isOtherJob(j: any): boolean;
  function g1(x: any): string;
  function mb2g(x: any): string;
  function color(p: any): string;
  function hostDot(h: any): string;
  function poolMemColor(name: string, idx?: number): string;
  function poolWeightBar(rows: Array<Record<string, any>>, gpus: number, opts?: {compact?: boolean; meName?: string; actionHtml?: string; id?: string; formulaTip?: string}): string;
  function poolHistNiceMax(v: number, floor?: number): number;
  function poolHistRangeTip(t: number, bucketS: number, range: string, endCap?: number | null): string;
  function poolHistChartHtml(yLabels: string[], xLabels: string[], svgHtml: string, overlayHtml?: string): string;
  function poolHistLinePaths(rawVals: any[], n: number, X: (i: number) => number, Y: (v: number) => number, xPct: (i: number) => number, yPct: (v: number) => number, PH: number, stroke: string): {linePaths: string[]; areaPaths: string[]; soloDots: string[]};
  function poolHistStackedChart(cfg: Record<string, any>): {svg: string; foot: string};
  function helpTip(key: string): string;
  function dHead(iconHtml: string, title: string, sub?: string): string;
  function dSec(title: string, body: string, headRight?: string): string;
  function guideBoardUrls(base?: string | null, opts?: Record<string, any>): {lanUrl: string; pubUrl: string; pubExact: boolean; primary: string; hasCa: boolean; dual: boolean};
  function aiOnboardPrompt(base: string, entry?: string, opts?: Record<string, any>): string;
  function aiPromptBox(opts?: Record<string, any>): string;
  function waitingTable(w: any[], showHost: boolean, opts?: any): string;
  function colabPoolDriveSec(pool: any, opts?: any): string;
  function colabEditWeightInput(el: HTMLInputElement, rerender?: boolean): void;
  function colabRankReasonMeta(reason: string | null | undefined): {label: string; tone: string; desc: string} | null;
  function colabWaitStateMeta(x: any): {code?: string; label: string; tone: string; why: string};
  function colabWaitingRankHtml(x: any): string;
  function colabWaitingEtaCell(x: any, now: number): string;
  function colabRankTip(x: any, now: number): string;
  function colabEffectiveCap(p: any): number;
  function colabConcurrencySummary(p: any, now?: number): {
    mode: "auto" | "manual";
    maxC: number;
    effCap: number;
    detected: number | null;
    hasDetected: boolean;
    detectedAt: number | null;
    nextProbeAt: number | null;
    probeHint: string;
    tone: string;
    badge: string;
    text: string;
    tip: string;
  };
  function colabGrabReasonMeta(reason: string | null | undefined): {label: string; cls: string; note: string} | null;
  function colabSupplyMeta(pool: any, now?: number): {
    kind: string;
    level: "ok" | "warn" | "bad" | "mute";
    label: string;
    title: string;
    message: string;
    extra: string;
    upgradeHint: string;
    attention: boolean;
    blocked: boolean;
    showBanner: boolean;
    providerOnline: boolean;
    providerFrozen: boolean;
    leaseFrozen: boolean;
    providerStatus: string;
    until: number | null;
    hardUntil: number | null;
  };
  function colabSupplyBanner(pool: any, now?: number, opts?: {surface?: "card" | "drawer"}): string;
  function colabGuardReasonText(reason: string | null | undefined): string;
  function colabGrabInput(el: HTMLInputElement): void;
  function colabGrabClockStop(): void;
  function canControlPoolJob(item: any, pool?: any): boolean;
  function canReadPoolJobLog(item: any): boolean;
  function colabLotsHtml(C: any, now: number): string;
  function extCandsNeed(): void;
  function extCandsList(): any[];
  function renderUserPicker(opts: any): string;
  function userPickerFiltered(list: any[], opts: any): any[];
  function ephemeralPhaseBadge(h: any): string;
  function reportsSummary(): {pending: number; total: number};
  function logPending(f: any): boolean;
  function tokAdminOptSync(scope: string): void;
  function icon(name: string): string;
  interface Window {
    uiVerSeen?: (version: string) => boolean;
    uiReloadBusy?: () => boolean;
  }
  interface HTMLElement {
    _tlh?: string | null;
  }
}
