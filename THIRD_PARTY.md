# 第三方组件与集成许可说明

本项目自身原创代码与文档以 [MIT License](LICENSE) 开源。以下列出本项目在运行时依赖或通过公开协议对接的第三方项目及数据源：

## 1. mi-fitness-health / mi-fitness-mcp

- **来源仓库**：
  - 上游原作者：[kubulashvili/mi-fitness-mcp](https://github.com/kubulashvili/mi-fitness-mcp)
  - 分支/衍生版本：[This-weiyuqing/mi-fitness-health](https://github.com/This-weiyuqing/mi-fitness-health)（`bootstrap.sh` 默认锁定提交 `640a563`）
- **许可证**：MIT License
- **使用方式**：在 Termux 虚拟环境中作为 Python 依赖安装使用，提供小米健康云认证与本地 SQLite 同步查询能力；本仓库不直接捆绑或篡改其源码。

## 2. Operit

- **来源仓库**：[AAswordman/Operit](https://github.com/AAswordman/Operit)
- **许可证**：LGPL-3.0
- **使用方式**：**纯外部协议集成**。本项目未修改、未反编译分发、亦未链接任何 Operit 源码，仅在运行时通过 Android 公开的 Intent 广播接口（`com.ai.assistance.operit.EXTERNAL_CHAT` / `com.ai.assistance.operit.TRIGGER_WORKFLOW`）向独立安装的 Operit 应用投递消息。

## 3. Open-Meteo 天气与地理编码 API

- **官方站点**：[open-meteo.com](https://open-meteo.com/)
- **使用方式**：可选功能，仅当用户在 `config.json` 中显式开启 `weather.enabled = true` 时，直接由用户手机请求公开气象 JSON 接口。Open-Meteo 气象数据遵循其公开条款与 CC BY 4.0（非商业使用免费）。
