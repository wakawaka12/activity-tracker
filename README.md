# ActivityTracker

> 把 Windows 上「你正在做什么」实时同步到 QQ 群。
> 本地活动采集 + 自建状态服务 + AstrBot 播报插件，**全链路零第三方依赖**。

<p>
<img alt="python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white">
<img alt="deps" src="https://img.shields.io/badge/dependencies-none-success">
<img alt="platform" src="https://img.shields.io/badge/platform-Windows-0078D4">
<img alt="license" src="https://img.shields.io/badge/license-MIT-blue">
</p>

---

## 这是什么

一套自托管的「活动状态广播」系统。本机跑一个轻量采集器记录你当前在用什么软件、
在听什么歌、有没有离开，通过自建 HTTP 服务汇总后，由 QQ 机器人播报到群里：

```
ご主人様 正在写代码
· 应用 code — main.py - Visual Studio Code
· 持续 47 分钟 · 同时在线 8 个
· 媒体 富士山下 - 陈奕迅
· 连续工作 1 小时 4 分 · 近 10 分钟切换 12 次

📅 今日概览（截至 23:31 · 首次活跃 22:26）
· 活跃 49 分钟 · 媒体 50 分钟（网易云音乐）
· 最多 写代码 21 分钟（43%）

📊 分类明细
· 写代码 21 分钟 · 浏览网页 19 分钟 · 用 AI 6 分钟 · 其他 3 分钟

🕐 最近动态
· 23:27 写代码（code）
· 23:28 浏览网页（msedge）
· 23:31 用 AI（msedge）
```

群友还能查询状态、发「加油」在你桌面弹通知、专注时 @ 你会被自动挡。

## 特性

- **三层活动模型**：焦点层（互斥计时）、并发层（可重叠）、媒体层（独立统计）
- **AFK 三判据**：键鼠空闲 **且** 无音频输出 **且** 非全屏，三者同时成立才判定离开
  —— 看视频、听歌、手柄玩游戏都不会被误判
- **并列可见检测**：分屏 / 多屏时识别「除了焦点窗口，你还看得见什么」（4×4 网格采样）
- **零依赖**：本地工具与服务端只用 Python 标准库，服务器上不用装任何东西
- **播报节流**：状态变化 / 离开回来 / 连续工作关怀 / 切窗口吐槽 / 每日战报，各有独立节流策略
- **卡片渲染**：事件类播报渲染成图片，无字体或缺少 Pillow 时自动退回纯文本
- **低开销**：CPU 2.5% 单核、内存 40 MB、焦点响应延迟 0.10 秒

## 架构

```
┌─────────────────────────── Windows ───────────────────────────┐
│  ActivityTracker.exe                                          │
│    ├─ Tracker 线程    焦点窗口 / 并发窗口 / 媒体播放 / AFK      │
│    ├─ Store           SQLite 五张时段表（跨重启累积）           │
│    └─ Reporter 线程   POST /report ↑   GET /poll ↓（长轮询）    │
└───────────────────────────────┬───────────────────────────────┘
                                │ HTTP
┌───────────────────────────────▼───────────────────────────────┐
│  state_server.py   :8765       零依赖标准库 http.server        │
│    ├─ 内存当前态 + SQLite 历史（status_log / event_log）        │
│    └─ /state /stats /events /poll /push /health               │
└───────────────────────────────┬───────────────────────────────┘
                                │ HTTP
┌───────────────────────────────▼───────────────────────────────┐
│  AstrBot 插件 astrbot_plugin_activity_tracker                  │
│    ├─ 轮询循环      拉状态 → 播报状态机 → 节流 → 发群            │
│    ├─ 指令          查询 / 排行 / 加油 / 开关播报               │
│    └─ 卡片渲染      Pillow（缺失时自动降级为文字）              │
└───────────────────────────────────────────────────────────────┘
```

## 快速开始

### 1. 状态服务（部署在能被本地和机器人同时访问的机器上）

```bash
python3 state_server.py --port 8765 --token 你的密钥 --db state.db
```

零依赖，宿主 Python 3.8+ 即可。建议用 systemd 常驻：

```ini
[Unit]
Description=ActivityTracker State Server
After=network.target

[Service]
ExecStart=/usr/bin/python3 /opt/activity/state_server.py \
          --port 8765 --token 你的密钥 --db /opt/activity/state.db --quiet
Restart=always

[Install]
WantedBy=multi-user.target
```

### 2. 本地采集器

```powershell
pip install pyinstaller
.\local\build_exe.ps1          # 打包成单文件 exe（会自动放到桌面）
```

运行后打开设置，填入 `服务器地址` 与 `Token`。也可以直接改配置文件
（`%APPDATA%\ActivityTracker\tracker_config.json`）：

```json
{
  "server": "http://your-server:8765",
  "token": "你的密钥",
  "afk_threshold": 300,
  "afk_ignore_audio": true,
  "side_enabled": true
}
```

### 3. AstrBot 插件

把 `astrbot_plugin/` 整个目录放进 AstrBot 的 `data/plugins/astrbot_plugin_activity_tracker/`，
在 WebUI 填 `server_url` 与 `server_token`，重启 AstrBot，然后在群里发：

```
/activity on
```

## 它识别什么

### 三层活动模型

| 层 | 含义 | 计时方式 |
|---|---|---|
| **焦点层** | 当前键盘焦点所在的窗口 | 互斥，总和 = 活跃时长 |
| **并发层** | 所有可见窗口（含最小化） | 可重叠，用于「同时在线 N 个」 |
| **媒体层** | 正在播放的音乐 / 视频 | 可重叠，**独立统计** |
| **并列可见** | 非焦点但真实可见的窗口（分屏 / 多屏） | 可重叠，4×4 网格 `WindowFromPoint` 采样 |

为什么媒体层要独立？因为「后台放歌 + 前台写代码」时，焦点层只会记成「写代码」，
音乐播放器窗口不是焦点就一分钟都拿不到。实测一整天里音乐只被记了 5 秒，
而实际播放了 51 分钟。

### 离开判定（AFK）

三个条件**同时成立**才判定离开：

1. 键鼠空闲超过阈值（`GetLastInputInfo`，默认 300 秒）
2. 没有音频输出（WASAPI peak meter）
3. 前台不是全屏

这样看视频、听歌、玩游戏都不会被误判成「人不在」。任一条件恢复即判定回来。

### 分类规则

分类优先看**窗口标题**，其次才看进程名：

```python
# 同样是 msedge，这三件事完全不同
"DeepSeek Harness - ..."          → ai / 用 AI
"..._哔哩哔哩_bilibili"            → media / 看视频
"GitHub - owner/repo"             → coding / 查资料
"新建标签页 - Microsoft Edge"      → browsing / 浏览网页
```

只按进程名分类会严重失真 —— 实测「浏览网页」这一项里有 44% 的时间
其实是在跟 AI 对话和看视频。

## 播报规则

| 类型 | 触发条件 | 节流 |
|---|---|---|
| 状态变化 | 状态持续 ≥5 分钟且类别在白名单内 | 间隔 ≥10 分钟，≤6 条/小时 |
| 离开 / 回来 | 离开 ≥15 分钟 | 回来时合并汇报离开了多久 |
| 番茄钟开始 / 完成 | 立即 | 无 |
| 连续工作关怀 | 连续工作 ≥3 小时 | 间隔 ≥1 小时 |
| 切窗口频繁 | 10 分钟内切换 ≥20 次 | 间隔 ≥30 分钟 |
| 每日战报 | 每天 22:00 | 一天一次 |

全部参数可在 WebUI 调整。事件类（番茄钟、每日战报）走卡片图片，日常提示走文字。

## 群指令

| 指令 | 权限 | 说明 |
|---|---|---|
| `/activity on` `/activity off` | 管理员 | 开关本群播报 |
| `/在干嘛` `/activity status` | 成员 | 查看当前在做什么（详细状态卡） |
| `/activity rank` | 成员 | 今日专注排行 |
| `/加油` | 成员 | 转达到本地桌面弹通知 |
| `/activity help` | 成员 | 帮助 |
| `/activity test` `/activity debug` | 管理员 | 测试播报 / 诊断连通性 |

> 指令必须带唤醒前缀 `/`（AstrBot 的 `wake_prefix` 配置）。

## 一些实现上的坑

写这个项目踩到的问题，都留了注释，供参考：

**统计时长不能用 `SUM(duration)`。** 本地每 30 秒上报一次心跳，携带的 `duration`
是「当前状态已持续多久」。直接累加会让长状态段被重复计算（高估 40%），
而短于上报间隔的状态段只有一条 `duration≈0` 的记录（完全漏算）。
正确做法是按**相邻两条上报的时间差**归属（`state_server.py` 的 `_gap_totals`）。

**切换次数不能用 `COUNT(*)`。** 同理，心跳会被当成「切换」——
10 分钟 20 条心跳就会误判成「切了 20 次窗口」。只统计类别真正变化的次数。

**离开时长要用事件对结算。** 离开期间本地不产生状态上报，
所以 `afk_today` 得由 afk/back 事件对算出来，而不是从状态记录里推。

**概览数字必须自洽。** 逐项 `fmt_duration` 独立取整会让「活跃 35 分钟」
和明细加起来 33 分钟对不上。改用**最大余数法**分配分钟数。

**AFK 起点应该回填。** 判定离开时，真实的离开起点是「最后一次输入的时刻」
（`now - idle`），而不是检测到的那一刻 —— 否则每次离开都少算一个阈值时长。

**部署脚本要幂等。** 早期版本的部署脚本每次重新生成 token，导致所有客户端 401；
`systemctl enable --now` 对**已在运行**的服务不会重启，改了代码也不生效。

## 与 ActivityWatch 的差异

[ActivityWatch](https://activitywatch.net) 是这个领域最成熟的开源实现，
本项目的设计参考了它（尤其是「分类在查询期用 app+title 正则匹配」这一思路）。
主要差异：

| | ActivityWatch | 本项目 |
|---|---|---|
| 数据模型 | 区间事件 + 服务端心跳合并 | 快照 + 相邻上报时间差 |
| AFK 判定 | 仅键鼠空闲 | 键鼠 + 音频 + 全屏 三判据 |
| 多显示器 / 分屏 | 未实现 | 并列可见窗口检测 |
| 媒体统计 | 第三方 watcher | 内置媒体层 |
| 部署 | 客户端 + 服务端双端安装 | 单 exe + 一个脚本 |

## 开发

```bash
# 状态服务自检（进程内起服务，跑完即退）
python _build/test_server_stats.py

# 播报状态机纯逻辑单测
python _build/test_broadcast.py

# 插件集成测试（astrbot stub + 进程内服务）
python _build/test_plugin_integration.py

# 分类规则测试
python _build/test_classify.py
```

## 开源协议

[MIT](LICENSE)

## 致谢

- [ActivityWatch](https://github.com/ActivityWatch/activitywatch) —— 活动追踪领域的设计参考
- [AstrBot](https://github.com/Soulter/AstrBot) —— QQ 机器人框架
- [MiSans](https://hyperos.mi.com/font/) —— 卡片渲染字体
