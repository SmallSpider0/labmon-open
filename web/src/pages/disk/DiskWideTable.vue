<script setup lang="ts">
import type { Language } from "../../../../labmon/types/api.generated";
import type { DiskHostBridge, DiskSortCol, DiskWideRowItem, DiskWideTableContext } from "../../bridge/types";

const props = defineProps<{
  table: DiskWideTableContext;
  lang: Language;
  bridge: DiskHostBridge;
}>();

const t = (key: string, params?: Readonly<Record<string, unknown>>): string => {
  void props.lang;
  return props.bridge.t(key, params);
};

interface SortColDef {
  readonly col: DiskSortCol;
  readonly labelKey: string;
  readonly cls: string;
}

const SORT_COLS: ReadonlyArray<SortColDef> = [
  { col: "b", labelKey: "disk.col_used", cls: "" },
  { col: "d24", labelKey: "common.col_24h", cls: "r" },
  { col: "d7", labelKey: "disk.wide_col_d7", cls: "r hide-sm" },
  { col: "cold", labelKey: "common.col_cold_90d", cls: "r" },
];

const ariaSort = (col: DiskSortCol): "ascending" | "descending" | "none" => {
  if (props.table.sortCol !== col) return "none";
  return props.table.sortDir < 0 ? "descending" : "ascending";
};

const sortArrow = (col: DiskSortCol): string => {
  if (props.table.sortCol !== col) return "\u2195";
  return props.table.sortDir < 0 ? "\u2193" : "\u2191";
};

const rowClasses = (row: DiskWideRowItem) => ({
  link: true,
  [`heat-${row.heatLv}`]: !row.notScanned && !!row.heatLv,
  "is-hl": !!row.highlightKey && props.table.highlightedKey === row.highlightKey,
});
</script>

<template>
  <div v-if="!table.rows.length" class="empty">{{ t("disk.wide_empty") }}</div>
  <div v-else class="scroll">
    <table class="dkp">
      <thead>
        <tr>
          <th>{{ t("disk.wide_col_person") }}</th>
          <th
            v-for="sc in SORT_COLS.slice(0, 3)"
            :key="sc.col"
            class="dk-sort"
            :class="[sc.cls, { on: table.sortCol === sc.col }]"
            :aria-sort="ariaSort(sc.col)"
          >
            <button type="button" class="dk-th-btn" :data-dksort="sc.col" @click.stop="bridge.setSort(sc.col)">
              {{ t(sc.labelKey) }}<span class="dk-sarr" aria-hidden="true">{{ sortArrow(sc.col) }}</span>
            </button>
          </th>
          <th class="hide-sm">{{ t("disk.wide_col_30d") }}</th>
          <th
            class="dk-sort r"
            :class="{ on: table.sortCol === 'cold' }"
            :aria-sort="ariaSort('cold')"
          >
            <button type="button" class="dk-th-btn" data-dksort="cold" @click.stop="bridge.setSort('cold')">
              {{ t("common.col_cold_90d") }}<span class="dk-sarr" aria-hidden="true">{{ sortArrow("cold") }}</span>
            </button>
          </th>
          <th class="r hide-sm">{{ t("disk.col_files") }}</th>
          <th class="r hide-sm">{{ t("disk.col_modified") }}</th>
          <th class="r">{{ t("common.col_scanned_at") }}</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="row in table.rows"
          :key="row.key"
          :class="rowClasses(row)"
          tabindex="0"
          :data-drw="row.href"
          :data-tm-hl="row.highlightKey || undefined"
        >
          <td>
            <i class="dot" :style="{ background: row.dot }" />
            {{ " " }}<b>{{ row.label }}</b>
            <template v-if="row.isPublic">
              {{ " " }}<span class="badge b-pub nw" :data-tip="row.pubTip">{{ t("disk.bar_pub_res") }}</span>
            </template>
            <template v-else-if="!row.isPerson">
              {{ " " }}<span class="sm mut nw" :data-tip="row.notScanned ? undefined : t('disk.wide_dir_tip')">{{ t("disk.dir_tag") }}</span>
            </template>
            <template v-if="row.over">
              {{ " " }}<span class="badge b-bad nw" :data-tip="row.overTip">{{ t("disk.over_limit_badge") }}</span>
            </template>
            <span v-if="!row.notScanned && row.heatTagHtml" v-html="row.heatTagHtml" />
            <div v-if="row.isPublic && row.pubDirsSub" class="sm mut dk-pub-dirs" :data-tip="row.pubDirsAll">{{ row.pubDirsSub }}</div>
          </td>
          <td v-if="row.notScanned" colspan="8" class="sm mut">{{ row.pendingText }}</td>
          <template v-else>
            <td class="dkb">
              <div class="row" style="flex-wrap: nowrap">
                <div class="bar thin" style="flex: 1">
                  <span class="bar-fill">
                    <i :style="{ width: `${Math.max(0, Math.min(100, row.usedBarPct))}%`, background: row.dot }" />
                  </span>
                </div>
                <span class="sm num nw bar-val w-dk">{{ row.usedText }}</span>
              </div>
            </td>
            <td class="r" :data-label="t('common.col_24h')"><span v-if="row.d24HeatHtml" v-html="row.d24HeatHtml" /><template v-else>{{ row.d24Text }}</template></td>
            <td class="r hide-sm"><span v-if="row.d7HeatHtml" v-html="row.d7HeatHtml" /><template v-else>{{ row.d7Text }}</template></td>
            <td class="hide-sm" v-html="row.sparkHtml" />
            <td class="r" :data-label="t('common.col_cold_90d')" :data-tip="t('disk.wide_cold_tip')">{{ row.coldText }}</td>
            <td class="r hide-sm">{{ row.filesText }}</td>
            <td class="r sm hide-sm">{{ row.modifiedText }}</td>
            <td class="r sm mut" :data-label="t('common.col_scanned_at')" :data-tip="row.pendingTip">{{ row.scannedText }}</td>
          </template>
        </tr>
      </tbody>
    </table>
  </div>
</template>
