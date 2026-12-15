# Agent Stdio 与 GEO：整体架构和端到端流程

更新于 2026-12-01。本文依据 Agent Stdio 当前仓库与本机 `D:/codefile/GEO-learning` 的代码整理。面试模拟问题与参考答案见 [INTERVIEW_QA_AGENT_GEO.md](INTERVIEW_QA_AGENT_GEO.md)，本文先讲“一个请求究竟怎样走完”。两个项目解决不同业务问题，数据、账号和服务互不共享。

## 一、Agent Stdio：多用户 Bot、文档问答与模型路由

### 1. 系统边界和组件职责

```text
浏览器 / Tauri 外壳中的 Vue
     │ Cookie、CSRF；POST 提交，SSE 接收进度
     ▼
Nginx ──静态页面和 /api 反向代理──▶ Spring Bot
                                      │ Spring Security：账号和登录会话
                                      │ BotDataService：Bot、会话、消息、回合
                                      │ KnowledgeService：文档、检索、来源
                                      │ ModelSourceService：用户可用来源
                                      │
                                      ├── 每用户加密 SQLite：Bot、会话、消息、回合
                                      ├── PostgreSQL + pgvector：文档片段及向量
                                      │
                                      └── 服务令牌 + 内部 HTTP ──▶ Python FastAPI
                                                                  │ LangGraph：模型/工具循环
                                                                  │ 文档解析、Embedding、重排
                                                                  └── 网关 key ──▶ Spring Gateway
                                                                                  │ key、模型、限额与路由
                                                                                  └── 供应商 API key ──▶ 上游模型
```

Vue 持有页面交互状态并调用 HTTP API；Nginx 负责同源入口，不决定用户权限。Spring Bot 是业务与权限中心。Python 不直接接受浏览器 Cookie，也不负责用户 Bot 数据库。Spring Gateway 是模型请求代理：识别网关 key、选择供应商，把真正的上游 API key 保存在服务器环境中。Tauri 只打包桌面窗口与 Vue 前端；当前 Java、Python、PostgreSQL 仍需由本机 Docker Compose 提供。

### 2. 登录后为什么能稳定找到用户的数据

用户提交账号密码，Spring Security 通过 `UserDetailsService` 从账号库取密码哈希和状态，再由 BCrypt 校验。浏览器后续携带登录会话 Cookie；修改数据的请求还带 CSRF token。Spring 从可信的 `Authentication` 查询账号稳定 UUID，用它定位每用户的加密 SQLite，而不是相信浏览器提交的 userId。Cookie 过期后重新登录，Cookie 值可以变化，账号 UUID 不变，因此仍打开同一份数据。

业务请求中的 botId、conversationId 只是资源编号。服务先确定当前用户，再在其数据库里检查 Bot；查会话时还要求它属于该 Bot。Spring 调 Python 时附 `AGENT_SERVICE_TOKEN`，Python 校验内部调用资格。这个令牌不是用户登录令牌，也不是模型网关 key。一次聊天经过三种不同边界：浏览器会话证明用户身份、服务令牌证明内部调用、网关 key 限制模型能力与额度。

### 3. 创建 Bot、会话与发起一轮聊天

Bot 保存名称、系统提示、运行模式、模型来源与默认模型，以及服务器允许的工具配置。用户可在同一 Bot 下建多个会话；每个会话有自己的消息和摘要。Vue 调 `/api/bot-data/...` 创建或读取，Spring 每次检查账号与资源归属。删除 Bot 或会话时，业务层先检查是否存在排队或执行中的回合，避免删除正在使用的数据。

发送消息时，前端生成 requestId 后 POST。Spring 在事务里检查幂等记录：同一请求重试返回原回合，不同正文复用 requestId 则冲突。新请求一起写入用户消息、queued 回合与去重记录。后台线程从有界队列领取后，将 queued 原子改为 running，取得该轮使用的 Bot/模型/消息快照。前端使用 SSE 看进度，刷新后也可通过 `turns/latest` 与回合详情重新找到状态；前端断线不代表后台任务自动取消。

### 4. 一轮回答中的 RAG、上下文和 Agent

如果 Bot 有知识文档，Spring 先让 Python 为问题生成与文档相同模型的 Embedding。PostgreSQL 在 `user_id + bot_id + embedding_model + dimensions` 范围内计算余弦距离，另外对 `7.3`、`A-102` 一类标识符查精确候选，避免只靠向量相似度混淆编号。默认候选走保守的 BM25 重排序；可选 `RAG_RERANK_MODE=cross_encoder` 会取向量与词面候选，交由本地 FastEmbed Cross-Encoder 重排。最终最多 5 个片段及来源编号进入参考上下文，来源记录归属本回合。固定样本的 22/24 前五证据只是离线召回，不是回答准确率。

Spring 取近期消息、上一版历史摘要和该 Bot 显式保存的长期记忆。历史溢出达到阈值时，Python 通过网关调用模型做滚动摘要。文档与记忆作为参考资料传给 Python，工具授权基于本轮用户原话和工作区规则。Spring 保存本轮实际采用的证据与执行输入，再发送 `SpringTurn`。同一回合恢复时沿用这份快照，模型路由凭据重新解析。

Python 用 LangGraph 的 `StateGraph(MessagesState)` 建立模型节点。纯聊天模式只有模型节点；Agent 模式把允许的工具绑定给模型，并连接 `agent → tools → agent` 条件循环。模型返回 tool_calls 时，`ToolNode` 执行时间、计算、单位换算、日期差、网页搜索或工作区文件工具，结果再送回模型。图的最大迭代次数由代码限制。工作区文件工具只操作当前 userId/Bot 范围内的 UTF-8 文本，检查路径、符号链接、大小以及真实用户消息的操作授权；它不提供任意 shell 命令。网页搜索需要服务端 Tavily key 和用户明确的搜索请求。

Python 把文本与工具事件作为内部 NDJSON 流返回 Spring。Spring 保存工具调用记录、校验回答中的 `[来源N]` 是否属于本回合，再在事务中保存助手消息和 done 状态；无效引用或执行失败标为 error。浏览器收到的 SSE 是 Spring 对外的事件流，与内部 NDJSON 是两段不同连接。来源编号检查只验证“引用存在”，不证明该片段真的支持那句话。

### 5. 模型网关为什么独立存在

Spring Bot 的来源目录先按当前用户、来源 ID 和模型名解析出内部网关 URL 与网关 key。Python 用 OpenAI 兼容请求访问 Spring Gateway 的 `/v1/chat/completions`。网关验证 key 和允许模型、限速/总额度，再按 `keyId + model` 查路由候选，把模型名换为供应商实际名称，用服务器环境变量中的供应商 API key 调上游。可重试的连接或响应错误可尝试下一供应商；已向客户端输出部分流时不能把两家回复无痕拼接。网关 key 是本系统的调用能力与配额边界，上游 API key 才是供应商凭据。

### 6. 文档导入、存储与部署

上传 TXT/MD/CSV/JSON/PDF/DOCX 后，Spring 校验用户、Bot、文件名、大小和份数；Python 提取文本，Markdown 识别标题、段落、表格并带入表头，再用 LangChain Text Splitters 按 token 上限切块，FastEmbed 生成归一化向量。Spring 用事务保存文档与片段。重复文件可复用索引；替换会创建新文档 ID，历史引用元数据仍保留，但旧正文无法再打开。扫描版 PDF 无 OCR；原始文件不持久化。

Compose 启动 Nginx、Spring Bot、LangGraph Agent、Spring Gateway、pgvector，初始化数据卷和主密钥。只有 Nginx 映射到宿主机。Bot 的会话库使用主密钥派生用户密钥加密，pgvector 中的文档正文与向量没有同样的应用层加密。Cross-Encoder 默认关闭，启用前要预下载模型缓存。部署命令与数据卷说明见 [deploy/README.md](../deploy/README.md)。

## 二、GEO：品牌在 AI 回答中的可见性监测

### 1. 组件职责与数据关系

```text
React / TypeScript 工作台
       │ Bearer 会话令牌
       ▼
Nginx ── /api ──▶ FastAPI
                    │ FastAPI Users：登录/注册、数据库会话令牌
                    │ 路由：品牌、问题、回答、Job、统计
                    │ SQLAlchemy Async：SQLite 持久化
                    │
                    ├── Job queued ──▶ 后台 Worker
                    │                   ├── HTTP 模型 API
                    │                   └── Playwright 浏览器渠道
                    │
                    └── Redis：统计缓存
```

核心关系是 `User → Brand → Prompt → Job / Observation`。Brand 保存品牌名、别名与域名；Prompt 保存要监测的问题；Job 是一次采集任务；Observation 保存某次得到的原始回答、来源、模型与提及分析。SQLite 是任务和结果真相，Redis 只是可丢失的统计缓存。Alembic 负责表结构升级。

### 2. 登录和多用户数据隔离

FastAPI Users 使用数据库令牌策略。用户登录后拿到有时效的随机 Bearer token；前端把它存在当前标签页的 `sessionStorage`，API 客户端统一加请求头。后端按 token 查用户并检查账号状态，退出时删除当前 token。业务路由用 `Depends(current_active_user)` 获得可信用户，不接受客户端自报 user_id。

创建品牌时服务端写入当前 user_id。读取 Prompt、Job 或 Observation 时沿外键回到 Brand，检查品牌所有者；无权访问统一返回 404。统计接口先做品牌归属检查，再读 Redis，防止缓存命中绕过权限。前端切换账号清理旧页面数据，但服务端归属检查仍是最终边界。

### 3. 创建监测任务到保存回答

用户在工作台选择品牌、问题与采集渠道，提交 `POST /api/prompts/{id}/jobs`。路由校验 token、问题及品牌归属、限流和幂等信息，把问题、品牌等当时输入保存成 Job 快照并返回 202。保存快照是为了任务排队期间用户修改问题后，本次任务仍按提交时的内容执行。

应用生命周期启动若干 Worker。Worker 用数据库条件更新领取一条 queued Job，改为 running，生成本次 `execution_token` 并设置租约。API 渠道用 HTTP 请求模型，浏览器渠道用 Playwright 打开对应 GEO 用户的独立持久浏览器资料，处理页面交互并等待完整回答。两种渠道最后都归一成回答对象，再运行品牌名称/别名提及分析，事务保存 Observation、关联 Job 并改为 succeeded，提交成功后失效该品牌统计缓存。

等待上游期间独立心跳续租；恢复循环发现有凭证且租约过期的 running Job 后标为 interrupted。保存成功、失败或中断都要再次匹配 Job 状态、执行 token 与未过期租约，防止旧 Worker 的迟到结果覆盖新状态。系统不对执行结果未知的任务盲目自动重试，以免重复采集或计费。用户从 Job 查询和回答列表看进度与结果，排队任务可取消。

### 4. 统计口径、性能与部署

品牌提及分析对回答文本和问题文本分别做不区分大小写的名称/别名匹配。“自然提及率”只用问题**没有点名品牌**且分析结果已知的样本作分母，其中回答提及品牌的样本作分子。当前是字符串规则，不能处理所有别名歧义或语义同义。统计在 SQL 中做聚合，Redis 缓存结果；回答成功保存后删除相应缓存。品牌、问题、回答列表在数据库分页，减少高并发时不必要的全量读取。

Docker Compose 使用 Nginx、FastAPI 后端与 Redis，后端启动入口执行迁移并管理 Worker。浏览器渠道需要浏览器运行环境和人工登录；默认 demo 不启用真实豆包浏览器采集。本机合成页面与容器流程已测试，真实豆包登录后的稳定自动采集尚未验收。GEO 更细的源码和部署记录见 `D:/codefile/GEO-learning/docs/`。

## 三、两个项目在面试中如何区别

| 维度 | Agent Stdio | GEO |
| --- | --- | --- |
| 用户的核心操作 | 与 Bot 对话、调用工具、上传知识文档 | 管理品牌和问题、发起采集、查看可见性 |
| 后台任务 | 聊天回合 queued/running/done/error | 采集 Job queued/running/succeeded/failed/interrupted |
| 模型调用 | LangGraph 经 Spring Gateway 多供应商路由 | Worker 按 API 或浏览器渠道采集 |
| 持久化 | 每用户加密 SQLite + pgvector | SQLite + Redis 统计缓存 |
| 身份入口 | Spring Security Cookie + CSRF | FastAPI Users 数据库 Bearer 令牌 |
| 核心难点 | 多层凭据、Bot 归属、检索引用与流式回合 | 任务租约、迟到结果、浏览器渠道与统计口径 |

复述时先讲用户的一次操作，再讲可信身份从哪里来、数据写到哪里、失败后如何恢复，最后讲验证证据和未验证的范围。面试问答详见 [INTERVIEW_QA_AGENT_GEO.md](INTERVIEW_QA_AGENT_GEO.md)。
