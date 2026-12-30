import { computed, type Ref } from "vue";
import type { Language } from "../../../labmon/types/api.generated";
import type { TranslateFn } from "./types";

/**
 * 复用宿主页全局词典（labmon/locales），由外层桥接转发语言变更，不覆写单槽位 langBind。
 */
export function useI18n(translate: TranslateFn, langRef: Readonly<Ref<Language>>) {
  const lang = computed<Language>(() => langRef.value);

  function t(key: string, params?: Readonly<Record<string, unknown>>): string {
    // 显式读取响应式语言，确保切语后模板重新求值。
    void langRef.value;
    return translate(key, params);
  }

  return { lang, t };
}
