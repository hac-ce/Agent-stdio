<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import DOMPurify from 'dompurify'
import { marked } from 'marked'
import {
  Activity, ArrowDown, BookOpen, Bot as BotIcon, Check, FolderOpen,
  FileText, LogOut, Menu, MessageSquare, Brain, Trash2,
  Plus, RefreshCw, Search, Settings2, ShieldCheck, Sparkles, X, Zap,
} from '@lucide/vue'
import { api, apiUrl, login, type McpTool, type Bot, type Conversation, type KnowledgeDocument, type Message,
  type Memory, type ModelBalance, type ModelSource, type Source, type ToolCall, type User } from './api'

const toolLabels: Record<string, string> = {
  current_time: '时区时间', calculate: '精确计算', convert_units: '单位换算',
  date_difference: '日期计算', web_search: '网页搜索', workspace_file: '工作区文件', remember: '长期记忆',
  bot_review: 'Bot 审阅',
}

const user = ref<User | null>(null)
const username = ref('')
const password = ref('')
const error = ref('')
const busy = ref(false)
const bots = ref<Bot[]>([])
const selectedBot = ref('')
const conversations = ref<Conversation[]>([])
const selectedConversation = ref('')
const messages = ref<Message[]>([])
const documents = ref<KnowledgeDocument[]>([])
const memories = ref<Memory[]>([])
const memoryDraft = ref('')
const sources = ref<Source[]>([])
const toolCalls = ref<ToolCall[]>([])
const pendingTurn = ref<{ id: string; approval?: Awaited<ReturnType<typeof api.turnApproval>> }>()
const modelSources = ref<ModelSource[]>([])
const modelBalance = ref<ModelBalance | null>(null)
const botSearch = ref('')
const conversationSearch = ref('')
const question = ref('')
const progress = ref('')
const preview = ref('')
const previewTitle = ref('')
const inspectorTab = ref<'knowledge' | 'memory' | 'settings'>('knowledge')
const createOpen = ref(false)
const navOpen = ref(false)
const inspectorOpen = ref(false)
const activeView = ref<'overview' | 'chat'>('chat')
const messagesElement = ref<HTMLElement | null>(null)
const composerFileInput = ref<HTMLInputElement | null>(null)
const draft = reactive({
  name: '', systemPrompt: '', defaultModel: '', modelSource: '', mode: 'chat' as 'chat' | 'agent',
  reviewBotId: '', mcpTools: [] as string[],
})
const mcpCatalog = ref<McpTool[]>([])
let events: EventSource | null = null
let monitoredTurn = ''
let monitorPromise: Promise<void> | null = null

const currentBot = computed(() => bots.value.find(bot => bot.id === selectedBot.value) || null)
const visibleBots = computed(() => bots.value.filter(bot => bot.name.toLowerCase().includes(botSearch.value.trim().toLowerCase())))
const visibleConversations = computed(() => conversations.value.filter(conversation =>
  conversation.title.toLowerCase().includes(conversationSearch.value.trim().toLowerCase())))
const modelOptions = computed(() => modelSources.value.find(source => source.id === draft.modelSource)?.models || [])
const selectedModelValue = computed(() => currentBot.value
  ? JSON.stringify([currentBot.value.modelSource, currentBot.value.defaultModel]) : '')

function openBot(botId: string) {
  if (selectedBot.value !== botId) selectedConversation.value = ''
  selectedBot.value = botId
  activeView.value = 'chat'
  navOpen.value = false
}

function openKnowledge() {
  activeView.value = 'chat'
  inspectorTab.value = 'knowledge'
  inspectorOpen.value = true
  navOpen.value = false
}

function openSettings() {
  activeView.value = 'chat'
  inspectorTab.value = 'settings'
  inspectorOpen.value = true
  navOpen.value = false
}

function openFilePicker() { composerFileInput.value?.click() }

async function updateBotQuick(changes: Partial<Bot>) {
  const bot = currentBot.value
  if (!bot || busy.value) return
  busy.value = true; error.value = ''
  try {
    const updated = await api.updateBot(bot.id, {
      ...bot, ...changes, tools: changes.mode === 'chat' ? [] : bot.tools,
    })
    bots.value = bots.value.map(item => item.id === updated.id ? updated : item)
    // Preserve unrelated edits in the settings form while keeping its changed fields current.
    if (selectedBot.value === bot.id) Object.assign(draft, {
      ...(changes.mode ? { mode: updated.mode } : {}),
      ...(changes.modelSource ? { modelSource: updated.modelSource, defaultModel: updated.defaultModel } : {}),
    })
    if (changes.defaultModel || changes.modelSource) await loadModelBalance(updated)
  } catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function changeMode(event: Event) {
  const select = event.target as HTMLSelectElement
  const mode = select.value
  if (mode === 'chat' || mode === 'agent') await updateBotQuick({ mode })
  select.value = currentBot.value?.mode || ''
}

async function changeModel(event: Event) {
  const select = event.target as HTMLSelectElement
  try {
    const [modelSource, defaultModel] = JSON.parse(select.value) as [string, string]
    if (modelSources.value.some(source => source.id === modelSource && source.models.includes(defaultModel)))
      await updateBotQuick({ modelSource, defaultModel })
  } catch { setError(new Error('模型选择无效，请重试')) }
  select.value = selectedModelValue.value
}

function startNewConversation() {
  if (!currentBot.value || busy.value) return
  selectedConversation.value = ''
  question.value = ''
  activeView.value = 'chat'
  navOpen.value = false
}

function setError(value: unknown) { error.value = value instanceof Error ? value.message : String(value) }
function scrollToBottom() { void nextTick(() => messagesElement.value?.scrollTo({ top: messagesElement.value.scrollHeight, behavior: 'smooth' })) }
function renderMarkdown(content: string) { return DOMPurify.sanitize(marked.parse(content) as string) }
function toolLabel(name: string) {
  const mcp = name.match(/^mcp_([a-z0-9_-]+?)__(.+)$/)
  return toolLabels[name] || (mcp ? `MCP · ${mcp[1]}/${mcp[2]}` : name)
}

async function reloadBots() {
  bots.value = await api.bots()
  if (!bots.value.some(bot => bot.id === selectedBot.value)) selectedBot.value = bots.value[0]?.id || ''
  if (selectedBot.value) syncDraft(currentBot.value)
}

function syncDraft(bot: Bot | null) {
  Object.assign(draft, bot ? {
    name: bot.name, systemPrompt: bot.systemPrompt, defaultModel: bot.defaultModel,
    modelSource: bot.modelSource, mode: bot.mode, reviewBotId: bot.reviewBotId || '',
    mcpTools: bot.tools.filter(tool => tool.startsWith('mcp:')),
  } : {
    name: '', systemPrompt: '请准确回答；使用知识库时标注来源。',
    defaultModel: modelSources.value[0]?.models[0] || '', modelSource: modelSources.value[0]?.id || 'account_pool',
    mode: 'chat', reviewBotId: '', mcpTools: [],
  })
}

async function loadSession() {
  user.value = await api.me()
    const saved = localStorage.getItem(`bot-selection:${user.value.id}`)
  let selection: { botId: string; conversationId: string } | null = null
  try { selection = saved ? JSON.parse(saved) : null } catch { /* ignore invalid local selection */ }
  modelSources.value = await api.sources()
  mcpCatalog.value = await api.mcpTools().catch(() => [])
  await reloadBots()
  if (selection && bots.value.some(bot => bot.id === selection.botId)) {
    selectedBot.value = selection.botId
    await loadConversations(selection.botId)
    if (conversations.value.some(conversation => conversation.id === selection.conversationId))
      selectedConversation.value = selection.conversationId
  }
  await loadModelBalance()
}

async function loadModelBalance(bot = currentBot.value) {
  if (!bot) { modelBalance.value = null; return }
  try { modelBalance.value = await api.balance(bot.modelSource, bot.defaultModel) }
  catch { modelBalance.value = { isAvailable: false, balances: [], message: '暂不可用' } }
}

async function signIn() {
  busy.value = true; error.value = ''
  try { await login(username.value, password.value); password.value = ''; await loadSession() }
  catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function signOut() {
  busy.value = true
  try {
    await api.logout()
    if (user.value) localStorage.removeItem(`bot-selection:${user.value.id}`)
    user.value = null; bots.value = []; selectedBot.value = ''; selectedConversation.value = ''
  }
  catch (cause) { setError(cause) }
  finally { busy.value = false }
}

function startCreateBot() {
  syncDraft(null); createOpen.value = true; navOpen.value = false
}

async function createBot() {
  if (!draft.name.trim() || !draft.defaultModel) return
  busy.value = true; error.value = ''
  try {
    const bot = await api.createBot({ ...draft, name: draft.name.trim(), systemPrompt: draft.systemPrompt, tools: draft.mode === 'agent' ? draft.mcpTools : [] })
    createOpen.value = false
    await reloadBots()
    selectedBot.value = bot.id
    activeView.value = 'chat'
    inspectorTab.value = 'settings'
  } catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function removeBot(bot: Bot) {
  if (busy.value || !window.confirm(`删除 Bot「${bot.name}」及其会话和知识库？此操作无法撤销。`)) return
  busy.value = true; error.value = ''
  try {
    await api.deleteBot(bot.id)
    if (selectedBot.value === bot.id) {
      selectedBot.value = ''
      selectedConversation.value = ''
      conversations.value = []; messages.value = []; documents.value = []
    }
    await reloadBots()
  } catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function saveBot() {
  if (!selectedBot.value || !draft.name.trim() || !draft.defaultModel) return
  busy.value = true; error.value = ''
  try {
    const updated = await api.updateBot(selectedBot.value, { ...draft, name: draft.name.trim(), tools: draft.mode === 'agent' ? draft.mcpTools : [] })
    bots.value = bots.value.map(bot => bot.id === updated.id ? updated : bot)
    syncDraft(updated)
    await loadModelBalance(updated)
  } catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function loadConversations(botId = selectedBot.value) {
  if (!botId) { conversations.value = []; selectedConversation.value = ''; return }
  const result = await api.conversations(botId)
  if (selectedBot.value !== botId) return
  conversations.value = result
  if (selectedConversation.value && !conversations.value.some(item => item.id === selectedConversation.value))
    selectedConversation.value = ''
}

async function loadDocuments(botId = selectedBot.value) {
  if (!botId) { documents.value = []; return }
  const result = await api.documents(botId)
  if (selectedBot.value === botId) documents.value = result
}

async function loadMemories(botId = selectedBot.value) {
  if (!botId) { memories.value = []; return }
  const result = await api.memories(botId)
  if (selectedBot.value === botId) memories.value = result
}

async function addMemory() {
  const content = memoryDraft.value.trim()
  if (!selectedBot.value || !content || busy.value) return
  busy.value = true; error.value = ''
  try { await api.addMemory(selectedBot.value, content); memoryDraft.value = ''; await loadMemories() }
  catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function removeMemory(id: string) {
  if (!selectedBot.value || busy.value || !window.confirm('删除这条记忆？')) return
  busy.value = true; error.value = ''
  try { await api.removeMemory(selectedBot.value, id); await loadMemories() }
  catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function createConversation() {
  if (!selectedBot.value || busy.value) return
  const botId = selectedBot.value
  busy.value = true; error.value = ''
  try {
    const conversation = await api.createConversation(botId)
    await loadConversations(botId)
    if (selectedBot.value !== botId) return
    selectedConversation.value = conversation.id
    activeView.value = 'chat'
    navOpen.value = false
  } catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function removeConversation(conversation: Conversation) {
  const botId = selectedBot.value
  if (!botId || busy.value || !window.confirm(`删除会话「${conversation.title || '新对话'}」及其中的消息？此操作无法撤销。`)) return
  busy.value = true; error.value = ''
  try {
    await api.deleteConversation(botId, conversation.id)
    if (selectedConversation.value === conversation.id) {
      events?.close(); events = null
      selectedConversation.value = ''
      messages.value = []; sources.value = []; toolCalls.value = []; progress.value = ''
    }
    await loadConversations(botId)
  } catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function upload(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || !selectedBot.value) return
  busy.value = true; error.value = ''; progress.value = '正在解析并建立索引…'
  try { await api.upload(selectedBot.value, file); await loadDocuments(); progress.value = '导入完成' }
  catch (cause) { setError(cause); progress.value = '' }
  finally { busy.value = false; input.value = '' }
}

async function replaceUpload(event: Event, documentId: string) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || !selectedBot.value) return
  busy.value = true; error.value = ''; progress.value = '正在替换文档索引…'
  try { await api.replaceDocument(selectedBot.value, documentId, file); await loadDocuments(); progress.value = '替换完成' }
  catch (cause) { setError(cause); progress.value = '' }
  finally { busy.value = false; input.value = '' }
}

async function removeDocument(documentId: string) {
  if (!selectedBot.value || busy.value || !window.confirm('删除这份文档及其检索片段？')) return
  busy.value = true
  try { await api.removeDocument(selectedBot.value, documentId); await loadDocuments() }
  catch (cause) { setError(cause) }
  finally { busy.value = false }
}

async function showChunk(source: Source) {
  try {
    const chunk = await api.chunk(selectedBot.value, source.documentId, source.ordinal)
    previewTitle.value = `${source.name} · 片段 ${source.ordinal}`
    preview.value = chunk.text
  } catch (cause) { setError(cause) }
}

async function send() {
  const text = question.value.trim()
  if (!text || !selectedBot.value || busy.value || pendingTurn.value) return
  const botId = selectedBot.value
  busy.value = true; error.value = ''; progress.value = '正在等待模型…'; sources.value = []; toolCalls.value = []
  question.value = ''
  let conversationId = selectedConversation.value
  try {
    if (!conversationId) {
      const conversation = await api.createConversation(botId)
      conversationId = conversation.id
      if (selectedBot.value !== botId) return
      selectedConversation.value = conversationId
      await loadConversations(botId)
    }
    const turn = await api.chat(botId, conversationId, text)
    await reloadMessages(botId, conversationId)
    await monitorTurn(botId, conversationId, turn.id)
  } catch (cause) {
    setError(cause)
    question.value = text
    if (selectedBot.value === botId && selectedConversation.value === conversationId) progress.value = ''
  }
  finally { if (!monitoredTurn) busy.value = false }
}

async function showPendingTurn(botId: string, conversationId: string, turnId: string, status: string) {
  const approval = status === 'awaiting_approval' ? await api.turnApproval(botId, conversationId, turnId) : undefined
  if (selectedBot.value === botId && selectedConversation.value === conversationId)
    pendingTurn.value = { id: turnId, approval }
}

async function continuePending(decision: { approvalId?: string; approved?: boolean; abandon?: boolean }) {
  const active = pendingTurn.value
  const bot = selectedBot.value
  const conversation = selectedConversation.value
  if (!active || busy.value) return
  busy.value = true
  try {
    await api.continueTurn(bot, conversation, active.id, decision)
    if (selectedBot.value !== bot || selectedConversation.value !== conversation) return
    pendingTurn.value = undefined
    if (!decision.abandon) await monitorTurn(bot, conversation, active.id)
  } catch (cause) { setError(cause) }
  finally { if (!monitoredTurn) busy.value = false }
}

function monitorTurn(botId: string, conversationId: string, turnId: string): Promise<void> {
  const key = `${botId}:${conversationId}:${turnId}`
  if (monitoredTurn === key && monitorPromise) return monitorPromise
  monitoredTurn = key
  busy.value = true
  progress.value = '正在等待模型…'
  const promise = (async () => {
    try {
      for (let attempt = 0; attempt < 300; attempt++) {
        if (selectedBot.value !== botId || selectedConversation.value !== conversationId) return
        const state = await api.turn(botId, conversationId, turnId)
        if (state.status === 'awaiting_approval' || state.status === 'interrupted') {
          await showPendingTurn(botId, conversationId, turnId, state.status)
          return
        }
        if (state.status === 'done' || state.status === 'error') {
          await reloadMessages(botId, conversationId)
          const [turnSources, calls] = await Promise.all([
            api.turnSources(botId, conversationId, turnId),
            api.toolCalls(botId, conversationId, turnId),
          ])
          if (calls.some(call => call.name === 'remember' && call.ok)) await loadMemories(botId)
          if (selectedBot.value === botId && selectedConversation.value === conversationId) {
            sources.value = turnSources; toolCalls.value = calls
            if (state.status === 'error') setError(new Error(state.error || 'Agent 回答失败'))
          }
          return
        }
        await new Promise(resolve => setTimeout(resolve, 500))
      }
      if (selectedBot.value === botId && selectedConversation.value === conversationId)
        setError(new Error('等待回答超时；稍后刷新会话查看结果'))
    } catch (cause) {
      if (selectedBot.value === botId && selectedConversation.value === conversationId) setError(cause)
    } finally {
      if (monitoredTurn === key) {
        monitoredTurn = ''; monitorPromise = null
        busy.value = false; progress.value = ''
      }
    }
  })()
  monitorPromise = promise
  return promise
}

function onComposerKeydown(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); void send() }
}

watch(selectedBot, async botId => {
  error.value = ''; progress.value = ''; toolCalls.value = []; sources.value = []; conversationSearch.value = ''
  syncDraft(currentBot.value)
  void loadModelBalance(currentBot.value)
  try { await Promise.all([loadConversations(botId), loadDocuments(botId), loadMemories(botId)]) }
  catch (cause) { setError(cause) }
})

watch([selectedBot, selectedConversation], ([botId, conversationId]) => {
  if (user.value) localStorage.setItem(`bot-selection:${user.value.id}`, JSON.stringify({ botId, conversationId }))
})

watch(() => draft.modelSource, source => {
  const models = modelSources.value.find(item => item.id === source)?.models || []
  if (!models.includes(draft.defaultModel)) draft.defaultModel = models[0] || ''
})

watch(selectedConversation, async conversationId => {
  events?.close(); events = null; messages.value = []; progress.value = ''; sources.value = []; toolCalls.value = []; pendingTurn.value = undefined
  const botId = selectedBot.value
  if (!botId || !conversationId) return
  try { await reloadMessages(botId, conversationId) } catch (cause) { setError(cause) }
  if (selectedBot.value !== botId || selectedConversation.value !== conversationId) return
  events = new EventSource(apiUrl(`/api/bot-data/bots/${encodeURIComponent(botId)}/conversations/${encodeURIComponent(conversationId)}/events`), { withCredentials: true })
  events.addEventListener('history', () => {
    void Promise.all([reloadMessages(botId, conversationId), loadConversations(botId)]).then(scrollToBottom).catch(setError)
  })
  try {
    const latest = await api.latestTurn(botId, conversationId)
    if (selectedBot.value !== botId || selectedConversation.value !== conversationId || !latest) return
    if (latest.status === 'queued' || latest.status === 'running') void monitorTurn(botId, conversationId, latest.id)
    else if (latest.status === 'awaiting_approval' || latest.status === 'interrupted')
      await showPendingTurn(botId, conversationId, latest.id, latest.status)
    else if (latest.status === 'done') {
      const [turnSources, calls] = await Promise.all([
        api.turnSources(botId, conversationId, latest.id),
        api.toolCalls(botId, conversationId, latest.id),
      ])
      if (selectedBot.value === botId && selectedConversation.value === conversationId) {
        sources.value = turnSources; toolCalls.value = calls
      }
    }
  } catch (cause) { setError(cause) }
})

async function reloadMessages(botId = selectedBot.value, conversationId = selectedConversation.value) {
  if (!botId || !conversationId) return
  const result = await api.messages(botId, conversationId)
  if (selectedBot.value === botId && selectedConversation.value === conversationId) {
    messages.value = result
    scrollToBottom()
  }
}

onMounted(() => { void loadSession().catch(cause => { if (user.value) setError(cause) }) })
onBeforeUnmount(() => events?.close())
</script>

<template>
  <main v-if="!user" class="login-screen">
    <section class="login-brand">
      <div class="brand-mark"><BotIcon :size="23" /></div>
      <div><strong>Bot Studio</strong></div>
      <div class="login-orbit"><div class="orbit-core"><Sparkles :size="30" /></div><span class="orbit-line orbit-line-a"></span><span class="orbit-line orbit-line-b"></span></div>
    </section>
    <form class="login-panel" @submit.prevent="signIn">
      <h1>登录工作区</h1>
      <label>用户名<input v-model="username" autocomplete="username" required></label>
      <label>密码<input v-model="password" type="password" autocomplete="current-password" required></label>
      <button class="primary-button login-submit" :disabled="busy"><span>{{ busy ? '正在登录…' : '登录' }}</span><ArrowDown v-if="!busy" :size="16" class="rotate-45" /></button>
      <p v-if="error" class="inline-error">{{ error }}</p>
    </form>
  </main>

  <div v-else class="workspace" :class="{ 'overview-layout': activeView === 'overview' }">
    <header class="topbar">
      <button class="icon-button mobile-only" aria-label="打开导航" title="打开导航" @click="navOpen = true"><Menu :size="18" /></button>
      <div class="topbar-brand"><div class="brand-mark small"><BotIcon :size="17" /></div><span class="brand-copy"><strong>Bot Studio</strong><small>YOUR WORKSPACE</small></span></div>
      <nav class="topbar-nav" aria-label="主导航">
        <button :class="{ active: activeView === 'chat' }" @click="activeView = 'chat'">对话</button>
        <button :class="{ active: activeView === 'overview' }" @click="activeView = 'overview'">工作区</button>
      </nav>
      <div class="topbar-right">
        <div class="user-menu"><span class="avatar">{{ user.username.slice(0, 1).toUpperCase() }}</span><span class="username">{{ user.username }}</span><span class="role-label">{{ user.role }}</span></div>
        <button class="icon-button" title="退出登录" aria-label="退出登录" :disabled="busy" @click="signOut"><LogOut :size="17" /></button>
      </div>
    </header>

    <aside class="sidebar" :class="{ 'drawer-open': navOpen }">
      <div class="sidebar-mobile-head"><strong>工作区</strong><button class="icon-button" aria-label="关闭导航" @click="navOpen = false"><X :size="18" /></button></div>
      <button class="new-bot-button new-conversation-button" :disabled="!currentBot || busy" @click="startNewConversation"><Plus :size="16" /> 新会话</button>
      <nav class="sidebar-main-nav" aria-label="工作区导航">
        <button @click="openKnowledge"><FolderOpen :size="17" /> 文档知识库</button>
      </nav>
      <div class="sidebar-section-head bot-section-heading"><span>我的 Bot</span><button class="small-icon-button" type="button" aria-label="新建 Bot" title="新建 Bot" @click="startCreateBot"><Plus :size="15" /></button></div>
      <label class="search-field"><Search :size="15" /><input v-model="botSearch" placeholder="搜索 Bot"></label>
      <div class="bot-list">
        <div v-for="bot in visibleBots" :key="bot.id" class="sidebar-row">
          <button class="bot-entry" :class="{ active: selectedBot === bot.id && activeView === 'chat' }" @click="openBot(bot.id)">
            <span class="bot-avatar" :class="bot.mode"><BotIcon :size="17" /></span>
            <span class="bot-entry-copy"><strong>{{ bot.name }}</strong><small>{{ bot.mode === 'agent' ? 'Agent' : '聊天' }}<span>·</span>{{ bot.defaultModel }}</small></span>
            <span class="active-dot" v-if="selectedBot === bot.id"></span>
          </button>
          <button class="sidebar-delete" type="button" :disabled="busy" :aria-label="`删除 ${bot.name}`" title="删除 Bot" @click="removeBot(bot)"><X :size="14" /></button>
        </div>
        <div v-if="!visibleBots.length" class="list-empty">{{ bots.length ? '没有匹配的 Bot' : '还没有 Bot' }}</div>
      </div>
      <div class="sidebar-rule"></div>
      <div class="sidebar-section-head conversation-heading"><span>会话记录</span><button class="small-icon-button" :disabled="!selectedBot || busy" aria-label="新建会话" title="新建会话" @click="startNewConversation"><Plus :size="16" /></button></div>
      <label class="search-field conversation-search"><Search :size="15" /><input v-model="conversationSearch" placeholder="搜索会话"></label>
      <div class="conversation-list">
        <div v-for="conversation in visibleConversations" :key="conversation.id" class="sidebar-row">
          <button class="conversation-entry" :class="{ active: selectedConversation === conversation.id && activeView === 'chat' }" @click="selectedConversation = conversation.id; activeView = 'chat'; navOpen = false">
            <MessageSquare :size="15" /><span>{{ conversation.title || '新对话' }}</span>
          </button>
          <button class="sidebar-delete" type="button" :disabled="busy" :aria-label="`删除会话 ${conversation.title || '新对话'}`" title="删除会话" @click="removeConversation(conversation)"><X :size="14" /></button>
        </div>
        <div v-if="selectedBot && !visibleConversations.length" class="list-empty">暂无会话</div>
        <div v-if="!selectedBot" class="list-empty">先选择一个 Bot</div>
      </div>
      <div class="sidebar-account"><span class="avatar">{{ user.username.slice(0, 1).toUpperCase() }}</span><span>{{ user.username }}</span><button class="small-icon-button" title="退出登录" aria-label="退出登录" :disabled="busy" @click="signOut"><LogOut :size="15" /></button></div>
    </aside>

    <main v-if="activeView === 'overview'" class="overview-area">
      <div class="overview-content">
        <div class="overview-heading"><h1>我的 Bot <span class="overview-count">{{ bots.length }}</span></h1><button class="overview-create" @click="startCreateBot"><Plus :size="17" /> 新建 Bot</button></div>
        <div v-if="bots.length" class="overview-bot-grid">
          <button v-for="bot in bots" :key="bot.id" class="overview-bot-card" @click="openBot(bot.id)"><span class="overview-card-icon"><component :is="bot.mode === 'agent' ? Sparkles : BotIcon" :size="22" /></span><strong>{{ bot.name }}</strong><small>{{ bot.mode === 'agent' ? 'Agent' : '聊天' }}</small><span class="overview-card-bottom"><span>{{ bot.defaultModel }}</span><ArrowDown :size="16" /></span></button>
        </div>
        <div v-else class="overview-empty"><BotIcon :size="28" /><h2>暂无 Bot</h2><button class="primary-button" @click="startCreateBot"><Plus :size="16" /> 新建 Bot</button></div>
      </div>
    </main>

    <main v-else class="chat-area" :class="{ 'is-empty-chat': currentBot && (!selectedConversation || !messages.length) && !busy }">
      <div class="chat-header">
        <div class="chat-title-wrap">
          <div class="chat-bot-mark"><BotIcon :size="19" /></div>
          <div class="chat-title-copy"><strong>{{ currentBot?.name || '选择一个 Bot' }}</strong></div>
          <span v-if="currentBot && modelBalance?.isAvailable && modelBalance.balances.length" class="balance-chip" title="账户余额">{{ modelBalance.balances.map(item => `${item.totalBalance} ${item.currency}`).join(' · ') }}</span>
        </div>
        <div class="chat-header-actions">
          <button v-if="currentBot" class="header-action" @click="openSettings"><Settings2 :size="16" /><span>Bot 设置</span></button>
          <button class="icon-button mobile-only" title="打开详情" aria-label="打开详情" @click="inspectorOpen = true"><BookOpen :size="17" /></button>
        </div>
      </div>

      <template v-if="currentBot">
        <div ref="messagesElement" class="messages-scroll">
          <div v-if="(!selectedConversation || !messages.length) && !busy" class="welcome-state">
            <h1><Sparkles :size="28" /> 有什么可以帮你？</h1>
          </div>
          <div v-else class="message-list">
            <article v-for="message in messages" :key="message.id" class="message-row" :class="message.role">
              <div v-if="message.role !== 'user'" class="message-avatar"><BotIcon :size="16" /></div>
              <div class="message-content-wrap">
                <div class="message-meta"><strong>{{ message.role === 'user' ? '你' : currentBot?.name || 'Bot' }}</strong></div>
                <div v-if="message.role === 'user'" class="message-bubble user-bubble"><p>{{ message.content }}</p></div>
                <div v-else class="assistant-content markdown-content" v-html="renderMarkdown(message.content)"></div>
              </div>
              <div v-if="message.role === 'user'" class="user-avatar">{{ user.username.slice(0, 1).toUpperCase() }}</div>
            </article>
            <div v-if="progress" class="thinking-row"><span class="thinking-dots"><i></i><i></i><i></i></span><span>{{ progress }}</span></div>
            <section v-if="pendingTurn" class="activity-log">
              <template v-if="pendingTurn.approval">
                <div class="activity-heading"><strong>确认操作</strong></div>
                <div v-for="(operation, index) in pendingTurn.approval.actions" :key="index" class="activity-item">
                  <span>{{ operation.action === 'mkdir' ? '创建目录' : operation.action === 'mcp' ? '调用外部工具' : '写入文件' }}</span><code>{{ operation.path }}</code>
                  <small v-if="operation.arguments" class="approval-arguments">{{ operation.arguments }}</small>
                </div>
                <button type="button" class="primary-button" :disabled="busy" @click="continuePending({ approvalId: pendingTurn.approval.id, approved: true })">允许</button>
                <button type="button" class="composer-text-button" :disabled="busy" @click="continuePending({ approvalId: pendingTurn.approval.id, approved: false })">拒绝</button>
              </template>
              <template v-else>
                <div class="activity-heading"><strong>执行中断</strong></div>
                <button type="button" class="primary-button" :disabled="busy" @click="continuePending({})">继续执行</button>
                <button type="button" class="composer-text-button" :disabled="busy" @click="continuePending({ abandon: true })">结束回合</button>
              </template>
            </section>
            <section v-if="toolCalls.length" class="activity-log">
              <div class="activity-heading"><Activity :size="14" /><strong>执行记录</strong></div>
              <div v-for="call in toolCalls" :key="call.id" class="activity-item"><span class="activity-check" :class="{ failed: !call.ok }"><Check v-if="call.ok" :size="12" /><X v-else :size="12" /></span><span>{{ toolLabel(call.name) }}</span><small>{{ call.ok ? '已完成' : '失败' }}</small></div>
            </section>
            <section v-if="sources.length" class="source-panel">
              <div class="source-heading"><BookOpen :size="14" /><strong>知识来源</strong><span>{{ sources.length }}</span></div>
              <button v-for="source in sources" :key="source.label" class="source-row" @click="showChunk(source)"><span class="source-label">{{ source.label }}</span><span class="source-copy"><strong>{{ source.name }}</strong><small>片段 {{ source.ordinal }}</small></span><FileText :size="15" /></button>
            </section>
          </div>
        </div>
        <div class="composer-wrap">
          <div class="composer-meta"><label class="composer-select"><Sparkles :size="15" /><select :value="currentBot.mode" :disabled="busy" aria-label="切换运行模式" title="切换运行模式" @change="changeMode"><option value="agent">Agent</option><option value="chat">聊天</option></select></label></div>
          <form class="composer" @submit.prevent="send">
            <textarea v-model="question" :disabled="busy || !!pendingTurn" rows="1" placeholder="输入消息…" @keydown="onComposerKeydown"></textarea>
            <div class="composer-toolbar"><div class="composer-context"><input ref="composerFileInput" class="composer-file-input" type="file" accept=".txt,.md,.csv,.json,.pdf,.docx" :disabled="busy" @change="upload"><button type="button" class="composer-tool-button" title="导入文档" aria-label="导入文档" :disabled="busy" @click="openFilePicker"><Plus :size="16" /></button><button type="button" class="composer-text-button" @click="openKnowledge"><BookOpen :size="13" /> 文档{{ documents.length ? ` · ${documents.length}` : '' }}</button></div><div class="composer-end"><label class="composer-model-select"><select :value="selectedModelValue" :disabled="busy" aria-label="切换模型" title="切换模型" @change="changeModel"><optgroup v-for="source in modelSources" :key="source.id" :label="source.id"><option v-for="model in source.models" :key="model" :value="JSON.stringify([source.id, model])">{{ model }}</option></optgroup></select></label><button class="send-button" :disabled="busy || !question.trim()" aria-label="发送消息" title="发送消息"><ArrowDown :size="18" /></button></div></div>
          </form>
        </div>
      </template>
      <div v-else class="no-conversation"><div class="empty-orbit"><MessageSquare :size="24" /></div><h2>{{ currentBot ? '还没有打开的会话' : '先选择一个 Bot' }}</h2><button v-if="currentBot" class="primary-button" @click="createConversation"><Plus :size="16" /> 新建会话</button><button v-else class="primary-button" @click="startCreateBot"><Plus :size="16" /> 新建 Bot</button></div>
    </main>

    <aside v-if="activeView === 'chat'" class="inspector" :class="{ 'drawer-open': inspectorOpen }">
      <div class="inspector-mobile-head"><strong>{{ inspectorTab === 'knowledge' ? '知识库' : inspectorTab === 'memory' ? '长期记忆' : 'Bot 设置' }}</strong><button class="icon-button" aria-label="关闭详情" @click="inspectorOpen = false"><X :size="18" /></button></div>
      <button class="inspector-close" type="button" title="关闭侧栏" aria-label="关闭侧栏" @click="inspectorOpen = false"><X :size="17" /></button>
      <div class="inspector-tabs"><button :class="{ active: inspectorTab === 'knowledge' }" @click="inspectorTab = 'knowledge'"><BookOpen :size="15" /> 知识库</button><button :class="{ active: inspectorTab === 'memory' }" @click="inspectorTab = 'memory'; void loadMemories()"><Brain :size="15" /> 记忆</button><button :class="{ active: inspectorTab === 'settings' }" @click="inspectorTab = 'settings'"><Settings2 :size="15" /> 设置</button></div>
      <template v-if="inspectorTab === 'knowledge'">
        <div class="panel-heading"><div><h2>知识库</h2></div><span class="count-pill">{{ documents.length }}</span></div>
        <label class="dropzone" :class="{ disabled: !selectedBot || busy }"><input type="file" accept=".txt,.md,.csv,.json,.pdf,.docx" :disabled="!selectedBot || busy" @change="upload"><span class="upload-icon"><Plus :size="19" /></span><strong>上传文档</strong></label>
        <div v-if="progress && !selectedConversation" class="panel-progress">{{ progress }}</div>
        <div class="document-list">
          <article v-for="doc in documents" :key="doc.id" class="document-card">
            <div class="document-icon"><FileText :size="17" /></div><div class="document-copy"><strong :title="doc.name">{{ doc.name }}</strong><small>{{ doc.chunks }} 个片段</small></div>
            <div class="document-actions"><label class="small-icon-button" title="替换文档" aria-label="替换文档"><input type="file" accept=".txt,.md,.csv,.json,.pdf,.docx" :disabled="busy" @change="replaceUpload($event, doc.id)"><RefreshCw :size="15" /></label><button class="small-icon-button danger-hover" title="删除文档" aria-label="删除文档" :disabled="busy" @click="removeDocument(doc.id)"><X :size="15" /></button></div>
            <span class="document-model">{{ doc.embeddingModel }}</span>
          </article>
          <div v-if="selectedBot && !documents.length" class="empty-panel"><BookOpen :size="21" /><strong>暂无文档</strong></div>
          <div v-if="!selectedBot" class="empty-panel"><BotIcon :size="21" /><strong>选择一个 Bot</strong></div>
        </div>
      </template>
      <template v-else-if="inspectorTab === 'memory'">
        <div class="panel-heading"><div><h2>长期记忆</h2></div><span class="count-pill">{{ memories.length }}</span></div>
        <form v-if="selectedBot" class="memory-form" @submit.prevent="addMemory"><textarea v-model="memoryDraft" rows="3" maxlength="1000" aria-label="记忆内容" placeholder="写下需要跨会话保留的信息"></textarea><button class="primary-button" :disabled="busy || !memoryDraft.trim()"><Plus :size="15" /> 保存</button></form>
        <div class="memory-list"><article v-for="memory in memories" :key="memory.id" class="memory-item"><p>{{ memory.content }}</p><button class="small-icon-button danger-hover" type="button" title="删除记忆" aria-label="删除记忆" :disabled="busy" @click="removeMemory(memory.id)"><Trash2 :size="15" /></button></article><div v-if="selectedBot && !memories.length" class="empty-panel"><Brain :size="21" /><strong>暂无记忆</strong></div><div v-if="!selectedBot" class="empty-panel"><BotIcon :size="21" /><strong>选择一个 Bot</strong></div></div>
      </template>
      <template v-else>
        <div class="panel-heading"><div><h2>Bot 设置</h2></div><span v-if="currentBot" class="mode-badge" :class="draft.mode">{{ draft.mode === 'agent' ? 'Agent' : '聊天' }}</span></div>
        <form v-if="currentBot" class="settings-form" @submit.prevent="saveBot">
          <label>名称<input v-model="draft.name" maxlength="60" required></label>
          <label>模型来源<select v-model="draft.modelSource"><option v-for="source in modelSources" :key="source.id" :value="source.id">{{ source.id }}</option></select></label>
          <label>默认模型<select v-model="draft.defaultModel" required><option v-for="model in modelOptions" :key="model" :value="model">{{ model }}</option></select></label>
          <label>审阅 Bot<select v-model="draft.reviewBotId">
            <option value="">不启用审阅</option>
            <option v-for="bot in bots.filter(item => item.id !== currentBot?.id && item.defaultModel)" :key="bot.id" :value="bot.id">{{ bot.name }}</option>
          </select></label>
          <div class="field-label">运行模式</div>
          <div class="mode-switch"><button type="button" :class="{ active: draft.mode === 'chat' }" @click="draft.mode = 'chat'"><MessageSquare :size="15" /> 纯聊天</button><button type="button" :class="{ active: draft.mode === 'agent' }" @click="draft.mode = 'agent'"><Zap :size="15" /> Agent</button></div>
          <fieldset v-if="draft.mode === 'agent' && mcpCatalog.length" class="mcp-tools">
            <legend class="field-label">外部工具（MCP）</legend>
            <label v-for="tool in mcpCatalog" :key="tool.id" class="mcp-tool" :title="tool.description">
              <input v-model="draft.mcpTools" type="checkbox" :value="tool.id">
              <span><code>{{ tool.id.slice(4) }}</code><small>{{ tool.description }}</small></span>
              <em v-if="tool.sensitive">需确认</em>
            </label>
          </fieldset>
          <label>系统提示词<textarea v-model="draft.systemPrompt" rows="5" maxlength="32000"></textarea></label>
          <button class="primary-button save-button" :disabled="busy || !draft.name.trim() || !draft.defaultModel"><Check :size="16" /> 保存设置</button>
        </form>
        <div v-else class="empty-panel settings-empty"><Settings2 :size="21" /><strong>选择一个 Bot</strong></div>
      </template>
    </aside>

    <div v-if="navOpen || inspectorOpen" class="mobile-scrim" @click="navOpen = false; inspectorOpen = false"></div>
    <div v-if="error" class="toast-error"><span>{{ error }}</span><button class="small-icon-button" aria-label="关闭错误提示" @click="error = ''"><X :size="15" /></button></div>

    <div v-if="createOpen" class="modal-backdrop" @click.self="createOpen = false">
      <form class="create-dialog" role="dialog" aria-modal="true" aria-labelledby="create-bot-title" @submit.prevent="createBot" @keydown.esc="createOpen = false">
        <header><div><div class="dialog-icon"><BotIcon :size="19" /></div><h2 id="create-bot-title">新建 Bot</h2></div><button type="button" class="icon-button" aria-label="关闭" @click="createOpen = false"><X :size="18" /></button></header>
        <label>名称<input v-model="draft.name" autofocus maxlength="60" placeholder="例如：研究助手" required></label>
        <div class="form-row"><label>模型来源<select v-model="draft.modelSource"><option v-for="source in modelSources" :key="source.id" :value="source.id">{{ source.id }}</option></select></label><label>默认模型<select v-model="draft.defaultModel" required><option v-for="model in modelOptions" :key="model" :value="model">{{ model }}</option></select></label></div>
        <div class="field-label">运行模式</div><div class="mode-switch"><button type="button" :class="{ active: draft.mode === 'chat' }" @click="draft.mode = 'chat'"><MessageSquare :size="15" /> 纯聊天</button><button type="button" :class="{ active: draft.mode === 'agent' }" @click="draft.mode = 'agent'"><Zap :size="15" /> Agent</button></div>
        <label>系统提示词<textarea v-model="draft.systemPrompt" rows="4" maxlength="32000"></textarea></label>
        <footer><button type="button" class="secondary-button" @click="createOpen = false">取消</button><button class="primary-button" :disabled="busy || !draft.name.trim() || !draft.defaultModel"><Plus :size="15" /> 创建 Bot</button></footer>
      </form>
    </div>

    <div v-if="preview" class="modal-backdrop" @click.self="preview = ''"><section class="preview-dialog" role="dialog" aria-modal="true" :aria-label="previewTitle" @keydown.esc="preview = ''"><header><div><FileText :size="18" /><strong>{{ previewTitle }}</strong></div><button class="icon-button" aria-label="关闭" @click="preview = ''"><X :size="18" /></button></header><pre>{{ preview }}</pre></section></div>
  </div>
</template>
