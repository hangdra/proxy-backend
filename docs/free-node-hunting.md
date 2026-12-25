# 免费代理节点寻找与验收指南

> **范围：** Windows 上从公开授权来源收集、独立验证、按组交付节点。验收 YouTube 真实首页与实际 Google 视频 CDN：按字节区间验证，或观察官方播放器短时间内真实解码。均不承诺持续播放、吞吐或其他平台可用。

## 1. 总体流程

```mermaid
flowchart TD
    A["核对公开来源与使用许可"] --> B{"直连下载成功？"}
    B -- "是" --> D["保存订阅快照并记录来源"]
    B -- "否" --> C["通过本机 1080 下载；失败换源"]
    C --> D
    D --> E["解析、去重、核对公网端点"]
    E --> F["临时目录与回环端口；固定候选出站"]
    F --> G{"YouTube 真实网页与实际视频 CDN 均通过？"}
    G -- "否" --> H["记录原因；换候选或来源"]
    H --> E
    G -- "是" --> I{"已取得 5–10 个合格节点？"}
    I -- "不足 5 个" --> E
    I -- "是" --> J["写入 youtube_new2，并回读核对"]
```

**两条路径要分开。** 拉取订阅：本机 → 1080 → 发布者。验收：本机 → 临时回环端口 → 指定候选 → Google 目标域。若验收链路依赖 1080、系统 VPN/TUN 或其他代理，就不能称为独立候选通过。

## 2. 网页与实际视频 CDN 判定、停止条件

**2026-12-24 最新口径：连接成功、本机 1080 成功、裸域收到 HTTP 响应均不足以入组。** 同一个候选必须先刷出真实 YouTube 网页，同时实际可用的视频 CDN 响应通过。

| 检查 | 成功 | 失败 / 不算成功 |
| --- | --- | --- |
| 候选及路径 | 公网端点配置有效；独立回环、唯一候选出站，无直连或原 1080 回退 | TLS 或连接重置、代理握手失败、不可解析、超时、实际出口不明 |
| 网页 DNS/TLS | 候选解析 youtube.com/www.youtube.com；HTTPS 证书链和主机名均有效 | DNS 污染、无有效连接、证书校验失败；不能用硬编码 IP 冒充默认路径 |
| 网页 HTTP | GET https://youtube.com/，跟随正常站内跳转，最终 HTTP 200，响应为实际有效 YouTube 页面 HTML，检查正文及页面特征 | 仅 CONNECT/301/404/403、401/429/5xx、HTTP 000、非页面响应、验证码/登录/代理错误页、TLS reset 或超时 |
| 视频域 DNS/TLS | 同候选访问真实、当前有效的 *.googlevideo.com 媒体 URL，证书链及主机名有效 | 裸域或 redirector 能连接只能预筛；子域解析/签名失败、重置、证书校验失败均不是视频通过 |
| 视频 CDN（二选一） | **单轨：**同候选 GET 有效 video-only URL，返回 206、匹配的 Content-Range（bytes 0-0/总大小）、video MIME 与 1 字节正文。**播放器：**同候选正常播放事先核实的无音乐样片，取得目标片对应的 googlevideo 媒体 HTTPS 200/206、非零响应体，且画面宽度 > 0、视频帧数增长、播放时间实际推进至少 2 秒 | 仅有 SABR POST、返回 200 空壳、只有音频、播放器有封面、进度因 seek 跳变、站点要求验证、TLS 或 HTTP 失败，均不算通过；播放器真播放分支不要求单独 Range 206 |
| 最终入组 | 网页和视频两项均通过，达到 5–10 条就停止 | 两项只过一项、路径无法确认或本轮少于 5 条，记录实际结果；不补未测节点 |

### 2.1 DNS、有效签名与测试边界

本机 DNS 可能异常，所以本机直接 DNS 查询的成败不能替代独立候选的域名解析结果。以 SOCKS5h 把原始目标域交给候选；不要把固定 IP、修改 hosts、已有 1080 返回结果冒充候选默认路径通过。诊断时使用的固定解析或替代域必须单独标记。

1. 裸域 googlevideo.com 优先用于快速预筛（其 403/404，或 redirector.googlevideo.com 结果只说明对应目标的网络情况）。即便预筛通过，仍必须验证实际媒体 CDN URL；裸域本身异常不能自动否决真实媒体子域。
2. 通过同一候选、遵守目标网站允许的正常访问流程，获取公开非音乐测试视频的当前有效签名 CDN URL。不能拿其他出口的过期/绑定 IP URL 代替，也不能绕过认证、验证码或地区/访问控制。优先用户提供或清楚标识许可的非音乐样本；签名地址仅留本地临时环境，不在文档、日志、公开消息贴出。
3. HEAD 仅作预检，不能证明收到媒体字节。单轨分支用限长 1 字节的 Range；官方播放器返回 SABR 时，不拼 URL、不改签名，按 §3.4 用无声测试片验证真实画面。两种方法都不获取受保护音乐，不做长时播放及吞吐承诺。

## 3. 操作步骤

### 3.1 找公开来源并下载

1. 从服务商明确开放的免费配置、社区志愿者订阅、维护者公开发布页开始。可用 [hunt.py](../tools/hunt/hunt.py#L51) 的 `STATIC_SOURCES` / `NEW_SOURCES` 作历史来源索引；**使用前核对当前原发布页与许可**。聚合仓库不自动等同于授权，疑似泄露或私人链接不使用。
2. 在 GitHub 用“免费节点 订阅”“sing-box free nodes”“v2ray subscription”“clash proxies”加近七天更新条件找线索。优先查**实际订阅文件**的更新时间和不同版本，不只看仓库 README 的活跃度。沿公开的来源声明找上游；不同镜像、全量版和精选版可属同一来源家族。不运行外部脚本。
3. 建立本轮专用系统临时目录，先直连获取，失败后可指定 `http://127.0.0.1:1080`。项目 1080 默认是 HTTP CONNECT / SOCKS5 混合入站；本机已用 HTTP 方式实测访问 `https://youtube.com/` 得 301。作为来源下载入口建议先用实测的 HTTP 方式，实际端口以本机配置为准。
4. 记录来源原页、获取时间、直连/1080 路径和快照 SHA-256。失败或空文件不进入解析；先辨别 HTML 错误页、登录页和实际订阅格式。多个镜像同摘要只留一份。

### 3.1.1 本轮实际核对的公开免费来源（2026-12-24）

以下是入口清单，不是通过节点清单。节点测试代理已实际从这些项目抓取候选；说明页和订阅页均为公开入口。发布者免费声明不保证其中每条配置当前有效，跨轮次必须重新检查是否更新及是否仍允许使用。

| 网站 / 原发布者 | 实际取数入口 | 免费授权线索、更新情况 |
| --- | --- | --- |
| [End GFW](https://end-gfw.com/) | [公开订阅文件](https://raw.githubusercontent.com/hello-world-1989/cn-news/main/end-gfw-free) | [官方常见问题](https://www.end-gfw.com/faq)称免费节点由其自身提供，会随封锁换 IP；取最新订阅，不能因官网可访问就判节点通过 |
| [General VPN](https://github.com/general-vpn/Free-VPN-Servers) | [公开 Shadowsocks 列表](https://github.com/general-vpn/FREE-Shadowsocks-Servers/blob/main/README.md) | 发布者声明自建免费节点，同时公告服务器缩减；地址及可用性以新列表、实测为准 |
| [MahsaNet](https://mahsanet.com/app/mahsang) | [公开订阅仓](https://github.com/mahsanet/MahsaFreeConfig)，[示例订阅](https://raw.githubusercontent.com/mahsanet/MahsaFreeConfig/main/mci/sub_1.txt) | 官方说明配置由捐赠者提供；仅使用公开列表，不取私人分享码或带私人令牌的链接；不同文件可能重复 |
| [ChromeGo 项目说明](https://github.com/bannedbook/fanqiang/wiki/Chrome%E4%B8%80%E9%94%AE%E7%BF%BB%E5%A2%99%E5%8C%85) | [维护配置仓](https://gitlab.com/free9999/ipupdate)，[公开 sing-box JSON](https://gitlab.com/api/v4/projects/16734595/repository/files/singbox%2Fconfig.json/raw?ref=HEAD)，[公开 Clash Meta YAML](https://gitlab.com/api/v4/projects/16734595/repository/files/clash.meta%2Fconfig.yaml/raw?ref=HEAD) | 说明页声明提供免费内置服务器并维护更新。本轮经本机 1080 取配置数据，不运行打包工具、不执行其脚本、不采用关闭安全软件的建议；仅提取已确认允许公众使用的条目 |

项目旧清单还可作为来源线索，例如 [Eternity](https://raw.githubusercontent.com/mahdibland/ShadowsocksAggregator/master/Eternity.txt)、[Radikal verified](https://raw.githubusercontent.com/0xRadikal/Free-v2ray-Configs/main/verified/configs_base64.txt)、[Au1rxx](https://raw.githubusercontent.com/Au1rxx/free-vpn-subscriptions/main/output/v2ray-base64.txt)；这些属于历史候选快照来源，并非本轮已通过或授权新核验的节点。完整历史入口见 [hunt.py](../tools/hunt/hunt.py#L51)。

更新判断：优先发布者近期文件提交记录、文件摘要变化与公开公告。仓库活跃不代表节点更新；缺少具体更新时间就记录“未核实”，不能猜测为每日更新。

### 3.1.2 本轮补充来源与镜像取源

| 发布入口 | 本轮获取方法与证据 |
| --- | --- |
| [morpheusadam/v2ray-config](https://github.com/morpheusadam/v2ray-config) | [jsDelivr 公开订阅镜像](https://cdn.jsdelivr.net/gh/morpheusadam/v2ray-config@main/subs/bundles/verified.txt) 作为取数入口（路径按仓库实际文件及分支复核）；公开清单内节点仍需核实提供者允许公众使用 |
| [free-nodes/v2rayfree](https://github.com/free-nodes/v2rayfree) | [jsDelivr 公开订阅](https://cdn.jsdelivr.net/gh/free-nodes/v2rayfree@main/sub)；本轮经1080成功完整下载 |
| [Free Nodes Radar](https://radarhub.top/) | [公开订阅](https://radarhub.top/v2ray.txt)；本轮经1080成功完整下载 |
| [Au1rxx](https://github.com/Au1rxx/free-vpn-subscriptions) | [jsDelivr](https://cdn.jsdelivr.net/gh/Au1rxx/free-vpn-subscriptions@main/output/singbox.json) 本轮限时取源超时，丢弃不完整文件；Pages 路径返回 404，不沿用旧缓存 |

**新方法（已实测取源）**：GitHub 原始链接不稳定时，可核对维护仓、分支、文件路径，再尝试同一公开文件的 jsDelivr URL。镜像不是独立节点来源，也不能保证与 HEAD 同步；记录下载时间及摘要，仅完整、解析成功的响应进入候选池。发现公开聚合入口并不自动授权任意个人凭据；不接受私有或授权不明配置。
Windows 示例（`$url` 先设为已核实的公开 HTTPS 订阅地址）：

```powershell
$run = Join-Path ([IO.Path]::GetTempPath()) ("proxy-hunt-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $run -ErrorAction Stop | Out-Null
$part = Join-Path $run 'source.txt.part'
$raw = Join-Path $run 'source.txt'
$via = 'direct'
curl.exe -q -fSs --proto '=https' --connect-timeout 8 --max-time 40 --noproxy '*' $url -o $part
if ($LASTEXITCODE -ne 0) {
    $via = 'http1080'
    curl.exe -q -fSs --proto '=https' --connect-timeout 8 --max-time 40 --noproxy= --proxy http://127.0.0.1:1080 $url -o $part
}
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $part) -or (Get-Item -LiteralPath $part).Length -le 0) {
    throw '来源下载失败，不沿用旧文件'
}
Move-Item -LiteralPath $part -Destination $raw -ErrorAction Stop
[pscustomobject]@{ TimeUtc = [DateTime]::UtcNow.ToString('o'); Via = $via; Sha256 = (Get-FileHash -LiteralPath $raw).Hash }
```

### 3.2 解析和安排批次

- 分享链接走 `extract_links → parse_candidate`，支持明文、整份 Base64 和部分逐行编码；支持的协议由 `parse_node_config` 决定。Clash YAML、sing-box JSON、HTTP/SOCKS 表格先按各自结构提取节点，保留完整的合法传输与认证参数，不把外部 DNS、路由、脚本或远程引用纳入本机配置。
- 配置指纹不计节点显示名称，保留连接、认证、传输差异；端点键为协议、主机和端口。先按指纹去重，再尽量测不同端点和来源家族。**端点不等于出口 IP**；不做额外 IP 查询时不宣称出口数。
- 排除私有、回环、保留、组播等非公网目的地址；域名应核对所有解析地址并避免内网访问。解析工具不替代 DNS 检查。无解析条目时核对实际格式，而不是提高探测范围。
- 从少量来源轮换开始，先少量并发测试；来源几乎无新增或反复失败就换上游。没有配额需求时，在够 5–10 条后结束，不跑全池。

### 3.3 只通过候选测两域

在本轮临时目录生成 sing-box 测试配置，用本机 `bin\sing-box.exe check -c <配置>` 核对。本轮采用随机空闲的回环 SOCKS5 端口，每份临时配置只保留一个候选出站，`route.final` 直接指向它；测试子进程清除继承的代理环境变量。需要批测时，每个入站必须固定对应候选，未匹配流量拒绝，禁止直连、自动切换和默认 1080 回退。只启动自己创建的临时进程。项目的单节点 `build_config` 可参考；旧批量 worker 的默认直连回退**不能**原样用作验收。

以下仅为网络预筛示例，不是最终入组检查。以一个已跑起来的临时 SOCKS5 端口为例。命令禁用用户 curl 配置、显式代理、不下载正文到文件，不跳过 TLS 校验，也不自动跟随跨站跳转。使用已确认未占用且不同于 1080 的端口替换 `$probePort`。

```powershell
foreach ($url in 'https://youtube.com/', 'https://googlevideo.com/') {
    $result = curl.exe -q -sS --noproxy= --proxy "socks5h://127.0.0.1:$probePort" `
        --proto '=https' --connect-timeout 5 --max-time 12 -o NUL `
        -w 'http=%{http_code} redirect=%{redirect_url}' $url
    [pscustomobject]@{ Target = $url; CurlExit = $LASTEXITCODE; Result = $result }
}
```

预筛同时看 curl 退出码和目标端状态。如果输出 HTTP 000、代理错误，或证书/主机名不符，按失败记录。可检查候选日志里的出站标签；对照时使用不同的本机端口，不能把 1080 的成功当成候选成功。

### 3.4 网页和实际媒体的最终验收

**选择样本：** 单轨 Range 曾用 [Me at the zoo](https://www.youtube.com/watch?v=jNQXAC9IVRw)（现场旁白，非音乐）。短时播放用美国国家档案馆发布的 NASA 原始[阿姆斯特朗训练无声片](https://www.youtube.com/watch?v=yBHJ30J2gsw)，档案号 [81442758](https://catalog.archives.gov/id/81442758)，发布者明确说明为无声影片。先确认目标 ID 和正常可播放状态，不用用户账号或现有浏览器资料，不测试广告或其他片段。**不保存或公开媒体签名地址，不下载完整视频。**

示意验收逻辑（实际检查以本轮测试结果为证，非项目内置函数）：

~~~text
正常 GET youtube.com，跟随同站跳转
  若 final HTTP != 200 或 HTML 不是真实 YouTube 页面：失败（记录原因）
同候选打开正常公开测试片；目标片需匹配、不得是广告/挑战/登录墙。
├─ 有合法单轨直链：发 Range bytes=0-0，验 206、Content-Range、video/*、1 字节正文。
├─ 官方播放器走 SABR 或未给单轨直链：不更改/伪造协议；观察正常播放。
│  ├─ 关联目标片非缓存 *.googlevideo.com/videoplayback 的 200/206 + 非零媒体正文；
│  └─ 确认 videoWidth > 0，两个实测点之间解码帧增长，currentTime 自然前进 ≥ 2s。
└─ 均未满足：按阶段记录未通过。主页 + 其中一条媒体证据同时成立才允许入组。
~~~

可用 curl 的 --range 0-0、--max-filesize 1 和有限超时做媒体微量请求；响应正文丢弃，不自动扩大下载、不自动追踪非 Google CDN 重定向。需要检查响应头是否有效，不能依据 TCP 握手或 curl 本地代理连接成功判断；HEAD 返回普通 200 也不能代替 206 验证。记录测试时间、候选 ID、HTTP 最终码、页面特征、视频 MIME、Content-Range 与错误分类；签名 URL 和原始敏感响应头不公开。

## 4. 数据和写入契约

| 对象 | 记录与边界 |
| --- | --- |
| 来源快照 | 发布页、时间、下载路径、SHA-256、格式；原始内容只保存在本机临时目录 |
| 候选 | 批内 ID、来源家族、协议、配置指纹、端点键；完整链接保留在本机，报告不带凭据 |
| 验收 | 批内 ID、测试时间、隔离端口、主页最终状态与 HTML 特征；媒体记录 Range 证据，或记录目标样片 ID、CDN 状态/非零传输、视频宽度、帧差与播放时间差。签名地址和原始凭据不入文档 |
| 正式配置 | 默认 `data/config.json`，实际位置由 `DATA_DIR` 决定。节点位于 `outbounds`；节点 `group` 是正整数序号，`group_names` 把该序号的字符串键映射为 `youtube_new2` |
| 保存 | 只添加通过的候选或将经确认可复用的同配置节点纳入目标组。不改无关节点、已有路由、默认出口和服务状态；回读核对组名、条数、每条身份和无关项不变 |

优先读运行态 `GET /api/config`，保留 `_version`，在确认写入方式和副作用后用 `PUT /api/config` 保存；如果返回 409，重新读配置再合并，不能覆盖其他人的修改。仅写磁盘不等于运行态更新；不擅自重启现有实例。取消时不写入，不清空已有组。

## 5. 代码定位（2026-12-24）

| 环节 | 实现入口 |
| --- | --- |
| 1080 默认值、协议识别 | [main.py](../main.py#L163) `DEFAULT_CONFIG.proxy_listen`， [handle_proxy](../main.py#L3855) 分流 HTTP 与 SOCKS5 |
| 订阅与格式 | [hunt.py](../tools/hunt/hunt.py#L151) `extract_links`、[parse_candidate](../tools/hunt/hunt.py#L178)，调用 [singbox_support.parse_node_config](../singbox_support.py#L333) |
| 去重 | [hunt.py](../tools/hunt/hunt.py#L204) `endpoint_key`、`fingerprint`、`existing_endpoints`；[main.py](../main.py#L715) `node_content_fingerprint` 服务侧判断连接参数 |
| 独立实例 | [singbox_support.py](../singbox_support.py#L371) `build_config` 单节点 SOCKS5；[probe_worker.py](../tools/hunt/probe_worker.py#L51) `build_config` 仅作批量模式参考 |
| 分组与写入 | [main.py](../main.py#L314) `node_group` / `normalize_group_names`；[main.py](../main.py#L4137) `GET/PUT /api/config` 与版本检查；[save_config](../main.py#L692) 临时文件替换正式配置 |
| 旧接口限制 | [probe_worker.py](../tools/hunt/probe_worker.py#L116) 禁用 TLS 校验；[probe_us_worker.py](../tools/hunt/probe_us_worker.py) 为美国及 ChatGPT 专项；均不能替代本页判定 |

## 6. 异常、安全和交付检查

- 外部订阅属于不可信输入，只解析数据。仅使用发布者明确允许公众使用的节点；不扫网段、不复用凭据、不导入疑似泄露配置。不向免费节点提供账号、Cookie、个人内容、私有订阅或密钥，不装证书、不用 `-k` 绕过证书验证。
- 临时实例失败先查二进制路径、协议版本、配置语法、端口和 DNS；只停止本轮创建的进程。仅处理核对为自己在系统临时目录创建的精确文件；不清理项目、运行文件或既有配置。
- 旧 `hunt.py all/apply` 会改正式配置，且验收口径与本轮不同，不运行。旧 worker 的 `speed_kbps` 实际单位为 KiB/s，不用它作本轮入组条件。
- 回读确认网页与真实媒体 CDN 都按候选逐一通过，组名准确，其他配置未变。报告至少写明候选通过数、实测时间、检测范围和没有验证的事项。

## 7. 历史实测与决策

### 7.1 本轮严格验收（2026-12-24）

| 样本或对照 | 测试结果 | 解释 |
| --- | --- | --- |
| 主测试批，跨公开订阅去重 | 265 个端点；其中 TCP 接通 18 个；取得真实 YouTube 首页 HTTP 200 的候选 0 个；严格双项通过 0 个 | TCP 18/265 仅筛选可连接端点，不是网页或视频可用；不能补未测试节点 |
| 补充测试：ChromeGo | 6 个运行候选，网页/裸域/redirector 均 HTTP 000 | 没取得有效网页，不进入实际媒体阶段 |
| 补充测试：free-nodes 与 Radar | 各抽 12 个，2 个配置语法不兼容，22 个未获真实页面 200；curl 97/28/35、HTTP 000 | 配置错误 / 代理错误 / 超时 / TLS 错误分类记录；视频阶段未通过 |
| 已有 1080 正对照 | 正常跟随至 www.youtube.com，TLS 校验通过，HTTP 200；curl --compressed 流读取 8,444 字节，识别首页 HTML 标题及 YouTube 应用标志 | 仅证明网页检测流程在现有1080出口有效，不计新候选；另正常公开视频 watch 页 HTTP 200、完整接收约 1.36 MB HTML，但没有取得与 videoId 匹配的有效播放器数据及媒体直链，未执行成功的 Range 206 验证，不计视频通过 |

早期 95 条、补充 30 条与 265 端点批之间可能存在重复配置或端点，**不相加**，也不依据此前的裸域探测通过数推算严格双项通过率。早期 MahsaNet 曾有仅 301 的候选，新门槛复测没有有效 HTTPS 响应。按最新严格口径本轮入组 0 条，不凭不完整结果写配置。

以下是历史证据，不等同于本轮结果。

| 2026-12-21 保存的订阅快照 | 提取链接 | 解析通过 | 源内唯一配置 |
| --- | ---: | ---: | ---: |
| au1rxx-base64 | 664 | 648 | 387 |
| leidahub | 477 | 467 | 380 |
| matin-allsub | 1,823 | 1,815 | 1,775 |
| radikal-top100 | 100 | 100 | 88 |
| radikal-verified | 2,855 | 2,814 | 2,316 |
| roosterkid-raw | 150 | 150 | 150 |
| 合计 | 6,069 | 5,994 | 5,096 |

按当时的配置指纹离线复算，跨源合并后剩 **4,281 份唯一配置、3,837 个协议端点**，包含本机可能已有的节点。仅跨源重复就有 815 份。端点按协议、主机和端口计数，多个端点还可能共用一个出口 IP。这批快照没有配套的全量联网结论。

| 其他批次的历史实测 | 通过数 / 实测数 | 能说明什么 |
| --- | ---: | --- |
| 12 月 12 日，按来源规模分配样本 | 0 / 240 | 192 条来自同一源，样本很集中 |
| 同日，单测 Eternity | 5 / 199（2.5%） | 当时的 YouTube 探测通过率 |
| 同日，轮换来源 | 6 / 450（1.3%） | 与上一行可能重叠，不能相加 |
| 12 月 21 日，美国专项 | 19 / 598（3.2%） | 从 9,953 条候选中选测，满足当时的美国出口和 ChatGPT 匿名检查，两轮通过 |
| 12 月 22 日，五国各一条 | 0 / 5 | 配置全通过，出口查询全重置，视频未测 |

这些结果只代表当时的网络和旧检测标准。尤其不能把 3.2% 乘以 9,953 当成可用总数，也不能把 19 条写成能正常对话。**没有跑过目标功能，就填“未验证”。**

旧建议包括出口地区、跨时段复测和播放功能验收；这些适用于长期稳定或地区专项，不是本轮加入 `youtube_new2` 的要求。浏览器首页成功不能证明能播放、登录、对话或使用 API。

### 7.2 独立取源与复测（2026-12-24，Windows）

| 发布方与实际来源 | 方法与观察 | 是否入组 |
| --- | --- | --- |
| [V2CROSS 免费节点](https://www.v2cross.com/en/free-v2ray-nodes/) · [发布方备用订阅](https://sub.shadowsharing.com/static/sub_en) | 直连取得当前订阅；解析、排除已知端点及不安全 TLS 后，对 14 个候选分别以独立回环端口请求真实首页，0 个返回合格首页。上游日志可区分超时与 HTTP 500 等。 | 否；没到媒体验证 |
| [VPNBook 官方 Outline 服务器](https://www.vpnbook.com/freevpn/outline-vpn) | 官方列出波兰 2 台、加拿大 1 台。取源直连超时、1080 返回 502，改走另一个曾通过首页的隔离出口取回官方 HTTPS 200。随后逐台通过这三个候选验收，均未得到真实首页。 | 否；取源成功不等于候选成功 |
| [Au1rxx 原生订阅](https://au1rxx.github.io/free-vpn-subscriptions/)的两台既有候选 | 新一轮同出口复测，1 台未收到首页，另 1 台首页 200，但无声影片播放器返回 LOGIN_REQUIRED，未获得媒体响应或画面。 | 否；不绕过登录限制 |
| [航线指南（公开免费订阅）](https://spacejc.com/daily-airports/) · [通用订阅](https://spacejc.com/subscriptions/v2ray.txt) | HTTPS 200，两条分享配置；排除不兼容及重复后 1 个候选，未满足首页验收。 | 否 |
| [ClashFree 当日公开分享](https://clashfree.cc/) · [通用订阅](https://clashfree.cc/sub/v2ray.txt) | HTTPS 200 取得 60 条，过滤已知指纹 8 条、不合格 4 条，剩余 48 个分别建立独立代理；48 个均未完成有效 HTTPS 首页响应，多数日志为连接重置。 | 否 |
| [vpnclear 免费配置](https://vpnclear.com/free-vpn/) | 公开页面展示 27 条（26 Shadowsocks、1 VMess）。初次本机调查停在人机验证；本次在用户明确授权后使用隔离浏览器按正常页面流程：点击目标行，正常展示短广告，等待 Cloudflare 控件明确显示绿色 `Success!`，然后点击 `Continue to config`、读取可见分享链接（不点击广告、不注册、不购买、不绕过验证）。分两批领取 17 条（首批 6 Shadowsocks、1 VMess；第二批从剩余列表分散选择 10 个不同实际地址的 Shadowsocks），与可找回的历史和正式配置去重后均为净新增、原生配置检查及独立回环正常；在 Windows 两路并发逐个请求真实 YouTube HTTPS 首页，首批 7/7、第二批 10/10 的上游均超时，无有效首页。 | 否；17 条领取成功，0 条首页/媒体双通过 |
| [VPNHack Shadowsocks](https://vpnhack.com/shadowsocks) | 公开页面 HTTP 200，展示 5 个地区、7 天帐号有效期；不是无条件公开可导入密钥，未创建帐号或尝试申请。 | 否；仅调查来源 |
| [FreeSocks](https://freesocks.org/get) · [项目方说明](https://unredacted.org/blog/2024/06/freesocks-is-now-open-source/) | 非营利组织官方发放 Outline 访问密钥，需要验证和为个人分配访问权，不是公共静态节点清单；已确认申请页可达，未申请。 | 否；仅调查来源 |
| [海湾情报局当日公开订阅](https://haiwanai.com/free-node/) · [原始配置](https://raw.githubusercontent.com/haiwanai/free-nodes/main/sub.txt) | 当日列表 136 条。原始链接、jsDelivr、发布方镜像直连均失败；另走已知隔离出口成功获取官方仓库 HTTPS 200。对本地可找到的既有指纹去重 50 条、不合格 1 条，实际分别测试剩余 85 条，所有候选均未取得合格 HTTPS 首页。 | 否 |
| [筑波大学 VPN Gate 官方公益中继](https://www.vpngate.net/en/about_overview.aspx) · [公开 CSV](https://www.vpngate.net/api/iphone/) | 官方明示志愿节点公开使用。独立出口下载官方 HTTPS 200，但响应尾部超时；仅保留 13 条完整可解析 OpenVPN 记录（2 个不同网段），丢弃未收完整的记录。使用 [sing-box 用户态 endpoint](https://sing-box.sagernet.org/en/docs/configuration/endpoint/openvpn-client/) 的 `system:false`、临时 mixed 单出口，不安装驱动、不接管系统路由且不更改正式代理。两网段各试一台，首台 TCP 超时、另一台 TCP 0.22s 可建立；配置检查通过，等待 20 秒仍提示 endpoint not ready，未获得首页。 | 否；当前项目也不支持正式 endpoint 配置 |
| [LeilaoMi 国内探针小池](https://github.com/LeilaoMi/AutoMergePublicNodes-Optimized/blob/main/README.md) · [原始 JSON](https://raw.githubusercontent.com/LeilaoMi/AutoMergePublicNodes-Optimized/main/output/verified.json) · [jsDelivr](https://cdn.jsdelivr.net/gh/LeilaoMi/AutoMergePublicNodes-Optimized@main/output/verified.json) | 直连原始 URL 超时，备用镜像 HTTPS 200，取得 8 个节点；发布方报告 12-23 22:06 完成国内 TCP 探针及海外真测（该报告不等于真播放）。与 [Au1rxx 明示志愿者公开免费分享的原始订阅](https://github.com/Au1rxx/free-vpn-subscriptions) 的地区原生分片交叉比对实际地址/端口、协议、认证标识、TLS REALITY 公钥/short-id、SNI 及传输信息，仅接受完全吻合的公开来源；同时排除历史和正式配置重复。8 个中排除 2 个历史/正式配置重复、3 个来源未获精确交叉验证，剩余 3 个顺序真测，2 个无有效首页、1 个首页 HTTP 200 真实 HTML，却未在 45 秒内取得无声目标影片状态或实际 CDN 响应及播放推进。 | 否；首页通过 1 个，严格双项通过 0 个 |
| 既有 12 个真实首页候选复验 | 12 个首页均 HTTP 200；10 个无声影片播放器要求登录，剩余两个播放器状态 OK 但未观察到 CDN 实际媒体传输或解码帧连续推进。 | 否；网站可达不等于视频可播 |

**实测方法：** 临时 sing-box mixed 入站监听 127.0.0.1:0，由操作系统分配端口；从本轮进程自己的启动日志读回实际端口，仅保留指定候选出站，无直连或 1080 回退。测试媒体用全新无登录 Chrome 用户资料和同一回环 HTTP CONNECT；不同候选不能共用签名地址或媒体缓存。只保存分类/计数，测试结束关闭自己的临时进程。

## 8. 待解决问题与未来验收

| 事项 | 当前限制 | 下次验收标准 |
| --- | --- | --- |
| 长期可用性 | 免费节点可能隔天失效，单次筛选没有稳定性结论 | 有需求时记录晚高峰复测及两轮均通过数 |
| 视频播放 | 微量 Range 证明媒体可取；短时真实解码证明该时刻可启动播放。两者均不证明长时播放可靠 | 需要时另做合规的长时间稳定性试验，不能把两秒样本当作无码率限制、无卡顿的保证 |
| 脚本化网页/CDN 专检 | 旧 worker 允许直连回退且跳过 TLS | 如另行开发，断开候选时两域失败；正例两域走对应出站，通过后才生成入组清单 |
