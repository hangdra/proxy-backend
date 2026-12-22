# 免费节点搜寻与小样本验证

更新于 2026-12-22。先确认出口国家，再测实际用途。默认只生成候选和报告，只有明确要求入库时才修改配置。

## 1. 快速执行

从仓库根目录操作。每次新建私有目录，把订阅、候选和结果放在一起。原始链接和配置含凭据，不提交、不贴进报告。

```bash
umask 077
mkdir -p data/hunt
run=$(mktemp -d data/hunt/sample.XXXXXX)
url=https://raw.githubusercontent.com/mahdibland/ShadowsocksAggregator/master/Eternity.txt
curl -fSs --max-time 30 --retry 1 "$url" -o "$run/eternity.part" &&
  mv "$run/eternity.part" "$run/eternity"
```

仅在下载成功后继续。记录来源、时间和文件摘要。超时可能留下可解析的半份订阅，不能仅凭非空判断成功。证书错误先检查本机 CA 或改用有可信证书链的系统客户端，保留 HTTPS 校验。

下面的例子只在本地筛选，适用于名称以国旗和两位国家码开头的 Eternity 链接。目标国家可按需替换。每国取一条，缺额留空。

```bash
python3 - "$run" <<'PY'
import hashlib, ipaddress, json, re, sys
from pathlib import Path
from urllib.parse import unquote
from tools.hunt import hunt as h

root = Path(sys.argv[1])
raw = (root / "eternity").read_bytes()
print("SHA256", hashlib.sha256(raw).hexdigest())
assert isinstance(json.loads(h.CONFIG.read_text())["outbounds"], list)
links = h.extract_links(raw.decode())
pool = h.build_candidates([("M1", "eternity", link) for link in links], 0)
wanted = ["JP", "SG", "DE", "CA", "BR"]
selected, used = {}, set()
for c in pool:
    ob = c["outbound"]
    label = unquote(c["link"].partition("#")[2])
    match = re.match(r"^[🇦-🇿]{2}([A-Z]{2})-", label)
    if not match or ob["type"] != "shadowsocks":
        continue
    cc = match[1]
    try:
        ip = ipaddress.ip_address(ob["server"])
    except ValueError:
        continue
    if cc in wanted and cc not in selected and ip.is_global and not ip.is_multicast and ip not in used:
        selected[cc] = dict(cc=cc, id=c["id"], outbound=ob)
        used.add(ip)
for cc in wanted:
    print(cc, selected.get(cc, {}).get("id", "缺额"))
(root / "selected.json").write_text(json.dumps([selected[k] for k in wanted if k in selected]))
PY
```

## 2. 来源和抽样

- 优先使用提供方明确开放的免费服务。聚合订阅只作线索，确认使用范围后才联网测试。仅使用发布的完整配置，不探测相邻地址，不跨主机试用凭据。
- M1 固定订阅见 [hunt.py](../tools/hunt/hunt.py) 的 `STATIC_SOURCES`。缺额时再查 M2 每日站点或 M9 近期更新的公开仓库。检查具体文件和更新时间，避免重复统计镜像。不要自动追踪订阅里的任意 URL。
- `extract_links` 能提取明文、常见整文件 Base64 和部分逐行编码。遇到 YAML、混合编码或零条结果先检查格式。用 `parse_candidate` 解析，域名还要检查解析结果，排除非公网地址。
- `build_candidates(..., 0)` 按去掉 tag 后的配置指纹去重，并按协议、主机、端口排除已有端点。同批不同配置仍可能指向同一地址。先按国家分组，组内轮换来源，优先不同网段和运营商。默认 `quota_sample` 会优先取 Eternity，小样本可能全部来自该源。
- 保存本批文件摘要和候选 ID。ID 每批重新编号，不能拿上次的 results.json 匹配新候选。

## 3. 分阶段验收

| 阶段 | 通过条件 | 失败处理 |
| --- | --- | --- |
| 配置 | 容器内逐条执行 `sing-box check` | 单列格式或版本错误 |
| 对照 | 同一临时 mixed 入口走 direct，能用 HTTPS 取得预期格式 | 检查 DNS、证书、端口和网络，暂停该轮判定 |
| 出口 | 经候选请求 Cloudflare trace 的 `loc` 或 IPinfo 的 `/country`，两位代码与目标一致 | 记录超时、重置、地区不符或未知，换服务复测一次 |
| 视频 | 播放器明确返回 `OK`，真实 HTTPS 视频流返回 200/206，收到至少 100 KiB，平均速度至少 100 KiB/s | 分开记播放器拒绝、无流、下载不足和低速 |
| 复测 | 间隔一轮后出口仍匹配且视频再次达标 | 标为待复核，不入库 |

参考 [probe_worker.py](../tools/hunt/probe_worker.py) 的 `check_one` 和 `build_config`。每个候选绑定独立的回环端口，核对入站到出站的路由，避免代理绕过或回落到直连。小测并发 2，结束时关闭临时进程、清理临时配置。只发匿名请求，不带账号、Cookie 或业务密钥。

**现有脚本与上表有差异。** worker 的 `make_opener` 关闭证书校验，测试时应使用系统可信 CA 并校验主机名。worker 允许缺失的播放状态，按收到 100 KiB 判定成功。[main.py](../main.py) 的 `/api/videotest` 也可能在数据不足时返回成功。复核原始状态与字节数，不能只看 `ok`。字段 `speed_kbps` 实际按字节数除以 1024 和正文耗时计算，单位为 KiB/s。

视频沿用 `aqz-KE-bpKQ`，请求 `Range: bytes=0-2097151`，最多取 2 MiB。记录首字节耗时、字节数和速度。首页测速、机器人校验和真实取流分别记录。短样本不能保证持续播放画质。

## 4. 入库边界

小测到报告为止。避免直接运行 `all` 或 `apply`，当前写入逻辑只筛选 `ok`，不会执行上述国家、速度和复测检查。

明确需要保存节点时，先备份最新配置并核对版本，只追加两轮合格且未重复的出站。按 `free-协议-国家码-序号` 命名，备注来源、出口和验证时间。保留原节点、规则和 `final_outbound`。写入后读取配置比对差异并复测新增节点，注意速度历史可能影响故障切换排序。

## 5. 2026-12-22 五国小测

**5 条配置有效，0 条确认出口，视频未测，新增 0 条。** 国家来自订阅标签，无法据此确认实际位置。

系统 curl 成功抓取 Eternity 和 Pawdroid，后者提取到 18 条，本轮未抽取。Ermaozi 只收到 48,085 / 97,081 字节，整份排除。此前宿主 Python 请求三个源均报 CA 校验失败。Eternity 共 200 条，排除已有端点 12 条，剩余 188 条。第 1 节示例在同一快照上重跑，输出与实测样本一致。

- 快照 SHA-256 为 `1ff1b949d2f08a88bbc8802e94c48ebdf62c40f48e56fd34e8b7ca07ee6746de`。
- 本机忽略目录 `data/hunt/sample-1222/` 保存快照和 `selected.json`。使用 proxy-console 内的 sing-box 1.14.4，临时测试启用 TLS 证书及主机名校验，查询超时 7 秒，并发 2。
- 第一轮容器直连 Cloudflare trace 返回 200。第二轮通过临时 mixed 入口走 direct 请求 IPinfo 成功。两轮临时进程均已退出。

| 来源标注 | 本批 ID | 配置检查 | Cloudflare | IPinfo |
| --- | --- | --- | --- | --- |
| 日本 JP | c0070 | 通过 | 连接重置 | 连接重置 |
| 新加坡 SG | c0186 | 通过 | 连接重置 | 连接重置 |
| 德国 DE | c0050 | 通过 | 连接重置 | 连接重置 |
| 加拿大 CA | c0013 | 通过 | 连接重置 | 连接重置 |
| 巴西 BR | c0172 | 通过 | 连接重置 | 连接重置 |

客户端均收到 `Errno 104`。对照成功说明查询服务在测试时可直连，仍无法定位重置发生在哪一段。五条都来自同一订阅且都是 Shadowsocks，不能据此推断某个国家的可达性。下次优先换来源和协议，并加一个已知可用的同协议对照。

## 6. 历史记录摘要

- **2026-12-12** 按数量比例抽取 240 条，其中 192 条来自同一大源，0 条通过。单测 Eternity 为 5/199，改为来源轮转后为 6/450。另测公开推荐列表 0/221，Telegram 有效配置 0/42。批次不同，结果仅供选源参考。
- 当日记录新增 16 条 Shadowsocks 和 1 条 Trojan，默认出口保留 `free-ss-it-04`。17/17 通过的是 YouTube 首页测速。旧记录中的网段扩展不再作为搜寻步骤。
- **2026-12-21** 美国专项从 9,953 条候选抽取 598 条，19 条两轮通过当时的检查，写入 `us-gpt-01` 至 `us-gpt-12` 和 7 条手动路由。10 条 SS 通过首页测速，2 条 VLESS 未通过。匿名 API 返回 401 只能证明收到服务响应，不能证明账号或模型可用。以上均为当时记录，当前状态需重新验证。
