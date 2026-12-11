# 第三方组件

Windows 免安装包（`dist/ProxyConsole-Windows-*.zip`）内包含以下第三方可执行文件和运行时，
它们各自遵循上游许可证：

| 组件 | 版本 | 许可证 | 来源 |
| ---- | ---- | ---- | ---- |
| hysteria | v1.3.5 | MIT | <https://github.com/apernet/hysteria> |
| sing-box | v1.14.4 | GPL-3.0 | <https://github.com/SagerNet/sing-box> |
| Python (embeddable) | 3.12.7 | PSF License 2.0 | <https://www.python.org/> |
| qrcode-generator | 1.4.4 | MIT | <https://github.com/kazuhikoarase/qrcode-generator> |
| jsQR | 1.4.0 | Apache-2.0 | <https://github.com/cozmo/jsQR> |

`index.html` 内嵌了 qrcode-generator 1.4.4（MIT）用于生成节点分享二维码，
以及 jsQR 1.4.0（Apache-2.0）用于从图片中识别节点导入二维码。
文件内已保留其版权声明。

许可证全文：

- hysteria：包内 `bin/LICENSE-hysteria.md`
- sing-box：包内 `bin/LICENSE`（随官方发布包一起分发）
- Python：包内 `runtime/LICENSE.txt`
- jsQR：包内 `bin/LICENSE-jsQR.txt`

本项目的 `main.py` / `singbox_support.py` / `index.html` 只使用 Python 标准库，
通过命令行参数与标准输入输出调用上述客户端，不与它们的代码静态链接。

从官方 release 重新获取二进制时，请以对应版本的许可证为准。
