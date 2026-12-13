<div align="center">

# 🛡️ Telegramの风纪委员

**行为驱动的 Telegram 群组验证与防广告 Bot**

[![Telegram](https://img.shields.io/badge/Telegram-@Shirai__Kuroko__Bot-26A5E4?logo=telegram&logoColor=white)](https://t.me/Shirai_Kuroko_Bot)
[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Kurigram](https://img.shields.io/badge/Kurigram-MTProto-26A5E4?logo=telegram&logoColor=white)](https://github.com/KurimuzonAkuma/kurigram)
[![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](docker-compose.yaml)
[![License](https://img.shields.io/github/license/z-mio/judgment-bot)](LICENSE)

**简体中文** · [English](README.en.md) · [日本語](README.ja.md) · [Русский](README.ru.md)

</div>

---

## ✨ 功能

- 🧩 **入群验证**: 内置表情按钮、Turnstile Mini App 与外部行为风控三档可选
- 💬 **评论区验证**: 频道未入群评论者原地验证, 单次通过全局 30 天免验
- 🚨 **防轰炸**: 突发入群自动静默拦截, 慢滴渗透自动触发强制挑战
- 🔨 **群友击落**: 入群满 30 天成员可用 `/kick` 协助封禁新号并清屏
- 🧹 **群面净化**: 自动清理服务消息、30 天失败标记发言与新号游客 Bot 调用

## 🏗️ 架构

开源端专注会话、权限与处置, 可选接入官方托管风控服务 (`verify.telekit.org`), 外部异常时自动回退内置按钮验证

```mermaid
flowchart LR
    TG["Telegram 群组 / 评论区"] <-->|MTProto| BOT["judgment-bot (开源执行端)"]
    BOT <--> REDIS[("Redis 7")]
    BOT -.->|默认 / 故障降级| LOCAL["表情按钮 / Turnstile"]
    BOT <-->|可选接入| RISK["官方行为风控服务<br/>verify.telekit.org"]
```

## 📖 指令

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/kick` | 老群友 / 管理员 | 回复广告封禁发送者并清理近 100 条消息; 回复频道消息封禁频道 (仅管理员) |
| `/unban <@用户名 \| ID>` | 管理员 | 解封用户并私聊通知 |
| `/raid [on \| off]` | 管理员 | 查看防轰炸统计, 或手动开关 |
| `/start` · `/help` | 所有人 | 查看指令列表 |

<details>
<summary><b>触发规则与限制</b></summary>

<br>

- **`/kick`**: 发起人需入群 ≥ 30 天, 目标 < 30 天; 冷却按资历分档 (≥ 90 天 1 分钟 / ≥ 60 天 30 分钟 / ≥ 30 天 1 小时), 管理员无限制
- **突发防轰炸**: 5 分钟进群 ≥ 15 且通过率 ≤ 20%, 或 1 分钟进群 ≥ 20 自动开启; 持续 ≥ 10 分钟且近 5 分钟 < 5 人自动关闭
- **慢滴识别**: 60 分钟进群 ≥ 20 且通过率 ≤ 15% 时标记强制挑战, 近 30 分钟 < 5 人自动解除
- **评论区验证**: 限时 30 秒, 超时删评论, 同群连续 5 次失败封禁; 本群成员与频道管理员免验

</details>

## 🚀 快速开始

1. 在 [@BotFather](https://t.me/BotFather) 获取 `BOT_TOKEN`, 在 [my.telegram.org](https://my.telegram.org) 获取 `API_ID` 与 `API_HASH`
2. 将 Bot 设为群管理员 (授予 **封禁用户**、**删除消息**; 需识别频道管理员时同步授权关联频道)
3. 填写配置并启动:

```shell
cp .env.example .env
docker compose up -d
```

<details>
<summary>从源码运行 (Python 3.12+ / uv / Redis)</summary>

<br>

```shell
uv sync
uv run bot.py
```

</details>

## ⚙️ 配置

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `API_ID` | Telegram API ID | **必填** |
| `API_HASH` | Telegram API Hash | **必填** |
| `BOT_TOKEN` | BotFather Token | **必填** |

<details>
<summary><b>可选配置 (代理 / Redis / Turnstile / 外部风控)</b></summary>

<br>

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `BOT_PROXY` | 代理地址 (兼容 `PROXY`) | 空 |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` | Redis 连接 (`docker compose` 自动注入) | `localhost` / `6379` / 空 |
| `DEBUG` | 调试日志 (`true` / `false`) | `false` |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` | 同时配置启用内嵌 Mini App 验证 | 空 |
| `TURNSTILE_HOSTNAME` | 校验 Turnstile 返回域名 | 空 |
| `VERIFY_WEB_HOST` / `VERIFY_WEB_PORT` | 内置验证页与风控回调监听地址/端口 | `0.0.0.0` / `8080` |
| `RISK_API_URL` / `RISK_API_SECRET` | 官方风控服务 (`https://verify.telekit.org`) 与分配的密钥 | 空 |
| `RISK_BOT_ID` / `RISK_KEY_VERSION` | 实例标识与密钥版本 | `judgment-bot` / `v1` |
| `RISK_MODE` | `off` 关闭 / `shadow` 观测 / `challenge_only` 二次挑战 / `enforce` 强制执行 | `off` |

- 内嵌 Turnstile 需将 `VERIFY_WEB_PORT` 反代为 HTTPS 并在 `@BotFather` 配置 Mini App 域名
- 接入官方风控需将 `RISK_API_URL` 与 `@BotFather` Mini App 域名均设为 `https://verify.telekit.org`

</details>

## 📄 License

[MIT](LICENSE) © 梓澪
