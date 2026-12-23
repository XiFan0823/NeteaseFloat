# 本机 HTTP 接口

基址：`http://127.0.0.1:17866`。只监听本机。所有时间单位均为**毫秒**。只支持单个网易云实例。Node.js、Python、PowerShell 等本机客户端可直接调用；浏览器页面只允许同源写入。

## `GET /api/health`

成功：HTTP 200，`{"ready":true,"version":"1.0","client":"NetEase Cloud Music"}`。客户端未打开调试接口：HTTP 503，`{"ready":false,"error":"..."}`。

## `GET /api/state`

返回当前快照。示例：

```json
{
  "id": 5101,
  "title": "岛屿来信",
  "artist": "NeteaseFloat Demo",
  "cover": "https://p3.music.126.net/example.jpg",
  "durationMs": 238000,
  "positionMs": 65926,
  "playing": false,
  "observedAt": 1793480000000,
  "lyrics": [{"ms": 22208, "text": "把晚霞折进信封", "translation": ""}]
}
```

`id` 是歌曲 ID，未播放时可能为 `null`。`cover` 是图片 URL，可能为空。`lyrics` 按时间排序；无歌词时为 `[]`。`observedAt` 是服务端读取快照的 Unix 毫秒时间戳。进度来自客户端界面的实际滑杆，读取精度取决于客户端更新频率。网页在两次读取间按播放状态平滑显示。

`GET /api/state?lyrics=0` 省略 `lyrics` 字段，适合高频轮询。歌词只在切歌时获取一次，通常每 500–1000 毫秒轮询一次状态即可。

## `POST /api/control`

请求头 `Content-Type: application/json`。请求体只能使用下列操作：

| 请求体 | 效果 |
| --- | --- |
| `{"action":"play"}` | 继续播放 |
| `{"action":"pause"}` | 暂停 |
| `{"action":"next"}` | 下一首 |
| `{"action":"previous"}` | 上一首 |
| `{"action":"seek","ms":65000}` | 跳到 65 秒 |

成功返回 HTTP 200、`{"ok":true}`。调用后建议再读一次 `/api/state` 确认实际结果；版权、网络和客户端状态可能影响播放。`seek.ms` 必须在 `0` 到当前歌曲 `durationMs` 之间。

错误返回 JSON `{"error":"说明"}`，常见状态码：403（不允许的网页来源）、404（未知路径）、503（网易云未连接、接口变化或无效操作）。

```powershell
Invoke-RestMethod http://127.0.0.1:17866/api/state
Invoke-RestMethod http://127.0.0.1:17866/api/control -Method Post -ContentType 'application/json' -Body '{"action":"pause"}'
```

本机服务**不提供账户、Cookie、文件或任意代码执行接口**。不要将两个端口通过代理、端口转发或防火墙规则暴露给其他设备。

## `GET /api/audio`

返回只来自网易云主进程及其子进程的音频频段强度：

```json
{"available":true,"source":"cloudmusic.exe","pid":11260,"levels":[0.19,0.25,0.26,0.22,0.18,0.15,0.13,0.06,0.03,0.02,0.01,0.01],"observedAt":1793473888721}
```

`levels` 包含 12 个从低频到高频的强度值，范围为 0–1。暂停或静音时可以全为 0。首次请求或空闲后恢复时，若 `available:false` 且 `pending:true`，表示正在连接网易云的采集流，可以在约 30–50 毫秒后再读。`pending:false` 且尚不可用时，可查看 `error` 并降低重试频率。正常播放时建议每 50–100 毫秒读取一次。可嵌入的音频条页面位于 `GET /audio-bar`。
