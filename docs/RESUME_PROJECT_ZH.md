# 简历项目经历：多用户 AI Bot 与知识库平台

## 可直接放进简历的版本

**多用户 AI Bot 与知识库平台｜Vue 3、Spring Boot、Spring Security、LangGraph、FastAPI、PostgreSQL/pgvector、Docker、Nginx**

项目面向多用户、多 Bot 的 AI 对话场景，支持账号登录、Bot 配置、会话与历史消息管理、纯聊天、Agent 工具调用、文档问答及多供应商模型路由。整体由 Vue 前端、Spring Bot 服务、Python LangGraph Agent、Spring 模型网关和 PostgreSQL/pgvector 组成，通过 Nginx 提供统一入口。

- **Bot 与会话业务：**基于 Spring Boot 实现 Bot 创建与配置、会话、消息、回合状态和历史记录；把用户问题、Bot 系统提示词、上下文及工具配置组织为模型请求。提供 SSE 会话事件，前端展示回答和检索来源，后端记录工具调用结果。
- **身份与数据隔离：**使用 Spring Security 实现表单登录、BCrypt 密码校验、Session Cookie 和 CSRF 防护；按稳定用户 ID 校验 Bot 与会话归属，为不同用户维护独立的加密 SQLite Bot 数据库。Spring 调用 Agent 使用独立服务令牌，网关 key 和供应商 API key 仅在服务端使用。
- **Agent 与模型调用：**使用 LangGraph 构建模型节点和工具节点，完成模型发起工具调用、执行 `calculate` / `current_time`、将工具结果送回模型的循环；区分纯聊天与 Agent 模式。Spring 网关按网关 key 校验可用模型、限速和累计请求额度，映射到供应商 API key，并按候选供应商顺序处理可重试错误和故障切换。
- **文档问答：**支持 TXT、Markdown、CSV、JSON、PDF、DOCX 导入；使用文档解析、LangChain Text Splitters、FastEmbed 和 pgvector 完成切块、向量化、按用户及 Bot 隔离的余弦检索。为每轮回答保存来源标签和片段位置，校验引用编号；文档替换采用单个 PostgreSQL 事务和新文档 ID，避免旧引用指向替换后的内容。
- **部署与验证：**使用 Docker Compose 编排 Vue/Nginx、Spring Bot、LangGraph、Spring 网关和 pgvector；处理容器间 `127.0.0.1` 无法互访、Nginx 登录重定向丢失端口、SSE 代理缓冲，以及容器构建访问 Maven Central 返回 403 等问题。模拟双供应商完整链路覆盖故障切换、RAG、引用和跨用户隔离；真实 DeepSeek 请求验证纯聊天与计算工具调用。

## 项目业务链路

用户在 Vue 页面登录，Spring Security 验证身份并建立 Session。用户选定自己的 Bot 和会话后发送消息，Spring 校验归属、保存回合并读取 Bot 的模型来源、系统提示词及工具配置。若 Bot 有文档，Spring 先生成问题向量，在 pgvector 中按用户与 Bot 范围检索片段，把带编号的来源加入上下文。LangGraph 调用模型；Agent 模式下模型可调用工具并继续生成答案。模型请求经 Spring 网关按 key、模型权限、额度和候选供应商配置路由到上游。最终回答通过 Spring 保存，前端显示消息、工具结果及本轮来源。

## 遇到并解决的技术问题

1. **多层请求中的身份和密钥边界：**浏览器只持有登录 Cookie；Spring 校验用户与 Bot 的归属。Spring 与 Agent 使用服务令牌，模型请求使用网关 key，网关再从环境变量读取上游 API key。用户 ID 用于数据归属，不作为可伪造的调用凭据。
2. **容器服务地址与访问限制：**本机回环地址放进容器后只指向容器自身。为 Agent、网关和 PostgreSQL 增加精确的内部 DNS 主机名允许列表，并保持本机开发时默认只允许回环地址。
3. **Nginx 的登录与流式事件：**反向代理转发时保留完整 Host 和端口，修复登录后跳到错误端口的问题；对 SSE 事件关闭代理缓冲、设置合理的读取超时，使事件能及时到达浏览器。
4. **文档替换和引用一致性：**先解析新文件，再用数据库事务替换文档索引；新内容使用新 ID，旧回合的来源元数据保留，但旧片段不再可访问。保存回答前检查 `[来源N]` 是否属于本回合检索结果，拦截虚构编号。
5. **容器构建的依赖下载：**定位到容器访问 Maven Central 返回 403、宿主机访问正常的差异，给镜像构建阶段配置可达的 Maven 镜像，完成整套 Compose 构建和启动。

## 验证范围与边界

- 自动化完整链路覆盖登录、Bot 与会话、模拟供应商故障切换、工具调用、文档上传与检索、引用、文档替换、跨用户隔离。
- Docker 环境已验证 Nginx 入口、登录、健康接口、Bot 列表和服务间访问。真实 DeepSeek 已验证纯聊天和 `calculate` 工具调用，网关用量记录显示请求经 DeepSeek 路由完成。
- 当前只验证了一个真实供应商；双供应商切换通过模拟服务测试。引用编号检查不能证明引用内容支持答案，真实模型的文档问答质量也尚未系统评估。
