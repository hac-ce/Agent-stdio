<script setup lang="ts">
import { computed } from 'vue'
import { Check, ShieldAlert } from '@lucide/vue'
import type { McpTool } from './api'

const props = defineProps<{ catalog: McpTool[] }>()
const selected = defineModel<string[]>({ required: true })

const groupNames: Record<string, string> = { builtin: '常用工具', sandbox: '代码沙箱' }
const toolText: Record<string, [string, string]> = {
  date_difference: ['日期间隔', '计算两个日期相差多少天'],
  date_add: ['日期推算', '日期加减若干天，并给出星期几'],
  convert_timezone: ['时区换算', '把某地时间换算成另一时区'],
  encode_text: ['编码与哈希', 'Base64 / URL 编解码，SHA-256 哈希'],
  text_diff: ['文本对比', '逐行比较两段文字并给出相似度'],
  json_query: ['JSON 查询', '校验、格式化 JSON，按路径取值'],
  fetch_url: ['读取网页', '读取公网网页或文档，转成纯文字'],
  run_python: ['运行 Python', '在隔离沙箱中执行 Python 脚本'],
  run_shell: ['运行 Shell', '在隔离沙箱中执行 Shell 命令'],
}

function parse(tool: McpTool) {
  const [server, name] = tool.id.slice(4).split('/')
  const [title, summary] = toolText[name] ?? [name, tool.description.split(/(?<=\.)\s/)[0]]
  return { ...tool, server, name, title, summary }
}

const groups = computed(() => {
  const map = new Map<string, ReturnType<typeof parse>[]>()
  for (const tool of props.catalog.map(parse)) map.set(tool.server, [...(map.get(tool.server) ?? []), tool])
  return [...map].map(([server, tools]) => ({ server, label: groupNames[server] ?? server, tools }))
})

const isOn = (id: string) => selected.value.includes(id)
function toggle(id: string) {
  selected.value = isOn(id) ? selected.value.filter(item => item !== id) : [...selected.value, id]
}
function toggleGroup(tools: { id: string }[]) {
  const ids = tools.map(tool => tool.id)
  const all = ids.every(isOn)
  selected.value = all ? selected.value.filter(id => !ids.includes(id)) : [...new Set([...selected.value, ...ids])]
}
</script>

<template>
  <section class="mcp-picker" aria-label="外部工具">
    <header class="mcp-picker-head">
      <span class="field-label">外部工具</span>
      <span class="mcp-count">已选 {{ selected.length }} / {{ catalog.length }}</span>
    </header>
    <div v-for="group in groups" :key="group.server" class="mcp-group">
      <div class="mcp-group-head">
        <span>{{ group.label }}</span>
        <button type="button" @click="toggleGroup(group.tools)">{{ group.tools.every(tool => isOn(tool.id)) ? '清空' : '全选' }}</button>
      </div>
      <div class="mcp-grid">
        <button
          v-for="tool in group.tools" :key="tool.id" type="button" class="mcp-card"
          :class="{ on: isOn(tool.id) }" :aria-pressed="isOn(tool.id)" :title="tool.description"
          @click="toggle(tool.id)"
        >
          <span class="mcp-check"><Check v-if="isOn(tool.id)" :size="11" :stroke-width="3" /></span>
          <span class="mcp-copy">
            <strong>{{ tool.title }}<ShieldAlert v-if="tool.sensitive" class="mcp-guard" :size="12" aria-label="调用前需确认" /></strong>
            <small>{{ tool.summary }}</small>
          </span>
        </button>
      </div>
    </div>
    <p v-if="catalog.some(tool => tool.sensitive)" class="mcp-hint"><ShieldAlert :size="12" /> 带盾牌的工具每次调用前都会请你确认</p>
  </section>
</template>
