<script setup lang="ts">
import { computed, onMounted, onUpdated } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { PeopleHostBridge, PeopleHostContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import PersonCard from "./PersonCard.vue";

const props = defineProps<{
  lang: Language;
  context: PeopleHostContext;
  bridge: PeopleHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const imgTag = (img: string): string => {
  const last = String(img || "").split("/").pop() ?? "";
  return last.split(":")[1] || last;
};

const defaultTag = computed(() => imgTag(props.context.defaultImage) || "\u2014");
const showDefault = computed(() => props.context.hasFleet && !props.context.fleetError);
const showAdd = computed(() => props.context.hasFleet && !props.context.fleetError && props.context.canOps);
const missingText = computed(() => props.context.missingNames.join(props.context.listSep));

onMounted(() => props.bridge.syncTopHeight?.());
onUpdated(() => { props.bridge.syncTopHeight?.(); props.bridge.onFlush?.(); });
</script>

<template>
  <div v-if="!context.live" class="card empty">{{ t("admin.people_need_serve") }}</div>
  <div v-else-if="!context.isAdmin" class="card empty">{{ t("admin.people_admin_only") }}</div>
  <template v-else>
    <div v-if="!context.hasFleet" class="card empty">{{ t("admin.people_no_fleet") }}</div>
    <template v-else-if="context.fleetError">
      <MorphHtml v-if="context.alertsHtml" :html="context.alertsHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
    </template>
    <template v-else>
      <MorphHtml v-if="context.alertsHtml" :html="context.alertsHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      <MorphHtml v-if="context.opStripHtml" :html="context.opStripHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      <MorphHtml v-if="context.panelHtml" id="fpanel" cls="card" :html="context.panelHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      <div v-if="context.ferr" class="rn-err" style="margin: 12px 0 0">{{ context.ferr }}</div>
    </template>

    <div class="card">
      <div class="chd wrap">
        <b>{{ t("common.nav_people_short") }}</b>
        <span v-if="context.usageHelpHtml" v-html="context.usageHelpHtml" />
        <span class="sm mut">{{ t("admin.acct_people_sub") }}</span>
      </div>
      <div v-if="showDefault" class="pdef sm">
        <span class="mut">{{ t("admin.acct_people_default") }}</span>
        <span :data-tip="context.defaultImage || undefined">{{ t("admin.fops_col_image") }} <b>{{ defaultTag }}</b></span>
        <span>{{ t("admin.fops_col_run_cmd") }} <code>{{ context.defaultRunCmd || "\u2014" }}</code></span>
        <MorphHtml v-if="context.defaultPopHtml" tag="span" :html="context.defaultPopHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      </div>
      <MorphHtml v-if="context.feedbackHtml" :html="context.feedbackHtml" :morph="bridge.morphHtml" :on-applied="bridge.onFlush" />
      <p v-if="context.missingNames.length" class="sm mut">{{ t("admin.acct_people_missing", { names: missingText }) }}</p>
      <div class="fwall people-grid">
        <PersonCard
          v-for="card in context.cards"
          :key="card.name"
          :card="card"
          :lang="lang"
          :bridge="bridge"
        />
        <button v-if="showAdd" type="button" class="fc add" data-fop="padd">
          <span class="plus">+</span>
          <b>{{ t("admin.acct_people_add") }}</b>
          <span class="sm mut">{{ t("admin.acct_people_add_sub") }}</span>
        </button>
      </div>
      <div v-if="context.gone.length" class="pmore sm">
        <span class="mut">{{ t("admin.acct_people_gone") }}</span>
        <a
          v-for="item in context.gone"
          :key="item.name"
          class="slc"
          :href="item.href"
          :data-drw="item.href"
          :data-tip="item.tip"
        >{{ item.name }}</a>
      </div>
    </div>
  </template>
</template>
