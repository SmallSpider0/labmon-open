<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { OverviewHomeBridge, OverviewProjectsContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";

const props = defineProps<{
  lang: Language;
  projects: OverviewProjectsContext;
  bridge: OverviewHomeBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};
</script>

<template>
  <div class="card">
    <div class="chd wrap">
      <b>{{ projects.title }}</b>
      <span v-if="projects.helpHtml" style="display: contents" v-html="projects.helpHtml" />
      <span v-if="projects.hdSubHtml" style="display: contents" v-html="projects.hdSubHtml" />
      <span class="sp" />
      <button v-if="projects.showNewBtn" type="button" class="btn mini-btn" data-drw="#/project/new">{{ t("member.home_new_proj_btn") }}</button>
    </div>
    <div v-if="projects.smsg" class="rn-state" style="margin-bottom: 6px">{{ projects.smsg }}</div>
    <MorphHtml v-if="projects.myCompHtml" :html="projects.myCompHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    <div v-if="!projects.rows.length" class="empty">{{ t("member.home_no_projects") }}</div>
    <div v-else class="prows">
      <div
        v-for="row in projects.rows"
        :key="row.id"
        class="prow"
        :class="{ pinned: row.pinned, 'prow-dense': row.dense }"
        :data-pid="row.id"
        :data-mk="'p:' + row.id"
        :data-go="row.href"
        tabindex="0"
      >
        <div class="prow-top">
          <div class="prow-hd">
            <span v-if="row.pinBtnHtml" style="display: contents" v-html="row.pinBtnHtml" />
            <span class="dot" :style="{ background: row.color }" />
            <a class="prow-title" :href="row.href">{{ row.title }}</a>
          </div>
          <MorphHtml v-if="row.ctlHtml" cls="prow-side" :html="row.ctlHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
        </div>
        <div class="prow-bot">
          <div class="prow-meta">
            <span v-if="row.badgesHtml" class="prow-badges" v-html="row.badgesHtml" />
            <span v-if="row.actHtml" style="display: contents" v-html="row.actHtml" />
            <span v-if="row.etaHtml" style="display: contents" v-html="row.etaHtml" />
            <span v-if="row.mkHtml" style="display: contents" v-html="row.mkHtml" />
            <span v-if="row.wtHtml" style="display: contents" v-html="row.wtHtml" />
            <span v-if="row.totHtml" style="display: contents" v-html="row.totHtml" />
          </div>
          <span v-if="row.shareHtml" style="display: contents" v-html="row.shareHtml" />
        </div>
      </div>
    </div>
  </div>
</template>
