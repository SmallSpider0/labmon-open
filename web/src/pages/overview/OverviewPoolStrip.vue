<script setup lang="ts">
import { computed } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewPoolStripContext } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  strip: OverviewPoolStripContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const iconHtml = (name: string): string => (name ? props.bridge.iconSvg?.(name) ?? "" : "");
const hasBoth = computed(() => props.strip.moreKind === "both");
</script>

<template>
  <div class="hpool-strip">
    <span class="hp-lbl sm mut nw">
      {{ strip.label }}<span v-if="strip.helpHtml" style="display: contents" v-html="strip.helpHtml" />
    </span>
    <div class="hp-items">
      <a
        v-for="item in strip.items"
        :key="item.key"
        class="hp-item"
        :class="{ 'hp-colab': item.kind === 'colab' }"
        :href="item.href"
        :data-tip="item.tip || undefined"
      >
        <span v-if="item.iconName" style="display: contents" v-html="iconHtml(item.iconName)" />
        <b>{{ item.label }}</b>
        <span v-if="item.badgesHtml" style="display: contents" v-html="item.badgesHtml" />
        <span class="num" v-html="item.valHtml" />
        <span v-if="item.maxFreeHtml" style="display: contents" v-html="item.maxFreeHtml" />
        <span v-if="item.barHtml" style="display: contents" v-html="item.barHtml" />
        <span class="sm mut nw" v-html="item.metaHtml" />
      </a>
    </div>
    <span v-if="hasBoth" class="hp-more-grp nw">
      <a class="sm hp-more" href="#/pool">{{ t("member.home_pool_more") }}</a>
      <span class="mut"> &middot; </span>
      <a class="sm hp-more" href="#/colab">{{ t("member.home_colab_more") }}</a>
    </span>
    <a v-else-if="strip.moreKind === 'colab'" class="sm nw hp-more" href="#/colab">{{ t("member.home_colab_detail_more") }}</a>
    <a v-else class="sm nw hp-more" href="#/pool">{{ t("member.home_pool_detail_more") }}</a>
  </div>
</template>
