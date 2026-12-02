# 安卓手机端部署指南（Termux）

本指南带你从零在安卓手机上把 `body-sense-bridge` 跑起来。全程只操作你自己的手机，不经过任何电脑或第三方云端中继。

---

## 一、准备 App

请提前装好以下两个终端应用（注意来源必须一致）：

1. **Termux**（终端本体）：从 [F-Droid](https://f-droid.org/) 或 [GitHub Releases](https://github.com/termux/termux-app/releases) 下载安装。
2. **Termux:API**（可选但推荐，用来在登录过期或重要预警时弹本地通知）：**必须与 Termux 来自同一渠道**（同为 F-Droid 或同为 GitHub Releases），否则签名不一致无法通信。

> ⚠️ 请不要使用 Google Play 上的旧版 Termux，它已长期停止维护且无法正常安装现代 Python 依赖。

---

## 二、手机权限与省电保活（各品牌安卓必看）

安卓后台杀进程是前哨停摆的头号原因，请务必对以下核心 App 做好后台保活放行：

1. **小米运动健康**（最容易漏！它一旦被系统冻住，手环数据就上不去云端，通知也转发不到手环）
2. **你的 AI 前端 App**（如 Operit）
3. **Termux**
4. **Termux:API**
5. **如果你常开 VPN / 代理软件（如 Clash / v2ray 等）**：**务必把它也一起加入省电无限制与后台锁卡！** 否则夜间手机进入 Doze 深度休眠时，系统虽放行了 Termux，却会掐断代理软件的出网，导致全手机（包括 Termux 和 AI 前端）半夜集体断联，直到早上亮屏才恢复。

不同品牌手机菜单名字略有差异，按对应系统找“电池不限 + 允许自启动 + 后台锁卡”即可：

- **小米 / 红米（澎湃OS / MIUI）**：`应用信息 → 省电策略` 选 **无限制**，打开 **自启动**；在多任务卡片页长按点 **🔒 锁定**。
- **华为 / 荣耀（HarmonyOS / MagicOS）**：`设置 → 应用 → 应用启动管理`，找到这几个应用关闭 **自动管理**，手动打开 **允许自启动 / 允许关联启动 / 允许后台活动**；多任务卡片下拉（或点锁图标）锁定。
- **OPPO / 一加 / 真我（ColorOS）**：`应用管理 → 耗电管理` 开启 **允许完全后台行为 / 允许后台运行**，打开 **自启动** 并在多任务锁定卡片。
- **vivo / iQOO（OriginOS）**：`应用与权限 / 电池 → 后台耗电管理` 设为 **允许后台高耗电**，开启 **自启动** 并在多任务锁定卡片。
- **三星 / 原生及类原生安卓**：`应用信息 → 电池` 设为 **不受限制（Unrestricted）**。

---

## 三、安装前哨脚本

1. 打开一次 **Termux** 等待初始化出现 `$` 提示符，然后授予共享存储访问权限（只用于写入 `state.json` 等状态快照）：
   ```bash
   termux-setup-storage
   ```
2. 把本仓库的 `termux/` 文件夹整个放到手机 `Download/body-sense-bridge/`（或直接 `git clone` 本仓库到手机）。
3. 进入目录并运行一键安装：
   ```bash
   cd ~/storage/downloads/body-sense-bridge/termux
   bash bootstrap.sh
   ```
   > 首次安装如遇到没有预编译 `python-pydantic` 包的情况，会自动在手机端编译 Rust 依赖（约 10～20 分钟），期间保持屏幕不关闭或插着电源即可。

---

## 四、配置与本人登录

1. **按需调整 `~/body-sense-bridge/config.json`**：
   ```bash
   nano ~/body-sense-bridge/config.json
   ```
   - `user_name`：前哨唤醒消息里对你的称呼（默认 `"你"`）。
   - `wake_mode`：默认 `"operit_intent"`；支持 `"operit_intent"` / `"operit_workflow"` / `"android_intent"` / `"webhook"` / `"file_only"`。
   - `weather`：如需开启本地天气，将 `enabled` 改为 `true`，`city` 填你的城市名（如 `"Shanghai"` 或 `"杭州"`），无需任何 API Key。

2. **本人确认登录小米账号**：
   ```bash
   ~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py login
   ```
   命令会自动弹出手机浏览器进入小米官方确认页面，由**你本人登录并点击「确认并登录」**。成功后凭据将自动锁进 `~/body-sense-bridge/keyring.json`（仅本应用私有可读，`chmod 600`）。

---

## 五、体检、测试与启动

```bash
# 1. 运行五项健康体检
~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py doctor

# 2. 先手动同步一轮验证数据
~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py once

# 3. 发送测试唤醒，确认前端收到（如有开启通知转发，可验证手环震动）
~/body-sense-bridge/venv/bin/python ~/body-sense-bridge/poll.py test-wake

# 4. 启动常驻轮询（持有 wake-lock）
bash ~/body-sense-bridge/run.sh
```

---

## 六、关于小米手环通知震动与勿扰模式（避坑说明）

如果你想让 AI 在唤醒回复时顺便震一下你的手环：
1. 进入 **小米运动健康 App → 设备 → 通知设置 / 消息通知**，勾选打开你的 **AI 前端 App（如 Operit）**；如果启用了 `notify_server` / `poll.py ping` 主动敲手腕，请把 **`Termux:API`** 也一并勾上。
2. **关于系统勿扰模式（不同品牌差异较大）**：
   - **支持单应用白名单的系统**（如原生安卓、部分机型）：如果系统勿扰里提供“允许打扰的应用”，直接把 AI 前端放进白名单即可。
   - **砍掉了第三方应用勿扰白名单的系统**（例如小米澎湃OS，或部分深度定制系统）：只要开着手动勿扰，所有第三方 App 的通知都会被拦截，手环也不会震。**建议做法**：白天不要开全天勿扰，只留**夜间定时勿扰**（比如 `00:00 - 09:00`）；如果白天不想被无关软件吵到，只需在小米运动健康的“消息通知”里**只勾选你的 AI 前端和必要联系人**即可，手腕一样清净。
   - 夜间休息时，前哨本身在 `quiet_hours`（默认 `23:00 - 07:30`）与推演入睡事件中都会附上 `quiet: true` 静默提示，防止 AI 在你睡着后发提醒吵醒你。

---

## 常见问题

- **为什么每天半夜（例如 00:30～07:30）连续报 `ConnectError`，甚至日志时间隔了 1 小时才跳一次，早上亮屏又自己好了？**
  常见是两处叠加导致的，**几乎所有安卓品牌都会遇到**：
  1. **系统级“夜间休眠/睡眠待机省电”把网络和后台一起冻住了**：手机半夜长时间静止不动后，厂商电源管家会绕过 `wake-lock` 和常规白名单，直接挂起后台进程或息屏断网。请进入系统电池设置关闭此类开关——例如：
     - 小米/澎湃 OS：`设置 → 省电与电池 → 更多电池功能 → 夜间休眠省电`（关闭）
     - OPPO/一加/真我：`电池 → 更多设置 → 睡眠待机优化`（关闭）
     - 华为/荣耀：`电池 → 更多电池设置 → 休眠时始终保持网络连接`（开启）
     - vivo/iQOO：`电池 → 后台耗电管理` 允许高耗电并关闭夜间深度休眠省电
     - 三星/原生安卓：`电池 → 后台使用限制` 取消自动休眠未用应用，关闭“自适应电池”对相关应用的限制
  2. **长期挂着的 VPN / 代理软件没放进省电白名单**：进入深度休眠后，代理软件出网被掐断但虚拟网卡仍接管全部流量与 DNS，连累 Termux 断网。请把代理软件也一起设为“电池无限制 + 允许自启动 + 后台加锁”（若不需要 Termux 走代理，也可在代理里配置分应用绕过 Termux）。
  脚本本身遇到 `ConnectError` / 超时会安静跳过并在网络恢复后自动续跑，**不会**误报成钥匙过期，无需重登。
- **为什么偶尔会收到“手环数据已超过 180 分钟未更新”？**
  小米运动健康在手机长时间未点亮时，可能会攒一批数据才打包上云。如你习惯长时间息屏，可适当调大 `config.json` 中的 `data_gap_minutes`（如改为 `240`）或关闭 `events_enabled.data_gap`。
- **手机重启后要重新运行吗？**
  需要。重启后打开 Termux 运行 `bash ~/body-sense-bridge/run.sh` 即可；进阶用户也可配合 `Termux:Boot` 自动拉起。
