<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewSvcCardContext } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  svc: OverviewSvcCardContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <div v-if="svc.state === 'empty'" class="card">
    <div class="chd">
      <b>{{ svc.title }}</b>
      <span class="sm mut">{{ t("member.home_svc_not_checked") }}</span>
    </div>
  </div>
  <div v-else class="card">
    <details class="dfold svc-fold" :open="svc.expand">
      <summary class="chd wrap svc-sum">
        <b>{{ svc.title }}</b>
        <span class="sm mut">
          <span v-html="svc.sumBitsHtml" />{{ " " }}<span class="ii" :data-tip="svc.howTip || undefined">&#9432;</span>
        </span>
        <span v-if="svc.roleLabel" class="badge b-mute">{{ svc.roleLabel }}</span>
        <span class="sp" />
        <span class="badge" :class="svc.badgeCls">{{ svc.badgeText }}</span>
      </summary>
      <div class="svc-body">
        <div v-if="svc.inMaint" class="svc-m sm">{{ svc.maintText }}</div>
        <div class="svc">
          <div
            v-for="tile in svc.tiles"
            :key="tile.key"
            class="svc-t"
            :class="[tile.cls, { hit: tile.hit }]"
            :data-tip="tile.tip || undefined"
          >
            <div class="k" v-html="tile.kHtml" />
            <div class="v" v-html="tile.vHtml" />
            <div class="s" v-html="tile.sHtml || '&nbsp;'" />
          </div>
        </div>
        <div v-if="svc.warns.length || svc.errs.length" class="svc-w">
          <div v-for="(w, i) in svc.warns" :key="'w' + i" class="w">&#9888; {{ w }}</div>
          <div v-for="(e, i) in svc.errs" :key="'e' + i" class="mut">{{ e }}</div>
        </div>
      </div>
    </details>
  </div>
</template>
