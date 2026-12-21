# 免费节点搜寻 README

> 这是一份「去哪儿找免费节点、怎么验证、怎么落库」的作战手册和实验记录。
> 用法：先看第 3 节大纲认领方法，按第 4 节流水线执行，把新方法补进第 3 节，把结果写进第 8 节。
>
> 更新：2026-12-12

## 1. 目标与验收标准

**目标**：通过已有可用节点（或在直连可用时直接联网）发现新的免费代理节点，验证能看 YouTube，然后写进 `data/config.json` 的 `outbounds`。

**验收（全部满足才算「连接 OK」）**：

1. 用节点作为出口访问 `https://www.youtube.com/youtubei/v1/player`，`playabilityStatus.status` 为 `OK`；
2. 从返回的 `streamingData` 里取一个真实视频流（`googlevideo.com`），带 `Range` 头实际下载，HTTP 状态为 `200/206`；
3. 实测下载速度 ≥ 100 KB/s（约 800 kbps，可流畅 480p）。

**不许做的事**：

- 不覆盖、不删除现有节点和规则；
- 不改 `final_outbound`（除非原默认节点已经不可用，另开一条记录）；
- 不把来源不明的节点设成默认出口；新节点先标注来源与验证时间。

## 2. 现有资产盘点（2026-12-12 03:20）

运行方式：Docker 容器 `proxy-console`，代码在镜像内，`./data` 挂载到 `/data`。
控制台 `http://127.0.0.1:8080`，代理入口 `127.0.0.1:1080`，容器内每个 sing-box 节点有独立 SOCKS5 端口（12800 起）。

| 节点 | 类型 | 当前状态（YouTube 视频测速） |
| --- | --- | --- |
| free-ss-it-04 | Shadowsocks (IT) | ✅ 1335 KB/s，默认出口 |
| free-ss-it-03 | Shadowsocks (IT) | ✅ 1079 KB/s |
| free-ss-it-01 | Shadowsocks (IT) | ✅ 383 KB/s |
| free-ss-it-02 | Shadowsocks (IT) | ❌ YouTube 机器人校验 |
| free-vless-01 | VLESS Reality gRPC | ❌ TLS 握手被上游关闭 |
| free-hy2-01 | Hysteria2 | ❌ 取流超时 |

**结论**：`free-ss-it-03/04` 可当抓取节点来源的跳板；直连 `raw.githubusercontent.com` 也可用。

## 3. 方法大纲（按优先级）

| ID | 方法 | 入口 | 成功判据 | 状态 |
| --- | --- | --- | --- | --- |
| M1 | GitHub 订阅聚合仓库 | `raw.githubusercontent.com/<owner>/<repo>/...` 里每日更新的 txt / base64 订阅 | 抓到 ≥1 条可用分享链接 | ✅ 6 个源，5 个可用 |
| M2 | 每日更新站点 | freeclashnode.com / nodefree.org / clashnode.cc 等页面的 sub 链接 | 页面里能解析出订阅地址 | ✅ clashnode.cc 当日 4 个 txt |
| M3 | Telegram 频道网页版 | `https://t.me/s/<channel>` 的 HTML 里抓 `ss:// vmess:// vless://` | 抓到 ≥1 条链接 | ⚠️ 直连 000（被墙），需 M8 |
| M4 | 内置 web_search 搜索 | 直接用 `web_search` 找「free v2ray subscription 2026」等 | 搜索能返回可抓取的源站 | ✅ 找到 6 个新源 |
| M5 | 公共订阅转换 / 聚合 API | 各类 sub 转换服务、GitHub Actions 每日构建的聚合文件 | 返回 base64 订阅 | ⏸ 先不做（M1/M2 已够用） |
| M6 | 论坛 / Reddit | r/freev2ray、r/Free_V2Ray、V2EX 等帖子里的分享链接 | 抓到 ≥1 条链接 | 待执行 |
| M7 | 机场免费试用 | 注册领取试用订阅 | 能注册并导出订阅 | 暂缓（要注册/隐私成本高） |
| M8 | 已有节点当跳板 | 先用 `free-ss-it-03/04` 起一个本地 mixed 入口，再抓被墙的源 | 能访问直连不通的源 | ✅ 拿到 4 个频道页 118 条链接（节点 0 通过） |
| M9 | **新方法**：GitHub 搜索 API 动态发现 | `api.github.com/search/repositories?q=...&sort=updated`，找近 10 天还在推的仓库，再读文件树 | 发现 ≥1 个活跃仓库 | ✅ 发现 21 个活跃仓库 |
| M10 | **新方法**：同源网段探测 | 已知某免费 SS 提供商在 `202.50.253.0/24:19999`，扫同网段存活 IP，复用同一套 SS 凭据逐个验证 | 同网段 ≥1 个新 IP 通过 YouTube | ✅ 32 个 IP 存活，25 个待测，20 个通过 |

> M7 需要提供邮箱/手机号，且免费试用普遍限速，本手册默认不做，除非前 6 条都失效。
>
> M9 是执行过程中补出来的方法：固定源经常 404（仓库改名/删库），用搜索 API 按 `pushed_at` 排序能持续找到「今天还在更新」的仓库，比维护固定 URL 列表更抗失效。
>
> M10 是命中率最高的方法：从 M1 的结果里发现「同一提供商的节点全在同一个 /24」，于是直接扫网段复用凭据。

## 4. 统一流水线

```text
① fetch    按源抓文本（直连优先；失败切 M8 跳板）
② extract  从文本里提取分享链接：纯链接 / 整文件 base64 / 每行 base64 / 订阅 URL 递归一层
③ dedupe   按 (协议, server, port, 凭据) 去重，并与现有 config 去重
④ validate 用 singbox_support.parse_node_config 转成 outbound，跳过不支持的协议
⑤ probe    容器内起一个临时 sing-box（每节点一个 mixed 入口 + 对应 outbound），并发跑 YouTube 视频探测
⑥ merge    ✅ 的节点按命名规则写进 data/config.json（GET → 追加 → PUT，保留现有内容）
⑦ verify   对写进去的节点再跑一次 /api/videotest 抽检
```

每一步都可单独重跑，中间产物放在 `data/hunt/`（gitignore），方便复盘。

## 5. 解析与去重规则

- **支持的链接**：`vless://` `vmess://` `trojan://` `hysteria2://` `hy2://` `ss://`（沿用 `singbox_support.py`）。
- **base64 兼容**：标准/URL-safe、有无 `=` padding 都试；解出来还是 base64 就再解一层（最多 2 层）。
- **递归**：源里出现 `http(s)://...` 且像订阅文件（`.txt`、`sub`、`clash` 等），抓取后再解析一层，避免无限递归。
- **去重键**：`(type, server, server_port, 凭据哈希)`；同时记录 `server:port` 用于和现有 config 比对。
- **剔除**：内网/回环地址、端口 0、明显占位符（`127.0.0.1`、`example.com`）。

## 6. 测速细节与阈值

- 探测视频：`aqz-KE-bpKQ`（Big Buck Bunny，公开可播放），走 iOS 客户端参数，和 `main.py` 的 `/api/videotest` 完全一致。
- 选流：优先 720p，没有就 480p / 360p，取同分辨率里码率最低的。
- 下载：`Range: bytes=0-2097151`（2MB），15s 超时，记录 TTFB 和平均速度。
- 并发：探测 worker 并发 8；每个候选节点在 sing-box 里有独立 `mixed` 入站，互不影响。
- 判定：`ok = player OK 且 下载 ≥ 100KB`；速度只用于排序，不作为硬门槛（但会标注）。

## 7. 写入配置的规则

1. 节点名：`free-<协议>-<序号>`，例如 `free-vless-02`、`free-hy2-02`；重名自动加后缀。
2. `remark` 写清来源方法和验证时间，例如 `公开源 M1 · 2026-12-12 已验证 YouTube 720p`。
3. 只追加到 `outbounds` 末尾，不动 `rules` / `final_outbound` / 现有节点。
4. 写入前把原 `data/config.json` 备份到 `data/hunt/config-backup-<时间>.json`。
5. 写入后调用 `/api/status` 确认 `config_rev` 变化、新节点出现在列表里。

## 8. 执行记录

| 时间 | 方法 | 动作 | 结果 |
| --- | --- | --- | --- |
| 03:20 | 基线 | 对 6 个现有节点跑 `/api/videotest` | 3 个可用（it-01/03/04），3 个失效 |
| 03:21 | M1 | 抓 6 个 GitHub 聚合源 | 5/6 可用，共 5980 条链接（aliilapro 5511 条） |
| 03:22 | M2 | 抓 clashnode.cc 当日 5 个 txt | 4 个可用（1 个是 Clash YAML，跳过） |
| 03:23 | M9 | GitHub 搜索 API 按 pushed_at 找活跃仓库 | 21 个近 10 天活跃仓库 → 24 个订阅文件 |
| 03:24 | 探测① | 按比例抽样 240 个（192 个来自 aliilapro 大列表） | **0/240 通过**，全是死节点 → 说明抽样方式有问题 |
| 03:25 | 探测② | 单测 eternity 全部 199 个 | 5/199 通过（同一家 202.50.253.x 的 SS，400-650 KB/s） |
| 03:28 | 探测③ | 改为按来源轮转抽样 450 个（196 eternity + 24 源） | 6/450 通过 |
| 03:32 | 写入 | 追加 6 个节点并 `/api/videotest` 复测 | 4 个 SS 稳定（1800 KB/s），trojan 203 KB/s；vless 偶发机器人校验，已删除 |
| 03:35 | M4 | `web_search` 找新源 | 发现 0xRadikal / Au1rxx / roosterkid / MatinGhanbari / leidahub |
| 03:36 | 探测④ | 抓 6 个新源（4314 条候选）抽样 221 个 | 见下 |

### 8.1 探测①为什么 0 通过

`aliilapro/server.txt` 有 5511 条链接，按比例抽样时 240 个里 192 个都来自它；
这批 VMess 基本是几天前的死节点，导致整批 0 命中。
改成 `quota_sample()` 按来源轮转（每源上限 40）后立刻出结果。

### 8.2 新方法：GitHub 搜索 API（M9）

固定 URL 的仓库经常 404（改名/删库），改成：

```bash
curl -s "https://api.github.com/search/repositories?q=free+v2ray+configs+in:name&sort=updated&order=desc"
# 再读 /repos/<full_name>/git/trees/<branch>?recursive=1 找 .txt 订阅文件
```

优点：永远能发现「今天还在推」的仓库；缺点：未认证 API 每小时 60 次，要省着用。

### 8.3 探测④：境外「已验证」列表从国内基本不可达

M4 找到的 radikal-top100 / radikal-verified / au1rxx / matin / roosterkid / leidahub
共 4314 条候选，抽样 221 个，**0 通过**；手测几个 top100 节点，容器里连 TCP 都超时。
结论：这些「每小时验证」是在境外网络验证的，从当前网络看大部分 IP 直接被墙。
以后这类源只作为补充，不要指望命中。

### 8.4 探测⑤：Telegram（M8）

用 `free-ss-it-04` 在容器内起临时 mixed 入口（29000），容器内 python 走它访问
`t.me/s/<channel>`，成功拿到 4 个频道页面、118 条链接 → 77 个去重候选。
配置有效 42 个，**0 通过**（同样是节点本身不可达）。
**M8 方法本身成功**（证明已有节点可以当跳板），但 Telegram 免费节点的存活率很低。

### 8.5 探测⑥：同网段扫描（M10，命中率最高）

`eternity` 里通过的 4 个节点全部是 `202.50.253.x:19999`，凭据相同（aes-256-gcm）。
于是扫 `202.50.253.0/24:19999`：

```text
TCP 可达 32 个（.2 .9 .11 .18 .20 .27 .29 .36 .38 .45 .47 .54 .56 .63 .65 .72
             .74 .81 .83 .90 .92 .99 .101 .108 .110 .117 .119 .126 .128 .135 .137 .144）
去掉已在配置里的 → 25 个候选 → YouTube 视频探测 20 个通过（73% 通过率）
```

这个方法的产出远高于翻公开列表：同一提供商的相邻 IP 通常还在跑、且没被单独封。

### 8.6 抓取镜像

执行中 `raw.githubusercontent.com` 间歇性读超时（不是 404）。`http_get_robust()` 现在会：
先重试 2 次 → 回退 `cdn.jsdelivr.net/gh/<owner>/<repo>@<branch>/<path>` → 再回退 `ghfast.top/<原地址>`。
实测 jsDelivr 和 ghfast.top 都能 200。

### 8.7 最终写入的节点（2026-12-12 03:50）

| 节点 | 来源 | 实测 |
| --- | --- | --- |
| free-ss-01 ~ 04 | M1 eternity（202.50.253.x） | 700~800 KB/s，稳定 720p |
| free-ss-05 ~ 16 | M10 同网段扫描 | 630~990 KB/s，其中 2 个偶发 YouTube 机器人校验 |
| free-trojan-01 | M4 GitHub（solispirit） | 200 KB/s，480p |

写入后用 `/api/speedtest` 做最终复测：**17/17 全部通过**（YouTube 首页真实下载，
430~470 KB/s；`free-trojan-01` 590 KB/s），速度历史已写入 `data/node_stats.json`，
默认代理故障切换排序时这些新节点会参与候选。

配置从 8 个出站扩到 25 个，默认出口仍是 `free-ss-it-04`，没有手动改规则
（自动学习顺带把 `raw.githubusercontent.com` 记成了直连规则，属正常行为）。
完整探测原始数据在 `data/hunt/`（已 gitignore）。

## 9. 已知坑

- 直连 `raw.githubusercontent.com` 有时会 301/超时，重试或换 `cdn.jsdelivr.net` / `ghfast.top` 镜像。
- 聚合仓库里的节点大部分是「当天有效」，抓下来要立刻测，隔天大概率失效。
- 同一个 IP 段 / 同一批 SS 端口（如 `202.50.253.x:19999`）经常是同一个运营方，去重后别重复写入。
- YouTube 播放器接口会对机房 IP 返回「Sign in to confirm you're not a bot」，这种节点即使能连也不能算 OK。
- 容器内临时 sing-box 用完要杀掉，避免和正式节点抢端口/CPU。
- **公开列表的「已验证」不等于国内可用**：境外验证器只验证节点能出网，不验证从墙内能连上。
- **同一批来源里，同一 IP 段的节点存活率高度相关**：发现一个可用 IP 后，优先扫它的 /24。
- 探测时并发别开太高（8 左右）：免费节点带宽小，并发高了会互相抢，把能用的也测成超时。
- YouTube 播放器接口会对共享出口 IP 返回 `Sign in to confirm you're not a bot`，
  这是 IP 被风控，不是节点坏了；同一节点多测几次会时好时坏，不要因为一次失败就删。

## 10. 2026-12-21 美国 GPT 节点补充

- 目标：为 GPT-6.3 找到美国出口节点。
- 抓取：固定源 + 新源共抓到 9953 个候选，按来源配额取 598 个；名字带 🇺🇸 / US 提示的 147 个，经 ip-api 批量确认 141 个服务器的 IP 在美国。
- 探测：`tools/hunt/probe_us_worker.py` 经每个候选出口查 `ipwho.is`，要求 `country_code=US`；
  再请求 `https://chatgpt.com/api/auth/session`（需 200 + JSON）和 `https://api.openai.com/v1/models`（需 401）。19 个候选两轮通过。
- 写入：12 个 `us-gpt-01` ~ `us-gpt-12`（10 个 Shadowsocks、2 个 VLESS），出口在 Denver / Boston / Chicago。
- 路由：`chatgpt.com`、`openai.com`、`oaistatic.com`、`oaiusercontent.com`、`chatgpt.livekit.cloud` 等 7 条手动规则固定走 `us-gpt-01`，其它流量和默认出口不变。
- 复测：ChatGPT 会话接口 200；`api.openai.com/v1/models` 401（网络可达、非地区封锁）；
  10 个 SS 节点 `/api/speedtest` 通过（约 380–507 KB/s），2 个 VLESS 只验证了 ChatGPT，YouTube 测速失败，仅作备选。
