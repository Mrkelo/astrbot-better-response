# astrbot-better-response

为 **AstrBot 4.30.0**（OneBot `aiocqhttp` 渠道）开发的自主群聊回复与防多 Bot 循环插件，完整保留原有消息渠道、人格设定与会话管理。

## 核心功能

1. **双通道群消息路由**
   - **唤醒词 / `@Bot`（直接响应通道）**：保留 AstrBot 原生直接回复流水线（防止 LLM 漏调发消息工具导致哑火，无缝兼容 `meme_manager` 等插件），同时支持两种可控静默方式：
     - **跳过对话工具 (`skip_reply`)**：可通过插件开关 `enable_skip_reply_tool`（支持 WebUI 全局及 `/br group set <群号> enable_skip_reply_tool true|false` 分群开关）自动向请求挂载 `skip_reply` 工具并把用法提示词注入 `system_prompt`；模型一旦调用 `skip_reply`，本轮将被强制拦截、零消息发出。
     - **`<NOREPLY>` 标记兜底**：在 `priority=100000`（高于 `meme_manager` 的 `99999`）拦截 `<NOREPLY>` / `[NOREPLY]` 等变体，彻底清空结果并阻止发送及表情包附带。
   - **普通群聊（缓存 + 静默通道）**：放行 `/指令` 与其他高优先级插件（如链接解析），将全部普通群聊消息落盘缓存并阻断默认强制回复，交给定时自主巡检决策。
2. **SQLite (WAL) 群消息缓存目录**
   - 使用 Python 内置 `sqlite3`（WAL 模式，零额外依赖、低内存），在可配置缓存目录落盘 `<cache_dir>/group_messages.db`。
   - `group_messages` 与 `group_states`（游标、冷却、连续 Bot 轮数）在同一事务内原子提交。
   - 预建 `(sender_id, epoch DESC)` 与 `(group_id, sender_id, epoch DESC)` 复合索引，方便后续扩展「按特定用户 ID 召回历史聊天信息」。
   - 支持配置**单次读取默认条数 (`default_read_limit`)、最大条目硬上限 (`max_read_limit`)、字符数上限 (`max_read_chars`)** 及自动过期清理。
3. **分群独立动态定时巡检（双模式，保护本地主模型 KV Cache）**
   - **`shared_main_session`（默认，推荐同模型）**：通过 AstrBot 4.30.0 原生 `context.agent.run_turn` 共用当前群主会话、相同 `System Prompt` 与工具列表，将未读缓存附在末尾 `user` 增量中以命中 Prefix/KV Cache、避免反复 Prefill；当 LLM 选择沉默（`skip_reply` / `<NOREPLY>`）时自动阻止写入主会话历史，零污染上下文。
   - **`isolated_provider`（独立模型）**：在 AstrBot WebUI 中通过原生下拉框（`_special: "select_provider"`）选择独立模型 Provider，并支持 `reuse_persona` / `custom` / `hybrid` 3 种提示词模式与专用 4 工具循环。
   - **`patrol_pass_images` / `patrol_max_images` / `image_cache_max_mb`（原图直传 + 50MB 容量上限）**：默认 `true` / `4` 张 / `50` MB；群消息落盘时不对图片调用视觉模型做文字预处理（仅在 `<cache_dir>/images/YYYY-MM-DD/` 缓存原图副本，超容量自动按最旧优先淘汰并随保留天数清理旧目录），触发巡检时若未读消息包含图片，直接将最新至多 N 张原图传入多模态模型。
   - **`patrol_interval_seconds=0`（关闭定时巡检）**：时间巡检设为 `0` 即关闭定时触发，可与 `patrol_unread_threshold` 自由组合为「纯按新增条数触发」、「纯定时触发」或「定时+条数双触发」。
   - **`patrol_unread_threshold`（新增消息条数阈值触发）**：设为 `N > 0`（默认 `0` 关闭）时，当该群未读新增消息达到 `N` 条即在后台提前触发一次巡检（自带并发去重，同时仍遵守冷却时间与免打扰时段，触发后自动顺延下次定时周期）。
   - **`patrol_active_hours` / `quiet_hours`（巡检时段与免打扰）**：支持配置允许巡检时段（如 `["09:00-23:00"]`）与免打扰时段（如 `["23:00-08:00", "12:30-14:00"]`，支持跨午夜与多时段）；特定时间段内零 Token 跳过主动巡检，消息照常入 SQLite 缓存且不影响主动 `@Bot`。
   - 支持全局默认 < WebUI 分群覆写 < `/br group set` 运行时热更新三层配置，修改单群模式、间隔、时段、模型或条目限制后即时生效、无需重启。
4. **消息发送工具化 + 可选多 Bot 轮数护栏**
   - 为定时巡检提供 `list_group_caches`、`read_group_messages`、`send_group_message`（支持引用 `reply_to_msg_id` 与 `@` 成员）、`skip_reply` 四个专用工具；普通文本不自动外发，不调用发送工具即完全静默且不污染主会话历史。
   - **多 Bot 连续轮数硬上限 (`enable_bot_loop_limit`) 默认关闭**：默认完全由 LLM 自主通过 `<NOREPLY>` 或 `skip_reply` 决定何时结束多 Bot 对话，需要硬兜底时可在 WebUI 或 `/br group set` 随时开启。
5. **独立 Debug 开关与持久化日志**
   - 独立于 AstrBot 全局 `log_level`，开启 `debug_mode`（或 `/br debug on`）后自动按天/大小轮转记录全链路决策轨迹到 `<debug_log_dir>/better_response-YYYY-MM-DD.log`（自动脱敏 `api_key` / `token`）；`ERROR` / `WARNING` 级别日志始终落盘。

## 安装与部署

1. 在 AstrBot 插件目录克隆本仓库（或直接在 AstrBot WebUI「从 GitHub 仓库安装插件」填入仓库地址）：
   ```bash
   cd /data/AstrBot/plugins
   git clone https://github.com/Mrkelo/astrbot-better-response.git
   ```
2. **重要**：
   - 在 AstrBot WebUI 中**关闭内置「主动回复 (`provider_ltm_settings.active_reply`)」**，防止内置 40% 概率主动回复在更高优先级抢先触发。
   - 如果你的 `cmd_config.json` 中 `plugin_set` 使用的是**显式白名单**（而非 `["*"]`），请确保将 `astrbot_plugin_better_response` 加入启用列表（或在 WebUI 中勾选启用本插件）。
3. 在插件配置页按需配置：
   - **巡检专用 LLM Provider**：下拉选择独立模型（如 `totoken/gpt-5.4`）以保护主会话 KV Cache；
   - **缓存读取限制**：调整 `default_read_limit` / `max_read_limit` / `max_read_chars`；
   - **Debug 开关**：排查问题时开启 `debug_mode` 或执行 `/br debug on`。

## 管理员指令 (`/br`)

仅 AstrBot 管理员可用：

- `/br status`：查看插件运行状态、SQLite 缓存路径、Debug 日志路径及各群未读数/下次巡检倒计时
- `/br patrol [群号]`：立即手动触发一次指定群（或当前群）的自主巡检
- `/br read [群号] [条数]`：查看指定群最近缓存记录（受该群条目上限约束）
- `/br reset [群号]`：推进游标至最新并清零冷却与连续 Bot 轮数
- `/br toggle`：全局暂停/恢复定时巡检
- `/br debug [on|off|status|tail [行数]]`：热开关 Debug 模式、查看日志路径或输出最近调试日志
- `/br group list`：查看所有配置了分群覆写的群
- `/br group show [群号]`：查看该群当前生效的完整配置与来源（`global` / `webui` / `runtime`）
- `/br group set <群号> <配置项> <值>`：动态热更新单群配置（立即生效并持久化）
  - 示例：`/br group set 1064282315 patrol_interval_seconds 45`
  - 示例：`/br group set 1064282315 patrol_provider_id totoken/gpt-5.4`
  - 示例：`/br group set 1064282315 patrol_prompt_mode custom`
  - 示例：`/br group set 1064282315 max_read_limit 60`
  - 示例：`/br group set 1064282315 patrol_interval_seconds 0`（关闭定时巡检，仅靠条数阈值触发）
  - 示例：`/br group set 1064282315 patrol_unread_threshold 10`
  - 示例：`/br group set 1064282315 quiet_hours_enabled true`
  - 示例：`/br group set 1064282315 quiet_hours 23:00-08:00,12:30-14:00`
  - 示例：`/br group set 1064282315 patrol_active_hours 09:00-23:00`
  - 示例：`/br group set 1064282315 enable_bot_loop_limit true`
- `/br group prompt <群号> <独立提示词>`：快捷设置该群独立巡检提示词（支持含空格多词文本）
- `/br group reset <群号> [配置项]`：重置单群某项或全部动态覆写

## 本地单元测试

```bash
python -m pytest -v tests/
```
