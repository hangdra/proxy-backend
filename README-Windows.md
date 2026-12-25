# Proxy Console · Windows 免安装版

本目录是 Proxy Console 后端的 Windows 版本，**不需要 Docker，也不需要安装 Python**：自带
Python 运行时、hysteria 客户端和 sing-box 客户端，解压后双击即可运行。

- 入站：同一端口同时提供 HTTP（含 `CONNECT`）与 SOCKS5 代理
- 出站：`direct` / `http` / `socks5` / `hysteria` / `singbox`（VLESS、VMess、Trojan、Hysteria2、Shadowsocks 等）
- Web 控制台：节点、分流规则、绕过列表、连通性测试
- 配置和日志都在本目录的 `data\` 下，整个目录删掉即卸载

## 目录结构

```
ProxyConsole-Windows-x86_x64\
├─ start.bat            # 启动（双击）
├─ stop.bat             # 清理残留的 hysteria / sing-box 子进程
├─ main.py              # 后端（代理 + Web + API）
├─ runtime_state.py     # 规则统计和近期出口
├─ node_formats.py      # 节点导入导出
├─ routing_support.py   # 路由索引和扩展分流策略
├─ health_probe.py      # 节点健康检测专用临时客户端；与生产监听端口隔离
├─ singbox_support.py   # 分享链接 -> sing-box 出站配置
├─ index.html           # Web 控制台
├─ bin\
│  ├─ hysteria.exe      # Hysteria v1.3.5 客户端（Windows x64）
│  └─ sing-box.exe      # sing-box v1.14.4 客户端（Windows x64）
│     └─ libcronet.dll  # sing-box 依赖，必须和 sing-box.exe 放在同一目录
├─ runtime\             # 打包自带的 Python 3.12 运行时
└─ data\                # 运行时生成：config.json、hysteria\、singbox\ 日志
```

## 快速开始

1. 把整个压缩包解压到任意目录（例如 `D:\ProxyConsole`），**不要只把 exe 单独拷出来**。
2. 双击 `start.bat`。保持这个命令行窗口开着，关掉窗口就等于关掉服务。
3. 首次启动时 Windows 防火墙可能弹窗，勾选「专用网络」并允许访问。
4. 浏览器打开 <http://127.0.0.1:8080> 进入控制台。

停止服务：在 `start.bat` 的窗口里按 **Ctrl+C**，程序会先结束 hysteria / sing-box 客户端再退出。

> 不需要管理员权限。sing-box 只使用本机 SOCKS5 入站，不创建 TUN 网卡，所以不会改动系统路由。

## 端口

| 端口 | 用途 |
| ---- | ---- |
| `8080` | Web 控制台 / API |
| `1081` | Chrome 扩展代理入口，保留手动直连和绕过 |
| `1080` | 代理入口（HTTP + SOCKS5 混合） |
| `12700` 起 | 每个 hysteria 节点占用的本机 SOCKS5 端口（仅本机，不必放行） |
| `12800` 起 | 每个 sing-box 节点占用的本机 SOCKS5 端口（仅本机，不必放行） |

把其他软件（浏览器、Clash、v2rayN 等）指向 `127.0.0.1:1080` 即可使用，协议选 HTTP 或 SOCKS5 都行。

> 新配置默认仅监听本机。升级保留原有监听地址，局域网部署请核对访问控制和控制台认证。


## 从 Docker / 旧机器迁移配置

`data\config.json` 就是全部配置（节点、规则、绕过列表、控制台账号密码）。保留自动规则统计时请同时复制 `data\rule_stats.json`。迁移方法：

1. 停掉旧环境；
2. 把旧的 `config.json` 复制到本目录的 `data\config.json`（没有 `data` 目录就新建）；
3. 重新双击 `start.bat`。

注意：

- 这个文件里**明文保存**节点密码和控制台密码，别随意外发。
- 旧配置如果是容器里生成的，`HOST_ALIAS=host.docker.internal` 那种映射在 Windows 上**不需要**；
  节点地址写 `127.0.0.1`、`localhost` 或真实 IP 都可以，`start.bat` 会清空 `HOST_ALIAS`。
- 节点里如果填的是 `host.docker.internal`，请改成实际地址或 `127.0.0.1`。

也可以不迁移，直接打开控制台重新添加节点；保存后会自动写入 `data\config.json`。

## 与 Docker 版的差异（代码已适配）

| 项目 | Docker 版 | Windows 版 |
| ---- | ---- | ---- |
| 数据目录 | `/data`（环境变量指定） | 程序目录下的 `data\`（不设环境变量时的默认值） |
| 客户端二进制 | 镜像内 `/usr/local/bin/hysteria`、`sing-box` | 程序目录 `bin\hysteria.exe`、`bin\sing-box.exe`，自动查找 |
| 子进程窗口 | 无 | 用 `CREATE_NO_WINDOW` 启动，不弹黑框 |
| 退出信号 | `SIGTERM` | Ctrl+C 走 `signal.signal` 兜底；关闭窗口时尽力回收子进程 |
| 回环映射 | 可设 `HOST_ALIAS=host.docker.internal` | 不需要，默认为空 |
| 端口映射 | 需要 `-p 1080:1080 -p 8080:8080` | 不需要，进程直接监听本机端口 |

`main.py` 同时兼容两种平台：Linux（容器）下仍按原来的方式从 `PATH` 找二进制，
只有找不到时才回退到程序目录。

## 环境变量（一般不用改，`start.bat` 已设好）

| 变量 | 本包默认值 | 说明 |
| ---- | ---- | ---- |
| `DATA_DIR` | `<程序目录>\data` | 配置、日志目录 |
| `HYSTERIA_BIN` | `<程序目录>\bin\hysteria.exe` | hysteria 客户端路径 |
| `SINGBOX_BIN` | `<程序目录>\bin\sing-box.exe` | sing-box 客户端路径 |
| `HOST_ALIAS` | 空 | 非空时把节点里的 `127.0.0.1` 映射到该主机（容器场景用，Windows 不要设） |
| `PYTHONUTF8` | `1` | UTF-8 输出，避免中文日志乱码 |
| `PYTHONIOENCODING` | `utf-8` | 同上 |

自定义启动方式（例如用系统 Python 或换数据目录）：

```bat
set DATA_DIR=D:\proxy-data
python main.py
```

## 常见问题

**双击后窗口一闪而过**
用 `cmd` 打开本目录再执行 `start.bat`，这样能看到真实报错；最常见的是安全软件删掉了
`runtime\python.exe` 或 `bin\*.exe`，重新解压并把整个目录加入杀毒软件白名单即可。

**日志提示「监听失败 ... address already in use」**
端口被占用。改 `data\config.json` 里的 `web_listen` / `proxy_listen`（例如改成 `127.0.0.1:8081` / `127.0.0.1:1082`）后重启，
或者先找出占用端口的程序（`netstat -ano | findstr :8080`）。

**控制台打得开，但 hysteria / sing-box 节点测试失败**
看窗口里打印的客户端路径是否存在、`bin\` 下文件是否被杀软隔离；再看
`data\hysteria\*.log`、`data\singbox\*.log` 里的具体错误。节点本身不可达也会导致客户端退出，
程序会每 15 秒自动重试。

**关闭窗口后任务管理器里还有 hysteria.exe / sing-box.exe**
关闭窗口属于强制结束，来不及清理子进程。运行一次 `stop.bat` 即可。正常停止请用 Ctrl+C。

**局域网其他机器连不上控制台**
防火墙没有放行。首次运行弹窗时选「允许」，或在「Windows Defender 防火墙 → 高级设置 →
入站规则」里为 `python.exe` 放行 8080 / 1080 端口。

**可以设置开机自启吗？**
可以，用「任务计划程序」创建“登录时运行”的任务，程序填本目录的 `start.bat`
（勾选“不管用户是否登录都要运行”时请改用 `runtime\python.exe main.py` 并设置工作目录）。
但要注意自启后没有窗口，停止需要任务管理器结束进程或 `stop.bat`。

## 校验与重新打包

本包由仓库里的 `pack-windows.sh` 生成（在 macOS / Linux 上执行）：

```bash
./pack-windows.sh                  # 默认 Windows x64，产物 ProxyConsole-Windows-x86_x64.zip
./pack-windows.sh arm64            # Windows on ARM
INCLUDE_DATA=1 ./pack-windows.sh   # 连同本机 data/config.json 一起打包
```

脚本会下载对应架构的 hysteria v1.3.5、sing-box v1.14.4 和 Python 3.12 embeddable 运行时；
GitHub 直连不通时默认走 `https://ghfast.top/` 镜像，可用 `GITHUB_MIRROR` 覆盖。
包内 `bin\` 下是第三方可执行文件，请从官方 release 核对版本后再分发，许可证见 `THIRD-PARTY.md`。
