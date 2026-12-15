# Agent-stdio、Claude Code 与 DeepSeek Harness 面试专题

## 一分钟介绍

我做的是一个面向多用户的 Agent 工作台。Spring Boot 负责登录、Bot 和会话归属、异步回合与引用来源。Python 用 LangGraph 编排模型、工具、人工确认和可选复核，Spring 模型网关独立负责 Key、限流和供应商路由。跨回合长历史用滚动摘要，回合内每次模型调用前控制工具结果大小。文件写入先确认，再从保存的图状态继续。我们也通过 MCP 的 stdio 传输接了一个只读工具，验证了工具发现、执行和结果回传。

## 三种系统的运行模式

| 维度 | Agent-stdio | Claude Code | 原 Boost-bot 接入 DSH |
| --- | --- | --- | --- |
| 主要目标 | 多用户 Bot 工作台、文档问答和受控工具执行 | 面向仓库和开发流程的编程助手 | Node Bot 承接产品会话，DSH 提供可嵌入的 Agent 运行时 |
| Agent 循环 | 应用用 LangGraph 明确写出节点和条件边 | Claude Code 自己的运行时执行工具循环 | Node 用 DSH SDK 启动宿主，DSH 运行模型和工具循环 |
| 扩展 | LangChain `@tool` 注册 Python 工具，MCP 可以接进程外工具 | 工具、skills、hooks、MCP、子 Agent | Cordis 插件注入服务，通过 `ctx.tools.register` 注册工具，也能监听工具事件 |
| 上下文 | 跨回合滚动摘要，回合内工具结果预算，RAG 按用户和 Bot 检索 | 工具结果管理与会话压缩，压缩后可重新加载项目规则和记忆 | DSH 提供会话、压缩等能力，Boost-bot 再通过插件和桥接拼装业务数据 |
| 暂停与恢复 | Spring 保存业务回合和决定，LangGraph checkpoint 恢复图状态 | 支持恢复会话，文件快照另用于撤销文件编辑 | DSH 提供会话持久化和审批机制，Boost-bot 的宿主与插件负责业务映射 |
| 多 Agent | 可配置模型复核节点，对草稿与证据做一次检查 | 子 Agent 可独立跑工具循环，有独立上下文和工具范围 | DSH 有子 Agent 等扩展机制，原项目另外有 Bot 协作插件 |

Claude Code 内部调用顺序以此前公开流传的 CLI 快照为观察样本，功能层面的说法对照官方文档。DeepSeek Harness 的公共文档描述上游能力，原 Boost-bot 接法参考本地 `bot/backend/src/agent/host.ts` 和 `bot/dsh-runtime/plugins/`。

## 常见追问

### 一条消息怎么走完整个 Agent 回合？

Spring 校验用户及 Bot、会话归属，记录消息和回合，然后后台执行。Python 的模型节点经网关访问供应商。模型返回工具请求时，条件边进入检查和工具节点，结果带着 `tool_call_id` 回到模型。模型完成回答后，可选复核节点检查草稿。Spring 核对引用来源，再将最终消息和回合状态一起提交。

### 用户点允许后，凭什么不会执行另一条工具调用？

页面拿到某个回合的审批 ID 和操作，提交时 Spring 校验登录身份、资源归属、回合状态和审批 ID。确认和回合重新入队在同一事务里。Python 用 `Command(resume=...)` 把决定送回保存的 interrupt，工具节点再检查动作与路径。拒绝时，模型收到一条对应的工具拒绝结果，仍能结束本轮。

### checkpoint 和会话摘要各记了什么？

会话摘要记录早期对话事实，用于之后的模型输入。checkpoint 记录当前回合的图节点状态和已经取得的工具结果，用 `turnId` 找回来。Spring 还保存原回合实际采用的 RAG 证据和引用。模型请求中断时可以重新发起该节点的调用。文件变更额外保存调用收据，完成过的写入不会自动重做，结果未知的写入会提示核对。

### MCP 和模型的 function calling 如何配合？

模型 function calling 返回工具名与参数，Agent 决定执行。MCP 是 Agent 与工具服务之间的 JSON-RPC 协议。`tools/list` 给出 `name`、`description`、`inputSchema`，`tools/call` 带工具名和实际参数。当前日期差工具走本地 stdio，Agent 启动固定 Python 子进程，通过 stdin/stdout 交换协议消息，把得到的结果包装成模型认识的工具消息。模型请求仍然走 Spring 网关。

### DSH 的插件名、工具名和节点名分别是什么？

以原项目的 `amb-memory` 为例。插件的 `name` 标识插件，`inject = ['tools']` 声明它依赖 DSH 的工具服务。插件加载后调用 `ctx.tools.register(defineTool(...))` 注册 `remember`、`forget`、`recall`。模型调用时使用工具名。LangGraph 的 `agent`、`approve_tools`、`tools` 则是我们定义的流程节点；一个工具节点能分发给多个工具。

### 为什么选 LangGraph？

我们的业务需要让会话状态、用户确认、文档证据和复核都能接进 Spring 的回合流程。显式图方便定位新增分支，也方便写测试证明哪一步允许执行。代价是工具权限、持久化、故障恢复和产品 UI 仍需要团队自己实现。DSH 适合直接复用完整 Agent 运行时再写插件，Claude Code 适合使用现成的编程助手。

### 面试时哪些地方可以讲得更具体？

用一条写文件任务演示。假设模型要求写 `notes.md`，Python 先暂停，Spring 保存 `awaiting_approval`，用户确认后用同一个 `turnId` 继续。若工具已经成功写入，接着模型进程中断，恢复时模型可以用已有工具结果继续回答。这个测试能把状态机、持久化、工具调用和幂等讲在同一个例子里。当前实现针对单实例部署，跨进程恢复依赖同一个数据卷和加密密钥。可选复核 Bot 是固定节点，Claude Code 的子 Agent 则有自己的上下文和工具循环。

## 参考资料

- [Claude Code 工作原理](https://code.claude.com/docs/en/how-claude-code-works) · [上下文窗口](https://code.claude.com/docs/en/context-window) · [文件快照](https://code.claude.com/docs/en/checkpointing)
- [DeepSeek Harness 架构和工具执行](https://deepseek-harness.github.io/deepseek-harness/en/reference/)
- [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts) · [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence)
- [MCP 工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)
