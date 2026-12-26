# 代理客户端按需启动与空闲内存回收

现行源码实现（2026-12-26）；Mac 项目 `proxy-backend`。仅改变 Hysteria / sing-box 进程生命周期，不改变分流优先级、节点组内故障切换、节点健康检测判定或代理协议。

```mermaid
flowchart TD
 A[读取出站节点列表/保存配置] --> B[只登记当前配置和规则/默认出口去重名单，不启动进程]
 B --> C{有真实连接命中节点？}
 C -->|否| D[冷节点无进程]
 C -->|是| E[建立租约，按需启动并等待私有鉴权 SOCKS 就绪]
 E --> F{真实连接成功？}
 F -->|是| G[转发并持有租约直到上游连接真的关闭]
 F -->|失败/取消| H[释放租约，标记空闲立即退役]
 G --> I{最后一个租约关闭？}
 I -->|否| G
 I -->|是| J{已失效/配置变更/不再被规则引用/空闲超时？}
 H --> J
 J -->|是| K[仅终止自己创建的子进程并等待退出]
 J -->|否| L[属于有效出口名单：短期暖缓存]
 L --> C
 M[手动测试/视频测速/延迟/健康检测/自动对照] --> N[先进入检测并发槽]
 N --> O[独立临时鉴权客户端]
 O --> P[结果/失败/超时/取消后关闭；不写生产暖缓存]
```

## 1. 实际问题与解决方式

2026-12-26，用户 Mac（8GiB，Apple Silicon）实际只运行一个 `proxy-console` 容器。Docker Desktop 4.25.1，Docker Engine 24.0.6，Apple Virtualization.framework。容器没有单独 memory cap（`HostConfig.Memory=0`）。Linux VM 可用总量 977.8MiB，对应约 1GiB VM 分配。宿主 `vmmap` VM 物理 footprint 约 1.0G、Docker backend 374.3M；它们与 `docker stats` 的容器近似工作集不是同一指标。

旧进程生命周期每次启动或保存配置都预启所有节点；15 秒检查又自动重启未运行节点。72 个配置 sing-box 实际全启：仅 1 个有 30 条已建立 TCP 连接，另 71 个无已建立 TCP 连接（瞬时样本）；71 个合计 PSS（比例分摊实际驻留页）375.5MiB、SwapPSS 228.9MiB。整机 Docker guest swap 约 462/512MiB，容器 cgroup 工作集约 472MiB 之外还有约 259.5MiB swap。10MiB 左右的容器 inactive_file 不是主要内存来源。3 秒采样 guest pswpin +4页、pswpout +184页、主缺页 +5，说明有换页活动，但不把 swap 占用直接等同于持续严重抖动。减少常驻进程才是针对性优化，而不是强行清缓存或减少 VM 内存。

新版冷节点无进程；真实分流、默认或自动切换后的实际请求才启动。预计在相似活动场景，大部分上述 71 个闲置客户端驻留与 swap 可回收；**这是依据实测旧进程内存估算，不等于 Docker Desktop VM 在 macOS Activity Monitor 中会自动等比例缩小**，实际需部署后对比。

## 2. 关键生命周期与安全契约

暖客户端不是固定个数。当前启用的手动规则与自动学习规则统一使用实际分流解析，先把 `PROXY` 别名解析成当前默认代理，具名规则解析为对应节点，再额外加入有效默认代理（也用于强制代理和自动学习兜底），按实际节点名称去重，排除不存在、直连与健康检测已标记失效的节点。同组其他备选不因为组关联计入，规则关闭、删除、切换、恢复、自动学习以及自动切换修改配置时同步重新计算。HTTP/SOCKS5 上游也计入代理节点总数，但它们没有独立本地子进程，不计入子进程暖保留上限。

实际配置只读核验（2026-12-26）：72 个 sing-box + 1 个 DIRECT；启用的代理规则 34 条手动、207 条自动，共 241 条；按实际选中的出口去重、包含默认后只有 **6 个 sing-box 节点**具备保留资格，另外 66 个无需预启动。6 并非写死：新增/关闭/删除/切换规则会改变数量。该数量是**零租约暖实例保留资格上限**，不是活动连接/同时运行节点的硬限制，也不是要求强行启动或常驻6个；活跃、启动中、旧代排空及独立检测可能临时超过此数且仍需正常完成。只在配置变更/状态查询及已有进程生命周期使用此名单，不在流量包热路径中遍历规则。

| 条件 | 行为 |
|---|---|
| 配置加载、增加、重排节点 | 只同步定义；节点名称及连接参数不变保留原实例，不按列表索引重新分配监听端口 |
| 实际 HTTP / HTTP CONNECT / SOCKS5 CONNECT | 在等待启动之前加租约；同一个节点同一代并发只启动一次；连接完成后通过 writer.wait_closed 释放。长时间安静的 WebSocket 依旧有租约，不受空闲 TTL 影响 |
| 客户端未就绪 | 使用之前健康检测认证机制。sing-box 由内核分配回环端口；Hysteria 随机端口冲突重试。读取本次新日志并认证随机凭据，不能误连旧监听或其他进程 |
| 失败、超时、取消、浏览器断开 | 关闭本次返回或晚到的 writer；失败/中止客户端标记待退役，无其他租约即回收；上游故障与本地启动/认证失败分开，不能用本地失败判节点失效 |
| 成功自动切换默认/手动规则出口 | 原节点标记最后租约结束后回收；有正常活动连接则保留它们，无活跃租约立即回收；下一次真的选到它才重新启动 |
| 删除、连接参数编辑 | 旧代不接受新连接，已有租约排空；新代拥有独立动态端口及进程，避免重排/改名导致端口串用 |
| 正常空闲 | 名单内零租约客户端允许保留至 180 秒 TTL，15 秒巡检粒度；名单外零租约客户端立即回收。配置改变不打断已有活动连接；无固定每协议四节点上限 |
| 测速及检测 | 手动延迟/速度/视频/健康使用全局同一检测槽（最多一个临时 Hysteria/sing-box）；自动故障候选与 HTTPS 对照使用另外一个独立槽，避免手动测速阻塞恢复路径。均先取得槽再启动临时客户端，多目标/视频多连接共用本次临时客户端；完成、失败、取消即关闭，不成为生产暖缓存成员。任意配置节点（包括未被规则引用、冷态及可手动检测的失效节点）可检测。检测当前活跃节点时仍另外启动临时进程，测试退出只关闭其拥有的临时进程；不等待、不终止生产节点，也不占生产暖保留资格 |
| 退出 | 拒绝新的临时检测及生产租约，取消消费者，结束在途检测，等待精确 Popen 对象回收；异常回收保留句柄供重试。Windows 控制台紧急退出另有同步回收 |

服务仅支持 SOCKS5 CONNECT，不支持 UDP ASSOCIATE；Hysteria/QUIC 的内部 UDP 由子进程自身处理，在任何真实租约仍存在时都不会空闲退出。

默认值可用容器环境变量覆盖：`PROXY_MANAGED_IDLE_TTL`（秒，默认 180，范围15–3600）；已取消固定空闲数量环境变量，不再读取 `PROXY_MANAGED_IDLE_LIMIT`。不配置则直接采用默认，无需改数据文件。冷启动失败保留 10 秒重试间隔；健康检测仍使用独立严格配置及原有并发目标检测，不把测速失败直接标为失效。

## 3. 实现位置

| 环节 | 代码位置 |
|---|---|
| 节点代际、租约、回收、状态 | `managed_clients.py:30 ManagedPool.__init__`、`:45 sync`、`:64 set_warm_names`、`:113 _trim`、`:128 _get_session`、`:180 connect`、`:223 retire_failed`、`:274 snapshot` |
| 生产配置、私有连接、检测槽 | `main.py:1074 _managed_runtime_config`、`:1091 _managed_context`、`:1120 _managed_test_slot`、`:1140 _managed_test_scope` |
| 规则/默认出口名单 | `main.py:1159 _effective_proxy_names`、`:1179 _refresh_managed_warm_names`、`:1185 reconcile_hysteria`、`:1189 reconcile_singbox`、`:1404 bump_config_rev` |
| 私有客户端健康就绪与回收 | `health_probe.py:141 _wait_ready`、`:190 private_client`（独立 SOCKS 认证、动态端口、临时配置和日志） |
| 转发、取消、旧流量兼容 | `main.py:3046 establish`、`:3514 _establish_with_timeout`、`:4006 open_tunnel`、`handle_socks5`、`handle_http` |
| 故障切换 | `main.py:3667 _save_manual_failover`、`:5976 _switch_default_proxy` |
| 测试 | `main.py:5442 test_outbound`、`:5657 _test_until_disconnect`、`:5674 run_speed_test`、`:5931 _quick_probe_outbound`、`:7489 run_video_test`、`:3359 _health_probe` |
| 用户验证 | `GET /api/status` 的 `managed_clients`、出站页规则/默认代理节点 `rule_proxy_nodes`、各协议 `warm_eligible`、就绪驻留/配置/活跃/空闲 5 秒轮询；检测任务数含排队任务、不是实际进程数。Dockerfile 与 pack-windows.sh 都包含新模块 |

## 4. 验收结果及部署

已执行 `python3 -B tests/test_managed_clients.py`：7 项全通过（最近 6.098 秒）。真实随机回环端口、受控 SOCKS 私有子进程替身，72 配置零启动、并发一次启动、活跃超过 TTL 无断开、连接参数变更旧代排空、失败或取消回收、6 个真实分流选定节点同时暖保留（不再固定4）、Hysteria、HTTP 状态实际返回动态去重计数、默认及手动组内切换到同一节点去重。

独立的同节点压力回归：保持活跃生产 SOCKS 流持续双向交换数据，期间执行手动连通性、健康目标成功/拒绝、实际 HTTP 测速和本地受控视频探测替身。每次使用不同的私有进程，临时进程退出后原生产 PID、监听端口与链路均未变化；在同节点检测挂起时，新生产连接也能正常建立。取消挂起的检测、规则移除和空闲 TTL 到期后活动连接依旧正常；最后生产连接关闭，旧出站立即退出。未引用且已标记失效节点的显式检测也正常完成且不产生生产常驻进程。以 PID 检查验证本次测试所有临时进程已退出；未连接互联网、未运行用户实际 Docker 代理。

现有自动学习、定期巡检、节点分组、故障切换、测速目标、规则流量、健康检测、运行状态及手动规则排序回归共 108 项通过，另 6 项要求本机实际代理二进制的检查跳过（本项目含 Linux 版，非 macOS 原生）；独立 Chromium 实际页面测试显示 8 个有效出口、7 个暖保留上限、7 个已就绪驻留/74 个配置节点、3 活跃、4 空闲、2 检测任务，桌面和窄屏无横向溢出。原健康与失败统计两个页面脚本也通过。

最近本机夹具冷启动并发两 CONNECT 427.6ms、热鉴权 CONNECT 1.4ms（**不是生产 Linux sing-box 或互联网延迟**）。实际生产二进制与 Docker VM 的内存、延迟需部署后本地验证。

部署会短时中断 1080/1081/8080 代理，请在本机终端且无重要任务时执行，不宜在经该代理维持的远程会话内直接停旧服务。先保留当前镜像，否则 `./build.sh -c` 会清理旧 `proxy-console:*` 标签：

```sh
cd /Users/hangliu/code/proxy-backend
docker tag "$(docker inspect -f '{{.Image}}' proxy-console)" proxy-console-rollback:before-managed
./build.sh
docker compose ps
docker stats --no-stream proxy-console
docker exec proxy-console sh -c 'for p in /proc/[0-9]*/comm; do cat "$p" 2>/dev/null; done' | sort | uniq -c
```

优先使用不带 `-c` 的构建，成功验证后再自行清理历史镜像。正常访问原后台；出站节点页会显示优先规则与默认实际代理节点数、子进程暖保留上限、驻留/配置、活跃、空闲与检测任务数，实际默认/手动规则应可转发（初次冷启动可能较热连接慢），速度测试结束临时进程退出。无活动时三分钟加最多15秒巡检后暖实例关闭。旧镜像回滚（同样短时中断服务，数据目录仍原样挂载）：

```sh
docker tag proxy-console-rollback:before-managed proxy-console:latest
docker compose up -d --no-build --force-recreate
```

用户尚未授权此轮在实际服务上部署或重启；现有容器配置、节点数据、系统网络代理和 Docker 内存设置保持未修改。
