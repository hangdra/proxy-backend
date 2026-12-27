# Proxy Console 项目开发规章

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
