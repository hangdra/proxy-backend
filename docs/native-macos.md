# macOS Apple Silicon 原生代理服务

本项目原生运行使用已有 ARM64 Python 3.9+ 标准库及相同版本的 macOS 客户端，复用 Docker 中已验证的业务代码和同一份 `data/`，无 Linux 虚拟机。保留 Docker / Windows 发行方式及现有 Linux 客户端，不覆盖旧镜像或二进制。切换仅由用户在本机终端执行；不要从正在通过本代理通信的远程会话停止旧服务。

## 1. 文件与进程结构

```mermaid
flowchart TD
 A[本机终端 native-macos.sh prepare] --> B[只读查找本地完整官方归档，或 GitHub HTTPS 直连下载]
 B --> C{固定 SHA256 与 Darwin ARM64 自报版本通过？}
 C -->|否| D[不执行二进制，不切换现有服务]
 C -->|是| E[runtime/macos-native/bin 官方客户端]
 E --> F[本机执行 cutover：旧容器身份、绑定目录、端口、健康和实际 HTTPS 通过]
 F --> G[记录精确旧容器及镜像 ID]
 G --> H[仅优雅停止该 Docker 容器，等待退出]
 H --> I[创建当前用户 LaunchAgent，先独占 3 个回环监听]
 I --> J[同一 data 目录读写，开始实际代理服务]
 J --> K{实际三个监听、管理接口、SOCKS 协议和 HTTPS 均通过？}
 K -->|否| L[结束该原生任务，确认退出后恢复记录的原容器]
 K -->|是| M[保留旧容器作回退；用户可自行退出 Docker Desktop]
 M --> N[规则命中才按需启动 sing-box/Hysteria，活动租约不被回收]
```

| 路径 / 组件 | 功能 |
|---|---|
| `native-macos.sh` | 本机 CLI 包装，Apple Silicon Mac 普通用户运行 |
| `native_macos.py` | 下载/版本校验、监听预留、LaunchAgent、状态、精确切换与回滚 |
| `runtime/macos-native/downloads/` | 完整官方归档及已核验的本地缓存（Git 忽略） |
| `runtime/macos-native/bin/` | 原生独立客户端、版本和本地文件校验记录（Git 忽略） |
| `runtime/macos-native/native.log` | 仅用户可读的原生运行日志 |
| `runtime/macos-native/cutover.json` | 本次回退的容器 ID、镜像 ID、切换状态（无节点密码） |
| `~/Library/LaunchAgents/local.proxyconsole.native.*.plist` | 切换/启动成功流程创建，用户登录自动启动，`stop` / `rollback` 结束所属任务并移除此 plist |
| `data/` | 唯一业务数据目录；规则、节点、历史健康和流量统计、备份原样复用 |

原 Docker 配置中 `:1080`、`:8080` 在客体内绑定所有地址，但宿主机端口映射仅绑定 127.0.0.1。原生层在任何读写业务数据前先一次性独占 3 个回环 socket，传入相同的 `main.main(prebound_sockets=...)`，避免旧 Docker 容器、原生或其他服务同时占用。**不改写 config.json 的端口或节点、不会启用局域网监听**。原生环境中清空 Docker 专用的 `HOST_ALIAS`，时区继续 Asia/Shanghai，不修改系统代理、PAC、全局 LaunchAgent 环境。

本机实际 Python 3.12 的默认 OpenSSL CA 文件不存在，默认根证书数为 0，最初真实 HTTPS 探测因证书链无法验证停止。原生代码仅在默认根证书库为空时，回退到 macOS **root 所有、非组/其他人可写**的系统 `/etc/ssl/cert.pem`（本机实测 128 个受信任 CA）。继续要求证书验证与主机名验证，只在原生进程内设置 CA 路径；不安装新根、不关闭 TLS 验证、不修改系统。

### 文件描述符耗尽（Errno 24）

`native_macos.py::serve` 启动时调用 `raise_open_file_limit`，将低于 4096 的文件描述符软上限提高至 4096 或现有硬上限中的较小值。保留更高的软上限，不改硬上限或系统设置。调整失败时记录警告并沿用原值。变更需重启服务生效。

每条已建立的转发隧道通常占用两个套接字。备用探测排队期间，等待结果的入站连接也会占用描述符。若测速与监听端口的 `accept` 同时报 Errno 24，应先检查服务进程的描述符总数、连接状态和流量回落后是否释放。查看追加写入的 `runtime/macos-native/native.log` 时应区分重启前后的记录。

本机验证：原生服务重启日志确认软上限从 256 提至 4096。Python 3.11 下 `tests/test_native_macos.py` 16 项、`tests/test_managed_clients.py` 7 项通过。另用临时目录、随机回环端口和真实 sing-box 连续三轮各建立 140 条 HTTP CONNECT 隧道，每轮服务进程描述符均从 9 增至 289，关闭后回到 9。此验证未模拟生产故障时的备用探测队列。

## 2. 准备原生客户端

本机实际 Python 3.12 ARM64，项目 Python 无额外包依赖。Linux 版本客户端不能在 Mac 原生执行，固定使用上游官方发布版本：

| 文件 | 官方来源 / SHA256 |
|---|---|
| `sing-box-1.14.4-darwin-arm64.tar.gz` | [官方发布资产](https://github.com/SagerNet/sing-box/releases/expanded_assets/v1.14.4)：`0d8c7f5ed5d587b0f1a5e9772a708ec3bfa4ac4c9329604b01d8d9c2ba406838` |
| `hysteria-darwin-arm64` | [官方 v1.3.5 发布](https://github.com/HyNetworks/hysteria/releases/expanded_assets/v1.3.5) 的 hashes.txt：`ccb705e4171eaf243c163a32d408080f4d4df7293670a8ed1ddce34002057e0c` |

先核验发行归档的固定 SHA，sing-box 只解出官方归档中的精确可执行文件成员，再验证 Mach-O arm64 和客户端自报版本。Hysteria v1 与 Hysteria2 不兼容；当前实际配置只有 sing-box 节点，允许先选择 `--sing-box-only`，此时 v1 不可用；若配置已经包含 Hysteria v1 节点，脚本拒绝省略。Hysteria2 本身由 sing-box 处理。

脚本默认只允许 HTTPS **直连**，清除下载进程的代理环境，`curl --noproxy '*'`，坚持 TLS 验证，不使用第三方镜像。若官网下载网络失败，可将两份已验证的原始发行物放在 Downloads：脚本自动按准确文件名（允许浏览器添加的重名序号）及 SHA256 搜索，不使用未完成下载、哈希不匹配及符号链接文件。显式 `--from-dir` 只接收指定目录里的已完整下载文件，无文件或 SHA 不符即停止，不另走代理。

```sh
cd /Users/hangliu/code/proxy-backend

# 当前无需 Hysteria v1；优先复用 Downloads 中官方完整文件，否则只做直接下载。
./native-macos.sh prepare --sing-box-only

# 纯离线导入，显式指定已经下载的官方文件位置（不发生网络下载）。
./native-macos.sh prepare --sing-box-only --from-dir "$HOME/Downloads"

# 需要 Hysteria v1 时，原生服务停止后，准备两种官方客户端。
./native-macos.sh prepare --from-dir "$HOME/Downloads"
```

准备只下载/复制运行文件，不启动或停止任何正式服务。

## 3. 本机切换与回退

**确认原生依赖已准备并且真实隔离测试通过之后**，在 Mac 本地终端执行：

```sh
./native-macos.sh cutover
./native-macos.sh status
```

若需要让本机事务独立于启动它的终端/远程连接运行，使用一次性用户 launchd 切换任务（与长期原生服务使用不同 label，不写登录自启动目录）：

```sh
./native-macos.sh cutover-detached
./native-macos.sh cutover-status
# 独立事务进展也保存于 runtime/macos-native/cutover.log
```

启动一次性任务本身不代表切换成功；以事务日志、原生管理接口和状态为准。旧容器的停止、回滚与准备不改变，任意时候只执行其中一种切换方法。请勿提前关闭 Docker Desktop、停止旧容器或同时运行 Docker 构建。

切换前要求旧容器名、Compose 服务及项目目录、`/data` 的宿主机挂载、三处回环端口、健康状态均吻合；旧服务自身必须通过实际 HTTPS 检查（默认已有业务检测地址 `https://www.gstatic.com/generate_204`）。随后先保存确切旧容器和镜像 ID，再优雅停止那个容器，不删除，不停止 Docker Desktop，其后才允许原生服务使用共享数据。原生通过监听归属、管理接口、SOCKS 协商及同目标 TLS/HTTP 成功检查后提交切换，失败先停原生、后恢复原容器。通过 `--check-url` 可选择另一个用户确认正常的 HTTPS 443 检查目标；旧、新必须同时满足同一检查。

| 命令 | 行为 |
|---|---|
| `./start.sh` | 日常启动；正式任务已就绪或明确的手工实例在运行时不重复启动 |
| `./stop.sh` | 优雅停止本项目正式或已验证的手工实例；取消本项目登录自启动，不影响别的服务 |
| `./status.sh` | 查看正式/手工实例状态和 PID；不唤醒已退出的 Docker VM |
| `./restart.sh` | 先停止并确认本项目退出，再启动正式 LaunchAgent（会短时中断代理，请在本机执行） |
| `./native-macos.sh status` | 与 `./status.sh` 等价 |
| `cutover-detached` / `cutover-status` | 一次性 launchd 切换执行和状态查询独立于远程连接，日志保存在运行目录 |
| `./native-macos.sh start` | 独立启用原生任务，若旧容器在运行则拒绝，使用同一数据目录 |
| `./native-macos.sh stop` | 停止且取消本项目原生登录自启动；不自动启动旧服务、不杀其他进程 |
| `./native-macos.sh rollback` | 先核对记录的原容器仍是同一 ID 和镜像，再停原生、确认退出、恢复旧容器 |

原生切换完成后，在没有其他运行容器时，由用户自行退出 Docker Desktop，并按需关闭其登录启动；只更换容器而仍保留整个 Docker VM 运行，无法真正去掉虚拟机开销。这里不自动退出 Docker 并且不改 Docker Desktop 任何设置。若 Docker Desktop 已退出，回滚须先本机重新启动它，再执行 `rollback`；回滚无法核验旧容器时不会先停止原生。

原生任务仍加载或存在所属登录任务时，原 `build.sh` 拒绝与 Docker 同时启用；不要另行手工启动同名 Docker 容器。

### 日常启停与手工进程异常处理

正式切换完成后，日常只需 `./start.sh` / `./stop.sh` / `./status.sh` / `./restart.sh`；保留 `./native-macos.sh start|stop|status|restart` 兼容。不要从依赖本代理的远程会话直接执行停止/重启。登录自启动启用时，macOS 登录会由 LaunchAgent 启动，手动重复执行 start 只会提示已运行。项目根目录 `AGENTS.md` 对生产启动入口有明确约束，隔离测试不得使用正式 data、端口或正式 LaunchAgent。

```mermaid
flowchart TD
 A[stop.sh] --> B{原生 LaunchAgent 已加载？}
 B -->|是| C[核对磁盘 plist 和 launchd 实际路径/参数/工作目录]
 C -->|通过| D[bootout 所属 label，等待退出]
 C -->|不通过| X[拒绝停止]
 B -->|否| E{代理端口和管理端口是否由同一 PID 独占？}
 D --> E
 E -->|三个端口均空闲| F[已停止，无第二个进程]
 E -->|身份不明/端口冲突| X
 E -->|PID明确| G[核验UID、项目cwd、Python明确入口、管理API及启动时间]
 G -->|不通过| X
 G -->|通过并二次核验| H[只向该 PID 发 SIGTERM]
 H --> I{进程与其监听是否退出？}
 I -->|是| J[已停止，其他端口占用保持原样]
 I -->|超时| X
```

手工故障兜底只认本用户从本项目根目录明确启动的 `python main.py`（包括 `-m main`）或 `python native_macos.py _serve`，并要求代理/管理端口归属同一进程、管理 API 认证和配置端口一致。**不根据进程名、PID 文件或端口单独杀进程**；不认其他项目目录或任意 `python -c`，不读取进程环境，不使用强杀。SIGTERM 由业务原有 finally 关闭活动连接、回收其子客户端并持久化必要统计；35 秒内不能确认退出则拒绝继续启动或回退。若第三处强制代理端口还有无关进程，保持对方不动并提示。Docker VM 未运行时，不为查看状态或启动原生服务而唤醒 Docker Desktop。

静态守护顺序：`build.sh` 在本项目原生 LaunchAgent、切换任务或已验证的手工服务运行时拒绝启动 Docker，发现归属不明确的端口也拒绝，不盲目停止进程。

## 4. 代码实现位置

| 业务 | 方法 |
|---|---|
| 下载/本地文件校验 | `native_macos.py: verified_asset, find_local_asset, import_local_assets, prepare, ensure_binaries` |
| 监听及数据归属保护 | `native_macos.py: reserve_ports, serve, check_exact_ports`；`main.py: main(prebound_sockets=...)` |
| 登录任务与精确停止 | `native_macos.py: write_agent, own_plist, start_native, stop_native, verify_listeners` |
| Docker 身份核验与回滚 | `native_macos.py: docker_command, docker_inspect, stable_container, cutover, restore_docker, queue_cutover, cutover_status` |
| 端到端检查 | `native_macos.py: wait_ready, admin_status, socks_greeting, https_proxy_probe, system_ca_fallback, tls_context` |
| 回归用例 | `tests/test_native_macos.py`：受控代理子进程、真实回环监听、活动租约排空，切换前拒绝和失败回滚、官方文件SHA、plist所有权与语法 |

## 5. 实际验证

隔离测试使用临时 data 与备用回环端口，不改变正式配置、端口、登录启动任务或 Docker。2026-12-26 已下载、完整核验及准备官方 sing-box 1.14.4 Darwin ARM64（官方归档 29,186,204 字节，SHA 与上表一致；原生可执行文件 SHA256 `6546126c1759683fe85798da92409215d53c50e0f2b346b4f74a61babc8dbec2`）。当前配置没有 Hysteria v1 节点，暂未安装其原生二进制；原配置无缺失。

- **10/10 新回归全部通过**：真实 Darwin sing-box 子进程、实际 HTTP CONNECT/SOCKS5 双向传输、三个回环监听校验、配置改动时活动租约不中断且最后一条关闭后退出、失败的自动回退顺序、旧服务未通过时拒绝停止、精确容器身份核验、下载文件SHA、plist归属/语法及128根系统CA的严格验证。
- **15/15 日常启停与原生隔离回归全部通过**（最近运行6.126秒）：含真实手工启动本项目 `main.py` 的随机端口实例，保持真实 sing-box 连接期间精确核验 PID/UID/目录/命令/API 后 SIGTERM 完成优雅退出，实际子进程被回收；同一源文件但其他目录、任意 Python -c 监听及 PID 启动时间变化均拒绝发送信号。另外验证了精确原 Docker 容器运行时仍允许正常 build 重建，且没有原生服务时不唤醒已经退出的 Docker VM。此项只使用隔离数据/备用端口，未对正式 LaunchAgent 或正式端口进行停止/重启测试。
- **7/7 原有管理客户端隔离回归全部通过**（另有既往自动学习、分组及故障切换测试）。隔离原生 fixture 使用随机临时 launchd 标签实际 bootstrap 成功，HTTP管理状态与 SOCKS 协商全通过，bootout 后任务卸载且三个备用端口释放；未安装真实登录任务。
- **真实当前默认节点隔离验收通过**：冷态0个客户端，HTTP CONNECT 至 `www.gstatic.com/generate_204` 在严格 TLS 校验下返回204，冷启动+请求耗时1.032s；随后 SOCKS5 CONNECT 的真实TLS/HTTP204同样通过，活动租约1。测试空闲TTL15秒到期并巡检后，实际剩余子进程0。旧 Docker 的项目身份、回环地址、数据挂载、健康、管理接口、SOCKS协商和**同目标 HTTPS204**均已只读实际核验。

| Mac 原生隔离实测 | Python 服务 | 一个 sing-box |
|---|---:|---:|
| 冷闲置 footprint | 43.3 MiB | 0 |
| 真实默认节点活动 footprint | 43.7 MiB | 12.2 MiB |
| 真实默认节点活动 RSS | 47.8 MiB | 37.7 MiB |

本机实际单节点活动 footprint 合约55.9 MiB，不是5节点并发或正式全天负载的保证。Docker 旧路径的宿主 VM 记账曾是1.0GiB，原生没有这层 VM；退出 Docker Desktop 才能释放其开销。这两个占用采样是不同负载下的指标，并非严格的同工作量A/B。正式切换已交给用户本机终端操作；本次隔离测试未停止正式 Docker。
```sh
python3 -B tests/test_native_macos.py
# 使用临时目录和当前实际默认节点的只读配置副本重测。
python3 -B tests/test_native_macos.py --real-default
```

切换后在相同活动连接负载下用 macOS 活动监视器或 `vmmap -summary` 比较 Python、原生子进程与旧 Docker VM。Docker 统计的客体工作集与宿主机进程物理 footprint 不是同一口径，不能简单相减。
