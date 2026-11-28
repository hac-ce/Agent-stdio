<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api, login, type Bot, type Conversation, type KnowledgeDocument, type Message, type ModelSource, type Source, type User } from './api'

const user=ref<User|null>(null), username=ref(''), password=ref(''), error=ref(''), busy=ref(false)
const bots=ref<Bot[]>([]), selectedBot=ref(''), conversations=ref<Conversation[]>([]), selectedConversation=ref('')
const messages=ref<Message[]>([]), documents=ref<KnowledgeDocument[]>([]), sources=ref<Source[]>([]), modelSources=ref<ModelSource[]>([])
const botName=ref(''), botModel=ref(''), botSource=ref('account_pool'), botMode=ref<'chat'|'agent'>('chat'), question=ref(''), progress=ref('')
const preview=ref(''), previewTitle=ref('')
let events: EventSource|null=null
function showError(value: unknown) { error.value=value instanceof Error?value.message:String(value) }
async function reloadBots() { bots.value=await api.bots(); if(!bots.value.some(item=>item.id===selectedBot.value)) selectedBot.value=bots.value[0]?.id||'' }
async function reloadMessages() { if(selectedBot.value&&selectedConversation.value) messages.value=await api.messages(selectedBot.value,selectedConversation.value) }
async function loadSession() {
  user.value=await api.me()
  modelSources.value=await api.sources()
  botModel.value=modelSources.value[0]?.models[0]||''
  botSource.value=modelSources.value[0]?.id||'account_pool'
  await reloadBots()
}
async function signIn() { busy.value=true;error.value='';try { await login(username.value,password.value); password.value='';await loadSession() }catch(e){showError(e)}finally{busy.value=false} }
async function createBot() { if(!botName.value.trim())return;busy.value=true;error.value='';try {
  const bot=await api.createBot({name:botName.value.trim(),systemPrompt:'请准确回答，并标注使用的文档来源。',defaultModel:botModel.value,modelSource:botSource.value,mode:botMode.value,tools:botMode.value==='agent'?['calculate','current_time']:[]})
  botName.value='';await reloadBots();selectedBot.value=bot.id
}catch(e){showError(e)}finally{busy.value=false} }
async function createConversation() { if(!selectedBot.value)return;busy.value=true;try { const item=await api.createConversation(selectedBot.value);await loadConversations();selectedConversation.value=item.id }catch(e){showError(e)}finally{busy.value=false} }
async function loadConversations() { if(!selectedBot.value){conversations.value=[];selectedConversation.value='';return}; conversations.value=await api.conversations(selectedBot.value);if(!conversations.value.some(item=>item.id===selectedConversation.value))selectedConversation.value=conversations.value[0]?.id||'' }
async function loadDocuments() { documents.value=selectedBot.value?await api.documents(selectedBot.value):[] }
async function upload(event: Event) { const input=event.target as HTMLInputElement;const file=input.files?.[0];if(!file||!selectedBot.value)return;busy.value=true;error.value='';progress.value='正在解析文档并建立索引…';try{await api.upload(selectedBot.value,file);await loadDocuments();progress.value='导入完成'}catch(e){showError(e);progress.value=''}finally{busy.value=false;input.value=''} }
async function replaceUpload(event: Event, id: string) { const input=event.target as HTMLInputElement;const file=input.files?.[0];if(!file||!selectedBot.value)return;busy.value=true;error.value='';progress.value='正在替换文档索引…';try{await api.replaceDocument(selectedBot.value,id,file);await loadDocuments();progress.value='替换完成'}catch(e){showError(e);progress.value=''}finally{busy.value=false;input.value=''} }
async function removeDocument(id:string) { busy.value=true;try{await api.removeDocument(selectedBot.value,id);await loadDocuments()}catch(e){showError(e)}finally{busy.value=false} }
async function showChunk(source:Source) {try{const chunk=await api.chunk(selectedBot.value,source.documentId,source.ordinal);previewTitle.value=`${source.name} · 片段 ${source.ordinal}`;preview.value=chunk.text}catch(e){showError(e)} }
async function send() { const text=question.value.trim();if(!text||!selectedBot.value||!selectedConversation.value)return;busy.value=true;error.value='';progress.value='等待 Agent 回答…';sources.value=[];question.value='';try{
  const turn=await api.chat(selectedBot.value,selectedConversation.value,text);await reloadMessages()
  for(let i=0;i<300;i++){
    await new Promise(resolve=>setTimeout(resolve,500))
    const state=await api.turn(selectedBot.value,selectedConversation.value,turn.id)
    if(state.status==='done'||state.status==='error'){
      await reloadMessages();sources.value=await api.turnSources(selectedBot.value,selectedConversation.value,turn.id)
      if(state.status==='error')throw new Error(state.error||'Agent 回答失败')
      progress.value='';return
    }
  }
  throw new Error('等待回答超时；可稍后刷新消息')
}catch(e){showError(e);progress.value=''}finally{busy.value=false} }
watch(selectedBot,async()=>{error.value='';try{await Promise.all([loadConversations(),loadDocuments()])}catch(e){showError(e)}})
watch(botSource,source=>{botModel.value=modelSources.value.find(item=>item.id===source)?.models[0]||''})
watch(selectedConversation,async()=>{events?.close();events=null;messages.value=[];sources.value=[];if(!selectedBot.value||!selectedConversation.value)return;try{await reloadMessages()}catch(e){showError(e)};events=new EventSource(`/api/bot-data/bots/${encodeURIComponent(selectedBot.value)}/conversations/${encodeURIComponent(selectedConversation.value)}/events`);events.addEventListener('history',()=>{void reloadMessages().catch(showError)})})
onMounted(()=>{void loadSession().catch(e=>{if(user.value)showError(e)})})
onBeforeUnmount(()=>events?.close())
</script>

<template>
  <main v-if="!user" class="login-card">
    <h1>Spring LangGraph Bot</h1><p>登录后管理自己的 Bot、文档与对话。</p>
    <form @submit.prevent="signIn"><label>用户名<input v-model="username" autocomplete="username" required></label><label>密码<input v-model="password" type="password" autocomplete="current-password" required></label><button :disabled="busy">登录</button></form>
    <p v-if="error" class="error">{{ error }}</p>
  </main>
  <div v-else class="shell">
    <header><div><strong>Spring LangGraph Bot</strong><small>Spring · LangGraph · RAG</small></div><span>{{ user.username }} · {{ user.role }}</span></header>
    <aside class="sidebar">
      <h2>我的 Bot</h2><button v-for="bot in bots" :key="bot.id" class="item" :class="{active:selectedBot===bot.id}" @click="selectedBot=bot.id">{{ bot.name }}<small>{{ bot.mode }} · {{ bot.defaultModel }}</small></button>
      <details><summary>新建 Bot</summary><form @submit.prevent="createBot"><input v-model="botName" placeholder="Bot 名称" required><select v-model="botSource"><option v-for="source in modelSources" :key="source.id" :value="source.id">{{ source.id }}</option></select><select v-model="botModel"><option v-for="model in modelSources.find(s=>s.id===botSource)?.models||[]" :key="model" :value="model">{{ model }}</option></select><select v-model="botMode"><option value="chat">纯聊天</option><option value="agent">Agent（工具）</option></select><button :disabled="busy||!botModel">创建</button></form></details>
      <h2>会话</h2><button @click="createConversation" :disabled="!selectedBot||busy">＋ 新对话</button><button v-for="conv in conversations" :key="conv.id" class="item" :class="{active:selectedConversation===conv.id}" @click="selectedConversation=conv.id">{{ conv.title }}</button>
    </aside>
    <section class="chat"><div v-if="!selectedConversation" class="empty">选择或新建 Bot 和会话开始聊天</div><template v-else><div class="messages"><article v-for="message in messages" :key="message.id" :class="message.role"><small>{{ message.role==='user'?'你':'Bot' }}</small><p>{{ message.content }}</p></article><div v-if="progress" class="progress">{{ progress }}</div></div><div v-if="sources.length" class="sources"><strong>本轮检索来源</strong><button v-for="source in sources" :key="source.label" @click="showChunk(source)">[{{ source.label }}] {{ source.name }} · 片段 {{ source.ordinal }} · {{ source.score.toFixed(2) }}</button></div><form class="composer" @submit.prevent="send"><textarea v-model="question" placeholder="输入问题；文档内容会在发送时检索" @keydown.ctrl.enter.prevent="send"></textarea><button :disabled="busy||!question.trim()">发送</button></form></template></section>
    <aside class="documents"><h2>知识库</h2><p>上传到当前 Bot；支持 TXT、MD、CSV、JSON、PDF、DOCX。</p><label class="upload">导入文档<input type="file" accept=".txt,.md,.csv,.json,.pdf,.docx" :disabled="!selectedBot||busy" @change="upload"></label><article v-for="doc in documents" :key="doc.id"><strong>{{ doc.name }}</strong><small>{{ doc.chunks }} 个片段 · {{ doc.embeddingModel }}</small><label class="replace-upload" :class="{disabled:busy}">重新上传替换<input type="file" accept=".txt,.md,.csv,.json,.pdf,.docx" :disabled="busy" @change="replaceUpload($event,doc.id)"></label><button @click="removeDocument(doc.id)" :disabled="busy">删除</button></article><p v-if="!documents.length">当前 Bot 尚无文档。</p></aside>
    <p v-if="error" class="banner error">{{ error }}</p>
    <div v-if="preview" class="overlay" @click.self="preview=''" role="dialog" aria-modal="true"><div class="preview"><header><strong>{{ previewTitle }}</strong><button @click="preview=''">关闭</button></header><pre>{{ preview }}</pre></div></div>
  </div>
</template>
