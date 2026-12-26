# Changelog

All notable changes to `astrbot_plugin_better_response` will be documented in this file.

## [0.1.2] - 2026-12-26

### Fixed
- 按 AstrBot 官方插件市场审核要求，彻底移除 `main.py` 与 `core/debug_logger.py` 中的 Python 内置 `logging` 模块及本地 fallback，统一仅从 `astrbot.api` 导入 `logger`（测试 stub 移至 `tests/conftest.py`）。
- 限制 `cache_dir` 与 `debug_log_dir` 仅允许位于插件数据目录 `data/plugin_data/astrbot_plugin_better_response` 内，越界或 `../` 路径将输出告警并自动回退到默认子目录。

## [0.1.1] - 2026-12-25

### Changed
- 插件市场元数据 `tags` 改为中文标签（`群聊`、`自主回复`、`主动发言`、`静默拦截`、`防多Bot循环`、`SQLite缓存`、`KV缓存隔离`）。
- 在 `metadata.yaml` 中明确声明 `support_platforms: [aiocqhttp]`（QQ / OneBot v11）。
- 新增 GitHub Actions 自动测试、打包与 Release 发布工作流，并排除 `.github/` 目录出发布归档。

## [0.1.0] - 2026-12-25

### Added
- **双通道群消息路由**：
  - `@Bot` / 唤醒词保留 AstrBot 原生直接回复通道，支持可开关的 `skip_reply` 工具注入与 `<NOREPLY>`（及 `[NOREPLY]` / `【NOREPLY】` 等变体）高优先级静默拦截（`priority=100000`）。
  - 普通群聊消息全量落盘 SQLite（WAL）缓存并阻断默认强制回复，彻底解决多 Bot 同群无限互相回复循环。
- **SQLite (WAL) 群消息缓存与原图管理**：
  - 零第三方依赖，原子维护 `group_messages` 与 `group_states`，支持单次读取条数与字符数上限限制。
  - 支持未读图片原图直传巡检（免去视觉模型预描述 Token 消耗），并内置可配置的图片缓存目录容量上限（默认 `50MB`，按最旧优先自动淘汰）。
- **分群动态自主巡检（双模式）**：
  - `shared_main_session` 模式：复用当前群主会话、System Prompt 与工具清单，保护本地模型 KV/Prefix Cache，静默回合不污染上下文。
  - `isolated_provider` 模式：支持通过 WebUI 下拉框选择独立模型 Provider，并提供 `reuse_persona` / `custom` / `hybrid` 三种提示词模式及 4 个专用工具。
  - 支持定时巡检（设 `0` 关闭）、新增未读消息条数阈值触发、允许时段/免打扰时段（支持跨午夜与多时段），以及全局 < WebUI < `/br group set` 三层热更新配置。
- **防刷屏护栏与独立 Debug 持久化日志**：
  - 支持已知其他 Bot 标注、最小发言冷却、单回合发送条数上限，以及可选开启的多 Bot 连续轮数硬上限（默认关闭，由 LLM 自主结束对话）。
  - 独立于 AstrBot 全局日志级别的轮转文件 Debug 日志（自动脱敏敏感字段），配套完整 `/br` 管理员指令集。
