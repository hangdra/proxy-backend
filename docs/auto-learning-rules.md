# 自动学习规则实现说明：直连规则和代理规则是怎么学出来的

## 当前自动转换策略

以下策略取代下方旧版记录中的降级、复测、计数与试用规则。主入口为 `record_direct_rule_failure`、`_review_result` 和 `review_worker`。

| 等级 | 最低历史成功次数 | 最低成功率 | 连续故障复测阈值 |
| --- | ---: | ---: | ---: |
| L0 | 0 | 0% | 2 |
| L1 | 10 | 90% | 3 |
| L2 | 100 | 95% | 5 |
| L3 | 1000 | 98% | 8 |
| L4 | 10000 | 99% | 12 |

取满足条件的最高级。最近 100 个样本不足 20 个时使用历史成功率。首次故障锁定当时等级，直连成功后重新评级。历史计数随规则保留，升级时没有连续故障记录就从 0 开始。成功表示建立连接，不保证业务请求成功。

- 5 秒内同类并发失败合并为一次故障，原始请求仍计入历史失败。达到等级阈值、最近 20 个样本失败至少 5 次、同一轮突发 5 次、连续 2 次 HTTPS 复核失败或 3 次浏览器独立反馈时启动复测。本机断网时暂停计算。429 和 5xx 不作为降级依据。
- 每轮直连最多 3 次，代理最多 2 次。若前两次直连均失败或只收到 403/404，代理仍在检测，保留第三次直连到代理两次成功后立即执行。最后一次恢复正常时保留原出口。详见[对照复测](adaptive-routing.md#4-复测怎样决定出口)。直连均失败或持续返回 403/404，且代理两次均返回低于 400 的状态码，才考虑转代理。L3/L4 先临时代理，至少 30 秒后再次确认。响应不稳定、双方不可用或限流时保留原出口。
- 自动降级后，对近 3 天有流量的规则依次间隔 10 分钟、30 分钟、2 小时、6 小时复测，然后归入每日巡检。24 小时内第 3 次及以后的切换若落在代理侧，首次恢复等待 6 小时。手动检测可提前复测。
- 恢复直连后观察 50 个有效样本。失败最多 2 次通过，3～4 次延长到 100 个样本。连续失败 3 次或累计失败 5 次先复测，确认代理更可用才回滚。累计失败达 5 次但直连复测通过时重新观察。
- 检测只验证规则域名的 HTTPS 根路径。仅页面内容不同不能自动将正常直连改成代理。手动修正、停用、绕过和非域名规则不参与后台对照复测。

## 旧版实现记录


> 代码依据：`main.py`（核对时的当前工作区版本，包含未提交的 403/404 对照、浏览器失败计数改动）。
> 回归测试：`tests/test_auto_learn.py`、`tests/test_rule_share.py`、`tests/test_periodic_auto_check.py`。
> 本文只描述后端实现和它对浏览器扩展的接口约定；扩展本身的代码不在本仓库。
> 行号是本次核对时的行号，后续代码变动后请以函数名为准。
> 核对时间：2026-12-19。

## 0. 先记住结论

- **新增直连规则**：请求没有命中绕过列表、也没有命中任何启用规则（走「兜底直连」），`auto_learn` 开启，并且**直连成功**。443 端口还要额外通过一次带 SNI、校验证书、真正收发 HTTPS 请求的验证。成功后新增一条 `auto: true`、`kind: "direct"`、`outbound: "DIRECT"` 的规则。
- **新增代理规则**：同一条兜底路径上**直连失败**（TCP 连不上，或者 443 端口的 HTTPS 验证失败），确认本机还有网，改用「默认代理出口」连接成功后，新增一条 `auto: true`、`kind: "proxy"`、`outbound: "PROXY"` 的规则。
- **只有兜底分支会新增规则**。命中已有自动直连规则时，只会使用前复核、统计成功/失败、必要时**降级成代理规则**，不会另加一条新规则。
- **改判渠道**：浏览器通过共享规则接口上报「直连失败」（累计失败，达到阈值就把自动直连规则降级为代理）；服务启动后的一次自动自检（恢复曾被降级但直连可用的规则）；每 24 小时对最近 3 天有流量的自动代理规则做巡检；控制台手动点「自动检测」（按完整 HTTPS 探测结果双向切换）。**任何自动把代理规则改成直连的操作都会开启 `direct_trial`：观察修改后前 50 次消费者调用，任意一次失败立即回滚并写通知**（第 8.5–8.7 节）。
- 学到的代理规则 `outbound` 固定写 `PROXY`，**始终跟随当前默认代理出口**；学到的直连规则固定写 `DIRECT`。不是把当时的节点名写死进规则。

## 1. 匹配顺序、保留出口和规则字段

### 1.1 匹配顺序 (`select_outbound`，`main.py:1073`)

1. **绕过代理**：`match_bypass(host)` 命中 → 直接返回一个 direct 节点，`meta.reason = "bypass"`。这类流量**始终直连，不参与自动学习、不会因为失败改走代理**。
2. **分流规则**：按 `C["rules"]` 的顺序，命中第一条 `enabled`（缺省视为启用）的规则，用它的 `outbound`。`meta.reason = "rule"`。
3. **兜底直连**：以上都没命中 → 返回 direct 节点，`meta.reason = "fallback"`。**只有这一种情况会新增自动规则。**

匹配类型 (`rule_match`)：`domain` 精确、`domain-suffix` 后缀（含子域）、`domain-keyword` 包含、`ip-cidr` CIDR、`final` 全部。
`normalize_host` 会去掉末尾点、IPv6 方括号并转小写，规则值也按同样的方式比较。

### 1.2 两个保留出口

| outbound | `resolve_rule_outbound` 的结果 |
| --- | --- |
| `PROXY` | `default_proxy_outbound()`；没有代理默认出口（`final_outbound` 指向 direct 或不存在）时退到 `find_direct_outbound()` |
| `DIRECT` | `find_direct_outbound()`（配置里第一个 direct 节点，没有就用内置 direct） |
| 具体节点名 | 固定使用该节点，不跟随默认出口 |

`default_proxy_outbound()` (`main.py:1044`) 取的永远是 `C["final_outbound"]`。自动学到的代理规则写 `PROXY`，所以之后更换默认代理、默认代理故障切换（`final_outbound` 被改写）都会自动跟着走。

> 注意：如果 `final_outbound` 是 direct，`PROXY` 会解析成 direct；规则文件里 `kind` 仍是 `proxy`，但共享接口会因为它实际解析到 direct 而跳过它（见 `build_rule_share_payload`，`main.py:1117-1120`）。

### 1.3 自动规则的数据结构

`build_learned_rule(host, ...)` (`main.py:1148`) 生成：

```json
{
  "id": "auto-xxxxxxxx",
  "type": "domain-suffix",
  "value": "example.com",
  "outbound": "DIRECT",
  "enabled": true,
  "auto": true,
  "kind": "direct",
  "fail_count": 0,
  "success_count": 0,
  "created_at": 1766100000.0,
  "remark": "自动学习：直连成功，记录为直连分流"
}
```

- `type`：`host` 能解析成 IP（IPv4 / IPv6）时是 `ip-cidr`，值是 `IP/32` 或 `IP/128`；其它情况一律是 `domain-suffix`，值是规范化后的主机名。
- `id`：`"auto-" + secrets.token_hex(4)`（8 位十六进制）。
- `outbound`：直连恒为 `DIRECT`，代理恒为 `PROXY`。`build_learned_rule` 的 `outbound` 参数会写进规则，但 `learn_route` 调它时固定传的是 `DIRECT_ALIAS` / `PROXY_ALIAS`；`_proxy_fallback` 传给 `learn_route` 的节点名只出现在日志里。
- `kind`：`"direct"` 或 `"proxy"`，是自动规则分栏、检测和校验逻辑的主要依据；缺省按 `"proxy"` 处理。
- 自动规则随后还会出现这些字段（不是创建时就有）：

| 字段 | 含义 / 写入方 |
| --- | --- |
| `fail_count` | 失败计数。连接失败、TLS 探测失败、浏览器上报都会加；**成功不会清零**（见第 6、7 节） |
| `success_count` | 命中自动直连规则并成功使用后的次数；`record_direct_rule_success` 只打脏标记，`success_counter_flusher` 每 20 秒合并落盘一次 |
| `last_success_at` | 最近一次成功使用的时间（`time.time()`） |
| `last_fail_at` / `last_fail_kind` | 最近一次失败的时间和种类：`connect` / `tls` / `client` |
| `demoted_at` | 被降级为代理规则的时间；自检/检测恢复为直连时会删除它 |
| `self_check_at` | 自检或自动检测把它切到直连时写入的时间 |
| `last_check_at` / `last_check_result` / `last_check_from` | 手动「自动检测」的记录：`ok`、`invalid`、`direct_to_proxy`、`proxy_to_direct`；`last_check_from` 是切换前的 kind |
| `manual` / `manual_at` | 控制台编辑自动规则并**改变出口**时前端写 `manual: true`；之后的自动检测、浏览器上报会跳过它（见第 10 节） |
| `upgraded_at` | 「升级为手动分流规则」时前端写入；同时 `auto` 改为 `false`，彻底退出自动流程 |
| `remark` | 初始备注和改判原因，见第 12 节 |

### 1.4 `auto_learn` 开关

`auto_learn`（默认 `true`）只卡住 `open_tunnel` 的**兜底分支**和 `_proxy_fallback` 取代理的逻辑：

- `auto_learn = false` 时，兜底分支整个跳过：**直连成功也不学直连规则**，直连失败也不改走默认代理、不学代理规则。
- 已有的自动规则仍然会被使用、复核、计成功/失败；浏览器上报、启动自检、24 小时巡检、手动「自动检测」仍然照常执行。
- `_proxy_fallback` 里也会再检查一次 `auto_learn`；所以 `auto_learn = false` 时，自动直连规则使用失败后即使被降级，本次请求也不会再改走代理（返回「未配置默认代理出口」）。
- `follow_default_proxy` 与本流程无关：自动学到的代理规则永远写 `PROXY`，不取决于这个开关。

## 2. 「本机还有没有网」的门槛

所有「直连失败是不是站点的问题」的判断，都先经过 `direct_internet_ok()`（`main.py:1458`）：

1. `_probe_direct_connectivity` 绕开代理，直连 TCP `www.baidu.com`：先试 443，再试 80，单次超时 2.5 秒；任一个 TCP 能连上就算本机有网。
2. 结果放在内存 `DIRECT_CONNECTIVITY` 里缓存：默认 5 秒；学习路径里多以 `max_age=1.0` 调用；手动检测、启动自检和 24 小时巡检用 `force=True`。
3. `DIRECT_CONNECTIVITY_LOCK` 串行化探测，并且**最多每秒真正探测一次**（`CONNECTIVITY_MIN_PROBE_INTERVAL = 1.0`，即使 `force=True` 也先看这个间隔）。
4. 状态从有网变断网/恢复时会写 `network_down` / `network_up` 通知（按 `dedupe_key` 去重）。
5. `proxy_traffic_should_drop()`：只要记录为「已检查且断网」，就重新复核（最多 1 秒缓存），仍断网则丢弃代理流量，不连接代理节点。

后面凡说「在线」就是这个判断为真；凡说「断网」就是为假：这时**不新增规则、不给直连规则累加失败计数、不降级，并直接丢弃请求**。

## 3. 全流程决策树 (`open_tunnel`，`main.py:2543`)

```text
open_tunnel(host, port)
  target = normalize_host(host)
  (ob, meta) = select_outbound(target)

  ├─ meta.reason == "bypass"
  │    直接连。失败也不走代理、不学习。
  │
  ├─ meta.reason == "rule"
  │    ├─ 普通规则（手动直连/手动代理/自动代理）
  │    │    按规则出口连接；本分支不会新增或改判「直连 ↔ 代理」
  │    │    （默认代理规则连接失败时可能触发默认出口的自动故障切换）
  │    └─ 自动直连规则（auto && kind == "direct" && 解析出的出口是 direct）
  │         直接连
  │           ├─ TCP 失败且在线 → record_direct_rule_failure(connect) → _proxy_fallback
  │           ├─ 443 且超过 5 分钟未复核 → _direct_tls_ok
  │           │     失败且在线 → record_direct_rule_failure(tls) → _proxy_fallback
  │           └─ 成功 → record_direct_rule_success
  │
  └─ meta.reason == "fallback"（未命中任何规则、不在绕过列表）
        ├─ auto_learn == false → 只直连，失败直接返回错误，不学
        └─ auto_learn == true
             直接连
               ├─ TCP 失败且在线 → _proxy_fallback(learn_proxy=True)
               ├─ 443 的 _direct_tls_ok 失败且在线 → _proxy_fallback(learn_proxy=True)
               └─ 成功 → learn_route(kind="direct") → 新增直连规则
                         学到的规则立即标记「已复核」，300 秒内不再探测
                         （这一步不看端口，80 端口学来的直连规则也会被标记，见第 6 节）

  _proxy_fallback(...)：
    本机断网 → 丢弃
    没有默认代理（或 auto_learn 关）→ 报错
    默认代理超流量上限 → 通知，可能安排故障切换，报错
    连接默认代理失败 → 在线检查，安排故障切换，报错，不学习
    连接成功 → learn_proxy 为 true 且在线时 learn_route(kind="proxy") → 新增代理规则
```

## 4. 直连规则怎么学出来 (`meta.reason == "fallback"` 分支)

### 4.1 前提

1. 没命中绕过列表；`select_outbound` 返回 `reason == "fallback"`（没有任何启用的规则命中）。
2. `auto_learn` 开启。
3. TCP 连接 direct 节点成功。

`_connect(ob, host, port)` 就是 `asyncio.wait_for(establish(...), 15)`；对 direct 节点是 `asyncio.open_connection(host, port)`。

### 4.2 443 端口要额外过 HTTPS 验证：`_direct_tls_ok`

`_direct_tls_ok(ob, target)`（`main.py:1323`）只用一次完整的 HTTPS GET 来判断直连是否真的可用，做三件事：

1. `_https_fetch_signature`：
   - 通过同一个 direct 出站，以 TLS + SNI 连接 `target:443`，`ssl.create_default_context()`，**校验 hostname 和证书**（`verify=True`）；
   - 发送 `GET / HTTP/1.1`，`Host: <target>`，`User-Agent: ...ProxyConsole-Detect/1.0`，`Accept: */*`，`Connection: close`；
   - 只读响应头（`read_headers(limit=65536)`，同时带回同批已读到的 body），**不跟随跳转、不请求原始路径**；任何异常都返回 `None`；
   - 解析出签名：`status`、`location`、`content_type`、`body_len`。
     - `location` 会归一化成 `scheme://host/path`（相对地址用 `https://<host>/` 补全，**丢掉查询串**）；
     - `content_type` 取小写、去掉 `;` 后的参数；
     - `body_len` 只是这次读到的 body 字节数（上限 65536，不是整页大小）。
2. `_probe_response_usable(sig)`：签名存在且 `status < 500` 就算「可用」（1xx–4xx 都算，5xx/超时/格式错误不算）。
3. 若状态码不是 403 / 404：直接算直连可用。
   **若是 403 / 404**（`DIRECT_PROBE_REJECT_STATUSES`，`main.py:1287`，可能是运营商/网关拦截页）：
   - 没有默认代理 → 返回不可用（`False`）；
   - 用默认代理出口再请求一次同一个 `host:443` 的 `/` 并取签名；
   - 代理这次也不可用（None 或 ≥500）→ 无法证明直连被拦截，**仍算直连可用**；
   - 代理可用 → 用 `_response_signature_matches(sig, proxy_sig)` 对照：**状态码、location、content_type 必须相同**，再加一条 body 长度启发式：两边中大的 ≥4096 且小的 < 大的 25% 就判为不一致。一致 → 直连可用；不一致 → 直连不可用。

`_response_signature_matches`（`main.py:1262`）在别处还会用 `check_body=False`（不比较 body），只有和代理对照时默认比较 body。

> 这里的 403/404 对照是**初次学习/使用前复核**的策略。其它状态码（例如 302 到地区门户页、200 的拦截小页）在 `_direct_tls_ok` 里只按 `status < 500` 算可用，不做内容对照。**只有手动「自动检测」、启动自检和 24 小时巡检共用的 `classify_auto_rule_host` 才会对所有状态码做完整签名对照**（见第 9 节）。

### 4.3 非 443 端口

不验证 TLS，也不发 HTTP 请求：**TCP 连上就算直连成功**，直接进入学习。只有 443 端口走 `_direct_tls_ok`。

### 4.4 验证通过后：`learn_route(..., "direct")`

`learn_route` (`main.py:1180`) 的完整步骤：

1. `host` 规范化；为空或命中绕过列表 → 返回 `False`。
2. `kind == "direct"` 且 `client_reports_direct_failure(host)` 为真（浏览器报告过该域名或它的**父域名**直连失败，有效期 900 秒）→ 把这次学习**改成代理**：`kind = "proxy"`、`outbound = PROXY_ALIAS`。日志会写「浏览器已报告直连失败，已添加代理规则」。
3. 进入全局 `LEARN_LOCK`（所有新增、降级、自检、检测、浏览器上报都共用这把锁）。
4. 重复检查：`C["rules"]` 里**任何一条启用规则** `rule_match(r, host)` 为真 → 不新增（返回 `False`）。不只看同 value 的规则，包括手动规则和其它类型的规则；**停用规则不算**。所以一条 `domain-suffix: com` 的启用规则能挡住所有 `.com` 的学习。
5. 数量上限：`auto_rule_count(kind) >= 500` 就跳过。`auto_rule_count` 只统计 `auto == true`、对应 `kind` 的规则，**包含停用的自动规则**。代理、直连各自最多 500 条。
6. `build_learned_rule(...)`，追加到 `C["rules"]` 末尾（因此新规则排在现有规则之后），`bump_config_rev()`，`save_config(C)`。写入失败只打日志，内存里的规则仍然生效。
7. 返回新规则。

### 4.5 新直连规则立即标记「已复核」

新增成功后，`open_tunnel` 会：

```python
learned = await learn_route(target, (find_direct_outbound() or {}).get("name") or DIRECT_ALIAS, "direct")
if learned and is_auto_direct_rule(learned):
    mark_auto_direct_verified(learned)
```

这个标记**不看端口**：80 端口（只过了 TCP）新学到的直连规则也会被标记为已验证；300 秒内命中 443 使用它不会重新做 TLS 探测，300 秒后才会。

### 4.6 直连验证失败之后

- 443 的 `_direct_tls_ok` 返回 `False`：关闭已建立的连接，调用 `direct_internet_ok(max_age=1.0)`；若在线 → `_proxy_fallback(learn_proxy=True)`；若断网 → 丢弃，不计数、不学习。
- TCP 连接失败：先 `direct_internet_ok(max_age=1.0)`；在线 → `_proxy_fallback(learn_proxy=True)`；断网 → 丢弃，不学习。
- 之后的代理学习见第 5 节。

## 5. 代理规则怎么学出来

### 5.1 触发路径

只有两处从兜底分支调用 `_proxy_fallback(..., learn_proxy=True)`：

1. direct 的 TCP 连接抛异常，且 `direct_internet_ok` 判定在线；
2. 端口是 443，direct 的 TCP 已通但 `_direct_tls_ok` 为假，且在线。

自动直连规则使用失败后的 `_proxy_fallback` 调用是 `learn_proxy=False`，**不会**新增代理规则（规则已经在，只需降级）。

### 5.2 `_proxy_fallback` (`main.py:2312`) 的检查顺序

1. `proxy_traffic_should_drop()`：记录为断网且复核仍断网 → 丢弃，错误信息带「本机断网，已丢弃代理流量」。
2. `proxy = default_proxy_outbound() if C.get("auto_learn", True) else None`：没配置默认代理出口（或 `auto_learn` 关）→ 返回「未配置默认代理出口」。
3. `quota_exceeded_for(proxy)`：默认代理超过流量上限 → 发通知；`auto_failover` 开时调 `schedule_default_proxy_failover`（后台找新默认）；返回错误。不连接、不学习。
4. `_connect(proxy, target, port)`：
   - 失败：先 `direct_internet_ok(max_age=1.0)`，断网 → 丢弃；在线 → `schedule_default_proxy_failover(proxy, ...)`，返回错误。不学习。
   - 成功：继续。
5. `learn_proxy` 为真且 `direct_internet_ok(max_age=1.0)` 为真 → `learn_route(target, proxy["name"], "proxy")`。
   这次再查一次在线，避免刚好断网时误学。随后把这条代理连接返回给本次请求。

所以代理学习成功的必要条件可以列成：

> 兜底分支 + `auto_learn` + 直连失败 + 本机在线 + 默认代理存在且未超限 + 连接默认代理成功 + 学习前在线复核通过 → 新增一条 `kind: "proxy"` 规则。

任何一个条件不满足：不新增代理规则（连接也可能失败返回错误）。

### 5.3 生成的代理规则

```json
{
  "id": "auto-xxxxxxxx",
  "type": "domain-suffix",
  "value": "i.redd.it",
  "outbound": "PROXY",
  "enabled": true,
  "auto": true,
  "kind": "proxy",
  "fail_count": 0,
  "success_count": 0,
  "created_at": 1766100000.0,
  "remark": "自动学习：直连失败后改走默认代理出口"
}
```

- `outbound` 永远是 `PROXY` 别名，不会写具体节点名 → 跟随 `final_outbound`。
- 之后默认代理故障切换改写了 `final_outbound`，规则自动用新默认出口；`follow_default_proxy` 不参与。
- 代理连接失败时 `schedule_default_proxy_failover` 可能会在后台把默认换成别的节点（`auto_failover` 开启、旧默认仍是当前默认才会切）；这里只改默认出口，不新增/改判规则。
- 如果浏览器此前报告过该域名的直连失败，即使本次直连探测通过，`learn_route(kind="direct")` 也会被改成代理规则（第 4.4 节第 2 步）；`kind` 和 `outbound` 与正常代理学习相同，只是日志不同。

### 5.4 一个不学代理的典型情况

直连失败、但 `_proxy_fallback` 里默认代理也连不上 → 只返回错误并（在线时）安排默认出口故障切换，**不会**写任何规则。下一次请求还会先尝试直连。

## 6. 自动直连规则在使用前的复核、计数与降级

命中 `meta.reason == "rule"` 且规则满足 `is_auto_direct_rule`（`auto == true` 且 `kind == "direct"`）时走这一节。注意：还要 `resolve_rule_outbound` 解析出的节点是 direct 节点（正常情况 `DIRECT` 别名或 named direct 节点）。

### 6.1 使用前复核与 5 分钟缓存

- 只对 **443 端口** 做：`if port == 443 and auto_direct_needs_probe(rule)`。
- `auto_direct_needs_probe` (`main.py:1357`) 查内存 `AUTO_DIRECT_VERIFIED`（key 是规则 `id`，没有 id 时退到对象 id）：从没验证过或距上次验证超过 `AUTO_DIRECT_VERIFY_TTL = 300` 秒 → 需要探测。
- 探测就是第 4.2 节的 `_direct_tls_ok`。通过 → `mark_auto_direct_verified(rule)`（写当前单调时钟）；TTL 内后续连接直接复用结果，不再发请求。
- 验证成功（或无需验证）后才 `record_direct_rule_success(rule)`：`success_count += 1`、`last_success_at = time.time()`、把 id 放进 `SUCCESS_DIRTY`；`success_counter_flusher` 每 20 秒合并保存一次（会 `bump_config_rev`）。
- TTL 缓存只在内存：进程重启即清空；`PUT /api/config` 保存新配置时 `AUTO_DIRECT_VERIFIED.clear()`；降级时 `forget_auto_direct_verified(rule)`。
- 非 443 的自动直连规则使用也计入 `success_count`，不触发探测。

### 6.2 失败与降级（`record_direct_rule_failure`，`main.py:2157`）

两种情况：

- **TCP 连接失败**：`direct_internet_ok(max_age=1.0)` 在线才 `record_direct_rule_failure(rule)`（`reason="connect"`）。先加 `fail_count`、记 `last_fail_at` / `last_fail_kind = "connect"`；达到 `DEMOTE_AFTER_FAILURES = 3` 才降级。随后本次请求调用 `_proxy_fallback`（`learn_proxy=False`）。断网则直接丢弃、不计数。
- **443 的 `_direct_tls_ok` 失败**：关闭本次直连；在线才 `forget_auto_direct_verified` → `record_direct_rule_failure(rule, reason="tls")`。`last_fail_kind = "tls"`，阈值 `DEMOTE_AFTER_TLS_FAILURES = 1`，**一次即降级**，不管这条规则是否「稳定」或 `manual`。随后本次请求调用 `_proxy_fallback`（`learn_proxy=False`）。断网则不计数。

降级动作统一做：

```python
rule["outbound"] = "PROXY"
rule["kind"] = "proxy"
rule["fail_count"] = 0
rule["demoted_at"] = time.time()
rule["remark"] = "自动降级：直连被 TLS 重置/反复失败，已改走默认代理出口"
forget_auto_direct_verified(rule)
```

并 `bump_config_rev()` + 立刻 `save_config`。`success_count` 保留不清零。降级后 `is_auto_direct_rule` 为假，后续就按代理规则使用，不会再进入这套复核。若本次请求的 `_proxy_fallback` 也失败，降级不回滚。

### 6.3 `fail_count` 的语义

- 代码注释和常量名写着「连续失败」，但**实现上成功不会清零 `fail_count`**。只有初次创建、降级、手动检测切换、自检恢复时会把 `fail_count` 设为 0。所以它是「自上次清零以来的累计失败数」。
- 给 `fail_count` 加数的三条路径：`reason="connect"`、`reason="tls"`、浏览器上报（`last_fail_kind="client"`）。三者共用同一个计数器。
- 达到阈值后计数随降级归零，并写入 `demoted_at` / 新 `remark`。

## 7. 浏览器直连失败上报

### 7.1 入口与存储

- 扩展拉取共享规则时可以在请求头带 `X-Client-Proxy-Hosts: a.example.com,b.example.com`（`CLIENT_PROXY_HOSTS_HEADER`）。
- `_parse_client_proxy_hosts`（`main.py:1515`）：逗号分隔；`normalize_host`；去重；长度 >253 或含空白字符的丢弃；最多 200 个。
- `serve_rule_share` 在密码校验成功后、构造返回的规则之前，`async with LEARN_LOCK: record_client_direct_failures(reported)`（`main.py:3061-3066`）。
- `CLIENT_DIRECT_FAILURES` 是**内存**字典：`host -> time.monotonic() + 900`（`CLIENT_DIRECT_FAILURE_TTL`）。重启清空；到期由 `_prune_client_direct_failures` 惰性清理。
- 上报的每个 host 都会记入内存（无论有没有匹配的规则）。

### 7.2 影响一：阻止再把该域名学成直连

`client_reports_direct_failure(h)` 检查：`h == reported` 或 `h.endswith("." + reported)`（上报父域名覆盖子域名）。
`learn_route` 在 `kind == "direct"` 且这个判断为真时直接改成 `kind="proxy"`、`outbound=PROXY`（第 4.4 节第 2 步）。即使后端直连探测通过，也不会新增直连规则。这与扩展拿不到直连规则的设计一致：共享接口只发代理规则，`direct` 恒为空数组。

> 这个判断没有重新检查 `bypass_domains`；但 `learn_route` 开头已经先排除绕过列表。

### 7.3 影响二：给已存在的自动直连规则累计失败

`record_client_direct_failures` (`main.py:1563`) 遍历 `C["rules"]`：

1. 只看 `is_auto_direct_rule(rule)` 为真的规则（`auto == true && kind == "direct"`）。**这里没有判断 `enabled`**——已停用的自动直连规则也会被计数/降级。
2. 用 `any(rule_match(rule, h) for h in hosts)` 判断是否命中；**一次上报批次里同一规则最多 +1**（不管命中几个上报域名）。
3. `_auto_rule_manual_locked(rule)`（`manual` 为真，或 remark 包含「手动修正」）→ 完全跳过，连 `fail_count` 都不加。
4. 加 `fail_count`，写 `last_fail_at = time.time()`、`last_fail_kind = "client"`。
5. 计算 `need = DEMOTE_AFTER_FAILURES(3) if _auto_direct_is_protected(rule) else 1`；`fail_count < need` 就保留直连，达到才降级。
6. 降级：`_demote_auto_direct_rule` → `outbound=PROXY`、`kind=proxy`、`fail_count=0`、`demoted_at=now`、`remark="自动降级：浏览器直连失败，已改走默认代理出口"`、清验证缓存。
7. 只要本轮有规则被碰过（`touched`，哪怕只是 +1 没降级）就 `bump_config_rev()` + `save_config(C)`。

**protected（稳定规则）判定** `_auto_direct_is_protected` (`main.py:1423`)：

- `manual` 为真（但通常已被上一步 manual lock 拦掉）；
- `_auto_direct_is_stable`：`success_count >= 3` 且 `success_count / (success_count + fail_count) >= 0.8`；
- `demoted_at` 存在且当前 `kind == "direct"`（例如用户把曾降级的规则改回直连）；
- `remark` 以「自检恢复」或「自动检测」开头，或包含「手动修正」。

普通规则一次上报就降级；protected 规则需要累计 3 次。注意 `success_count`/`fail_count` 不因成功清零，所以成功率是累计比值；使用时的 TCP/TLS 失败不享受这个保护，仍按第 6.2 节的 3 次 / 1 次阈值。

## 8. 启动时自动规则自检

### 8.1 什么时候跑

`main()` 在启动监听、watchdog 等任务后 `asyncio.create_task(auto_rule_self_check_task())`（`main.py:6338`）。
`auto_rule_self_check_task` sleep 3 秒后先调用一次 `self_check_auto_rules(probe=True)`；
之后立即运行第一轮 `auto_rule_periodic_self_check(probe=True, notify=True)`（第 8.5 节），
再进入 `while True`：每 sleep `AUTO_RULE_PERIODIC_INTERVAL = 86400` 秒重复一轮。
旧版启动自检本身仍然只在启动时跑一次；24 小时巡检是后来增加的周期任务，没有 API。
两种检测把代理规则改为直连时都会写「自动巡检」通知，并开启 50 次消费者调用试用。

### 8.2 元数据修正与统计

先 `async with LEARN_LOCK` 调用 `normalize_auto_rule_metadata(C)`：

- 对每条 `auto` 规则，按 `rule_outbound_is_direct(cfg, rule)` 推导 `kind`：`DIRECT` → direct；`PROXY` → proxy；具名节点 → 该节点是否 direct；找不到名字 → proxy。`kind` 不一致就改，并补 `fail_count`/`success_count` 为整数、`created_at` 为数字。
- 修了东西就 `bump_config_rev()` + `save_config`。
- 统计 `total` / `proxy` / `direct` 条数，然后无候选就直接返回。

### 8.3 哪些代理规则会被重新探测

`_auto_rule_self_check_candidate` (`main.py:1613`) 需要同时满足：

- `auto == true`，`kind == "proxy"`；
- 不是 `manual`，remark 不含「手动修正」；
- 曾经是直连 / 被降级过，至少满足之一：`demoted_at` 存在、remark 含「浏览器直连失败」或「自动降级」、或 `success_count > 0`；
- `type` 是 `domain` 或 `domain-suffix`，规范化的 value 非空。

**候选筛选不检查 `enabled`，也不检查是否命中绕过列表**。已停用的代理规则也可能被探测。
（整轮探测前还要先通过在线检查，见下一小节。）

### 8.4 探测算法

- 先 `direct_internet_ok(force=True)`；断网 → 标记 `skipped="offline"`、`kept_proxy = 候选数`，不改任何规则直接返回。
- 并发信号量 8；每个 host 调 `classify_auto_rule_host(host, timeout=3.0)`。
- 详见第 9.2 节。只有返回 `"direct"` 的候选才会被恢复；`"proxy"` 和 `"invalid"` 都保持代理不动。
- 恢复时在 `LEARN_LOCK` 内按 `id` 重新找到当前规则（无 id 时按对象身份；找不到就跳过），要求当前仍是 `auto` 且 `kind == "proxy"`，然后调用
  `_start_auto_direct_trial(current, "self_check", AUTO_SELF_CHECK_REMARK, now)`：
  `outbound=DIRECT`、`kind=direct`、`remark="自检恢复：直连复测成功，已改回直连分流"`、
  `fail_count=0`、删除 `demoted_at`、`self_check_at=now`、`mark_auto_direct_verified`，
  并写入 `direct_trial` 开始观察前 50 次消费者调用（不改 `success_count`，不写 `last_check_*`）。
- 有恢复就 `bump_config_rev()` + `save_config`，并写一条 `category="auto_self_check"` 的切换通知。
- 返回 summary：`total / proxy / direct / metadata_fixed / candidates / repaired / kept_proxy / skipped`。

### 8.5 每 24 小时自动巡检的候选

`auto_rule_periodic_self_check(probe=True, notify=True, timeout=4.0, now=None)` 是周期任务本体：

1. 先 `normalize_auto_rule_metadata(C)`（同时清理失效的 `direct_trial`，见第 8.7 节）。
2. 只从 `auto == true` 的规则中筛选，并且同时要求：
   - 当前 `kind == "proxy"`（直连规则不重复检查）；
   - `enabled` 不是 false；
   - 未被手动修正（`manual` / remark 含「手动修正」）；
   - `type` 是 `domain` / `domain-suffix` 且 host 合法，且 `match_bypass(host)` 为假；
   - **最近 3 天内有流量**：`auto_rule_has_recent_traffic(rule)` 取
     `last_traffic_at` 与 `last_success_at` 的较大值，要求距当前不超过
     `AUTO_RULE_PERIODIC_TRAFFIC_WINDOW = 3 * 86400` 秒。

`last_traffic_at` 由 `record_rule_traffic` 在消费者通过 `open_tunnel` 成功建立隧道后写入
（`open_tunnel` 包装层读取本次命中的 `_CURRENT_TUNNEL_RULE`；fallback 里刚学会的规则也会
设置这个上下文）。每 30 秒最多改一次时间戳，`RULE_TRAFFIC_DIRTY` 与成功计数一样由
`success_counter_flusher` 每 20 秒合并落盘；失败或断网连接不会把规则标成「有流量」。
这里把成功建立过连接的规则视为有流量（不按字节逐包统计）；`last_success_at` 是兼容旧数据
的备选依据。

### 8.6 候选的探测与切换

- 没有候选、`probe=False` 直接返回；有候选先 `direct_internet_ok(force=True)`，断网时
  `offline=True`、候选保持代理不动，写「自动规则巡检已跳过：本机网络不可用」通知并返回。
- 并发 `AUTO_RULE_PERIODIC_CONCURRENCY = 8`，每个 host 用
  `classify_auto_rule_host(host, timeout=AUTO_RULE_PERIODIC_TIMEOUT)`：直连连续 3 次
  完整 HTTPS 成功且响应与默认代理一致才返回 `"direct"`；返回 `"proxy"` / `"invalid"`
  都保持代理不动。
- 回到 `LEARN_LOCK` 后按 id 重新校验（仍 auto、启用、非 manual、host 未变、仍 proxy、
  仍有近 3 天流量），然后写 `last_periodic_check_at` / `last_periodic_check_result`
  （`proxy_to_direct` / `ok` / `invalid`）。
- 返回 `"direct"` 时调用 `_start_auto_direct_trial(current, "periodic",
  AUTO_RULE_PERIODIC_REMARK_DIRECT, now)`，把 `outbound` / `kind` 改成直连、`fail_count=0`、
  删除 `demoted_at`、写 `self_check_at`，并写入 `direct_trial`：

  ```json
  {
    "token": "…", "source": "periodic", "started_at": 1766100000.0,
    "attempts": 0, "successes": 0, "limit": 50,
    "before": {"outbound": "PROXY", "kind": "proxy", "remark": "…",
               "fail_count": 0, "self_check_at": 123.0}
  }
  ```

  `before` 只快照被改写的字段（`AUTO_DIRECT_TRIAL_BEFORE_FIELDS`：`outbound`、`kind`、
  `remark`、`fail_count`、`demoted_at`、`self_check_at`）；`success_count` / `last_success_at`
  不改。切换后 `bump_config_rev()` + `save_config`，写 `category="auto_self_check"` 的切换
  通知（列出「代理 → 直连」的规则，说明观察前 50 次消费者调用、失败立即回滚）。
- 本轮 `summary`：`total / candidates / checked / switched / switched_rules /
  kept_proxy / invalid / invalid_rules / skipped / skipped_reasons / metadata_fixed /
  offline / duration`；`skipped_reasons` 的键是 `direct`、`disabled`、`manual`、
  `unsupported`、`bypass`、`no_recent_traffic`。

### 8.7 直连试用的 50 次消费者调用与回滚

- 试用状态写在规则自身的 `direct_trial`，随 `config.json` 持久化；重启后仍继续。
- 成功：消费者通过 `open_tunnel` 成功建立自动直连规则的隧道后，
  `record_direct_rule_success` 先累加 `success_count` / `last_success_at`，再累加
  `direct_trial.attempts` / `successes`。第 50 次成功时 `_complete_auto_direct_trial`：
  删除 `direct_trial`，写 `last_direct_trial_result="passed"` / `last_direct_trial_completed_at`，
  把周期巡检的备注改为 `AUTO_RULE_PERIODIC_REMARK_CONFIRMED`，保存并写
  「直连试用通过：… 前 50 次连接无失败」通知。旧的手动检测 / 启动自检来源不改备注。
- 失败：`record_direct_rule_failure` 发现规则存在有效 `direct_trial` 时，**不等待原来的
  3 次 TCP / 1 次 TLS 阈值**，直接调用 `_rollback_auto_direct_trial(rule, reason, detail)`：
  恢复 `before` 里的 `outbound` / `kind` / `remark` / `fail_count` / `demoted_at` /
  `self_check_at`，删除 `direct_trial`，写 `last_direct_trial_result="rolled_back"`、
  `last_direct_trial_rollback_at/reason/attempt`、`last_fail_at` / `last_fail_kind`，
  清 `AUTO_DIRECT_VERIFIED` 缓存，`bump_config_rev()` + `save_config`，并写一条
  `category="auto_self_check"` 的回滚通知（规则、第几次、失败类型、恢复后的出口）。
  就算 `direct_internet_ok()` 判定本机断网、或 TLS 探测失败，试用规则也会立即回滚。
- 浏览器通过 `X-Client-Proxy-Hosts` 报告一个正在试用的直连规则直连失败时，
  `record_client_direct_failures` 同样优先走 `_rollback_auto_direct_trial(..., "client")`，
  不按稳定规则的 3 次阈值等待。
- 除了成功/失败计数，自动检测造成的 direct→proxy、`_demote_auto_direct_rule` 也会
  `pop("direct_trial")`；用户编辑成 `manual` / 改回 proxy / 升级为手动规则后，
  `normalize_auto_rule_metadata` 会清理试用标记。
- 自动检测的 `AUTO_RULE_UNDO_FIELDS` 已包含 `direct_trial`，撤回会一并恢复/清除试用状态。

## 9. 控制台手动「自动检测」

### 9.1 API 与调度

- `POST /api/auto-rules/detect` → `start_auto_rule_detection()` 创建后台任务（已运行则返回 `started: false`）。
- `GET /api/auto-rules/detect` → `{running, summary}`。
- `_run_auto_rule_detection` 调 `detect_auto_rules(probe=True, notify=True)`，结果 / 异常写进 `AUTO_DETECT_SUMMARY`；异常时也会加 `auto_detect` 通知。
- 对应界面上的「自动检测」按钮。手动检测本身没有自动周期；每 24 小时的周期巡检见第 8.5 节。

### 9.2 分类器 `classify_auto_rule_host` (`main.py:1728`)

这个函数同时被手动「自动检测」、启动自检和每 24 小时巡检使用：

1. **直连连续 3 次**（`AUTO_DETECT_DIRECT_ATTEMPTS`，间隔 `AUTO_DETECT_ATTEMPT_DELAY = 0.25s`）：
   - 每次 `_https_fetch_signature(direct_ob, host, timeout, label="直连")`；
   - 任一次 `_probe_response_usable` 为假 → `direct_ok = False` 并停止后续尝试；
   - 3 次都成功后，`direct_sigs[1:]` 都要和第一份签名 `_response_signature_matches(..., check_body=False)`（状态码、location、content_type 一致；这里不比较 body 大小）；
2. **代理最多试 2 次**（`AUTO_DETECT_PROXY_ATTEMPTS`，间隔 0.25s）：用默认代理出口做同样 `_https_fetch_signature`，拿到第一份 `_probe_response_usable` 的签名即停；都失败为 `None`。没有默认代理时 `proxy_sig=None`。
3. 判定：

| 直连 | 代理 | 返回 |
| --- | --- | --- |
| 连续 3 次可用且签名一致 | 没有可用签名（含没有默认代理） | `direct` |
| 可用 | 有签名，且**每一份**直连签名都与代理签名匹配（完整，含 body 大小启发式） | `direct` |
| 可用 | 有签名，但直连和代理签名不一致（拦截页/地区门户页） | `proxy` |
| 不可用 | 有可用签名 | `proxy` |
| 不可用 | 没有可用签名 | `invalid` |

几点：`_probe_response_usable` 的条件仍是 `status < 500`；分类器不像 `_direct_tls_ok` 那样只对 403/404 做对照，而是对所有状态码都做签名对照。直连必须 3 次都成功且彼此一致；代理只要一次可用。

### 9.3 手动检测筛掉哪些规则

`detect_auto_rules` (`main.py:1902`) 先 `normalize_auto_rule_metadata(C)`（同 8.2，保存修正）。然后只在 `auto` 规则里挑候选，跳过并计数：

- 未启用（`enabled == false`）→ `disabled`；
- `_auto_rule_manual_locked`（`manual` 或 remark 含「手动修正」）→ `manual`；
- `_auto_rule_detect_host` 取不到合法 host（type 不是 `domain` / `domain-suffix`，或 value 含 `*/`、空白）→ `unsupported`（ip-cidr、domain-keyword、final 都会跳过）；
- `match_bypass(host)` → `bypass`。

没有候选或 `probe=False`：`checked=0`、`skipped += 候选数`，仍会按需发通知。
然后 `direct_internet_ok(force=True)`；断网 → `offline=True`、`checked=0`、`skipped += 候选数`，通知「检测已跳过：本机网络不可用」，规则不动。

### 9.4 检测后的状态变更

并发 `AUTO_DETECT_CONCURRENCY = 8` 跑 `classify_auto_rule_host(host, timeout=AUTO_DETECT_TIMEOUT=4.0)`；异常当作 `invalid`。在 `LEARN_LOCK` 内逐条重新检查规则还在、仍是 `auto`、仍启用、未被手动锁定、host 没变，否则 `skipped += 1`。通过检查后先写 `last_check_at = now`：

| 分类结果 | 当前 kind | 变更 |
| --- | --- | --- |
| `invalid` | 任意 | 只写 `last_check_result="invalid"`；`invalid_rules` 记录；**保持原 kind/outbound**，不加 `demoted_at`；`changed_any=True` 会保存 |
| `direct` | direct | `last_check_result="ok"`；`mark_auto_direct_verified`；`valid += 1` |
| `proxy` | proxy | `last_check_result="ok"`；`valid += 1` |
| `direct` | proxy | **代理→直连**：`_start_auto_direct_trial(current, "auto_detect", AUTO_DETECT_REMARK_DIRECT, now)`，等同原字段变更并写入 `direct_trial`（`source="auto_detect"`，开始观察前 50 次消费者调用）、`last_check_result="proxy_to_direct"`、`last_check_from="proxy"` |
| `proxy` | direct | **直连→代理**：`outbound=PROXY`、`kind=proxy`、`fail_count=0`、删除 `direct_trial`、`demoted_at=now`、`remark="自动检测：直连不可用，已改为代理分流"`、`last_check_result="direct_to_proxy"`、`last_check_from="direct"`、`forget_auto_direct_verified` |

- 要切换的规则会先存一份 `AUTO_RULE_UNDO_FIELDS` 快照（`outbound, kind, remark, fail_count, demoted_at, self_check_at, last_check_result, last_check_from, last_check_at, manual, direct_trial`），作为通知撤回的数据。
- 只要 `changed_any`（包括只写 `last_check_*` 的普通结果）就 `bump_config_rev()` + `save_config`。
- 汇总：`checked / valid / invalid / changed / direct_to_proxy / proxy_to_direct / invalid_rules / skipped / skipped_reasons`。

### 9.5 通知和撤回

- `_notify_auto_detect_result` 写一条 `category: "auto_detect"` 通知：标题按 offline / changed / invalid / 完成区分；正文先列「已切换出口」（直连→代理在前，代理→直连在后），再列无效规则（保持原 kind），再列未发现变化、跳过原因；每条列表最多 8 条，整条消息截断到 1950 字符。
- 有切换时，通知的 `undo` 存所有改动前的快照。
- `undo_notification` → `_undo_auto_detect_changes`：在 `LEARN_LOCK` 内按 `id` 找规则；用 `AUTO_RULE_UNDO_MATCH_FIELDS = ("outbound","kind","manual")` 与快照对比：当前等于 `after` 才把 `AUTO_RULE_UNDO_FIELDS` 恢复成 `before`（没有的键删掉）；已经等于 `before` 算 `already`；两者都不等就跳过（用户后来改过）。恢复后按 kind 更新验证缓存并保存。只要撤回改变/已是原状，就把通知标 `undone`。
- 前端会给被检测改过的规则显示检测标签，并把它们排在分栏前面（不改后端逻辑）。

## 10. 元数据一致性、手动修正和配置

### 10.1 启动加载与配置保存

- `load_config` (`main.py:310`)：为缺字段的旧配置补默认值；自动规则 `kind` 非 `direct`/`proxy` 时置 `proxy`；`fail_count`/`success_count` 非整数置 0、`created_at` 非数字置 0；随后 `normalize_auto_rule_metadata` 按 `outbound` 纠正 `kind`，并清理失效的 `direct_trial`；有修正就保存。
- `PUT /api/config` 保存前会再跑一次 `normalize_auto_rule_metadata(new)`；保存后：`C = new`、`AUTO_DIRECT_VERIFIED.clear()`（规则可能被替换，旧 TLS 验证缓存失效）、`bump_config_rev()`。
- 读失败时回退默认配置。`CLIENT_DIRECT_FAILURES` 不随配置保存清空，只在进程重启/900 秒到期后消失。

### 10.2 控制台的手动操作

- **编辑自动规则并改变 outbound**：前端自动设 `manual = true`、`manual_at = now`；按新 outbound 重算 `kind`；如果原备注是两条自动学习初始备注之一就同步改成对应 kind 的备注。`manual` 只对下一节列出的流程生效。
- **编辑但没改 outbound**：前端不设 `manual`。
- **「升级为手动分流规则」**（`index.html` 的 `upgradeRuleToManual`）：`auto = false`、`manual = true`、`manual_at` / `upgraded_at`；如果原备注是自动生成的备注类型，会改成「由自动学习升级为手动分流规则」。`auto == false` 之后后端所有自动逻辑（学习去重、检测、自检、失败降级、浏览器上报）都不会再处理它。
- 后端判定「手动锁定」：`_auto_rule_manual_locked` = `manual` 为真 **或** `remark` 包含「手动修正」。
  这个字符串是兼容用的字段约定，目前仓库里没有代码写入它。

### 10.3 各流程到底跳过哪些规则（overview）

| 流程 | 不处理的规则 |
| --- | --- |
| `learn_route` 重复检查 | 只有**启用**且 `rule_match` 命中的规则才挡住新增；绕过列表单独早退 |
| `select_outbound` | 停用规则不参与匹配；绕过优先于所有规则 |
| `record_client_direct_failures` | 只处理 auto direct；跳过 manual-locked 规则。**不检查 enabled / bypass** |
| `self_check_auto_rules` 元数据修正 | 所有 auto 规则 |
| `self_check_auto_rules` 候选 | 非 auto / kind 非 proxy / manual / remark 含手动修正 / 不满足历史条件 / 非域名类。**不检查 enabled / bypass** |
| `detect_auto_rules` | 停用、manual-locked、非域名类型（或 host 非法）、绕过列表 |
| `auto_rule_periodic_self_check` | 非 auto / 非 proxy（direct 单列跳过）/ 停用 / manual-locked / 非域名类型（或 host 非法）/ 绕过列表 / 最近 3 天无流量 |
| `record_direct_rule_failure` | 只按规则对象加数，**不检查 manual / enabled**（触发方已经选中了这条规则） |
| `record_direct_rule_success` | 同上 |

### 10.4 一个容易误会的点：`manual` 不等于「绝不改」

`manual` / `_auto_rule_manual_locked` 只用于**浏览器上报**和**手动检测**的跳过；启动自检的候选筛选也排除 `manual`。
但自动直连规则**使用时的复核与失败降级**（`_direct_tls_ok` 失败一次、TCP 失败 3 次）没有检查 `manual`：如果一条 `auto: true, manual: true, kind: "direct"` 的规则被命中，命中后仍然会每次计成功、失败仍会降级并改 `outbound` / `kind`。
要真正「以后都别动这条规则」，请用「升级为手动分流规则」把 `auto` 置为 `false`。

## 11. 常量与阈值速查

| 常量 | 值 | 含义 |
| --- | --- | --- |
| `MAX_AUTO_RULES` / `MAX_AUTO_DIRECT_RULES` | 500 / 500 | 代理/直连自动规则上限（`auto_rule_count(kind)`，含停用） |
| `AUTO_RULE_REMARK` | 自动学习：直连失败后改走默认代理出口 | 新代理规则备注 |
| `AUTO_DIRECT_REMARK` | 自动学习：直连成功，记录为直连分流 | 新直连规则备注 |
| `DEMOTE_AFTER_FAILURES` | 3 | TCP 失败累计多少次降级 |
| `DEMOTE_AFTER_TLS_FAILURES` | 1 | TLS/HTTPS 验证失败几次降级 |
| `AUTO_DIRECT_VERIFY_TTL` | 300 秒 | 自动直连「已复核」内存缓存有效期 |
| `CLIENT_DIRECT_FAILURE_TTL` | 900 秒 | 浏览器上报「直连失败」的内存保留时间 |
| `DIRECT_CLIENT_PIN_SUCCESSES` / `DIRECT_CLIENT_PIN_SUCCESS_RATIO` | 3 / 0.8 | 「稳定」规则条件：成功 ≥3 且成功/(成功+失败) ≥80% |
| `DIRECT_PROBE_REJECT_STATUSES` | {403, 404} | 直连探测中会触发与代理响应做对照的状态码 |
| `CONNECTIVITY_PROBE_HOST` / `PORTS` / `TIMEOUT` | www.baidu.com / (443, 80) / 2.5s | 在线探测 |
| `CONNECTIVITY_CACHE_TTL` / `FAILURE_CHECK_MAX_AGE` / `MIN_PROBE_INTERVAL` | 5s / 1s / 1s | 在线结果缓存、失败路径查询时效、最小探测间隔 |
| `AUTO_DETECT_DIRECT_ATTEMPTS` / `PROXY_ATTEMPTS` / `ATTEMPT_DELAY` | 3 / 2 / 0.25s | 分类器的连续尝试次数与间隔 |
| `AUTO_DETECT_TIMEOUT` / `CONCURRENCY` | 4.0s / 8 | 手动检测超时与并发 |
| 自检的 timeout / 并发 | 3.0s / 8 | `self_check_auto_rules` 里写死 |
| 自检启动延迟 | 3 秒 | `auto_rule_self_check_task` |
| `AUTO_RULE_PERIODIC_INTERVAL` | 86400 秒 | 每次启动自检之后，24 小时自动巡检周期 |
| `AUTO_RULE_PERIODIC_TRAFFIC_WINDOW` | 3 * 86400 秒 | 只有最近 3 天有流量的自动代理规则参与巡检 |
| `AUTO_RULE_PERIODIC_TIMEOUT` / `CONCURRENCY` | 4.0s / 8 | 周期巡检的每个 host 超时与并发 |
| `AUTO_DIRECT_TRIAL_LIMIT` | 50 | 代理→直连后要观察的消费者调用上限 |
| `AUTO_RULE_TRAFFIC_MARK_INTERVAL` | 30 秒 | `last_traffic_at` 更新节流 |
| 默认代理连接超时 | 15s | `_connect` 的 `wait_for` |
| `success_counter_flusher` 周期 | 20 秒 | 成功次数、`last_traffic_at` 合并落盘 |

## 12. 规则样例与备注

初始直连 / 代理：

```json
{ "type": "domain-suffix", "value": "example.com", "outbound": "DIRECT",
  "enabled": true, "auto": true, "kind": "direct", "fail_count": 0,
  "success_count": 0, "created_at": 1766100000.0,
  "remark": "自动学习：直连成功，记录为直连分流" }
```

```json
{ "type": "domain-suffix", "value": "example.com", "outbound": "PROXY",
  "enabled": true, "auto": true, "kind": "proxy", "fail_count": 0,
  "success_count": 0, "created_at": 1766100000.0,
  "remark": "自动学习：直连失败后改走默认代理出口" }
```

`remark` 与来源：

| 备注 | 来源 |
| --- | --- |
| 自动学习：直连成功，记录为直连分流 | `learn_route(kind="direct")` |
| 自动学习：直连失败后改走默认代理出口 | `learn_route(kind="proxy")` |
| 自动降级：直连被 TLS 重置/反复失败，已改走默认代理出口 | `record_direct_rule_failure`（connect 3 次 / tls 1 次） |
| 自动降级：浏览器直连失败，已改走默认代理出口 | `record_client_direct_failures` |
| 自检恢复：直连复测成功，已改回直连分流 | 启动自检恢复 |
| 自动巡检：直连复测通过，已改为直连分流 | 周期巡检（代理→直连） |
| 自动巡检：前50次连接无失败，已确认直连分流 | 周期巡检的直连试用通过（50 次调用全部成功） |
| 自动检测：直连复测通过，已改为直连分流 | 手动检测 代理→直连 |
| 自动检测：直连不可用，已改为代理分流 | 手动检测 直连→代理 |
| 由自动学习升级为手动分流规则 | 前端「升级为手动分流规则」（`auto` 已置 false） |

## 13. 代码地图

> 行号会随改动变动，以下以函数 / 常量名为准。

| 内容 | 函数 / 位置 |
| --- | --- |
| 常量、阈值、默认配置 | `main.py` 顶部；周期巡检常量与 `AUTO_DIRECT_TRIAL_LIMIT` 在 `AUTO_DETECT_*` 之后 |
| 匹配、绕过、出口解析、共享 payload | `select_outbound` / `build_rule_share_payload` |
| `build_learned_rule` / `learn_route` | 同名函数 |
| 响应签名、签名匹配、可用判断 | `_https_fetch_signature` / `_response_signature_matches` / `_probe_response_usable` |
| HTTPS 探测、直连验证 | `_direct_tls_ok` |
| 自动直连识别、复核缓存 | `is_auto_direct_rule` / `auto_direct_needs_probe` / `mark_auto_direct_verified` |
| 元数据修正（含 trial 清理）、稳定/保护判定 | `normalize_auto_rule_metadata` / `_normalize_direct_trial_metadata` / `_auto_direct_is_protected` |
| 在线探测 / `proxy_traffic_should_drop` | `direct_internet_ok` / `_probe_direct_connectivity` / `proxy_traffic_should_drop` |
| 浏览器 host 头解析、失败记忆、降级、批量应用 | `_parse_client_proxy_hosts` / `record_client_direct_failures` |
| 启动自检 | `self_check_auto_rules` |
| 每 24 小时巡检 | `auto_rule_periodic_self_check` / `auto_rule_self_check_task` |
| 分类器 | `classify_auto_rule_host` |
| 直连试用、切换通知、回滚、试用通过 | `_start_auto_direct_trial` / `_notify_direct_trial_started` / `_rollback_auto_direct_trial` / `_complete_auto_direct_trial` |
| 手动自动检测、通知、撤回 | `detect_auto_rules` / `_notify_auto_detect_result` / `undo_notification` |
| 流量时间记录、成功计数、落盘 flusher、失败降级 | `record_rule_traffic` / `record_direct_rule_success` / `success_counter_flusher` / `record_direct_rule_failure` |
| `_proxy_fallback` | 同名函数 |
| `open_tunnel` 全流程、成功流量记录包装层 | `_open_tunnel_impl` / `open_tunnel` |
| 规则共享接口、上报入口 | 规则共享 handler / `record_client_direct_failures` |
| 配置加载 / 保存 | `load_config` / `save_config` |
| PUT 配置清除复核缓存并清理失效 trial | `/api/config` PUT 的 `normalize_auto_rule_metadata(new)` 之后 |
| 服务启动调用自检与 24 小时循环 | `auto_rule_self_check_task` / `main()` |

## 14. 「不要漏」的实现细节清单

1. **只有 `fallback` 分支新增规则**；命中任意规则（包括自动直连）不会在新路径里为了改判另加规则，只会改已有规则。
2. **直连初次学习只验证一次 HTTPS GET**；直连连续 3 次是手动检测/自检分类器才有的要求。
3. **443 之外的端口只按 TCP 成功学直连**；`_direct_tls_ok` 的 `verify=True` 校验证书。
4. **403/404 对照只在 `_direct_tls_ok` 里**；没有默认代理时 403/404 直接按直连不可用处理；代理不可用时反而保留直连；其它 4xx/3xx 不比较。
5. **请求始终是 `GET /`**，不跟跳转、不请求原始路径；签名比较的是这一次读到的响应，不下载完整页面。
6. **`fail_count` 成功不清零**，是累计；只有降级 / 检测切换 / 自检或检测恢复 / 巡检切换时清 0；试用回滚会恢复切换前的 `fail_count`。
7. **`success_count` 成功才加，20 秒批量落盘**；`fail_count` 每次失败立即落盘并 bump config rev。
8. **成功使用不会打断自动直连的复核缓存**：TTL 到期才重新探测；`PUT /api/config` 或降级会清缓存。
9. **验证标记不看端口**：80 端口新学的直连规则也立刻有 300 秒「已复核」，期间 443 使用不会探测。
10. **浏览器上报的 900 秒记忆是内存的**，重启清空；它阻止 `learn_route` 把该域名（或子域名）学成直连，即使后端直连探测成功。
11. **浏览器上报对同一规则每批只加 1**；普通规则 1 次即降级，protected 规则要 3 次；`manual` 锁定的规则完全跳过；该循环不看 `enabled`。例外：规则有生效中的 `direct_trial` 时，一次上报就立即回滚，不走累计阈值。
12. **「稳定」= success ≥ 3 且 success/(success+fail) ≥ 0.8**；protected 还包括自检/自动检测恢复的规则和手动改回直连的规则（`demoted_at` + direct）。
13. **使用时的 TCP 失败阈值 3、TLS 失败阈值 1 不受 protected 影响**；后者一次失败立即降级。例外：`direct_trial` 生效时任意一次 TCP/TLS 失败都直接回滚，不等待阈值。
14. **`manual` 不阻止使用时的失败降级**；要永久冻结请把规则升级为手动（`auto:false`）。
15. **启动自检候选不看 `enabled` / bypass**；手动检测与 24 小时巡检会跳过停用、manual、非域名类、bypass；24 小时巡检还要求最近 3 天有流量。
16. **启动 3 秒后先跑一次 `self_check_auto_rules`，之后每 24 小时跑 `auto_rule_periodic_self_check`**；两者的代理→直连都会写 `auto_self_check` 通知并开启 50 次试用，手动检测仍走 API/按钮且支持撤回。
17. **自检只恢复 `classify` 返回 direct 的候选**，proxy/invalid 都保持代理不动；它不改 `success_count`，不写 `last_check_*`。
18. **手动检测只支持 `domain` / `domain-suffix`**；`domain-keyword`、`ip-cidr`、`final` 都跳过（既有自动规则仍可正常使用）。
19. **检测的 `invalid` 只标记并保存**，保持原有出口，不降级、不新增。
20. **`normalize_auto_rule_metadata` 会按 outbound 反推 kind**（具名 direct 节点也算 direct，找不到的节点算 proxy），并清理失效的 `direct_trial`；加载配置、PUT config、自检、手动检测、24 小时巡检都会调用。
21. **`learn_route` 的重复检查是「任何启用的匹配规则」**，不是只看同 value；停用的匹配规则不挡新增。
22. **数量上限包含停用的自动规则**；直连、代理各自 500。
23. **新规则追加到 `C["rules"]` 末尾**；规则顺序决定匹配优先级。
24. **学到的代理规则永远是 `PROXY`**，不是当前默认节点名；切换默认出口后自动跟随。`final_outbound` 是 direct 时 `PROXY` 会解析到 direct（此时共享接口会跳过它）。
25. **`auto_learn=false` 连直连规则都不学**；已有自动规则仍会被复核、降级，上报/自检/检测仍照跑；`_proxy_fallback` 也会因 `auto_learn=false` 不取代理。
26. **代理连接失败不会新增规则**，只可能在后台触发默认出口故障切换；故障切换只改 `final_outbound`，不直接改规则的 kind/outbound。
27. **`learn_route`、降级、自检、检测、巡检、浏览器上报共用 `LEARN_LOCK`**；并发同域名的第二次学习会被重复检查挡掉；单条连接的试用计数 / 回滚在事件循环里同步改规则，不在 `LEARN_LOCK` 内。`save_config` 是同步原子写（`.tmp` + `os.replace`），写失败只在内存生效并打日志。
28. **共享接口的 `direct` 永远是 `[]`**：手动/自动直连规则、绕过列表都只保留在后端；`proxy` 只包含启用且解析后不是 direct 节点的规则，同 `(type, value.lower())` 去重；按 ETag 支持 304。
29. **浏览器头解析**：去重、最多 200 个、host 长度 >253 或含空白被丢弃；只有共享接口密码校验通过后才会处理。
30. **自检的候选条件里 remark 判断是子串**：含「浏览器直连失败」「自动降级」、以「自检恢复」「自动检测」开头；保存时可能被后续流程改写的 `remark` 会反过来影响它是否被当作候选/受保护。
31. **24 小时巡检的候选是「最近 3 天有流量」的自动学习代理规则**：`last_traffic_at` 在 `open_tunnel` 成功返回后由 `record_rule_traffic` 写入（≤30 秒节流，20 秒 flusher 落盘）；旧字段 `last_success_at` 也可作为最近流量依据；失败 / 断网连接不算流量。
32. **切换为直连时写 `direct_trial`**：`limit=50`、`attempts/successes=0`、`source`、`token`、`before` 只保存会被改写的 `outbound/kind/remark/fail_count/demoted_at/self_check_at`，不把 `success_count/last_success_at` 收进快照。
33. **前 50 次消费者调用**：每次成功建立隧道 `record_direct_rule_success` 让 `attempts/successes` +1；第 50 次成功 `_complete_auto_direct_trial` 结束试用；任意 TCP / TLS / 浏览器报告失败直接 `_rollback_auto_direct_trial`，恢复 `before`、清 `direct_trial`、`AUTO_DIRECT_VERIFIED`，保存并写「自动规则回滚」通知（`category=auto_self_check`）。
34. **试用忽略原来的 3 次 TCP / 1 次 TLS 阈值**；断网时也先回滚试用（`record_direct_rule_failure` 的 trial 分支不判断 `direct_internet_ok` 结果），然后才按原断网逻辑丢弃本次代理连接。
35. **手动检测 / 启动自检的代理→直连也走 `_start_auto_direct_trial`**（`source` 分别为 `auto_detect` / `self_check`，`complete` 时只有 periodic 会改 remark）；`AUTO_RULE_UNDO_FIELDS` 增加 `direct_trial`，撤回能清掉试用。
36. **手动编辑优先**：`_active_direct_trial` 遇到 `manual` / 手动修正返回 None；`_normalize_direct_trial_metadata` 在加载 / PUT / 检测时清掉不再有效的试用标记；`detect_auto_rules` 的直连→代理会 `pop("direct_trial")`。
