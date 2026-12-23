<div align="center">

# NeteaseFloat · 网易云灵动岛

在 Windows 桌面看歌词、切歌、调进度。关掉播放面板，音乐就留在一枚小胶囊里。

**[下载 Windows x64 版](https://github.com/XiFan0823/NeteaseFloat/releases/latest)**　·　[效果展示](https://xifan0823.github.io/NeteaseFloat/)　·　[安装与设置](docs/GUIDE.md)　·　[更新记录](CHANGELOG.md)

<img src="docs/media/glass.png" alt="液态玻璃灵动岛在海岸壁纸上显示封面、歌词和实时音频条" width="960">

</div>

## 三步开始

1. 安装网易云音乐 Windows 桌面客户端，登录并确认能正常播放。
2. 在 [Releases](https://github.com/XiFan0823/NeteaseFloat/releases/latest) 下载文件名以 **windows-x64.zip** 结尾的发行包，完整解压到可写短路径，例如 `D:\Apps\NeteaseFloat`。
3. 双击 **Start.cmd**。首次启动会联网下载并校验 Python、Node.js 和 Qt 等组件，保留命令窗口直到完成。之后直接双击同一个文件。

适用于 Windows x64，建议 Windows 11。无需预装开发工具。它依赖本机网易云客户端，不能独立播放音乐。遇到问题先看[常见问题](docs/GUIDE.md#faq)。

## 在桌面上听歌

### 让歌词跟着歌曲走

独立歌词窗可跟随灵动岛或自由摆放。外语歌曲有译文时显示原文和翻译，没译文时提前显示下一句。选择 **A · 连续上推**，下一句会从副行的位置移到主行并逐渐放大。也可以选原版整组淡入淡出。

<p align="center"><img src="docs/media/lyrics.webp" alt="独立歌词窗连续上推的循环动画" width="660"></p>

从系统托盘打开 **设置 → 独立歌词窗**，启用组件，在「两行与动画」里选择动效和时长（80–1500 ms），点「应用」。想用图中的玻璃背景，打开 **设置 → 灵动岛 → 液态玻璃**。

### 右键展开，听到哪儿就调到哪儿

<p align="center"><img src="docs/media/panel.png" alt="展开面板中的播放进度、上一首、暂停、下一首和设置" width="560"></p>

| 想做什么 | 怎么操作 |
| --- | --- |
| 展开或收起播放面板 | 右键灵动岛 |
| 移动或缩放 | 解锁后左键拖动，Ctrl + 滚轮调整大小 |
| 调透明度 | 滚轮调整背景，Shift + 滚轮调整整个窗口 |
| 播放或暂停、切歌 | 鼠标移到岛上，按 ↑ 播放或暂停，← 上一首，→ 下一首 |
| 暂停时只留时钟 | 在「暂停显示」设置收起条件，勾选「显示时间」 |
| 自定义键位 | 在「播放控制与热键」选择媒体键或匹配网易云全局快捷键 |

### 让外观随封面变化

<p align="center"><img src="docs/media/island.png" alt="黑色紧凑模式的封面、播放进度与紫色频谱" width="660"></p>

颜色可以取自专辑封面。液态玻璃可单独调整折射强度、模糊度和染色。若实时背景在某些显卡上出现异常，先关掉「实时背景」。[查看设置界面](docs/media/settings.png)

## 数据和控制范围

- 个人设置、日志与缓存默认在 `%APPDATA%\NeteaseFloat`。公开版不携带作者的账号、配置、封面或歌词缓存。
- 「音乐源与缓存」允许关闭联网获取歌词与封面。音频条使用 Windows 本机播放音频，实时玻璃会采样窗口下方的画面。
- 最小化时拖动进度的增强控制默认关闭。启用后客户端会开放本机调试接口，详见[使用说明](docs/GUIDE.md#control)。请勿将本机端口转发到外网。

## 从源码运行和打包

在 Windows x64 上打开 PowerShell，执行以下命令。安装组件与运行程序可以分开进行。

```powershell
git clone https://github.com/XiFan0823/NeteaseFloat.git
Set-Location NeteaseFloat
.\Start.cmd --setup
.\Start.cmd --check
.\Start.cmd
```

使用项目内的 Python 生成 Windows ZIP 和 SHA-256 校验文件。

```powershell
.\.runtime\tools\python.exe -I -B -X utf8 tools\build_release.py
```

输出在 `dist\`。更多信息见[开发和测试](docs/GUIDE.md#development)。反馈问题时请提供系统和客户端版本、复现步骤，先遮挡个人信息。

## 许可与致谢

© 2026 XiFan0823 · 项目代码按 [GNU GPL v3.0](LICENSE) 发布。字体、图标与依赖保留[各自许可及出处](THIRD_PARTY.md)。

这是独立开发的非官方桌面伴侣，与网易云音乐无隶属关系。截图和动画用程序实际界面渲染，歌曲《岛屿来信》、歌词、封面、桌面背景及频谱信号均为演示素材。
