# Proxy Console 项目开发规章

## 接手任务先核对已有功能

- 提出优化或修改代码前，先读下表对应文档，核对当前代码分支、配置开关和测试。已实现的能力不要再列为新增建议。用户反馈“没有生效”时，先查实际命中路径、触发条件和跳过原因。只有能指出现有实现未覆盖的具体场景或回归证据时，才提出针对性改动。
- 自动切换先读 [自动切换已实现功能与排查顺序](docs/adaptive-routing.md#自动切换已实现功能与排查顺序)。失败标记、节点冷却、连续失败降级、同组筛选、HTTPS 首包检测和备用出口验证均已有实现，适用范围各不相同。修改这些行为时同步维护该表和对应测试。
- 文档与实现有出入时，以当前代码和可复现结果为准，说明差异并更新文档。区分代码默认值、现场配置与已部署版本，历史验证记录不能证明当前网站可用。

| 任务 | 现行文档 |
| --- | --- |
| 自动学习、直连复测、出口切换、健康检测与通知 | [分流与出口转换](docs/adaptive-routing.md) |
| 手动规则排序、同步更换与空闲统一出口 | [手动规则与联动组](docs/manual-rule-order.md) |
| 规则上下行统计与数据归属 | [规则流量](docs/rule-traffic.md) |
| Hysteria / sing-box 客户端按需启动与回收 | [客户端生命周期](docs/managed-client-lifecycle.md) |
| 节点导入导出、节点采集 | [节点传输](docs/node-transfer.md)、[节点采集](docs/free-node-hunting.md) |
| Mac 原生服务、切换与回退 | [原生服务](docs/native-macos.md) |

## 生产服务启停（Mac 原生）

- 本机正式服务由当前用户的 LaunchAgent 管理。正式服务只使用 `./start.sh`、`./stop.sh`、`./status.sh`、`./restart.sh`，不能绕过脚本直接运行 `python main.py`、`python -m main` 或 `python native_macos.py _serve`。
- `./native-macos.sh start|stop|status|restart` 与上面入口等价。已有运行实例先检查状态，不重复启动。先确认用户是否允许中断生产代理连接，不擅自重启。
- 旧 Docker 只作为明确授权的回退选项，使用 `./native-macos.sh rollback`。原生实例/切换事务未结束时不得启动 Docker 访问同一 `data/`。
- 手工启动的旧实例无 PID 文件时，由脚本核验 UID、工作目录、准确 Python 入口、监听端口、管理接口和 PID 启动时间后，才可发送 SIGTERM 等待优雅退出。不得使用 `pkill python`、按端口盲杀或 `kill -9` 作为兜底。

## 测试与文档

- 正式 `data/`、1080/1081/8080、全局 PAC/代理以及正式 LaunchAgent 均不作为隔离测试目标。测试使用临时数据目录、备用随机回环端口和受控临时进程，结束后检查确实退出。
- 真实网络测试仅在用户明确授权时进行；若只需核验状态，不产生外部代理请求。
- 新增或修改业务行为后，更新现有相应的 `docs/*.md`，说明已落实的流程与分支判定、改动的业务文件/方法/必要行号和实际验证。不要把未实现承诺写成当前能力。
- 原生服务、手工实例识别、Docker 切换/回退及日常管理详见 [macOS 原生服务](docs/native-macos.md)。
