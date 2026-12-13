<div align="center">

# 🛡️ Telegramの风纪委员

**Behavior-driven Telegram group verification and anti-spam bot**

[![Telegram](https://img.shields.io/badge/Telegram-@Shirai__Kuroko__Bot-26A5E4?logo=telegram&logoColor=white)](https://t.me/Shirai_Kuroko_Bot)
[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Kurigram](https://img.shields.io/badge/Kurigram-MTProto-26A5E4?logo=telegram&logoColor=white)](https://github.com/KurimuzonAkuma/kurigram)
[![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](docker-compose.yaml)
[![License](https://img.shields.io/github/license/z-mio/judgment-bot)](LICENSE)

[简体中文](README.md) · **English** · [日本語](README.ja.md) · [Русский](README.ru.md)

</div>

---

> [!NOTE]
> Bot replies are in Chinese. The verification prompt is bilingual (Chinese / English).

## ✨ Features

- 🧩 **Join verification**: three progressive options — built-in emoji button, embedded Turnstile Mini App, or external behavioral risk service
- 💬 **Comment verification**: in-place check for non-member channel commenters, with 30-day global trust once passed
- 🚨 **Anti-raid**: silent temporary kicks during sudden join bursts, and automatic challenge escalation for slow-drip attacks
- 🔨 **Community kicks**: members with ≥ 30 days tenure can `/kick` newly joined spammers and clean recent messages
- 🧹 **Chat cleanup**: automatically removes join/leave service messages, 30-day failed-verification messages, and guest bot calls from new members

## 🏗️ Architecture

The open-source bot focuses on sessions, permissions, and enforcement, with optional integration to the hosted risk service (`verify.telekit.org`) and automatic fallback to built-in button verification on outages.

```mermaid
flowchart LR
    TG["Telegram Groups / Comments"] <-->|MTProto| BOT["judgment-bot (Open-source Executor)"]
    BOT <--> REDIS[("Redis 7")]
    BOT -.->|Default / Fallback| LOCAL["Emoji Button / Turnstile"]
    BOT <-->|Optional| RISK["Hosted Risk Service<br/>verify.telekit.org"]
```

## 📖 Commands

| Command | Who | Description |
| --- | --- | --- |
| `/kick` | Veteran members / Admins | Reply to spam to ban the sender and delete their messages from the last 100; reply to a channel post to ban that channel (admins only) |
| `/unban <@username \| ID>` | Admins | Unban a user and notify them via DM |
| `/raid [on \| off]` | Admins | View anti-raid stats, or toggle manually |
| `/start` · `/help` | Everyone | Show command list |

<details>
<summary><b>Rules and limits</b></summary>

<br>

- **`/kick`**: caller needs ≥ 30 days in the group, target < 30 days; cooldown scales by tenure (≥ 90d: 1m / ≥ 60d: 30m / ≥ 30d: 1h); admins have no limits
- **Burst anti-raid**: auto-enables on ≥ 15 joins in 5m with ≤ 20% pass rate, or ≥ 20 joins in 1m; auto-disables after ≥ 10m with < 5 joins in 5m
- **Slow-drip detection**: marks forced challenge on ≥ 20 joins in 60m with ≤ 15% pass rate; clears when < 5 joins in 30m
- **Comment verification**: 30s limit, deletes comment on timeout, bans after 5 consecutive failures in the same group; group members and channel admins are exempt

</details>

## 🚀 Quick Start

1. Get `BOT_TOKEN` from [@BotFather](https://t.me/BotFather), and `API_ID` / `API_HASH` from [my.telegram.org](https://my.telegram.org)
2. Add the bot as a group admin (**Ban users**, **Delete messages**; also add as linked channel admin to exempt channel admins)
3. Configure and start:

```shell
cp .env.example .env
docker compose up -d
```

<details>
<summary>Run from source (Python 3.12+ / uv / Redis)</summary>

<br>

```shell
uv sync
uv run bot.py
```

</details>

## ⚙️ Configuration

| Variable | Description | Default |
| --- | --- | --- |
| `API_ID` | Telegram API ID | **Required** |
| `API_HASH` | Telegram API Hash | **Required** |
| `BOT_TOKEN` | BotFather Token | **Required** |

<details>
<summary><b>Optional settings (Proxy / Redis / Turnstile / Risk service)</b></summary>

<br>

| Variable | Description | Default |
| --- | --- | --- |
| `BOT_PROXY` | Proxy URL (also accepts `PROXY`) | Empty |
| `REDIS_HOST` / `REDIS_PORT` / `REDIS_PASSWORD` | Redis connection (auto-injected in `docker compose`) | `localhost` / `6379` / Empty |
| `DEBUG` | Enable debug logs (`true` / `false`) | `false` |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY` | Set both to enable embedded Mini App verification | Empty |
| `TURNSTILE_HOSTNAME` | Expected Turnstile hostname | Empty |
| `VERIFY_WEB_HOST` / `VERIFY_WEB_PORT` | Embedded web & risk callback listen address/port | `0.0.0.0` / `8080` |
| `RISK_API_URL` / `RISK_API_SECRET` | Hosted risk service (`https://verify.telekit.org`) and assigned secret | Empty |
| `RISK_BOT_ID` / `RISK_KEY_VERSION` | Bot instance ID and key version | `judgment-bot` / `v1` |
| `RISK_MODE` | `off` / `shadow` / `challenge_only` / `enforce` | `off` |

- For embedded Turnstile, reverse-proxy `VERIFY_WEB_PORT` over HTTPS and set the Mini App URL in `@BotFather`
- For the hosted risk service, set both `RISK_API_URL` and the `@BotFather` Mini App URL to `https://verify.telekit.org`

</details>

## 📄 License

[MIT](LICENSE) © 梓澪
