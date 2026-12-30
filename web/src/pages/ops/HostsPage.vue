<script setup lang="ts">
import { onMounted, onUpdated } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { HostsHostContext, OpsHostBridge } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import HostsEmptyState from "./HostsEmptyState.vue";
import SummaryStrip from "./SummaryStrip.vue";

const props = defineProps<{
  lang: Language;
  context: HostsHostContext;
  bridge: OpsHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

const icon = (name: string): string => props.bridge.iconSvg?.(name) || "";

function onToggleFold(key: string): void {
  props.bridge.togglePoolFold?.("hosts", key);
}

onMounted(() => props.bridge.syncTopHeight?.());
onUpdated(() => { props.bridge.syncTopHeight?.(); props.bridge.onFlush?.(); });
</script>

<template>
  <template v-if="context.tab === 'all' && context.all">
    <SummaryStrip :items="context.all.summary" />
    <div v-if="context.all.alerts.length" class="alerts">
      <div v-for="al in context.all.alerts" :key="al.key">
        &#9888;&#32;<template v-if="al.prefixLink">
          <a :href="al.prefixLink.href">{{ al.prefixLink.label }}</a>{{ al.sep }}
        </template>{{ al.text }}
      </div>
    </div>
    <MorphHtml
      v-if="context.all.personalBannerHtml"
      :html="context.all.personalBannerHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <div class="card">
      <div class="chd wrap">
        <b>{{ t("admin.host_all_title") }}</b>
        <span v-if="context.all.helpHtml" v-html="context.all.helpHtml" />
        <template v-if="context.all.sessionPillHtml">
          <span class="sp" />
          <span v-html="context.all.sessionPillHtml" />
        </template>
      </div>
      <HostsEmptyState v-if="context.all.empty" :model="context.all.empty" />
      <MorphHtml
        v-else-if="!context.all.hasPoolGroup"
        cls="hwall"
        :html="context.all.flatWallHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <template v-else>
        <div
          v-for="pg in context.all.groups"
          :key="pg.key"
          class="hpool"
          :data-mk="`hp:${pg.key}`"
        >
          <div
            class="hpool-gh"
            :class="{ fold: pg.folded }"
            data-fscope="hosts"
            :data-pfold="`tbl:${pg.key}`"
            role="button"
            tabindex="0"
            :aria-expanded="!pg.folded"
            @click.stop="onToggleFold(pg.key)"
            @keydown.enter.prevent.stop="onToggleFold(pg.key)"
            @keydown.space.prevent.stop="onToggleFold(pg.key)"
          >
            <span class="pgh-in">
              <span v-html="icon('chev')" />
              <b>{{ pg.label }}</b>
              <span class="sm mut">{{ pg.metaText }}</span>
              <span v-if="pg.folded" class="sm mut">{{ t("admin.host_folded") }}</span>
            </span>
          </div>
          <MorphHtml
            v-if="!pg.folded"
            cls="hwall"
            :html="pg.wallHtml"
            :morph="bridge.morphHtml"
            :on-applied="bridge.onFlush"
          />
        </div>
      </template>
      <div v-if="context.all.endedCount" style="border-top: 1px solid var(--line); padding: 8px 14px">
        <details class="dfold" data-fold="ephEnd" :open="context.all.endedOpen">
          <summary class="row wrap" style="gap: 8px; align-items: center">
            <span class="sm mut">{{ context.all.endedSummary }}</span>
            <span class="sm mut">{{ context.all.endedHint }}</span>
          </summary>
          <MorphHtml
            style="margin-top: 8px"
            :html="context.all.endedBodyHtml"
            :morph="bridge.morphHtml"
            :on-applied="bridge.onFlush"
          />
        </details>
      </div>
    </div>
  </template>

  <template v-else-if="context.tab === 'custom' && context.custom">
    <SummaryStrip :items="context.custom.summary" />
    <div v-if="context.custom.alerts.length" class="alerts">
      <div v-for="(msg, idx) in context.custom.alerts" :key="`${idx}:${msg}`">&#9888;&#32;{{ msg }}</div>
    </div>
    <div v-if="context.custom.metaErr" class="rn-err" style="margin-bottom: 10px">{{ context.custom.metaErr }}</div>
    <MorphHtml
      v-if="context.custom.personalBannerHtml"
      :html="context.custom.personalBannerHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <div class="card">
      <div class="chd wrap">
        <b>{{ t("common.core_htab_custom") }}</b>
        <span v-if="context.custom.helpHtml" v-html="context.custom.helpHtml" />
      </div>
      <HostsEmptyState v-if="context.custom.empty" :model="context.custom.empty" />
      <MorphHtml
        v-else
        cls="hwall custom-wall"
        :html="context.custom.wallHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
    </div>
  </template>

  <template v-else-if="context.tab === 'scm' && context.scm">
    <template v-if="context.scm.mode === 'self-empty' || context.scm.mode === 'unconfigured'">
      <div class="card">
        <HostsEmptyState v-if="context.scm.empty" :model="context.scm.empty" />
      </div>
    </template>
    <template v-else-if="context.scm.mode === 'error'">
      <MorphHtml
        v-if="context.scm.alertBoxHtml"
        :html="context.scm.alertBoxHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <div class="card">
        <HostsEmptyState v-if="context.scm.empty" :model="context.scm.empty" />
      </div>
    </template>
    <template v-else>
      <SummaryStrip :items="context.scm.summary" />
      <MorphHtml
        v-if="context.scm.alertBoxHtml"
        :html="context.scm.alertBoxHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <MorphHtml
        v-if="context.scm.faultNotesHtml"
        :html="context.scm.faultNotesHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <MorphHtml
        v-if="context.scm.opStripHtml"
        :html="context.scm.opStripHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <MorphHtml
        v-if="context.scm.panelHtml"
        id="fpanel"
        cls="card"
        :html="context.scm.panelHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <div v-if="context.scm.ferr" class="rn-err" style="margin: 12px 0 0">{{ context.scm.ferr }}</div>
      <div class="card">
        <div class="chd wrap">
          <b>{{ t("common.core_htab_scm") }}</b>
          <span v-if="context.scm.helpHtml" v-html="context.scm.helpHtml" />
          <template v-if="context.scm.mode === 'admin'">
            <span v-if="context.scm.syncHtml" v-html="context.scm.syncHtml" />
            <span class="sp" />
            <button
              v-if="context.scm.canOps"
              type="button"
              class="btn"
              :data-drw="context.scm.renewHref"
              :disabled="context.scm.opActive"
              :data-tip="t('admin.fleet_batch_renew_tip')"
            >
              <span v-html="icon('hourglass')" />{{ t("common.renew") }}
            </button>
            <span v-else-if="context.scm.opsNoteHtml" v-html="context.scm.opsNoteHtml" />
            <span v-if="context.scm.grabOpsHtml" v-html="context.scm.grabOpsHtml" />
            <span v-if="context.scm.moreMenuHtml" v-html="context.scm.moreMenuHtml" />
          </template>
        </div>
        <HostsEmptyState v-if="context.scm.poolsEmpty" :model="context.scm.poolsEmpty" />
        <MorphHtml
          v-else
          :html="context.scm.poolsHtml"
          :morph="bridge.morphHtml"
          :on-applied="bridge.onFlush"
        />
        <span v-if="context.scm.legendHtml" v-html="context.scm.legendHtml" />
      </div>
      <MorphHtml
        v-if="context.scm.unlistedHtml"
        :html="context.scm.unlistedHtml"
        :morph="bridge.morphHtml"
        :on-applied="bridge.onFlush"
      />
      <div v-if="context.scm.unknownRows.length" class="card">
        <div class="chd">
          <b>{{ t("admin.fleet_unk_title") }}</b>
          <span class="sm mut">{{ context.scm.unknownSub }}</span>
        </div>
        <div class="scroll">
          <table>
            <thead>
              <tr>
                <th>{{ t("member.home_log_host_prefix") }}</th>
                <th>{{ t("admin.fleet_th_workload") }}</th>
                <th class="r">{{ t("member.sh_res_vram") }}</th>
                <th>{{ t("admin.fleet_th_dir") }}</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="row in context.scm.unknownRows"
                :key="row.key"
                class="link"
                tabindex="0"
                :data-drw="row.drwHref"
              >
                <td class="nw">
                  <b>{{ row.holder }}</b>&#32;<span class="mut sm">{{ row.id }}</span>
                </td>
                <td class="sm" :data-tip="row.chainTip || undefined">
                  {{ row.label }}
                  <div v-if="row.namesText" class="mut" :data-tip="row.namesTip || undefined">{{ row.namesText }}</div>
                </td>
                <td class="r">{{ row.vramText }}</td>
                <td class="sm"><code>{{ row.cwd }}</code></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>
  </template>
</template>
