# astrbot-better-response

为 AstrBot 开发的群聊自主回复与防循环插件（继续复用 OneBot 渠道与原生会话管理）。

## 背景与目标

- 解决 AstrBot 默认「每触发一次就强制 LLM 必回」的问题，让 LLM 可以自主选择回复或保持沉默。
- 解决群聊内多个 Bot 互相触发导致无限循环回复的问题。
- 适配目标：`AstrBot 4.30.0`（`aiocqhttp` / OneBot 反向 WS）。

## 状态

仓库初始化中，具体功能需求与架构待确认。
