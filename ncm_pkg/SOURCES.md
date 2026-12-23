# 技术来源与兼容性

实现参考以下开源项目对网易云桌面版的观察，代码是为此控制台编写的精简实现：

- [cloudmusic-desktop-mcp](https://github.com/Seraph310/cloudmusic-desktop-mcp)：本机 CDP 控制通道与客户端状态读取思路，MIT 许可。
- [ncm-orpheus](https://github.com/SUPERtongmeng/ncm-orpheus)：网易云 3.x 的状态、播放动作及客户端歌词接口定位思路，MIT 许可。
- [loopback-capture](https://github.com/WerdoxDev/loopback-capture)：按进程树采集 Windows 音频的 Node 原生组件，MIT 许可；首次启动时下载 `4.0.0` 并保留许可证。
- [Microsoft Application loopback audio capture](https://learn.microsoft.com/en-us/samples/microsoft/windows-classic-samples/applicationloopbackaudio-sample/)：Windows 进程级回环采集的官方说明。

进度读取和跳转使用网易云自身的界面滑杆：读取其当前值，通过本机调试协议在滑杆对应位置发出鼠标事件。相比仅按时间估算，这能反映用户在网易云内直接拖动后的结果。

网易云内部结构和界面可能随版本变化。本包已在 `3.1.28.205001` 实测；不要把这一版本的结果视为其他版本的保证。
