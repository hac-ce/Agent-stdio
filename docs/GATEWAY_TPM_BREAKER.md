# 网关 Token 限流（TPM）、用量计费与供应商熔断

日期：2026-12-14。真实模型调用数：0（全部使用本地模拟上游）。

## 1. Token 限流与用量记账

### 流程

1. 鉴权、模型校验之后，网关对转发请求估算 token：`ceil(转发 JSON 的 UTF-8 字节数 / 3) + 补全预算`。补全预算取 `max_completion_tokens`，其次 `max_tokens`，都没有则用 `gateway.tpm.default-completion-tokens`（默认 1024）。估算偏保守，目的是准入而不是计费。
2. 顺序：请求数窗口（原有 `requestsPerMinute`）→ token 窗口预留 → SQLite 总额度与请求登记 → 按候选供应商转发。若 token 已预留但 SQLite 总额度拒绝，会把预留退回为 0。
3. 窗口为过去 60 秒滑动窗口，按 Key ID 的 SHA-256 区分（与原限流器一致，不含任何密钥）。已用量 + 本次估算 > `tokensPerMinute` 时返回 429 和 `Retry-After`（按最早需要过期的预留计算）。单次估算本身就超过 `tokensPerMinute` 时直接 429（无 Retry-After，等待也无用）。
4. 流式请求（`stream: true`）：若客户端没有 `stream_options`，网关注入 `{"include_usage": true}`；若有 `stream_options` 对象但没有 `include_usage`，补上 `true`；客户端显式写了 `include_usage: false` 则尊重它（该请求按估算计）。可用 `GATEWAY_INJECT_STREAM_USAGE=false` 关闭注入（针对不支持该参数的供应商）。
5. 响应透传时用 `UsageTap` 旁路读取字节：只读 DataBuffer、不移动读指针、不缓冲整个流、不改写内容。SSE 按行解析 `data:` 事件，保留最后一个对象型 `usage`（单行上限 256 KB）；非流式 JSON 最多复制 4 MB，在结束时解析 `usage`。
6. 请求结束（完成、出错或客户端断开）时只结算一次：
   - 有 `usage`：把预留改为实际 `total_tokens`（无则 prompt+completion），少退多补；
   - 供应商已响应但没有 `usage`：保留估算值；
   - 没有任何供应商成功响应（全部失败/熔断/被拒）：预留改为 0。
7. **关于额外的 usage 块：**网关注入 `include_usage` 后，客户端会多收到一个 `choices: []` 且带 `usage` 的 OpenAI 标准末尾块。决定**保留不剥离**：剥离需要重组 SSE 事件，违背"客户端收到的字节与上游一致"；该块是 OpenAI 规范格式，本项目中 LangGraph Agent 使用的 `langchain_openai.ChatOpenAI` 能正常处理（集成测试已回归），仓库中没有按 `choices[0]` 硬取的自定义解析器。

### 两种模式

| 模式 | token 窗口存储 | 说明 |
| --- | --- | --- |
| `GATEWAY_RATE_LIMIT_MODE=local`（默认） | SQLite `gateway_requests.reserved_tokens` | 与原 local 请求数限流一致：在 `reserve` 的 `BEGIN IMMEDIATE` 事务里求和近 60 秒预留并插入；结算时更新该行 |
| `redis` | Redis ZSET（预留 ID → Redis TIME 毫秒）+ HASH（预留 ID → token 数） | `redis/token-window.lua` 原子执行：清理过期、求和、判断、登记、设 TTL；`redis/token-adjust.lua` 把仍在窗口内的预留改为实际值。键为 `<namespace>tpm:{sha256(keyId)}` 与 `...:amounts`，hash tag 保证同槽 |

Redis 故障时，启用 TPM 的 Key 预留返回 503（不放行），与请求数限流一致；结算（adjust）失败为尽力而为，保留估算直到过期。

### 持久化与查询

`gateway_requests` 通过幂等迁移（`PRAGMA table_info` 检查后 `ALTER TABLE ADD COLUMN`，在 `BEGIN IMMEDIATE` 中执行，旧库可直接升级）新增：`estimated_tokens`、`reserved_tokens`、`prompt_tokens`、`completion_tokens`、`total_tokens`、`finished_at`。旧行 token 列为 0/NULL。

`GET /v1/usage?days=7[&keyId=...]`：走现有 `/v1/` 网关 Key 鉴权。普通 Key 只能查自己（指定他人 keyId 返回 403）；`"admin": true` 的 Key 可查全部或指定 Key。按 UTC 日、keyId、model 分组返回：`requests`、`succeeded`、`requestsWithUsage`、`promptTokens`、`completionTokens`、`totalTokens`、`accountedTokens`（计入 TPM 的量，含估算）、`cost`、`currency`。`cost` = (prompt × promptPer1M + completion × completionPer1M) / 1e6，只统计有实际 usage 的请求；模型未配置价格时为 `null`。

## 2. 供应商熔断

手写的进程内熔断器（未引入 Resilience4j，避免新增依赖），每个 provider ID 一个：

- 计数的失败与故障转移完全相同：连接错误、429、5xx、在响应开始前超时。响应头到达即记成功；400 等非重试错误也记成功（供应商可达）。流式开始后的中途错误不计入。
- CLOSED：连续失败达到 `failure-threshold` → OPEN。
- OPEN：候选列表中直接跳过该供应商，不发请求；冷却 `open-seconds` 后进入 HALF_OPEN。
- HALF_OPEN：最多 `half-open-max-calls` 个并发试探请求；试探成功 → CLOSED，试探失败 → 重新 OPEN 并重新计时。客户端取消时释放试探名额。
- 一条路由的所有候选都因熔断被跳过（一个都没真正请求）时，立即返回 503 + `Retry-After`（最短剩余冷却秒数）；有候选真正尝试过但都失败时仍为原来的 502。
- `GET /v1/admin/breakers`（仅 admin Key）返回开关、阈值配置和每个供应商的 `state`、`consecutiveFailures`、`retryAfterMillis`、`failures`、`successes`、`shortCircuited`、`timesOpened`、`lastTransitionAt`。

## 3. 配置项

网关配置文件（`gateway.example.json`，全部可选，旧配置无需修改）：

| 位置 | 键 | 默认 | 含义 |
| --- | --- | --- | --- |
| `keys[]` | `tokensPerMinute` | 0 | 每 Key 60 秒滑动窗口 token 上限，0/缺省为关闭 |
| `keys[]` | `admin` | false | 可查询全部 Key 用量和熔断状态 |
| 顶层 | `prices` | 无 | `{"<网关模型名>": {"promptPer1M": 2.0, "completionPer1M": 8.0, "currency": "CNY"}}`，仅用于用量报表 |

环境变量（`application.properties`）：

| 环境变量 | 属性 | 默认 |
| --- | --- | --- |
| `GATEWAY_TPM_DEFAULT_COMPLETION_TOKENS` | `gateway.tpm.default-completion-tokens` | 1024 |
| `GATEWAY_INJECT_STREAM_USAGE` | `gateway.usage.inject-stream-usage` | true |
| `GATEWAY_BREAKER_FAILURE_THRESHOLD` | `gateway.breaker.failure-threshold`（0 = 关闭熔断） | 5 |
| `GATEWAY_BREAKER_OPEN_SECONDS` | `gateway.breaker.open-seconds` | 30 |
| `GATEWAY_BREAKER_HALF_OPEN_MAX_CALLS` | `gateway.breaker.half-open-max-calls` | 1 |

## 4. 测试命令

```bash
bash spring-gateway/mvnw -B -q -ntp -f spring-gateway/pom.xml package
.venv/Scripts/python.exe spring-gateway/test_gateway_tpm_breaker.py [--redis-port 6379] [--output tmp/tpm.json]
.venv/Scripts/python.exe spring-gateway/test_langgraph_integration.py
```

脚本启动打包后的网关 jar（`-Xmx256m`），连接 4 个本地模拟 OpenAI 兼容上游（固定返回 usage）。熔断参数在测试中设为阈值 3、冷却 2 秒。local 模式部分总是运行；Redis 部分在提供 `--redis-port`/`GATEWAY_TEST_REDIS_PORT` 或 Docker 可用（启动 `redis:8.2.3-alpine`）时运行，否则打印 `SKIP redis` 并跳过。CI（`.github/workflows/ci-cd.yml`）在 Redis 压测步骤后运行此脚本，CI 上有 Docker 时会覆盖真实 Redis。

## 5. 实测结果

环境：Windows 11，Java 21.0.13，同机模拟上游，单次运行；不包含真实模型、Nginx、Spring Bot。

**(a) TPM 拒绝**（local 模式，`tokensPerMinute=1000`，`max_tokens=100`，上游每次报告 prompt 200 + completion 100 = 300）：单次估算 133 token；连续 4 次请求状态为 200、200、200、429，429 的 `Retry-After` 为 60 秒；上游只收到 3 次请求。`max_tokens=5000`（估算超过上限）直接 429，上游请求数不变。SQLite 中 3 行 `reserved_tokens` 均为 300。

**(b) 预留调整为实际用量**（local 模式，`tokensPerMinute=1000`）：
- 流式请求 `max_tokens=600` 估算 646 token，上游报告 40 + 10 = 50。若不退还，第 2 次（646+646 > 1000）会被拒；实际连续 3 次流式请求均 200。客户端收到的字节与上游发出的字节完全相同（含 usage 块和 `[DONE]`，上游按 37 字节分片发送以覆盖跨块行）；上游收到的请求含注入的 `stream_options: {"include_usage": true}`；非流式请求不注入，usage 从 JSON 读取。
- 上游不返回 usage 时，`reserved_tokens` 保持估算 134，`total_tokens` 为 NULL。
- 少估多补：估算 42、上游报告 900，结算后 `reserved_tokens=900`，下一次 `max_tokens=100` 请求被 429。
- `/v1/usage?days=1`（adjust Key，m-small 价格 2/8 CNY 每百万）：requests 4、requestsWithUsage 4、prompt 160、completion 40、total 200、cost 0.00064 CNY；普通 Key 查询其他 keyId 为 403，无 Key 为 401，admin Key 可看到全部 Key。

**(c) 熔断**（阈值 3，冷却 2 秒；路由 A=flaky（恒 503）→ B=backup）：连续 10 次请求全部 200 且由 B 返回；A 累计收到的请求数依次为 1、2、3、3、3、3、3、3、3、3，即 3 次失败后熔断打开，后 7 次请求不再发往 A；B 收到 10 次。此时 `/v1/admin/breakers` 中 A 为 `OPEN`、`timesOpened=1`、`shortCircuited=7`。单次耗时：熔断前 3 次 17.1/11.0/10.8 ms，熔断后 7.2～8.4 ms（模拟上游失败是瞬时的，差异仅反映少一次往返，不代表真实故障下的节省幅度）。把 A 恢复并等待 2.3 秒后，下一次请求由 A 返回（A 累计 4 次），状态回到 `CLOSED`。
- 只有一个候选 C（恒 503）的路由：前 3 次 502（C 收到 3 次），第 4 次 503、`Retry-After` 1～2 秒、耗时 6.7 ms 且 C 未收到请求；冷却后试探 1 次仍失败 → 502 并重新打开，再请求 503；C 共收到 4 次，`timesOpened=2`。

**Redis 模式：**本机无 Docker 也无 redis-server，未用真实 Redis 验证。为检查 Lua 脚本，额外在临时目录安装 `fakeredis[lua]` 2.41.0（不在仓库依赖中），以 TCP 模式运行并用 `--redis-port` 执行同一组 (a)(b) 断言：全部通过，估算 133、状态 200/200/200/429、Retry-After 60，退还与补扣结果与 local 模式一致，ZSET 数量、HASH 中的预留值（与 SQLite 实际值一致）和 TTL（0～60000 ms）均符合预期。fakeredis 不是真实 Redis，真实 Redis 的结果以 CI 为准。

回归：`spring-gateway` 的 Maven 打包（含原 `GatewayIntegrationTest`）通过；`test_langgraph_integration.py` 退出码 0，两条 PASS 均输出（日志里的 `Event loop is closed` 来自 Python 端 httpx AsyncClient 在 TestClient 关闭后的清理，与网关无关）。

## 6. 限制

- 估算基于字节数/3，对中文等多字节文本偏高、对某些分词器可能偏低；它只用于准入，最终以供应商 usage 结算。
- 调整保留原准入时间戳：一次超过 60 秒的长流结算时预留已过期，调整不再生效（Redis 中返回 0，SQLite 行虽更新但已不在窗口内）。
- 流式中途断开时供应商可能已经消耗 token，但没有 usage，按估算记。
- 熔断器是进程内状态：多实例各自计数，重启后清零；只统计响应开始前的失败。
- 用量查询按 UTC 日分组；成本只按配置的价格表计算，不等于供应商账单。
- 累计用量仍在 SQLite，多机部署的限制与 `GATEWAY_REDIS_LOAD.md` 相同。
