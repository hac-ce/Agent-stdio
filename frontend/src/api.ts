export interface User { id: string; username: string; role: string }
export interface Bot { id: string; name: string; systemPrompt: string; defaultModel: string; mode: 'chat'|'agent'; tools: string[]; modelSource: string; reviewBotId: string | null }
export interface Conversation { id: string; botId: string; title: string }
export interface Message { id: number; role: string; content: string }
export interface Turn { id: string; status: string; error: string }
export interface ToolApproval { id: string; actions: Array<{ action: string; path: string; arguments?: string }> }
export interface McpTool { id: string; description: string; sensitive: boolean }
export interface Source { label: string; documentId: string; name: string; ordinal: number; score: number }
export interface KnowledgeDocument { id: string; name: string; chunks: number; embeddingModel: string }
export interface ModelSource { id: string; models: string[] }
export interface ToolCall { id: number; turnId: string; name: string; ok: boolean; createdAt: number }
export interface Memory { id: string; botId: string; content: string; sourceConversationId: string | null; createdAt: number }
export interface ModelBalance { isAvailable: boolean; message?: string; balances: Array<{ currency: string; totalBalance: string; grantedBalance: string; toppedUpBalance: string }> }

const apiBase = (import.meta.env.VITE_API_BASE_URL || '').replace(/\/$/, '')
export const apiUrl = (path: string) => `${apiBase}${path}`
const apiCredentials: RequestCredentials = apiBase ? 'include' : 'same-origin'

let csrf: { headerName: string; parameterName: string; token: string } | null = null
export async function csrfToken() {
  const response = await fetch(apiUrl('/api/csrf'), { credentials: apiCredentials })
  if (!response.ok) throw new Error('无法获取 CSRF 凭据')
  csrf = await response.json()
  return csrf!
}
async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const method = init.method || 'GET'
  const headers = new Headers(init.headers)
  if (!['GET','HEAD'].includes(method)) headers.set((csrf ?? await csrfToken()).headerName, csrf!.token)
  const response = await fetch(apiUrl(path), { ...init, method, headers, credentials: apiCredentials })
  if (!response.ok) {
    if (response.status === 403) csrf = null
    let detail = ''
    try { const body = await response.clone().json(); detail = body.detail || body.message || '' } catch { /* non-JSON error */ }
    if (response.status === 409 && path.includes('/conversations/'))
      throw new Error('这个会话正在生成回复，等回复完成后再删除。')
    if (response.status === 409 && /\/bots\/[^/]+$/.test(path))
      throw new Error('这个 Bot 还有回复正在生成，结束后再删除。')
    throw new Error(detail || `请求失败：HTTP ${response.status}`)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}
export const api = {
  me: () => request<User>('/api/me'),
  sources: () => request<ModelSource[]>('/api/bot-data/model-sources'),
  bots: () => request<Bot[]>('/api/bot-data/bots'),
  mcpTools: () => request<McpTool[]>('/api/bot-data/mcp-tools'),
  deleteBot: (bot: string) => request<void>(`/api/bot-data/bots/${encodeURIComponent(bot)}`, { method:'DELETE' }),
  createBot: (input: Partial<Bot>) => request<Bot>('/api/bot-data/bots', { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(input) }),
  updateBot: (bot: string, input: Partial<Bot>) => request<Bot>(`/api/bot-data/bots/${encodeURIComponent(bot)}`, { method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(input) }),
  conversations: (bot: string) => request<Conversation[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations`),
  deleteConversation: (bot: string, conversation: string) => request<void>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conversation)}`, { method:'DELETE' }),
  createConversation: (bot: string) => request<Conversation>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations`, { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({title:'新对话'}) }),
  messages: (bot: string, conv: string) => request<Message[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/messages`),
  chat: (bot: string, conv: string, text: string) => request<Turn>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/chat`, { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({text,requestId:crypto.randomUUID()}) }),
  turn: (bot: string, conv: string, turn: string) => request<Turn>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/turns/${encodeURIComponent(turn)}`),
  turnApproval: (bot: string, conv: string, turn: string) => request<ToolApproval | undefined>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/turns/${encodeURIComponent(turn)}/approval`),
  continueTurn: (bot: string, conv: string, turn: string, decision: { approvalId?: string; approved?: boolean; abandon?: boolean }) => request<Turn>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/turns/${encodeURIComponent(turn)}/continue`, { method: 'POST', body: JSON.stringify(decision) }),
  latestTurn: (bot: string, conv: string) => request<Turn | undefined>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/turns/latest`),
  turnSources: (bot: string, conv: string, turn: string) => request<Source[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/turns/${encodeURIComponent(turn)}/sources`),
  toolCalls: (bot: string, conv: string, turn: string) => request<ToolCall[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/conversations/${encodeURIComponent(conv)}/turns/${encodeURIComponent(turn)}/tools`),
  documents: (bot: string) => request<KnowledgeDocument[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge`),
  memories: (bot: string) => request<Memory[]>(`/api/bot-data/bots/${encodeURIComponent(bot)}/memories`),
  addMemory: (bot: string, content: string) => request<Memory>(`/api/bot-data/bots/${encodeURIComponent(bot)}/memories`, { method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ content }) }),
  removeMemory: (bot: string, id: string) => request<void>(`/api/bot-data/bots/${encodeURIComponent(bot)}/memories/${encodeURIComponent(id)}`, { method:'DELETE' }),
  upload: (bot: string, file: File) => { const body=new FormData();body.append('file',file);return request<KnowledgeDocument>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge`,{method:'POST',body}) },
  replaceDocument: (bot: string, doc: string, file: File) => { const body=new FormData();body.append('file',file);return request<KnowledgeDocument>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge/${encodeURIComponent(doc)}/replace`,{method:'POST',body}) },
  removeDocument: (bot: string, doc: string) => request<void>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge/${encodeURIComponent(doc)}`,{method:'DELETE'}),
  chunk: (bot: string, doc: string, ordinal: number) => request<{text:string}>(`/api/bot-data/bots/${encodeURIComponent(bot)}/knowledge/${encodeURIComponent(doc)}/chunks/${ordinal}`),
  balance: (source: string, model: string) => request<ModelBalance>(`/api/bot-data/model-sources/${encodeURIComponent(source)}/balance?model=${encodeURIComponent(model)}`),
  logout: async () => {
    const token = csrf ?? await csrfToken()
    const response = await fetch('/logout', {
      method: 'POST', credentials: apiCredentials, redirect: 'manual',
      headers: { [token.headerName]: token.token },
    })
    csrf = null
    if (!response.ok && response.type !== 'opaqueredirect') throw new Error(`退出失败：HTTP ${response.status}`)
  }
}
export async function login(username: string, password: string) {
  const token = await csrfToken()
  const form = new URLSearchParams({ username, password, [token.parameterName]: token.token })
  // Spring's successful form login redirects to the backend root. The SPA only
  // needs the session cookie; following that redirect can cross the Vite origin.
  const response = await fetch(apiUrl('/login'),{method:'POST',body:form,credentials:apiCredentials,redirect:'manual'})
  csrf = null
  if (!(await api.me().catch(()=>null))) throw new Error(`登录失败（HTTP ${response.status}）`)
}
