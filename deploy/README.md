# Nginx + Docker Compose 部署

`compose.deploy.yaml` 构建 Vue/Nginx、Spring Bot、LangGraph Agent、Spring Gateway，并启动独立 PostgreSQL。只有 Nginx 端口映射到宿主机；Nginx 把 `/api/`、`/login`、`/logout` 代理到 Spring Bot，对 SSE 事件关闭缓冲。浏览器使用同一来源的 Cookie 与 CSRF。容器内服务通过 Compose DNS 互访；允许的内部主机名由精确匹配的环境变量指定，本机开发默认仍只允许回环地址。

网关默认启用 Redis 滚动窗口限流。新增或升级部署前在 `deploy/deploy.env` 设置随机 `GATEWAY_REDIS_PASSWORD`；Compose 启动只对内部网络开放的 `gateway-redis`，启用 AOF 和独立数据卷。网关通过 Reactive Redis 执行 Lua，将当前 Key 的过期记录清理、数量判断和请求登记原子化；超额返回 429 与 `Retry-After`，Redis 故障返回 503，不自动降级为放行。更多说明和双实例压测见 [网关限流与压测](../docs/GATEWAY_REDIS_LOAD.md)。

首次部署创建配置文件。已有文件不要覆盖：

```powershell
cd D:\codefile\agent-learning\spring-langgraph-bot
if (-not (Test-Path .\deploy\deploy.env)) { Copy-Item .\deploy\deploy.env.example .\deploy\deploy.env }
if (-not (Test-Path .\deploy\config\model-sources.json)) { Copy-Item .\deploy\config\model-sources.example.json .\deploy\config\model-sources.json }
if (-not (Test-Path .\deploy\config\gateway.json)) { Copy-Item .\deploy\config\gateway.example.json .\deploy\config\gateway.json }
```

编辑 `deploy/deploy.env`，设置管理员密码、随机 `AGENT_SERVICE_TOKEN`、`BOT_GATEWAY_KEY`、`RAG_PG_PASSWORD`。管理员密码至少 12 字符。若要启用基于 LangChain Tavily 集成的网页搜索，设置 `TAVILY_API_KEY`；未配置时不会向模型开放搜索工具。Agent 模式下发送“记住：...”可保存当前用户明确指定的信息，并在同一 Bot 的后续会话中读取；右侧“记忆”面板支持查看、手动添加和删除。若要从其他机器访问，将 `PUBLIC_BIND_IP` 改为服务器监听地址；公网使用时在 Nginx 前配置 HTTPS/TLS。现有本机 `.env` 不参与此部署。

```powershell
docker compose --env-file .\deploy\deploy.env -f .\compose.deploy.yaml config --quiet
docker compose --env-file .\deploy\deploy.env -f .\compose.deploy.yaml up -d --build
docker compose --env-file .\deploy\deploy.env -f .\compose.deploy.yaml ps
```

默认访问 `http://127.0.0.1:8088/`。首次启动的来源目录和网关路由是空的，登录可用但尚不能创建可调用模型的 Bot。登录后通过 `GET /api/me` 获取用户 ID，把它写入 `deploy/config/model-sources.json` 的顶层键和 `deploy/config/gateway.json` 的 `ownerUserId`。配置结构参照 `spring-bot/model-sources.example.json` 与 `spring-gateway/gateway.example.json`。容器部署时来源目录的 `baseUrl` 改为 `http://spring-gateway:18200/v1`。供应商使用真实 HTTPS URL 和模型名，启用的供应商 API key 放在 `deploy/deploy.env`。两份 JSON 的模型名必须一致；服务按请求重新读取文件，修改后无需重建镜像。

## 外部工具（MCP）

管理员在 `deploy/mcp/mcp-servers.json` 登记 MCP 服务（格式见 `mcp-servers.example.json`），并在 `deploy/deploy.env` 设置 `MCP_SERVERS_FILE=/config/mcp/mcp-servers.json`；HTTP 服务的主机名必须写进 `MCP_ALLOWED_HOSTS`（逗号分隔，只允许内部服务名）。每个服务用 `tools` 列出允许暴露的工具，服务端多出来的工具会被忽略；`sensitive` 中的工具有副作用，每次调用前都会在页面上请用户确认。用户只能在 Bot 设置里从登记过的工具中勾选，不能自己填写命令或地址。

内置服务 `builtin` 始终可用：日期差、日期加减、时区换算、编码/哈希、文本对比、JSON 校验与取值，以及 `fetch_url` 读取网页。`fetch_url` 只访问公网地址（请求前、每次重定向、实际连接的地址都会检查，只允许 80/443 端口），并且每次调用都需要用户确认，防止被注入的指令把数据拼进 URL 带出去。

代码执行由独立的 `code-sandbox` 容器提供（`run_python`、`run_shell`），把示例配置复制为 `mcp-servers.json` 并设置 `MCP_SERVERS_FILE` 即可启用。隔离分两层：容器只连在 `internal` 网络上（不能上网、访问不到数据库和 Spring），根文件系统只读，只保留启动子进程所需的 6 项 Linux 权限；每次执行换一个独立的低权限 uid 和临时目录，限制 CPU 8 秒、内存 256 MB、文件 8 MB、16 个进程，10 秒超时后结束该 uid 的全部进程并删除目录。`python code-sandbox/test_sandbox.py` 在真实容器里逐项验证这些限制，结果见 `docs/MCP_TOOLS_SANDBOX.md`。

## RAG 模型与混合检索

检索默认使用 `jinaai/jina-embeddings-v2-base-zh`（中英双语，768 维，约 640 MB）做向量召回，jieba 分词词面索引和精确编号作为另外两路候选，再用本地 Cross-Encoder `BAAI/bge-reranker-v2-m3-int8` 重排（`RAG_RERANK_MODE=cross_encoder`），重排分数低于 `RAG_MIN_RERANK_SCORE`（默认 -3）的片段不送给模型。聊天请求只读本地模型缓存，重排模型缺失时回退到 BM25。首次部署前在 `model_cache` 数据卷预下载两个模型：

```powershell
docker compose --env-file .\deploy\deploy.env -f .\compose.deploy.yaml run --rm --no-deps langgraph-agent python -c "from fastembed import TextEmbedding; from fastembed.rerank.cross_encoder import TextCrossEncoder; TextEmbedding('jinaai/jina-embeddings-v2-base-zh', cache_dir='/models/.cache/fastembed'); TextCrossEncoder('BAAI/bge-reranker-v2-m3-int8', cache_dir='/models/.cache/fastembed')"
docker compose --env-file .\deploy\deploy.env -f .\compose.deploy.yaml up -d --force-recreate langgraph-agent spring-bot
```

从旧版本（384 维 MiniLM）升级时，Spring Bot 启动后会在后台用已保存的片段正文重新生成向量和词面索引，每份文档单独一个事务；重建完成前旧文档暂时检索不到，日志会打印 `RAG re-index finished`。如需回到旧模型，设置 `RAG_LOCAL_EMBEDDING_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` 与 `RAG_VECTOR_DIMENSIONS=384`。评测结果见 `docs/RAG_EVALUATION.md`。

## 上下文 token 预算

历史裁剪按目标模型的真实分词器计数：模型名含 `deepseek` 用 DeepSeek-V3 的 `tokenizer.json`，其他模型用 tiktoken `o200k_base`，二者在镜像构建时下载到 `/opt/tokenizers`、`/opt/tiktoken`（可用构建参数 `HF_ENDPOINT` 指向镜像站）；缺失时自动回退到“UTF-8 字节数 / 3”的保守估算。总预算由 `AGENT_CONTEXT_TOKENS`（默认 12000）控制，可用 `AGENT_TOKENIZER=deepseek|o200k|estimate` 强制指定。对比数据见 `docs/CONTEXT_BUDGET.md`。

## Windows 桌面客户端

Tauri 桌面客户端复用 Vue 前端，并连接当前机器上 Compose 启动的服务。它本身不捆绑 Java、LangGraph、PostgreSQL 或模型服务，因此先启动上面的 Docker Compose，再启动桌面程序。默认 API 地址为 `http://127.0.0.1:8088`。Compose 默认设置 `SameSite=None` 和 `Secure` Cookie，允许桌面 WebView 携带登录会话；服务仍只绑定回环地址。

在 `frontend` 目录运行：

```powershell
npm ci
npm run desktop:dev
```

构建 Windows 安装程序：

```powershell
npm run desktop:build
```

构建需要 Rust MSVC 工具链、Visual Studio C++ Build Tools、WebView2 Runtime 和 NSIS。安装程序位于 `frontend/src-tauri/target/release/bundle/nsis/`。修改桌面服务地址时编辑 `frontend/.env.desktop`；如地址不再是回环源，还要同步收紧和更新 Spring CORS、Cookie 与 Tauri CSP 配置。

Agent 的“工作区文件”工具只允许在 `/workspace/<用户 UUID>/<Bot UUID>/` 中列目录、读写 UTF-8 文本和创建目录。它不执行任意 shell 命令；单次写入最多 64 KB，读取最多 256 KB。Compose 使用 `bot_workspaces` 命名卷持久化文件。Bot 与对话删除入口会清理关联记录；存在排队或运行中的回复时，服务端会拒绝删除。

DeepSeek Bot 会尝试通过供应商 `/user/balance` 接口读取账户余额并展示币种与总余额。此数值是账户余额，不是 token 剩余额度；其他供应商目前返回“余额查询不可用”。

## 本机并发冒烟测试

`spring-bot/load_test.py` 测已登录后的 Bot、会话、消息和来源读取接口，并临时创建/删除一个空 Bot 与会话；它不会提交模型回合。随后会为一个会话打开 33 个 SSE 连接，验证 32 条连接上限、超限返回 503，以及 15 秒心跳。它适合验证本机部署和回归行为，不代表生产容量承诺。

```powershell
$env:LOAD_TEST_USERNAME='testuser'
$env:LOAD_TEST_PASSWORD='your-test-password'
python .\spring-bot\load_test.py
Remove-Item Env:LOAD_TEST_USERNAME,Env:LOAD_TEST_PASSWORD
```

`bot_data` 保存账号库、加密会话库和首次生成的 32 字节主密钥；`gateway_data` 保存额度库；`rag_pg_data` 保存文档及向量；`model_cache` 保存本地 Embedding 模型。备份时必须同时保存 `bot_data` 和 `rag_pg_data`；丢失主密钥无法解密 Bot 数据。不要对已有数据卷执行 `down -v`。未预下载时，首次文档导入会下载约 640 MB 的本地 Embedding 模型。当前网关仅提供聊天补全路由；真实 DeepSeek 的纯聊天与 `calculate` 工具调用已验证，单位换算和日期工具有本地测试，网页搜索需要配置 Tavily Key 后再验收，其他供应商也需要各自验收。Docker 镜像构建阶段使用 `deploy/maven-settings.xml` 指向阿里云 Maven 镜像，以避开此环境中 Maven Central 对容器请求返回的 403。
