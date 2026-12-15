# MCP 常用工具与代码执行沙箱（2026-12-14）

## 工具一览

| 工具 ID | 作用 | 需要用户确认 |
| --- | --- | --- |
| `mcp:builtin/date_difference` | 两个日期相差多少天 | 否 |
| `mcp:builtin/date_add` | 日期加减天数，附星期 | 否 |
| `mcp:builtin/convert_timezone` | IANA 时区换算 | 否 |
| `mcp:builtin/encode_text` | Base64 / URL / hex 编解码，SHA-256 / MD5 | 否 |
| `mcp:builtin/text_diff` | 两段文本的 unified diff 与相似度 | 否 |
| `mcp:builtin/json_query` | 校验、格式化 JSON，按 `a.items[0].name` 取值 | 否 |
| `mcp:builtin/fetch_url` | 读取公网网页/文本/JSON，转为纯文本并分页 | **是** |
| `mcp:sandbox/run_python` | 在隔离沙箱里运行 Python 3.11 脚本 | 否 |
| `mcp:sandbox/run_shell` | 在同一沙箱里运行 `/bin/sh` 命令 | 否 |

`builtin` 随 LangGraph 服务启动（stdio 子进程）；`sandbox` 是独立容器（Streamable HTTP），在 `deploy/mcp/mcp-servers.json` 登记后可用。Bot 设置页按需勾选。

## fetch_url 的防护

- 只允许 http/https、80/443 端口，不允许 URL 带账号密码。
- 请求前解析域名，任何一个地址是回环、私网、链路本地（含云元数据 169.254.169.254）、保留或组播地址就拒绝；每次重定向都重新检查（最多 5 次）；拿到响应后再核对实际连接的对端地址，防止 DNS 在检查和连接之间被换掉。
- 不读代理环境变量，只接收文本/HTML/JSON，最多下载 2 MB。
- 标记为敏感工具：每次调用都通过 LangGraph interrupt 让用户确认。原因是被注入的网页或文档可能诱导模型把对话内容拼进 URL 发出去，只防内网不够。

## 沙箱的隔离层次

容器层（`compose.deploy.yaml` 的 `code-sandbox` 服务）：
- 只接入 `internal: true` 的 `sandbox` 网络，和 langgraph-agent 共享；没有外网，也解析不到数据库、Spring 等其他服务。
- 根文件系统只读，唯一可写的是 64 MB 的 `/tmp` tmpfs（权限 711）。
- `cap_drop: ALL`，只加回服务端启动、结束、清理子进程所需的 SETUID、SETGID、KILL、CHOWN、DAC_OVERRIDE、FOWNER；`no-new-privileges`；`pids_limit` 128、内存 768 MB、1 CPU；`init: true` 回收孤儿进程。

每次执行（`code-sandbox/sandbox_server.py`）：
- 切换到独立的低权限 uid（每个并发槽一个），子进程的有效权限集为 0，不能给服务端发信号，也读不到服务端源码和环境变量。
- 新建私有临时目录作为工作目录，环境变量只有 PATH、HOME、LANG 等 6 个。
- rlimit：CPU 8 秒、地址空间 256 MB、单文件 8 MB、64 个文件描述符、16 个进程，禁用 core dump。
- 10 秒墙钟超时；结束后反复结束该 uid 的所有进程直到清空（包括逃出进程组的后台进程），并删除工作目录和它在 `/dev/shm` 留下的文件。
- 输出写入受大小限制的文件，返回前截断到 8000 字符。

## 测试结果

`python code-sandbox/test_sandbox.py` 构建镜像，按上面的配置启动容器，再从同一内部网络的另一个容器经 MCP 调用。2026-12-14 本机 Docker 29.9 结果 18/18 通过：

| 检查 | 结果 |
| --- | --- |
| 只暴露 run_python / run_shell | PASS |
| Python、shell、stdin 正常 | PASS |
| 以独立 uid（20001/20002）运行，CapEff 为 0 | PASS |
| 连 1.1.1.1、rag-postgres、example.com 全部失败 | PASS |
| `/app`、`/etc`、`/`、`/tmp`、`/usr/local/lib` 不可写，只有工作目录可写 | PASS |
| root 在容器里也写不了根文件系统（只读） | PASS |
| 读不到 `/proc/1/environ` 和服务端源码，不能 kill 服务端 | PASS |
| 上一次执行留下的文件、`/dev/shm` 文件、后台 `sleep` 进程下一次都不存在（残留进程 0） | PASS |
| 死循环 8 秒被 CPU 限制结束；`sleep 60` 10 秒被超时结束 | PASS |
| 申请 1 GB 内存得到 MemoryError | PASS |
| fork 炸弹被进程数限制挡住，2 秒结束，之后服务照常 | PASS |
| 2 MB 输出被截断；写 50 MB 文件报 File too large | PASS |
| 3 个并发请求（2 个执行槽）全部完成 | PASS |

另外用 `mcp_registry` 经 Streamable HTTP 直接调用沙箱容器，目录发现两个工具并成功执行 Python 和 shell。

开发中测试抓到的问题：第一次实现只清理一遍进程，fork 炸弹结束后残留 15 个进程；同时服务端作为 1 号进程不回收僵尸进程，僵尸会一直占用该 uid 的进程配额，最终让这个执行槽无法再创建进程。改为循环清理并在容器里加 init 后残留为 0。

## 边界

- 沙箱只有标准库，不能 pip 安装（没有外网）；需要第三方库时在 `code-sandbox/Dockerfile` 预装。
- 执行之间不保留文件，不能读写用户工作区；需要处理用户文件时先用 workspace_file 读出内容再传入代码。
- 隔离基于 Linux 容器和 rlimit，没有用 gVisor/Firecracker 这类独立内核；对内核漏洞的防护取决于宿主机内核和 Docker 的默认 seccomp 配置。
- 沙箱服务没有单独鉴权，依靠只有 langgraph-agent 能访问的内部网络。
