# Agent-stdio

一个支持多模型、工具调用和文档问答的 Bot 应用。可以为不同用途创建 Bot，分别配置模型、提示词、知识库和工具，再在 Bot 下建立多个会话。提供 Web 界面和 Tauri 桌面客户端。

主要特性：

- **混合检索 RAG**：向量 + jieba 全文索引 + 精确编号三路召回，Cross-Encoder 重排与相关度阈值；留出测试集 50 题首位命中 25 → 44、MRR 0.615 → 0.912（[评测](docs/RAG_EVALUATION.md)）。
- **MCP 工具与人工确认**：管理员登记 MCP 服务和工具白名单，用户按 Bot 勾选；写文件、读外部网页等操作通过 LangGraph interrupt 等用户确认，加密检查点与执行回执保证重启后不重复执行。
- **代码执行沙箱**：Python / Shell 在独立容器中运行，无外网、只读根文件系统、每次执行独立 uid 与资源上限，18 项隔离检查在 CI 中验证（[说明](docs/MCP_TOOLS_SANDBOX.md)）。
- **模型网关**：OpenAI 兼容，多供应商故障切换，Redis Lua 跨实例限流，按 token 的 TPM 限流、用量计费与供应商熔断（[说明](docs/GATEWAY_TPM_BREAKER.md)）。
- **上下文预算**：按目标模型 tokenizer 计数，超出窗口的历史由模型增量生成滚动摘要（[说明](docs/CONTEXT_BUDGET.md)）。

## 界面预览

截图来自本地运行页面，使用演示账号和示例文档；回答由离线模拟模型生成。

**对话与来源引用**

![Agent 对话与来源引用](assets/screenshots/chat.png)

<details>
<summary>查看知识库和长期记忆页面</summary>

**文档知识库**

![文档知识库](assets/screenshots/knowledge.png)

**长期记忆**

![长期记忆管理](assets/screenshots/memory.png)

</details>

## 项目流程

### 服务之间如何配合

```mermaid
flowchart LR
    UI[Vue Web / Tauri 客户端] --> N[Nginx]
    N --> B[Spring Bot]
    B --> S[(SQLite)]
    B --> P[(PostgreSQL + pgvector)]
    B --> A[Python LangGraph Agent]
    A --> G[Spring WebFlux 网关]
    G --> M1[模型供应商 A]
    G --> M2[模型供应商 B]
    G --> R[(Redis 限流 / TPM)]
    A --> T[网页搜索 / 工作区文件等工具]
    A --> MB[内置 MCP 工具]
    A -.内部网络.-> SB[代码执行沙箱]
```

| 模块 | 负责的事情 |
| --- | --- |
| Vue / Tauri | 登录、Bot 管理、会话、文档上传和来源查看；桌面端复用同一套页面 |
| Spring Bot | 登录验证、资源归属检查、消息和回合管理、上下文整理、文档检索 |
| LangGraph Agent | 调用模型，根据模型返回的工具请求执行工具，再把结果交回模型；敏感操作暂停等待确认 |
| MCP 工具 / 沙箱 | 内置工具服务（时区、编码、JSON、读网页等）随 Agent 启动；代码执行在独立的 `code-sandbox` 容器中 |
| Spring Gateway | 校验网关 Key、模型权限和额度，限流与熔断，根据路由配置选择供应商并记录 token 用量 |
| SQLite | 账号、Bot、会话、消息、回合、记忆和网关用量；Bot 数据按用户分库存储并加密 |
| PostgreSQL + pgvector | 文档正文、片段和向量，按用户和 Bot 限定检索范围 |
| Redis | 网关实例共享的每分钟请求数与 token 限额，Lua 原子检查和登记 |

浏览器使用 Session Cookie 登录，写操作携带 CSRF Token。Spring 取得登录用户后，还会检查 Bot、会话和文档的归属。Spring 调用 Python 使用服务令牌；Python 调用网关使用网关 Key。供应商 API Key 保留在网关侧，不返回浏览器。

### 发出一条消息以后

```mermaid
sequenceDiagram
    participant U as 前端
    participant B as Spring Bot
    participant D as 数据库
    participant A as LangGraph
    participant G as 模型网关
    participant T as 工具
    U->>B: 提交消息
    B->>B: 检查身份、Bot 和会话归属
    B->>D: 保存消息、回合和输入快照
    B-->>U: 返回 turnId
    B->>D: 读取历史、记忆和知识库证据
    B->>A: 提交上下文及可用工具
    loop 直到模型给出最终回答
        A->>G: 请求模型，后续请求带上工具结果
        G-->>A: 返回文本或工具调用
        opt 返回工具调用时
            A->>T: 校验参数并执行工具
            T-->>A: 返回执行结果
        end
    end
    A-->>B: 回答和执行事件
    B->>D: 保存回答、引用和回合状态
    B-->>U: SSE 通知消息变化
    U->>B: 读取消息和回合结果
```

普通聊天不开放工具，Agent 模式会根据 Bot 配置和当前请求开放工具。没有工具调用时，模型直接给出回答。工具结果会进入本轮上下文，模型可以继续调用工具，也可以结束本轮。

SSE 用于通知页面更新，前端同时查询回合状态；页面中的消息从 Spring 读取。它不是把供应商的每个 token 直接透传到浏览器。

网关使用 OpenAI 兼容的聊天接口。一个对外模型名可以映射到多个候选供应商，分别配置真实模型名。首选供应商发生可重试错误时，网关按顺序尝试备选；流式响应已经开始后，不再中途换供应商。网关同时检查 Key 的允许模型、每分钟请求数和累计请求额度。Compose 默认使用 Redis 滚动窗口限流，超限返回 429 和 `Retry-After`，Redis 不可用时返回 503；累计额度与用量仍保存在 SQLite。Key 可另设每分钟 token 上限：请求前按估算预留，流式响应结束后按上游返回的 usage 结算，并按 Key、模型、日期汇总用量和费用（`GET /v1/usage`）。每个供应商有独立熔断器，连续失败后在冷却期内直接跳过，所有候选都熔断时返回 503。

### 长会话如何整理上下文

Spring 为每轮保留最多 20 条近期消息，由 Python 按目标模型的 tokenizer（DeepSeek 模型用 DeepSeek-V3，其他用 tiktoken o200k）计算 token，从最新消息向前放入预算，并始终保留当前提问；tokenizer 不可用时回退到 UTF-8 字节估算。被挤出窗口且尚未整理的历史累积到 8 条或约 2,400 字符时，Python 通过当前模型的网关路由发起一次额外请求，把旧消息和上一版摘要合成一份新摘要。模型调用在数据库事务之外执行。Spring 写入摘要和已覆盖的消息 ID，下一轮只从该位置之后取消息。

模型调用失败时，本轮用上一版摘要和少量原文摘录继续回答，覆盖位置留待下次更新。消息页仍按原始记录展示。摘要按会话隔离，与跨会话的 Bot 记忆以及文档检索分别处理。

工作区文件工具按行返回内容，每页最多 120 行。遇到超长行时，返回的 `next` 会带上行号和字符位置，供下一次读取。Agent 每次调用模型前重新估算已用输入空间，给工具结果分配预算。优先保留最近的工具结果，缩短旧结果正文时仍保留工具调用 ID 和文件续读位置。

### 工具确认与回合恢复

Agent 准备写入文件或创建目录时，程序会核对本轮授权和工作区，随后在聊天页显示待确认的操作。允许或拒绝都会让同一个回合继续。Spring 保存执行输入、引用和确认决定，Python 在 `agent_checkpoints` 数据卷里保存加密的 LangGraph 图状态。执行中断后可从聊天页继续回合。文件变更以工具调用 ID 记录执行收据，结果未知的操作会要求核对文件，避免重放写入。轮换 Agent 服务令牌后，持有旧加密状态的回合需要重新开始。

外部工具通过 MCP 接入。内置的 `builtin` 服务以 stdio 子进程运行，提供日期差、日期加减、时区换算、编码与哈希、文本对比、JSON 取值和 `fetch_url`；管理员可在 `deploy/mcp/mcp-servers.json` 登记更多服务（stdio 或内部地址的 Streamable HTTP），并为每个服务列出允许的工具和需要确认的敏感工具。用户在 Bot 设置中勾选，不能自行填写命令或地址。敏感 MCP 工具与文件写入走同一套确认和执行收据。

`fetch_url` 只访问公网的 80/443 端口，请求前、每次重定向和实际连接的地址都会检查，并且每次调用都需要确认。代码执行由独立的 `code-sandbox` 容器提供（`run_python`、`run_shell`），它只接入无外网的内部网络，根文件系统只读；每次执行使用独立的低权限 uid、临时目录和 CPU / 内存 / 进程数上限，结束后清理该 uid 的全部进程和文件。详见 [MCP 工具与沙箱](docs/MCP_TOOLS_SANDBOX.md)。

### 文档如何参与回答

```mermaid
flowchart TD
    F[上传 TXT / MD / CSV / JSON / PDF / DOCX] --> V[Spring 检查用户、Bot 和文件]
    V --> P[Python 提取正文]
    P --> C[LangChain Text Splitters 切块]
    C --> E[Embedding]
    E --> DB[(pgvector 保存片段和向量)]
    Q[用户提问] --> QE[问题向量化 + jieba 分词 + 提取编号]
    QE --> R[限定用户和 Bot：向量 / 全文 / 编号三路召回]
    DB --> R
    R --> X[合并去重，Cross-Encoder 重排，过滤低分片段]
    X --> K[选择最多 5 个片段并标注来源]
    K --> A[加入本轮模型上下文]
    A --> O[保存回答与引用记录]
    O --> UI[前端查看来源及片段]
```

默认使用本地 FastEmbed 的 `jinaai/jina-embeddings-v2-base-zh`（768 维）生成向量；片段同时保存 jieba 分词的 `tsvector`（GIN 索引）。检索合并向量前 20、全文前 20 和编号精确匹配，用本地 Cross-Encoder `BAAI/bge-reranker-v2-m3` 重排，低于阈值的片段不送给模型，没有相关片段时提示模型说明文档中没有找到；重排模型不可用时回退到 BM25。更换 Embedding 模型后，Spring 启动时在后台重建旧文档的向量和全文索引。检索资料作为参考内容单独传入上下文，不作为工具执行授权。

PDF 使用文本提取，不包含 OCR。原始文件不会长期保存，需要重新索引时重新上传。文档正文和向量存放在 PostgreSQL，未使用 Bot SQLite 的应用层加密。

## 启动项目

### 1. 准备环境和配置

安装 Git、Docker 和 Docker Compose。Windows 可使用 Docker Desktop 的 Linux 容器模式。以下命令使用 PowerShell，在仓库根目录执行。

```powershell
git clone https://github.com/hac-ce/Agent-stdio.git
cd Agent-stdio

# 首次启动时复制；已有配置不要覆盖
if (-not (Test-Path deploy/deploy.env)) { Copy-Item deploy/deploy.env.example deploy/deploy.env }
if (-not (Test-Path deploy/config/model-sources.json)) { Copy-Item deploy/config/model-sources.example.json deploy/config/model-sources.json }
if (-not (Test-Path deploy/config/gateway.json)) { Copy-Item deploy/config/gateway.example.json deploy/config/gateway.json }
```

编辑 `deploy/deploy.env`，把示例中的占位值换掉：

| 配置项 | 用途 |
| --- | --- |
| `BOT_ADMIN_USERNAME` / `BOT_ADMIN_PASSWORD` | 首次创建管理员，密码至少 12 个字符 |
| `AGENT_SERVICE_TOKEN` | Spring 与 Python 之间的调用凭据，设置为随机长字符串 |
| `BOT_GATEWAY_KEY` | 应用调用网关的凭据，设置为另一组随机长字符串 |
| `RAG_PG_PASSWORD` | PostgreSQL 密码 |
| `GATEWAY_REDIS_PASSWORD` | 内部 Redis 密码，设置为随机长字符串 |
| `PRIMARY_PROVIDER_API_KEY` | 模型供应商的 API Key，配置模型时填写 |
| `TAVILY_API_KEY` | 网页搜索凭据，不使用搜索时可留空 |

配置文件中其他带 `replace-with-` 的值也需要更换。不要把实际的 env 和密钥提交到仓库。

### 2. 启动服务

```powershell
docker compose --env-file deploy/deploy.env -f compose.deploy.yaml config --quiet
docker compose --env-file deploy/deploy.env -f compose.deploy.yaml up -d --build
docker compose --env-file deploy/deploy.env -f compose.deploy.yaml ps
```

打开 **http://127.0.0.1:8088**，使用刚设置的管理员账号登录。`init-data` 负责初始化数据目录和加密密钥，执行成功后退出是正常状态。

首次启动可以登录，但模型目录为空。接下来需要把用户、模型目录和网关路由关联起来。

### 3. 接入模型

登录后，在同一浏览器打开 `http://127.0.0.1:8088/api/me`，复制返回的用户 `id`。

编辑 `deploy/config/model-sources.json`，将 `替换为用户ID` 换成刚取得的值：

```json
{
  "替换为用户ID": [
    {
      "id": "account_pool",
      "models": ["chat-default"],
      "baseUrl": "http://spring-gateway:18200/v1",
      "apiKeyEnv": "BOT_GATEWAY_KEY"
    }
  ]
}
```

编辑 `deploy/config/gateway.json`。下面以 DeepSeek 为例：

```json
{
  "keys": [
    {
      "id": "user-key",
      "ownerUserId": "替换为用户ID",
      "secretEnv": "BOT_GATEWAY_KEY",
      "enabled": true,
      "models": ["chat-default"],
      "requestsPerMinute": 30,
      "maxRequestsTotal": 1000
    }
  ],
  "providers": [
    {
      "id": "deepseek",
      "baseUrl": "https://api.deepseek.com/v1",
      "apiKeyEnv": "PRIMARY_PROVIDER_API_KEY",
      "enabled": true
    }
  ],
  "routes": [
    {
      "keyId": "user-key",
      "model": "chat-default",
      "candidates": [
        {"provider": "deepseek", "upstreamModel": "deepseek-chat"}
      ]
    }
  ]
}
```

在 `deploy/deploy.env` 中填写 `PRIMARY_PROVIDER_API_KEY`。若服务已经启动，修改 env 后重新创建容器，使新环境变量生效：

```powershell
docker compose --env-file deploy/deploy.env -f compose.deploy.yaml up -d
```

两份 JSON 按请求读取，单独修改 JSON 不需要重建镜像。`chat-default` 是应用内的模型名，`deepseek-chat` 是供应商的模型名；它们通过 `routes` 对应。要增加供应商，在 `providers` 中添加配置，再向 `candidates` 追加候选，完整结构见 [网关配置示例](spring-gateway/gateway.example.json)。新增 API Key 环境变量时，也要在 env 文件中声明。

### 4. 在界面中使用

1. 创建 Bot，选择模型来源、模型和聊天模式，填写提示词。
2. 在 Bot 下创建会话，发送消息，查看回合状态和回答。
3. 打开文档知识库，上传文件；处理完成后，在该 Bot 中提问并查看引用来源。
4. 需要工具时使用 Agent 模式。可使用网页搜索、工作区文件读写、长期记忆以及时间、日期等工具；搜索需要 Tavily Key。
5. 在 Agent 模式发送“记住：我希望回答时先给结论”，可保存明确指定的记忆；同一 Bot 的后续会话会读取。右侧“记忆”面板可以查看、手动添加和删除。

文件工具只能访问当前用户和 Bot 的工作区，支持列目录、读写文本和创建目录，不执行任意 Shell 命令。

### 5. 让另一个 Bot 审阅回答

新建一个 Bot，选择模型，并写下审阅要求，例如“检查草稿是否有文档依据，删掉没有依据的结论”。然后在主 Bot 的 **Bot 设置 → 审阅 Bot** 中选中它并保存。两个 Bot 可以使用同一个模型。

主 Bot 生成草稿后，LangGraph 将本轮问题、草稿和引用片段交给审阅 Bot。审阅节点额外调用一次模型，可返回原文或修订稿。最终回答仍保存在原会话，审阅状态可在 **执行记录 → Bot 审阅** 查看。审阅超时、调用失败或返回无效引用时，系统保留通过原有校验的初稿。

## 运行与维护

```powershell
# 查看最近日志
docker compose --env-file deploy/deploy.env -f compose.deploy.yaml logs --tail 100 spring-bot langgraph-agent spring-gateway

# 停止服务，保留数据卷
docker compose --env-file deploy/deploy.env -f compose.deploy.yaml down
```

- 页面没有可选模型：检查 `/api/me` 的用户 ID、来源目录以及两份配置中的模型名。
- 网关返回 401、403 或 429：检查网关 Key、允许模型和额度；供应商 API Key 与网关 Key 是两套凭据。
- 首次导入文档较慢：默认 Embedding 模型需要下载，之后使用缓存。
- 备份需要保留 `bot_data`、`rag_pg_data` 和 `gateway_data`；其中 `bot_data` 包含解密 Bot 数据所需的主密钥。不要使用 `down -v` 删除已有数据卷。
- 默认只监听本机 `8088`。对外部署需要配置域名、HTTPS 和相应的 Cookie 设置，见 [部署说明](deploy/README.md)。

## 开发与桌面客户端

| 目录 | 内容 |
| --- | --- |
| `frontend/` | Vue 3、TypeScript、Vite、Tauri |
| `spring-bot/` | Spring Boot、Spring Security、Bot 业务和知识库接口 |
| `langgraph-agent/` | FastAPI、LangGraph、工具和文档处理 |
| `spring-gateway/` | Spring WebFlux、多供应商路由、限流、熔断与用量统计 |
| `code-sandbox/` | 代码执行沙箱（MCP Streamable HTTP）及其容器隔离测试 |
| `deploy/` | Nginx、容器构建和部署配置 |

本机开发需要 JDK 21、Node.js 和 Python 3.11+。Java 模块附带 Maven Wrapper，Python 依赖在 `langgraph-agent/requirements.txt`。桌面开发命令：

```powershell
cd frontend
npm ci
npm run desktop:dev
# 构建安装包
npm run desktop:build
```

桌面端仍连接后端服务，先启动 Compose；默认地址为 `http://127.0.0.1:8088`。Windows 构建环境和地址配置见 [桌面部署说明](deploy/README.md#windows-桌面客户端)。

GitHub Actions 检查前端、Python、两个 Spring 服务、模拟供应商集成链路、Redis 限流、TPM 与熔断、Docker 全链路和沙箱隔离，并构建 Windows 安装包；`v*` 标签用于发布安装包，不会自动部署服务器。配置见 [CI 工作流](.github/workflows/ci-cd.yml)。

[部署说明](deploy/README.md) · [RAG 评测与重排配置](docs/RAG_EVALUATION.md) · [网关限流与压测](docs/GATEWAY_REDIS_LOAD.md) · [TPM 与熔断](docs/GATEWAY_TPM_BREAKER.md) · [MCP 工具与沙箱](docs/MCP_TOOLS_SANDBOX.md) · [上下文预算](docs/CONTEXT_BUDGET.md) · [许可证](LICENSE)
