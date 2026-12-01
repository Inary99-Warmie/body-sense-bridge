# body-sense-bridge

**让你的手环健康数据与本地天气变成 AI 伴侣 / 助手的真实身体感知——不抢蓝牙、不破坏官方 App、零定时巡游烧 Token。**

`body-sense-bridge` 是一个跑在安卓 **Termux** 里的轻量级本地身体感知前哨：它每 15 分钟悄悄同步一次你的可穿戴设备健康状态与本地天气，**在手机本地零成本完成状态变化和异常检测**，只有当真正有事发生（如早上醒来、夜里入睡、运动完成、步数跃升、压力/血氧/心率异常、转雨降温）时，才通过你选择的插座唤醒你的 AI 前端。

---

## 核心特点

- **不丢官方 App**：不折腾手环刷机或抢占蓝牙连接，手环照旧连在**小米运动健康**上使用。
- **不烧巡游 Token**：不再让 AI 定时任务每隔半小时去翻一次文件；平平稳稳时脚本安静睡觉，一分钱模型额度都不花。
- **全本地零中继**：登录凭据（`keyring.json`）只存在 Termux 私有目录（`chmod 600`），绝不进入 `/sdcard`、绝不发往任何第三方中继服务器。
- **多前端插座解耦**：
  - `operit_intent`（**已真机实测跑通**）：直接通过 `EXTERNAL_CHAT` 后台唤醒 [Operit](https://github.com/AAswordman/Operit)，不卡在输入框，回复后可经官方通知转发震动手环。
  - `webhook`（标准 HTTP POST）：对接 SillyTavern（Termux/PC 酒馆插件）、Aru Host、n8n、Home Assistant 或自建服务端。
  - `android_intent`（通用 Intent 模板）：适配支持外部自动化 Intent 的前端（如 RikkaHub / Aru Agent、Tasker、MacroDroid）。
  - `file_only`（纯文件快照）：将结构化结论写入共享目录 `state.json`，任意能读文件的 AI 工具按需查看即可。
  - **双向轻敲手腕（可选，AI → 手环）**：开启本地 `notify_server`（HTTP `/ping` + `X-Bridge-Token` 鉴权）或命令行 `poll.py ping`，让 AI 在平时也可以主动通过 `Termux:API` 通知让手环震动一下（夜间自动尊重静默免打扰）。

---

## 数据与触发能力

```
手环 ─(蓝牙)→ 小米运动健康 ─(官方同步)→ 小米健康云
                                          ↓ 每 15 分钟轮询一次（不调用任何 LLM）
                                  Termux 前哨 (poll.py)
                                    ├─ state.json / alert.json（共享目录，仅结论）
                                    ├─ 7 天静息心率 & 作息基线（baseline.json）
                                    └─ 仅在变化/异常时触发 ↓
                         [ operit_intent | webhook | android_intent | file_only ]
```

目前已覆盖维度：
- **心率**（最新采样、今日静息心率、今日最高/最低/均值、持续偏高/偏低检测）
- **睡眠与夜间过程曲线**（入睡/醒来时间、睡眠得分、深睡/浅睡/REM 分期、午睡小睡；并整合云端逐段分期时间轴 `timeline`、中途清醒次数、睡眠效率、呼吸率、夜间 HRV、睡期逐 10 分钟血氧波动轨迹与分段心率区间）
- **夜间作息推演**（夜间步数持续静止 + 平稳心率时，自动打上 `quiet: true` 静默唤醒，提醒 AI 不要震动吵醒你；凌晨清醒陪伴）
- **活动与锻炼**（今日步数/距离/卡路里、单次运动记录 `workouts_today`、短时步数明显跃升、步数里程碑）
- **血氧与压力**（最新与今日极值、偏低/偏高提醒）
- **异常心搏事件**（最高优先级唤醒）与**体测记录**
- **女性健康（可选非侵入探测）**：复用现有会话尝试读取云端经期记录，接口不支持则自动跳过
- **本地天气（可选，Open-Meteo）**：免账号、免 API Key、无需开 GPS；支持随早安/出门推送天气，并在白天转雨或骤降降温时主动提醒
- **随机轻问候、守夜留痕与双向轻敲手腕（可选）**：支持设定白天随机想念窗口（`random_checkin`）、静默守护时在 `presence.md` 留下带时间戳的“我来过”痕迹、唤醒携带距上次互动/唤醒的时间间隙，以及通过本地 `notify_server`（`HTTP /ping`）或 `poll.py ping` 由 AI 主动轻敲手腕（见 [FRONTEND_GUIDE.md](docs/FRONTEND_GUIDE.md) 第 5 节）

---

## 平台与设备支持边界

- **手机全本地独立运行（零电脑、零服务器）**：**仅支持 Android**（依赖 Termux 后台常驻、共享存储与跨应用 Intent）。
- **iOS / 桌面用户**：`poll.py` 本体为纯 Python，可在家里的常开电脑、NAS 或树莓派上运行，并通过 `webhook` 模式将事件推送到你的通知渠道或桌面前端；不支持在 iPhone 本地后台常驻。
- **硬件要求**：绑定在**小米运动健康（Mi Fitness）**官方 App 中的小米手环/手表（不适用于仅使用旧版 Zepp Life 的设备）。

---

## 前端接入实测状态

| 模式 (`wake_mode`) | 适用前端 | 当前状态 |
|---|---|---|
| `operit_intent` | Operit (`EXTERNAL_CHAT`) | **已真机实测通过**（含后台直达会话与小米手环通知震动） |
| `operit_workflow` | Operit (`TRIGGER_WORKFLOW`) | 已实现并做本地参数单测，待按具体工作流联调 |
| `webhook` | SillyTavern / Aru Host / n8n / 自建服务 | 已实现并做本地 HTTP 联调单测，欢迎社区真机反馈 |
| `android_intent` | RikkaHub / Aru Agent / Tasker / MacroDroid | 已实现模板化构造并做单测，待对应端实测验证 |
| `file_only` | 任意可读本地文件的 AI App | 通用基础模式，开箱可用 |

---

## 快速开始

1. 详细安装步骤请看 **[手机端部署指南 (DEPLOY.md)](docs/DEPLOY.md)**。
2. 不同 AI 前端接法与提示词模板请看 **[前端接入指南 (FRONTEND_GUIDE.md)](docs/FRONTEND_GUIDE.md)**。

```bash
# Termux 一键安装
bash bootstrap.sh

# 本人通过手机浏览器点击确认登录小米账号
~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py login

# 五项自检 + 测试唤醒 + 启动常驻
~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py doctor
~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py test-wake
bash ~/body-sense-bridge/run.sh
```

---

## 安全、隐私与风险声明

1. **防风控红线**：本工具通过非官方小米健康云接口同步数据。请**仅通过 `poll.py login` 弹出手机浏览器由本人确认登录**，切勿自动填密码，也不要把 `poll_interval_minutes` 改到 5 分钟以下高频刷接口（脚本已内置最低 5 分钟钳制）。
2. **凭据隔离**：`keyring.json` 仅保留在 Termux 私有目录（`~/body-sense-bridge/`），权限为 `600`，不要将其拷贝到 `/sdcard` 或发进聊天。
3. **非医疗用途**：手环数据受佩戴松紧、采样频率及 App 上云延迟（通常 10～30 分钟，息屏长时间未打开 App 时可能更久）影响，**仅供生活陪伴与日常参考，严禁用于医疗诊断或急救判断**。

---

## 开源许可与署名

- **联合制作**：金鱼蓝（Inary） × 暖永恒（Warmie）
- 本项目原创代码与文档基于 [MIT License](LICENSE) 开源。
- 第三方依赖与集成来源详见 [THIRD_PARTY.md](THIRD_PARTY.md)。
