# Redis 原子限流与网关压测

日期：2026-12-02。真实模型调用数：0。

## 本次改动

之前的 `UsageStore.reserve` 使用 Java `synchronized` 与本地 SQLite 查询实现速率判断，只保护当前进程。新增 Reactive Redis 与 Lua 滚动窗口，按网关 Key ID 的 SHA-256 派生 Redis key，共享 namespace 的网关实例使用同一窗口；Redis key 不包含供应商 API Key。

Lua 使用 Redis TIME，原子执行过期成员清理、数量检查和登记；窗口为过去 60 秒，达到 `requestsPerMinute` 时返回 429 和 Retry-After。请求使用唯一 admission ID；Key 具有 TTL，拒绝请求不延长窗口。`requestsPerMinute=0` 明确表示不限速，不调用 Redis。相同 ID 的 Key 在同 namespace 内共享限制，更新配置时各实例应一致。

Redis 网络或执行故障时，启用限流的 Key 返回 503，不放行到供应商；`local` 模式保留无 Redis 的本地开发路径。Lua 是原子执行，不代表 Redis 集群故障切换绝不丢计数；AOF 每秒同步也不是逐次持久化保障。

累计请求额度与审计仍保留在 SQLite。查询额度和插入请求改为同一个 `BEGIN IMMEDIATE` 事务，避免多个进程共享同一文件时同时通过额度检查；设置 busy_timeout 并启用 WAL。Redis 速率准入先执行，后续数据库或上游失败也可能消耗这次窗口名额，这是保守准入语义。只记录通过额度预留的网关请求，不代表供应商实际 token/金额计费。

**分布式范围：**Redis 提供跨实例的速率限制；累计额度只有在共享同一 SQLite 文件时才一致。不同主机各自使用独立额度库不保证总额度一致，SQLite 也不宜跨机器网络共享。多机部署需迁移集中式用量库。本次没有宣称整个网关已具备任意多机扩展能力。

## 复现

在项目根目录先构建网关，再运行脚本：

```powershell
cd spring-gateway
.\mvnw.cmd package
cd ..
.\.venv\Scripts\python.exe spring-gateway/test_redis_load.py --seconds 3 --output tmp/gateway-redis-load.json
```

脚本在宿主机启动两个 Java 21 网关，每个最大堆 256 MB，共享临时 SQLite 文件及一个独立 Redis 8.2.3 容器。模拟上游每次发送 SSE 数据，等待 20ms，再发送 DONE。客户端读完整响应；并发档位 1/10/30/50，每档持续发起请求 3 秒，结束后等待在途请求完成。测试退出时停止进程与临时 Redis，不访问现有部署数据。

这是同机 closed-loop 短测，包含 HTTP 客户端、Redis、SQLite 与模拟上游，不包含 Nginx、Spring Bot、Python Agent、RAG、真实模型延迟。P95/P99 为单次样本统计，无重复独立轮次或长时稳态保证。CI 运行 1 秒档位检查正确性，不设置机器相关的 RPS 门槛。

## 正确性结果

| 场景 | 结果 |
| --- | --- |
| 两个网关，Key 限额 12/60秒，100 个并发请求 | 合计 12 个 200、88 个 429，上游只收到 12 次 |
| 超额响应 | Retry-After 存在，处于 1～60 秒 |
| 其他 Key | 独立放行，不与测试 Key 共用名额 |
| 共享 SQLite 总额度 5，20 个并发请求 | 合计 5 个 200、15 个 429 |
| 短窗口 Lua 探针 | 窗口内拒绝，过期后放行；实际请求仍使用 60 秒窗口 |
| Redis 数据 | 限流 ZSET 数量和 TTL 正确 |
| 停止 Redis 后请求受限 Key | 503，上游请求数不增加 |
| 原有 Spring/Agent/网关/RAG 全链路 | 通过 |

## 性能记录

初轮发现高并发下尾延迟明显。启用 SQLite WAL 后用同一脚本再跑一次：

| 并发 | WAL 前 RPS | WAL 前 P99 ms | WAL 后 RPS | WAL 后平均 ms | WAL 后 P95 ms | WAL 后 P99 ms | WAL 后成功请求 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 26.99 | 40.99 | 20.84 | 47.97 | 52.16 | 53.71 | 63 |
| 10 | 77.05 | 1065.28 | 150.82 | 65.26 | 145.69 | 247.50 | 463 |
| 30 | 56.92 | 3037.21 | 181.09 | 158.07 | 609.06 | 916.69 | 593 |
| 50 | 56.78 | 2989.65 | 149.31 | 315.21 | 948.72 | 1551.30 | 500 |

WAL 后四档合计 1719 个请求全部 200。30 并发改善明显，但单并发变慢，50 并发的吞吐也低于 30 并发。只能说本次环境下 WAL 后的短测表现更好，不能承诺固定倍数提升、系统已无瓶颈或线上能承载相同吞吐。没有采集锁等待/JFR 的独立剖析，因此写锁竞争是有代码依据的主要怀疑点，不能排除客户端和模拟上游影响。

原始记录：[WAL 前](load-results/gateway-redis-before-wal.json)、[WAL 后](load-results/gateway-redis-after-wal.json)。

## 运行配置

本地默认 `GATEWAY_RATE_LIMIT_MODE=local`。启用共享限流设置 `redis`，并指定 `GATEWAY_REDIS_HOST`、`GATEWAY_REDIS_PORT`、`GATEWAY_REDIS_PASSWORD`；可用 `GATEWAY_RATE_LIMIT_NAMESPACE` 区分部署环境。

Docker 在现有 `spring-langgraph-bot-deploy` 中增加 `gateway-redis`，无宿主机端口映射，开启密码和 AOF，使用独立卷。密码放入不提交 Git 的 `deploy/deploy.env`。数据卷备份时，SQLite WAL 正在写入的数据库不能只复制主文件，应使用受支持的在线备份或停服务后一致性备份。

## 参考

- Redis Lua 原子执行：https://redis.io/docs/latest/develop/programmability/eval-intro/
- Redis 限流算法：https://redis.io/learn/howtos/ratelimiting/
- LangGraph checkpoint：https://docs.langchain.com/oss/python/langgraph/persistence
