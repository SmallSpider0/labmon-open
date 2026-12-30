<script setup lang="ts">
import { onMounted, ref, watch } from "vue";

const props = withDefaults(
  defineProps<{
    html: string;
    morph?: (el: HTMLElement, html: string) => void;
    tag?: string;
    cls?: string;
  }>(),
  {
    tag: "div",
    cls: "",
  },
);

const rootRef = ref<HTMLElement | null>(null);
let lastHtml: string | null = null;

function apply(html: string): void {
  const el = rootRef.value;
  if (!el || html === lastHtml) return;
  if (lastHtml !== null && props.morph) {
    props.morph(el, html);
  } else {
    el.innerHTML = html;
  }
  lastHtml = html;
}

onMounted(() => apply(props.html));
watch(() => props.html, (next) => apply(next));
</script>

<template>
  <span v-if="tag === 'span'" ref="rootRef" :class="cls || undefined" />
  <div v-else ref="rootRef" :class="cls || undefined" />
</template>
