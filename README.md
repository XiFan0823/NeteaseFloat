<div align="center">

# NeteaseFloat · 网易云灵动岛

在 Windows 桌面上看同步歌词，右键展开播放面板，切歌或拖动进度。开启液态玻璃，桌面景色会透过灵动岛。

**[下载 Windows x64 版](https://github.com/XiFan0823/NeteaseFloat/releases/latest)**　·　[效果展示](https://xifan0823.github.io/NeteaseFloat/)　·　[安装与设置](docs/GUIDE.md)　·　[更新记录](CHANGELOG.md)

<img src="docs/media/glass.png" alt="液态玻璃灵动岛透出海岸壁纸上的晚霞与山影，显示封面、歌词和音频条" width="960">

</div>

## 三步开始

适用于 Windows 10 和 11 x64，建议使用 Windows 11。歌曲由本机的网易云音乐桌面客户端播放。

1. 登录网易云音乐桌面版，先播放一首歌。
2. 从 [Releases](https://github.com/XiFan0823/NeteaseFloat/releases/latest) 下载以 **windows-x64.zip** 结尾的发行包。把整个文件夹解压到本机可写目录，例如 `D:\Apps\NeteaseFloat`。
3. 双击 **Start.cmd**。首次启动会联网下载并校验所需组件，请保留命令窗口直到完成。以后直接双击同一个文件。

无需预装 Python 或 Node.js，常规安装无需管理员权限。下载中断后可重新运行 `Start.cmd` 继续安装。[查看安装说明与常见问题](docs/GUIDE.md#faq)

## 显示独立歌词

右键系统托盘里的 NeteaseFloat 图标，打开 **设置 → 独立歌词窗**，勾选「显示独立歌词窗」。它可以跟随灵动岛，也能自由摆放。有译文时，第二行显示译文。没有译文时，第二行预告下一句。

<p align="center"><img src="docs/media/lyrics.webp" alt="逐行上推时，下一句歌词从第二行升到第一行并逐渐放大" width="660"></p>

在 **换句动画** 里选择「换句方式」，再调「换句时长」（80–1500 毫秒）。点击「应用」后，从下一次换句开始生效。

| 换句方式 | 画面变化 |
| --- | --- |
| 整组淡入淡出 | 两行一起短距离上移，上一组渐隐，下一组渐显。 |
| 逐行上推 | 预告的下一句向上移动并放大。遇到双语歌词，原文与译文成组滚动。 |

在设置窗口按 **Ctrl + F**，搜索「换句方式」或「换句时长」即可定位。[查看独立歌词窗设置](docs/media/settings.png) · [调整动画速度](docs/GUIDE.md#lyrics)

## 控制播放

<p align="center"><img src="docs/media/panel.png" alt="展开面板中的播放进度、上一首、暂停、下一首和设置" width="560"></p>

| 想做什么 | 怎么操作 |
| --- | --- |
| 展开或收起播放面板 | 右键灵动岛展开，再右键面板收起 |
| 移动或缩放 | 解锁后左键拖动，按住 Ctrl 滚动滚轮调整大小 |
| 调整透明度 | 滚轮调整背景，按住 Shift 滚动滚轮调整整个窗口 |
| 播放、暂停或切歌 | 鼠标移到岛上，按 ↑ 播放或暂停，← 上一首，→ 下一首 |
| 暂停时只留时钟 | 在「暂停显示」开启「暂停后收起灵动岛」，将「收起后宽度」设为正值，勾选「显示时钟」 |
| 自定义按键 | 在「播放控制与热键」选择控制方式并设置按键 |

## 调整外观

<p align="center"><img src="docs/media/island.png" alt="深色灵动岛显示专辑封面、播放进度与紫色音频条" width="660"></p>

在 **设置 → 灵动岛** 里勾选「显示背景」，再勾选「启用液态玻璃」。用「折射与高光」调节玻璃边缘，用「背景模糊度」控制能透过玻璃看清多少细节。开启「跟随封面取色」后，强调色会随歌曲切换。

## 数据和控制范围

- 个人设置、日志与缓存保存在 `%APPDATA%\NeteaseFloat`。可在「音乐源与缓存」关闭「联网获取歌词与封面」。
- 音频条根据本机的播放音频变化。液态玻璃需要采样窗口下方的画面，关闭「实时更新背景」会切换到兼容采样。若不希望采样，请关闭液态玻璃。
- 「最小化时允许调进度」需手动开启。它会让客户端开放本机调试接口，详见[播放控制说明](docs/GUIDE.md#control)。请勿将本机端口转发到外网。

## 从源码运行和打包

在 Windows x64 上打开 PowerShell，执行以下命令。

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

输出在 `dist\`。更多信息见[开发和测试](docs/GUIDE.md#development)。[反馈问题](https://github.com/XiFan0823/NeteaseFloat/issues)时请附上系统版本、客户端版本和复现步骤，并遮挡个人信息。

## 许可与致谢

© 2026 XiFan0823 · 项目代码按 [GNU GPL v3.0](LICENSE) 发布。字体、图标与依赖保留[各自许可及出处](THIRD_PARTY.md)。

NeteaseFloat 是独立开发的非官方桌面伴侣，与网易云音乐无隶属关系。截图和动画由程序实际渲染，歌曲《岛屿来信》、歌词、封面、桌面背景及频谱信号均为演示素材。
