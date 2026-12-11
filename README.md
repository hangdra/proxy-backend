# Proxy Console

一个轻量的代理控制台：单个进程同时提供 **HTTP / SOCKS5 混合入站代理** 和 **Web 管理界面**，支持按规则把流量分流到多个出站节点（直连 / HTTP / SOCKS5 / Hysteria / sing-box）。

- 仅依赖 Python 3.9+ 标准库，无第三方 Python 依赖
- Hysteria 出站由镜像内置的官方 Hysteria v1 客户端（`hysteria v1.3.5`）子进程实现
- sing-box 出站由镜像内置的 sing-box 子进程实现，支持 VLESS / VMess / Hysteria2 / Trojan / Shadowsocks 等
- 配置持久化到 `data/config.json`，支持环境变量覆盖
- 同时支持 Docker（Linux）与 **Windows 免安装包**（无需容器，见「Windows 部署」）

## 功能特性

- **混合入站**：同一代理端口自动识别 HTTP（含 `CONNECT`）与 SOCKS5
- **多种出站**：`direct` / `http` / `socks5` / `hysteria` / `singbox`
- **sing-box 协议**：支持 `vless://`、`vmess://`、`trojan://`、`hysteria2://`、`hy2://`、`ss://` 分享链接，或直接粘贴 sing-box outbound JSON
- **规则分流**：`domain` / `domain-suffix` / `domain-keyword` / `ip-cidr` / `final`（兜底）；**未命中任何规则时一律直连**
- **代理规则跟随默认出口**：规则里的代理出口默认解析为全局「默认代理出口」，换节点后所有代理规则一起切换，可关闭以按规则指定不同节点
- **自动学习**：未命中规则的请求先直连；**443 端口还要通过一次真实 TLS 握手**才算直连成功，TCP 能连上但 TLS 被重置的域名会改走默认代理并记为代理规则，而不是直连规则
- **默认代理自动切换**：默认代理连接失败时，按历史测速速度从快到慢测试其他节点，第一个能连通的自动设为新默认出口，并写回配置；可在「全局设置 → 节点故障自动切换」里关闭
- **自动规则统计**：直连规则累计连接失败次数，按失败次数、添加时间排序；控制台把自动规则分成「代理规则」与「直连规则」两栏
- **绕过代理**：独立于规则的直连白名单（`localhost`、`127.0.0.1`、内网网段等），命中后始终直连，也不会触发自动学习
- **Web 控制台**：可视化编辑节点、规则、绕过列表与全局设置，改动自动保存，一键延迟 / 视频测速
- **节点测速**：勾选要测的节点后逐个串行测速，真实下载一段内容，得到首字节延迟与下载速度；结果按节点展示并保存在浏览器本地
- **视频测速**：用真实 YouTube 视频流（googlevideo）测速，给出实际可流畅播放的最高画质；免费节点能不能看视频一眼就能判断
- **节点导入**：支持单条链接、每行一条批量粘贴、整段 base64 订阅、订阅 URL、二维码图片（选择 / 拖拽 / Ctrl+V 粘贴）和 `.txt` / `.json` 文件；兼容 VLESS / VMess / Trojan / Hysteria2 / SS / HTTP / SOCKS5 / Hysteria v1
- **节点备份与恢复**：每次节点列表变化前自动备份旧配置（保留最近 30 份）；「节点恢复」里可以按名称/服务器搜索历史节点，勾选后追加回当前列表，同名节点自动改名，不覆盖现有节点
- **直连规则成功率**：自动学习的直连规则同时统计成功/失败次数与失败率，避免把本来能直连的域名误改成代理
- **设为默认**：节点卡片上一键切换默认代理出口（配合「跟随默认出口」时全部代理规则一起切换）
- **进程自愈**：hysteria / sing-box 客户端退出后自动重新拉起
- 可选的控制台 Basic Auth

## 快速开始

### Docker（推荐）

```bash
./build.sh
```

`build.sh` 会先用当前日期时间生成一个额外镜像标签（例如 `proxy-console:20261212-054812`），然后依次：构建新镜像 → 停止并移除旧容器 → 用新镜像启动容器。服务本身仍使用 `proxy-console:latest`，日期标签用于保留每次构建的历史镜像：旧镜像不会变成 `<none>`。

> `docker images` 里看到 `latest` 和日期标签两行是正常的：它们通常指向同一个 IMAGE ID，只是同一个镜像的两个标签，不会重复占用磁盘空间。用 `docker images --format '{{.ID}}\t{{.Repository}}:{{.Tag}}'` 可以确认。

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
  "web_username": "",
  "web_password": "",
  "test_target": "1.1.1.1:443"
}
```

- `proxy_listen` / `web_listen`：监听地址，`:8080` 表示绑定所有网卡，`127.0.0.1:8080` 表示仅本机
- `final_outbound`：**默认代理出口**，必须指向某个 `outbounds` 中的节点名。它不再作为普通兜底：未命中规则的流量先直连，直连失败后才改走它；指向 `DIRECT` 时没有代理可回退，但仍会学习直连规则。默认出口连接失败时，后端会在 `auto_failover` 开启时按历史测速速度自动切换到其他可连通节点（见下文「默认代理故障切换」）
- `bypass_domains`：绕过代理列表，命中的目标始终直连（优先于所有规则，且不参与自动学习）。支持域名后缀（`localhost`、`.local`）、IP（`127.0.0.1`、`::1`）与 CIDR（`10.0.0.0/8`）
- `auto_learn`：是否开启自动学习，默认 `true`。开启后，直连成功（443 端口需通过真实 TLS 握手）会追加直连规则；直连不可用会尝试默认代理并追加代理规则
- `follow_default_proxy`：规则中的代理出口是否统一跟随默认代理出口，默认 `true`。开启后，所有指向代理节点的规则都改走 `final_outbound`，换默认代理时无需逐条修改；关闭后每条规则按自己的 `outbound` 选择节点。`PROXY` / `DIRECT` 是保留出口值，任何模式下分别表示默认代理出口和直连，`PROXY` 不能用作节点名。开启跟随时，加载或保存配置会把规则里指向具体代理节点的 `outbound` 归一化为 `PROXY`（指向直连节点的规则保持不变），保证存储值与实际生效出口一致；删除被规则引用的节点时，这些规则会自动改走默认代理出口，直连节点则改为 `DIRECT`
- `auto_failover`：默认代理出口连不上时是否自动切换到其他节点，默认 `true`。控制台对应「全局设置 → 节点故障自动切换」复选框；关闭后连接失败只返回错误，不会改写 `final_outbound`。已经开始的探测也会在切换前重新检查该开关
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

匹配顺序：

1. **绕过代理**（`bypass_domains`）：命中即直连，不再看规则，也不参与自动学习
2. **分流规则**：按顺序匹配，命中第一条即使用其 `outbound`。若该出口是代理节点且 `follow_default_proxy` 开启（默认），则解析为当前的默认代理出口；`PROXY` 是保留值，始终表示默认代理出口（不能用作节点名）
3. **兜底直连**：以上都没命中时一律直连

只有第 3 种情况（未命中任何规则、且不在绕过列表）才会触发自动学习：

- **直连成功**：先完成 TCP 连接；如果是 **443 端口**，再用该直连出口做一次带 SNI 的真实 TLS 握手，握手通过才算成功。成功后自动追加一条直连规则，`outbound` 为保留值 `DIRECT`（即当前直连节点），`kind` 为 `direct`
- **直连失败 / TLS 被重置**：TCP 连不上，或者 TCP 连上但 TLS 握手被重置/超时，都视为「直连不可用」。若 `auto_learn` 开启且 `final_outbound` 指向一个代理节点，则改走该节点重试；代理连接成功后自动追加一条代理规则，`outbound` 为保留值 `PROXY`（即当前默认代理出口），`kind` 为 `proxy`。之后切换默认代理出口，这条规则会自动跟随
- 普通域名生成 `domain-suffix` 规则，IP 生成 `ip-cidr` 规则（`/32` 或 `/128`），自动规则带上 `"auto": true`、`created_at` 和 `fail_count`
- 规则写入 `data/config.json`，重启后仍然生效；同一域名不会重复添加（已有任意启用规则命中时跳过）
- 代理规则、直连规则各自最多 500 条，可在控制台「清理自动规则」或直接删除
- **自动直连规则的使用前复核**：命中自动直连规则时，443 端口会重新做一次 TLS 握手。校验结果缓存 5 分钟，避免每条连接都多握手一次；超过 5 分钟会重新校验，防止线路后来被墙仍一直走直连
- **自动降级**：自动直连规则 TLS 校验失败时立即降级为代理规则（`kind` 改为 `proxy`、`outbound` 改为 `PROXY`），当次请求直接改走代理；TCP 连接失败则累计 `fail_count`，达到 3 次后降级。这同时会修复旧版本只按 TCP 成功学到的坏规则
- 控制台「自动学习的分流规则」分成代理规则、直连规则左右两栏；直连规则按 `fail_count` 降序、`created_at` 降序排列，便于发现不稳定的直连线路
- **判断依据是「TCP + TLS 是否都能建立」**：只 TCP 连上、随后 TLS 被重置的域名不会再被学成直连。典型例子是 `i.redd.it` / `preview.redd.it` 这类 Reddit 图片 CDN：TCP 可以连上，但带 SNI 的 ClientHello 会被直接 RST，旧版本会把它们记成直连，导致 `r/...` 页面图片全部加载失败

```json
{ "type": "domain-suffix", "value": "example.com", "outbound": "PROXY",
  "enabled": true, "auto": true, "kind": "proxy", "fail_count": 0,
  "created_at": 1763800000.0, "remark": "自动学习：直连失败后改走默认代理出口" }
```

直连规则形状相同，只是 `outbound` 为 `"DIRECT"`、`kind` 为 `"direct"`，备注为“自动学习：直连成功，记录为直连分流”。被自动降级的规则备注为“自动降级：直连被 TLS 重置/反复失败，已改走默认代理出口”。

| type | 匹配方式 |
| ---- | ---- |
| `domain` | 域名完全相等 |
| `domain-suffix` | 域名后缀匹配（含子域） |
| `domain-keyword` | 域名包含关键词 |
| `ip-cidr` | IP 段（CIDR） |
| `final` | 兜底，命中所有（一般不需要：未命中时本来就直连） |

## 默认代理故障切换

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
| `DATA_DIR` | 程序目录下的 `data`（镜像内为 `/data`） | 数据目录（config.json、node_stats.json、hysteria / sing-box 日志） |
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
| `POST` | `/api/test` | 连通性测试，body `{"outbound":"节点名"}` |
| `POST` | `/api/speedtest` | 批量测速（连通性 + 下载速度），body `{"outbounds":["节点名"]}`；结果自动写入速度历史 |
| `POST` | `/api/speed-history` | 同步浏览器里的历史测速结果，供默认代理故障切换排序，body `{"results":{"节点名":{"ok":true,"kbps":123,"at":1700000000000}}}` |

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
├── singbox_support.py # 分享链接 -> sing-box outbound 转换
├── index.html         # Web 控制台（单文件前端）
├── Dockerfile         # 镜像（COPY hysteria-bin / singbox-bin，构建时不联网）
├── docker-compose.yml
├── build.sh           # 构建并启动（镜像自动打日期时间标签）
├── tools/hunt/        # 免费节点搜寻工具（抓取 / 探测 / 落库 / 同网段扫描）
├── docs/free-node-hunting.md  # 免费节点搜寻手册与执行记录
├── start.bat          # Windows 启动脚本（免安装包内使用）
├── stop.bat           # Windows 残留子进程清理
├── pack-windows.sh    # 生成 Windows 免安装 zip（自带 Python + 两个客户端）
├── README-Windows.md  # Windows 包内的使用说明
├── hysteria-bin       # 容器用 hysteria v1.3.5 客户端（Linux，已 gitignore）
├── singbox-bin        # 容器用 sing-box v1.14.4 客户端（Linux，已 gitignore）
└── data/              # 运行时数据（config.json、node_stats.json、backups/、hysteria / sing-box 日志）
```

## 说明

- `data/hysteria/*.json` 与 `*.log` 由程序自动生成，请勿手工修改；旧版本遗留的 `*.yaml` 不会被使用，可安全删除。
- `data/singbox/*.json` 与 `*.log` 由程序根据节点配置自动生成，修改节点后会自动重建。
- `data/backups/config-*.json` 是节点变更前的自动备份，`config-*-manual.json` 是「节点恢复」里手动点的备份；它们和 `config.json` 一样含明文凭据，请一并妥善保管。程序只自动清理自己生成的备份，保留最近 30 份。
- 代理入口无鉴权，请勿直接暴露到公网；控制台认证只保护管理界面，不保护代理端口。
