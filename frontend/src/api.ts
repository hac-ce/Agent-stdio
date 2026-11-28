export interface User { id: string; username: string; role: string }
export interface Bot { id: string; name: string; systemPrompt: string; defaultModel: string; mode: 'chat'|'agent'; tools: string[]; modelSource: string }
export interface Conversation { id: string; botId: string; title: string }
export interface Message { id: number; role: string; content: string }
export interface Turn { id: string; status: string; error: string }
export interface Source { label: string; documentId: string; name: string; ordinal: number; score: number }
export interface KnowledgeDocument { id: string; name: string; chunks: number; embeddingModel: string }
export interface ModelSource { id: string; models: string[] }

let csrf: { headerName: string; parameterName: string; token: string } | null = null
export async function csrfToken() {
  const response = await fetch('/api/csrf', { credentials: 'same-origin' })
  if (!response.ok) throw new Error('无法获取 CSRF 凭据')
  csrf = await response.json()
  return csrf!
}
async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = init.method || 'GET'
  const headers = new Headers(init.headers)
  if (!['GET','HEAD'].includes(method)) headers.set((csrf ?? await csrfToken()).headerName, csrf!.token)
  const response = await fetch(path, { ...init, method, headers, credentials: 'same-origin' })
  if (!response.ok) {
    if (response.status === 403) csrf = null
    throw new Error(`请求失败：HTTP ${response.status}`)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}
export const api = {
  me: () => request<User>('/api/me'),
  sources: () => request<ModelSource[]>('/api/bot-data/model-sources'),
  bots: () => request<Bot[]>('/api/bot-data/bots'),
  createBot: (input: Partial<Bot>) => request<Bot>('/api/bot-data/bots', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(input) }),
  conversations: (bot: string) => request<Conversation[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations`),
  createConversation: (bot: string) => request<Conversation>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations`, { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({title:'新对话'}) }),
  messages: (bot: string, conv: string) => request<Message[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/messages`),
  chat: (bot: string, conv: string, text: string) => request<Turn>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/chat`, { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({text,requestId:crypto.randomUUID()}) }),
  turn: (bot: string, conv: string, turn: string) => request<Turn>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/turns/${encodeURIComponent(turn)}`),
  turnSources: (bot: string, conv: string, turn: string) => request<Source[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/turns/${encodeURIComponent(turn)}/sources`),
  documents: (bot: string) => request<KnowledgeDocument[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge`),
  upload: (bot: string, file: File) => { const body=new FormData();body.append('file',file);return request<KnowledgeDocument>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge`,{method:'POST',body}) },
  replaceDocument: (bot: string, doc: string, file: File) => { const body=new FormData();body.append('file',file);return request<KnowledgeDocument>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge/${encodeURIComponent(doc)}/replace`,{method:'POST',body}) },
  removeDocument: (bot: string, doc: string) => request<void>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge/${encodeURIComponent(doc)}`,{method:'DELETE'}),
  chunk: (bot: string, doc: string, ordinal: number) => request<{text:string}>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge/${encodeURIComponent(doc)}/chunks/${ordinal}`)
}
export async function login(username: string, password: string) {
  const token = await csrfToken()
  const form = new URLSearchParams({ username, password, [token.parameterName]: token.token })
  const response = await fetch('/login',{method:'POST',body:form,credentials:'same-origin',redirect:'follow'})
  csrf = null
  if (!(await api.me().catch(()=>null))) throw new Error(`登录失败（HTTP ${response.status}）`)
}
