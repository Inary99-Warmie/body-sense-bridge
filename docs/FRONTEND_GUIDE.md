# 前端接入指南（Operit / Webhook / 通用 Intent / 纯文件）

`body-sense-bridge` 的核心只负责“读手环 + 算基线 + 判断变化”。后半段的“唤醒谁、怎么唤醒”，完全由 `config.json` 里的 `wake_mode` 控制。

---

## 1. Operit 接入（`wake_mode: "operit_intent"`，已真机实测）

这是目前零成本最省心的接法。无需在 Operit 里开定时任务去轮询文件，直接通过 Operit 内置的 `ExternalChatReceiver` 后台广播（`com.ai.assistance.operit.EXTERNAL_CHAT`）将事件送进当前会话或指定分组。

### `config.json` 配置
```json
{
  "wake_mode": "operit_intent",
  "operit": {
    "package": "com.ai.assistance.operit",
    "chat_id": "",
    "group": "",
    "show_floating": false,
    "timeout_ms": 60000
  }
}
```
- `chat_id` 与 `group` 都留空时，默认直达你当前正在对话的活跃会话。
- 如希望将身体状态消息隔离到单独分组（例如 `"身体状态"`），填写 `"group": "身体状态"` 即可（不存在时会自动创建）。

### 建议给 Operit 里的 AI 约定一段规则（可存进人设/记忆）
1. 停用之前任何定时读取身体状态文件的巡检任务，改为等待 `[身体感知唤醒]` 被动唤醒，省下无效 Token。
2. 当收到 `[身体感知唤醒]` 时，**直接自然回复即可**——若手机和小米运动健康开启了 Operit 通知转发，你的回复本身就会触发系统通知并震动手环，**请勿调用 `set_reminder` 创建系统日历或日程弹窗**。
3. 当唤醒里注明“当前为夜间/静默事件”时，仅记录知晓即可，不要发出提示音或震动提醒。
4. 平时只有在早安、对方表示身体不适、或主动问起时，才按需读取 `/sdcard/body-sense-bridge/state.json`，无需每轮对话都读文件。

> 备选：`wake_mode: "operit_workflow"` 会发送 `com.ai.assistance.operit.TRIGGER_WORKFLOW` 广播并附带 `event`、`message`、`state_file`、`alert_file` 参数，适合你在 Operit 内部自建了复杂工作流节点时使用。

---

## 2. 通用 Webhook 接入（`wake_mode: "webhook"`）

当检测到身体变化或异常时，前哨会向配置的 URL 发送一个标准 HTTP POST JSON 请求。适合：
- **SillyTavern（酒馆）**：跑在 Termux 或电脑上的酒馆扩展 / 中转 Webhook 接收端。
- **Aru Host / 自建 Agent 后端**：接收身体事件推送后主动给对应对话注入系统消息或触发客户端通知。
- **n8n / Home Assistant / 飞书 / Telegram / Bark Bot**：直接把身体状态接入家庭自动化或个人机器人。

### `config.json` 配置
```json
{
  "wake_mode": "webhook",
  "webhook": {
    "url": "http://127.0.0.1:8000/api/body-sense",
    "headers": {
      "Authorization": "Bearer YOUR_LOCAL_TOKEN"
    },
    "include_state": false,
    "timeout_seconds": 15
  }
}
```

### 请求体格式（JSON）
```json
{
  "schema": 2,
  "source": "body-sense-bridge",
  "timestamp": "2026-11-29T08:30:12+08:00",
  "message": "[身体感知唤醒]\n- 你醒啦：昨晚 01:30 入睡，08:30 醒来...",
  "quiet": false,
  "events": [
    {
      "reason": "wake_up",
      "priority": "normal",
      "quiet": false,
      "message": "你醒啦：昨晚 01:30 入睡，08:30 醒来..."
    }
  ]
}
```
若设 `"include_state": true`，请求体还会额外附带完整的 `"state"` 对象。

---

## 3. 通用安卓 Intent 模板（`wake_mode: "android_intent"`）

适合支持 External Automation Intent API 的端侧 Agent 客户端（例如基于 RikkaHub 的 Agent 分支、Aru 端侧自动化接入、或 Tasker / MacroDroid）。

### `config.json` 配置
```json
{
  "wake_mode": "android_intent",
  "android_intent": {
    "action": "目标应用的Intent_Action",
    "package": "目标应用的包名",
    "component": "",
    "extras": {
      "message": "{message}",
      "event": "{reason}",
      "state_file": "{state_file}",
      "alert_file": "{alert_file}",
      "timestamp": "{timestamp}"
    }
  }
}
```
支持占位符：`{message}`、`{reason}`、`{state_file}`、`{alert_file}`、`{timestamp}`；布尔值和整数类型的 extra 也会自动按 `--ez` / `--ei` 传递。

---

## 4. 纯文件快照模式（`wake_mode: "file_only"`）

如果你的前端完全不开放广播或 Webhook，可以把 `wake_mode` 设为 `"file_only"`：
- 前哨照常每 15 分钟更新 `state.json`（含今日心率/血氧/压力极值、昨晚睡眠分期、运动记录、天气和基线）、`baseline.json` 与 `alert.json`。
- 重要告警（`priority == "high"` 且非静默时段）可由 `Termux:API` 发本地系统通知。
- 你随时可以让支持本地文件读取的 AI 读取 `state.json` 来了解最近身体状况。

---

## 5. 双向交互：让 AI 主动“轻敲你的手腕”（AI → 手环）

除了手环变化唤醒 AI，前哨还内置了两项反向交互能力，默认关闭、可在 `config.json` 按需开启（如使用 `Termux:API` 推送，请在小米运动健康“消息通知”中勾选放行 **Termux:API**）：

### ① 下行震动手环接口（`notify_server` & `poll.py ping`）
在 `config.json` 中启用：
```json
{
  "notify_server": {
    "enabled": true,
    "host": "127.0.0.1",
    "port": 18765,
    "token": "请换成你自己的随机口令"
  }
}
```
- **任意本地或局域网 AI 前端**（如 Operit、SillyTavern、Aru Host、或桌面端 Agent）只要向 `http://手机IP:18765/ping` 发送：
  ```json
  {"title": "小助手", "message": "忙完了吗，记得喝口水"}
  ```
  （请求头带 `X-Bridge-Token: 你的口令`），手环便会震动亮屏弹出这句话。
- 本机脚本或支持命令行工具的前端也可直接执行：`python poll.py ping "想说的话"`。
- 同端口还提供静默记录端点：`POST /presence`（写入 `presence.md` 不震动）和 `POST /heartbeat`（更新 `last_chat.json` 对话时间），同样使用 `X-Bridge-Token` 鉴权；命令行对应 `python poll.py presence "..."` 与 `python poll.py chat-mark`。
- **睡眠防吵保护**：处于 `quiet_hours` 或已推演出夜间入睡且尚未醒来时，普通请求会自动返回 `{"deferred": true}` 温柔拦截，防止半夜震醒（传 `"force": true` 可例外穿透）。
- **安全护栏**：绑定非 `127.0.0.1` 地址时必须设置 `token`，否则脚本会自动强制退回本机监听。

### ② 随机想念窗口（`random_checkin`）
如果不希望花钱开高频定时巡游，又想让手机端的 AI 偶尔在白天主动挑随机时间找你说句话：
```json
{
  "random_checkin": {
    "enabled": true,
    "daily_count": 2,
    "window_start": "10:00",
    "window_end": "22:00",
    "min_gap_hours": 3
  }
}
```
每天会在白天窗口内随机生成几个飘忽时点，温和触发一次带 `[SILENT]` 退出选项的自由唤醒——AI 觉得有话想说时可以直接回复震动你手环，不想打扰时回 `[SILENT]` 即可，既有人味又极省 Token。

### ③ “我来过”守夜留痕（`presence.md`）与互动间隙感知
- **守夜留痕**：状态目录会自动维护 `presence.md`。夜间静默事件和白天随机窗口唤醒时，提示词都会明确告诉 AI：若决定不打扰只回 `[SILENT]`，可先向 `presence.md` 追加一句带时间戳的短句（`- YYYY-MM-DD HH:MM | ...`），次日你随时可翻看，AI 下次唤醒也能读到 `recent_presence`。
- **互动间隙**：脚本自动记录每次有声唤醒时间，并优先读取状态目录下的 `last_chat.json`（AI 或前端真开口聊天时可写入 `{"last_chat_at": "..."}`）。唤醒消息会带上“距上次真实对话 / 有声唤醒已过 X 小时 Y 分”。

---

## `state.json` 字段速览（Schema v2）

- `updated_at`：最新同步时间
- `heart_rate`：`bpm`, `timestamp`, `age_minutes`, `sample_type`, `resting_bpm_today`, `today_min`, `today_max`, `today_avg`
- `spo2`：`value`, `timestamp`, `age_minutes`, `today_min`, `today_max`
- `stress`：`value`, `level`, `timestamp`, `age_minutes`, `today_avg`, `today_max`
- `sleep_last_night`：`sleep_id`, `start_at`, `end_at`, `duration_minutes`, `time_asleep_minutes`, `sleep_score`, `stages` (`deep`, `light`, `rem`), 以及 `process`（逐段分期时间轴 `timeline`、`awake_count`、`sleep_efficiency`、`avg_breath`、`hrv`、`spo2_curve`、`spo2_dips`、`hr_segments` 与文字摘要 `narrative`）
- `naps_today`：今日小睡列表
- `today_activity`：`steps`, `distance_m`, `active_kcal`, `total_kcal`, `floors`, `active_minutes`
- `workouts_today`：今日锻炼详情列表
- `abnormal_heart_rate_today`：今日异常心搏事件列表
- `body_measurement_latest`：最近 7 天最新体测
- `menstruation`：如云端支持则返回最近女性健康记录，否则为 `null`
- `weather`：如开启天气则返回 `city`, `condition`, `is_rainy`, `temp_c`, `feels_like_c`, `humidity`, `wind_kmh`, `today_min_c`, `today_max_c`, `precip_prob_max`
- `baseline`：个人静息心率均值、典型入睡/醒来时间、日步数中位数与就绪状态 `ready`
- `interaction`：`last_chat_at`, `gap_since_chat`, `last_vocal_wake_at`, `gap_since_vocal_wake`
- `recent_presence`：最近 3 条 `presence.md` 守夜留痕
- `recent_events`：最近 8 条已触发的状态变化摘要
