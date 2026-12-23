# 代码和素材来源

NeteaseFloat 的项目代码采用 GNU GPL 第 3 版，见根目录 LICENSE。下列资源及依赖适用各自的许可。项目与网易云音乐无隶属关系。网易云音乐桌面客户端和商业音乐内容不随本项目提供。

## 随源码提供

| 内容 | 项目与许可文件 |
| --- | --- |
| Inter 字体 | [Inter](https://github.com/rsms/inter) · [SIL OFL 1.1](nf/assets/fonts/Inter-OFL.txt) |
| Noto Sans SC 字体 | [Google Fonts](https://github.com/google/fonts/tree/main/ofl/notosanssc) · [SIL OFL 1.1](nf/assets/fonts/NotoSansSC-OFL.txt) |
| 面板线条图标 | [Tabler Icons](https://github.com/tabler/tabler-icons) · [MIT](nf/ui/quick_panel_icons.LICENSE) |
| 玻璃折射实现参考 | [liquid-glass-web](https://github.com/xiaofangstudio/liquid-glass-web) 和 [liquid-glass](https://github.com/shuding/liquid-glass) · [MIT](nf/ui/liquid_glass.LICENSE) |
| 连续圆角 | [代码中保留的上游版权与 MIT 声明](nf/ui/continuous_corners.py) |

演示曲目《岛屿来信》、示例歌词、风景封面和双音符按钮专为这一版本制作。文件名含 netease_brand 的两张 PNG 是程序使用的双音符图案。

## 首次运行时获取

- [Python](https://www.python.org/psf/license/) 与 [Node.js](https://github.com/nodejs/node/blob/main/LICENSE) 运行环境。
- [PySide6 Essentials 与 Shiboken6](https://doc.qt.io/qtforpython-6/licenses.html) 提供 Qt 界面绑定。使用官方动态库和相应的开源许可，随安装包保留其上游声明。
- requests、urllib3、idna、charset-normalizer、certifi、comtypes、pycaw 及 psutil。准确版本、来源与摘要见 [Python 依赖清单](setup/python-lock.json)。安装后的元数据在 `.runtime/tools/Lib/site-packages`。
- [windows-capture](https://github.com/NiiightmareXD/windows-capture) 的原生组件由安装器从锁定的 Windows wheel 中提取，见[组件说明](nf/native/README.md)和 [MIT 许可](nf/native/windows_capture.LICENSE)。
- loopback-capture、bindings 与 file-uri-to-path 见 [npm 锁文件](ncm_pkg/package-lock.json)。安装器保留各自的 LICENSE 文件。本机控制的实现参考见[来源说明](ncm_pkg/SOURCES.md)。

发行 ZIP 包含应用源码和安装器。以上运行依赖在用户首次启动时由安装器从上游获取。
