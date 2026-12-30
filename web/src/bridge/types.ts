import type { Language } from "../../../labmon/types/api.generated";

export type TranslateFn = (key: string, params?: Readonly<Record<string, unknown>>) => string;

export interface OverviewHostBridge {
  readonly t: TranslateFn;
  readonly lang: () => Language;
  readonly nav: (href: string) => void;
  readonly syncTopHeight?: () => void;
}

export interface LogSmokeProps {
  readonly lang: Language;
  readonly title?: string;
  readonly count?: number;
}

export interface IslandHandle<P> {
  readonly update: (next: Partial<P>) => void;
  readonly onLangChange: (lang: Language) => void;
  readonly unmount: () => void;
}

export interface LabmonV2Registry {
  readonly version: number;
  mountLogSmoke?: (
    container: HTMLElement,
    bridge: OverviewHostBridge,
    initial?: Partial<LogSmokeProps>,
  ) => IslandHandle<LogSmokeProps>;
}

declare global {
  interface Window {
    __LABMON_V2__?: LabmonV2Registry;
  }
}
