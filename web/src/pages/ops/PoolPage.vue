<script setup lang="ts">
import { onMounted, onUpdated, watch } from "vue";
import type { Language } from "../../../../labmon/types/api.generated";
import type { OpsHostBridge, PoolHostContext } from "../../bridge/types";
import MorphHtml from "../../components/MorphHtml.vue";
import PoolCandBar from "./PoolCandBar.vue";
import PoolSwitcher from "./PoolSwitcher.vue";
import PoolUserSummaryGrid from "./PoolUserSummaryGrid.vue";

const props = defineProps<{
  lang: Language;
  context: PoolHostContext;
  bridge: OpsHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

function onRacksToggle(pid: string, ev: Event): void {
  const el = ev.currentTarget as HTMLDetailsElement | null;
  if (el) props.bridge.setPoolRacksOpen?.(pid, el.open);
}

function onSelectQueueFilter(pid: string, key: "all" | "local" | "joint"): void {
  props.bridge.setPoolQueueFilter?.(pid, key);
}

onMounted(() => {
  props.bridge.syncTopHeight?.();
  props.bridge.syncPoolSwitcherScroll?.();
});
onUpdated(() => {
  props.bridge.syncTopHeight?.();
  props.bridge.onFlush?.();
});
watch(() => props.context.card?.id, () => {
  props.bridge.syncPoolSwitcherScroll?.();
});
</script>

<template>
  <div v-if="context.msgText" class="rn-state" style="margin-bottom: 12px">
    {{ context.msgText }}<template v-if="context.msgAct">
      &#32;<a class="lnk nw" :href="context.msgAct.href" :data-drw="context.msgAct.href">{{ context.msgAct.label }}</a>
    </template>
  </div>

  <div v-if="context.mode === 'empty-user'" class="card empty">{{ t(context.sharedEmpty ? "admin.pool_shared_page_empty" : "admin.pool_page_empty_user") }}</div>

  <template v-else-if="context.mode === 'empty-admin'">
    <div class="card">
      <div class="chd wrap">
        <b>{{ t("admin.pool_page_title") }}</b>
        <span class="sp" />
        <span v-if="context.newBtnHtml" v-html="context.newBtnHtml" />
      </div>
      <div class="rn-note">{{ t("admin.pool_page_empty_admin") }}</div>
      <div v-if="!context.canPoolManage && context.lanTip" class="sm mut" style="margin-top: 8px">{{ context.lanTip }}</div>
    </div>
    <PoolCandBar v-if="context.candModel" :model="context.candModel" />
    <MorphHtml
      v-else-if="context.candHtml"
      :html="context.candHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
    <MorphHtml
      v-if="context.schedHtml"
      :html="context.schedHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
  </template>

  <template v-else-if="context.mode === 'error'">
    <div class="alerts">
      <div>{{ context.errorText }}</div>
    </div>
    <div v-if="context.newBtnHtml" class="card">
      <div class="rn">
        <span v-html="context.newBtnHtml" />
        <span class="sm mut">{{ context.canPoolManage ? context.fixLanText : context.lanTip }}</span>
      </div>
    </div>
  </template>

  <template v-else-if="context.card">
    <PoolSwitcher
      v-if="context.switcher"
      :model="context.switcher"
      :on-nav="bridge.nav"
    />
    <div
      :id="`board-${context.card.id}`"
      class="card pool-card"
      :class="context.card.adminView ? 'pool-adm' : 'pool-usr'"
    >
      <div class="pool-top">
        <div class="chd wrap pool-top-hd">
          <span class="pool-top-l">
            <b>{{ context.card.label }}</b>
            <span v-if="context.card.loadBadgeHtml" v-html="context.card.loadBadgeHtml" />
            <span v-if="context.card.kindHtml" v-html="context.card.kindHtml" />
            <span v-if="context.card.tagsHtml" v-html="context.card.tagsHtml" />
          </span>
          <span class="pool-top-r">
            <span class="sm mut num nw">{{ context.card.topRightStat }}</span>
            <span v-if="context.card.u24Html" v-html="context.card.u24Html" />
            <span v-if="context.card.actionHtml" v-html="context.card.actionHtml" />
          </span>
        </div>
        <div
          v-if="context.card.roNoteText"
          class="lanbar ro-notice"
          style="margin: 8px 14px 0"
          data-pool-ro-note="1"
        >{{ context.card.roNoteText }}</div>
        <div v-if="context.card.memTagText" class="pool-top-sub">
          <span class="sm mut pool-mem-tag">{{ context.card.memTagText }}</span>
        </div>
        <MorphHtml
          v-if="context.card.hostMaintHtml"
          :html="context.card.hostMaintHtml"
          :morph="bridge.morphHtml"
          :on-applied="bridge.onFlush"
        />
        <MorphHtml
          v-if="context.card.slimBarHtml"
          :html="context.card.slimBarHtml"
          :morph="bridge.morphHtml"
          :on-applied="bridge.onFlush"
        />
      </div>

      <div class="pool-ws-grid">
        <div class="pool-ws-left">
          <PoolUserSummaryGrid
            v-if="context.card.userSummary"
            :model="context.card.userSummary"
          />
          <MorphHtml
            v-if="context.card.leftRestHtml"
            :html="context.card.leftRestHtml"
            :morph="bridge.morphHtml"
            :on-applied="bridge.onFlush"
          />
        </div>
        <MorphHtml
          cls="pool-ws-right"
          :html="context.card.rightHistHtml"
          :morph="bridge.morphHtml"
          :on-applied="bridge.onFlush"
        />
      </div>

      <div class="pool-bottom">
        <MorphHtml
          v-if="context.card.details.mode === 'shared'"
          :html="context.card.details.sharedHtml"
          :morph="bridge.morphHtml"
          :on-applied="bridge.onFlush"
        />
        <template v-else>
          <div v-if="context.card.details.showQueueSection" class="pq-sec">
            <div class="pq-hd">
              <span class="sub" style="margin: 0">{{ context.card.details.queueHeading }}</span>
              <span v-if="context.card.details.queueBadgesHtml" v-html="context.card.details.queueBadgesHtml" />
              <div
                v-if="context.card.details.queueFilters.length"
                class="seg pq-seg"
                role="group"
                :aria-label="context.card.details.queueFilterAria"
              >
                <button
                  v-for="opt in context.card.details.queueFilters"
                  :key="opt.key"
                  type="button"
                  :data-pqf="opt.key"
                  :data-pid="context.card.id"
                  :class="{ on: context.card.details.queueFilter === opt.key }"
                  :aria-pressed="context.card.details.queueFilter === opt.key"
                  @click.stop="onSelectQueueFilter(context.card.id, opt.key)"
                >{{ opt.label }}</button>
              </div>
              <span class="sp" />
              <span class="sm mut">{{ context.card.details.queueSummary }}</span>
            </div>
            <MorphHtml
              v-if="context.card.details.queueBodyHtml"
              :html="context.card.details.queueBodyHtml"
              :morph="bridge.morphHtml"
              :on-applied="bridge.onFlush"
            />
            <div v-else-if="context.card.details.queueEmptyText || context.card.details.queueLoadMore" class="pq-empty sm mut">
              {{ context.card.details.queueEmptyText }}<button
                v-if="context.card.details.queueLoadMore"
                type="button"
                class="lnk"
                :data-pqmore="context.card.details.queueLoadMore.pid"
                :data-pqkey="context.card.details.queueLoadMore.key"
              >{{ context.card.details.queueLoadMore.label }}</button>
            </div>
          </div>
          <div
            v-else-if="context.card.details.fallbackEmptyHtml"
            class="pq-empty sm mut"
            v-html="context.card.details.fallbackEmptyHtml"
          />

          <details
            class="dfold pool-racks-fold"
            :data-pfold="context.card.details.racksFoldKey"
            :open="context.card.details.racksOpen"
            @toggle="onRacksToggle(context.card.id, $event)"
          >
            <summary>
              <b>{{ context.card.details.racksTitle }}</b>
              <span class="sm mut num">{{ context.card.details.racksMeta }}</span>
              <span class="sp" />
              <span class="pool-fold-hint sm mut nw">{{ t("member.sh_toggle_fold") }}</span>
            </summary>
            <MorphHtml
              cls="pool-racks-body"
              :html="context.card.details.racksBodyHtml"
              :morph="bridge.morphHtml"
              :on-applied="bridge.onFlush"
            />
          </details>

          <PoolCandBar v-if="context.card.details.candModel" :model="context.card.details.candModel" />
          <MorphHtml
            v-else-if="context.card.details.candHtml"
            :html="context.card.details.candHtml"
            :morph="bridge.morphHtml"
            :on-applied="bridge.onFlush"
          />
        </template>
      </div>
    </div>

    <MorphHtml
      v-if="context.schedHtml"
      :html="context.schedHtml"
      :morph="bridge.morphHtml"
      :on-applied="bridge.onFlush"
    />
  </template>
</template>
