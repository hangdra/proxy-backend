# Proxy Console

一个轻量的代理控制台：单个进程同时提供 **HTTP / SOCKS5 混合入站代理** 和 **Web 管理界面**，支持按规则把流量分流到多个出站节点（直连 / HTTP / SOCKS5 / Hysteria / sing-box）。

- 仅依赖 Python 3.9+ 标准库，无第三方 Python 依赖
- Hysteria 出站由镜像内置的官方 Hysteria v1 客户端（`hysteria v1.3.5`）子进程实现
- sing-box 出站由镜像内置的 sing-box 子进程实现，支持 VLESS / VMess / Hysteria2 / Trojan / Shadowsocks 等
- 配置持久化到 `data/config.json`，支持环境变量覆盖
- 同时支持 Docker（Linux）、[macOS Apple Silicon 原生准备及可回滚切换](docs/native-macos.md) 与 **Windows 免安装包**（无需容器，见「Windows 部署」）

## 功能特性

- **混合入站**：同一代理端口自动识别 HTTP（含 `CONNECT`）与 SOCKS5
- **多种出站**：`direct` / `http` / `socks5` / `hysteria` / `singbox`
- **sing-box 协议**：支持 `vless://`、`vmess://`、`trojan://`、`hysteria2://`、`hy2://`、`ss://` 分享链接，或直接粘贴 sing-box outbound JSON
- **规则分流**：`domain` / `domain-suffix` / `domain-keyword` / `ip-cidr` / `final`（兜底）；**未命中任何规则时一律直连**
- **代理规则默认出口**：新建规则默认使用全局「默认代理出口」，换默认节点时这些规则一起切换；也可以在规则里固定选择任意节点，自定义节点不跟随全局切换
- **自动学习**：未命中规则的请求先直连；**443 端口还要通过一次带证书校验、真正收发 HTTP 响应（HTTPS GET）的探测**才算直连成功，TCP 能连上但 TLS 被重置、证书异常、HTTP 返回 403/404 等拦截页的域名会改走默认代理并记为代理规则，而不是直连规则；自动直连规则保留在后端
- **直连异常时继续使用代理**：公共直连探测失败时，已配置的代理按实际连接结果转发。自动规则可临时回退，不据此学习或降级，手动直连继续直连。[判定细节](docs/adaptive-routing.md#直连探测与代理请求分开判定)。
- **自动巡检与恢复**：每天复测最近 3 天有流量的代理规则。自动降级后先按 10 分钟、30 分钟、2 小时、6 小时间隔复测。恢复直连后允许少量偶发失败。
- **默认代理自动切换**：默认代理连接失败时，按历史测速速度从快到慢测试其他节点，第一个能连通的自动设为新默认出口，并写回配置；可在「全局设置 → 节点故障自动切换」里关闭
- **自动规则统计**：直连规则累计连接失败次数，按失败次数、添加时间排序；控制台把自动规则分成「代理规则」与「直连规则」两栏
- **绕过代理**：独立于规则的直连白名单（`localhost`、`127.0.0.1`、内网网段等），命中后始终直连，也不会触发自动学习
- **规则共享**：在「全局设置」里一键生成共享密码，浏览器扩展每分钟同步规则，密码不匹配不返回数据
- **Web 控制台**：可视化编辑节点、规则、绕过列表与全局设置，改动自动保存，一键延迟 / 视频测速
- **节点国家 / 地区定位与筛选**：每个节点显示国家 / 地区和州 / 省；可在「编辑节点」里手动填写或用「自动定位」按服务器地址查询，新增 / 导入节点缺少定位时后台也会自动补全。节点页顶部有国家 / 地区、州 / 省两组标签筛选（可多选，「清空」清空全部选择后按钮变为「全选」，再点选全部标签）；筛选后顶部的「全选」、测试延迟 / 视频测速和批量删除只作用于当前筛选出的节点，不会带上被筛选隐藏的节点
- **节点测速**：勾选要测的节点后逐个串行测速，真实下载一段内容，得到首字节延迟与下载速度；结果按节点展示并保存在浏览器本地
- **[代理客户端按需启动与内存回收](docs/managed-client-lifecycle.md)**：Hysteria / sing-box 真实连接才启动，活动连接租约保护、按实际代理分流规则去重决定空闲保留资格，检测任意节点使用独立临时进程。
- **[分流规则代理流量统计](docs/rule-traffic.md)**：按规则生命周期统计实际经代理转发的历史累计与近 7 个自然日下载/上传流量，直连不计，异步持久化。
- **流量统计**：代理和直连流量分开累计；节点卡片显示该节点近 5 分钟的实际平均上传 / 下载速度、累计下载 / 上传流量和周期配额用量；页面顶部常驻一张最近 2 天的流量速度折线图，每分钟一个点：默认每个类别独立竖轴，没有数据的类别自动隐藏；可一键收起，也可切换「合并显示」——代理下载 / 上传共用左轴，直连下载 / 上传共用右轴，避免直连量级过大压扁代理曲线；鼠标移到图上会显示该时刻的时间、距现在多久和各曲线速度，折线下方带透明面积阴影
- **自定义分流出口**：分流规则的出口除了「默认代理出口（跟随全局设置）」和 DIRECT，还可以固定选择任意节点；固定节点不会跟随全局默认出口切换，也不会触发全局故障切换
- **节点流量上限**：每个节点可设置周期（天 / 周 / 月 / 永久）流量上限和计入方向（上传 / 下载可同时勾选）；达到上限后停止使用该节点。自定义节点还可选择「不可用或超限时自动切换其他可用节点」；关闭时丢弃连接并告警
- **通知中心**：页面顶栏的通知按钮集中展示本机断网 / 网络恢复、默认节点或自定义节点不可用、节点达到上限、自动切换等告警，每条记录带发生时间与「多久之前」，支持未读数量、全部已读和清空；配置 SMTP 后同一告警也会发送到邮箱。会修改配置的通知（自动检测切换规则、默认代理自动切换）带「撤回」按钮，可恢复操作前的规则出口 / 默认代理，已撤回后显示状态，后续配置被再次修改时撤回会跳过冲突项
- **视频测速**：用真实 YouTube 视频流（googlevideo）测速，给出实际可流畅播放的最高画质；免费节点能不能看视频一眼就能判断
- **节点导入**：支持单条链接、每行一条批量粘贴、整段 base64 订阅、订阅 URL、二维码图片（选择 / 拖拽 / Ctrl+V 粘贴）和 `.txt` / `.json` 文件；兼容 VLESS / VMess / Trojan / Hysteria2 / SS / HTTP / SOCKS5 / Hysteria v1
- **[节点导入导出与分组](docs/node-transfer.md)**：主列表勾选项导出置顶；可选保留组号和组名，普通节点可加入新组或已有组。
- **节点备份与恢复**：每次节点列表变化前自动备份旧配置（保留最近 30 份）；「节点恢复」里可以按名称/服务器搜索历史节点，勾选后追加回当前列表，同名节点自动改名，不覆盖现有节点
- **直连规则成功率**：自动学习的直连规则同时统计成功/失败次数与失败率，避免把本来能直连的域名误改成代理
- **设为默认**：节点卡片上一键切换默认代理出口（选择「默认代理出口」的规则会一起切换，固定节点的自定义规则不受影响）
- **进程自愈**：hysteria / sing-box 客户端退出后自动重新拉起
- 可选的控制台 Basic Auth

## Chrome 扩展升级

设置页选择「智能按需」→「VPN 代理」→「强制代理 · 1081」，确认主机后保存。普通网页先直连。始终代理、共享代理、失败后的代理探测、临时接管和手动尝试 VPN 使用该入口。需要规则同步和出口查询时，在后端打开规则共享，粘贴完整链接后立即同步。扩展会自动拆分地址和密码，密码单独保存在本地扩展存储中，未加密。

弹窗通过共享密码访问 `GET /api/client/status`，显示默认节点。对已代理站点附加 `X-Route-Host`，返回该域名在后端近五分钟最近一次成功连接的出口。记录仅保存在内存，最多 2048 条，同一后端的客户端共享记录。拥有共享密码的人可以按域名查询，不提供完整浏览记录。

自动规则的成功次数、最近成功时间、最近流量时间以及试用进度保存在 `data/rule_stats.json`，旧配置内的统计仍可读取。备份和迁移请保留整个 data 目录。


- 新安装默认使用本机 1081。已有扩展保留原地址，使用新版后端时可在智能按需设置中将端口从 1080 改为 1081。先在控制台设置可用的默认代理节点。
- 1081 对未命中和自动直连目标使用默认代理，保留手动直连、绕过和固定节点。无默认节点时拒绝需要默认代理的请求。通过环境变量 `FORCE_PROXY_LISTEN` 更改地址，设为空字符串可禁用。端口占用时打印警告，其他服务仍运行。
- 1080 保持智能分流。新配置默认仅监听回环地址。旧配置保留监听设置。Compose 默认仅发布到宿主机回环地址，局域网部署需核对端口映射、访问控制及控制台密码。
- 控制台保存会带回 `GET /api/config` 的 `_version`。收到 409 时保留编辑内容，重新获取配置并合并修改。旧客户端未提供版本时仍允许覆盖。

## 快速开始

### Mac Apple Silicon 原生运行

项目现有 ARM64 Python 可直接运行，独立原生客户端固定官方版本并校验 SHA256。完整准备、复用原有数据、三处回环监听、原 Docker 回滚及当前验证状态见 [macOS 原生服务](docs/native-macos.md)。本机原生 sing-box 隔离实测已通过；切换在本机终端执行，不从依赖该代理的远程连接执行停服务操作。

正式切换后，日常启停直接使用本机的 Shell 脚本：

```bash
./start.sh    # 启动，已运行不重复创建
./status.sh   # 状态
./stop.sh     # 优雅停止本项目，可靠识别手工实例
./restart.sh  # 停止确认后启动
```

不要绕过启停脚本直接运行 Python 正式服务；完整规则见 [AGENTS.md](AGENTS.md)。

### Docker

```bash
./build.sh
```

`build.sh` 会先用当前日期时间生成一个额外镜像标签（例如 `proxy-console:20261212-054812`），然后依次：构建新镜像 → 停止并移除旧容器 → 用新镜像启动容器。服务本身仍使用 `proxy-console:latest`，日期标签用于保留每次构建的历史镜像：旧镜像不会变成 `<none>`。

> `docker images` 里看到 `latest` 和日期标签两行是正常的：它们通常指向同一个 IMAGE ID，只是同一个镜像的两个标签，不会重复占用磁盘空间。用 `docker images --format '{{.ID}}\t{{.Repository}}:{{.Tag}}'` 可以确认。

历史镜像累积后可以顺带清理，也可以构建完直接打 Windows 包：

```bash
./build.sh --clean            # 构建启动后删除旧日期标签镜像（保留 latest 与本次标签）
./build.sh --pack             # 构建启动后运行 pack-windows.sh 打 Windows x64 包
./build.sh --pack arm64       # 打 Windows on ARM 包
./build.sh -c -p              # 两个都做，顺序：清理 → 打包
```

也可以直接执行：

```bash
docker compose up -d --build
```

此时服务使用 `proxy-console:latest`，同时按 `docker-compose.yml` 里的默认日期标签额外打一个标签（`IMAGE_TAG` 未设置时默认是 `2026-12-12`）。要手动指定日期标签：

```bash
IMAGE_TAG=2026-12-12-fix1 docker compose up -d --build
```

> Docker Compose 的 YAML 本身不能执行 `date`，所以直接跑原命令时日期标签是固定的默认值。要每次都自动使用当前日期时间并保留每一份旧镜像，请用 `./build.sh`，或者用 shell 在命令前展开：

```bash
IMAGE_TAG=$(date +%Y%m%d-%H%M%S) docker compose up -d --build
```

> 不要把 `image: proxy-console:$(date +%Y%m%d-%H%M%S)` 直接写进 compose 文件：Compose 不会执行 `$(...)`，会把它原样交给 Docker，构建时以 `invalid reference format` 失败。

启动后：

| 项目 | 地址 |
| ---- | ---- |
| 管理控制台 | http://localhost:8080 |
| 代理端口 | `localhost:1080`（HTTP + SOCKS5 混合） |

修改代码或 Dockerfile 后需要重新构建镜像：推荐 `./build.sh`（构建后会自动停掉旧容器并启动新容器）；也可以 `docker compose up -d --build`（使用默认日期标签，或先用 `IMAGE_TAG` 指定标签）。

> 镜像内的 hysteria 客户端来自仓库根目录的 `hysteria-bin` 文件（构建时 `COPY` 进镜像），**不在构建时联网下载**，因此在无法访问 GitHub 的网络环境下也能正常构建。该文件是架构相关的二进制，当前为 `linux/arm64`，且已被 `.gitignore` 忽略。详见下方「构建与 hysteria 二进制」。

### 本地运行

```bash
# 需要系统里有 hysteria / sing-box 客户端（仅使用对应出站时才需要）
python3 main.py
```

数据目录默认是程序所在目录下的 `data/`（Docker 里由环境变量 `DATA_DIR=/data` 覆盖），
所以直接运行即可；需要换目录时：

```bash
DATA_DIR=./my-data python3 main.py
```

### Windows 部署（无需容器）

Windows 上不需要 Docker，也不需要安装 Python：用 `pack-windows.sh` 生成免安装包，
里面自带 Python 运行时、`hysteria.exe` 和 `sing-box.exe`，解压后双击 `start.bat` 即可。

```bash
# 在 macOS / Linux 上打包（默认 Windows x64，可选 arm64）
./pack-windows.sh          # Windows x64
./pack-windows.sh arm64    # Windows on ARM

# 输出：dist/ProxyConsole-Windows-x86_x64.zip
# 打包脚本也接受 x64 / x86_64 作为 amd64 的别名
```

把 zip 发到 Windows 上解压运行，详细说明见包内 `README-Windows.md`（仓库里也有同名文件）。
程序会自动从 `bin\hysteria.exe`、`bin\sing-box.exe` 查找客户端，数据默认写到
`data\config.json`，无需端口映射，也不需要设置容器里的 `HOST_ALIAS`。

## 端口说明

| 端口 | 用途 |
| ---- | ---- |
| `8080` | Web 控制台 / API |
| `1080` | 代理入口（HTTP + SOCKS5 混合） |
| `12700` 起 | 每个 Hysteria 节点本机 SOCKS5 端口（**仅容器内部**，无需映射到宿主机） |

> 控制台「测试」按钮正是去连 Hysteria 节点对应的 `127.0.0.1:12700` 本地 SOCKS5 端口。如果它报「连接失败 127.0.0.1:12700」，通常不是端口映射问题，而是**该 Hysteria 客户端没有在监听**——即上游节点连不上导致客户端退出了，见下文「故障排查」。

## 配置

配置既可在 Web 控制台编辑，也可直接改 `data/config.json`。控制台的改动会自动保存（停止输入约半秒后写入），保存后持久化并即时生效（监听地址变更需重启）。控制台账号密码是例外：输入完成并离开账号/密码输入框后才会应用，避免密码只输入一半就启用认证。

```json
{
  "proxy_listen": ":1080",
  "web_listen": ":8080",
  "final_outbound": "DIRECT",
  "outbounds": [
    { "name": "DIRECT", "type": "direct", "server": "", "port": 0,
      "username": "", "password": "", "remark": "直连互联网" }
  ],
  "rules": [],
  "bypass_domains": ["localhost", "127.0.0.1", "::1", "0.0.0.0",
                     "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                     "169.254.0.0/16", "fc00::/7", "fe80::/10", "local"],
  "auto_learn": true,
  "follow_default_proxy": true,
  "auto_failover": true,
  "rule_share_enabled": false,
  "rule_share_token": "",
  "web_username": "",
  "web_password": "",
  "test_target": "1.1.1.1:443"
}
```

- `proxy_listen` / `web_listen`：监听地址，`:8080` 表示绑定所有网卡，`127.0.0.1:8080` 表示仅本机
- `final_outbound`：**默认代理出口**，必须指向某个 `outbounds` 中的节点名。它不再作为普通兜底：未命中规则的流量先直连，直连失败后才改走它；指向 `DIRECT` 时没有代理可回退，但仍会学习直连规则。默认出口连接失败时，后端会在 `auto_failover` 开启时按历史测速速度自动切换到其他可连通节点（见下文「默认代理故障切换」）
- `bypass_domains`：绕过代理列表，命中的目标始终直连（优先于所有规则，且不参与自动学习）。支持域名后缀（`localhost`、`.local`）、IP（`127.0.0.1`、`::1`）与 CIDR（`10.0.0.0/8`）
- `auto_learn`：是否开启自动学习，默认 `true`。开启后，直连成功（443 端口需通过真实 TLS 握手）会追加直连规则；直连不可用会尝试默认代理并追加代理规则
- `follow_default_proxy`：新建规则默认出口是否选择「默认代理出口（`PROXY`）」，默认 `true`。该设置只影响新建规则的默认选项，不再改写已有规则。`PROXY` 规则始终跟随 `final_outbound`，并使用全局「节点故障自动切换」；`DIRECT` 表示直连；规则里写具体节点名表示优先使用该节点，不跟随全局切换，节点不可用或达到上限时按节点自己的「自动切换」设置处理
- `auto_failover`：默认代理出口连不上时是否自动切换到其他节点，默认 `true`。控制台对应「全局设置 → 节点故障自动切换」复选框；关闭后连接失败只返回错误，不会改写 `final_outbound`。已经开始的探测也会在切换前重新检查该开关
- `rule_share_enabled` / `rule_share_token`：是否开启规则共享，以及扩展拉取规则时使用的密码。开启后，扩展用 `http://<host>:8080/api/rule-share?password=<token>` 拉取代理分流规则（见下文「共享分流规则」）。密码在 `config.json` 中是明文，请和节点凭据一样妥善保管；控制台里可以一键生成 48 位十六进制随机密码
- `web_username` / `web_password`：都为空表示关闭控制台认证
- `test_target`：连通性测试目标，支持 `host:port`、`host` 或完整 URL（如 `https://www.youtube.com/`）；**每行一个，最多 50 个**。HTTP(S) 目标会实际发起请求并返回状态码（TLS 探测不校验证书），其他端口只测 TCP

## 出站节点类型

所有节点共享字段：`name`（唯一）、`type`、`remark`。非 `direct` 节点还需要 `server`、`port`。

| type | 说明 | 额外字段 |
| ---- | ---- | ---- |
| `direct` | 直连互联网 | 无 |
| `http` | 上游 HTTP 代理（CONNECT） | `username` / `password`（可选） |
| `socks5` | 上游 SOCKS5 代理 | `username` / `password`（可选） |
| `hysteria` | Hysteria 隧道（内置客户端） | 见下 |
| `singbox` | sing-box 出站（VLESS / VMess / Hysteria2 / Trojan / SS 等） | `config`（分享链接或 outbound JSON） |

### Hysteria 节点

```json
{
  "name": "hysteria",
  "type": "hysteria",
  "server": "5.83.129.90",
  "port": 54177,
  "auth": "dongtaiwang.com",
  "sni": "bing.com",
  "insecure": true,
  "protocol": "udp",
  "alpn": "h3",
  "up_mbps": 11,
  "down_mbps": 55,
  "remark": "hysteria互联网"
}
```

| 字段 | 必填 | 说明 |
| ---- | ---- | ---- |
| `server` / `port` | 是 | Hysteria 服务器地址与端口 |
| `auth` | 是 | 认证口令 |
| `sni` | 否 | TLS SNI（伪装域名） |
| `insecure` | 否 | 跳过证书校验 |
| `protocol` | 否 | `udp` / `wechat-video` / `faketcp` |
| `alpn` | 否 | 通常填 `h3` |
| `obfs` | 否 | 混淆口令 |
| `up_mbps` / `down_mbps` | 否 | 上下行带宽限制 |

> 镜像内置的是 **Hysteria v1.3.5** 客户端，请使用 v1 协议的节点。Hysteria2 请使用下面的 `singbox` 节点类型。

### sing-box 节点（VLESS / VMess / Hysteria2 / Trojan / SS 等）

`singbox` 节点只需要一个 `config` 字段，内容可以是分享链接，也可以是单个 sing-box outbound JSON：

```json
{
  "name": "hy2",
  "type": "singbox",
  "config": "hysteria2://password@example.com:443?sni=example.com&insecure=1#hk",
  "remark": "Hysteria2 节点"
}
```

支持的分享链接：

```text
vless://uuid@host:443?security=reality&sni=...&pbk=...&sid=...&fp=chrome&type=tcp&flow=xtls-rprx-vision
vmess://base64(JSON)
trojan://password@host:443?sni=...&type=ws&path=/ws&host=...
hysteria2://password@host:443?sni=...&insecure=1&obfs=salamander&obfs-password=...
ss://base64(method:password)@host:port
```

也可以直接粘贴 sing-box 的单个 outbound 对象，例如：

```json
{
  "type": "hysteria2",
  "server": "example.com",
  "server_port": 443,
  "password": "password",
  "tls": { "enabled": true, "server_name": "example.com", "insecure": true }
}
```

程序会为每个 `singbox` 节点启动一个独立的 sing-box 客户端进程，并在本机分配一个 SOCKS5 端口给它（从 `12800` 起），proxy-console 再通过这个本地 SOCKS5 转发流量。节点配置修改后会自动重启对应客户端。

> 分享链接和节点配置里含有凭据，`data/config.json` 为明文保存，请自行保管。不要使用来源不明的免费节点，节点运营方可以看到你的流量。

### 构建与 hysteria / sing-box 二进制

构建镜像需要仓库根目录存在 `hysteria-bin`（hysteria v1.3.5 客户端，静态链接，架构相关）。它不在构建时从 GitHub 下载，所以离线/受限网络下也能构建。

- **当前仓库内的 `hysteria-bin` 是 `linux/arm64`**，适合 Apple Silicon / ARM 服务器。
- 其它架构（如 `amd64`/`386`/`arm`）请下载对应文件后重命名为 `hysteria-bin` 覆盖：

  ```bash
  # 以 amd64 为例（需要能访问 GitHub）
  curl -fL -o hysteria-bin \
    https://github.com/apernet/hysteria/releases/download/v1.3.5/hysteria-linux-amd64
  chmod +x hysteria-bin
  ```

  若 GitHub 不可达，可从任意能访问的镜像/代理解析该地址，或从已有运行的容器里导出：`docker cp proxy-console:/usr/local/bin/hysteria ./hysteria-bin`。

- 该文件已被 `.gitignore` 忽略，不会提交到仓库。

`singbox-bin`（sing-box v1.14.4 客户端）同理：当前为 `linux/arm64`，构建时由 Dockerfile 复制到 `/usr/local/bin/sing-box`。其它架构请从
<https://github.com/SagerNet/sing-box/releases> 下载对应文件并重命名为 `singbox-bin`。GitHub 不可达时可以使用镜像地址，例如 `https://ghfast.top/https://github.com/...`。该文件同样已加入 `.gitignore`。

## 分流与自动学习

> 详见 [自动学习分流与出口转换](docs/adaptive-routing.md)，包含首次学习、直连转代理、代理恢复直连、复测判定与试用回滚。

匹配顺序：

1. **绕过代理**（`bypass_domains`）：命中即直连，不再看规则，也不参与自动学习
2. **分流规则**：按顺序匹配，命中第一条即使用其 `outbound`：
   - `PROXY`：默认代理出口（跟随全局设置），会随全局默认出口切换，并使用全局「节点故障自动切换」；
   - `DIRECT`：直连；
   - 具体节点名：优先使用该节点（自定义出口），不会跟随全局默认出口，也不会触发全局故障切换；节点不可用或达到流量上限时，若该节点开启「自动切换」，手动规则会按历史测速从快到慢尝试同组未超限节点。对开启自动切换且非同步联动的手动规则，HTTP CONNECT 和 SOCKS5 访问域名 443 时还会检测连续零下行，并在保存备用出口前验证目标 HTTPS 响应。保存后由后续连接使用新出口。同组无可用节点时保留原出口并通知。
3. **兜底直连**：以上都没命中时一律直连

只有第 3 种情况（未命中任何规则、且不在绕过列表）才会触发自动学习：

- **直连成功**：先完成 TCP 连接；如果是 **443 端口**，再用该直连出口做一次带 SNI、校验证书并收发完整 HTTPS 请求的探测，拿到正常 HTTP 响应才算成功。若直连返回 **HTTP 403/404**，还会通过默认代理出口做一次同样的请求对照：代理拿到不同的正常响应时说明直连拿到的是运营商/网关拦截页，按直连失败处理并改走默认代理；两边响应一致则仍算直连可用（避免把正常的 404 站点都切到代理）。成功后自动追加一条直连规则，`outbound` 为保留值 `DIRECT`（即当前直连节点），`kind` 为 `direct`
- **直连失败 / TLS 被重置**：TCP 连不上，或者 TCP 连上但 TLS 握手被重置/超时，都视为「直连不可用」。若 `auto_learn` 开启且 `final_outbound` 指向一个代理节点，则改走该节点重试；代理连接成功后自动追加一条代理规则，`outbound` 为保留值 `PROXY`（即当前默认代理出口），`kind` 为 `proxy`。之后切换默认代理出口，这条规则会自动跟随
- 普通域名生成 `domain-suffix` 规则，IP 生成 `ip-cidr` 规则（`/32` 或 `/128`），自动规则带上 `"auto": true`、`created_at` 和 `fail_count`
- 规则写入 `data/config.json`，重启后仍然生效；同一域名不会重复添加（已有任意启用规则命中时跳过）
- 代理规则、直连规则各自最多 500 条，可在控制台「清理自动规则」或直接删除
- **自动直连规则的使用前复核**：命中自动直连规则时，443 端口会重新做一次 TLS 握手。校验结果缓存 5 分钟，避免每条连接都多握手一次；超过 5 分钟会重新校验，防止线路后来被墙仍一直走直连
- **自动降级**：直连失败时先临时尝试代理。累计失败仅用于统计，直连成功清零连续失败。连续故障达到可信等级阈值或近期故障集中时启动后台对照复测。详见 [判定说明](docs/adaptive-routing.md)。
- **断网验证**先检查百度，再检查 QQ 和 Bing。全部失败时暂停自动学习，1081 仍允许尝试代理。
- **浏览器反馈**：独立统计，连续 3 次上报触发复测，不增加后端连接失败次数。
- **启动自检**：启动约 3 秒后，校正规则元数据并执行一次到期巡检。原来独立执行的历史降级规则复测已并入巡检。重启沿用已保存的巡检时间，24 小时内不会对同一条规则重复巡检。没有候选时不触发这轮联网检查。故障后的快速复测和手动检测独立运行。
- **自动巡检**：每 24 小时检查最近 3 天内有流量的自动代理规则，跳过已安排快速恢复复测的规则。恢复后观察 50 次有效连接，失败 3～4 次时延长到 100 次，连续失败 3 次或累计失败 5 次触发对照复测。
- **手动自动检测**：控制台默认检测近 3 天有流量的自动域名规则，也可选全部可检测规则。已停用、手动接管和绕过代理的目标均跳过。检测时显示已完成和总域名数。使用与后台相同的对照判定。检测通知可撤回本轮立即切换的出口。等待二次确认的规则单独显示。
- **手动分流多选拖动**：勾选多条手动规则后拖动 ↕，以最上方勾选项为锚点整组排序，原自动学习规则槽位不变。见 [手动分流规则排序](docs/manual-rule-order.md)。
- **升级为手动分流规则**：自动学习区域的每条规则以及规则编辑弹窗里都有「升级为手动分流规则」按钮。升级会把规则写入 `auto: false` 并移到上方手动分流规则列表，之后自动学习、自检、自动检测和失败降级都不会再修改它；在编辑弹窗里升级时会使用表单当前值（包括刚修改的「使用出口」）作为手动规则。
- **直连规则不再下发**：自动学到的直连规则、手动直连规则和绕过列表都只保留在后端，共享接口的 `direct` 恒为空数组；扩展只同步 `proxy` 代理规则，其他域名一律先直连，直连失败（网络错误或 403/404）后再探测代理。这样扩展不会因为是直连规则而把域名钉死在直连上
- 控制台「自动学习的分流规则」分成代理规则、直连规则左右两栏；直连规则按 `fail_count` 降序、`created_at` 降序排列，便于发现不稳定的直连线路
- **判断依据是「TCP + TLS 是否都能建立」**：只 TCP 连上、随后 TLS 被重置的域名不会再被学成直连。典型例子是 `i.redd.it` / `preview.redd.it` 这类 Reddit 图片 CDN：TCP 可以连上，但带 SNI 的 ClientHello 会被直接 RST，旧版本会把它们记成直连，导致 `r/...` 页面图片全部加载失败

```json
{ "type": "domain-suffix", "value": "example.com", "outbound": "PROXY",
  "enabled": true, "auto": true, "kind": "proxy", "fail_count": 0,
  "created_at": 1763800000.0, "remark": "自动学习：直连失败后改走默认代理出口" }
```

直连规则使用 `outbound: "DIRECT"` 和 `kind: "direct"`。自动切换出口保留历史连接统计。

成功建立过连接的自动规则会记录 `last_traffic_at`（最近 3 天有流量的巡检筛选依据）；被 24 小时巡检或自动检测改成直连试用的规则会带一个 `direct_trial` 字段（`attempts` / `limit: 50` / `before` 快照），控制台显示「直连观察 x/50」。试用失败回滚或 50 次通过后该字段会被清除。

| type | 匹配方式 |
| ---- | ---- |
| `domain` | 域名完全相等 |
| `domain-suffix` | 域名后缀匹配（含子域） |
| `domain-keyword` | 域名包含关键词 |
| `ip-cidr` | IP 段（CIDR） |
| `final` | 兜底，命中所有（一般不需要：未命中时本来就直连） |

## 默认代理故障切换

排查固定节点、零下行或冷却问题时，先看[自动切换已实现功能与排查顺序](docs/adaptive-routing.md#自动切换已实现功能与排查顺序)。下文的 8 秒和 60 秒描述默认出口任务的重试间隔。节点冷却由 `failover_cooldown_minutes` 单独控制。

默认代理出口（`final_outbound`）连接失败时，若 `auto_failover` 开启（默认），后端会自动寻找替代节点：

1. 先用刚才失败的目标复测旧默认出口；如果已经恢复（例如单次抖动），不切换。
2. 读取 `data/node_stats.json` 中的历史测速速度，把其他代理节点按最近一次成功速度从快到慢排序；没有历史记录的节点排在后面。
3. 依次做一次真实 HTTP(S) 探测（最多 8 个候选，每次探测 4 秒超时），第一个连通的直接写成新的 `final_outbound`。
4. 写回 `data/config.json` 并递增 `config_rev`；控制台下一次 5 秒轮询会刷新「默认代理」标记，并弹出切换提示。

补充说明：

- 控制台「全局设置 → 节点故障自动切换」可随时关闭该功能；关闭后新的连接失败不会触发探测或改写默认出口，已在进行的探测会在切换前放弃。
- 故障切换只测连通性，不重新跑完整下载测速；速度排序来自历史测速结果。
- 历史速度来源：控制台「测速选中」的结果会由后端自动记录；页面加载时也会把浏览器 localStorage 里已有的历史速度同步到后端（`POST /api/speed-history`）。
- 两次自动切换尝试至少间隔 8 秒；所有候选都失败后 60 秒内不再重试，避免反复冲击节点。
- 只有「默认代理」失败才会触发；规则里明确指向其他节点的出口失败不会改全局默认。
- 探测目标优先用刚才失败的域名/端口（HTTP/HTTPS）；IP 或非 Web 端口改用 `https://www.gstatic.com/generate_204`。
- 如果刚才失败的目标本身不可达（所有候选都连不上），会用公共健康检查地址再确认旧默认是否真的挂了；只有旧默认在公共地址也不可用时才切换，避免把「站点故障」误判成「节点故障」。
- 如果候选节点是 hysteria / sing-box，探测前会先确保本地客户端已拉起。

## 免费节点搜寻

仓库里带了一套「找免费节点 → 验证 YouTube → 写进配置」的工具和手册：

- 手册：[docs/free-node-hunting.md](docs/free-node-hunting.md)（方法大纲、验证标准、踩坑记录）
- 工具：`tools/hunt/hunt.py`（抓取公开源 / 容器内批量视频探测 / 写入配置 / 同网段扫描）

```bash
# 抓取公开源（GitHub 聚合、clashnode 每日订阅、GitHub 搜索 API 发现的活跃仓库）
python3 tools/hunt/hunt.py fetch --limit 240
# 容器内批量测 YouTube（临时 sing-box，每节点一个本地入口）
python3 tools/hunt/hunt.py probe --concurrency 8
# 通过的节点追加进配置（自动备份 + 写入后复测）
python3 tools/hunt/hunt.py apply --max-apply 15
# 同源网段扫描（已知提供商的相邻 IP 复用同一套凭据）
python3 tools/hunt/hunt.py scan --cidr 202.50.253.0/24 --port 19999 \
  --password '<见 free-ss-* 的 ss:// 链接>'
```

抓取和探测的中间结果都写在 `data/hunt/`（已 gitignore）。工具不会改动现有节点、
规则和默认出口，只往 `outbounds` 末尾追加验证通过的新节点。

## 环境变量

| 变量 | 默认值 | 说明 |
| ---- | ---- | ---- |
| `DATA_DIR` | 程序目录下的 `data`（镜像内为 `/data`） | 数据目录（config.json、node_stats.json、traffic_stats.json、notifications.json、hysteria / sing-box 日志） |
| `TZ` | 镜像内 `Asia/Shanghai`，本机运行取系统时区 | 每日 / 每周 / 每月流量上限和每日统计的周期切分时区；容器里可改成自己的时区，例如 `Asia/Shanghai` |
| `HYSTERIA_BIN` | 自动查找：`<程序目录>/bin/hysteria[.exe]` → `<程序目录>/hysteria[.exe]` → `PATH` 里的 `hysteria` | hysteria 客户端二进制路径 |
| `SINGBOX_BIN` | 自动查找：`<程序目录>/bin/sing-box[.exe]` → `<程序目录>/sing-box[.exe]` → `PATH` 里的 `sing-box` | sing-box 客户端二进制路径 |
| `TEST_TARGET` | 取配置 | 覆盖连通性测试目标；多个目标用换行分隔 |
| `HOST_ALIAS` | 空（不映射） | 非空时，把节点里的 `127.0.0.1` / `localhost` 改连到该宿主机别名，例如 `host.docker.internal`（Windows 本机运行不要设置） |

## API

| 方法 | 路径 | 说明 |
| ---- | ---- | ---- |
| `GET` | `/api/config` | 读取当前配置 |
| `PUT` | `/api/config` | 保存并应用配置 |
| `GET` | `/api/status` | 运行状态（含 `config_rev` 配置版本，`auto_rules` / `auto_proxy_rules` / `auto_direct_rules` 自动规则数） |
| `POST` | `/api/auto-rules/detect` | 启动后台检测。可传 `?scope=recent` 限制为近 3 天有流量的规则，省略或 `all` 保留全量行为。GET 返回进度和结果 |
| `GET` | `/api/auto-rules/detect` | 查询检测是否进行中（`running`）以及最近一次检测摘要（`summary`） |
| `GET` | `/api/traffic-stats` | 出站节点流量统计：`proxy` / `direct` 分别为代理、直连的总流量与最近均速，`series` 为最近 2 天的 1 分钟速度点（代理下载 / 上传、直连下载 / 上传），`nodes` 为各节点累计、最近速度和周期配额 |
| `GET` | `/api/notifications` | 通知中心列表（`notifications`）和未读数（`unread`），支持 `limit` |
| `POST` | `/api/notifications/read` | 标记通知已读；body 为空或 `{}` 表示全部已读，可传 `{"ids":["..."]}` |
| `POST` | `/api/notifications/undo` | 撤回某条通知对应的配置变更，body `{"id":"通知 id"}`；对自动检测会恢复被切换的自动规则，对默认代理自动切换会恢复原来的默认出口；若配置之后又被修改，冲突项会被跳过 |
| `POST` | `/api/notifications/clear` | 清空通知 |
| `POST` | `/api/notify/test` | 使用当前 SMTP 配置发送测试邮件 |
| `POST` | `/api/test` | 连通性测试，body `{"outbound":"节点名"}` |
| `GET` | `/api/speedtest` | 获取当前可选测试地址列表 `targets` |
| `POST` | `/api/speedtest` | 批量测速，示例请求体 `{"outbounds":["节点名"],"targets":["1.1.1.1:443"]}`。省略 `targets` 时测试全部地址 |
| `POST` | `/api/speed-history` | 同步浏览器里的历史测速结果，供默认代理故障切换排序，body `{"results":{"节点名":{"ok":true,"kbps":123,"at":1700000000000}}}` |
| `GET` | `/api/rule-share?password=…` | 给浏览器扩展拉取代理分流规则；独立密码鉴权，不要求控制台 Basic 认证，只下发 `proxy`（`direct` 恒为空数组） |

`POST /api/test` 会逐个测试 `test_target` 中的所有目标，并返回每个目标的结果：

```json
{
  "ok": false,
  "latency_ms": 1032,
  "results": [
    { "target": "https://www.youtube.com/", "ok": true, "http_status": 200, "latency_ms": 612, "host": "www.youtube.com", "port": 443 },
    { "target": "www.baidu.com:443", "ok": false, "error": "连接超时：目标或上游在限定时间内无响应", "latency_ms": 6001, "host": "www.baidu.com", "port": 443 }
  ]
}
```

`ok` 表示是否所有目标都成功；每个目标的详情在 `results` 中。单目标时仍会额外返回 `http_status` 或 `error` 以兼容旧调用方。

控制台的单节点和批量「测试延迟」都会弹出地址列表，默认全选。勾选只对本轮生效。点击「停止测试」会中止当前测试并跳过后续节点，保留已完成节点的结果。

默认代理和启用的分流规则选中的代理排在 DIRECT 前，按引用规则数降序排列。跟随默认出口的规则计入当前默认代理，同数时默认代理优先。其他代理在 DIRECT 后按测速表现排列。

`POST /api/speedtest` 的可选参数 `targets` 必须是非空的已配置地址列表。服务端按配置顺序测试所选地址，仅选 TCP 地址时跳过下载。每个节点的结果里 `targets` 是逐个目标的结果（`target` / `ok` / `latency_ms` / `status` / `error`），顶层的 `latency_ms`、`status` 对应第一个目标，`kbps` 来自第一个 HTTP(S) 目标的真实下载测速，`ok` 表示所有目标都通过。控制台的节点卡片只显示第一个目标的延迟，点右侧箭头（或鼠标悬停）可以查看全部目标的延迟。

## 共享分流规则

「全局设置 → 共享分流规则（Chrome 扩展）」里可以打开共享、生成密码，并直接复制扩展要配置的地址。扩展每分钟同步一次：

```text
http://127.0.0.1:8080/api/rule-share?password=<共享密码>
```

- 只有 `rule_share_enabled=true` 且密码与 `rule_share_token` 完全一致时才返回数据；密码错误返回 `401`，未开启返回 `403`，同一来源一分钟内错误达到 30 次后返回 `429`
- 该接口**不要求控制台 Basic 认证**，密码就是唯一凭据；控制台账号密码仍然只保护管理页面
- 也支持 `Authorization: Bearer <密码>` 或请求头 `X-Share-Token: <密码>`，避免把密码放在 URL 里
- 支持 CORS，扩展在 content script 里也能直接 `fetch`

新版扩展带上 `X-Rule-Version: 2`，额外获取按优先级排列的 `policy`，包含手动直连和绕过规则。新版通过 `POST /api/client/events` 发送失败域名和对应的 `X-Client-Event-Ids`，成功后不再重复报告。事件去重保存在内存中，重启后重置。

旧版返回示例（`proxy` 是实际同步的代理规则；`direct` 保留为空数组只为兼容旧版扩展的解析）：

```json
{
  "direct": [],
  "proxy": [
    { "type": "domain-suffix", "value": "example.com" },
    { "type": "ip-cidr", "value": "8.8.8.0/24" }
  ]
}
```

- `type` 与分流规则一致：`domain`（精确域名）、`domain-suffix`（域名后缀）、`domain-keyword`（包含关键字）、`ip-cidr`
- `proxy` 只包含启用且实际生效出口不是直连节点的规则。自动学到的直连规则、手动直连规则、绕过列表和停用规则都不会下发；`direct` 恒为空
- 同一匹配项只出现一次
- 扩展只同步 `proxy`，不应同步或使用 `direct`。没有命中代理规则时一律先尝试直连；直连失败（连接错误或 HTTP 403/404）后扩展再探测并学习代理，不能因为后台曾经把某个域名学习成直连就永久强制直连
- 扩展带上 `If-None-Match`（值为上次响应的 `ETag`）时，规则未变化会得到 `304 Not Modified`，定时轮询也不会重复传输规则体
- 扩展可用请求头 `X-Client-Proxy-Hosts` 上报直连失败的域名。自动直连规则用 `client_fail_count` 单独统计浏览器反馈。

## 故障排查

### 控制台测试 Hysteria 节点报「连接失败 127.0.0.1:12700」

这是**本地 Hysteria 客户端没在监听**，通常是上游节点不可达导致客户端退出。查看日志确认：

```bash
docker exec proxy-console tail -50 /data/hysteria/hysteria.log
```

- 看到 `error:timeout: no recent network activity` / `Out of retries, exiting...`：上游节点连不上（节点已失效或被网络阻断），换一个可用节点即可。客户端会在进程退出后自动重试拉起，节点恢复后无需手动操作。
- 看到 `hysteria 客户端未运行（二进制缺失...）`：容器内没有 hysteria 二进制，检查 Dockerfile 下载步骤。

### 出站节点填 `127.0.0.1` 连不上宿主机代理

容器内的 `127.0.0.1` 指向容器自身，而不是宿主机。有两种处理方式：

1. 节点服务器地址直接填 `host.docker.internal`（例如 `host.docker.internal:20172`）。Docker Desktop（macOS / Windows）默认可用；Linux 需要额外添加 `extra_hosts`。
2. 保留节点里的 `127.0.0.1`，给 proxy 容器设置 `HOST_ALIAS=host.docker.internal`。程序会在连接时把 `127.0.0.1` / `localhost` 自动映射到该别名。仓库的 `docker-compose.yml` 已默认设置该变量，并配置了：

```yaml
extra_hosts:
  - "host.docker.internal:host-gateway"
```

`HOST_ALIAS` 为空时保持原行为（不会做任何映射）。注意：开启后，节点里所有 `127.0.0.1` / `localhost` 都会被当作宿主机地址。

### 修改配置后未生效

监听地址（`proxy_listen` / `web_listen`）变更需要重启容器；其余配置自动保存后即时生效。

## 项目结构

```
.
├── main.py            # 后端（代理 + Web + API + hysteria / sing-box 子进程管理，跨平台）
├── runtime_state.py   # 规则统计与近期出口
├── routing_support.py # 分流索引及共享策略
├── node_formats.py    # 节点导入导出
├── singbox_support.py # 分享链接 -> sing-box outbound 转换
├── index.html         # Web 控制台（单文件前端）
├── Dockerfile         # 镜像（COPY hysteria-bin / singbox-bin，构建时不联网）
├── docker-compose.yml
├── build.sh           # 构建并启动（镜像自动打日期时间标签）
├── tools/hunt/        # 免费节点搜寻工具（抓取 / 探测 / 落库 / 同网段扫描）
├── docs/free-node-hunting.md  # 免费节点搜寻手册与执行记录
├── docs/adaptive-routing.md     # 自动学习、双向转换、复测与试用回滚
├── docs/auto-learning-rules.md  # 旧版实现记录及策略摘要
├── start.bat          # Windows 启动脚本（免安装包内使用）
├── stop.bat           # Windows 残留子进程清理
├── pack-windows.sh    # 生成 Windows 免安装 zip（自带 Python + 两个客户端）
├── README-Windows.md  # Windows 包内的使用说明
├── hysteria-bin       # 容器用 hysteria v1.3.5 客户端（Linux，已 gitignore）
├── singbox-bin        # 容器用 sing-box v1.14.4 客户端（Linux，已 gitignore）
└── data/              # 运行时数据（config.json、node_stats.json、traffic_stats.json、notifications.json、backups/、hysteria / sing-box 日志）
```

## 说明

- `data/hysteria/*.json` 与 `*.log` 由程序自动生成，请勿手工修改；旧版本遗留的 `*.yaml` 不会被使用，可安全删除。
- `data/singbox/*.json` 与 `*.log` 由程序根据节点配置自动生成，修改节点后会自动重建。
- `data/traffic_stats.json` 保存代理 / 直连的累计流量、最近 2 天的 1 分钟速度桶、各节点累计和近 62 天每日用量（供天 / 周 / 月配额计算）；进程运行期间每 30 秒落盘一次，退出时也会保存。删除该文件只会清空流量统计，不影响节点和规则。页面顶部的代理、直连总流量与折线图互不混合，节点卡片显示的是实际经过该节点的近 5 分钟平均速度、累计流量和周期配额。
- `data/notifications.json` 保存页面通知（最多 300 条）。直连探测断网 / 恢复、默认节点或自定义节点不可用、达到流量上限、自动切换等事件会写入通知；在「全局设置 → 邮件通知」中配置 SMTP 后，同一告警也会发送邮件。关闭邮件通知或发送失败不会影响页面通知。
- `data/backups/config-*.json` 是节点变更前的自动备份，`config-*-manual.json` 是「节点恢复」里手动点的备份；它们和 `config.json` 一样含明文凭据，请一并妥善保管。程序只自动清理自己生成的备份，保留最近 30 份。
- 代理入口无鉴权，请勿直接暴露到公网；控制台认证只保护管理界面，不保护代理端口。规则共享接口用独立密码鉴权，地址里的密码等同于读取规则的凭据，泄露后请立即在控制台重新生成。
