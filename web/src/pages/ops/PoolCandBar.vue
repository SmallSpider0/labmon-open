<script setup lang="ts">
import type { OpsPoolCandModel } from "../../bridge/types";

defineProps<{
  model: OpsPoolCandModel;
}>();
</script>

<template>
  <details :class="model.inline ? 'dfold pool-cand pool-cand-inline' : 'card pool-cand'">
    <summary class="pcand-sum">
      <span class="pcand-t">{{ model.title }}<span class="mut"><template v-for="(part, idx) in model.countParts" :key="part.key"><template v-if="idx > 0"> · </template>{{ part.before }}<b v-if="part.bold">{{ part.bold }}</b>{{ part.after }}</template></span></span>
      <span class="sp" />
      <span class="sm mut nw pcand-hint-open">{{ model.expandText }}</span>
      <span class="sm mut nw pcand-hint-close">{{ model.collapseText }}</span>
    </summary>
    <div class="pcand-body">
      <div v-if="model.hostChips.length" class="pcand-grp">
        <span class="sm mut">{{ model.hostsLabel }}</span>
        <div class="pcand-chips">
          <a
            v-for="chip in model.hostChips"
            :key="chip.key"
            class="pcand-chip"
            :href="chip.href"
            :data-drw="chip.href"
          >
            <span v-if="chip.dot" class="cdot" :style="{ background: chip.dot }" />
            <b>{{ chip.label }}</b>
            <span v-if="chip.meta" class="mut num">{{ chip.meta }}</span>
          </a>
        </div>
      </div>
      <div v-if="model.fleetChips.length" class="pcand-grp">
        <span class="sm mut">{{ model.fleetLabel }}</span>
        <div class="pcand-chips">
          <a
            v-for="chip in model.fleetChips"
            :key="chip.key"
            class="pcand-chip"
            :href="chip.href"
            :data-drw="chip.href"
          >
            <b>{{ chip.label }}</b>
            <span v-if="chip.meta" class="mut">{{ chip.meta }}</span>
          </a>
        </div>
      </div>
      <div class="row wrap" style="gap: 8px; margin-top: 6px">
        <span v-if="model.newBtnHtml" v-html="model.newBtnHtml" />
        <a class="btn mini-btn" href="#/hosts/scm">{{ model.goScmLabel }}</a>
      </div>
    </div>
  </details>
</template>
