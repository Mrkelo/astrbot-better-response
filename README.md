<div align="center">

<img src="logo.png" alt="Better Response Logo" width="160" height="160" />

# Better Response (`astrbot_plugin_better_response`)

为 **AstrBot (`>=4.30.0,<5`)** 打造的自主群聊回复与防多 Bot 循环插件，完整保留原有消息渠道、人格设定与会话管理。

[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.30.0%2C%3C5-blue)](https://docs.astrbot.app/)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)

</div>

> 已在 QQ OneBot v11 (`aiocqhttp`) 适配器上完成完整实测；零第三方 Python 依赖（仅使用标准库与 AstrBot 内置模块）。

## 核心功能

1. **双通道群消息路由**
   - **唤醒词 / `@Bot`（直接响应通道）**：保留 AstrBot 原生直接回复流水线（防止 LLM 漏调发消息工具导致哑火，无缝兼容 `meme_manager` 等插件），并支持 `skip_reply` 工具与 `<NOREPLY>` / `[NOREPLY]` / `【NOREPLY】` 标记两种自主静默拦截（`priority=100000`，高于 `meme_manager` 的 `99999`）。
   - **普通群聊（缓存 + 静默通道）**：放行 `/指令` 与其他高优先级插件，将全部普通群聊消息落盘缓存并阻断默认强制回复，彻底消除多 Bot 同群无限互相回复循环。
2. **SQLite (WAL) 群消息缓存**
   - 使用 Python 内置 `sqlite3`（WAL 模式），在插件数据目录下持久化 `<cache_dir>/group_messages.db`，原子提交 `group_messages` 与 `group_states`。
   - 预建 `(sender_id, epoch DESC)` 与 `(group_id, sender_id, epoch DESC)` 复合索引，方便后续扩展按用户 ID 召回历史聊天。
   - 支持单次读取条数/字符数上限、缓存保留天数、图片原图直传及默认 `50MB` 图片缓存容量上限（超出按最旧优先自动淘汰）。
3. **分群独立动态自主巡检（双模式）**
   - **`shared_main_session`（默认）**：复用当前群主会话、相同 System Prompt 与工具清单，将未读记录拼在末尾增量以命中 Prefix/KV Cache；选择静默时不写入主会话历史，零污染上下文。
   - **`isolated_provider`（独立模型）**：通过 AstrBot WebUI 原生下拉框选择独立模型 Provider，支持 `reuse_persona` / `custom` / `hybrid` 三种提示词模式及 `list_group_caches` / `read_group_messages` / `send_group_message` / `skip_reply` 四个专用工具。
   - 支持**定时巡检（设 `0` 关闭）、新增未读条数阈值触发、允许时段 / 免打扰时段（支持跨午夜与多时段）**及分群热更新。
4. **防刷屏护栏与独立 Debug 持久化日志**
   - 默认不限制多 Bot 互聊轮数（由 LLM 自主结束对话），需要硬兜底时可开启 `enable_bot_loop_limit`。
   - 独立于 AstrBot 全局 `log_level`，支持按天/大小轮转记录排查日志并自动脱敏敏感字段。

## 安装与部署

### 方式一：AstrBot 插件市场（推荐）

在 AstrBot WebUI 中打开 **插件 → 插件市场**，搜索 `Better Response` 或 `astrbot_plugin_better_response` 一键安装。

### 方式二：从 GitHub 仓库安装

在 AstrBot WebUI「从 GitHub 仓库安装插件」填入：
```text
https://github.com/Mrkelo/astrbot-better-response
```
或在服务器插件目录手动克隆：
```bash
cd data/plugins
git clone https://github.com/Mrkelo/astrbot-better-response.git astrbot_plugin_better_response
```

### 部署后必检项

1. **务必关闭 AstrBot 内置「主动回复 (`provider_ltm_settings.active_reply`)」**：否则内置随机主动回复会在更高优先级抢先触发，与本插件直接冲突。
2. **确认插件启用白名单**：若 `cmd_config.json` 的 `plugin_set` 使用的是显式白名单（而非 `["*"]`），请确保包含 `astrbot_plugin_better_response`（或在 WebUI 中勾选启用）。

---

## 选项冲突与互斥注意事项（请务必先看）

### A. 与 AstrBot 内置功能的冲突

| AstrBot 内置配置 | 与本插件的关系 | 建议做法 |
| --- | --- | --- |
| `provider_ltm_settings.active_reply.enable`（内置「主动回复」） | **严重冲突**：会绕过本插件的巡检调度、冷却、免打扰和多 Bot 护栏随机强行插话（插件启动时也会输出告警） | **务必关闭** |
| `provider_ltm_settings.image_caption`（内置「图片转文字描述」） | **重复消耗 Token**：若本插件已开启 `patrol_pass_images=true`（原图直传多模态模型），再开图片转文字描述会对同一张图做双重处理 | 多模态模型建议**关闭**内置图片描述 |
| `provider_ltm_settings.group_icl_enable`（内置「群聊消息记录注入上下文」） | **功能重叠 / 上下文冗余**：开启后 `@Bot` 唤醒时会额外把 `platform_message_history` 注入上下文（清理对话后仍可能拉出旧记录）；在 `shared_main_session` 模式下本插件已会把未读群消息带入主会话 | 视需求保留；若发现重复消息或旧消息回流，建议**关闭** |
| `cmd_config.json` 的 `plugin_set` | 若为显式白名单且不含 `astrbot_plugin_better_response`，本插件所有事件处理器都不会生效 | 加入白名单或改为 `["*"]` |

### B. 本插件内部选项的冲突、互斥与联动

1. **`patrol_session_mode` 两种模式二选一互斥**
   - 设为 `shared_main_session` 时：仅 `shared_patrol_prompt` 生效；`patrol_provider_id`、`patrol_prompt_mode`、`patrol_persona_id`、`patrol_custom_prompt`、`patrol_max_steps`、`patrol_include_conversation_context`、`patrol_conversation_turns`、`sync_patrol_to_conversation`、`reuse_active_llm_tools` 这 9 项**完全不生效**（WebUI 会自动隐藏，写入 `group_overrides_json` 或 `/br group set` 也不会触发）。
   - 设为 `isolated_provider` 时：上述 9 项生效，而 `shared_patrol_prompt` **不生效**。
2. **`enable_image_caption=true` 与 `patrol_pass_images=true` 不要同时开启**
   - 同时开启会对同一张图片既调用视觉模型生成文字描述、又在巡检时再次上传原图，造成**双倍 Token 与延迟消耗**。
   - **多模态模型推荐**：`patrol_pass_images=true` + `enable_image_caption=false`（默认）。
   - **纯文本巡检模型推荐**：`patrol_pass_images=false` + `enable_image_caption=true`。
3. **`patrol_interval_seconds=0` 与 `patrol_unread_threshold=0` 不要同时设为 `0`**
   - 两者同时为 `0` 等价于关闭全部自动巡检触发（仅剩管理员手动 `/br patrol` 可触发）。
   - 纯按条数触发：设 `patrol_interval_seconds=0` 且 `patrol_unread_threshold > 0`。
   - 纯按定时触发：设 `patrol_interval_seconds >= 10` 且 `patrol_unread_threshold=0`。
   - 想完全关闭巡检：直接将 `patrol_enabled` 设为 `false`。
4. **`patrol_active_hours` 与 `quiet_hours_enabled`+`quiet_hours` 会叠加取交集**
   - 允许时段与免打扰时段同时配置时，必须**同时**满足「在允许时段内」且「不在免打扰时段内」才会触发巡检；若时间范围冲突或覆盖（例如允许 `09:00-18:00` 且免打扰 `00:00-23:59`），会导致全天不巡检。一般**二选一配置即可**。
5. **`group_whitelist` 与 `group_blacklist` 冲突时黑名单优先**
   - 同一群号同时填入白名单和黑名单时，会被**排除**（不接管）。
6. **`patrol_prompt_mode` 与子项联动（仅 `isolated_provider` 模式）**
   - `reuse_persona`：`patrol_custom_prompt` **不生效**；
   - `custom`：`patrol_persona_id` **不生效**；
   - `hybrid`：`patrol_persona_id`（或该群当前人格）与 `patrol_custom_prompt` 同时拼接生效。
7. **`enable_skip_reply_tool` 与 `inject_noreply_prompt`（可共存，按模型能力选）**
   - 两者默认**同时开启**作为双保险，不互斥。
   - **若使用不支持 Function Calling 的纯文本模型**：请关闭 `enable_skip_reply_tool`，仅保留 `inject_noreply_prompt`。
   - **若关闭 `enable_skip_reply_tool`**：请务必保留 `inject_noreply_prompt=true`（并在 `shared_patrol_prompt` 中保留 `<NOREPLY>` 提示），避免模型既无工具也无静默标记可用。
8. **`noreply_match_mode=contains` 与解释/引用 `<NOREPLY>`**
   - `contains` 只要输出任意位置出现 `<NOREPLY>`（含 `[NOREPLY]` / `【NOREPLY】` 等变体）就会整条拦截；若你的群聊经常需要讨论或演示该标记，请改为 `strict`。
9. **`default_read_limit` 与 `max_read_limit`**
   - 若配置的 `default_read_limit` 大于 `max_read_limit`，运行时会被强制钳位为 `max_read_limit`。
10. **`enable_bot_loop_limit=true` 与自主对话**
    - 开启后达到 `max_consecutive_bot_turns` 会强制拦截（设为 `0` 表示完全不回应 `other_bot_ids` 中的 Bot），直到有真实人类发言才重置计数；若希望完全交由 LLM 自主决定何时停止，请保持 `false`。
11. **`max_sends_per_turn` 的适用范围**
    - 仅限制 `isolated_provider` 模式下单回合调用 `send_group_message` 的次数；`shared_main_session` 走主会话原生单轮输出，天然最多发 1 条。
12. **三层配置覆盖优先级**
    - `全局 WebUI 配置` < `group_overrides_json（WebUI 分群 JSON）` < `/br group set（运行时持久化到 group_overrides.json）`。若修改全局或 JSON 后某群未生效，请执行 `/br group show <群号>` 检查是否被 `runtime` 层覆写。

---

## 配置项完整说明

### 1. `routing` — 群消息路由与接管范围

| 配置项 | 类型 | 默认值 | 用途与说明 | 冲突 / 注意事项 |
| --- | --- | --- | --- | --- |
| `enabled` | `bool` | `true` | 插件总开关；关闭后不再接管群消息路由与定时巡检。 | 支持 `/br group set` 按群单独关闭；全局设为 `false` 会停用所有群。 |
| `group_whitelist` | `list` | `[]` | 接管群号白名单（纯群号字符串，如 `["123456789"]`）。留空表示接管所有进入管道的群聊。 | 与 `group_blacklist` 重叠时黑名单优先。 |
| `group_blacklist` | `list` | `[]` | 排除群号黑名单；填入的群号不由本插件接管。 | 优先级高于 `group_whitelist`。 |
| `pass_through_commands` | `bool` | `true` | 放行 `/help`、`/new` 等斜杠指令与已注册命令，不截断也不写入群聊缓存。 | 关闭后指令也会被当作普通群消息缓存/阻断，一般保持开启。 |

### 2. `noreply` — 直接唤醒（`@Bot` / 唤醒词）静默拦截

| 配置项 | 类型 | 默认值 | 用途与说明 | 冲突 / 注意事项 |
| --- | --- | --- | --- | --- |
| `noreply_token` | `string` | `"<NOREPLY>"` | LLM 触发静默拦截的标记文本（同时兼容 `[NOREPLY]` / `【NOREPLY】` 等括号变体）。 | 修改后会自动同步替换提示词与工具返回值中的 `<NOREPLY>` 占位符。 |
| `noreply_match_mode` | `string` | `"contains"` | 匹配模式：`contains`（任意位置包含即静默）或 `strict`（去空白/反引号后整条等于标记才静默）。 | `contains` 可能误拦包含示例标记的正常回复；`strict` 更稳但要求模型严格只输出标记。 |
| `inject_noreply_prompt` | `bool` | `true` | 在群聊直接唤醒（及共用主会话巡检）请求中向 `system_prompt` 追加静默规则说明。 | 与 `enable_skip_reply_tool` 可同时开启；若关闭该项且也关闭 `enable_skip_reply_tool`，模型将不知如何保持沉默。 |
| `direct_noreply_prompt` | `text` | 内置提示词 | `inject_noreply_prompt=true` 时注入的静默规则提示词内容。 | 仅在 `inject_noreply_prompt=true` 时显示并生效。 |
| `enable_skip_reply_tool` | `bool` | `true` | 向群聊直接唤醒请求挂载 `skip_reply(reason=...)` 工具并注入提示词；模型一旦调用即强制拦截本轮输出。 | 不支持 Function Calling 的纯文本模型请关闭；支持按群动态开关。 |
| `skip_reply_tool_prompt` | `text` | 内置提示词 | `enable_skip_reply_tool=true` 时注入的 `skip_reply` 工具使用提示词。 | 仅在 `enable_skip_reply_tool=true` 时显示并生效。 |

### 3. `cache` — SQLite 群消息缓存目录与读取限制

| 配置项 | 类型 | 默认值 | 用途与说明 | 冲突 / 注意事项 |
| --- | --- | --- | --- | --- |
| `cache_dir` | `string` | `""` | 缓存目录路径；留空默认使用 `data/plugin_data/astrbot_plugin_better_response/group_cache`。 | 出于安全规范限制，**仅允许插件数据目录内的子路径**；填写外部绝对路径或 `../` 越界路径会告警并自动回退到默认目录。 |
| `cache_retention_days` | `int` | `7` | 消息缓存与按日期存放的原图目录保留天数，每日自动清理过期数据。 | 调大该值会增加数据库体积；原图同时受 `image_cache_max_mb` 上限约束。 |
| `image_cache_max_mb` | `int` | `50` | `<cache_dir>/images` 目录最大容量（MB）；`0` 表示不限制。超出时按文件修改时间从最旧优先自动淘汰。 | 设为 `0` 时若群聊发图频繁可能占满磁盘，建议保留正整数上限。 |
| `default_read_limit` | `int` | `30` | 巡检读取未读消息、LLM 调 `read_group_messages` 或 `/br read` 未传 `limit` 时默认返回条数。 | 若大于 `max_read_limit`，会被自动钳位为 `max_read_limit`。 |
| `max_read_limit` | `int` | `100` | 单次读取缓存的最大条目硬上限，防止模型传入过大 `limit` 撑爆上下文。 | 同时约束 `default_read_limit`。 |
| `max_read_chars` | `int` | `12000` | 单次返回给 LLM 的格式化文本最大字符数；超限优先保留最新消息并在顶部提示截断。 | 调小可能截断较早的未读消息，调大可能增加单次 Token 消耗。 |
| `enable_image_caption` | `bool` | `false` | 缓存群图片时是否调用 AstrBot 配置的图片描述模型生成文字描述。 | **请勿与 `patrol_pass_images=true`（或 AstrBot 内置 `image_caption`）同时开启**，以免双重消耗 Token。 |

### 4. `patrol` — 定时自主巡检与模型隔离

| 配置项 | 类型 | 默认值 | 用途与说明 | 冲突 / 注意事项 |
| --- | --- | --- | --- | --- |
| `patrol_enabled` | `bool` | `true` | 自主巡检总开关；关闭后不再执行定时或阈值巡检（消息仍会缓存）。 | 设为 `false` 时所有定时/阈值触发参数均不生效。 |
| `patrol_session_mode` | `string` | `"shared_main_session"` | 巡检会话模式：`shared_main_session`（复用主会话与 KV Cache）或 `isolated_provider`（独立模型专用工具循环）。 | **两种模式互斥**，各自对应的专属配置项不同（见上方冲突说明）。 |
| `shared_patrol_prompt` | `text` | 内置引导语 | 在 `shared_main_session` 模式下拼在未读消息之前作为本轮 `user` 增量输入，不改动 System Prompt 以保护 KV Cache。 | **仅 `shared_main_session` 生效**；切换到 `isolated_provider` 后自动隐藏且无效。 |
| `patrol_interval_seconds` | `int` | `60` | 定时巡检间隔（秒）；`0` 表示关闭定时巡检，开启时必须为 `10~86400`。 | **不要与 `patrol_unread_threshold=0` 同时使用**，否则不会自动触发巡检。 |
| `patrol_jitter_seconds` | `int` | `10` | 在定时间隔基础上增减随机抖动秒数，避免机器人机械卡点发言。 | 仅在 `patrol_interval_seconds > 0` 时生效。 |
| `patrol_unread_threshold` | `int` | `0` | 新增未读消息条数触发阈值（`0` 关闭）；达到设定条数即后台提前触发一次巡检（自带并发去重）。 | 仍受 `min_reply_interval_seconds` 冷却与时段限制约束；触发后会顺延下次定时周期。 |
| `patrol_pass_images` | `bool` | `true` | 巡检时是否将未读消息中的原图直接传入多模态模型（不做图片转文字预处理）。 | **请勿与 `enable_image_caption=true` 同时开启**；若巡检模型不支持视觉输入请关闭此项。 |
| `patrol_max_images` | `int` | `4` | 单次巡检最多附带多少张未读原图；超限时自动保留最新的 N 张。 | 仅在 `patrol_pass_images=true` 时生效；设 `0` 等价于不附带原图。 |
| `patrol_active_hours` | `list` | `[]` | 允许主动巡检的时间段列表（`HH:MM-HH:MM`，支持多时段与跨午夜，留空全天允许）。 | 与 `quiet_hours` 叠加生效（交集），冲突时以禁止巡检为准。 |
| `quiet_hours_enabled` | `bool` | `false` | 启用免打扰时段；开启后在 `quiet_hours` 内零 Token 跳过主动巡检（不影响 `@Bot` 主动唤醒）。 | 与 `patrol_active_hours` 同时配置时取交集，一般建议二选一。 |
| `quiet_hours` | `list` | `["00:00-08:00"]` | 免打扰时段列表（`HH:MM-HH:MM`，支持跨午夜如 `23:00-08:00` 与多时段）。 | 仅在 `quiet_hours_enabled=true` 时生效。 |
| `quiet_hours_timezone` | `string` | `""` | 巡检/免打扰时区（IANA 名称，如 `Asia/Shanghai`）；留空跟随容器本地时区。 | Docker 容器若默认 UTC 时区，建议显式填 `Asia/Shanghai`，否则时段会偏移 8 小时。 |
| `patrol_provider_id` | `string` | `""` | 独立巡检使用的 LLM Provider ID（WebUI 下拉框选择）；留空则回退当前会话默认 Provider。 | **仅 `isolated_provider` 生效**；本地同模型建议改用 `shared_main_session` 避免冲刷 KV Cache。 |
| `patrol_prompt_mode` | `string` | `"reuse_persona"` | 独立模式提示词模式：`reuse_persona`（仅人格）、`custom`（仅自定义）、`hybrid`（人格+自定义）。 | **仅 `isolated_provider` 生效**；`reuse_persona` 会忽略 `patrol_custom_prompt`，`custom` 会忽略 `patrol_persona_id`。 |
| `patrol_persona_id` | `string` | `""` | 独立模式指定复用的人格 ID；留空自动取该群当前人格。 | **仅 `isolated_provider` 且 `patrol_prompt_mode` 为 `reuse_persona` / `hybrid` 时生效**。 |
| `patrol_custom_prompt` | `text` | 内置提示词 | 独立模式自定义巡检提示词。 | **仅 `isolated_provider` 且 `patrol_prompt_mode` 为 `custom` / `hybrid` 时生效**。 |
| `patrol_max_steps` | `int` | `6` | 独立模式单次巡检最大工具调用步数，防止死循环。 | **仅 `isolated_provider` 生效**。 |
| `patrol_include_conversation_context` | `bool` | `false` | 独立模式巡检时是否附带主会话近期对话上下文；默认关闭以省 Token。 | **仅 `isolated_provider` 生效**。 |
| `patrol_conversation_turns` | `int` | `6` | 独立模式附带主会话上下文的最近轮数。 | **仅 `isolated_provider` 且 `patrol_include_conversation_context=true` 时生效**。 |
| `sync_patrol_to_conversation` | `bool` | `true` | 独立模式调用 `send_group_message` 发言后，是否将精简摘要与发言同步写入原生会话历史（静默时不写入）。 | **仅 `isolated_provider` 生效**。 |
| `reuse_active_llm_tools` | `bool` | `false` | 独立模式是否同时挂载其他插件注册的已启用 LLM 工具（如联网搜索）。 | **仅 `isolated_provider` 生效**；挂载过多工具可能增加 Token 开销或误调用风险。 |

### 5. `guard` — 防刷屏冷却与可选多 Bot 轮数上限

| 配置项 | 类型 | 默认值 | 用途与说明 | 冲突 / 注意事项 |
| --- | --- | --- | --- | --- |
| `other_bot_ids` | `list` | `[]` | 已知群内其他 Bot 的账号 ID 列表；缓存中会自动标注 `[其他Bot]` 供 LLM 判断，并用于多 Bot 连续轮数统计。 | 分群覆写时与全局列表取**并集**而非替换。 |
| `enable_bot_loop_limit` | `bool` | `false` | 是否启用多 Bot 连续回复轮数硬上限；默认关闭（交由 LLM 自主决定何时停止）。 | 开启后达到上限会强制拦截直到有人类发言，可能打断仍想继续的对话。 |
| `max_consecutive_bot_turns` | `int` | `3` | 多 Bot 最大连续交互轮数；设为 `0` 表示完全不回应 `other_bot_ids` 中的 Bot。 | 仅在 `enable_bot_loop_limit=true` 时生效。 |
| `min_reply_interval_seconds` | `int` | `20` | 同群两次主动巡检发言之间的最小冷却间隔（秒），`0` 表示不限制。 | 同样约束 `patrol_unread_threshold` 触发的提前巡检；不影响用户主动 `@Bot`。 |
| `max_sends_per_turn` | `int` | `2` | 单次巡检回合最多允许调用 `send_group_message` 的次数，防止连续刷屏。 | 仅对 `isolated_provider` 模式生效（`shared_main_session` 原生单轮最多回复 1 次）。 |

### 6. `debug` — Debug 调试开关与持久化日志

| 配置项 | 类型 | 默认值 | 用途与说明 | 冲突 / 注意事项 |
| --- | --- | --- | --- | --- |
| `debug_mode` | `bool` | `false` | 独立于 AstrBot 全局 `log_level` 的 Debug 排查开关；开启后记录路由分流、静默拦截、巡检决策与工具调用（`ERROR`/`WARNING` 始终落盘）。 | 支持 `/br debug on|off` 热切换，无需重启。 |
| `debug_log_dir` | `string` | `""` | Debug 日志目录；留空默认使用 `data/plugin_data/astrbot_plugin_better_response/logs`。 | 出于安全规范限制，**仅允许插件数据目录内的子路径**；越界路径会告警并自动回退到默认目录。 |
| `debug_log_retention_days` | `int` | `7` | 自动清理超过该天数的旧日志文件。 | 无冲突。 |
| `debug_log_max_mb` | `int` | `20` | 单个日志文件大小上限（MB），超出时自动滚动备份。 | 无冲突。 |
| `debug_log_prompt_payload` | `bool` | `true` | 开启后在 Debug 日志中附带巡检 Prompt 摘要、工具入参/返回与 LLM 输出（自动脱敏敏感键）。 | 排查完问题后若担心隐私或磁盘体积，可关闭此项或关闭 `debug_mode`。 |

### 7. `group_overrides_json` — 分群独立配置覆写

| 配置项 | 类型 | 默认值 | 用途与说明 | 冲突 / 注意事项 |
| --- | --- | --- | --- | --- |
| `group_overrides_json` | `text` | `"{}"` | 按群号覆写任意分群参数，如 `{"123456789": {"patrol_interval_seconds": 45, "patrol_session_mode": "isolated_provider", "patrol_provider_id": "openai/gpt-4o-mini"}}`。 | 优先级高于全局配置，但**低于** `/br group set` 运行时覆写；不支持覆盖 `group_whitelist`、`group_blacklist`、`pass_through_commands`、`cache_dir`、`debug_*` 等全局项。 |

---

## 管理员指令 (`/br`)

仅 AstrBot 管理员可用：

- `/br status`：查看插件运行状态、SQLite 缓存路径、图片缓存占用/上限、Debug 日志路径及各群未读数/下次巡检倒计时
- `/br patrol [群号]`：立即手动触发一次指定群（或当前群）的自主巡检
- `/br read [群号] [条数]`：查看指定群最近缓存记录（受该群条目上限约束）
- `/br reset [群号]`：推进游标至最新并清零冷却与连续 Bot 轮数
- `/br toggle`：全局暂停/恢复定时巡检
- `/br debug [on|off|status|tail [行数]]`：热开关 Debug 模式、查看日志路径或输出最近调试日志
- `/br group list`：查看所有配置了分群覆写的群
- `/br group show [群号]`：查看该群当前生效的完整配置与来源（`global` / `webui` / `runtime`）
- `/br group set <群号> <配置项> <值>`：动态热更新单群配置（立即生效并持久化）
  - 示例：`/br group set 123456789 patrol_interval_seconds 45`
  - 示例：`/br group set 123456789 patrol_provider_id openai/gpt-4o-mini`
  - 示例：`/br group set 123456789 patrol_prompt_mode custom`
  - 示例：`/br group set 123456789 max_read_limit 60`
  - 示例：`/br group set 123456789 patrol_interval_seconds 0`（关闭定时巡检，仅靠条数阈值触发）
  - 示例：`/br group set 123456789 patrol_unread_threshold 10`
  - 示例：`/br group set 123456789 quiet_hours_enabled true`
  - 示例：`/br group set 123456789 quiet_hours 23:00-08:00,12:30-14:00`
  - 示例：`/br group set 123456789 patrol_active_hours 09:00-23:00`
  - 示例：`/br group set 123456789 enable_bot_loop_limit true`
- `/br group prompt <群号> <独立提示词>`：快捷设置该群独立巡检提示词（支持含空格多词文本）
- `/br group reset <群号> [配置项]`：重置单群某项或全部动态覆写

## 本地单元测试

```bash
python -m pytest -v tests/
```

## 更新日志与开源协议

- 更新记录见 [CHANGELOG.md](CHANGELOG.md)
- 本项目基于 [MIT License](LICENSE) 开源
