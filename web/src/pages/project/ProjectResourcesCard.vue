<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { ProjectHostBridge, ProjectResourcesCardModel } from "../../bridge/types";

const props = defineProps<{
  lang: Language;
  card: ProjectResourcesCardModel;
  bridge: ProjectHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const RANGES = [6, 24] as const;
</script>

<template>
  <div id="res-sec" class="card" style="margin-top: 10px">
    <div class="row">
      <span class="hd">{{ t("member.page_res_title") }}</span>
      <span v-if="card.helpHtml" style="display: contents" v-html="card.helpHtml" />
      <span class="sm mut hide-sm">{{ t("member.page_res_sub") }}</span>
      <span class="sp" />
      <div class="seg">
        <button
          v-for="v in RANGES"
          :key="v"
          type="button"
          :data-rw="v"
          :class="{ on: v === card.hrs }"
        >{{ t("member.page_res_hrs", { n: v }) }}</button>
      </div>
    </div>

    <div v-if="card.bannerKind === 'err'" class="res-loading sm" role="alert">
      <span class="jdet-err">{{ t("member.page_res_load_err", { msg: card.bannerErr }) }}</span>
      <button type="button" class="btn" data-res-retry>{{ t("member.page_retry") }}</button>
    </div>
    <div v-else-if="card.bannerKind === 'loading'" class="res-loading sm mut" role="status">
      {{ t("member.page_res_loading") }}
    </div>

    <template v-if="card.hosts.length">
      <div
        v-for="h in card.hosts"
        :key="h.key"
        class="hgrp"
        :data-pool="h.pool || undefined"
      >
        <div v-if="h.returned" class="row hhd mut">
          <b class="nw" v-html="h.headHtml" />
          <span class="sm">{{ h.retNote }}</span>
        </div>
        <template v-else>
          <div class="row hhd">
            <b class="nw" v-html="h.headHtml" />
            <span class="chips" v-html="h.chipsHtml" />
          </div>
          <div class="minis">
            <template v-if="h.tiles.length">
              <div
                v-for="(tl, ti) in h.tiles"
                :key="ti"
                class="mini"
                :data-tip="tl.tip || undefined"
              >
                <div class="row sm">
                  <span class="mut ell" v-html="tl.labelHtml" />
                  <span class="sp" />
                  <b class="num nw" v-html="tl.valHtml" />
                </div>
                <span style="display: contents" v-html="tl.chartHtml" />
              </div>
            </template>
            <div v-else class="sm mut">{{ t("member.page_no_data") }}</div>
          </div>
        </template>
      </div>
    </template>
    <div v-else class="sm mut" style="margin-top: 8px">{{ t("member.page_res_empty") }}</div>
  </div>
</template>
