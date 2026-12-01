# Spring + LangGraph Bot

容器部署（Nginx + Docker Compose）见 [deploy/README.md](deploy/README.md)。

GitHub Actions 会在 `main` 的推送和 Pull Request 上构建前端、运行 Python 测试、打包两个 Spring 服务，并执行模拟模型/供应商的集成测试和完整 pgvector 链路测试；Windows Job 还会验证 Tauri 安装包构建。推送 `v*` 标签会自动创建 GitHub Release 并附上 Windows 安装程序。该流水线负责验证和发布安装包，不会自动部署到服务器。

可用于简历的项目经历与技术问题见 [docs/RESUME_PROJECT_ZH.md](docs/RESUME_PROJECT_ZH.md)。许可证见 [LICENSE](LICENSE)。

两个项目按请求顺序展开的整体流程见 [Agent Stdio 与 GEO 架构和业务链路](docs/PROJECT_FLOWS_AGENT_GEO.md)，深入复习见 [41 道面试模拟问题与回答要点](docs/INTERVIEW_QA_AGENT_GEO.md)。GEO 的源码位于独立仓库 [hac-ce/GEO](https://github.com/hac-ce/GEO)。

RAG 的精确编号检索、候选重排序、工具执行门禁、摘录式对话压缩和显式跨会话记忆的当前状态见 [docs/RAG_NEXT_STEPS.md](docs/RAG_NEXT_STEPS.md)。扩展评测与失败分析见 [docs/RAG_EVALUATION.md](docs/RAG_EVALUATION.md)。

这是一个面向多用户的 AI Bot 与知识库应用。Vue 提供登录、Bot、对话、文档和引用界面；Spring Boot 管理账号、Bot、会话和消息；Python LangGraph 执行聊天与工具；另一个 Spring Boot 服务负责多供应商网关路由。

```text
Vue 前端 (127.0.0.1:3005)
    │ 登录 Cookie + CSRF
    ▼
spring-bot (127.0.0.1:18080)
    ├─ 账号和 Bot：SQLite；引用记录：加密 SQLite
    ├─ 文档片段和向量：PostgreSQL + pgvector
    │ AGENT_SERVICE_TOKEN
    ▼
langgraph-agent (127.0.0.1:18100)
    │ OpenAI 兼容接口 + 网关 key
    ▼
spring-gateway (127.0.0.1:18200)
    ├─ 首选供应商
    └─ 备选供应商
```

## 目录和范围

- `spring-bot/`：Spring Security 表单登录、BCrypt 账号、管理员创建成员、每个用户独立的加密 SQLite Bot 数据、会话、消息、回合状态和 SSE 事件。
- `langgraph-agent/`：FastAPI 接受 Spring 服务令牌；LangGraph 编排模型节点和工具节点。内置计算、时间、单位、日期、网页搜索及 Bot 私有工作区文件读写工具；文件工具只读写当前用户/Bot 的 UTF-8 文件，不执行任意 shell 命令。文档使用 markdown-it-py 解析 Markdown、LangChain Text Splitters 切块、FastEmbed 生成本地 Embedding。设置 `RAG_EMBEDDING_BASE_URL` 后可改用外部 OpenAI 兼容服务。
- `spring-gateway/`：按网关 key、允许模型和候选供应商路由请求；限速和总额度写入 SQLite；供应商出现可重试错误时故障切换。
- `frontend/`：Vue 3 前端，使用 Vite 开发代理对接 Spring 的 Cookie、CSRF、Bot、会话和知识库接口；Tauri v2 可打包 Windows 桌面外壳。桌面程序仍需本机 Compose 服务运行，打包说明见 [deploy/README.md](deploy/README.md)。

知识库使用 PostgreSQL + pgvector，文档片段和向量按用户 ID、Bot ID 隔离；默认检索在数据库执行余弦距离排序，取最多 15 个向量候选，与精确编号候选合并，再选择最多 5 个片段进入模型上下文。候选可以经过有回退的 BM25 词面重排序。设置 `RAG_RERANK_MODE=cross_encoder` 后，向量与词面各取最多 8 个候选，加上精确编号候选，由本地 FastEmbed Cross-Encoder 重排；使用前要预下载模型，部署说明见 [deploy/README.md](deploy/README.md)。固定样本的离线召回与链路验证见 [docs/RAG_EVALUATION.md](docs/RAG_EVALUATION.md)，尚未测得真实模型的回答正确率。目前采用精确向量检索，尚未建立 HNSW/IVFFlat 近似索引。Bot 与会话保存在 SQLite，回合引用元数据在加密 Bot 库。Agent 采用模型工具调用后返回模型的循环，接近 ReAct 的“行动—观察”部分，但没有独立的 Planning & Executor 规划层，也没有显式 ReAct 思考轨迹。RAG 在进入 LangGraph 聊天图前检索。本地 Docker 部署已验证，真实 DeepSeek 的纯聊天和 `calculate` 工具调用已通过；新增的单位换算和日期工具以本地测试验证，网页搜索需要配置 Tavily Key 后再验收。两个示例供应商默认禁用，本地模拟测试不需要真实 API key。

RAG 路径：Vue 上传文件 → Spring 校验用户和 Bot → Python 提取 TXT/MD/CSV/JSON/PDF/DOCX 正文、切块并生成 Embedding → Spring 将片段与归一化向量写入 pgvector。发消息后，Spring 对问题生成向量，让 PostgreSQL 检索向量候选并补充精确编号候选，把最终最多 5 个引用片段作为低信任参考资料单独传给 LangGraph。Spring 在保存回答前校验 `[来源N]` 是否属于本回合检索来源；出现无效编号时将该回合标为失败。此校验不判断引用片段是否真的支持回答事实。前端可读取本回合记录的来源及原片段。扫描版 PDF 没有 OCR。原文件没有保存；重新索引需要在界面选择文件并重新上传。替换在一个数据库事务中删除旧索引并写入新索引，生成新的文档 ID；历史来源的元数据仍在，但被替换或删除的旧片段不可再打开。

PostgreSQL 数据卷中的文档正文和向量**没有采用原 SQLite 的应用层加密**。当前数据库仅映射到本机回环地址；正式部署时还要设置数据库访问控制、备份和静态数据加密。已有旧版 SQLite 知识表会在 Bot 首次启动时复制到 pgvector，旧表保留作恢复副本；迁移要求 `RAG_VECTOR_DIMENSIONS` 与旧向量维度一致。

## 构建

需要 JDK 21、Python 3.11+。两个 Java 子项目各自带 Maven Wrapper；首次构建需要下载依赖。

```powershell
cd D:\codefile\agent-learning\spring-langgraph-bot
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r .\langgraph-agent\requirements.txt
cd .\spring-bot
.\mvnw.cmd package
cd ..\frontend
npm install
npm run build
cd ..\spring-gateway
.\mvnw.cmd package
```

## 首次配置与启动

首次启动 `spring-bot` 会创建独立的 `accounts.db` 和管理员。密码至少 12 个字符。会话和引用数据使用单独的 32 字节主密钥加密；密钥丢失后现有加密 Bot 数据无法打开。先创建密钥和空来源目录：

```powershell
cd D:\codefile\agent-learning\spring-langgraph-bot
New-Item -ItemType Directory -Force .\data | Out-Null
if (-not (Test-Path .\data\bot.key)) {
  [IO.File]::WriteAllBytes((Join-Path (Get-Location) 'data\bot.key'), [Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
}
Set-Content .\spring-bot\model-sources.json '{}' -Encoding utf8
```

启动 pgvector。`compose.yaml` 使用 PostgreSQL 16 + pgvector，持久化卷为 `spring-langgraph-bot_rag_pg_data`，仅开放本机 `5433`。首次创建忽略版本管理的 `.env`；已有 `.env` 时不要覆盖，否则持久化数据库的密码会失配。Spring 第一次连接时会按所选 Embedding 模型维度创建表，该维度之后不能直接改动。

```powershell
cd D:\codefile\agent-learning\spring-langgraph-bot
if (-not (Test-Path .env)) {
  $secret = [Convert]::ToBase64String([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)).TrimEnd('=').Replace('+','-').Replace('/','_')
  Set-Content .env "RAG_PG_PASSWORD=$secret" -Encoding utf8
}
docker compose up -d rag-postgres
docker compose ps
```

在三个终端分别启动服务。以下值仅是示意，部署时换成自己的长随机令牌。所有服务默认只监听本机。

```powershell
# Bot 终端
$env:BOT_DB_PATH='D:\codefile\agent-learning\spring-langgraph-bot\data\accounts.db'
$env:BOT_MASTER_KEY_FILE='D:\codefile\agent-learning\spring-langgraph-bot\data\bot.key'
$env:BOT_ADMIN_USERNAME='admin'
$env:BOT_ADMIN_PASSWORD='replace-with-a-long-password'
$env:BOT_MODEL_SOURCES_FILE='D:\codefile\agent-learning\spring-langgraph-bot\spring-bot\model-sources.json'
$env:BOT_GATEWAY_KEY='replace-with-a-long-random-gateway-key'
$env:AGENT_URL='http://127.0.0.1:18100'
$env:AGENT_SERVICE_TOKEN='replace-with-a-long-random-service-token'
$env:RAG_PG_JDBC_URL='jdbc:postgresql://127.0.0.1:5433/bot_rag'
$env:RAG_PG_USER='bot_rag'
$env:RAG_PG_PASSWORD=((Get-Content .env | Where-Object { $_ -like 'RAG_PG_PASSWORD=*' } | Select-Object -First 1) -split '=',2)[1]
$env:RAG_VECTOR_DIMENSIONS='384' # 默认本地模型的维度；外部模型需改为其实际维度
java -jar .\spring-bot\target\spring-bot-0.1.0-SNAPSHOT.jar
```

```powershell
# Agent 终端；令牌须与 Bot 相同
$env:AGENT_SERVICE_TOKEN='replace-with-a-long-random-service-token'
# 可选：配置 Tavily 网页搜索工具
# $env:TAVILY_API_KEY='your-tavily-key'
# 默认使用本地 FastEmbed 多语言模型，无需 Embedding API Key。
# 可选：设置 RAG_EMBEDDING_BASE_URL、RAG_EMBEDDING_MODEL，改用外部服务。
# 若外部服务需要认证，再设置 RAG_EMBEDDING_API_KEY。
cd D:\codefile\agent-learning\spring-langgraph-bot\langgraph-agent
..\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 18100
```

```powershell
# 网关终端；先复制 spring-gateway/gateway.example.json 为 gateway.json
$env:SPRING_GATEWAY_CONFIG_FILE='D:\codefile\agent-learning\spring-langgraph-bot\spring-gateway\gateway.json'
$env:SPRING_GATEWAY_USAGE_DB='D:\codefile\agent-learning\spring-langgraph-bot\data\gateway-usage.db'
$env:BOT_GATEWAY_KEY='replace-with-a-long-random-gateway-key'
java -jar D:\codefile\agent-learning\spring-langgraph-bot\spring-gateway\target\spring-gateway-0.1.0-SNAPSHOT.jar
```

```powershell
# 前端终端；Vite 将 /api、/login、/logout 代理到 Spring Bot
cd D:\codefile\agent-learning\spring-langgraph-bot\frontend
npm run dev
```

Bot 启动后，登录并调用 `GET /api/me` 取得稳定的用户 ID。将 `spring-bot/model-sources.example.json` 复制为 `model-sources.json`，把其中的 `REPLACE_WITH_API_ME_ID` 换成该 ID；网关配置的 `ownerUserId` 也填写该 ID。两个 JSON 的模型名必须一致。`BOT_GATEWAY_KEY` 是 Bot 调用网关的凭据；供应商 API key 则分别用 `PRIMARY_PROVIDER_API_KEY`、`BACKUP_PROVIDER_API_KEY` 环境变量配置。真实供应商接入时再替换 URL 和模型名，并将相应供应商设为 `enabled: true`。

## 本地模拟验证

在项目根目录，用已安装 Python 依赖的虚拟环境运行：

```powershell
.\.venv\Scripts\python.exe .\spring-gateway\test_langgraph_integration.py
.\.venv\Scripts\python.exe .\spring-gateway\test_full_chain.py
```

脚本启动两个模拟供应商：首个返回 503，网关转向第二个。第二个以流式工具调用触发 `calculate`。完整链路脚本还启动临时 pgvector 容器；默认使用模拟 Embedding 服务，设置 `RAG_TEST_LOCAL_EMBEDDING=1` 后使用真实本地模型。测试上传一份文档，验证数据库检索片段进入模型请求，并检查回答、来源、片段接口和跨用户隔离。测试使用临时数据库和随机加密密钥，停止时删除临时容器。外部模式的 `RAG_EMBEDDING_BASE_URL` 指向独立的 OpenAI 兼容 Embedding 服务；当前 Spring 网关只实现聊天补全接口，没有 Embedding 路由。

## 本地 Embedding 与检索评测

默认 Embedding 模型是 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`，输出归一化的 384 维向量，不需要 API Key；首次运行会下载约 220 MB 模型文件。Markdown 由 markdown-it-py 识别章节、段落和表格，表格行带上列名和章节标题；LangChain RecursiveCharacterTextSplitter 按模型 token 上限切块，其他格式也用同一分割器。每份文档最多 120 个片段，因此较长的文档可能收到 413。Spring 使用 pgvector 的余弦距离操作符查询按用户和 Bot 过滤的片段，查询和引用保存代码只负责业务边界，并未自行实现向量相似度算法。若设置 `RAG_EMBEDDING_BASE_URL` 和 `RAG_EMBEDDING_MODEL`，Agent 改用外部 OpenAI 兼容 Embedding 服务，并要求配置对应的 `RAG_VECTOR_DIMENSIONS`。更换模型后需重新生成文档向量；现有 pgvector 表的维度不能直接改动。旧版已经上传的 Markdown 文档需删除并重新导入才能获得新的切块。

```powershell
$env:RAG_TEST_LOCAL_EMBEDDING='1'
.\.venv\Scripts\python.exe .\spring-gateway\test_full_chain.py
Remove-Item Env:RAG_TEST_LOCAL_EMBEDDING
.\.venv\Scripts\python.exe .\langgraph-agent\evaluate_rag.py
.\.venv\Scripts\python.exe .\langgraph-agent\evaluate_retrieval.py
```

本地模型全链路测试通过了上传、pgvector 写入、检索、来源接口、Markdown 表格行和用户隔离。检索评测固定使用测试集中的 3 份实际说明文档、共 88 个片段，以及 6 个有答案问题和 10 个无答案问题。“包含正确事实的片段”Recall@1 为 5/6，Recall@3 与 Recall@5 均为 6/6；首位片段对应正确事实和来源的比例为 5/6。原来的通用切块在同一批文档上 Recall@1 为 3/6，Recall@3 与 Recall@5 为 4/6。10 道无答案问题中，8 道仍有片段超过现有 0.28 相似度阈值，说明阈值不能证明片段包含答案；因此回答提示词要求模型只根据片段中明确给出的事实作答，没有证据时说明无法确定。评测不调用真实聊天模型，尚未验证最终回答是否遵循该要求或引用是否准确。FlashRank 的多语言候选模型在中英混合问题的试排中把无答案片段排到正确事实前面，因此没有接入生产检索。

上述是早期六题基线。扩展到 24 道有答案题、10 道无答案题后的向量、线上规则模拟、词面检索与切块大小对照，见 [检索评测报告](docs/RAG_EVALUATION.md)；该评测同样不计算最终回答正确率。
